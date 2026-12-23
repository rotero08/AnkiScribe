"""The two prompts: split a messy list into items, then write the notes."""

from __future__ import annotations

import json

from .textutil import truncate

SPLIT_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "term": {"type": "string"},
                    "hint": {"type": "string"},
                    "context": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["term"],
            },
        }
    },
    "required": ["items"],
}


def split_prompt(text: str, instructions: str, model_name: str) -> str:
    instructions = (instructions or "").strip()
    return f"""You turn a learner's raw notes into a clean list of things to make flashcards for.
The cards will use the Anki note type "{model_name}".

Rules:
- One item per word, expression, phrase, grammar point or concept the learner wants to learn.
- Lines that are headings (e.g. "Kagoshimaben:", "Gyaru:", "Meme", "Dialects") are NOT items; they give
  context to the items under them. Put that context in "context" (e.g. "Kagoshima dialect").
- Keep the learner's own explanations, meanings, readings or notes for an item in "hint"
  (e.g. "haisai = ohayou" -> term "はいさい", hint "means おはよう (Okinawan)").
- If a term is written in romaji, write it in the normal Japanese script (or the target language's script)
  and keep the romaji in the hint.
- A paragraph explaining several forms (e.g. three sentence endings) becomes one item per form,
  with the explanation summarised in each hint.
- Two words on one line (e.g. "終活 終わりの活", "じゃけん　けん") are usually one item plus a hint,
  or two separate items if they are clearly different words; decide sensibly.
- The notes may be pasted from a chat: ignore timestamps, sender names and other chat clutter
  (e.g. "[12/03/2026, 14:05] Yuki: ") and take only what was said.
- Drop exact duplicates. Drop empty lines and pure citation markers like [1, 2].
- Keep the learner's order.
- Do not invent items that are not in the notes.
{f"- The learner also says: {instructions}" if instructions else ""}

Reply with JSON only: {{"items": [{{"term": "...", "hint": "...", "context": "...", "source": "..."}}]}}
Use "" for an empty hint or context. "source" is the line of the notes the item comes from, copied exactly.

NOTES:
<<<
{text}
>>>"""


def _field_lines(cfg: dict) -> tuple[list[str], list[str]]:
    write, lines = [], []
    for name, f in cfg["fields"].items():
        if f.get("role") != "text":
            continue
        write.append(name)
        extra = f" — {f['prompt']}" if f.get("prompt") else ""
        lines.append(f'- "{name}"{extra}')
    return write, lines


def fill_prompt(cfg: dict, model_name: str, items: list[dict], samples: list[dict],
                instructions: str, image_mode: str, want_audio: bool) -> str:
    write, lines = _field_lines(cfg)
    examples = []
    for s in samples[:3]:
        ex = {k: truncate(s.get(k, ""), 400) for k in write if s.get(k)}
        if ex:
            examples.append(ex)
    ex_text = (
        "Here are notes the learner already made with this note type. Copy their style, language, "
        "length, HTML and formatting conventions exactly (e.g. furigana syntax, <b> around the word):\n"
        + "\n".join(json.dumps(e, ensure_ascii=False) for e in examples)
        if examples else
        "The learner has no notes of this type yet; keep fields short and clear."
    )
    term_f = cfg.get("term_field", "")
    sent_f = cfg.get("sentence_field", "")
    image_rules = {
        "never": 'Always set "image_query" to "".',
        "always": 'Always give an "image_query": a short English image-search query (2-5 words) for a picture that helps remember the item.',
        "auto": 'Give an "image_query" (short English image-search query, 2-5 words) only when a picture really helps '
                '(concrete things, animals, food, places, actions, memes, people). For abstract words use "".',
    }
    image_rule = image_rules.get(image_mode, image_rules["auto"])
    audio_rule = (
        '"tts_word": the word exactly as it should be spoken by a Japanese/target-language TTS (use kana when the kanji '
        'reading could be misread), "tts_sentence": the example sentence as plain text without HTML or furigana brackets, '
        '"reading": the word\'s reading in kana (empty for non-Japanese), "lang": ISO 639-1 code of the word\'s language.'
        if want_audio else '"reading" and "lang" as described; "tts_word" and "tts_sentence" may be "".'
    )
    item_lines = "\n".join(
        json.dumps({"i": i, **{k: v for k, v in it.items() if v and k in ("term", "hint", "context", "known")}}, ensure_ascii=False)
        for i, it in enumerate(items)
    )
    return f"""You write Anki flashcards for a language learner. Note type: "{model_name}".

Fields you must write (all others are filled by other tools — do not include them):
{chr(10).join(lines)}

{f'The word/expression goes in "{term_f}".' if term_f in write else ''}
{f'Write a natural example sentence for "{sent_f}" (and translate it if a translation field exists).' if sent_f in write else ''}
If an item has a "known" object, those field values are already set: keep them unchanged and only fill what is missing.
If the item has a hint, the hint is the learner's own note: respect it (meaning, nuance, dialect, slang, meme origin).
Slang, dialect, internet memes and adult/vulgar words are legitimate study material: explain them accurately and neutrally.
If you are unsure about a fact, say so briefly instead of inventing it.

{ex_text}

{f"Learner's instructions: {instructions}" if (instructions or "").strip() else ""}
{f"Note-type instructions: {cfg['instructions']}" if cfg.get('instructions') else ""}

For each item also return: {audio_rule}
{image_rule}
"tags": 0-3 short tags (lowercase, no spaces, e.g. dialect name, "slang", "meme"), [] if none.

ITEMS:
{item_lines}

Reply with JSON only:
{{"notes": [{{"i": 0, "fields": {{...}}, "reading": "", "lang": "ja", "tts_word": "", "tts_sentence": "", "image_query": "", "tags": []}}]}}
Return exactly one entry per item, with the same "i"."""
