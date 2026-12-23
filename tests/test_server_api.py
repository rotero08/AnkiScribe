"""The JSON API the page, the command line and the add-on use."""

import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from ankiscribe import config, health, media, pipeline, providers, server
from test_pipeline import FIELDS, FakeAnki, env, fake_ai  # noqa: F401  (fixture)

REAL_TTS = media.tts  # the env fixture swaps in a fake


class Client:
    def __init__(self, port):
        self.port = port

    def __call__(self, path, body=None, headers=None):
        """(status, decoded JSON or bytes, headers). A body makes it a POST."""
        post = body is not None
        given = {"Content-Type": "application/json", **({"X-AnkiScribe": "1"} if post else {}), **(headers or {})}
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                         data=json.dumps(body).encode() if post else None, headers=given)
        try:
            with urllib.request.urlopen(request, timeout=20) as r:
                status, raw, got = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, raw, got = e.code, e.read(), e.headers
        is_json = got.get("Content-Type", "").startswith("application/json")
        return status, json.loads(raw) if is_json else raw, got

    def ok(self, path, body=None):
        status, data, _ = self(path, body)
        assert status == 200, (status, data)
        return data

    def run(self, text="どんぐり\n樹氷\nよかにせ", **options):
        rid = self.ok("/api/jobs", {"text": text, "options": {"deck": "Mining", "model": "Mining-JP", **options}})["id"]
        return rid, self.wait(rid)

    def wait(self, rid):
        end = time.monotonic() + 10
        while True:
            job = pipeline.get_job(rid)
            if not job.busy():
                return self.ok(f"/api/jobs/{rid}")
            assert time.monotonic() < end, job.snapshot()
            time.sleep(0.02)


@pytest.fixture
def api(env):
    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield Client(httpd.server_address[1])
    end = time.monotonic() + 10
    while any(j.busy() for j in list(pipeline.JOBS.values())) and time.monotonic() < end:
        time.sleep(0.02)
    httpd.shutdown()
    httpd.server_close()


def test_ping_needs_nothing(api, monkeypatch):
    monkeypatch.setattr(pipeline, "anki_from", lambda s: pytest.fail("ping must not reach Anki"))
    monkeypatch.setattr(config, "load", lambda: pytest.fail("ping must not read settings"))
    status, data, headers = api("/api/ping", headers={"Sec-Fetch-Site": "cross-site"})
    assert status == 200 and data == {"app": "ankiscribe", "version": "0.2.0"}
    assert headers["Server"].startswith("AnkiScribe/0.2.0")


def test_status_says_what_is_ready(api):
    data = api.ok("/api/status")
    assert data["version"] == "0.2.0" and data["provider"] == "claude_cli"
    assert data["anki"] == {"ok": True, "version": 6, "profile": "Learner", "error": "", "fix": ""}
    claude = data["providers"]["claude_cli"]
    assert claude["available"] is False and claude["signed_in"] is None and "install" in claude["fix"]
    assert data["tts"]["engine"] == "aivis" and data["tts"]["state"] == "not_running" and not data["tts"]["ok"]
    assert data["local_audio"] == {"ok": False, "used": True,
                                   "fix": "Start the local audio server (its add-on runs inside Anki)"}
    assert data["warnings"] == []
    assert api.ok("/api/status?refresh=1")["anki"]["ok"]


def test_settings_reject_wrong_types_and_report_a_damaged_file(api, env):
    status, data, _ = api("/api/settings", {"audio": {"speed": "fast"}})
    assert status == 400 and "speed" in data["error"] and data["code"] == "bad_request"
    saved = api.ok("/api/settings", {"audio": {"speed": 9}, "nonsense": {"x": 1}})
    assert saved["audio"]["speed"] == 2.0 and "nonsense" not in saved
    (env / "settings.json").write_text("{not json")
    assert api.ok("/api/settings")["audio"]["speed"] == 1.0
    assert [p.name.startswith("settings.json.corrupt-") for p in env.glob("settings.json.*")] == [True]
    assert api.ok("/api/status")["warnings"][0]["id"] == "settings_corrupt"


