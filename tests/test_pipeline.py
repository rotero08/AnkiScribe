"""End-to-end run with a fake AI, fake Anki and fake media."""

import json
import threading
import time
import urllib.request

import pytest

from ankiscribe import config, media, pipeline, providers, server

FIELDS = ["Expression", "ExpressionReading", "ExpressionAudio", "MainDefinition", "Sentence", "SentenceAudio",
          "Image", "PitchPosition", "*IsSentenceCard"]
SAMPLE = {"Expression": "平定", "ExpressionReading": "へいてい", "ExpressionAudio": "[sound:a.mp3]",
          "MainDefinition": "suppression", "Sentence": "<b>平定</b>した", "SentenceAudio": "[sound:b.mp3]",
          "Image": '<img src="c.jpg">', "PitchPosition": "[0]", "*IsSentenceCard": "x"}

SAMPLE2 = {**SAMPLE, "Expression": "和睦", "ExpressionReading": "わぼく", "MainDefinition": "peace"}


class FakeAnki:
    added: list = []
    stored: dict = {}
    notes: dict = {}  # id -> {"modelName", "fields", "tags"}
    browsed: str = ""

    def __init__(self, *a):
        pass

    def fields(self, model):
        return FIELDS

    def samples(self, model, deck="", limit=3, exclude=()):
        return [SAMPLE, SAMPLE2]

    def can_add(self, notes):
        return [{"canAdd": n["fields"]["Expression"] != "樹氷", "error": None if n["fields"]["Expression"] != "樹氷" else "cannot create note because it is a duplicate"} for n in notes]

    def store_media(self, name, data):
        FakeAnki.stored[name] = data
        return name

    def call(self, action, **kw):
        assert action == "addNote"
        note = kw["note"]
        FakeAnki.added.append(note)
        nid = len(FakeAnki.added)
        FakeAnki.notes[nid] = {"modelName": note["modelName"], "fields": dict(note["fields"]),
                               "tags": list(note["tags"])}
        return nid

    def version(self):
        return 6

    def decks(self):
        return ["Mining"]

    def models(self):
        return ["Mining-JP"]

    def active_profile(self):
        return "Learner"

    def model_id(self, name):
        return 1

    def notes_info(self, ids):
        def info(i):
            n = FakeAnki.notes[i]
            return {"noteId": i, "modelName": n["modelName"], "tags": list(n["tags"]),
                    "fields": {f: {"value": v, "order": k} for k, (f, v) in enumerate(n["fields"].items())}}
        return [info(i) if i in FakeAnki.notes else {} for i in ids]

    def find_notes(self, query):
        if query.startswith('"dupe:'):
            value = query.split(",", 1)[1][:-1]
            return [i for i, n in FakeAnki.notes.items() if next(iter(n["fields"].values())) == value]
        return list(FakeAnki.notes)

    def update_fields(self, note_id, fields):
        FakeAnki.notes[note_id]["fields"].update(fields)

    def set_tags(self, note_id, tags):
        FakeAnki.notes[note_id]["tags"] = list(tags)

    def add_tags(self, ids, tags):
        for i in ids:
            FakeAnki.notes[i]["tags"] = sorted({*FakeAnki.notes[i]["tags"], *tags})

    def remove_tags(self, ids, tags):
        for i in ids:
            FakeAnki.notes[i]["tags"] = [t for t in FakeAnki.notes[i]["tags"] if t not in tags]

    def gui_browse(self, query):
        FakeAnki.browsed = query


def fake_ai(settings, prompt, schema=None, timeout=300, provider=None):
    if "clean list" in prompt:
        return json.dumps({"items": [
            {"term": "どんぐり", "hint": "", "context": ""},
            {"term": "樹氷", "hint": "", "context": ""},
            {"term": "よかにせ", "hint": "handsome man", "context": "Kagoshima dialect"},
        ]})
    items = [json.loads(line) for line in prompt.split("ITEMS:\n", 1)[1].split("\n\nReply", 1)[0].splitlines()]
    return "```json\n" + json.dumps({"notes": [
        {"i": it["i"], "fields": {"Expression": it["term"], "MainDefinition": "def " + it["term"],
                                  "Sentence": f"<b>{it['term']}</b>です", "ExpressionReading": "よみ"},
         "reading": "よみ", "lang": "ja", "tts_word": "よみ", "tts_sentence": it["term"] + "です",
         "image_query": "acorn" if it["term"] == "どんぐり" else "", "tags": ["test tag"]}
        for it in items
    ]}) + "\n```"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(media, "CACHE", tmp_path / "media")
    monkeypatch.setattr(pipeline, "Anki", FakeAnki)
    monkeypatch.setattr(providers, "complete", fake_ai)
    monkeypatch.setattr(media, "local_word_audio", lambda s, t, r="": {"file": media._save(b"rec" + t.encode(), "mp3"), "source": "NHK16", "pitch": 3})
    monkeypatch.setattr(media, "tts", lambda s, t, lang="ja": {"file": media._save(t.encode(), "mp3"), "source": "tts"})
    monkeypatch.setattr(media, "make_image", lambda s, q, p="", skip=0: {"file": media._save(f"{q}{skip}".encode(), "jpg"), "source": "search"})
    FakeAnki.added, FakeAnki.stored, FakeAnki.notes = [], {}, {}
    return tmp_path


