"""Add-on logic that needs neither Qt nor the collection: settings, calls to the AnkiScribe
app, which fields may be written, and the wording of the summaries."""

from __future__ import annotations

import html
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Sequence

DEFAULT_URL = "http://127.0.0.1:8977"
DEFAULT_SHORTCUT = "Ctrl+Shift+Y"
CHUNK = 8  # notes per request to /api/fill, normally one AI call
CONFIRM_ABOVE = 20
SERVICE = "ankiscribe.service"
MEDIA_NAME = re.compile(r"ankiscribe_[0-9a-f]{16}\.[a-z0-9]{2,4}")


# ------------------------------------------------------------------ add-on settings

def server_url(config: Mapping[str, Any]) -> str:
    url = str(config.get("server_url") or "").strip() or DEFAULT_URL
    if "://" not in url:
        url = "http://" + url
    return url.rstrip("/")


def fill_on_add_types(config: Mapping[str, Any]) -> List[str]:
    wanted = config.get("fill_on_add") or []
    if isinstance(wanted, str):  # one name, not a list of its letters
        wanted = [wanted]
    return [name for name in wanted if isinstance(name, str)] if isinstance(wanted, list) else []


def shortcut_key(config: Mapping[str, Any]) -> str:
    value = config.get("shortcut", DEFAULT_SHORTCUT)
    return value.strip() if isinstance(value, str) else DEFAULT_SHORTCUT


# ------------------------------------------------------------------ talking to the app

class ServerDown(Exception):
    """Nothing answers at the configured address."""


class ServerError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


# the app is on this computer: never send its requests to a proxy from the environment
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

TIMED_OUT = "AnkiScribe took too long to answer (try fewer notes, or a faster AI model)"
LOST = "the connection to AnkiScribe was lost (was it restarted?)"


