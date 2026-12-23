"""The Anki add-on without Anki: core.py on its own, and fill.py's rules with stand-ins for aqt."""

from __future__ import annotations

import base64
import importlib
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ADDON = Path(__file__).resolve().parent.parent / "addon" / "ankiscribe"


class NotFoundError(Exception):
    pass


@pytest.fixture
def addon(monkeypatch):
    """core.py, ui.py and fill.py as a package, with anki and aqt replaced by stand-ins."""

    def stub(name, **attrs):
        module = types.ModuleType(name)
        module.__getattr__ = lambda attr: type(attr, (), {})  # any class the add-on imports
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    stub("anki")
    stub("anki.collection", OpChanges=lambda: None)
    stub("anki.errors", NotFoundError=NotFoundError)
    stub("aqt", mw=None)
    stub("aqt.operations")
    stub("aqt.qt")
    stub("aqt.utils")
    package = types.ModuleType("as_addon")
    package.__path__ = [str(ADDON)]
    monkeypatch.setitem(sys.modules, "as_addon", package)
    loaded = SimpleNamespace(**{name: importlib.import_module(f"as_addon.{name}")
                                for name in ("core", "ui", "fill")})
    yield loaded
    for name in ("core", "ui", "fill"):
        sys.modules.pop(f"as_addon.{name}", None)


@pytest.fixture
def core(addon):
    return addon.core


# ------------------------------------------------------------------ settings

def test_settings_are_forgiving(core):
    assert core.server_url({}) == "http://127.0.0.1:8977"
    assert core.server_url({"server_url": " localhost:9000/ "}) == "http://localhost:9000"
    assert core.server_url({"server_url": None}) == "http://127.0.0.1:8977"
    assert core.fill_on_add_types({"fill_on_add": "Mining"}) == ["Mining"]  # not M, i, n...
    assert core.fill_on_add_types({"fill_on_add": ["a", 3]}) == ["a"]
    assert core.fill_on_add_types({"fill_on_add": True}) == []
    assert core.shortcut_key({}) == "Ctrl+Shift+Y"
    assert core.shortcut_key({"shortcut": ""}) == ""
    assert json.loads((ADDON / "config.json").read_text())["fill_on_add"] == []


# ------------------------------------------------------------------ talking to the app

@pytest.fixture
def app():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version = "AnkiScribe/0.2.0", ""

        def do_GET(self):
            self.answer(seen.get("status", 200), b'{"app": "ankiscribe"}')

        def do_POST(self):
            seen["header"] = self.headers.get("X-AnkiScribe")
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.answer(seen.get("status", 200), seen.get("reply", b'{"ok": true}'))

        def answer(self, status, data):
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    seen["url"] = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield seen
    httpd.shutdown()
    httpd.server_close()


