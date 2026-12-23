"""Effort flags, the assistant's actions, note edits."""

import json

import pytest

from ankiscribe import chat, config, media, pipeline, providers
from test_pipeline import FakeAnki, env  # noqa: F401  (fixture)


def test_cli_commands_carry_model_and_effort(monkeypatch):
    seen = []

    def fake_run(cmd, stdin, timeout, env=None):
        seen.append(cmd)
        if cmd[0] == "claude":
            return json.dumps({"result": "{}", "is_error": False})
        if cmd[0] == "agy":
            return json.dumps({"status": "SUCCESS", "response": "{}"})
        return json.dumps({"type": "text", "part": {"text": "{}"}})

    monkeypatch.setattr(providers, "_run", fake_run)
    s = config.load()
    for name in ("claude_cli", "agy", "opencode"):
        providers.complete(pipeline.with_provider(s, name, "m1", "high"), "hi")
    claude, agy, oc = seen
    assert claude[claude.index("--model") + 1] == "m1" and claude[claude.index("--effort") + 1] == "high"
    assert agy[agy.index("--model") + 1] == "m1" and agy[agy.index("--effort") + 1] == "high"
    assert oc[oc.index("-m") + 1] == "m1" and oc[oc.index("--variant") + 1] == "high"


def test_api_bodies_carry_effort(monkeypatch):
    bodies = []

    def fake_post(url, body, headers, timeout):
        bodies.append(body)
        if "anthropic" in url:
            return {"content": [{"type": "text", "text": "{}"}]}
        return {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}

    monkeypatch.setattr(providers, "_post_json", fake_post)
    s = config.load()
    s["providers"]["anthropic_api"]["api_key"] = s["providers"]["gemini_api"]["api_key"] = "k"
    providers.complete(pipeline.with_provider(s, "anthropic_api", None, "max"), "hi")
    providers.complete(pipeline.with_provider(s, "gemini_api", "gemini-3-flash", "xhigh"), "hi")
    assert bodies[0]["output_config"] == {"effort": "max"} and bodies[0]["thinking"] == {"type": "adaptive"}
    assert bodies[1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}


def _ready_job():
    job = pipeline.Job(config.load(), "どんぐり\n樹氷\nよかにせ", {
        **config.DEFAULTS["bulk"], "deck": "Mining", "model": "Mining-JP"})
    job.run()
    assert job.status == "ready", job.error
    pipeline.JOBS[job.id] = job
    return job


def test_sentence_edit_gets_new_audio(env):
    job = _ready_job()
    old_audio = job.notes[0]["fields"]["SentenceAudio"]
    job.update_note(0, {"Sentence": "<b>どんぐり</b>を拾った。"})
    assert job.notes[0]["fields"]["Sentence"] == "<b>どんぐり</b>を拾った。"
    assert job.notes[0]["fields"]["SentenceAudio"] != old_audio
    assert job.notes[0]["fields"]["SentenceAudio"].startswith("[sound:ankiscribe_")


def test_chat_applies_note_actions_and_returns_editor_actions(env, monkeypatch):
    job = _ready_job()
    reply = {"reply": "Done.", "actions": [
        {"type": "note_update", "idx": 0, "fields": {"MainDefinition": "acorn"}},
        {"type": "note_include", "idx": [1, 2], "value": False},
        {"type": "editor_replace", "find": "樹氷", "replace": ""},
        {"type": "add_to_anki"},
        {"type": "option_set", "key": "api_key", "value": "x"},  # not allowed: dropped
    ]}
    captured = {}

    def fake_complete(settings, prompt, schema=None, timeout=300, provider=None):
        captured["prompt"] = prompt
        return "```json\n" + json.dumps(reply) + "\n```"

    monkeypatch.setattr(providers, "complete", fake_complete)
    out = chat.run(config.load(), [{"role": "user", "content": "shorter please"}],
                   {"editor": "どんぐり\n樹氷", "options": {"deck": "Mining", "model": "Mining-JP"}, "job_id": job.id, "focus": 0})
    assert "LEARNER: shorter please" in captured["prompt"] and '"idx": 0' in captured["prompt"]
    assert job.notes[0]["fields"]["MainDefinition"] == "acorn"
    assert not job.notes[1]["include"] and not job.notes[2]["include"]
    assert [a["type"] for a in out["actions"]] == ["editor_replace", "add_to_anki"]
    assert len(out["undo"]) == 3

    chat.undo(job, out["undo"])
    assert job.notes[0]["fields"]["MainDefinition"] == "def どんぐり"
    assert job.notes[2]["include"] and not job.notes[1]["include"]  # 樹氷 was a duplicate, unticked before


def test_chat_plain_answer_without_json(env, monkeypatch):
    monkeypatch.setattr(providers, "complete", lambda *a, **k: "樹氷 means rime-covered trees.")
    out = chat.run(config.load(), [{"role": "user", "content": "what is 樹氷"}], {"editor": ""})
    assert out["reply"].startswith("樹氷") and out["actions"] == []


def test_tts_falls_back_to_edge_when_engine_is_down(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "CACHE", tmp_path)
    monkeypatch.setattr(media, "_edge", lambda text, voice, speed=1.0: b"mp3" + text.encode())
    s = config.load()
    s["audio"]["aivis_url"] = "http://127.0.0.1:9"  # nothing listens there
    res = media.tts(s, "こんにちは")
    assert res["source"].startswith("ja-JP-NanamiNeural") and "AivisSpeech isn't running" in res["source"]
    assert media.LAST_ENGINE_ERROR["aivis"] == ("AivisSpeech isn't running", True)  # shown in the readiness panel


def test_settings_store_only_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    config.update({"audio": {"speed": 0.9}})
    saved = json.loads((tmp_path / "settings.json").read_text())
    assert saved == {"audio": {"speed": 0.9}}
    assert config.load()["audio"]["tts_engine"] == "aivis"


def test_the_assistant_prompt_stays_small_on_a_huge_run(env, monkeypatch):
    job = _ready_job()
    job.notes = [{**job.notes[0], "idx": i, "term": f"単語{i}", "fields": {**job.notes[0]["fields"],
                 "MainDefinition": "とても長い説明" * 200}} for i in range(600)]
    seen = {}

    def reply(settings, prompt, schema=None, timeout=300, provider=None):
        seen["prompt"] = prompt
        return json.dumps({"reply": "ok", "actions": [{"type": "editor_set", "text": "short"}]})

    monkeypatch.setattr(providers, "complete", reply)
    messages = [{"role": "user", "content": "長い" * 5000}] * 12 + [{"role": "user", "content": "the last one"}]
    out = chat.run(config.load(), messages, {"job_id": job.id, "editor": "あ" * 200_000, "focus": 500,
                                             "instructions": "べ" * 10_000})
    size = len(seen["prompt"].encode())
    assert size < 100_000 and "LEARNER: the last one" in seen["prompt"] and '"idx": 500' in seen["prompt"]
    assert "more notes not shown" in seen["prompt"]
    assert out["actions"] == [] and out["errors"] == [
        "the text is too long to rewrite whole; I can only replace or add"]
