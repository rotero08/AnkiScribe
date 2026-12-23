"""The list being written, kept on disk so the page, the CLI and Anki share it."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager

from . import config

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MAX_CHARS = 500_000
log = logging.getLogger("ankiscribe")
_thread_lock = threading.Lock()


class BadDraft(ValueError):
    pass


class TooLarge(BadDraft):
    pass


class Conflict(Exception):
    """The draft changed since `base_rev`; `draft` is what it holds now."""

    def __init__(self, draft: dict):
        super().__init__("the list changed somewhere else")
        self.draft = draft


def _path():
    return config.CONFIG_DIR / "draft.json"


@contextmanager
def _locked():
    """One writer at a time, across processes (`ankiscribe add` writes here too)."""
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with _thread_lock:
        if fcntl is None:
            yield
            return
        fd = os.open(config.CONFIG_DIR / "draft.lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _empty() -> dict:
    return {"rev": 0, "text": "", "instructions": "", "updated": 0, "source": ""}


def load() -> dict:
    path = _path()
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
        return {"rev": int(data["rev"]), "text": str(data.get("text", "")),
                "instructions": str(data.get("instructions", "")), "updated": float(data.get("updated", 0)),
                "source": str(data.get("source", ""))}
    except FileNotFoundError:
        return _empty()
    except (ValueError, KeyError, TypeError) as e:
        log.warning("%s is damaged (%s), starting an empty list", path, e)
        os.replace(path, path.with_name(f"draft.json.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"))
        return _empty()


def _clean(value, name: str) -> str:
    if not isinstance(value, str):
        raise BadDraft(f"{name} must be text")
    if "\0" in value:
        raise BadDraft("that is binary data, not text")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    _check_size(value)
    return value


def _check_size(value: str) -> None:
    if len(value) > MAX_CHARS:
        raise TooLarge(f"the list is over {MAX_CHARS:,} characters: add it to Anki in parts")


def _write(draft: dict) -> dict:
    fd, tmp = tempfile.mkstemp(dir=config.CONFIG_DIR, prefix=".draft-", suffix=".tmp")  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(draft, f, ensure_ascii=False)
        os.replace(tmp, _path())
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return draft


def append(text: str, source: str = "") -> dict:
    """Add lines at the end."""
    add = _clean(text, "text").strip("\n")
    with _locked():
        draft = load()
        if not add.strip():
            return draft
        new = draft["text"].rstrip("\n") + "\n" + add if draft["text"].strip() else add
        _check_size(new)
        return _write({**draft, "rev": draft["rev"] + 1, "text": new, "updated": time.time(),
                       "source": str(source or "")[:20]})


def replace(base_rev: int, text: str, instructions: str | None = None, source: str = "") -> dict:
    """Save the whole list, if it is still the version (`base_rev`) the writer started from."""
    if not isinstance(base_rev, int) or isinstance(base_rev, bool):
        raise BadDraft("base_rev must be a number")
    text = _clean(text, "text")
    if instructions is not None:
        instructions = _clean(instructions, "instructions")
    with _locked():
        draft = load()
        if base_rev != draft["rev"]:
            raise Conflict(draft)
        if instructions is None:
            instructions = draft["instructions"]
        if (text, instructions) == (draft["text"], draft["instructions"]):
            return draft
        return _write({"rev": draft["rev"] + 1, "text": text, "instructions": instructions,
                       "updated": time.time(), "source": str(source or "")[:20]})