def request(url: str, body: Optional[Mapping[str, Any]] = None, timeout: float = 900) -> Any:
    """GET, or POST when there is a body; returns the decoded JSON reply."""
    headers = {"X-AnkiScribe": "1"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    bad_address = f"“{url}” isn't a web address: check server_url in the add-on settings"
    try:
        with _OPENER.open(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as reply:
            raw = reply.read()
    except urllib.error.HTTPError as e:
        raise ServerError(_error_text(e), e.code) from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise ServerError(TIMED_OUT) from None
        if isinstance(e.reason, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            raise ServerError(LOST) from None
        raise ServerDown(str(e.reason)) from None
    except (TimeoutError, socket.timeout):
        raise ServerError(TIMED_OUT) from None
    except http.client.InvalidURL:
        raise ServerError(bad_address) from None
    except (ConnectionError, http.client.HTTPException):
        raise ServerError(LOST) from None
    except ValueError:
        raise ServerError(bad_address) from None
    try:
        return json.loads(raw)
    except ValueError:
        raise ServerError("AnkiScribe sent a reply that can't be read (is another program on that port?)") from None


def _error_text(e: urllib.error.HTTPError) -> str:
    try:
        message = json.loads(e.read().decode("utf-8", "replace")).get("error")
    except Exception:
        message = None
    return str(message) if message else f"AnkiScribe answered HTTP {e.code}"


def ping(url: str, timeout: float = 3) -> str:
    """"ours" (AnkiScribe answers), "other" (some other program does) or "down"."""
    try:
        with _OPENER.open(urllib.request.Request(url + "/api/ping"), timeout=timeout) as reply:
            server = reply.headers.get("Server", "")
    except urllib.error.HTTPError as e:  # an older AnkiScribe has no /api/ping
        server = e.headers.get("Server", "")
    except Exception:
        return "down"
    return "ours" if server.startswith("AnkiScribe") else "other"


def can_start_service() -> bool:
    """Whether "Start AnkiScribe" can work here (not from inside a flatpak sandbox)."""
    sandboxed = os.environ.get("FLATPAK_ID") or os.path.exists("/.flatpak-info")
    return not sandboxed and shutil.which("systemctl") is not None


def start_service() -> str:
    """Start the background service; returns "" or what went wrong."""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return "systemctl was not found"
    env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}  # Anki's libraries break it
    try:
        done = subprocess.run([systemctl, "--user", "start", SERVICE], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    if done.returncode == 0:
        return ""
    message = (done.stderr or done.stdout).strip()
    if "not found" in message or "could not be found" in message:
        return ("AnkiScribe isn't installed as a background service yet: run scripts/install_services.sh "
                "once in its folder (or start it with ./run.sh).")
    return message or f"systemctl exited with {done.returncode}"


def start_and_wait(url: str, seconds: float = 10) -> str:
    """Start the service and wait until the app answers; returns "" or what went wrong."""
    problem = start_service()
    if problem:
        return problem
    end = time.monotonic() + seconds
    while ping(url, timeout=1) != "ours":
        if time.monotonic() > end:
            return "the service started but doesn't answer: see `journalctl --user -u ankiscribe`"
        time.sleep(0.3)
    return ""


# ------------------------------------------------------------------ note fields

_SOUND = re.compile(r"\[sound:[^\]]*\]")
_BREAK = re.compile(r"<br\s*/?>|</div>|</li>|</p>", re.I)
_TAG = re.compile(r"<[^>]+>")
_MEDIA = re.compile(r"\[sound:|<(img|video|audio|source|iframe|object|embed|svg|math)\b", re.I)


def plain(value: str) -> str:
    """The text of a field, without markup or sound references."""
    value = _BREAK.sub("\n", _SOUND.sub("", value or ""))
    return html.unescape(_TAG.sub("", value)).strip()


def has_content(value: str) -> bool:
    """True when a field holds text or media of any kind (the same rule as the app)."""
    return bool(plain(value) or _MEDIA.search(value or ""))


def writable(current: Mapping[str, str], sent: Mapping[str, str], new: Mapping[str, str]) -> Dict[str, str]:
    """The generated values that may go into a note now: only into fields that are still as
    they were sent, and empty."""
    return {name: value for name, value in new.items()
            if value and name in current and current[name] == sent.get(name) and not has_content(current[name])}


def classify(fields: Mapping[str, str]) -> str:
    """"empty" (no word to go on), "complete" (nothing left to fill) or "todo"."""
    if not any(plain(v) for v in fields.values()):
        return "empty"
    return "complete" if all(has_content(v) for v in fields.values()) else "todo"


def chunks(targets: Sequence[Any], size: int = CHUNK) -> List[List[Any]]:
    """Cut into requests of one note type each (every target has a .model)."""
    groups: Dict[str, List[Any]] = {}
    for target in targets:
        groups.setdefault(target.model, []).append(target)
    return [group[i:i + size] for group in groups.values() for i in range(0, len(group), size)]


# ------------------------------------------------------------------ messages

def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def brief(errors: Sequence[str], limit: int = 3) -> str:
    unique = list(dict.fromkeys(e for e in errors if e))
    more = f" (and {len(unique) - limit} more)" if len(unique) > limit else ""
    return "; ".join(unique[:limit]) + more


def note_summary(fields: int, errors: Sequence[str]) -> str:
    """One message for one note, with its problems in it."""
    if fields:
        return f"AnkiScribe filled {plural(fields, 'field')}" + (f"; {brief(errors)}" if errors else "")
    if errors:
        return f"AnkiScribe couldn't fill this note: {brief(errors)}"
    return "AnkiScribe: nothing to fill"


def batch_summary(filled: int, todo: int, stopped: str = "", errors: Sequence[str] = (),
                  complete: int = 0, empty: int = 0) -> str:
    """One message for a batch: what was filled, why it stopped, what was left out."""
    end = "; cancelled" if stopped == "cancelled" else f"; stopped: {stopped}" if stopped else ""
    lines = []
    if todo:
        head = f"AnkiScribe filled {filled} of {plural(todo, 'note')}" if filled else (
            f"AnkiScribe didn't fill any of the {plural(todo, 'note')}" if todo > 1
            else "AnkiScribe didn't fill the note")
        lines.append(head + end)
    else:
        lines.append("AnkiScribe: nothing to fill")
    if complete:
        lines.append(f"{plural(complete, 'note')} had no empty field")
    if empty:
        lines.append(f"{plural(empty, 'note')} had no word to go on (type one first)")
    problems = [e for e in errors if e and e != stopped]
    if problems:
        lines.append(f"Problems: {brief(problems)}")
    return "\n".join(lines)
