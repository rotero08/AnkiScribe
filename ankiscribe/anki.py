"""Talks to Anki through AnkiConnect (http://127.0.0.1:8765 by default)."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .textutil import has_content


class AnkiError(RuntimeError):
    """The message is for the learner; `detail` says what happened underneath."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_local(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "::1") or host.startswith("127.")


def urlopen(req, timeout: float):
    """urllib's urlopen, but localhost never goes through an http_proxy."""
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    return (_DIRECT.open if is_local(url) else urllib.request.urlopen)(req, timeout=timeout)


class Anki:
    def __init__(self, url: str, api_key: str = ""):
        self.url = url.rstrip("/") or "http://127.0.0.1:8765"
        self.api_key = api_key

    def call(self, action: str, timeout: int = 30, **params):
        body = {"action": action, "version": 6, "params": params}
        if self.api_key:
            body["key"] = self.api_key
        try:
            req = urllib.request.Request(
                self.url, data=json.dumps(body).encode(), headers={"content-type": "application/json"}
            )
            with urlopen(req, timeout) as r:
                raw = r.read()
        except urllib.error.URLError as e:
            raise AnkiError("Anki isn't open. Open it and try again.", f"AnkiConnect at {self.url}: {e.reason}")
        except (OSError, http.client.HTTPException) as e:  # hung up or too slow
            raise AnkiError("Anki is not answering (is it busy, or showing a dialog?). Try again.",
                            f"AnkiConnect at {self.url}: {type(e).__name__}: {e}")
        except ValueError as e:
            raise AnkiError(f"bad AnkiConnect address {self.url}: {e}")
        try:
            data = json.loads(raw)
        except ValueError:
            raise AnkiError("AnkiConnect sent a reply that is not JSON")
        if not isinstance(data, dict):
            raise AnkiError("AnkiConnect sent an unexpected reply")
        if data.get("error"):
            raise AnkiError(str(data["error"]))
        return data.get("result")

    def version(self) -> int:
        v = self.call("version", timeout=3)
        if not isinstance(v, int):
            raise AnkiError("AnkiConnect sent an unexpected reply")
        return v

    def active_profile(self) -> str | None:
        """The open Anki profile (None on AnkiConnect versions that can't say)."""
        try:
            return self.call("getActiveProfile", timeout=3)
        except AnkiError:
            return None

    def decks(self) -> list[str]:
        return sorted(self.call("deckNames") or [])

    def models(self) -> list[str]:
        return sorted(self.call("modelNames") or [])

    def model_id(self, name: str) -> int:
        ids = self.call("modelNamesAndIds") or {}
        if name not in ids:
            raise AnkiError(f"there is no note type called “{name}” in Anki")
        return ids[name]

    def fields(self, model: str) -> list[str]:
        return self.call("modelFieldNames", modelName=model)

    def find_notes(self, query: str) -> list[int]:
        return self.call("findNotes", query=query) or []

    def notes_info(self, ids) -> list[dict]:
        return self.call("notesInfo", notes=list(ids), timeout=60) or []

    def samples(self, model: str, deck: str = "", limit: int = 3, exclude=()) -> list[dict]:
        """Well filled recent notes of a note type, to show the AI your house style."""
        query = f'"note:{esc(model)}"'
        ids = self.find_notes(query + (f' "deck:{esc(deck)}"' if deck else ""))
        if not ids and deck:
            ids = self.find_notes(query)
        ids = [i for i in sorted(ids, reverse=True) if i not in set(exclude)][:30]
        if not ids:
            return []
        notes = [{k: v["value"] for k, v in n["fields"].items()} | {"_tags": n.get("tags", [])}
                 for n in self.notes_info(ids) if n and n.get("fields")]
        # newest first, but prefer the ones with the most fields filled
        notes.sort(key=lambda n: -sum(has_content(v) for k, v in n.items() if k != "_tags"))
        return notes[:limit]

    def can_add(self, notes: list[dict]) -> list[dict]:
        """[{canAdd, error}] for each note (duplicate check)."""
        try:
            return self.call("canAddNotesWithErrorDetail", notes=notes)
        except AnkiError:
            return [{"canAdd": ok, "error": None if ok else "duplicate"} for ok in self.call("canAddNotes", notes=notes)]

    def store_media(self, filename: str, data_b64: str) -> str:
        return self.call("storeMediaFile", filename=filename, data=data_b64, timeout=60)

    def add_notes(self, notes: list[dict]) -> list:
        return self.call("addNotes", notes=notes, timeout=120)

    def update_fields(self, note_id: int, fields: dict) -> None:
        self.call("updateNoteFields", note={"id": note_id, "fields": fields})

    def set_tags(self, note_id: int, tags: list[str]) -> None:
        self.call("updateNoteTags", note=note_id, tags=list(tags))

    def add_tags(self, ids: list[int], tags) -> None:
        self.call("addTags", notes=list(ids), tags=" ".join(tags))

    def remove_tags(self, ids: list[int], tags) -> None:
        self.call("removeTags", notes=list(ids), tags=" ".join(tags))

    def gui_browse(self, query: str) -> None:
        self.call("guiBrowse", query=query)


def esc(s: str) -> str:
    """Escape a value inside a quoted Anki search term (note: and deck: treat * and _ as wildcards)."""
    return esc_dupe(s).replace("*", "\\*").replace("_", "\\_")


def esc_dupe(s: str) -> str:
    """For "dupe:", which compares literally."""
    return s.replace("\\", "\\\\").replace('"', '\\"')
