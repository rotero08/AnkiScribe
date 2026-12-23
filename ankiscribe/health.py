"""What is ready and what to do when it isn't: AI sign-ins, Anki, voice, local audio."""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, config, media, pipeline, providers
from .anki import AnkiError, is_local

AUTH_TTL = 300
AUTH_WAIT = 30
ANKI_HELP = "Open Anki, with the AnkiConnect add-on (code 2055492159)"
PROC_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")

_auth: dict = {}  # provider -> (time, True/False/None)
_checking: dict = {}
_lock = threading.Lock()


# ---------------------------------------------------------------- sign-ins

def check_auth(name: str, settings: dict) -> bool | None:
    """Ask the CLI whether you're signed in (None: it can't say)."""
    cfg = settings.get("providers", {}).get(name, {})
    if name == "claude_cli":
        try:
            out = providers._run([cfg.get("bin") or "claude", "auth", "status", "--json"], None, 20)
            value = json.loads(out).get("loggedIn")
        except providers.ProviderError as e:
            return False if e.kind == "signed_out" else None
        except (ValueError, AttributeError):
            return None
        return value if isinstance(value, bool) else None
    if name == "agy":
        try:
            out = providers._run([cfg.get("bin") or "agy", "models"], None, 30)
        except providers.ProviderError as e:
            return False if e.kind == "signed_out" else None
        return False if providers.classify(out) == "signed_out" else None
    return None


def _start_check(name: str, settings: dict, refresh: bool) -> threading.Thread | None:
    hit = _auth.get(name)
    if not refresh and hit and time.time() - hit[0] < AUTH_TTL:
        return None
    with _lock:
        if name in _checking:
            return _checking[name]

        def work():
            try:
                value = check_auth(name, settings)
            except Exception:
                value = None
            with _lock:
                _auth[name] = (time.time(), value)
                _checking.pop(name, None)

        thread = _checking[name] = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread


def signed_in(name: str, settings: dict) -> bool | None:
    """The newest of the CLI's own answer and what the last request showed."""
    hit = _auth.get(name)
    seen = providers.remembered(name, settings.get("providers", {}).get(name, {}))
    if not hit or not seen:
        found = hit or seen
        return found[1] if found else None
    newest, older = (hit, seen) if hit[0] >= seen[0] else (seen, hit)
    return newest[1] if newest[1] is not None else older[1]  # the CLI couldn't say: keep what we knew


def _fix(name: str, available: bool, signed: bool | None) -> str:
    if not available:
        return "add an API key in Settings" if name.endswith("_api") else providers.INSTALL[name]
    return providers.FIXES[name] if signed is False else ""


def annotate(entries: dict, settings: dict) -> dict:
    """Add "signed_in" and "fix" to per-provider entries (status and the model picker)."""
    for name, info in entries.items():
        signed = signed_in(name, settings) if info["available"] else None
        info["signed_in"] = signed
        info["fix"] = _fix(name, info["available"], signed)
        if signed is False and not info.get("reason"):
            info["reason"] = "key rejected" if name.endswith("_api") else "not signed in"
    return entries


# ---------------------------------------------------------------- services

def _listening(url: str) -> tuple[bool | None, bool]:
    """(Something listens on this local URL's port, on every interface). Never connects, so an
    engine that starts on demand stays asleep. None: can't tell."""
    if not is_local(url):
        return None, False
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None, False
    found = everywhere = read = False
    for table in PROC_TABLES:
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        read = True
        for line in lines:
            cols = line.split()
            if len(cols) > 3 and cols[3] == "0A":  # LISTEN
                address, _, hex_port = cols[1].rpartition(":")
                if int(hex_port, 16) == port:
                    found = True
                    everywhere = everywhere or not address.strip("0")
    return (found if read else None), everywhere


def _anki(settings: dict) -> dict:
    anki = pipeline.anki_from(settings)
    try:
        version = anki.version()
    except AnkiError as e:
        fix = "Enter the AnkiConnect key in Settings" if "api key" in str(e).lower() else ANKI_HELP
        return {"ok": False, "version": None, "profile": None, "error": str(e), "detail": e.detail, "fix": fix}
    profile = getattr(anki, "active_profile", lambda: None)()
    return {"ok": True, "version": version, "profile": profile, "error": "", "fix": ""}