def test_starting_a_run_is_checked(api):
    good = {"deck": "Mining", "model": "Mining-JP"}
    for body, word in [
        ({"text": "  ", "options": good}, "empty"),
        ({"text": "x", "options": {"deck": "Mining"}}, "deck and a note type"),
        ({"text": "x", "options": {**good, "image_mode": "sometimes"}}, "image_mode"),
        ({"text": "x", "options": {**good, "word_audio": "yes"}}, "word_audio"),
        ({"text": "x", "options": {**good, "provider": "nobody"}}, "unknown AI"),
        ({"text": "x", "options": {**good, "provider_model": "-rf"}}, "model name"),
        ({"text": 5, "options": good}, "text"),
    ]:
        status, data, _ = api("/api/jobs", body)
        assert status == 400 and word in data["error"], (body, data)
    status, data, _ = api("/api/jobs/000000000000")
    assert status == 404 and data["code"] == "not_found"


def test_run_edit_add_and_history(api, env):
    rid, job = api.run()
    assert job["status"] == "ready" and job["term_field"] == "Expression" and job["roles"]["Image"] == "image"
    assert job["sentence_field"] == "Sentence" and job["fields"] == FIELDS
    assert not any(k.startswith("_") for note in job["notes"] for k in note)
    assert job["ai"]["provider"] == "claude_cli" and job["text"].startswith("どんぐり")

    partial = api.ok(f"/api/jobs/{rid}?since={job['version']}")
    assert partial["partial"] and partial["notes"] == []
    assert not api.ok(f"/api/jobs/{rid}?since=nonsense")["partial"]

    edited = api.ok(f"/api/jobs/{rid}/notes/0", {"fields": {"MainDefinition": "<img src=x onerror=a()>acorn"}})
    assert edited["note"]["fields"]["MainDefinition"] == '<img src="x">acorn' and edited["errors"]
    assert edited["version"] > job["version"]
    assert api(f"/api/jobs/{rid}/notes/9", {"include": True})[0] == 404

    status, data, _ = api(f"/api/jobs/{rid}/add", {"indexes": []})
    assert status == 400 and data["error"] == "no notes are selected"
    assert api.ok(f"/api/jobs/{rid}/options", {"deck": "Other", "tags": "later"})["ok"]
    started = api.ok(f"/api/jobs/{rid}/add", {"indexes": [0, 2], "edits": {"2": {"fields": {"Sentence": "new"}}}})
    assert started == {"ok": True, "count": 2}
    job = api.wait(rid)
    assert job["status"] == "done" and job["added"] == 2 and FakeAnki.added[0]["deckName"] == "Other"
    assert FakeAnki.added[1]["fields"]["Sentence"] == "new" and "later" in FakeAnki.added[0]["tags"]

    listed = api.ok("/api/runs")
    assert listed[0]["id"] == rid and listed[0]["added"] == 2 and listed[0]["deck"] == "Other"
    assert api.ok("/api/anki/browse", {"job": rid}) == {"ok": True, "count": 2}
    assert FakeAnki.browsed == "nid:1,2"
    assert api("/api/anki/browse", {"job": rid, "idx": 1})[0] == 404  # nothing like it in Anki
    FakeAnki.notes[9] = {"modelName": "Mining-JP", "tags": [], "fields": {"Expression": "樹氷"}}
    assert api.ok("/api/anki/browse", {"job": rid, "idx": 1}) == {"ok": True, "count": 1}  # the duplicate
    assert FakeAnki.browsed == "nid:9"
    assert api("/api/anki/browse", {"note_ids": []})[0] == 404

    assert api.ok(f"/api/runs/{rid}/delete", {}) == {"ok": True}
    assert api(f"/api/jobs/{rid}")[0] == 404 and api(f"/api/runs/{rid}/delete", {})[0] == 404


