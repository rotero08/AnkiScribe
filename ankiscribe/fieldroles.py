"""What each field of a note type is for, guessed from its name and your notes.

Roles:
  text            the AI writes it (an optional per-field prompt says how)
  word_audio      recording or TTS of the word
  sentence_audio  TTS of the example sentence
  image           a picture (search or Gemini)
  pitch           pitch-accent number from the NHK recording, in your format
  fixed           always the same value (e.g. "x" in a toggle field)
  skip            left empty
"""

from __future__ import annotations

import re

ROLES = ["text", "word_audio", "sentence_audio", "image", "pitch", "fixed", "skip"]


_SOUND = re.compile(r"\[sound:[^\]]*\]")
_IMG = re.compile(r"<img[^>]*>", re.I)


def _only(value: str, pattern: re.Pattern) -> bool:
    """True when the value is nothing but media of that kind (no other text)."""
    return bool(pattern.search(value)) and not re.sub(r"<[^>]+>|&nbsp;|\s", "", pattern.sub("", value))


def _has(name: str, *keys: str) -> bool:
    """Whether a field name mentions a keyword: ASCII ones as whole words ("pic" is not in "Topic")."""
    words = [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]
    for key in keys:
        if not key.isascii():
            if key in name:
                return True
        elif any(w in (key, key + "s") or (key == "freq" and w.startswith(key)) for w in words):
            return True
    return False


# values that switch a card option on
_FLAGS = ("x", "1", "y", "yes", "true")


def guess(fields: list[str], samples: list[dict]) -> dict:
    vals = {f: [s.get(f, "") for s in samples] for f in fields}
    cfg: dict = {"fields": {}, "instructions": ""}

    def first(pred):
        return next((f for f in fields if pred(f)), "")

    cfg["term_field"] = fields[0] if fields else ""
    cfg["reading_field"] = first(lambda n: _has(n, "reading", "読み", "kana") and not _has(n, "sentence", "例文"))
    cfg["sentence_field"] = first(
        lambda n: _has(n, "sentence", "例文", "example")
        and not _has(n, "audio", "sound", "furigana", "translation", "trans", "reading", "meaning", "音声")
    )

    for n in fields:
        nonempty = [x for x in vals[n] if x]
        role, value = "text", ""
        toggle = n.startswith("*") or re.match(r"Is[A-Z_ ]", n)
        # the same short flag on every sample: a switch such as "x" in "*IsSentenceCard"
        constant = len(samples) >= 2 and len(nonempty) == len(samples) and len(set(nonempty)) == 1
        flag = constant and n != cfg["term_field"] and (
            nonempty[0].strip().lower() in _FLAGS or bool(toggle) and len(nonempty[0]) <= 3)
        if _has(n, "freq") or any("yomitan-glossary" in x for x in nonempty):
            role = "skip"  # dictionary data the AI should not invent
        elif toggle and flag:
            role, value = "fixed", nonempty[0]
        elif _has(n, "audio", "sound", "音声", "voice") or any(_only(x, _SOUND) for x in nonempty):
            role = "sentence_audio" if _has(n, "sentence", "例文", "example") else "word_audio"
        elif _has(n, "image", "picture", "pic", "photo", "画像", "写真") or any(_only(x, _IMG) for x in nonempty):
            role = "image"
        elif _has(n, "pitch", "アクセント"):
            role = "pitch"
        elif flag:
            role, value = "fixed", nonempty[0]
        elif n.startswith("*") or _has(n, "misc", "source", "extra", "hint"):
            role = "skip"
        cfg["fields"][n] = {"role": role, "prompt": "", "value": value}
    return cfg


def merged(fields: list[str], samples: list[dict], saved: dict | None) -> dict:
    """Saved config for this note type, with new fields guessed and gone ones dropped."""
    guessed = guess(fields, samples)
    if not saved:
        return guessed
    out = dict(guessed)
    out.update({k: v for k, v in saved.items() if k != "fields"})
    out["fields"] = {f: saved.get("fields", {}).get(f) or guessed["fields"][f] for f in fields}
    for key in ("term_field", "reading_field", "sentence_field"):
        if out.get(key) and out[key] not in fields:
            out[key] = guessed[key]
    return out


def pitch_value(number: int, samples: list[dict], field: str) -> str:
    """Write a pitch number in the same markup your notes already use."""
    for s in samples:
        v = s.get(field, "")
        if re.search(r"\[\d+\]", v) and "<li>" not in v:
            return re.sub(r"\[\d+\]", f"[{number}]", v, count=1)
    return f"[{number}]"