def test_job_end_to_end(env):
    job = pipeline.Job(config.load(), "どんぐり\n樹氷\nKagoshimaben:\nよかにせ", {
        **config.DEFAULTS["bulk"], "deck": "Mining", "model": "Mining-JP", "tags": "ankiscribe"})
    job.run()
    snap = job.snapshot()
    assert snap["status"] == "ready", snap["error"]
    notes = {n["term"]: n for n in snap["notes"]}
    d = notes["どんぐり"]
    assert d["fields"]["MainDefinition"] == "def どんぐり"
    assert d["fields"]["ExpressionAudio"].startswith("[sound:ankiscribe_")
    assert d["fields"]["SentenceAudio"].startswith("[sound:ankiscribe_")
    assert d["fields"]["Image"].startswith('<img src="ankiscribe_')
    assert d["fields"]["PitchPosition"] == "[3]"
    assert d["fields"]["*IsSentenceCard"] == "x"
    assert d["tags"] == ["ankiscribe", "test_tag"]
    assert notes["樹氷"]["fields"]["Image"] == ""          # abstract: no picture
    assert notes["樹氷"]["duplicate"] and not notes["樹氷"]["include"]

    job.add([n["idx"] for n in snap["notes"] if n["include"]], {"0": {"fields": {"MainDefinition": "edited"}}})
    assert job.status == "done"
    assert len(FakeAnki.added) == 2
    assert FakeAnki.added[0]["fields"]["MainDefinition"] == "edited"
    assert FakeAnki.added[0]["deckName"] == "Mining" and FakeAnki.added[0]["modelName"] == "Mining-JP"
    assert len(FakeAnki.stored) == 5  # どんぐり: 2 audio + picture; よかにせ: 2 audio


def test_fill_existing_only_empty(env):
    note = {"id": 1, "fields": {f: "" for f in FIELDS} | {"Expression": "どんぐり", "MainDefinition": "mine"}}
    res = pipeline.fill_existing(config.load(), "Mining-JP", [note], {})[0]
    assert "MainDefinition" not in res["fields"]
    assert res["fields"]["Sentence"] == "<b>どんぐり</b>です"
    assert {m["filename"] for m in res["media"]} == set(pipeline.MEDIA_REF.findall(" ".join(res["fields"].values())))


def test_server_guards_and_job_api(env):
    httpd = server.serve(0)
    port = httpd.server_address[1]
    server.Handler.port = port
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def req(path, body=None, headers=None):
        r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                   headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        assert req("/")[0] == 200
        assert req("/api/anki/decks")[1] == b'["Mining"]'
        # POST without the header, or from another site, is refused
        assert req("/api/jobs", {"text": "x"})[0] == 403
        assert req("/api/jobs", {"text": "x"}, {"X-AnkiScribe": "1", "Origin": "https://evil.example"})[0] == 403
        # wrong Host header (DNS rebinding) is refused
        assert req("/api/status", headers={"Host": "evil.example:%d" % port})[0] == 403
        assert req("/../pyproject.toml")[0] == 404
        code, body = req("/api/jobs", {"text": "どんぐり", "options": {"deck": "Mining", "model": "Mining-JP"}}, {"X-AnkiScribe": "1"})
        assert code == 200, body
        jid = json.loads(body)["id"]
        job = pipeline.JOBS[jid]  # exists
        assert req("/api/settings")[0] == 200
        deadline = time.monotonic() + 10  # let it finish while the fakes are still in place
        while job.busy() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert job.status == "ready", job.error
    finally:
        httpd.shutdown()
