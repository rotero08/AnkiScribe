"""Keep the tests away from the real setup: scratch folders, no AI CLIs, no services, no internet."""

import atexit
import os
import shutil
import tempfile

# Set before anything imports ankiscribe: it works out its folders at import time.
_SCRATCH = tempfile.mkdtemp(prefix="ankiscribe-tests-")
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)
os.environ.update(
    HOME=os.path.join(_SCRATCH, "home"),  # so no CLI in ~/.local/bin and friends is found
    ANKISCRIBE_HOME=os.path.join(_SCRATCH, "config"),
    XDG_CACHE_HOME=os.path.join(_SCRATCH, "cache"),
    PATH="/usr/bin:/bin",
    BROWSER="/bin/true",
)
os.makedirs(os.environ["HOME"], exist_ok=True)

import pytest  # noqa: E402

from ankiscribe import config, health, media, pipeline, providers  # noqa: E402

NOWHERE = "http://127.0.0.1:9"  # nothing listens there


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for section, key in (("anki", "url"), ("audio", "local_url"), ("audio", "aivis_url"), ("audio", "voicevox_url")):
        monkeypatch.setitem(config.DEFAULTS[section], key, NOWHERE)

    def no_internet(*args, **kwargs):
        raise media.MediaError("no internet in tests")

    monkeypatch.setattr(media, "_edge", no_internet)
    monkeypatch.setattr(media, "edge_voices", no_internet)
    monkeypatch.setattr(media, "image_candidates", no_internet)
    monkeypatch.setattr(health, "check_auth", lambda name, settings: None)
    monkeypatch.setattr(pipeline, "RATE_WAITS", (0, 0))
    for state in (pipeline.JOBS, health._auth, health._checking, providers._seen, providers._models,
                  providers._listing, media.LAST_ENGINE_ERROR):
        state.clear()
