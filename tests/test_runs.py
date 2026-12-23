"""Runs: saved to disk, stopped, retried, added, filled and undone."""

import json
import threading
import time

import pytest

from ankiscribe import chat, config, media, pipeline, providers, runs
from ankiscribe.anki import AnkiError
from test_pipeline import FIELDS, FakeAnki, env, fake_ai  # noqa: F401  (fixture)

WORDS = "どんぐり\n樹氷\nよかにせ"


def new_job(text=WORDS, **opts):
    return pipeline.Job(config.load(), text, {
        **config.DEFAULTS["bulk"], "deck": "Mining", "model": "Mining-JP", "tags": "run_tag", **opts})


def ready_job(**opts):
    job = new_job(**opts)
    job.run()
    assert job.status == "ready", job.error
    pipeline.JOBS[job.id] = job
    return job


def wait_until(check, what="", timeout=10):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.01)


def statuses(job):
    return [n["status"] for n in job.notes]


class Gate:
    """A fake AI that lets `after` note batches through and holds the next one."""

    def __init__(self, after):
        self.after, self.calls = after, 0
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" not in prompt:
            self.calls += 1
            if self.calls > self.after:
                self.entered.set()
                assert self.release.wait(10)
        return fake_ai(settings, prompt, schema, timeout, provider)


def failing(kind, *when):
    """A fake AI whose note batches fail when the prompt mentions any of `when`."""
    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" not in prompt and any(f'"term": "{w}"' in prompt for w in when):
            raise providers.ProviderError("the AI broke", kind)
        return fake_ai(settings, prompt, schema, timeout, provider)
    return ai


def start_in_thread(job):
    thread = threading.Thread(target=job.run, daemon=True)
    thread.start()
    pipeline.JOBS[job.id] = job
    return thread


# ------------------------------------------------------------------ kept on disk

def test_runs_survive_a_restart_and_are_private(env):
    job = ready_job()
    saved = runs.read(job.id)
    assert saved["status"] == "ready" and len(saved["notes"]) == 3
    assert runs.folder().stat().st_mode & 0o777 == 0o700
    assert runs._file(job.id).stat().st_mode & 0o777 == 0o600
    before = job.snapshot()
    pipeline.JOBS.clear()  # a restart

    again = pipeline.get_job(job.id)
    assert again.snapshot()["notes"] == before["notes"]
    again.add([0, 2], {})
    assert again.status == "done" and len(FakeAnki.added) == 2
    listed = pipeline.list_runs()
    assert [r["id"] for r in listed] == [job.id]
    assert listed[0]["title"] == "どんぐり・樹氷・よかにせ" and listed[0]["added"] == 2
    pipeline.delete_run(job.id)
    assert pipeline.list_runs() == [] and pipeline.get_job(job.id) is None
    with pytest.raises(pipeline.NotFound):
        pipeline.delete_run(job.id)


def test_a_run_cut_off_by_a_restart_can_be_retried(env, monkeypatch):
    gate = Gate(after=1)
    monkeypatch.setattr(providers, "complete", gate)
    job = new_job(batch_size=1, concurrency=1)
    thread = start_in_thread(job)
    assert gate.entered.wait(10)
    wait_until(lambda: statuses(job)[0] == "ready", "the first note")
    job.persist()
    mid_run = runs._file(job.id).read_text()
    job.cancel()
    gate.release.set()
    thread.join(10)
    runs._file(job.id).write_text(mid_run)  # the program died at that moment
    pipeline.JOBS.clear()
    monkeypatch.setattr(providers, "complete", fake_ai)

    again = pipeline.get_job(job.id)
    snap = again.snapshot()
    assert snap["status"] == "ready" and snap["stopped"] and snap["message"] == runs.INTERRUPTED
    assert statuses(again) == ["ready", "stopped", "stopped"]
    with pytest.raises(pipeline.RunError):
        pipeline.get_job(job.id).add([1], {})
    plan, stop = again.begin_retry()
    again.finish_retry(plan, stop)
    assert statuses(again) == ["ready"] * 3 and again.notes[2]["include"]


# ------------------------------------------------------------------ stop

def test_stop_keeps_what_was_written_and_it_can_be_added(env, monkeypatch):
    gate = Gate(after=1)
    monkeypatch.setattr(providers, "complete", gate)
    job = new_job(batch_size=1, concurrency=1)
    thread = start_in_thread(job)
    assert gate.entered.wait(10)
    wait_until(lambda: statuses(job)[0] == "ready", "the first note")
    job.cancel()
    assert job.snapshot()["stopping"]
    thread.join(5)
    assert not thread.is_alive(), "stop must not wait for the running request"
    snap = job.snapshot()
    assert snap["status"] == "ready" and snap["stopped"] and not snap["stopping"]
    assert snap["message"] == "Stopped: 1 of 3 written."
    assert statuses(job) == ["ready", "stopped", "stopped"]
    assert not job.notes[1]["include"]
    gate.release.set()
    time.sleep(0.2)
    assert statuses(job) == ["ready", "stopped", "stopped"], "a late reply must not be written"

    job.add([0, 1, 2], {})
    assert job.status == "done" and [n["fields"]["Expression"] for n in FakeAnki.added] == ["どんぐり"]
    job.cancel()  # nothing running: no effect
    assert job.status == "done"


