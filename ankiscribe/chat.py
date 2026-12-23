"""The assistant: talk to the editor and it edits the text, the options or the notes.

The AI answers with a short reply plus a list of actions. Actions on notes run
here, on the run you have open; actions on the editor and options go back to the
page, which applies them (and can undo them). Adding to Anki is never done
directly: it comes back as a button for you to press.
"""

from __future__ import annotations

import copy
import json

from . import pipeline, providers, sanitize
from .textutil import extract_json, truncate

# bytes, so that the whole prompt stays under about 100,000 (Japanese is 3 bytes a character)
EDITOR_BYTES = 40_000
NOTES_BYTES = 40_000
HISTORY_BYTES = 12_000
INSTRUCTIONS_BYTES = 2_000

OPTION_KEYS = {"deck", "model", "image_mode", "word_audio", "sentence_audio", "tags"}
EDITOR_ACTIONS = ("editor_set", "editor_replace", "editor_append", "instructions_set", "bulk_add", "add_to_anki")
NOTE_ACTIONS = ("note_update", "note_include", "note_image", "note_regen")


def _size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def _cut(text: str, limit: int) -> str:
    return text.encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")


def _notes_view(job: pipeline.Job | None, focus: int | None, budget: int = NOTES_BYTES) -> str:
    """The run's notes, one JSON per line: long fields shortened, then only their words."""
    if not job or not job.notes:
        return "(no notes yet — the learner hasn't run Bulk add)"
    with job.lock:
        notes = copy.deepcopy(job.notes)
        roles = {k: v.get("role") for k, v in job.cfg.get("fields", {}).items()}
    text_fields = [f for f, r in roles.items() if r == "text"]

    def full(n: dict, limit: int) -> str:
        fields = {f: truncate(n["fields"].get(f, ""), limit) for f in text_fields if n["fields"].get(f)}
        media = [f for f, r in roles.items() if r in ("word_audio", "sentence_audio", "image") and n["fields"].get(f)]
        return json.dumps({
            "idx": n["idx"], "term": n["term"], "status": n["status"], "include": n["include"],
            "duplicate": n.get("duplicate", False), "tags": n.get("tags", []), "fields": fields,
            "has_media": media, **({"image_query": n.get("image_query")} if n.get("image_query") else {}),
        }, ensure_ascii=False)

    def short(n: dict) -> str:
        return json.dumps({k: n[k] for k in ("idx", "term", "status", "include")}, ensure_ascii=False)

    def total(lines: list) -> int:
        return sum(_size(x) + 1 for x in lines)

    per_field = max(60, min(400, budget // max(1, len(notes) * max(1, len(text_fields)) * 2)))
    lines = [full(n, 1200 if n["idx"] == focus else per_field) for n in notes]
    if total(lines) > budget:
        lines = [full(n, 1200) if n["idx"] == focus else short(n) for n in notes]
    if total(lines) <= budget:
        return "\n".join(lines)
    focused = next((line for n, line in zip(notes, lines) if n["idx"] == focus), "")
    shown, used = [], total([focused]) if focused else 0
    for n, line in zip(notes, lines):
        if n["idx"] == focus:
            shown.append(focused)
        elif used + _size(line) + 1 <= budget - 100:
            shown.append(line)
            used += _size(line) + 1
    return "\n".join(shown) + f"\n({len(notes) - len(shown)} more notes not shown)"


def _history(messages: list[dict], count: int) -> str:
    """The latest messages that fit, oldest first."""
    lines: list[str] = []
    used = 0
    for i, m in enumerate(reversed([m for m in messages[-count:] if isinstance(m, dict)])):
        who = "LEARNER" if m.get("role") == "user" else "ASSISTANT"
        content = str(m.get("content") or "")
        line = f"{who}: {_cut(content, HISTORY_BYTES) if i == 0 else truncate(content, 2000)}"
        if i and used + _size(line) > HISTORY_BYTES:
            break
        lines.append(line)
        used += _size(line) + 1
    return "\n".join(reversed(lines))


def build_prompt(messages: list[dict], ctx: dict, job: pipeline.Job | None, history: int = 12) -> str:
    editor = str(ctx.get("editor") or "")
    if _size(editor) > EDITOR_BYTES:
        editor = _cut(editor, EDITOR_BYTES) + "\n…(cut: only the start of the text is shown; don't use editor_set)"
    roles = {k: v.get("role") for k, v in (job.cfg.get("fields", {}) if job else {}).items()}
    options = ctx.get("options") if isinstance(ctx.get("options"), dict) else {}
    focus = ctx.get("focus") if isinstance(ctx.get("focus"), int) else None
    return f"""You are the assistant inside AnkiScribe, a tool that turns a learner's raw word list into Anki notes.
You can change things by returning actions. Be brief and friendly in "reply" (1-3 sentences, the learner's language).

WHAT YOU CAN DO (actions):
- {{"type": "editor_set", "text": "..."}}               replace the whole editor text
- {{"type": "editor_replace", "find": "...", "replace": "..."}}   replace every occurrence of an exact string in the editor
- {{"type": "editor_append", "text": "..."}}            add lines at the end of the editor
- {{"type": "instructions_set", "text": "..."}}         set the "What should the AI do?" box
- {{"type": "option_set", "key": "...", "value": ...}}  keys: deck, model (note type), image_mode (auto|always|never),
                                                       word_audio, sentence_audio (booleans), tags (string)
- {{"type": "note_update", "idx": 3, "fields": {{"Field": "new value"}}, "tags": ["optional"]}}   edit a generated note
  (only fields listed below as text fields; keep the same HTML/furigana style; a changed sentence gets new audio automatically)
- {{"type": "note_include", "idx": [1, 2], "value": false}}   tick/untick notes for adding
- {{"type": "note_image", "idx": 3, "query": "short english image search"}}   find a different picture
- {{"type": "note_regen", "idx": 3, "what": "text" | "sentence_audio" | "word_audio"}}   rewrite a note from scratch or re-voice it
- {{"type": "bulk_add"}}      offer the learner a button to start Bulk add with the current editor text
- {{"type": "add_to_anki"}}   offer the learner a button to add the ticked notes to Anki
Never claim you added anything to Anki: you can only offer the button.
If the learner only asks a question (e.g. about a word or grammar), answer it and return no actions.
Do exactly what was asked; don't touch unrelated notes or text.

CURRENT STATE
Deck: {options.get('deck') or ''} | Note type: {options.get('model') or ''}
Options: {json.dumps({k: v for k, v in options.items() if k in OPTION_KEYS}, ensure_ascii=False)}
Field roles: {json.dumps(roles, ensure_ascii=False) if roles else '(unknown until a run starts)'}
Instructions box: {_cut(str(ctx.get('instructions') or ''), INSTRUCTIONS_BYTES) or '(empty)'}
{f'The learner is pointing at note idx {focus}.' if focus is not None else ''}

EDITOR TEXT:
<<<
{editor}
>>>

GENERATED NOTES (one JSON per line; long fields are shortened here, but your edits replace the full value;
status "dupe" = Anki already has the word, so it wasn't written and you can't change it):
{_notes_view(job, focus)}

CONVERSATION:
{_history(messages, history)}

Reply with JSON only: {{"reply": "...", "actions": [ ... ]}}"""


def run(settings: dict, messages: list[dict], ctx: dict) -> dict:
    ctx = ctx if isinstance(ctx, dict) else {}
    job = pipeline.get_job(str(ctx.get("job_id") or ""))
    history = int(settings.get("chat", {}).get("history") or 12)
    cut = _size(str(ctx.get("editor") or "")) > EDITOR_BYTES
    raw = providers.complete(settings, build_prompt(messages, ctx, job, history), timeout=300)
    plain = {"reply": raw.strip()[:2000] or "(no answer)", "actions": [], "applied": [], "undo": [], "errors": [],
             "job_id": None}
    try:
        data = extract_json(raw, ("reply", "actions"))
    except ValueError:
        return plain
    if not isinstance(data, dict) or not ({"reply", "actions"} & data.keys()):
        return plain
    actions = [a for a in data.get("actions") or [] if isinstance(a, dict)]
    applied, client, undone, errors = [], [], [], []
    for a in actions:
        t = a.get("type")
        try:
            if t == "editor_set" and cut:
                errors.append("the text is too long to rewrite whole; I can only replace or add")
            elif t in EDITOR_ACTIONS:
                client.append(a)
            elif t == "option_set":
                if a.get("key") in OPTION_KEYS:
                    client.append(a)
                elif a.get("key") in ("review_before_add", "allow_duplicates"):  # say so: the reply may claim it
                    errors.append("“Review before adding” and “Allow duplicates” are yours to switch")
            elif t in NOTE_ACTIONS:
                if not job or not job.notes:
                    errors.append("there are no notes yet")
                    continue
                idxs = a.get("idx")
                for i in idxs if isinstance(idxs, list) else [idxs]:
                    i = int(i)
                    if not 0 <= i < len(job.notes):
                        errors.append("one change pointed at a note that doesn't exist")
                        continue
                    with job.lock:
                        note = job.notes[i]
                        if note["status"] in pipeline.WAITING or note["busy"] or job.status == "adding":
                            errors.append(f"“{note['term']}” is still being worked on")
                            continue
                        if note["status"] == "dupe":  # writing it anyway is the learner's choice
                            errors.append(f"“{note['term']}” is already in Anki and wasn't written: "
                                          "press “Write anyway” on it first")
                            continue
                        before = copy.deepcopy(note)
                    errors += _note_action(job, i, t, a, settings)
                    changes = job.changes_since(before, i, *_asked(t, a))
                    undone.append({"job_id": job.id, "idx": i, "uid": before["uid"], "changes": changes})
                    applied.append({"type": t, "idx": i, "term": before["term"]})
        except Exception as e:  # one bad action must not lose the others
            errors.append(f"{t}: {e}")
    return {"reply": str(data.get("reply") or "").strip(), "actions": client, "applied": applied,
            "undo": undone, "errors": errors, "job_id": job.id if job and applied else None}


def _values(a: dict) -> dict:
    fields = a.get("fields") if isinstance(a.get("fields"), dict) else {}
    return {k: "" if v is None else str(v) for k, v in fields.items()}


def _asked(kind: str, a: dict) -> tuple[dict, list | None]:
    """The field values (as they are stored) and tags a note_update meant to write."""
    if kind != "note_update":
        return {}, None
    fields = {k: sanitize.clean(v)[0] for k, v in _values(a).items()}
    return fields, None if a.get("tags") is None else pipeline.tag_list(a["tags"])


def _note_action(job: pipeline.Job, i: int, kind: str, a: dict, settings: dict) -> list[str]:
    if kind == "note_update":
        return job.update_note(i, _values(a), a.get("tags"))
    if kind == "note_include":
        return job.update_note(i, include=bool(a.get("value")))
    if kind == "note_image":
        job.new_image(i, str(a.get("query") or ""), settings)
        return []
    return job.regen(i, str(a.get("what") or "text"), settings)


def undo(job: pipeline.Job, snapshots: list[dict]) -> dict:
    """Put back what the assistant changed, keeping what you changed since; notes of another run or
    being worked on are skipped."""
    restored = skipped = 0
    errors: list[str] = []
    kept: list[str] = []
    for snap in reversed([s for s in snapshots if isinstance(s, dict)]):
        changes = snap.get("changes")
        with job.lock:
            i = snap.get("idx")
            current = job.notes[i] if isinstance(i, int) and 0 <= i < len(job.notes) else None
            if not isinstance(changes, dict) or snap.get("job_id") != job.id or current is None \
                    or snap.get("uid") != current["uid"] or current["status"] in pipeline.WAITING \
                    or current["busy"] or job.status == "adding":
                skipped += 1
                continue
            term = current["term"]
        said, left = job.restore(i, changes)
        errors += said
        kept += [f"{name} ({term})" for name in left]
        restored += 1
    return {"restored": restored, "skipped": skipped, "errors": errors, **({"kept": kept} if kept else {})}