def _tts(settings: dict) -> dict:
    engine = settings["audio"].get("tts_engine") or "edge"
    error, down = media.LAST_ENGINE_ERROR.get(engine, ("", False))
    if engine not in media.ENGINES:
        return {"engine": engine, "ok": not error, "state": "unknown" if error else "ready", "error": error,
                "fix": "Check your internet connection" if error else ""}
    info = media.ENGINES[engine]
    label = info["label"]
    listening, _ = _listening(settings["audio"].get(info["url_key"]) or "")
    if down and listening:  # it has started since
        media.LAST_ENGINE_ERROR.pop(engine, None)
        error, down = "", False
    if listening is False or (listening is None and down):
        return {"engine": engine, "ok": False, "state": "not_running",
                "error": f"{label} isn't running; Microsoft voices are used instead",
                "fix": f"Start {label}, or choose another voice in Settings"}
    if error:
        return {"engine": engine, "ok": False, "state": "fallback", "error": error,
                "fix": f"Check {label}, or choose another voice in Settings"}
    return {"engine": engine, "ok": True, "state": "ready" if listening else "unknown", "error": "", "fix": ""}


def _local_audio(settings: dict) -> dict:
    url = (settings["audio"].get("local_url") or "").rstrip("/")
    used = settings["audio"].get("word_source") != "tts"
    ok = False
    if url.startswith(("http://", "https://")):
        try:
            with media._open(urllib.request.Request(url + "/", headers=media.UA), 2):
                ok = True
        except urllib.error.HTTPError:  # any answer means it is there
            ok = True
        except Exception:
            ok = False
    fix = "" if ok or not used else "Start the local audio server (its add-on runs inside Anki)"
    return {"ok": ok, "used": used, "fix": fix}


def _stamp(path: Path) -> float:
    m = re.search(r"corrupt-(\d{8}-\d{6})", path.name)
    try:
        return time.mktime(time.strptime(m.group(1), "%Y%m%d-%H%M%S"))
    except (AttributeError, ValueError, OverflowError):
        return path.stat().st_mtime


def _warnings(settings: dict, anki: dict) -> list[dict]:
    out = []
    broken = sorted(config.SETTINGS_FILE.parent.glob(config.SETTINGS_FILE.name + ".corrupt-*"), key=_stamp)
    if broken and time.time() - _stamp(broken[-1]) < 7 * 86400:
        out.append({"id": "settings_corrupt",
                    "message": f"Your settings file was damaged and was kept as {broken[-1].name}; defaults are in use.",
                    "fix": f"Repair {broken[-1]} and rename it to settings.json, or set things up again in Settings."})
    url = settings["anki"].get("url") or config.DEFAULTS["anki"]["url"]
    if anki["ok"] and _listening(url)[1] and _answers_without_key(settings):
        out.append({"id": "anki_open_network",
                    "message": "Anyone on your network can control Anki: AnkiConnect listens on every "
                               "interface without a key.",
                    "fix": 'In Anki: Tools → Add-ons → AnkiConnect → Config, set "webBindAddress" to '
                           '"127.0.0.1" (or set an "apiKey" and enter it in Settings), then restart Anki.'})
    if settings["images"].get("source") == "gemini" and not settings["providers"]["gemini_api"].get("api_key"):
        out.append({"id": "gemini_key_missing", "message": "Pictures are set to Gemini, but there is no Gemini key.",
                    "fix": "Add a Gemini API key in Settings, or choose picture search."})
    if settings["audio"].get("tts_engine") in media.ENGINES and not shutil.which("ffmpeg"):
        out.append({"id": "ffmpeg_missing", "message": "ffmpeg is missing, so audio is saved as large WAV files.",
                    "fix": "Install ffmpeg."})
    return out


def _answers_without_key(settings: dict) -> bool:
    if not settings["anki"].get("api_key"):
        return True
    try:
        pipeline.anki_from({**settings, "anki": {**settings["anki"], "api_key": ""}}).version()
        return True
    except AnkiError:
        return False


def status(settings: dict, refresh: bool = False) -> dict:
    """For the page's readiness panel. Never waits for a CLI unless asked to refresh."""
    available = providers.availability(settings)
    checks = [_start_check(n, settings, refresh) for n in ("claude_cli", "agy") if available[n]["available"]]
    if refresh:
        end = time.monotonic() + AUTH_WAIT
        for thread in filter(None, checks):
            thread.join(max(0, end - time.monotonic()))
    anki = _anki(settings)
    return {
        "version": __version__, "provider": settings["provider"], "providers": annotate(available, settings),
        "anki": anki, "tts": _tts(settings), "local_audio": _local_audio(settings),
        "warnings": _warnings(settings, anki),
    }
