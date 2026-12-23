"""Clean HTML written by the AI or typed into the page, so only formatting reaches Anki.

The output is always written again from the parsed tokens, never copied from the
input: an allowlist of tags and attributes, text escaped, tags balanced. Anki
runs scripts found in fields, so this is what keeps them out.
"""

from __future__ import annotations

import re
from html.entities import html5
from html.parser import HTMLParser

KEEP = frozenset(
    "b i u s strong em br div span p ul ol li ruby rt rp small sub sup mark hr table thead tbody "
    "tfoot tr td th caption colgroup col a font code pre blockquote h1 h2 h3 h4 h5 h6 dl dt dd img".split()
)
# removed together with everything inside them
DROP = frozenset(
    "script style iframe frame frameset object embed applet svg math template noscript input button "
    "textarea select option link meta base title head audio video source track canvas".split()
)
VOID = frozenset("br hr img col input link meta base source track embed frame".split())
COMMON = frozenset(("class", "style", "title", "lang", "dir"))
EXTRA = {
    "a": {"href"}, "img": {"src", "alt", "width", "height"}, "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"}, "col": {"span"}, "ol": {"start", "reversed", "type"}, "li": {"value"},
    "font": {"color", "size", "face"}, "table": {"border", "cellpadding", "cellspacing"},
}
_BAD_STYLE = ("url(", "expression", "@", "\\", "image-set(")  # anything that can load or run
_LINK = re.compile(r"\s*(https?|mailto):", re.I)


def clean(value: str) -> tuple[str, bool]:
    """(safe HTML, whether anything had to be removed)."""
    value = value or ""
    if "<" not in value and "&" not in value:
        return value.replace("\x00", ""), "\x00" in value
    parser = _Cleaner()
    try:
        parser.feed(value)
        parser.close()
    except Exception:  # too broken for the parser: keep it, but as visible text
        return _text(value), True
    parser.out.extend(f"</{tag}>" for tag in reversed(parser.open))
    return "".join(parser.out), parser.removed


def _text(value: str) -> str:
    return value.replace("\x00", "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _attr(value: str) -> str:
    return _text(value).replace('"', "&quot;")


class _Cleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self.open: list[str] = []  # kept elements not closed yet
        self.dropping: list[str] = []  # removed elements we are inside of
        self.removed = False

    def handle_starttag(self, tag, attrs):
        if self.dropping:
            if tag == "body" and "head" in self.dropping:
                self.dropping.clear()
            elif tag in DROP and tag not in VOID:
                self.dropping.append(tag)
            return
        if tag not in KEEP:
            self.removed = True  # unwrapped, or dropped with its content
            if tag in DROP and tag not in VOID:
                self.dropping.append(tag)
            return
        attributes = self._attributes(tag, attrs)
        if attributes is None:
            self.removed = True
            return
        self.out.append(f"<{tag}{attributes}>")
        if tag not in VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag in DROP:
            self.removed = self.removed or not self.dropping
            return
        depth = len(self.open)
        self.handle_starttag(tag, attrs)
        if len(self.open) > depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.dropping:
            if tag in self.dropping:
                while self.dropping.pop() != tag:
                    pass
                return
            if tag not in self.open:
                return
            self.dropping.clear()  # the element around the removed one has ended
        if tag == "br":
            self.out.append("<br>")  # browsers read </br> as a line break
        elif tag in self.open:
            while True:
                closed = self.open.pop()
                self.out.append(f"</{closed}>")
                if closed == tag:
                    break

    def handle_data(self, data):
        if not self.dropping:
            self.out.append(_text(data))

    def handle_entityref(self, name):
        if not self.dropping:
            self.out.append(f"&{name};" if name + ";" in html5 else f"&amp;{name}")

    def handle_charref(self, name):
        if not self.dropping:
            self.out.append(f"&#{name};")

    def _attributes(self, tag: str, attrs) -> str | None:
        out, seen, has_src = [], set(), False
        for name, value in attrs:
            if name in seen:
                continue
            seen.add(name)
            value = (value or "").replace("\x00", "")
            if name not in COMMON and name not in EXTRA.get(tag, ()):
                self.removed = True
                continue
            if name == "href" and not _LINK.match(value):
                self.removed = True
                continue
            if name == "src":
                if not value.strip() or value.strip() in (".", "..") or any(c in value for c in "/\\:"):
                    self.removed = True
                    continue
                has_src = True
            if name == "style" and any(bad in value.lower() for bad in _BAD_STYLE):
                self.removed = True
                continue
            out.append(" reversed" if name == "reversed" and not value else f' {name}="{_attr(value)}"')
        if tag == "img" and not has_src:
            return None  # pictures come from the collection's media folder only
        return "".join(out)