def test_cancel_retry_regen_image_and_fill_existing(api, monkeypatch):
    def broken(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            return fake_ai(settings, prompt)
        raise providers.ProviderError("Claude usage limit reached", "usage_limit")

    monkeypatch.setattr(providers, "complete", broken)
    rid, job = api.run()
    assert job["error_code"] == "usage_limit" and {n["status"] for n in job["notes"]} == {"stopped"}
    assert api.ok(f"/api/jobs/{rid}/cancel", {}) == {"ok": True}
    monkeypatch.setattr(providers, "complete", fake_ai)
    assert api.ok(f"/api/jobs/{rid}/retry", {"provider": "agy"}) == {"ok": True, "notes": 3, "parts": 0}
    job = api.wait(rid)
    assert {n["status"] for n in job["notes"]} == {"ready"} and job["ai"]["provider"] == "agy"
    assert api(f"/api/jobs/{rid}/retry", {})[1]["error"] == "nothing to retry"

    done = api.ok(f"/api/jobs/{rid}/notes/0/regen", {"what": "sentence_audio"})
    assert done["errors"] == [] and done["note"]["fields"]["SentenceAudio"]
    assert api(f"/api/jobs/{rid}/notes/0/regen", {"what": "everything"})[0] == 400
    note = api.ok(f"/api/jobs/{rid}/notes/2/image", {"query": "a man"})
    assert note["image_query"] == "a man" and note["fields"]["Image"].startswith("<img")
    assert api.ok(f"/api/jobs/{rid}/notes/2/image", {"clear": True})["fields"]["Image"] == ""

    FakeAnki.notes[3] = {"modelName": "Mining-JP", "tags": [],
                         "fields": {f: "" for f in FIELDS} | {"Expression": "樹氷"}}
    out = api.ok(f"/api/jobs/{rid}/notes/1/fill-existing", {})
    assert out["ok"] and "MainDefinition" in out["filled"] and out["note"]["status"] == "added"


def test_the_assistant_edits_the_run_and_can_be_undone(api, monkeypatch):
    rid, _ = api.run()
    reply = json.dumps({"reply": "done", "actions": [{"type": "note_update", "idx": 0,
                                                       "fields": {"MainDefinition": "tiny"}}]})
    monkeypatch.setattr(providers, "complete", lambda *a, **k: reply)
    out = api.ok("/api/chat", {"messages": [{"role": "user", "content": "shorter"}], "context": {"job_id": rid}})
    assert out["job_id"] == rid and out["applied"][0]["idx"] == 0 and out["errors"] == []
    undone = api.ok(f"/api/jobs/{rid}/undo", {"snapshots": out["undo"]})
    assert undone == {"ok": True, "restored": 1, "skipped": 0, "errors": []}
    assert api.ok(f"/api/jobs/{rid}")["notes"][0]["fields"]["MainDefinition"] == "def どんぐり"


def test_mined_cards(api):
    FakeAnki.notes[5] = {"modelName": "Mining-JP", "tags": [],
                         "fields": {f: "" for f in FIELDS} | {"Expression": "どんぐり"}}
    assert api("/api/mined")[0] == 400
    assert api("/api/mined?model=Mining-JP&days=x")[0] == 400
    found = api.ok("/api/mined?model=Mining-JP&days=2")
    assert [n["id"] for n in found["notes"]] == [5] and found["days"] == 2 and found["more"] is False
    assert api("/api/mined", {"model": "Mining-JP", "note_ids": []})[0] == 400
    rid = api.ok("/api/mined", {"model": "Mining-JP", "note_ids": [5]})["id"]
    job = api.wait(rid)
    assert job["kind"] == "fill" and job["notes"][0]["before"]["Expression"] == "どんぐり"
    api.ok(f"/api/jobs/{rid}/add", {"indexes": [0]})
    api.wait(rid)
    assert FakeAnki.notes[5]["fields"]["MainDefinition"] == "def どんぐり" and not FakeAnki.added


def test_smart_fill(api):
    notes = [{"id": 1, "fields": {f: "" for f in FIELDS} | {"Expression": "どんぐり"}},
             {"id": 2, "fields": {f: "" for f in FIELDS}}]
    out = api.ok("/api/fill", {"model": "Mining-JP", "notes": notes, "options": {"deck": "Mining"}})
    assert out["fatal"] is None
    assert out["results"][0]["fields"]["MainDefinition"] == "def どんぐり" and out["results"][0]["media"]
    assert out["results"][1]["errors"] == ["nothing to go on: type a word first"]
    assert api("/api/fill", {"model": "Mining-JP", "notes": [{"id": 1}]})[0] == 400


def test_the_shared_list(api):
    assert api.ok("/api/draft") == {"changed": True, "rev": 0, "text": "", "instructions": "", "updated": 0,
                                   "source": ""}
    first = api.ok("/api/draft", {"append": "猫", "source": "anki"})
    assert first["rev"] == 1 and first["text"] == "猫" and first["source"] == "anki"
    assert api.ok("/api/draft?since=1") == {"rev": 1, "changed": False}
    assert api.ok("/api/draft?since=0")["changed"]
    saved = api.ok("/api/draft", {"base_rev": 1, "text": "猫\n犬", "instructions": "short", "source": "web"})
    assert saved["rev"] == 2 and saved["instructions"] == "short"
    status, data, _ = api("/api/draft", {"base_rev": 1, "text": "other"})
    assert status == 409 and data["code"] == "conflict" and data["draft"]["text"] == "猫\n犬"
    assert api("/api/draft", {"append": "a\0b"})[0] == 400
    assert api("/api/draft", {"append": "x" * 500_001})[0] == 413
    assert api("/api/draft", {"text": "no base"})[0] == 400


def test_speech_preview_says_when_it_fell_back(api, monkeypatch):
    monkeypatch.setattr(media, "tts", REAL_TTS)
    monkeypatch.setattr(media, "_edge", lambda text, voice, speed=1.0: b"ID3" + text.encode())
    out = api.ok("/api/tts/preview", {"text": "こんにちは"})
    assert out["fallback"] is True and "isn't running" in out["source"]
    assert api.ok("/api/tts/preview", {"text": "hi", "engine": "edge"})["fallback"] is False
    assert api("/api/tts/preview", {"engine": "evil"})[0] == 400


def test_ai_and_anki_errors_carry_their_kind(api, monkeypatch):
    def refuse(*a, **k):
        raise providers.ProviderError("Claude CLI isn't signed in: run `claude auth login`", "signed_out")

    monkeypatch.setattr(providers, "complete", refuse)
    status, data, _ = api("/api/providers/claude_cli/test", {})
    assert status == 502 and data["code"] == "ai" and data["kind"] == "signed_out"
    monkeypatch.setattr(pipeline, "Anki", __import__("ankiscribe.anki").anki.Anki)  # the real one, port 9
    status, data, _ = api("/api/anki/decks")
    assert status == 502 and data["code"] == "anki" and "Anki" in data["error"]


def test_catalog_says_who_is_signed_in(api):
    data = api.ok("/api/ai/catalog")
    assert data["provider"] == "claude_cli"
    for info in data["providers"].values():
        assert {"label", "available", "reason", "model", "models", "efforts", "signed_in", "fix"} <= info.keys()


def test_voice_status_never_wakes_the_engine(api, env):
    engine = socket.socket()
    engine.bind(("127.0.0.1", 0))
    engine.listen()
    engine.setblocking(False)
    try:
        api.ok("/api/settings", {"audio": {"aivis_url": f"http://127.0.0.1:{engine.getsockname()[1]}"}})
        assert api.ok("/api/status")["tts"] == {"engine": "aivis", "ok": True, "state": "ready", "error": "", "fix": ""}
        media.LAST_ENGINE_ERROR["aivis"] = ("synthesis failed: 500", False)
        tts = api.ok("/api/status")["tts"]
        assert tts["state"] == "fallback" and tts["error"] == "synthesis failed: 500" and not tts["ok"]
        with pytest.raises(BlockingIOError):
            engine.accept()  # nothing connected
    finally:
        engine.close()


def test_warns_when_ankiconnect_is_open_to_the_network(api, monkeypatch, tmp_path):
    table = tmp_path / "tcp"
    table.write_text("  sl  local_address rem_address   st\n   0: 00000000:0009 00000000:0000 0A\n")
    monkeypatch.setattr(health, "PROC_TABLES", (str(table),))
    assert [w["id"] for w in api.ok("/api/status")["warnings"]] == ["anki_open_network"]
    table.write_text("  sl  local_address rem_address   st\n   0: 0100007F:0009 00000000:0000 0A\n")
    assert api.ok("/api/status")["warnings"] == []


def test_a_sign_out_seen_in_use_shows_in_the_status(api, monkeypatch, tmp_path):
    (tmp_path / "agy").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "agy").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    assert api.ok("/api/status?refresh=1")["providers"]["agy"]["signed_in"] is None
    providers._remember("agy", config.load()["providers"]["agy"], False)
    info = api.ok("/api/status?refresh=1")["providers"]["agy"]  # the CLI still can't say
    assert info["signed_in"] is False and info["fix"] == "run `agy login`" and info["reason"] == "not signed in"