def test_request_sends_the_header_and_skips_proxies(core, app, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    assert core.request(app["url"] + "/api/fill", {"model": "猫"}) == {"ok": True}
    assert app["header"] == "1" and app["body"] == {"model": "猫"}


def test_request_reports_what_went_wrong(core, app):
    app.update(status=502, reply=b'{"error": "AnkiConnect is not running"}')
    with pytest.raises(core.ServerError, match="AnkiConnect is not running") as info:
        core.request(app["url"] + "/api/fill", {})
    assert info.value.status == 502
    app.update(status=200, reply=b"<html>not us</html>")
    with pytest.raises(core.ServerError, match="can't be read"):
        core.request(app["url"] + "/api/fill", {})
    with pytest.raises(core.ServerError, match="server_url"):
        core.request("http://[bad/api/fill", {})
    with pytest.raises(core.ServerDown):
        core.request("http://127.0.0.1:1/api/fill", {})


def test_ping_tells_our_app_from_others(core, app):
    assert core.ping(app["url"]) == "ours"
    app["status"] = 404  # an older version has no /api/ping
    assert core.ping(app["url"]) == "ours"
    assert core.ping("http://127.0.0.1:1") == "down"


def test_starting_the_service(core, monkeypatch):
    runs = []
    outcome = {"code": 0, "err": ""}

    def run(command, **kwargs):
        runs.append((command, kwargs["env"]))
        return SimpleNamespace(returncode=outcome["code"], stderr=outcome["err"], stdout="")

    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/anki/lib")
    monkeypatch.setattr(core.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(core.subprocess, "run", run)
    assert core.start_service() == ""
    command, env = runs[0]
    assert command == ["/usr/bin/systemctl", "--user", "start", "ankiscribe.service"]
    assert "LD_LIBRARY_PATH" not in env
    outcome.update(code=5, err="Failed to start ankiscribe.service: Unit ankiscribe.service not found.")
    assert "install_services.sh" in core.start_service()
    outcome.update(code=1, err="Unit is masked.")
    assert core.start_service() == "Unit is masked."
    monkeypatch.setenv("FLATPAK_ID", "net.ankiweb.Anki")
    assert not core.can_start_service()


# ------------------------------------------------------------------ fields

FILLED = ["猫", "[sound:a.mp3]", '<img src="x.png">', '<IMG SRC="x.png">', "<video src=a></video>",
          "<audio controls></audio>", "<svg></svg>", "<math></math>", "<iframe></iframe>", "&amp;"]
EMPTY = ["", "  ", "<br>", "<div><br></div>", "&nbsp;", "<b></b>"]


@pytest.mark.parametrize("value", FILLED)
def test_content_of_any_kind_is_never_overwritten(core, value):
    assert core.has_content(value)


@pytest.mark.parametrize("value", EMPTY)
def test_markup_alone_is_empty(core, value):
    assert not core.has_content(value)


def test_the_add_on_and_the_app_agree_on_empty_fields(core):
    textutil = importlib.import_module("ankiscribe.textutil")
    if not hasattr(textutil, "has_content"):
        pytest.skip("the app has no has_content rule")
    for value in FILLED + EMPTY:
        assert textutil.has_content(value) == core.has_content(value), repr(value)


def test_only_empty_and_untouched_fields_are_written(core):
    sent = {"a": "word", "b": "", "c": "", "d": "old", "e": "<br>"}
    now = {"a": "word", "b": "", "c": "typed meanwhile", "d": "old", "e": "<br>"}
    new = {"a": "other", "b": "B", "c": "C", "d": "D", "e": "E", "f": "not a field", "b2": ""}
    assert core.writable(now, sent, new) == {"b": "B", "e": "E"}


def test_classify_and_chunks(core):
    assert core.classify({"a": "", "b": '<img src="x">'}) == "empty"
    assert core.classify({"a": "x", "b": "[sound:y]"}) == "complete"
    assert core.classify({"a": "x", "b": "<br>"}) == "todo"
    targets = [SimpleNamespace(model="A", i=i) for i in range(17)] + [SimpleNamespace(model="B", i=17)]
    assert [(c[0].model, len(c)) for c in core.chunks(targets)] == [("A", 8), ("A", 8), ("A", 1), ("B", 1)]


def test_one_message_with_results_and_errors(core):
    assert core.note_summary(2, ["no audio", "no audio"]) == "AnkiScribe filled 2 fields; no audio"
    assert core.note_summary(0, ["skipped"]) == "AnkiScribe couldn't fill this note: skipped"
    message = core.batch_summary(16, 20, "Claude usage limit", ["a", "b", "c", "d", "a"], complete=1)
    assert message.splitlines()[0] == "AnkiScribe filled 16 of 20 notes; stopped: Claude usage limit"
    assert "a; b; c (and 1 more)" in message and "1 note had no empty field" in message
    assert core.batch_summary(0, 0, empty=2).splitlines()[0] == "AnkiScribe: nothing to fill"
    assert core.batch_summary(3, 8, "cancelled").endswith("cancelled")


# ------------------------------------------------------------------ writing into a note

class Note(dict):
    def __init__(self, mid=1, nid=5, **fields):
        super().__init__(fields)
        self.mid, self.id, self.tags = mid, nid, []

    def keys(self):  # Anki's returns a list
        return list(super().keys())

    def add_tag(self, tag):
        self.tags.append(tag)


class Media:
    def __init__(self, rename=None):
        self.files, self.rename = {}, rename or {}

    def write_data(self, name, data):
        name = self.rename.get(name, name)
        self.files[name] = data
        return name


AUDIO, UNUSED = "ankiscribe_0123456789abcdef.mp3", "ankiscribe_fedcba9876543210.mp3"


def reply(**fields):
    return {"fields": fields, "tags": ["ai-check spoken"],
            "media": [{"filename": name, "data": base64.b64encode(name.encode()).decode()}
                      for name in (AUDIO, UNUSED, "../evil.mp3", "not-ours.png")]}


def target(addon, note):
    return addon.fill.Target(note.id, "Basic", note.mid, "Deck", {"id": note.id, "fields": dict(note.items())})


def test_merge_stores_only_the_media_it_writes(addon):
    note = Note(Word="word", Audio="", Meaning="")
    sent = target(addon, note)
    note["Meaning"] = "mine"  # typed while the AI was working
    media = Media(rename={AUDIO: "ankiscribe_0123456789abcdef-1.mp3"})
    col = SimpleNamespace(media=media)
    count, problem = addon.fill.merge(col, note, sent, reply(Audio=f"[sound:{AUDIO}]", Meaning="theirs"))
    assert (count, problem) == (1, "")
    assert note == {"Word": "word", "Audio": "[sound:ankiscribe_0123456789abcdef-1.mp3]", "Meaning": "mine"}
    assert list(media.files) == ["ankiscribe_0123456789abcdef-1.mp3"]
    assert note.tags == ["ai-check", "spoken"]


@pytest.mark.parametrize("change", ["word", "type"])
def test_merge_writes_nothing_into_a_note_that_became_another(addon, change):
    note = Note(Word="taberu", Meaning="")
    sent = target(addon, note)
    if change == "word":
        note["Word"] = "nomu"
    else:
        note.mid = 2
    count, problem = addon.fill.merge(SimpleNamespace(media=Media()), note, sent, reply(Meaning="to eat"))
    assert count == 0 and note["Meaning"] == "" and not note.tags
    assert ("taberu" if change == "word" else "note type") in problem


def test_samples_are_the_best_filled_recent_notes(addon):
    notes = {1: Note(a="1", b="2", c="3"), 2: Note(a="only one", b="", c=""), 3: Note(a="x", b="y", c=""),
             4: Note(a="sent", b="now", c="too"), 5: Note(a="p", b="q", c="")}
    col = SimpleNamespace(db=SimpleNamespace(list=lambda sql, *args: [5, 4, 3, 2, 1]), get_note=notes.get)
    assert [s["a"] for s in addon.fill.samples_for(col, 1, {4})] == ["1", "p", "x"]


def test_a_reply_of_the_wrong_length_is_an_error(addon, monkeypatch):
    monkeypatch.setattr(addon.core, "request", lambda url, body, timeout: {"results": []})
    t = addon.fill.Target(1, "Basic", 1, "Deck", {"id": 1, "fields": {}})
    with pytest.raises(addon.core.ServerError, match="unexpected reply"):
        addon.fill.request_fill("http://x", [t], [])
