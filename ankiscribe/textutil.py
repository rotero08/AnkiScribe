"""Small text helpers: JSON out of model replies, HTML and furigana clean-up."""

from __future__ import annotations

import html
import json
import re

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def extract_json(text: str, expect: str | tuple | None = None):
    """Return the JSON object or array in a model reply.

    Models sometimes wrap JSON in code fences or add a sentence around it, so
    every balanced block is tried. With `expect` (a key or keys), an object that
    has one of them wins over earlier blocks such as a "[1]" citation.
    """
    if text is None:
        raise ValueError("empty reply")
    text = text.strip()
    keys = (expect,) if isinstance(expect, str) else tuple(expect or ())

    def wanted(value) -> bool:
        return not keys or (isinstance(value, dict) and any(k in value for k in keys))

    found = []
    for block in _candidates(text):
        try:
            value = _load(block)
        except ValueError:
            continue
        if wanted(value):
            return value
        found.append(value)
    if keys:
        # a stray "{" before the answer can swallow it, so look inside too
        for m in list(re.finditer(r"\{", text))[:50]:
            try:
                value = _load(_balanced(text, m.start()))
            except ValueError:
                continue
            if wanted(value):
                return value
        for ok in (lambda v: isinstance(v, dict),
                   lambda v: isinstance(v, list) and any(isinstance(x, dict) for x in v)):
            for value in found:
                if ok(value):
                    return value
    if found:
        return found[0]
    raise ValueError("no JSON found in reply: " + text[:200])


def _load(block: str):
    try:
        return json.loads(block, strict=False)  # models put raw newlines inside strings
    except ValueError:
        return json.loads(_TRAILING_COMMA.sub(r"\1", block), strict=False)


def _candidates(text: str):
    yield text
    for m in _FENCE.finditer(text):
        yield m.group(1).strip()
    i = 0
    while True:
        starts = [j for j in (text.find("{", i), text.find("[", i)) if j >= 0]
        if not starts:
            return
        i = min(starts)
        block = _balanced(text, i)
        yield block
        i += len(block)


def _balanced(text: str, start: int) -> str:
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return text[start:]


_TAG = re.compile(r"<[^>]+>")
_SOUND = re.compile(r"\[sound:[^\]]*\]")
_BR = re.compile(r"<br\s*/?>|</div>|</li>|</p>", re.I)
# ruby annotations (<rt>, <rp>) repeat the base text, so they are not read
_RUBY = re.compile(r"<(rt|rp)\b[^>]*>(?:(?!</?(?:rt|rp|ruby)\b).)*(?:</\1\s*>)?", re.I | re.S)
_EMBED = re.compile(r"\[sound:|<(img|video|audio|source|iframe|object|embed|svg|math)\b", re.I)


def strip_html(value: str) -> str:
    value = _SOUND.sub("", value or "")
    value = _RUBY.sub("", value)
    value = _BR.sub("\n", value)
    value = _TAG.sub("", value)
    return html.unescape(value).strip()


def has_content(value: str) -> bool:
    """Whether a field holds something: text, or media such as sound, a picture or a video."""
    value = value or ""
    return bool(strip_html(value) or _EMBED.search(value))


# Anki furigana: "本日[ほんじつ]は 尾張[おわり]の" — the base runs back to the last space.
_FURI_BASE = re.compile(r" ?([^ \[\]<>]+)\[([^\]]*)\]")
_BRACKET = re.compile(r"\[([^\]]*)\]")
_KANA = re.compile(r"[぀-ヿㇰ-ㇿｦ-ﾟ\s・、]+")


def _is_reading(value: str) -> bool:
    """Kana (maybe followed by ";accent"); anything else in brackets is a citation or note."""
    head = value.split(";")[0]
    return bool(head.strip()) and bool(_KANA.fullmatch(head))


def furigana_to_kana(value: str) -> str:
    """'本日[ほんじつ]は 尾張[おわり]の' -> 'ほんじつはおわりの' (for TTS)."""

    def swap(m) -> str:
        if not _is_reading(m.group(2)):
            return m.group(0)[: m.start(2) - 1 - m.start(0)]  # keep the word, drop the bracket
        return _kana_part(m.group(1), m.group(2).split(";")[0])

    out = _FURI_BASE.sub(swap, value or "")
    return _BRACKET.sub(lambda m: m.group(0) if _is_reading(m.group(1)) else "", out)


def _kana_part(base: str, reading: str) -> str:
    # "お金[かね]" style bases may carry okurigana before the kanji; keep leading kana.
    lead = re.match(r"^[぀-ヿ]*", base).group(0)
    return lead + reading


def furigana_to_plain(value: str) -> str:
    """'本日[ほんじつ]は 尾張[おわり]の' -> '本日は尾張の'."""
    out = _FURI_BASE.sub(lambda m: m.group(1), value or "")
    return out


def tts_text(value: str) -> str:
    """Field value -> something a TTS engine should speak."""
    text = strip_html(value)
    if "[" in text and "]" in text:
        text = furigana_to_kana(text)
    return re.sub(r"[➡》《]", "", text).strip()


def truncate(value: str, limit: int) -> str:
    value = value or ""
    return value if len(value) <= limit else value[: limit - 1] + "…"
