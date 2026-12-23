"""Raw text -> items -> filled notes -> audio and images -> Anki.

A Job is one run. It lives in JOBS and on disk (runs.py). Writing, retrying and
adding happen one at a time and can be stopped; edits to single notes are
allowed meanwhile once a note is written.
"""

from __future__ import annotations

import copy
import html
import json
import logging
import re
import threading
import time
import traceback
import unicodedata
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager

from . import config, fieldroles, media, prompts, providers, runs, sanitize
from .anki import Anki, AnkiError, esc, esc_dupe
from .textutil import extract_json, has_content, strip_html, tts_text

MEDIA_REF = re.compile(r"ankiscribe_[0-9a-f]{16}\.[a-z0-9]{2,4}")
RATE_WAITS = (5, 20)  # seconds to wait before asking again after a rate limit
FATAL = ("not_installed", "signed_out", "usage_limit")  # the next request would fail too
CHUNK_CHARS, CHUNK_LINES, PARAGRAPH_LINES = 5000, 80, 70
WAITING = ("pending", "filling", "media")  # notes still being written
NOTE_WAIT = 120  # seconds "Add" waits for a note that is busy
IDLE = 6 * 3600  # idle runs leave memory after this (they stay on disk)
STOPPED_MEDIA = "Stopped before the audio and picture were made"
GONE = "It was deleted in Anki."
log = logging.getLogger("ankiscribe")


class RunError(Exception):
    """A request this run can't carry out."""
    status, code = 400, "bad_request"


class Busy(RunError):
    status, code = 409, "busy"


class NotFound(RunError):
    status, code = 404, "not_found"


def anki_from(settings: dict) -> Anki:
    return Anki(settings["anki"].get("url", ""), settings["anki"].get("api_key", ""))


def with_provider(settings: dict, provider: str | None, model: str | None, effort: str | None = None) -> dict:
    s = copy.deepcopy(settings)
    if provider:
        s["provider"] = provider
    cfg = s["providers"].setdefault(s["provider"], {})
    if model is not None and model != "":
        cfg["model"] = model
    if effort is not None:
        cfg["effort"] = effort
    return s


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def tag_list(value) -> list[str]:
    """Tags from a string or a list, without spaces inside."""
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value)
    if not isinstance(value, (list, tuple)):
        return []
    return [t for t in (re.sub(r"\s+", "_", str(x).strip()) for x in value if x is not None) if t]


def _str(value) -> str:
    return "" if value is None else str(value).strip()


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value or "")


def _cancelled(e: Exception) -> bool:
    """Killed by Stop, or because the program is exiting."""
    return isinstance(e, providers.ProviderError) and e.kind == "cancelled"


def _code(e: Exception) -> str:
    if isinstance(e, providers.ProviderError):
        return e.kind
    if isinstance(e, AnkiError):
        return "anki"
    if isinstance(e, media.MediaError):
        return "media"
    if isinstance(e, RunError):
        return e.code
    return "parse" if isinstance(e, ValueError) else "internal"


# ---------------------------------------------------------------- asking the AI

def _ask(settings: dict, prompt: str, schema: dict | None = None, expect: str | None = None,
         stop: threading.Event | None = None):
    """The reply as JSON. An unreadable one is asked again once; rate limits are waited out."""
    waits, reread = list(RATE_WAITS), True
    while True:
        try:
            return extract_json(providers.complete(settings, prompt, schema), expect)
        except providers.ProviderError as e:
            if e.kind == "parse" and reread:
                reread = False
            elif e.kind == "rate_limit" and waits:
                pause = waits.pop(0)
                if stop.wait(pause) if stop else time.sleep(pause):
                    raise providers.ProviderError("Stopped.", "cancelled")
            else:
                raise
        except ValueError as e:
            if not reread:
                raise providers.ProviderError(f"the AI did not return usable JSON: {e}", "parse")
            reread = False


# ---------------------------------------------------------------- splitting

def _is_heading(line: str) -> bool:
    return line.rstrip().endswith((":", "："))


def _paragraph_pieces(paragraph: str) -> list[str]:
    """A long paragraph in pieces of up to ~70 lines, each under its heading."""
    lines = paragraph.split("\n")
    if len(lines) <= PARAGRAPH_LINES and len(paragraph) <= CHUNK_CHARS:
        return [paragraph]
    out, cur, size, heading = [], [], 0, ""
    for line in lines:
        if not all(map(_is_heading, cur)) and (len(cur) >= PARAGRAPH_LINES or size + len(line) > CHUNK_CHARS):
            if _is_heading(cur[-1]):
                carry = [cur.pop()]  # a heading goes with what follows it
            else:
                carry = [heading] if heading and not _is_heading(line) else []
            out.append("\n".join(cur))
            cur, size = carry, sum(len(x) + 1 for x in carry)
        if _is_heading(line):
            heading = line
        cur.append(line)
        size += len(line) + 1
    if cur:
        out.append("\n".join(cur))
    return out


def _chunks(text: str) -> list[str]:
    """Pieces of the list small enough for one AI reply; paragraphs stay together when they fit."""
    out, cur, lines = [], "", 0
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        for piece in _paragraph_pieces(paragraph):
            count = piece.count("\n") + 1
            if cur and (len(cur) + len(piece) > CHUNK_CHARS or lines + count > CHUNK_LINES):
                out.append(cur)
                cur, lines = "", 0
            cur = f"{cur}\n\n{piece}" if cur else piece
            lines += count
    if cur.strip():
        out.append(cur)
    return out


