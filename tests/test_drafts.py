"""The list being written, shared by the page, the command line and Anki."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ankiscribe import config, drafts

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    return tmp_path / "cfg"


def test_append_and_replace(folder):
    assert drafts.load()["rev"] == 0
    assert drafts.append("one\r\ntwo\n", "cli")["text"] == "one\ntwo"
    second = drafts.append("three", "anki")
    assert second["rev"] == 2 and second["text"] == "one\ntwo\nthree" and second["source"] == "anki"
    assert drafts.append("  \n", "cli") == second  # nothing to add, no new version
    saved = drafts.replace(2, "one", "be brief", "web")
    assert saved["rev"] == 3 and saved["instructions"] == "be brief"
    assert drafts.replace(3, "one", None, "web") == saved  # unchanged
    with pytest.raises(drafts.Conflict) as e:
        drafts.replace(2, "stale")
    assert e.value.draft == saved
    assert (folder / "draft.json").stat().st_mode & 0o777 == 0o600


def test_what_is_refused():
    with pytest.raises(drafts.BadDraft):
        drafts.append("a\0b")
    with pytest.raises(drafts.BadDraft):
        drafts.append(None)
    with pytest.raises(drafts.BadDraft):
        drafts.replace(True, "x")
    drafts.append("x" * 300_000)
    with pytest.raises(drafts.TooLarge):
        drafts.append("y" * 300_000)
    assert drafts.load()["text"] == "x" * 300_000


def test_a_damaged_file_is_set_aside(folder):
    folder.mkdir(parents=True)
    (folder / "draft.json").write_text("{half")
    assert drafts.load()["rev"] == 0
    assert [p.name.startswith("draft.json.corrupt-") for p in folder.iterdir() if "corrupt" in p.name] == [True]


def test_writers_in_other_processes_do_not_lose_lines(folder, tmp_path):
    code = "import sys\nfrom ankiscribe import drafts\nfor i in range(20): drafts.append(f'{sys.argv[1]}-{i}')"
    env = {**os.environ, "ANKISCRIBE_HOME": str(folder), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    procs = [subprocess.Popen([sys.executable, "-c", code, name], env=env, cwd=tmp_path) for name in "abc"]
    assert [p.wait(timeout=30) for p in procs] == [0, 0, 0]
    lines = json.loads((folder / "draft.json").read_text())["text"].split("\n")
    assert sorted(lines) == sorted(f"{n}-{i}" for n in "abc" for i in range(20))