def test_stop_while_adding_then_add_the_rest(env, monkeypatch):
    job = ready_job(allow_duplicates=True)
    entered, release = threading.Event(), threading.Event()
    plain_call = FakeAnki.call

    def slow_second(self, action, **kw):
        if len(FakeAnki.added) == 1:
            entered.set()
            assert release.wait(10)
        return plain_call(self, action, **kw)

    monkeypatch.setattr(FakeAnki, "call", slow_second)
    chosen, stop = job.begin_add([0, 1, 2])
    assert job.status == "adding"
    with pytest.raises(pipeline.Busy):
        job.begin_add([0])
    with pytest.raises(pipeline.Busy):
        job.update_note(0, {"MainDefinition": "no"})
    job.update_note(2, include=False)  # ticking is always allowed
    thread = threading.Thread(target=job.finish_add, args=(chosen, {}, stop), daemon=True)
    thread.start()
    assert entered.wait(10)
    job.cancel()
    release.set()
    thread.join(10)
    assert job.status == "ready" and job.stopped and job.message == "Stopped after adding 2 of 3."
    assert statuses(job) == ["added", "added", "ready"]
    job.add([0, 1, 2], {})  # what is in Anki is not added again
    assert job.status == "done" and len(FakeAnki.added) == 3


def test_fatal_ai_error_stops_asking(env, monkeypatch):
    asked = []

    def signed_out(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            return fake_ai(settings, prompt)
        asked.append(prompt)
        raise providers.ProviderError("Claude CLI isn't signed in: run `claude auth login`", "signed_out")

    monkeypatch.setattr(providers, "complete", signed_out)
    job = new_job(batch_size=1, concurrency=1)
    job.run()
    assert len(asked) == 1
    assert job.status == "ready" and job.error_code == "signed_out" and "claude auth login" in job.error
    assert statuses(job) == ["stopped"] * 3 and not any(n["include"] for n in job.notes)


def test_failed_notes_can_be_retried(env, monkeypatch):
    monkeypatch.setattr(providers, "complete", failing("other", "樹氷"))
    job = new_job(batch_size=1)
    job.run()
    assert statuses(job) == ["ready", "error", "ready"] and job.notes[1]["error"] == "the AI broke"
    assert not job.notes[1]["include"]
    monkeypatch.setattr(providers, "complete", fake_ai)
    plan, stop = job.begin_retry()
    assert len(plan["rewrite"]) == 1
    job.finish_retry(plan, stop)
    assert statuses(job) == ["ready"] * 3 and job.notes[1]["fields"]["MainDefinition"] == "def 樹氷"
    with pytest.raises(pipeline.RunError, match="nothing to retry"):
        job.begin_retry()


def test_a_part_of_the_list_that_fails_is_read_again_on_retry(env, monkeypatch):
    broken = True

    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            words = [x for x in prompt.split("<<<\n")[1].split("\n>>>")[0].split("\n") if x]
            if broken and "word80" in words:
                raise providers.ProviderError("the request was too slow", "timeout")
            return json.dumps({"items": [{"term": w} for w in words]})
        return fake_ai(settings, prompt)

    monkeypatch.setattr(providers, "complete", ai)
    job = new_job("\n\n".join("\n".join(f"word{i}" for i in range(k, k + 40)) for k in (0, 40, 80)))
    job.run()
    assert job.status == "ready" and len(job.notes) == 80 and job.snapshot()["failed_parts"] == 1
    assert "couldn't be read: the request was too slow" in job.message
    broken = False
    plan, stop = job.begin_retry()
    assert plan["parts"] and not plan["rewrite"]
    job.finish_retry(plan, stop)
    assert len(job.notes) == 120 and job.snapshot()["failed_parts"] == 0
    assert [n["idx"] for n in job.notes] == list(range(120))
    assert job.notes[119]["fields"]["MainDefinition"] == "def word119"


# ------------------------------------------------------------------ destination and duplicates

def test_deck_and_tags_can_change_at_add_time(env):
    job = ready_job()
    job.add([0, 2], {}, deck="Other", tags="fresh")
    assert [n["deckName"] for n in FakeAnki.added] == ["Other"] * 2
    for note in FakeAnki.added:
        assert "fresh" in note["tags"] and "run_tag" not in note["tags"] and "test_tag" in note["tags"]
    assert job.message == "Added 2 notes to “Other”."


def test_a_duplicate_you_tick_is_added(env):
    job = ready_job()
    dup = job.notes[1]
    assert dup["duplicate"] and not dup["include"]
    job.update_note(1, include=True)
    job.add([1], {})
    assert FakeAnki.added[0]["options"]["allowDuplicate"] is True and job.notes[1]["status"] == "added"


def test_allow_duplicates_ticks_what_was_unticked_for_you(env):
    job = ready_job()
    job.set_destination(allow_duplicates=True)
    assert job.notes[1]["include"]
    job.set_destination(allow_duplicates=False)
    assert not job.notes[1]["include"]
    job.update_note(1, include=False)  # your own choice stays
    job.set_destination(allow_duplicates=True)
    assert not job.notes[1]["include"]


def test_a_note_anki_refuses_is_kept_with_the_reason(env, monkeypatch):
    def refuse(self, action, **kw):
        raise AnkiError("model was not found: Mining-JP")

    job = ready_job()
    plain_call = FakeAnki.call
    monkeypatch.setattr(FakeAnki, "call", refuse)
    job.add([0, 2], {})
    assert job.status == "done" and statuses(job)[0] == "failed" and "not found" in job.notes[0]["error"]
    assert job.message == "Nothing was added: model was not found: Mining-JP"
    monkeypatch.setattr(FakeAnki, "call", plain_call)  # Anki is fixed: adding again works
    job.add([0], {})
    assert statuses(job)[0] == "added" and not job.notes[0]["error"]


# ------------------------------------------------------------------ per-note failures

def test_one_broken_recording_or_reply_only_affects_that_note(env, monkeypatch):
    def recordings(settings, term, reading=""):
        if term == "樹氷":
            raise KeyError("boom")
        return {"file": media._save(b"rec" + term.encode(), "mp3"), "source": "local", "pitch": 1}

    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        reply = fake_ai(settings, prompt)
        if "clean list" in prompt or '"よかにせ"' not in prompt:
            return reply
        data = json.loads(reply.split("```json\n")[1].split("\n```")[0])
        data["notes"][0]["fields"] = "oops"
        return json.dumps(data)

    monkeypatch.setattr(media, "local_word_audio", recordings)
    monkeypatch.setattr(providers, "complete", ai)
    job = new_job(batch_size=1)
    job.run()
    good, broken_audio, broken_reply = job.notes
    assert good["status"] == "ready" and not good["error"] and good["fields"]["ExpressionAudio"]
    assert broken_audio["status"] == "ready" and "ExpressionAudio: 'boom'" in broken_audio["error"]
    assert broken_audio["fields"]["SentenceAudio"] and not broken_audio["fields"]["ExpressionAudio"]
    assert broken_reply["status"] == "error" and "can't be read" in broken_reply["error"]


def test_replies_are_reread_once_then_the_note_fails(env, monkeypatch):
    replies = []

    def nonsense(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            return fake_ai(settings, prompt)
        replies.append(1)
        return "I cannot do that"

    monkeypatch.setattr(providers, "complete", nonsense)
    job = new_job(batch_size=8)
    job.run()
    assert len(replies) == 2
    assert statuses(job) == ["error"] * 3 and job.error_code == "parse"


def test_truncated_batches_are_halved(env, monkeypatch):
    sizes = []

    def small_replies(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            return fake_ai(settings, prompt)
        items = prompt.split("ITEMS:\n", 1)[1].split("\n\nReply", 1)[0].splitlines()
        sizes.append(len(items))
        if len(items) > 1:
            raise providers.ProviderError("the reply was cut off", "truncated")
        return fake_ai(settings, prompt)

    monkeypatch.setattr(providers, "complete", small_replies)
    job = new_job()
    job.run()
    assert statuses(job) == ["ready"] * 3 and sizes[0] == 3 and sizes.count(1) == 3


# ------------------------------------------------------------------ long lists

def test_long_paragraphs_are_cut_under_their_heading():
    text = "Kagoshimaben:\n" + "\n".join(f"word{i}" for i in range(200))
    chunks = pipeline._chunks(text)
    assert len(chunks) >= 3
    for chunk in chunks:
        lines = chunk.split("\n")
        assert lines[0] == "Kagoshimaben:" and len(lines) <= 81
    words = [line for chunk in chunks for line in chunk.split("\n") if line != "Kagoshimaben:"]
    assert words == [f"word{i}" for i in range(200)]


def test_split_merges_repeats_and_keeps_the_source_line(env, monkeypatch):
    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        return json.dumps({"items": [
            {"term": "橋", "hint": "bridge", "source": "橋 bridge"},
            {"term": "橋", "hint": None, "source": None},
            {"term": "箸", "hint": "chopsticks", "source": "not a line"},
        ]})

    monkeypatch.setattr(providers, "complete", ai)
    items, failed, why = pipeline.split_items(config.load(), ["橋 bridge\n箸 は chopsticks"], "", "Mining-JP")
    assert [i["term"] for i in items] == ["橋", "箸"] and not failed and why is None
    assert items[0]["source"] == "橋 bridge" and items[1]["source"] == "箸 は chopsticks"


# ------------------------------------------------------------------ polling and undo

def test_since_returns_only_what_changed(env):
    job = ready_job()
    version = job.snapshot()["version"]
    now = job.snapshot(since=version)
    assert now["partial"] and now["notes"] == [] and "text" not in now
    job.update_note(2, {"MainDefinition": "changed"})
    later = job.snapshot(since=version)
    assert [n["idx"] for n in later["notes"]] == [2] and later["version"] > version
    for since in (None, -1, later["version"] + 1):
        full = job.snapshot(since=since)
        assert not full["partial"] and len(full["notes"]) == 3 and full["text"] == WORDS


def test_undo_only_touches_the_run_it_came_from(env, monkeypatch):
    first, second = ready_job(), ready_job()
    reply = {"reply": "ok", "actions": [{"type": "note_update", "idx": 0, "fields": {"MainDefinition": "new"}}]}
    monkeypatch.setattr(providers, "complete", lambda *a, **k: json.dumps(reply))
    out = chat.run(config.load(), [{"role": "user", "content": "x"}], {"job_id": first.id})
    assert out["job_id"] == first.id and len(out["undo"]) == 1
    monkeypatch.setattr(providers, "complete", fake_ai)
    assert chat.undo(second, out["undo"]) == {"restored": 0, "skipped": 1, "errors": []}
    assert second.notes[0]["fields"]["MainDefinition"] == "def どんぐり"
    assert chat.undo(first, out["undo"])["restored"] == 1
    assert first.notes[0]["fields"]["MainDefinition"] == "def どんぐり"


def assistant_does(monkeypatch, job, *actions):
    monkeypatch.setattr(providers, "complete", lambda *a, **k: json.dumps({"reply": "ok", "actions": list(actions)}))
    return chat.run(config.load(), [{"role": "user", "content": "x"}], {"job_id": job.id})


def test_undo_keeps_what_you_changed_after_the_assistant(env, monkeypatch):
    job = ready_job()
    job.add([0], {})
    nid = job.notes[0]["note_id"]
    out = assistant_does(monkeypatch, job, {"type": "note_update", "idx": 0, "fields": {"MainDefinition": "short"}})
    job.update_note(0, {"Sentence": "私の文。"}, ["mine"])  # by hand, afterwards
    assert chat.undo(job, out["undo"]) == {"restored": 1, "skipped": 0, "errors": []}
    note, anki = job.notes[0]["fields"], FakeAnki.notes[nid]
    assert note["MainDefinition"] == "def どんぐり" and note["Sentence"] == "私の文。"
    assert anki["fields"]["MainDefinition"] == "def どんぐり" and anki["fields"]["Sentence"] == "私の文。"
    assert anki["tags"] == ["mine"]

    out = assistant_does(monkeypatch, job, {"type": "note_update", "idx": 0, "fields": {"MainDefinition": "short"}})
    job.update_note(0, {"MainDefinition": "mine now"})
    assert chat.undo(job, out["undo"])["kept"] == ["MainDefinition (どんぐり)"]
    assert job.notes[0]["fields"]["MainDefinition"] == anki["fields"]["MainDefinition"] == "mine now"


def test_undo_never_leaves_audio_for_another_sentence(env, monkeypatch):
    job = ready_job()
    out = assistant_does(monkeypatch, job, {"type": "note_update", "idx": 0, "fields": {"Sentence": "別の文。"}})
    spoken = []

    def other_voice(settings, text, lang="ja"):  # a new recording never has the old file name
        spoken.append(text)
        return {"file": media._save(f"{len(spoken)}{text}".encode(), "mp3"), "source": "tts"}

    monkeypatch.setattr(media, "tts", other_voice)
    job.regen(0, "sentence_audio")  # new audio of the assistant's sentence, after it
    job.update_note(0, {"MainDefinition": "kept"})
    chat.undo(job, out["undo"])
    assert job.notes[0]["fields"]["Sentence"] == "<b>どんぐり</b>です" and spoken[-1] == "どんぐりです"
    assert job.notes[0]["fields"]["MainDefinition"] == "kept"

    out = assistant_does(monkeypatch, job, {"type": "note_update", "idx": 0, "fields": {"Sentence": "別の文。"}})
    job.update_note(0, {"Sentence": "私の文。"})  # your own sentence: its audio stays too
    audio = job.notes[0]["fields"]["SentenceAudio"]
    chat.undo(job, out["undo"])
    assert job.notes[0]["fields"]["Sentence"] == "私の文。" and job.notes[0]["fields"]["SentenceAudio"] == audio


def test_assistant_cannot_edit_a_note_that_is_being_written(env, monkeypatch):
    gate = Gate(after=0)
    monkeypatch.setattr(providers, "complete", gate)
    job = new_job()
    thread = start_in_thread(job)
    assert gate.entered.wait(10)
    reply = json.dumps({"reply": "ok", "actions": [{"type": "note_update", "idx": 0, "fields": {"MainDefinition": "x"}}]})
    monkeypatch.setattr(providers, "complete", lambda *a, **k: reply)
    out = chat.run(config.load(), [{"role": "user", "content": "x"}], {"job_id": job.id})
    assert out["applied"] == [] and out["errors"] and out["job_id"] is None
    with pytest.raises(pipeline.Busy):
        job.update_note(0, {"MainDefinition": "x"})
    monkeypatch.setattr(providers, "complete", fake_ai)
    gate.release.set()
    thread.join(10)
    assert statuses(job) == ["ready"] * 3


# ------------------------------------------------------------------ edits

def test_changing_the_word_redoes_its_audio_and_flags_the_reading(env):
    job = ready_job()
    note = job.notes[0]
    old_audio, old_sentence_audio = note["fields"]["ExpressionAudio"], note["fields"]["SentenceAudio"]
    job.update_note(0, term="団栗")
    assert note["term"] == "団栗" and note["fields"]["Expression"] == "団栗"
    assert note["fields"]["ExpressionAudio"] != old_audio and note["fields"]["SentenceAudio"] == old_sentence_audio
    assert "ExpressionReading" in note["stale"]
    job.regen(0, "stale")
    assert note["stale"] == [] and note["fields"]["Expression"] == "団栗"


def test_regenerating_keeps_a_picture_you_picked(env):
    job = ready_job()
    note = job.notes[0]
    job.new_image(0, "oak nut")
    picked = note["fields"]["Image"]
    assert note["image_picked"] and note["image_query"] == "oak nut"
    job.new_image(0, "")  # the next result for the same query
    assert note["fields"]["Image"] != picked and note["image_skip"] == 1
    picked = note["fields"]["Image"]
    job.regen(0, "text")
    assert note["fields"]["Image"] == picked and note["fields"]["MainDefinition"] == "def どんぐり"
    job.clear_image(0)
    assert note["fields"]["Image"] == "" and not note["image_picked"]


def test_edits_to_an_added_note_reach_anki_but_never_overwrite_it(env):
    job = ready_job()
    job.add([0], {})
    nid = job.notes[0]["note_id"]
    assert job.update_note(0, {"MainDefinition": "better"}, ["mine"]) == []
    assert FakeAnki.notes[nid]["fields"]["MainDefinition"] == "better" and FakeAnki.notes[nid]["tags"] == ["mine"]

    FakeAnki.notes[nid]["fields"]["Sentence"] = "I fixed this in Anki"
    errors = job.update_note(0, {"Sentence": "<b>どんぐり</b>だ", "MainDefinition": "best"})
    assert errors == ["“Sentence” was changed in Anki, not overwritten"]
    assert FakeAnki.notes[nid]["fields"]["Sentence"] == "I fixed this in Anki"
    assert job.notes[0]["fields"]["Sentence"] == "I fixed this in Anki"
    assert FakeAnki.notes[nid]["fields"]["MainDefinition"] == "best"
    assert FakeAnki.notes[nid]["fields"]["SentenceAudio"] == job.notes[0]["fields"]["SentenceAudio"]


def test_fill_the_note_anki_already_has(env):
    job = ready_job()
    FakeAnki.notes[7] = {"modelName": "Mining-JP", "tags": ["old"],
                         "fields": {f: "" for f in FIELDS} | {"Expression": "樹氷", "MainDefinition": "mine"}}
    filled = job.fill_existing_note(1)
    note = FakeAnki.notes[7]
    assert "Sentence" in filled and "MainDefinition" not in filled
    assert note["fields"]["MainDefinition"] == "mine" and note["fields"]["Sentence"] == "<b>樹氷</b>です"
    assert {"old", "run_tag"} <= set(note["tags"])
    assert job.notes[1]["status"] == "added" and job.notes[1]["filled_existing"] and job.notes[1]["note_id"] == 7
    with pytest.raises(pipeline.RunError):
        job.fill_existing_note(0)  # not a duplicate


# ------------------------------------------------------------------ mined cards and smart fill

def test_a_fill_run_only_adds_what_is_missing(env):
    FakeAnki.notes[5] = {"modelName": "Mining-JP", "tags": ["mined"],
                         "fields": {f: "" for f in FIELDS} | {"Expression": "どんぐり", "Sentence": "原文"}}
    found = pipeline.mined_notes(config.load(), "Mining-JP", "", 3)
    assert [n["id"] for n in found["notes"]] == [5] and "MainDefinition" in found["notes"][0]["missing"]
    job = pipeline.Job(config.load(), "", {**config.DEFAULTS["bulk"], "model": "Mining-JP", "deck": "Mining",
                                           "tags": "filled"}, kind="fill", fill_ids=[5])
    job.run()
    assert job.status == "ready", job.error
    note = job.notes[0]
    assert note["before"]["Sentence"] == "原文" and note["fields"]["Sentence"] == "原文"
    assert note["fields"]["MainDefinition"] == "def どんぐり" and not FakeAnki.added
    assert job.update_note(0, {"Sentence": "changed"}) and note["fields"]["Sentence"] == "原文"
    FakeAnki.notes[5]["fields"]["ExpressionReading"] = "typed meanwhile"
    job.add([0], {})
    anki = FakeAnki.notes[5]
    assert anki["fields"]["MainDefinition"] == "def どんぐり" and anki["fields"]["Sentence"] == "原文"
    assert anki["fields"]["ExpressionReading"] == "typed meanwhile"
    assert anki["tags"] == sorted({"mined", "filled", "test_tag"})
    assert job.notes[0]["status"] == "added" and not FakeAnki.added
    assert job.snapshot()["title"] == "Mined cards · Mining-JP"


def filled_run(**fields):
    FakeAnki.notes[5] = {"modelName": "Mining-JP", "tags": [],
                         "fields": {f: "" for f in FIELDS} | {"Expression": "どんぐり"} | fields}
    job = pipeline.Job(config.load(), "", {**config.DEFAULTS["bulk"], "model": "Mining-JP", "deck": "Mining",
                                           "tags": ""}, kind="fill", fill_ids=[5])
    job.run()
    assert job.status == "ready", job.error
    return job


def test_a_later_edit_never_puts_back_what_was_changed_in_anki_during_a_fill(env):
    job = filled_run(Sentence="the old sentence")
    FakeAnki.notes[5]["fields"]["Sentence"] = "my corrected sentence"  # while the run is being reviewed
    job.add([0], {})
    assert job.notes[0]["fields"]["Sentence"] == "my corrected sentence"  # the page shows Anki's
    assert job.update_note(0, {"MainDefinition": "better"}) == []
    assert FakeAnki.notes[5]["fields"]["Sentence"] == "my corrected sentence"


def test_a_later_edit_never_erases_what_anki_got_during_a_fill(env, monkeypatch):
    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        reply = fake_ai(settings, prompt, schema, timeout, provider)
        if "clean list" in prompt:
            return reply
        data = json.loads(reply.split("```json\n")[1].split("\n```")[0])
        for n in data["notes"]:
            n["fields"].pop("ExpressionReading", None)  # the AI left this one out
        return json.dumps(data)

    monkeypatch.setattr(providers, "complete", ai)
    job = filled_run()
    FakeAnki.notes[5]["fields"]["ExpressionReading"] = "どんぐり (typed in Anki)"
    job.add([0], {})
    assert job.update_note(0, tags=["x"]) == []
    assert FakeAnki.notes[5]["fields"]["ExpressionReading"] == "どんぐり (typed in Anki)"


def test_smart_fill_leaves_blank_notes_alone(env, monkeypatch):
    asked = []

    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        asked.append(prompt)
        return fake_ai(settings, prompt)

    monkeypatch.setattr(providers, "complete", ai)
    blank = {"id": 1, "fields": {f: "" for f in FIELDS} | {"*IsSentenceCard": "x"}}
    out = pipeline.fill_existing(config.load(), "Mining-JP", [blank], {})
    assert out == [{"fields": {}, "media": [], "errors": ["nothing to go on: type a word first"], "tags": []}]
    assert not asked


def test_smart_fill_stops_at_a_fatal_error(env, monkeypatch):
    calls = []

    def limit(settings, prompt, schema=None, timeout=300, provider=None):
        calls.append(1)
        raise providers.ProviderError("usage limit reached", "usage_limit")

    monkeypatch.setattr(providers, "complete", limit)
    notes = [{"id": i, "fields": {f: "" for f in FIELDS} | {"Expression": f"w{i}"}} for i in range(3)]
    out = pipeline.fill_existing(config.load(), "Mining-JP", notes, {"batch_size": 1})
    assert len(calls) == 1 and [r["errors"] for r in out] == [["usage limit reached"]] * 3
    assert all(r["fatal"] for r in out)


def test_review_before_add_off_adds_by_itself(env):
    job = new_job(review_before_add=False)
    job.run()
    assert job.status == "done" and len(FakeAnki.added) == 2  # not the duplicate


def test_exiting_leaves_the_run_to_be_shown_as_interrupted(env, monkeypatch):
    def killed(settings, prompt, schema=None, timeout=300, provider=None):
        if "clean list" in prompt:
            return fake_ai(settings, prompt)
        raise providers.ProviderError("Stopped.", "cancelled")  # what a CLI killed at exit reports

    monkeypatch.setattr(providers, "complete", killed)
    job = new_job()
    job.run()
    assert statuses(job) == ["filling"] * 3 and not job.error
    pipeline.JOBS.clear()
    again = pipeline.get_job(job.id)
    assert statuses(again) == ["stopped"] * 3 and again.message == runs.INTERRUPTED


def test_a_mined_card_with_nothing_to_fill_is_not_a_problem(env, monkeypatch):
    def nothing(settings, prompt, schema=None, timeout=300, provider=None):
        return json.dumps({"notes": [{"i": 0, "fields": {}}]})

    monkeypatch.setattr(providers, "complete", nothing)
    fields = {f: "" for f in FIELDS} | {"Expression": "どんぐり", "Sentence": "x", "SentenceAudio": "[sound:a.mp3]",
                                        "ExpressionAudio": "[sound:b.mp3]", "Image": '<img src="c.jpg">',
                                        "PitchPosition": "[0]", "*IsSentenceCard": "x"}
    FakeAnki.notes[5] = {"modelName": "Mining-JP", "tags": [], "fields": fields}
    job = pipeline.start_job(config.load(), "", {**config.DEFAULTS["bulk"], "model": "Mining-JP"}, "fill", [5])
    wait_until(lambda: not job.busy(), "the fill run")
    assert job.notes[0]["error"] == runs.NOTHING and not job.notes[0]["include"]
    assert job.summary()["problems"] == 0 and job.message == "Nothing to fill on this card."


def test_a_missing_pitch_is_offered_only_when_one_can_be_found(env, monkeypatch):
    fields = {f: "x" for f in FIELDS} | {"Expression": "どんぐり", "PitchPosition": ""}
    FakeAnki.notes[5] = {"modelName": "Mining-JP", "tags": [], "fields": fields}
    monkeypatch.setattr(media, "local_pitch", lambda s, t, r="": None)
    assert pipeline.mined_notes(config.load(), "Mining-JP", "", 3)["notes"] == []
    monkeypatch.setattr(media, "local_pitch", lambda s, t, r="": 0)
    assert [n["missing"] for n in pipeline.mined_notes(config.load(), "Mining-JP", "", 3)["notes"]] == [["PitchPosition"]]


def test_the_assistant_says_what_it_could_not_do(env, monkeypatch):
    job = ready_job()
    reply = {"reply": "Done.", "actions": [{"type": "option_set", "key": "review_before_add", "value": False},
                                          {"type": "note_update", "idx": 99, "fields": {"MainDefinition": "x"}}]}
    monkeypatch.setattr(providers, "complete", lambda *a, **k: json.dumps(reply))
    out = chat.run(config.load(), [{"role": "user", "content": "turn review off"}], {"job_id": job.id})
    assert out["actions"] == [] and out["applied"] == []
    assert any("yours to switch" in e for e in out["errors"]) and any("doesn't exist" in e for e in out["errors"])


def test_editing_an_added_note_does_not_need_its_old_media_again(env):
    job = ready_job()
    job.add([0], {})
    for f in media.CACHE.glob("*"):
        f.unlink()  # the cache was cleaned since
    sound = job.notes[0]["fields"]["SentenceAudio"]
    assert job.update_note(0, {"MainDefinition": f"{sound} better"}) == []
    assert FakeAnki.notes[job.notes[0]["note_id"]]["fields"]["MainDefinition"] == f"{sound} better"


# ------------------------------------------------------------------ words Anki already has

def in_anki(term="樹氷", nid=7):
    FakeAnki.notes[nid] = {"modelName": "Mining-JP", "tags": [],
                           "fields": {f: "" for f in FIELDS} | {"Expression": term}}


def test_a_word_anki_has_is_not_written_until_you_ask(env, monkeypatch):
    in_anki()
    asked = []

    def ai(settings, prompt, schema=None, timeout=300, provider=None):
        if "ITEMS:" in prompt:
            asked.append(prompt.split("ITEMS:\n", 1)[1].split("\n\nReply", 1)[0])
        return fake_ai(settings, prompt, schema, timeout, provider)

    monkeypatch.setattr(providers, "complete", ai)
    job = ready_job()
    note = job.notes[1]
    assert statuses(job) == ["ready", "dupe", "ready"] and "樹氷" not in "".join(asked)
    assert note["gaps"]  # its Anki note is mostly empty: the card offers to fill it
    assert note["fields"]["Expression"] == "樹氷" and not note["include"] and not note["fields"]["Sentence"]
    assert job.message == "2 of 2 notes ready. 1 already in Anki, not written."
    assert job.summary()["dupes"] == 1 and job.summary()["unadded"] == 2
    for blocked in (lambda: job.update_note(1, {"MainDefinition": "x"}), lambda: job.regen(1, "word_audio")):
        with pytest.raises(pipeline.RunError, match="already in Anki"):
            blocked()
    with pytest.raises(pipeline.RunError):
        job.add([1], {})

    job.regen(1, "text")  # "Write anyway"
    note = job.notes[1]
    assert note["status"] == "ready" and note["duplicate"] and not note["include"]
    assert note["fields"]["Sentence"] == "<b>樹氷</b>です" and note["fields"]["SentenceAudio"]


def test_a_word_with_a_full_note_offers_no_filling(env):
    in_anki()
    FakeAnki.notes[7]["fields"] = dict.fromkeys(FIELDS, "x") | {"Expression": "樹氷"}
    assert ready_job().notes[1]["gaps"] is False


def test_the_assistant_leaves_words_anki_has_alone(env, monkeypatch):
    in_anki()
    job = ready_job()
    out = assistant_does(monkeypatch, job, {"type": "note_regen", "idx": 1, "what": "text"},
                         {"type": "note_include", "idx": [0, 1, 2], "value": False})
    assert job.notes[1]["status"] == "dupe" and not job.notes[1]["fields"]["Sentence"]
    assert [a["idx"] for a in out["applied"]] == [0, 2] and len(out["errors"]) == 2
    assert "Write anyway" in out["errors"][0]


def test_all_words_known_or_duplicates_allowed(env, monkeypatch):
    def can_add(self, notes):  # like Anki: the first field, across the collection
        have = {n["fields"]["Expression"] for n in FakeAnki.notes.values()}
        return [{"canAdd": n["fields"]["Expression"] not in have or n["options"]["allowDuplicate"],
                 "error": "cannot create note because it is a duplicate"} for n in notes]

    monkeypatch.setattr(FakeAnki, "can_add", can_add)
    for i, term in enumerate(("どんぐり", "樹氷", "よかにせ")):
        in_anki(term, 8 + i)
    job = ready_job(allow_duplicates=True)
    assert "dupe" not in statuses(job)
    job = new_job()
    job.run()
    assert statuses(job) == ["dupe"] * 3 and job.status == "ready" and not job.error
    assert job.message == "Nothing new to write: all 3 words are already in Anki."


# ------------------------------------------------------------------ edits that leave fields behind

def test_a_new_word_marks_what_was_written_for_the_old_one(env):
    job = ready_job()
    job.update_note(0, {"MainDefinition": "mine"})  # typed for どんぐり
    assert job.update_note(0, term="椎の実") == []
    note = job.notes[0]
    assert note["word_changed"] and set(note["stale"]) >= {"MainDefinition", "Sentence", "SentenceAudio",
                                                         "ExpressionReading"}
    assert "Expression" not in note["stale"] and "ExpressionAudio" not in note["stale"]  # redone at once

    job.keep_stale(0)
    assert not job.notes[0]["word_changed"] and not job.notes[0]["stale"]
    job.regen(0, "text")  # "Write this note again" keeps what you typed, and "Keep as is" counts
    assert job.notes[0]["fields"]["MainDefinition"] == "mine" and job.notes[0]["fields"]["Expression"] == "椎の実"

    job.update_note(0, term="栗")
    job.regen(0, "text")  # "Rewrite for 栗": the old word's definition goes
    note = job.notes[0]
    assert not note["word_changed"] and not note["stale"] and note["fields"]["MainDefinition"] == "def 栗"
    assert note["fields"]["SentenceAudio"] == f"[sound:{media._save('栗です'.encode(), 'mp3')}]"


def test_updating_out_of_date_fields_remakes_the_sentence_audio(env):
    job = ready_job()
    job.update_note(0, term="椎の実")
    job.regen(0, "stale")
    note = job.notes[0]
    assert not note["stale"] and note["fields"]["Sentence"] == "<b>椎の実</b>です"
    assert note["fields"]["SentenceAudio"] == f"[sound:{media._save('椎の実です'.encode(), 'mp3')}]"
    assert note["tts_sentence"] == "椎の実です"


def test_write_again_keeps_what_you_typed(env):
    job = ready_job()
    job.update_note(0, {"Sentence": "私の文。"})
    audio = job.notes[0]["fields"]["SentenceAudio"]
    assert job.typed(0) == ["Sentence"]
    job.regen(0, "text")
    note = job.notes[0]["fields"]
    assert note["Sentence"] == "私の文。" and note["SentenceAudio"] == audio and note["MainDefinition"] == "def どんぐり"


def test_a_note_deleted_in_anki_can_be_added_again(env):
    job = ready_job()
    job.add([0], {})
    nid = job.notes[0]["note_id"]
    assert job.update_note(0, {"MainDefinition": "better"}) == [] and job.notes[0]["synced"] == 1
    del FakeAnki.notes[nid]
    assert job.update_note(0, {"MainDefinition": "best"}) == ["It was deleted in Anki."]
    note = job.notes[0]
    assert note["status"] == "failed" and note["gone"] and note["fields"]["MainDefinition"] == "best"
    assert job.added == 0 and job.summary()["unadded"] >= 1
    job.add([0], {})
    note = job.notes[0]
    assert note["status"] == "added" and not note["gone"]
    assert FakeAnki.notes[note["note_id"]]["fields"]["MainDefinition"] == "best"
