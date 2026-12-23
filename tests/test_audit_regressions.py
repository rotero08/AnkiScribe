"""Audit findings that the other test files don't pin down."""

import json
import socket
import struct
import threading

import pytest

from ankiscribe import chat, config, media, pipeline, providers
from ankiscribe.anki import Anki, AnkiError
from test_pipeline import FakeAnki, env, fake_ai  # noqa: F401  (fixture)
from test_runs import ready_job, wait_until


def hung_up_server(how):
    """A listener that takes a connection and then closes it, resets it or never answers."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    held = []

    def serve():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            c.recv(65536)
            if how == "reset":
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            if how == "silent":
                held.append(c)
            else:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    return s, f"http://127.0.0.1:{s.getsockname()[1]}"


@pytest.mark.parametrize("how", ["close", "reset", "silent"])
def test_a_dropped_or_slow_ankiconnect_is_an_anki_error(how):
    sock, url = hung_up_server(how)
    try:
        with pytest.raises(AnkiError, match="not answering|isn't open") as e:
            Anki(url).call("version", timeout=1)
        assert url not in str(e.value) and url in e.value.detail
    finally:
        sock.close()


def test_adding_never_stays_stuck(env, monkeypatch):
    job = ready_job()

    def boom(self, action, **kw):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(FakeAnki, "call", boom)
    try:
        job.add([0], {})
    except RuntimeError:
        pass
    assert job.status != "adding" and job.notes[0]["status"] != "added"


def test_one_note_with_a_full_disk_or_odd_reply_does_not_end_the_run(env, monkeypatch):
    def picture(settings, query, prompt="", skip=0):
        raise OSError(28, "No space left on device")

    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            return fake_ai(settings, prompt)
        data = json.loads(fake_ai(settings, prompt).split("\n", 1)[1].rsplit("\n", 1)[0])
        data["notes"][1]["fields"] = ["not", "a", "mapping"]
        data["notes"][2]["tags"] = 3
        return json.dumps(data)

    monkeypatch.setattr(media, "make_image", picture)
    monkeypatch.setattr(providers, "complete", ai)
    job = ready_job()
    acorn, rime, dialect = job.notes
    assert acorn["status"] == "ready" and "No space left" in acorn["error"]
    assert rime["status"] == "error" and dialect["status"] == "ready"


def test_a_gemini_picture_reply_without_candidates_is_a_media_error(env, monkeypatch):
    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, *a):
            return b'{"candidates": []}'

    monkeypatch.setattr(media.urllib.request, "urlopen", lambda *a, **k: Reply())
    s = config.load()
    s["providers"]["gemini_api"]["api_key"] = "k"
    with pytest.raises(media.MediaError):
        media.gemini_image(s, "acorn")


@pytest.mark.parametrize("stop_reason, kind", [("max_tokens", "truncated"), ("refusal", "refused")])
def test_a_cut_off_or_refused_claude_reply_says_so(monkeypatch, stop_reason, kind):
    monkeypatch.setattr(providers, "_post_json", lambda *a, **k: {"stop_reason": stop_reason, "content": []})
    with pytest.raises(providers.ProviderError) as e:
        providers._anthropic_api({"api_key": "k"}, "x", None, 5)
    assert e.value.kind == kind and "JSON" not in str(e.value)


def test_odd_ai_values_become_nothing_not_text():
    assert pipeline.tag_list("slang") == ["slang"]
    note = {"fields": {"Expression": "a", "MainDefinition": ""}, "tags": []}
    cfg = {"fields": {"MainDefinition": {"role": "text"}}}
    pipeline.apply_text(cfg, note, {"fields": {"MainDefinition": None}, "reading": None, "tags": None})
    assert note["fields"]["MainDefinition"] == "" and note["reading"] == "" and note["tags"] == []
    assert pipeline._items([{"term": None}, {"term": "草", "hint": None}], "草") == [
        {"term": "草", "hint": "", "context": "", "source": "草"}]


def test_the_same_spelling_with_two_meanings_stays_two_words():
    items = [{"term": "生", "hint": "raw", "context": "", "source": ""},
             {"term": "生", "hint": "draught beer", "context": "", "source": ""},
             {"term": "生", "hint": "", "context": "", "source": ""}]
    assert [i["hint"] for i in pipeline._dedupe(items)] == ["raw", "draught beer"]


def test_undo_brings_back_what_the_audio_says(env, monkeypatch):
    job = ready_job()
    said = job.notes[0]["tts_sentence"]
    reply = {"reply": "ok", "actions": [{"type": "note_update", "idx": 0, "fields": {"Sentence": "別の文。"}}]}
    monkeypatch.setattr(providers, "complete", lambda *a, **k: json.dumps(reply))
    out = chat.run(config.load(), [{"role": "user", "content": "x"}], {"job_id": job.id})
    assert job.notes[0]["tts_sentence"] != said
    chat.undo(job, out["undo"])
    assert job.notes[0]["tts_sentence"] == said


def test_new_audio_works_even_if_audio_was_off_for_the_run(env):
    job = ready_job(sentence_audio=False)
    assert not job.notes[0]["fields"]["SentenceAudio"]
    assert job.regen(0, "sentence_audio") == []
    assert job.notes[0]["fields"]["SentenceAudio"].startswith("[sound:")


def test_the_next_picture_goes_round_the_results(env, monkeypatch):
    monkeypatch.setattr(media, "image_candidates", lambda q: [{"url": "u1", "credit": "a"}, {"url": "u2", "credit": "b"}])
    monkeypatch.setattr(media, "fetch_image", lambda url: url + ".jpg")
    assert [media.search_image("acorn", skip=n)["file"] for n in range(4)] == ["u1.jpg", "u2.jpg", "u1.jpg", "u2.jpg"]


def test_sign_in_variables_reach_the_cli(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    got = providers._clean_env()
    assert got["CLAUDE_CODE_OAUTH_TOKEN"] == "t" and got["CLAUDE_CODE_USE_BEDROCK"] == "1" and "CLAUDECODE" not in got


def test_edits_made_during_a_rewrite_win(env, monkeypatch):
    job = ready_job()
    go, asked = threading.Event(), threading.Event()

    def slow(settings, prompt, schema=None, timeout=300, provider=None):
        asked.set()
        assert go.wait(10)
        return fake_ai(settings, prompt).replace("def ", "rewritten ")

    monkeypatch.setattr(providers, "complete", slow)
    worker = threading.Thread(target=job.regen, args=(0, "text"))
    worker.start()
    edit = threading.Thread(target=job.update_note, args=(0, {"Sentence": "私の文。"}, ["mine"]))
    try:
        assert asked.wait(10)
        edit.start()
        wait_until(lambda: job.notes[0]["fields"]["Sentence"] == "私の文。", "the edit")
    finally:
        go.set()
    worker.join(10)
    edit.join(10)
    wait_until(lambda: not job.notes[0]["busy"], "the rewrite")
    note = job.notes[0]
    assert note["fields"]["MainDefinition"].startswith("rewritten ") and note["fields"]["Sentence"] == "私の文。"
    assert note["tags"] == ["mine"]
    assert note["fields"]["SentenceAudio"] == f"[sound:{media._save('私の文。'.encode(), 'mp3')}]"


def test_the_assistant_edit_of_an_added_note_reaches_anki(env, monkeypatch):
    job = ready_job()
    job.add([0], {})
    nid = job.notes[0]["note_id"]
    reply = {"reply": "ok", "actions": [{"type": "note_update", "idx": 0, "fields": {"MainDefinition": "shorter"}}]}
    monkeypatch.setattr(providers, "complete", lambda *a, **k: json.dumps(reply))
    out = chat.run(config.load(), [{"role": "user", "content": "x"}], {"job_id": job.id})
    assert out["errors"] == [] and FakeAnki.notes[nid]["fields"]["MainDefinition"] == "shorter"


def test_language_codes_pick_the_right_voice(env, monkeypatch):
    said = []
    monkeypatch.undo()  # the real media.tts, not the env stub
    monkeypatch.setattr(media, "CACHE", env / "media")
    monkeypatch.setattr(media, "_edge", lambda text, voice, speed=1.0: said.append(voice) or b"ID3" + voice.encode())
    s = config.load()
    s["audio"]["tts_engine"] = "edge"
    for lang in ("ja-JP", "jp", "", "pt", "it", "ru-RU"):
        media.tts(s, "text", lang)
    assert said == [s["audio"]["voices"][k] for k in ("ja", "ja", "ja", "pt", "it", "ru")]


def test_a_note_anki_will_not_take_says_why_before_add(env, monkeypatch):
    monkeypatch.setattr(FakeAnki, "can_add", lambda self, notes: [
        {"canAdd": False, "error": "cannot create note because it is empty"} for _ in notes])
    job = ready_job()
    assert all(n["cant_add"] == "cannot create note because it is empty" and not n["include"] for n in job.notes)