def _halves(chunk: str) -> tuple[str, str] | None:
    """Two halves of a chunk, the second under the same heading; None if it can't be split."""
    lines = [x for x in chunk.split("\n") if x.strip()]
    body = [i for i, x in enumerate(lines) if not _is_heading(x)]
    if len(body) < 2:
        return None
    first, second = lines[: body[len(body) // 2]], lines[body[len(body) // 2]:]
    while first and _is_heading(first[-1]):
        second.insert(0, first.pop())
    heading = next((x for x in reversed(first) if _is_heading(x)), "")
    if heading and not _is_heading(second[0]):
        second.insert(0, heading)
    return "\n".join(first), "\n".join(second)


def _items(reply, chunk: str) -> list[dict]:
    """The items of a split reply, each with the line of the notes it came from."""
    found = reply.get("items") if isinstance(reply, dict) else reply
    if not isinstance(found, list):
        raise providers.ProviderError("the AI's list could not be read", "parse")
    lines = [x.strip() for x in chunk.split("\n") if x.strip()]
    out = []
    for it in found:
        if not isinstance(it, dict):
            continue
        term = _str(it.get("term"))
        if not term:
            continue
        source = _str(it.get("source"))
        if source not in lines:
            source = next((x for x in lines if source and source in x), "") or next((x for x in lines if term in x), "")
        out.append({"term": term, "hint": _str(it.get("hint")), "context": _str(it.get("context")), "source": source})
    return out


def _split_chunk(settings, chunk, instructions, model_name, stop) -> tuple[list, list, Exception | None]:
    """(items, pieces that couldn't be read, why). A cut-off reply is asked again in halves."""
    try:
        prompt = prompts.split_prompt(chunk, instructions, model_name)
        return _items(_ask(settings, prompt, prompts.SPLIT_SCHEMA, "items", stop), chunk), [], None
    except providers.ProviderError as e:
        if e.kind in FATAL or e.kind == "cancelled":
            raise
        halves = _halves(chunk) if e.kind in ("truncated", "too_long") else None
        if not halves:
            return [], [chunk], e
    a, b = (_split_chunk(settings, half, instructions, model_name, stop) for half in halves)
    return a[0] + b[0], a[1] + b[1], a[2] or b[2]


def _dedupe(items: list[dict], seen: list[dict] = ()) -> list[dict]:
    """One item per word: the same spelling is merged unless both have different hints."""
    by_term: dict = {}
    for it in seen:
        by_term.setdefault(it["term"], []).append(it)
    out: list[dict] = []
    for it in items:
        same = next((x for x in by_term.get(it["term"], [])
                     if not x.get("hint") or not it["hint"] or x["hint"] == it["hint"]), None)
        if same is None:
            out.append(it)
            by_term.setdefault(it["term"], []).append(it)
        elif any(same is x for x in out):
            for k in ("hint", "context", "source"):
                same[k] = same[k] or it[k]
    return out


def split_items(settings: dict, chunks: list[str], instructions: str, model_name: str,
                stop: threading.Event | None = None, progress=None) -> tuple[list, list, Exception | None]:
    """(items, chunks that couldn't be read, why). Raises if nothing at all could be asked."""

    def one(chunk: str):
        with providers.cancel_scope(stop):
            return _split_chunk(settings, chunk, instructions, model_name, stop)

    results: list = [None] * len(chunks)
    fatal = None
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        pending = {pool.submit(one, chunk): i for i, chunk in enumerate(chunks)}
        while pending and not fatal and not (stop and stop.is_set()):
            done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
            for fut in done:
                i = pending.pop(fut)
                try:
                    results[i] = fut.result()
                except providers.ProviderError as e:
                    if e.kind not in FATAL:
                        raise
                    fatal = e
                if progress:
                    progress(len(chunks) - len(pending), len(chunks))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    items, failed, why = [], [], fatal
    for chunk, result in zip(chunks, results):
        if result:
            items += result[0]
            failed += result[1]
            why = why or result[2]
        elif fatal:
            failed.append(chunk)
    if fatal and not items:
        raise fatal
    return _dedupe(items), failed, why


# ---------------------------------------------------------------- filling

def fill_batch(settings: dict, cfg: dict, model_name: str, items: list[dict], samples: list[dict],
               opts: dict, stop: threading.Event | None = None) -> list[dict]:
    """One entry per item: what the AI wrote, or {"error", "kind"}. Raises what concerns them all."""
    want_audio = bool(opts.get("word_audio") or opts.get("sentence_audio"))
    prompt = prompts.fill_prompt(cfg, model_name, items, samples, opts.get("instructions", ""),
                                 opts.get("image_mode", "auto"), want_audio)
    try:
        reply = _ask(settings, prompt, expect="notes", stop=stop)
    except providers.ProviderError as e:
        if e.kind not in ("truncated", "too_long") or len(items) < 2:
            raise
        half = len(items) // 2
        return (_fill_part(settings, cfg, model_name, items[:half], samples, opts, stop)
                + _fill_part(settings, cfg, model_name, items[half:], samples, opts, stop))
    notes = reply.get("notes") if isinstance(reply, dict) else reply
    by_i = {}
    for n in notes if isinstance(notes, list) else []:
        if isinstance(n, dict):
            try:
                by_i[int(n.get("i"))] = n
            except (TypeError, ValueError):
                continue
    missing = [i for i in range(len(items)) if i not in by_i]
    if missing and len(missing) < len(items):
        again = _fill_part(settings, cfg, model_name, [items[i] for i in missing], samples, opts, stop)
        by_i.update(zip(missing, again))
    return [by_i.get(i, {"error": "the AI skipped this item", "kind": "parse"}) for i in range(len(items))]


def _fill_part(settings, cfg, model_name, items, samples, opts, stop) -> list[dict]:
    """fill_batch for part of a batch: if it fails, only these items fail."""
    try:
        return fill_batch(settings, cfg, model_name, items, samples, opts, stop)
    except providers.ProviderError as e:
        if e.kind in FATAL or e.kind == "cancelled":
            raise
        return [{"error": str(e), "kind": e.kind}] * len(items)


def apply_text(cfg: dict, note: dict, ai: dict) -> None:
    """Copy AI-written text fields (and fixed values) into a note dict, safe HTML only."""
    known = note.get("known", {})
    values = ai.get("fields") or {}
    if not isinstance(values, dict):
        raise ValueError("the AI sent the fields in a form that can't be read")
    for name, f in cfg["fields"].items():
        role = f.get("role")
        if known.get(name):
            continue
        if role == "fixed":
            note["fields"][name] = f.get("value", "")
        elif role == "text":
            val = values.get(name)
            if isinstance(val, list):
                val = ", ".join(str(v) for v in val if v is not None)
            note["fields"][name] = sanitize.clean("" if val is None else str(val))[0]
    for k in ("reading", "lang", "tts_word", "tts_sentence", "image_query"):
        note[k] = _str(ai.get(k))
    note["tags"] = sorted({*note.get("tags", []), *tag_list(ai.get("tags"))})


def make_media(settings: dict, cfg: dict, note: dict, samples: list[dict], opts: dict,
               stop: threading.Event | None = None) -> list[str]:
    """Fill audio, image and pitch fields (not those in note["known"]). Returns soft errors, also
    kept per field in note["_media_errors"]."""
    fields = note["fields"]
    known = note.get("known", {})
    term = strip_html(fields.get(cfg.get("term_field", ""), "")) or note.get("term", "")
    reading_f = cfg.get("reading_field", "")
    reading = note.get("reading") or ("" if reading_f in note.get("stale", []) else strip_html(fields.get(reading_f, "")))
    lang = note.get("lang") or "ja"
    word_audio = None
    failed: dict = {}

    def stopped() -> bool:
        return stop is not None and stop.is_set()

    for name, f in cfg["fields"].items():
        role = f.get("role")
        if known.get(name) or stopped():
            continue
        try:
            result = None
            if role == "word_audio" and opts.get("word_audio", True):
                if word_audio is None:
                    spoken = note.get("tts_word") or reading or term
                    word_audio = (media.tts(settings, spoken, lang) if note.get("word_audio_skip_local")
                                  else _word_audio(settings, term, reading, spoken, lang))
                result = word_audio
                fields[name] = f"[sound:{result['file']}]"
            elif role == "sentence_audio" and opts.get("sentence_audio", True):
                text = note.get("tts_sentence") or tts_text(fields.get(cfg.get("sentence_field", ""), ""))
                if text:
                    result = media.tts(settings, text, lang)
                    fields[name] = f"[sound:{result['file']}]"
            elif role == "image" and opts.get("image_mode", "auto") != "never":
                query = note.get("image_query") or (term if opts.get("image_mode") == "always" else "")
                if query:
                    result = media.make_image(settings, query, f"{term}: {query}")
                    fields[name] = f'<img src="{result["file"]}">'
            if result:
                note.setdefault("media", {})[name] = result
        except Exception as e:  # one field's trouble stays on that field
            if not isinstance(e, media.MediaError):
                traceback.print_exc()
            failed[name] = str(e) or type(e).__name__

    pitch_fields = [n for n, f in cfg["fields"].items() if f.get("role") == "pitch" and not known.get(n)]
    if pitch_fields and not stopped():
        pitch = word_audio.get("pitch") if word_audio else None
        if word_audio is None and term and media.normalise_lang(lang) == "ja" \
                and settings["audio"].get("word_source") != "tts":
            try:
                pitch = media.local_pitch(settings, term, reading)
            except Exception:
                traceback.print_exc()
        if pitch is not None:
            for name in pitch_fields:
                fields[name] = fieldroles.pitch_value(pitch, samples, name)
    note["_media_errors"] = failed
    return [f"{name}: {why}" for name, why in failed.items()]


def _word_audio(settings: dict, term: str, reading: str, spoken: str, lang: str) -> dict:
    src = settings["audio"].get("word_source", "local_then_tts")
    if src in ("local_then_tts", "local") and media.normalise_lang(lang) == "ja":
        got = media.local_word_audio(settings, term, reading)
        if got:
            return got
        if src == "local":
            raise media.MediaError("no recording on the local audio server")
    return media.tts(settings, spoken, lang)


def media_files(note: dict) -> set[str]:
    return set(MEDIA_REF.findall(" ".join(note["fields"].values())))


def _store_media(anki, names, stored: dict) -> dict:
    """Copy cache files into Anki's media folder. Returns {old name: new name} for any Anki renamed."""
    for name in names:
        if name not in stored:
            stored[name] = anki.store_media(name, media.b64_of(name)) or name
    return {name: stored[name] for name in names if stored[name] != name}


def _renamed(fields: dict, renames: dict) -> dict:
    for old, new in renames.items():
        fields = {k: v.replace(old, new) for k, v in fields.items()}
    return fields


def duplicates_of(anki, model: str, fields: dict) -> list[int]:
    """Anki notes of this type with the same first field (what Anki calls a duplicate)."""
    first = next(iter(fields.values()), "")
    return anki.find_notes(f'"dupe:{anki.model_id(model)},{esc_dupe(first)}"')


def _error_text(errors: dict) -> str:
    return "; ".join(f"{name}: {why}" for name, why in errors.items())


# ---------------------------------------------------------------- jobs

def _new_note(idx: int, item: dict, names) -> dict:
    return {
        "idx": idx, "uid": uuid.uuid4().hex[:8], "v": 0,
        "term": item.get("term", ""), "hint": item.get("hint", ""), "context": item.get("context", ""),
        "source": item.get("source", ""), "fields": {f: "" for f in names}, "tags": [], "media": {},
        "status": "pending", "error": "", "include": True, "duplicate": False, "cant_add": "", "busy": "",
        "stale": [], "note_id": None, "filled_existing": False, "reading": "", "lang": "", "tts_word": "",
        "tts_sentence": "", "image_query": "", "image_skip": 0, "image_picked": False,
    }


def public_note(note: dict) -> dict:
    return {k: v for k, v in note.items() if not k.startswith("_")}


def _ai_of(settings: dict) -> dict:
    name = settings.get("provider") or "claude_cli"
    cfg = settings.get("providers", {}).get(name, {})
    return {"provider": name, "model": cfg.get("model", ""), "effort": cfg.get("effort", "")}


class Job:
    SAVED = ("id", "kind", "created", "updated", "version", "status", "stopped", "message", "error", "error_code",
             "text", "opts", "ai", "cfg", "samples", "total", "added", "failed_parts", "notes", "fill_ids")
    # a note's values besides its fields that undo can put back, and the type each must have
    UNDONE = {"term": str, "reading": str, "tts_word": str, "tts_sentence": str, "image_query": str,
              "image_skip": int, "image_picked": bool, "_term_edited": bool, "word_changed": bool}
    INCLUDE_FLAGS = ("_user_include", "_dup_auto", "_sys_off")  # why a note is ticked or not

    def __init__(self, settings: dict | None, text: str, opts: dict, kind: str = "write", fill_ids=()):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind  # "write" (from a list) or "fill" (mined cards already in Anki)
        self.settings = settings  # of the current operation; never saved
        self.ai = _ai_of(settings) if settings else {}
        self.text = text
        self.opts = opts
        self.fill_ids = list(fill_ids)
        # starting, splitting, filling, ready, adding, done, stopped, error
        self.status = "starting"
        self.message = self.error = self.error_code = ""
        self.stopped = self.stopping = False
        self.notes: list[dict] = []
        self.failed_parts: list[str] = []
        self.cfg: dict = {}
        self.samples: list[dict] = []
        self.total = self.added = 0
        self.created = self.updated = time.time()
        self.version = 1
        self.lock = threading.RLock()
        self.deleted = False
        self._op = ""  # run, retry or add
        self._stop = threading.Event()
        self._fatal = self._problem = None  # of the current operation
        self._note_locks: dict = {}
        self._queued: dict = {}  # idx -> media work waiting for that note
        self._write_lock = threading.Lock()
        self._timer = None
        self._saved, self._saved_at = 0, 0.0

    # ---- state

    def record(self) -> dict:
        return {"format": runs.FORMAT, **{k: getattr(self, k) for k in self.SAVED}}

    @classmethod
    def load(cls, record: dict) -> "Job":
        job = cls(None, record.get("text", ""), record.get("opts") or {}, record.get("kind", "write"))
        for k in cls.SAVED:
            if k in record:
                setattr(job, k, record[k])
        job.notes = [{**_new_note(i, {}, ()), **n} for i, n in enumerate(job.notes)]
        job._saved = job.version
        return job

    def persist(self, now: bool = True) -> None:
        """Save the run; `now=False` (while writing) at most once a second."""
        with self.lock:
            if self.deleted:
                return
            delay = self._saved_at + 1 - time.monotonic()
            if not now and delay > 0:
                if self._timer is None:
                    self._timer = threading.Timer(delay, self.persist)
                    self._timer.daemon = True
                    self._timer.start()
                return
        with self._write_lock:
            with self.lock:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                if self.deleted or self.version <= self._saved:
                    return
                version, data = self.version, json.dumps(self.record(), ensure_ascii=False)
            try:
                runs.write(self.id, data)
                self._saved = version
            except OSError as e:
                log.warning("can't save run %s: %s", self.id, e)
            self._saved_at = time.monotonic()

    def _touch(self, *notes) -> None:
        """Mark a change (lock held): pollers see it by version."""
        self.version += 1
        self.updated = time.time()
        for n in notes:
            n["v"] = self.version

    def set(self, **kw) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            self._touch()

    def busy(self) -> bool:
        with self.lock:
            return bool(self._op) or any(self._queued.values())

    def snapshot(self, since: int | None = None) -> dict:
        """The run for the page; with `since`, only the notes changed after that version."""
        with self.lock:
            partial = since is not None and 0 <= since <= self.version
            fields = self.cfg.get("fields", {})
            data = {
                "id": self.id, "kind": self.kind, "title": runs.title(self.kind, self.opts, self.text, self.notes),
                "status": self.status, "stopped": self.stopped, "stopping": self.stopping, "message": self.message,
                "error": self.error, "error_code": self.error_code, "total": self.total, "added": self.added,
                "failed_parts": len(self.failed_parts), "version": self.version, "partial": partial,
                "created": self.created, "updated": self.updated, "opts": self.opts, "ai": self.ai,
                "fields": list(fields), "roles": {k: v.get("role") for k, v in fields.items()},
                "term_field": self.cfg.get("term_field", ""), "sentence_field": self.cfg.get("sentence_field", ""),
                "notes": [public_note(n) for n in self.notes if not partial or n["v"] > since],
            }
            if not partial:
                data["text"] = self.text
            return copy.deepcopy(data)

    def note_view(self, idx: int) -> dict:
        with self.lock:
            return copy.deepcopy(public_note(self._note(idx)))

    def summary(self) -> dict:
        with self.lock:
            return runs.summary(self.record())

    def _note(self, idx: int) -> dict:
        if not 0 <= idx < len(self.notes):
            raise NotFound("no such note")
        return self.notes[idx]

    def _check_free(self, note: dict) -> None:
        if note["status"] in WAITING:
            raise Busy("that note is still being written")
        if self._op == "add":
            raise Busy("the notes are being added: wait until that is done")

    def _settings(self, settings: dict | None = None) -> dict:
        """What a new operation runs with: the saved settings, with this run's AI."""
        ai = self.ai or {}
        return settings or with_provider(config.load(), ai.get("provider"), ai.get("model"), ai.get("effort"))

    def _role_fields(self, *roles: str) -> list[str]:
        return [f for f, c in self.cfg.get("fields", {}).items() if c.get("role") in roles]

    def _written(self) -> int:
        return sum(1 for n in self.notes if n["status"] in ("ready", "added", "failed"))

    def _ready_message(self) -> str:
        """"3 of 4 notes ready." and how many words weren't written because Anki has them."""
        dupes = sum(1 for n in self.notes if n["status"] == "dupe")
        wanted = len(self.notes) - dupes
        if not wanted:
            words = "that word is" if dupes == 1 else f"all {dupes} words are"
            return f"Nothing new to write: {words} already in Anki."
        already = f" {dupes} already in Anki, not written." if dupes else ""
        return f"{self._written()} of {plural(wanted, 'note')} ready.{already}"

    def _check_written(self, note: dict) -> None:
        if note["status"] == "dupe":
            raise RunError(f"“{note['term']}” is already in Anki and wasn't written: press “Write anyway” first")

    # ---- operations

    def _begin(self, op: str) -> threading.Event:
        with self.lock:
            if self._op:
                raise Busy("this run is busy: wait for it to finish, or press Stop")
            self._op, self._stop = op, threading.Event()
            self.stopping = self.stopped = False
            self.error = self.error_code = ""
            self._fatal = self._problem = None
            self._touch()
            return self._stop

    def _end(self) -> None:
        with self.lock:
            self._op = ""
            self.stopping = False
            self._touch()

    def cancel(self) -> None:
        with self.lock:
            if not self._op:
                return
            self._stop.set()
            self.stopping, self.message = True, "Stopping…"
            self._touch()

    def _wind_down(self, reason: str = "") -> None:
        """Whatever is still waiting ends here (lock held)."""
        changed = []
        for n in self.notes:
            if n["status"] in ("pending", "filling"):
                n.update(status="stopped", include=False, _sys_off=True, error=reason)
                changed.append(n)
            elif n["status"] == "media":
                n.update(status="ready", error=reason or STOPPED_MEDIA, _media_cut=True, _media_errors={})
                changed.append(n)
        if changed:
            self._touch(*changed)

    def _stopped(self) -> None:
        with self.lock:
            self._wind_down()
            self.stopped = True
            if self.notes:
                wanted = sum(1 for n in self.notes if n["status"] != "dupe")
                self.status, self.message = "ready", f"Stopped: {self._written()} of {wanted} written."
            else:
                self.status, self.message = "stopped", "Stopped."
            self._touch()

    def _fail(self, e: Exception, stop: threading.Event) -> None:
        if not isinstance(e, (providers.ProviderError, AnkiError, RunError, media.MediaError)):
            traceback.print_exc()
        if stop.is_set():
            return self._stopped()
        if _cancelled(e):
            return  # exiting: leave it as it is, the next start shows it was interrupted
        with self.lock:
            self.error, self.error_code = str(e), _code(e)
            if self.notes:  # a run with notes stays usable
                self._wind_down(str(e))
                self.status, self.message = "ready", self._ready_message()
            else:
                self.status, self.message = "error", str(e)
            self._touch()

    # ---- writing

    def run(self, stop: threading.Event | None = None) -> None:
        """Write the run: read the list, write the notes, make media, check duplicates."""
        stop = stop or self._begin("run")
        try:
            self._run_fill(stop) if self.kind == "fill" else self._run_write(stop)
        except Exception as e:  # report every failure to the page
            self._fail(e, stop)
        finally:
            self._end()
            self.persist()
        self._auto_add(stop)

    def _auto_add(self, stop: threading.Event) -> None:
        if self.kind != "write" or stop.is_set() or self.opts.get("review_before_add", True):
            return
        chosen = [n["idx"] for n in self.notes if n["include"] and n["status"] == "ready"]
        if chosen:
            try:
                self.add(chosen, {})
            except RunError as e:
                self.set(error=str(e), error_code=e.code)

    def _progress(self, done: int, total: int) -> None:
        if total > 1:
            self.set(message=f"Reading your notes… ({done} of {total})")

    def _run_write(self, stop: threading.Event) -> None:
        anki = anki_from(self.settings)
        model = self.opts["model"]
        fields = anki.fields(model)
        self.samples = anki.samples(model, self.opts.get("deck", ""))
        self.cfg = fieldroles.merged(fields, self.samples, self.settings["note_types"].get(model))
        self.set(status="splitting", message="Reading your notes…")
        self.persist()
        items, failed, why = split_items(self.settings, _chunks(self.text), self.opts.get("instructions", ""),
                                         model, stop, self._progress)
        if stop.is_set():
            return self._stopped()
        if not items:
            raise why or providers.ProviderError("the AI found nothing to make cards from")
        with self.lock:
            self.notes = [_new_note(i, it, fields) for i, it in enumerate(items)]
            self.total, self.failed_parts = len(items), failed
            self._touch(*self.notes)
        new = self._skip_known(anki, self.notes)
        self.set(status="filling", message=f"Writing {plural(len(new), 'note')}…" if new else "Nothing new to write…")
        self.persist()
        self._write(new, [], stop)
        self._finish_writing(anki, stop, why)

    def _skip_known(self, anki, notes: list) -> list[int]:
        """Before writing: a word Anki already has isn't written (unless duplicates are allowed); it
        waits for "Write anyway". Returns the notes to write."""
        first = next(iter(self.cfg.get("fields", {})), "")
        if not self.opts.get("allow_duplicates") and first and first == self.cfg.get("term_field"):
            asked = [(n, {first: html.escape(n["term"], quote=False)}) for n in notes if n["term"]]
            try:
                results = anki.can_add([self._anki_note({"fields": f, "tags": []}, check_only=True)
                                        for _, f in asked])
                known = [(n, f, ids) for (n, f), r in zip(asked, results)
                         if not r.get("canAdd") and "duplicate" in str(r.get("error") or "").lower()
                         and (ids := duplicates_of(anki, self.opts["model"], f))]  # an old AnkiConnect can't say why
            except AnkiError:
                known = []  # the check after writing still marks them
            gaps = self._with_gaps(anki, [max(ids) for _, _, ids in known])
            with self.lock:
                for n, f, ids in known:
                    n.update(status="dupe", duplicate=True, include=False, _dup_auto=True, fields={**n["fields"], **f},
                             gaps=max(ids) in gaps)
                self._touch(*(n for n, _, _ in known))
        return [n["idx"] for n in notes if n["status"] == "pending"]

    def _with_gaps(self, anki, ids: list[int]) -> set[int]:
        """Which of these Anki notes have empty fields a run would fill."""
        wanted = [f for f, c in self.cfg.get("fields", {}).items()
                  if c.get("role") == "text" or c.get("role") in ("word_audio", "sentence_audio") and self.opts.get(c["role"])
                  or c.get("role") == "image" and self.opts.get("image_mode") == "always"]
        try:
            infos = anki.notes_info(ids) if ids else []
        except AnkiError:
            return set()
        return {info["noteId"] for info in infos if info and any(
            f in info.get("fields", {}) and not has_content(info["fields"][f].get("value", "")) for f in wanted)}

    def _run_fill(self, stop: threading.Event) -> None:
        anki = anki_from(self.settings)
        model = self.opts["model"]
        fields = anki.fields(model)
        self.samples = anki.samples(model, self.opts.get("deck", ""), exclude=self.fill_ids)
        self.cfg = fieldroles.merged(fields, self.samples, self.settings["note_types"].get(model))
        self.set(status="splitting", message="Reading your cards…")
        term_f = self.cfg.get("term_field", "")
        notes = []
        for info in anki.notes_info(self.fill_ids):
            if not info or not info.get("fields") or info.get("modelName", model) != model:
                continue
            current = {f: (info["fields"].get(f) or {}).get("value", "") for f in fields}
            term = strip_html(current.get(term_f, ""))
            if term:
                note = _new_note(len(notes), {"term": term}, fields)
                note.update(fields=dict(current), before=current, note_id=info.get("noteId"),
                            _anki={"fields": dict(current), "tags": list(info.get("tags", []))})
                notes.append(note)
        if stop.is_set():
            return self._stopped()
        if not notes:
            raise RunError(f"none of those cards can be filled: they need a word in “{term_f}”")
        with self.lock:
            self.notes, self.total = notes, len(notes)
            self.status, self.message = "filling", f"Writing {plural(len(notes), 'note')}…"
            self._touch(*notes)
        self.persist()
        self._write(range(len(notes)), [], stop)
        self._finish_writing(anki, stop)

    def _write(self, rewrite, redo, stop: threading.Event) -> None:
        """Ask the AI for the notes in `rewrite`, then their media; redo missing media for `redo`."""
        size = max(1, int(self.opts.get("batch_size") or 8))
        rewrite = list(rewrite)
        batches = [rewrite[i:i + size] for i in range(0, len(rewrite), size)]
        ai_pool = ThreadPoolExecutor(max_workers=max(1, int(self.opts.get("concurrency") or 3)))
        media_pool = ThreadPoolExecutor(max_workers=4)
        try:
            ai = {ai_pool.submit(self._fill, b, stop) for b in batches}
            making = {media_pool.submit(self._media, i, stop, True) for i in redo}
            while (ai or making) and not stop.is_set():  # don't wait for anything once stopped
                done, _ = wait(ai | making, timeout=0.2, return_when=FIRST_COMPLETED)
                for fut in done:
                    if fut in ai:
                        ai.discard(fut)
                        making |= {media_pool.submit(self._media, i, stop) for i in fut.result()}
                    else:
                        making.discard(fut)
                        fut.result()
        finally:
            ai_pool.shutdown(wait=False, cancel_futures=True)
            media_pool.shutdown(wait=False, cancel_futures=True)

    def _kept(self, n: dict) -> dict:
        """Fields writing must not touch: what the card had in Anki, or what you edited."""
        kept = {f: n["fields"][f] for f in n.get("_edited", []) if f in n["fields"]}
        if self.kind == "fill":
            before = n.get("before", {})
            fixed = set(self._role_fields("fixed"))
            return kept | {f: before.get(f, "") for f in n["fields"] if f in fixed or has_content(before.get(f, ""))}
        term_f = self.cfg.get("term_field", "")
        if n.get("_term_edited") and term_f in n["fields"]:
            kept[term_f] = n["fields"][term_f]
        return kept

    def typed(self, idx: int) -> list[str]:
        """What "Write this note again" keeps because you typed it."""
        with self.lock:
            n = self._note(idx)
            return [f for f in n.get("_edited", []) if has_content(n["fields"].get(f, ""))]

    def _item(self, n: dict, kept: dict) -> dict:
        """What the AI is told about one note."""
        item = {k: n.get(k, "") for k in ("term", "hint", "context")}
        known = {k: strip_html(v)[:300] or "(media)" for k, v in kept.items() if has_content(v)}
        if known:
            item["known"] = known
        return item

    def _fill(self, batch: list[int], stop: threading.Event) -> list[int]:
        with self.lock:
            if stop.is_set():
                return []
            notes = [self.notes[i] for i in batch]
            if self._fatal:
                for n in notes:
                    n.update(status="stopped", include=False, _sys_off=True, error=str(self._fatal))
                self._touch(*notes)
                return []
            items = [self._item(n, self._kept(n)) for n in notes]
            for n in notes:
                n.update(status="filling", error="")
            self._touch(*notes)
        try:
            with providers.cancel_scope(stop):
                results = fill_batch(self.settings, self.cfg, self.opts["model"], items, self.samples, self.opts, stop)
        except Exception as e:
            if not isinstance(e, providers.ProviderError):
                traceback.print_exc()
            with self.lock:
                if stop.is_set() or _cancelled(e):
                    return []
                fatal = isinstance(e, providers.ProviderError) and e.kind in FATAL
                if fatal:
                    self._fatal = e
                self._problem = (str(e), _code(e))
                for n in notes:
                    n.update(status="stopped" if fatal else "error", error=str(e), include=False, _sys_off=True)
                self._touch(*notes)
            self.persist(now=False)
            return []
        done = []
        with self.lock:
            if stop.is_set():
                return []
            for i, n, ai in zip(batch, notes, results):
                try:
                    if ai.get("error"):
                        raise providers.ProviderError(ai["error"], ai.get("kind", "other"))
                    kept = self._kept(n)
                    n["known"] = dict.fromkeys(kept, True)
                    apply_text(self.cfg, n, ai)
                except Exception as e:  # this note's problem, not the run's
                    self._problem = (str(e), _code(e))
                    n.update(status="error", error=str(e), include=False, _sys_off=True)
                    continue
                finally:
                    n.pop("known", None)
                n["tags"] = sorted({*n["tags"], *tag_list(self.opts.get("tags", ""))})
                n["stale"] = [f for f in n["stale"] if f in kept]
                n["word_changed"] = bool(n.get("word_changed") and n["stale"])
                if n.pop("_sys_off", False) and not n.get("_user_include"):
                    n["include"] = True  # a retry of a failed or stopped note
                n["status"] = "media"
                done.append(i)
            self._touch(*notes)
        self.persist(now=False)
        return done

    def _media(self, idx: int, stop: threading.Event, only_missing: bool = False) -> None:
        with self.lock:
            if stop.is_set():
                return
            note = copy.deepcopy(self.notes[idx])
            known = dict.fromkeys(self._kept(note), True)
        if only_missing:  # a retry: keep the media that worked
            failed = note.get("_media_errors") or {}
            known.update({f: True for f, v in note["fields"].items() if has_content(v) and f not in failed})
        note["known"] = known
        try:
            make_media(self.settings, self.cfg, note, self.samples, self.opts, stop)
        except Exception as e:
            traceback.print_exc()
            note["_media_errors"] = {"media": str(e)}
        with self.lock:
            if stop.is_set():
                return
            n = self.notes[idx]
            n["fields"], n["media"] = note["fields"], note.get("media", {})
            n["_media_errors"] = note.get("_media_errors", {})
            n.pop("_media_cut", None)
            n.update(status="ready", error=_error_text(n["_media_errors"]))
            self._touch(n)
        self.persist(now=False)

    def _finish_writing(self, anki, stop: threading.Event, why: Exception | None = None) -> None:
        if stop.is_set():
            self._stopped()
        if self.kind == "fill":
            self._untick_unfilled()
        else:
            self._check_duplicates(anki)
        if stop.is_set():
            return
        with self.lock:
            written = self._written()
            self.status, self.message = "ready", self._ready_message()
            if self.notes and all(n.get("error") == runs.NOTHING for n in self.notes):  # a fill run
                self.message = f"Nothing to fill on {'this card' if len(self.notes) == 1 else 'these cards'}."
            if self.failed_parts:
                self.message += f" {plural(len(self.failed_parts), 'part')} of your list couldn't be read"
                self.message += f": {why}" if why else "."
            if self._fatal:
                self.error, self.error_code = str(self._fatal), self._fatal.kind
            elif not written and self._problem:
                self.error, self.error_code = self._problem
            self._touch()

    def _untick_unfilled(self) -> None:
        with self.lock:
            changed = []
            for n in self.notes:
                before = n.get("before", {})
                if n["status"] == "ready" and not any(
                        has_content(v) and not has_content(before.get(f, "")) for f, v in n["fields"].items()):
                    n.update(status="error", include=False, _sys_off=True, error=n["error"] or runs.NOTHING)
                    changed.append(n)
            if changed:
                self._touch(*changed)

    def _anki_note(self, n: dict, check_only: bool = False) -> dict:
        allow = not check_only and bool(self.opts.get("allow_duplicates") or n.get("duplicate"))
        return {
            "deckName": self.opts.get("deck", ""),
            "modelName": self.opts["model"],
            "fields": dict(n["fields"]),
            "tags": list(n.get("tags", [])),
            "options": {"allowDuplicate": allow, "duplicateScope": "collection"},
        }

    def _check_duplicates(self, anki, only: list | None = None) -> None:
        """Mark what Anki won't take: duplicates are unticked unless you allow them."""
        if self.kind == "fill":
            return
        with self.lock:
            notes = [n for n in (self.notes if only is None else only) if n["status"] in ("ready", "failed")]
            payload = [self._anki_note(n, check_only=True) for n in notes]
        if not notes:
            return
        try:
            results = anki.can_add(payload)
        except AnkiError:
            return
        with self.lock:
            allow = bool(self.opts.get("allow_duplicates"))
            for n, r in zip(notes, results):
                why = "" if r.get("canAdd") else str(r.get("error") or "Anki refused it")
                duplicate = "duplicate" in why.lower()
                n["duplicate"], n["cant_add"] = duplicate, "" if duplicate else why
                if n.get("_user_include"):
                    continue
                if why:
                    n.update(include=allow and duplicate, _dup_auto=True)
                elif n.pop("_dup_auto", False):
                    n["include"] = True
            self._touch(*notes)

    # ---- retry

    def begin_retry(self, settings: dict | None = None) -> tuple[dict, threading.Event]:
        """Mark what failed or was stopped as waiting; returns the plan for finish_retry."""
        with self.lock:
            if self._op:
                raise Busy("this run is busy: wait for it to finish, or press Stop")
            restart = not self.notes and self.status in ("error", "stopped")
            rewrite = [n["idx"] for n in self.notes if n["status"] in ("error", "stopped")]
            redo = [n["idx"] for n in self.notes
                    if n["status"] == "ready" and (n.get("_media_errors") or n.get("_media_cut"))]
            parts = list(self.failed_parts)
            if not (restart or rewrite or redo or parts):
                raise RunError("nothing to retry")
            stop = self._begin("retry")
            self.settings = self._settings(settings)
            self.ai = _ai_of(self.settings)
            for i in rewrite:
                self.notes[i].update(status="pending", error="")
            for i in redo:
                self.notes[i].update(status="media")
            self.status = "starting" if restart else "filling"
            self.message = "Starting over…" if restart else "Trying again…"
            self._touch(*(self.notes[i] for i in rewrite + redo))
        self.persist()
        return {"restart": restart, "rewrite": rewrite, "redo": redo, "parts": parts}, stop

    def finish_retry(self, plan: dict, stop: threading.Event) -> None:
        try:
            if plan["restart"]:
                self._run_fill(stop) if self.kind == "fill" else self._run_write(stop)
            else:
                rewrite, why = list(plan["rewrite"]), None
                if plan["parts"]:
                    new, why = self._reread(plan["parts"], stop)
                    rewrite += new
                if not stop.is_set():
                    self._write(rewrite, plan["redo"], stop)
                self._finish_writing(anki_from(self.settings), stop, why)
        except Exception as e:
            self._fail(e, stop)
        finally:
            self._end()
            self.persist()
        if plan["restart"]:
            self._auto_add(stop)

    def _reread(self, parts: list[str], stop: threading.Event) -> tuple[list[int], Exception | None]:
        """Read the parts of the list that failed; returns the new notes."""
        self.set(status="splitting", message="Reading the rest of your list…")
        items, failed, why = split_items(self.settings, parts, self.opts.get("instructions", ""),
                                         self.opts["model"], stop, self._progress)
        if stop.is_set():
            return [], None
        with self.lock:
            new = _dedupe(items, [{"term": n["term"], "hint": n["hint"]} for n in self.notes])
            first = len(self.notes)
            self.notes += [_new_note(first + k, it, self.cfg.get("fields", {})) for k, it in enumerate(new)]
            self.total, self.failed_parts = len(self.notes), failed
            self._touch(*self.notes[first:])
        write = self._skip_known(anki_from(self.settings), self.notes[first:])
        self.set(status="filling", message=f"Writing {plural(len(write), 'more note')}…")
        self.persist()
        return write, why

    # ---- destination and adding

    def set_destination(self, deck: str | None = None, tags=None, allow_duplicates: bool | None = None) -> None:
        """Deck, run tags and "allow duplicates", applied to the notes not added yet."""
        with self.lock:
            if self._op == "add":
                raise Busy("the notes are being added: wait until that is done")
            moved, changed, different = False, [], False
            write = self.kind == "write"
            if write and deck and str(deck) != self.opts.get("deck"):
                self.opts["deck"] = str(deck)
                moved = different = True
            if tags is not None:
                old, new = set(tag_list(self.opts.get("tags", ""))), set(tag_list(tags))
                if old != new:
                    self.opts["tags"] = tags if isinstance(tags, str) else " ".join(tag_list(tags))
                    different = True
                    for n in self.notes:
                        if n["status"] != "added":
                            n["tags"] = sorted((set(n["tags"]) - (old - new)) | (new - old))
                            changed.append(n)
            if write and allow_duplicates is not None \
                    and bool(allow_duplicates) != bool(self.opts.get("allow_duplicates")):
                self.opts["allow_duplicates"] = bool(allow_duplicates)
                different = True
                for n in self.notes:
                    if n["duplicate"] and n.get("_dup_auto") and not n.get("_user_include") and n["status"] != "added":
                        n["include"] = bool(allow_duplicates)
                        changed.append(n)
            if not different:
                return
            self._touch(*changed)
        if moved:  # "duplicate" is checked against the whole collection, but the deck may matter later
            self._check_duplicates(anki_from(self._settings()))
        self.persist()

    def add(self, indexes: list[int], edits: dict, deck=None, tags=None, allow_duplicates=None) -> None:
        """Add the chosen notes to Anki (a fill run updates them there instead)."""
        chosen, stop = self.begin_add(indexes, deck, tags, allow_duplicates)
        self.finish_add(chosen, edits, stop)

    def begin_add(self, indexes: list[int], deck=None, tags=None,
                  allow_duplicates=None) -> tuple[list[int], threading.Event]:
        with self.lock:
            if self._op or self.status in ("starting", "splitting", "filling", "adding"):
                raise Busy("can't add yet: the run is still working")
        fill = self.kind == "fill"
        self.set_destination(None if fill else deck, tags, None if fill else allow_duplicates)
        with self.lock:
            chosen = sorted({i for i in indexes
                             if 0 <= i < len(self.notes) and self.notes[i]["status"] in ("ready", "failed")})
            if not chosen:
                raise RunError("no notes are selected")
            stop = self._begin("add")
            self.settings = self._settings()
            verb = "Updating" if fill else "Adding"
            self.status, self.message = "adding", f"{verb} {plural(len(chosen), 'note')} in Anki…"
        self.persist()
        return chosen, stop

    def finish_add(self, chosen: list[int], edits: dict, stop: threading.Event) -> None:
        try:
            for key, e in (edits or {}).items():
                i = int(key)
                if 0 <= i < len(self.notes) and isinstance(e, dict):
                    self._edit(i, e.get("fields"), e.get("tags"), None, None)
            anki = anki_from(self.settings)
            stored: dict = {}
            for i in chosen:
                if stop.is_set():
                    break
                with self._settled(i, stop) as free:
                    if free:
                        self._update_one(anki, i, stored) if self.kind == "fill" else self._add_one(anki, i, stored)
                    elif not stop.is_set():
                        with self.lock:
                            self.notes[i].update(status="failed", error="it was busy for too long: try again")
                            self._touch(self.notes[i])
                with self.lock:
                    self.added = sum(1 for n in self.notes if n["status"] == "added")
                self.persist()
        except Exception as e:
            traceback.print_exc()
            self.set(error=str(e), error_code=_code(e))
        finally:
            with self.lock:
                added = sum(1 for i in chosen if self.notes[i]["status"] == "added")
                failed = sum(1 for i in chosen if self.notes[i]["status"] == "failed")
                self.added = sum(1 for n in self.notes if n["status"] == "added")
                if stop.is_set() and added + failed < len(chosen):
                    self.status, self.stopped = "ready", True
                    self.message = f"Stopped after adding {added} of {len(chosen)}."
                else:
                    self.status = "done"
                    where = "in Anki" if self.kind == "fill" else f"to “{self.opts.get('deck', '')}”"
                    self.message = f"{'Updated' if self.kind == 'fill' else 'Added'} {plural(added, 'note')} {where}."
                    if failed:  # say why, if it is one reason for all of them
                        reasons = {self.notes[i]["error"] for i in chosen if self.notes[i]["status"] == "failed"}
                        why = f": {reasons.pop()}" if len(reasons) == 1 else " (the cards say why)."
                        if not added:
                            self.message = f"Nothing was {'updated' if self.kind == 'fill' else 'added'}{why}"
                        else:
                            self.message += f" {failed} failed{why}"
            self._end()
            self.persist()

    def _add_one(self, anki, idx: int, stored: dict) -> None:
        with self.lock:
            n = self.notes[idx]
            if n["status"] not in ("ready", "failed"):
                return
        try:
            renames = _store_media(anki, media_files(n), stored)
            with self.lock:
                n["fields"] = _renamed(n["fields"], renames)
                payload = self._anki_note(n)
            note_id = anki.call("addNote", note=payload)
            if not note_id:
                raise AnkiError("Anki did not add the note")
            with self.lock:
                n.update(status="added", note_id=note_id, error="", _media_errors={}, gone=False,
                         _anki={"fields": payload["fields"], "tags": payload["tags"]})
                self._touch(n)
        except (AnkiError, media.MediaError) as e:
            with self.lock:
                n.update(status="failed", error=str(e))
                if "duplicate" in str(e).lower():
                    n.update(duplicate=True, include=False, _dup_auto=True)
                    n.pop("_user_include", None)
                self._touch(n)

    def _update_one(self, anki, idx: int, stored: dict) -> None:
        """A fill run: put what was written into the fields still empty in Anki."""
        with self.lock:
            n = self.notes[idx]
            if n["status"] not in ("ready", "failed"):
                return
        try:
            info = (anki.notes_info([n["note_id"]]) or [None])[0]
            if not info or not info.get("fields"):
                raise AnkiError("that note is no longer in Anki")
            current = {f: v.get("value", "") for f, v in info["fields"].items()}
            before = n.get("before", {})
            new = {f: v for f, v in n["fields"].items()
                   if f in current and has_content(v) and not has_content(before.get(f, ""))}
            push = {f: v for f, v in new.items() if not has_content(current[f])}
            theirs = {f: current[f] for f, v in new.items() if f not in push and _nfc(current[f]) != _nfc(v)}
            push = _renamed(push, _store_media(anki, set(MEDIA_REF.findall(" ".join(push.values()))), stored))
            if push:
                anki.update_fields(n["note_id"], push)
            if n["tags"]:
                anki.add_tags([n["note_id"]], n["tags"])
            tags = sorted({*info.get("tags", []), *n["tags"]})
            with self.lock:
                # show what Anki has now for everything that wasn't written, so the page matches the
                # baseline below and a later edit of another field can't put an old value back
                n["fields"] = {f: push.get(f, current.get(f, v)) for f, v in n["fields"].items()}
                n.update(status="added", filled_existing=True, tags=tags, _media_errors={},
                         error="; ".join(f"“{f}” was filled in Anki meanwhile, not overwritten" for f in theirs),
                         _anki={"fields": {**current, **push}, "tags": tags})
                self._touch(n)
        except (AnkiError, media.MediaError) as e:
            with self.lock:
                n.update(status="failed", error=str(e))
                self._touch(n)

    # ---- one note

    def _note_lock(self, idx: int) -> threading.Lock:
        with self.lock:
            return self._note_locks.setdefault(idx, threading.Lock())

    @contextmanager
    def _working(self, idx: int, label: str):
        """One piece of slow work on a note at a time; its "busy" says which."""
        with self.lock:
            n = self.notes[idx]
            self._queued.setdefault(idx, []).append(label)
            n["busy"] = n["busy"] or label
            self._touch(n)
        lock = self._note_lock(idx)
        lock.acquire()
        try:
            with self.lock:
                self.notes[idx]["busy"] = label
                self._touch(self.notes[idx])
            yield
        finally:
            lock.release()
            with self.lock:
                queue = self._queued.get(idx, [])
                queue.remove(label)
                self.notes[idx]["busy"] = queue[0] if queue else ""
                self._touch(self.notes[idx])

    @contextmanager
    def _settled(self, idx: int, stop: threading.Event):
        """Hold a note once its media work is done (yields False if that takes too long)."""
        lock = self._note_lock(idx)
        end = time.monotonic() + NOTE_WAIT
        held = False
        while not held:
            with self.lock:
                queued = bool(self._queued.get(idx))
            if queued:
                time.sleep(0.1)
            else:
                held = lock.acquire(timeout=0.1)
            if not held and (stop.is_set() or time.monotonic() > end):
                break
        try:
            yield held
        finally:
            if held:
                lock.release()

    def update_note(self, idx: int, fields: dict | None = None, tags: list | None = None,
                    include: bool | None = None, term: str | None = None) -> list[str]:
        """Apply edits from the page or the assistant. Returns what needs saying."""
        with self.lock:
            n = self._note(idx)
            self._check_written(n)
            if not (include is not None and fields is None and tags is None and term is None):
                self._check_free(n)
        return self._edit(idx, fields, tags, include, term)

    def keep_stale(self, idx: int) -> None:
        """"Keep as is": what an edit marked as out of date is right after all."""
        with self.lock:
            n = self._note(idx)
            self._check_free(n)
            n["_edited"] = sorted({*n.get("_edited", []), *n.pop("_was_edited", [])})
            n.update(stale=[], word_changed=False)
            self._touch(n)
        self.persist()

    def _changes(self, n: dict, fields: dict | None, term: str | None, errors: list) -> dict:
        """The edited fields that really change, cleaned."""
        wanted = dict(fields or {})
        term_f = self.cfg.get("term_field", "")
        if term is not None and term_f in n["fields"] and str(term).strip() != strip_html(n["fields"][term_f]):
            wanted[term_f] = html.escape(str(term).strip(), quote=False)
        out = {}
        for name, value in wanted.items():
            if name not in n["fields"]:
                continue
            value = "" if value is None else str(value)
            if value == n["fields"][name]:
                continue
            if self.kind == "fill" and has_content(n.get("before", {}).get(name, "")):
                errors.append(f"“{name}” was already on the card in Anki, so it is not changed")
                continue
            value, removed = sanitize.clean(value)
            if removed:
                errors.append(f"some HTML was removed from “{name}”")
            if value != n["fields"][name]:
                out[name] = value
        return out

    def _edit(self, idx, fields, tags, include, term) -> list[str]:
        """Edits apply at once; what follows from them (audio, Anki) happens after."""
        errors: list[str] = []
        cfg = self.cfg
        term_f, reading_f, sent_f = (cfg.get(k, "") for k in ("term_field", "reading_field", "sentence_field"))
        with self.lock:
            n = self.notes[idx]
            old = copy.deepcopy(n)
            changes = self._changes(n, fields, term, errors)
            n["fields"].update(changes)
            if changes:
                n["stale"] = [f for f in n["stale"] if f not in changes]
                n["_edited"] = sorted({*n.get("_edited", []), *changes})
                n["word_changed"] = bool(n.get("word_changed") and n["stale"])
            if tags is not None:
                n["tags"] = tag_list(tags)
            if include is not None:
                n["include"] = bool(include)
                n["_user_include"] = True
                n.pop("_dup_auto", None)
                n.pop("_sys_off", None)
            new_term = None
            if term_f in changes:
                new_term = strip_html(changes[term_f])
            elif term is not None and term_f not in n["fields"]:
                new_term = str(term).strip()
            term_changed = new_term is not None and new_term != (strip_html(old["fields"].get(term_f, "")) or old["term"])
            derived = lambda f: f not in changes and has_content(n["fields"][f])  # noqa: E731
            texts = self._role_fields("text")
            if term_changed:
                n.update(term=new_term, reading="", tts_word="", _term_edited=True)
                n.pop("_user_include", None)
                # everything written for the old word is out of date (its recording and pitch are redone below)
                old_word = {f for f in texts if f != term_f and derived(f)}
                if sent_f in old_word:
                    old_word |= {f for f in self._role_fields("sentence_audio") if derived(f)}
                if old_word:
                    typed = set(n.get("_edited", [])) & old_word
                    n["_was_edited"] = sorted(typed | set(n.get("_was_edited", [])))  # "Keep as is" brings them back
                    n["_edited"] = [f for f in n.get("_edited", []) if f not in typed]
                    n.update(stale=sorted({*n["stale"], *old_word}), word_changed=True)
            reading_changed = reading_f in changes and reading_f != term_f \
                and strip_html(changes[reading_f]) != strip_html(old["fields"].get(reading_f, ""))
            if reading_changed:
                n.update(reading=strip_html(changes[reading_f]), tts_word="")
            sentence_changed = sent_f in changes \
                and strip_html(changes[sent_f]) != strip_html(old["fields"].get(sent_f, ""))
            if sentence_changed:
                n["tts_sentence"] = ""
                n["stale"] = sorted({*n["stale"], *(f for f in texts if f != sent_f and derived(f)
                                                    and sent_f.lower() in f.lower())})
            self._touch(n)

            def wanted(role):  # redone if the run makes it, or the card already has it
                return self.opts.get(role, True) and self._role_fields(role) \
                    or any(has_content(n["fields"][f]) for f in self._role_fields(role))

            redo = set()
            if term_changed or reading_changed:  # the recording and pitch were for the old word
                if wanted("word_audio"):
                    redo.add("word_audio")
                if self._role_fields("pitch"):
                    redo.add("pitch")
            if sentence_changed and wanted("sentence_audio") \
                    and tts_text(changes[sent_f]) != (old["tts_sentence"] or tts_text(old["fields"].get(sent_f, ""))):
                redo.add("sentence_audio")
        settings = self._settings() if redo or term_changed else None
        if redo:
            errors += self._redo_media(idx, redo, settings, on=True)
        first = next(iter(n["fields"]), "")
        if (term_changed or first in changes) and n["status"] in ("ready", "failed"):
            self._check_duplicates(anki_from(settings or self._settings()), [n])
        errors += self._sync(idx, old)
        self.persist()
        return errors

    def _redo_media(self, idx: int, roles: set, settings: dict, asked: bool = False, on: bool = False) -> list[str]:
        """Make some of a note's media again. After an edit, what can't be made is emptied (it would
        be wrong); when you asked for new audio, the old one stays if the new one fails. `on`: make
        it even if the run has that audio switched off (the card has it already)."""
        label = "sentence_audio" if "sentence_audio" in roles else "word_audio"
        with self._working(idx, label):
            with self.lock:
                start = copy.deepcopy(self.notes[idx])
                targets = self._role_fields(*roles)
                if self.kind == "fill":
                    targets = [f for f in targets if not has_content(start.get("before", {}).get(f, ""))]
            if not targets:
                return []
            note = copy.deepcopy(start)
            for f in targets:
                note["fields"][f] = ""
                note["media"].pop(f, None)
            note["known"] = {f: True for f in note["fields"] if f not in targets}
            opts = {**self.opts, "image_mode": "never"}
            if asked or on:
                opts.update(dict.fromkeys(roles, True))
            if asked:
                note["word_audio_skip_local"] = "word_audio" in roles  # ask the voice, not the recordings
            errors = make_media(settings, self.cfg, note, self.samples, opts)
            failed = note["_media_errors"]
            with self.lock:
                n = self.notes[idx]
                for f in targets:
                    if n["fields"].get(f) != start["fields"].get(f) or (asked and f in failed):
                        continue
                    n["fields"][f] = note["fields"][f]
                    if f in note["media"]:
                        n["media"][f] = note["media"][f]
                    else:
                        n["media"].pop(f, None)
                kept = {k: v for k, v in n.get("_media_errors", {}).items() if k not in targets}
                n["_media_errors"] = {**kept, **failed}
                if n["status"] == "ready":
                    n["error"] = _error_text(n["_media_errors"])
                self._touch(n)
        return errors

    def regen(self, idx: int, what: str, settings: dict | None = None) -> list[str]:
        """Re-make part of a note: "text" (asks the AI again), "word_audio", "sentence_audio", or the
        "stale" fields an edit left behind."""
        with self.lock:
            n = self._note(idx)
            self._check_free(n)
            if what not in ("text", "word_audio", "sentence_audio", "stale"):
                raise RunError(f"can't regenerate {what}")
            if what != "text":
                self._check_written(n)
            if what.endswith("audio") and not self._role_fields(what):
                raise RunError(f"this note type has no {what.replace('_', ' ')} field")
            old = copy.deepcopy(n)
        settings = self._settings(settings)
        if what.endswith("audio"):
            errors = self._redo_media(idx, {what}, settings, asked=True)
        else:
            errors = self._rewrite(idx, what, settings)
        errors += self._sync(idx, old)
        self.persist()
        return errors

    def _rewrite(self, idx: int, what: str, settings: dict) -> list[str]:
        with self._working(idx, "text"):
            with self.lock:
                start = copy.deepcopy(self.notes[idx])
                stale = [f for f in start["stale"] if f in start["fields"]]
                if what == "stale" and not stale:
                    return []
                term_f, reading_f, sent_f = (self.cfg.get(k, "") for k in
                                             ("term_field", "reading_field", "sentence_field"))
                if what == "stale":
                    kept = {f: v for f, v in start["fields"].items() if f not in stale}
                    if sent_f in stale:  # the sentence's audio follows the new sentence
                        for f in self._role_fields("sentence_audio"):
                            kept.pop(f, None)
                else:  # what you typed stays
                    kept = {f: v for f, v in self._kept(start).items() if has_content(v)}
            ai = fill_batch(settings, self.cfg, self.opts["model"], [self._item(start, kept)], self.samples,
                            self.opts)[0]
            if ai.get("error"):
                raise providers.ProviderError(ai["error"], ai.get("kind", "other"))
            note = copy.deepcopy(start)
            note["known"] = dict.fromkeys(kept, True)
            apply_text(self.cfg, note, ai)
            if what == "stale":  # only what describes the rewritten fields changes
                for k, field in (("reading", reading_f), ("tts_word", reading_f), ("tts_sentence", sent_f),
                                 ("image_query", ""), ("tags", ""), ("lang", "")):
                    if field not in stale:
                        note[k] = start[k]
            else:  # audio of a sentence or reading you typed says that one
                if sent_f in kept:
                    note["tts_sentence"] = start["tts_sentence"]
                if reading_f != term_f and reading_f in kept:
                    note.update(reading=strip_html(kept[reading_f]), tts_word="")
            errors = self._remake_media(settings, note, start, kept)
            with self.lock:
                n = self.notes[idx]
                written = [f for f, v in note["fields"].items()  # only where nothing changed meanwhile
                           if v != start["fields"].get(f) and n["fields"].get(f) == start["fields"].get(f)]
                for f in written:
                    n["fields"][f] = note["fields"][f]
                    if f in note["media"]:
                        n["media"][f] = note["media"][f]
                    else:
                        n["media"].pop(f, None)
                for k in ("reading", "lang", "tts_word", "tts_sentence", "image_query", "tags"):
                    if n.get(k) == start.get(k):
                        n[k] = note.get(k, n.get(k))
                n["stale"] = [f for f in n["stale"] if (f not in stale if what == "stale" else f in kept)]
                n["word_changed"] = bool(n.get("word_changed") and n["stale"])
                if not n["stale"]:
                    n.pop("_was_edited", None)
                n["_edited"] = [f for f in n.get("_edited", []) if f not in written]
                remade = set(self._role_fields("word_audio", "sentence_audio", "image", "pitch")) - set(kept)
                errs = {k: v for k, v in n.get("_media_errors", {}).items() if k not in remade and what == "stale"}
                n["_media_errors"] = {**errs, **note.get("_media_errors", {})}
                if what == "text":
                    n.pop("_media_cut", None)
                    if n["status"] in ("error", "stopped", "dupe"):
                        n["status"] = "ready"
                        if n.pop("_sys_off", False) and not n.get("_user_include"):
                            n["include"] = True
                if n["status"] == "ready":
                    n["error"] = _error_text(n["_media_errors"])
                self._touch(n)
        self._check_duplicates(anki_from(settings), [n])
        return errors

    def _remake_media(self, settings: dict, note: dict, start: dict, kept: dict) -> list[str]:
        """Audio and picture for rewritten text; a picture you picked stays."""
        opts = dict(self.opts)
        for role in ("word_audio", "sentence_audio"):
            if any(has_content(start["fields"].get(f, "")) for f in self._role_fields(role)):
                opts[role] = True  # audio the card already has follows its new text
        picked = self._role_fields("image") if start.get("image_picked") else []
        remake = [f for f in self._role_fields("word_audio", "sentence_audio", "image", "pitch")
                  if f not in picked and f not in kept]
        for f in remake:
            note["fields"][f] = ""
            note["media"].pop(f, None)
        note["known"] = {f: True for f in note["fields"] if f not in remake}
        return make_media(settings, self.cfg, note, self.samples, opts)

    def _image_field(self, note: dict) -> str:
        target = next(iter(self._role_fields("image")), None)
        if not target:
            raise RunError("this note type has no image field")
        if self.kind == "fill" and has_content(note.get("before", {}).get(target, "")):
            raise RunError("that picture was already on the card in Anki")
        return target

    def _drop_media_error(self, note: dict, name: str) -> None:
        if note.get("_media_errors", {}).pop(name, None) and note["status"] == "ready":
            note["error"] = _error_text(note["_media_errors"])

    def new_image(self, idx: int, query: str, settings: dict | None = None) -> None:
        """Search for a picture: a new query, or the next result for the same one."""
        with self.lock:
            n = self._note(idx)
            self._check_free(n)
            self._check_written(n)
            target = self._image_field(n)
            used = n.get("image_query") or n["term"]
            query = query or used
            again = query == used and has_content(n["fields"].get(target, ""))  # the next result
            skip = n.get("image_skip", 0) + 1 if again else 0
            term, old = n["term"], copy.deepcopy(n)
        settings = self._settings(settings)
        with self._working(idx, "image"):
            res = media.make_image(settings, query, f"{term}: {query}", skip=skip)
            with self.lock:
                n = self.notes[idx]
                n["fields"][target] = f'<img src="{res["file"]}">'
                n["media"][target] = res
                n.update(image_query=query, image_skip=skip, image_picked=True)
                self._drop_media_error(n, target)
                self._touch(n)
        self._report(idx, self._sync(idx, old))

    def clear_image(self, idx: int) -> None:
        with self.lock:
            n = self._note(idx)
            self._check_free(n)
            self._check_written(n)
            old = copy.deepcopy(n)
            for f in self._role_fields("image"):
                if self.kind == "fill" and has_content(n.get("before", {}).get(f, "")):
                    continue
                n["fields"][f] = ""
                n["media"].pop(f, None)
                self._drop_media_error(n, f)
            n["image_picked"] = False
            self._touch(n)
        self._report(idx, self._sync(idx, old))

    def _report(self, idx: int, errors: list[str]) -> None:
        if errors:
            with self.lock:
                self.notes[idx]["error"] = "; ".join(errors)
                self._touch(self.notes[idx])
        self.persist()

    def changes_since(self, before: dict, idx: int, asked: dict | None = None, tags: list | None = None) -> dict:
        """What one assistant action changed in a note, as [before, after] pairs, so that undo puts
        back only that. `asked` and `tags`: the values it meant to write."""
        asked = asked or {}
        with self.lock:
            after = copy.deepcopy(self.notes[idx])
        made = set(self._role_fields("word_audio", "sentence_audio", "image", "pitch"))
        term_f, sent_f = self.cfg.get("term_field", ""), self.cfg.get("sentence_field", "")
        fields = {}
        for f, old in before["fields"].items():
            new = after["fields"].get(f, "")
            if f not in asked and f not in made and (new == old or f in after.get("_edited", [])):
                continue  # untouched, or typed by you while the assistant worked
            if new != old:  # if the card shows something else than it wrote, you changed it since
                fields[f] = [old, asked.get(f, new)]
            elif f in made and new:  # not changed, but it must still match after an undo
                fields[f] = [old, new]
        now_tags = after["tags"] if tags is None else tags
        out = {
            "fields": fields,
            "media": {f: [before["media"].get(f), after["media"].get(f)] for f in fields if f in made},
            "media_errors": {f: [before.get("_media_errors", {}).get(f), after.get("_media_errors", {}).get(f)]
                             for f in fields if f in made},
            "values": {k: [before.get(k), after.get(k)] for k in self.UNDONE if before.get(k) != after.get(k)},
            "tags": [sorted(set(now_tags) - set(before["tags"])), sorted(set(before["tags"]) - set(now_tags))],
            "stale": [sorted(set(after["stale"]) - set(before["stale"])),
                      sorted(set(before["stale"]) - set(after["stale"]))],
            "edited": [sorted(set(after.get("_edited", [])) - set(before.get("_edited", []))),
                       sorted(set(before.get("_edited", [])) - set(after.get("_edited", [])))],
            # the word and sentence the audio and pictures were made for
            "term": strip_html(asked[term_f]) if term_f in asked else after["term"],
            "sentence": asked.get(sent_f, after["fields"].get(sent_f, "")),
        }
        if before["include"] != after["include"]:
            out["include"] = [before["include"], after["include"]]
            out["flags"] = {k: before.get(k) for k in self.INCLUDE_FLAGS}
        return out

    def restore(self, idx: int, changes: dict) -> tuple[list[str], list[str]]:
        """Undo what the assistant changed, except where you have changed it since (never the note's
        status or Anki id). Returns what needs saying, and the names of what was kept."""
        def pairs(key):
            found = changes.get(key)
            return [(k, v) for k, v in (found.items() if isinstance(found, dict) else ())
                    if isinstance(v, list) and len(v) == 2]

        def delta(key):
            found = changes.get(key)
            if not (isinstance(found, list) and len(found) == 2 and all(isinstance(x, list) for x in found)):
                return set(), set()
            return ({str(v) for v in found[0]}, {str(v) for v in found[1]})

        with self.lock:
            n = self.notes[idx]
            old = copy.deepcopy(n)
            term_f, reading_f, sent_f = (self.cfg.get(k, "") for k in
                                         ("term_field", "reading_field", "sentence_field"))
            word_audio, sentence_audio = self._role_fields("word_audio", "pitch"), self._role_fields("sentence_audio")
            word_moved = n["term"] != changes.get("term", n["term"])
            sentence_moved = n["fields"].get(sent_f, "") != changes.get("sentence", n["fields"].get(sent_f, ""))
            # audio, pitch and reading only go back together with the word or sentence they belong to
            tied = ({reading_f, *word_audio} if word_moved else set()) | set(sentence_audio if sentence_moved else ())
            before = n.get("before", {})
            done, kept, stuck = set(), [], set()
            media, media_errors = dict(pairs("media")), dict(pairs("media_errors"))
            for f, (was, now) in pairs("fields"):
                if f not in n["fields"] or not isinstance(was, str):
                    continue
                if f in tied or n["fields"][f] != now:
                    stuck.add(f)
                    if was != now:
                        kept.append(f)
                    continue
                if was == now:
                    continue
                n["fields"][f] = was if was == before.get(f) else sanitize.clean(was)[0]
                done.add(f)
                if f in media:
                    if isinstance(media[f][0], dict):
                        n["media"][f] = copy.deepcopy(media[f][0])
                    else:
                        n["media"].pop(f, None)
                if f in media_errors:
                    errors = {k: v for k, v in n.get("_media_errors", {}).items() if k != f}
                    n["_media_errors"] = {**errors, **({f: media_errors[f][0]} if media_errors[f][0] else {})}
            image_kept = bool(stuck & set(self._role_fields("image")))
            for key, (was, now) in pairs("values"):
                if key not in self.UNDONE or n.get(key) != now or (
                        word_moved and key in ("term", "reading", "tts_word", "_term_edited", "word_changed")) or (
                        sentence_moved and key == "tts_sentence") or (image_kept and key.startswith("image")):
                    continue
                if isinstance(was, self.UNDONE[key]):
                    n[key] = was
                elif was is None:
                    n.pop(key, None)
            added, removed = delta("tags")
            if added or removed:
                n["tags"] = sorted((set(n["tags"]) - added) | removed)
            if not (word_moved or sentence_moved):
                added, removed = delta("stale")
                n["stale"] = sorted((set(n["stale"]) - added) | (removed & set(n["fields"])))
            added, removed = delta("edited")
            n["_edited"] = sorted((set(n.get("_edited", [])) - (added & done)) | (removed & done))
            include = changes.get("include")
            if isinstance(include, list) and len(include) == 2:
                if n["include"] == include[1]:
                    n["include"] = bool(include[0])
                    for key, value in (changes.get("flags") or {}).items():
                        if key in self.INCLUDE_FLAGS:
                            n.pop(key, None) if value is None else n.__setitem__(key, bool(value))
                else:
                    kept.append("ticked or not")
            if n["status"] == "ready" and n.get("_media_errors") != old.get("_media_errors"):
                n["error"] = _error_text(n.get("_media_errors") or {})
            self._touch(n)
        # the text went back but audio you made since didn't: make audio for the text again
        redo = set()
        if done & {term_f, reading_f} and stuck & set(word_audio):
            redo |= {"word_audio", "pitch"} & {self.cfg["fields"][f]["role"] for f in word_audio}
        if sent_f in done and stuck & set(sentence_audio):
            redo.add("sentence_audio")
        errors = self._redo_media(idx, redo, self._settings(), on=True) if redo else []
        if n["status"] in ("ready", "failed"):
            self._check_duplicates(anki_from(self._settings()), [n])
        errors += self._sync(idx, old)
        self.persist()
        return errors, kept

    def _sync(self, idx: int, old: dict) -> list[str]:
        """Bring an added note in Anki up to date; what was changed in Anki is left alone."""
        with self.lock:
            n = self.notes[idx]
            if n["status"] != "added" or not n["note_id"]:
                return []
        errors: list[str] = []
        with self._working(idx, "anki"):
            with self.lock:
                base = n.get("_anki") or {"fields": old["fields"], "tags": old["tags"]}
                changes = {f: v for f, v in n["fields"].items() if v != base["fields"].get(f, "")}
                tags, was = list(n["tags"]), list(base["tags"])
                nid = n["note_id"]
            if not changes and set(tags) == set(was):
                return []
            try:
                anki = anki_from(self._settings())
                info = (anki.notes_info([nid]) or [None])[0]
                if not info or not info.get("fields"):
                    if self.kind == "fill":
                        raise AnkiError(GONE)
                    with self.lock:  # keep your edits: "Add again" puts the card back
                        n.update(status="failed", note_id=None, include=False, gone=True, error=GONE)
                        n.pop("_anki", None)
                        self.added = sum(1 for x in self.notes if x["status"] == "added")
                        self._touch(n)
                    return [GONE]
                current = {f: v.get("value", "") for f, v in info["fields"].items()}
                push, theirs = {}, {}
                for f, value in changes.items():
                    if f in current and _nfc(current[f]) == _nfc(base["fields"].get(f, "")):
                        push[f] = value
                    else:
                        theirs[f] = current.get(f, base["fields"].get(f, ""))
                        errors.append(f"“{f}” was changed in Anki, not overwritten")
                uploaded = set(MEDIA_REF.findall(" ".join(base["fields"].values())))  # already in Anki
                refs = set(MEDIA_REF.findall(" ".join(push.values()))) - uploaded
                stored = _renamed(push, _store_media(anki, refs, {}))
                if stored:
                    anki.update_fields(nid, stored)
                if set(tags) != set(was):
                    there = set(info.get("tags", []))
                    if there == set(was):
                        try:
                            anki.set_tags(nid, tags)
                        except AnkiError:  # an older AnkiConnect without updateNoteTags
                            anki.remove_tags([nid], sorted(set(was) - set(tags)))
                            anki.add_tags([nid], sorted(set(tags) - set(was)))
                    else:
                        if set(was) - set(tags):
                            anki.remove_tags([nid], sorted(set(was) - set(tags)))
                        if set(tags) - set(was):
                            anki.add_tags([nid], sorted(set(tags) - set(was)))
                with self.lock:
                    for f, value in theirs.items():
                        if n["fields"].get(f) == changes[f]:
                            n["fields"][f] = value
                    n["fields"].update({f: stored[f] for f in stored if n["fields"].get(f) == push[f]})
                    n["_anki"] = {"fields": {**base["fields"], **theirs, **stored}, "tags": tags}
                    n["synced"] = n.get("synced", 0) + 1  # the page says it reached Anki
                    self._touch(n)
            except (AnkiError, media.MediaError) as e:
                errors.append(f"Not saved to Anki: {e}")
                with self.lock:  # Anki still has the old values: show those
                    for f, value in changes.items():
                        if n["fields"].get(f) == value:
                            n["fields"][f] = base["fields"].get(f, "")
                    if n["tags"] == tags:
                        n["tags"] = was
                    self._touch(n)
        return errors

    def fill_existing_note(self, idx: int) -> list[str]:
        """A duplicate: put what's missing into the note Anki already has. Returns what was filled."""
        with self.lock:
            if self.kind != "write":
                raise RunError("these notes are already in Anki")
            n = self._note(idx)
            self._check_free(n)
            if n["status"] != "ready" or not n["duplicate"]:
                raise RunError("only a card Anki already has can be filled there")
        anki = anki_from(self._settings())
        with self._working(idx, "anki"):
            with self.lock:
                if n["status"] != "ready":
                    raise RunError("that card was added meanwhile")
                fields, tags = dict(n["fields"]), list(n["tags"])
            ids = duplicates_of(anki, self.opts["model"], fields)
            info = (anki.notes_info([max(ids)]) or [None])[0] if ids else None
            if not info or not info.get("fields"):
                raise NotFound("Anki has no note of this type with the same first field")
            nid = max(ids)
            current = {f: v.get("value", "") for f, v in info["fields"].items()}
            fixed = set(self._role_fields("fixed"))
            fill = {f: v for f, v in fields.items()
                    if f in current and f not in fixed and has_content(v) and not has_content(current[f])}
            if not fill:
                raise RunError("nothing to fill: the note in Anki already has these fields")
            fill = _renamed(fill, _store_media(anki, set(MEDIA_REF.findall(" ".join(fill.values()))), {}))
            anki.update_fields(nid, fill)
            if tags:
                anki.add_tags([nid], tags)
            with self.lock:
                merged = {f: fill.get(f, current.get(f, v)) for f, v in n["fields"].items()}
                tags = sorted({*info.get("tags", []), *tags})
                n.update(fields=merged, tags=tags, status="added", filled_existing=True, note_id=nid, error="",
                         _anki={"fields": dict(merged), "tags": tags}, _media_errors={})
                self.added = sum(1 for x in self.notes if x["status"] == "added")
                self._touch(n)
        self.persist()
        return list(fill)


# ---------------------------------------------------------------- the runs

JOBS: dict[str, Job] = {}
_jobs_lock = threading.Lock()


def start_job(settings: dict, text: str, opts: dict, kind: str = "write", fill_ids=()) -> Job:
    job = Job(settings, text, opts, kind, fill_ids)
    stop = job._begin("run")
    with _jobs_lock:
        for rid, other in list(JOBS.items()):
            if time.time() - other.updated > IDLE and not other.busy():
                JOBS.pop(rid)  # it stays on disk
        JOBS[job.id] = job
    job.persist()
    _prune()
    threading.Thread(target=job.run, args=(stop,), daemon=True).start()
    return job


def _prune() -> None:
    with _jobs_lock:
        busy = {rid for rid, job in JOBS.items() if job.busy()}
    for rid in runs.prune(busy):
        with _jobs_lock:
            JOBS.pop(rid, None)


def get_job(run_id: str) -> Job | None:
    """A run from memory or disk (marking what a restart cut off)."""
    with _jobs_lock:
        job = JOBS.get(run_id)
        if job:
            return job
        record = runs.read(run_id)
        if record is None:
            return None
        cut = runs.interrupted(record)
        job = JOBS[run_id] = Job.load(record)
    if cut:
        job._saved = 0
        job.persist()
    return job


def list_runs(limit: int = 100) -> list[dict]:
    found = runs.summaries()
    with _jobs_lock:
        live = list(JOBS.values())
    for job in live:
        if not job.deleted:
            found[job.id] = job.summary()
    return sorted(found.values(), key=lambda s: s["updated"], reverse=True)[:limit]


def delete_run(run_id: str) -> None:
    with _jobs_lock:
        job = JOBS.get(run_id)
        if job:
            if job.busy():
                raise Busy("that run is still working: stop it first")
            with job._write_lock, job.lock:
                job.deleted = True
            del JOBS[run_id]
    if not runs.remove(run_id) and not job:
        raise NotFound("no such run")


# ---------------------------------------------------------------- mined cards

def recent_destination(settings: dict) -> dict:
    """The deck and note type of the note added last: where a first run should go."""
    anki = anki_from(settings)
    ids = anki.find_notes("added:7") or anki.find_notes("added:90") or anki.find_notes("added:36500")
    info = (anki.notes_info([max(ids)]) if ids else [None])[0] or {}
    deck = ""
    if info.get("cards"):
        try:
            deck = (anki.call("cardsInfo", cards=info["cards"][:1]) or [{}])[0].get("deckName", "")
        except AnkiError:
            pass
    return {"deck": deck, "model": info.get("modelName", "")}


def mined_cards(settings: dict, model: str, deck: str = "", days: int = 1) -> dict:
    """mined_notes for the note type given or, if it has nothing to fill, for the other note types
    you added cards of in that time (what the "Fill mined cards" window starts with)."""
    found = mined_notes(settings, model, deck, days) if model else None
    if found and found["notes"]:
        return found
    anki = anki_from(settings)
    ids = sorted(anki.find_notes(f"added:{days}" + (f' "deck:{esc(deck)}"' if deck else "")), reverse=True)[:200]
    added = Counter(i.get("modelName") for i in anki.notes_info(ids) if i)
    for other, _ in added.most_common():
        if other and other != model:
            got = mined_notes(settings, other, deck, days)
            if got["notes"]:
                return got
    return found or {"model": "", "deck": deck, "days": days, "notes": [], "more": False}


def mined_notes(settings: dict, model: str, deck: str = "", days: int = 1, limit: int = 200) -> dict:
    """Notes added in the last `days` days that have empty fields a run would fill."""
    anki = anki_from(settings)
    fields = anki.fields(model)
    query = f'"note:{esc(model)}" added:{days}' + (f' "deck:{esc(deck)}"' if deck else "")
    ids = sorted(anki.find_notes(query), reverse=True)
    cfg = fieldroles.merged(fields, anki.samples(model, deck, exclude=ids), settings["note_types"].get(model))
    opts = settings["bulk"]
    wanted = {"text": True, "word_audio": opts.get("word_audio"), "sentence_audio": opts.get("sentence_audio"),
              "pitch": settings["audio"].get("word_source") != "tts", "image": opts.get("image_mode") == "always"}
    found: list[dict] = []
    pitch_until = time.monotonic() + 5  # looking pitches up must not make the list slow
    for start in range(0, len(ids), limit):
        for info in anki.notes_info(ids[start:start + limit]):
            values = {f: (v or {}).get("value", "") for f, v in (info or {}).get("fields", {}).items()}
            term = strip_html(values.get(cfg["term_field"], ""))
            missing = [f for f, c in cfg["fields"].items()
                       if wanted.get(c.get("role")) and not has_content(values.get(f, ""))]
            if term and missing and {cfg["fields"][f]["role"] for f in missing} == {"pitch"}:
                # only a pitch number is missing: list it only if the audio server can supply one
                reading = strip_html(values.get(cfg.get("reading_field") or "", ""))
                if time.monotonic() > pitch_until or media.local_pitch(settings, term, reading) is None:
                    continue
            if term and missing:
                found.append({"id": info["noteId"], "term": term, "missing": missing})
        if len(found) > limit:
            break
    return {"model": model, "deck": deck, "days": days, "notes": found[:limit], "more": len(found) > limit}


# ---------------------------------------------------------------- smart fill (from the Anki add-on)

def fill_existing(settings: dict, model: str, notes: list[dict], opts: dict,
                  samples: list[dict] | None = None) -> list[dict]:
    """Fill the empty fields of existing notes. Per note {fields, media, errors, tags[, fatal]}."""
    opts = {**settings["bulk"], **(opts or {}), "model": model}
    if samples is None:
        try:
            samples = anki_from(settings).samples(model, opts.get("deck", ""),
                                                  exclude=[n.get("id") for n in notes])
        except AnkiError:
            samples = []
    samples = [{k: str(v) for k, v in s.items() if k != "_tags"} for s in samples if isinstance(s, dict)][:3]
    values = [{str(k): "" if v is None else str(v) for k, v in (n.get("fields") or {}).items()} for n in notes]
    fields = list(values[0]) if values else []
    cfg = fieldroles.merged(fields, samples, settings["note_types"].get(model))
    fixed = {f for f, c in cfg["fields"].items() if c.get("role") == "fixed"}
    out: list = [None] * len(notes)
    items = {}
    for i, value in enumerate(values):
        if not any(strip_html(v) for k, v in value.items() if k not in fixed):
            out[i] = {"fields": {}, "media": [], "errors": ["nothing to go on: type a word first"], "tags": []}
            continue
        known = {k: v for k, v in value.items() if has_content(v)}
        term = strip_html(value.get(cfg["term_field"], "")) \
            or next((strip_html(v) for v in known.values() if strip_html(v)), "")
        items[i] = {"term": term, "known": {k: strip_html(v)[:300] or "(media)" for k, v in known.items()},
                    "fields": {**dict.fromkeys(fields, ""), **value}, "tags": [], "media": {}}
    todo, size, fatal = list(items), max(1, int(opts.get("batch_size") or 8)), ""
    for start in range(0, len(todo), size):
        chunk = todo[start:start + size]
        if fatal:
            for i in chunk:
                out[i] = {"fields": {}, "media": [], "errors": [fatal], "tags": [], "fatal": fatal}
            continue
        needs_text = any(c.get("role") == "text" and not items[i]["known"].get(f)
                         for i in chunk for f, c in cfg["fields"].items())
        try:
            replies = (fill_batch(settings, cfg, model, [items[i] for i in chunk], samples, opts)
                       if needs_text else [{}] * len(chunk))
        except providers.ProviderError as e:
            fatal = str(e) if e.kind in FATAL else ""
            for i in chunk:
                out[i] = {"fields": {}, "media": [], "errors": [str(e)], "tags": [], **({"fatal": fatal} if fatal else {})}
            continue
        for i, ai in zip(chunk, replies):
            out[i] = _filled(settings, cfg, samples, opts, items[i], values[i], ai)
    return out


def _filled(settings, cfg, samples, opts, item: dict, before: dict, ai: dict) -> dict:
    nothing = {"fields": {}, "media": [], "errors": [], "tags": []}
    if ai.get("error"):
        return {**nothing, "errors": [ai["error"]]}
    try:
        apply_text(cfg, item, ai)
        errors = make_media(settings, cfg, item, samples, opts)
        changed = {f: v for f, v in item["fields"].items()
                   if f in before and has_content(v) and not has_content(before[f])}
        files = sorted(set(MEDIA_REF.findall(" ".join(changed.values()))))
        tags = sorted({*tag_list(opts.get("tags", "")), *item["tags"]}) if changed else []
        return {"fields": changed, "media": [{"filename": f, "data": media.b64_of(f)} for f in files],
                "errors": errors, "tags": tags}
    except Exception as e:
        traceback.print_exc()
        return {**nothing, "errors": [str(e)]}
