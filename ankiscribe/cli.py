"""`ankiscribe add` and `ankiscribe open`: talk to the running app, or get by without it."""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional

DEFAULT_PORT = 8977
MAX_TEXT = 200_000  # bytes
ICON = Path(__file__).parent / "web" / "icon.svg"
CLIPBOARD = (("wl-paste", "--no-newline"), ("xclip", "-selection", "clipboard", "-o"),
             ("xsel", "--clipboard", "--output"), ("pbpaste",))
SERVICE = "ankiscribe.service"

# the app is on this computer: never send its requests to a proxy from the environment
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class CliError(Exception):
    pass


def default_port() -> int:
    raw = os.environ.get("ANKISCRIBE_PORT", "").strip()
    if not raw:
        return DEFAULT_PORT
    if not raw.isdigit():
        raise SystemExit(f"ANKISCRIBE_PORT is not a port number: {raw!r}")
    return int(raw)


def probe(port: int, path: str = "/api/ping") -> str:
    """"ours" (AnkiScribe answers), "other" (some other program does) or "down"."""
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=3) as reply:
            server = reply.headers.get("Server", "")
    except urllib.error.HTTPError as e:  # an older AnkiScribe has no /api/ping
        server = e.headers.get("Server", "")
    except Exception:
        return "down"
    return "ours" if server.startswith("AnkiScribe/") else "other"


# ------------------------------------------------------------------ add

def read_clipboard() -> str:
    errors = []
    tools = list(CLIPBOARD)
    if not os.environ.get("WAYLAND_DISPLAY"):
        tools.append(tools.pop(0))  # wl-paste needs Wayland: try the others first
    for command in tools:
        tool = shutil.which(command[0])
        if not tool:
            continue
        try:
            done = subprocess.run([tool, *command[1:]], capture_output=True, stdin=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError) as e:
            errors.append(str(e))
            continue
        if done.returncode == 0:
            return _decode(done.stdout)
        errors.append(done.stderr.decode("utf-8", "replace").strip() or "it is empty")
        if command[0] == "wl-paste" and os.environ.get("WAYLAND_DISPLAY"):
            break  # on Wayland this is the clipboard: the X11 tools would read a stale one
    if errors:
        raise CliError(f"couldn't read the clipboard: {errors[0]}")
    raise CliError("no clipboard tool found (install wl-clipboard or xclip)")


def _decode(data: bytes) -> str:
    if b"\0" in data:
        raise CliError("that is a picture or other binary data, not text")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CliError("that isn't UTF-8 text")


def gather_text(words: list, clipboard: bool) -> str:
    if clipboard and words:
        raise CliError("give words or --clipboard, not both")
    if clipboard:
        text = read_clipboard()
    elif words:
        text = " ".join(words)
    elif sys.stdin is not None and not sys.stdin.isatty():
        text = _decode(sys.stdin.buffer.read(MAX_TEXT + 1))
    else:
        raise CliError("nothing to add: give some words, pipe them in, or use --clipboard")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\0" in text:
        raise CliError("that is binary data, not text")
    if not text.strip():
        raise CliError("there is no text to add" + (" (the clipboard is empty)" if clipboard else ""))
    if len(text.encode("utf-8", "replace")) > MAX_TEXT:
        raise CliError("that is over 200 KB: paste it into the editor or add it in pieces")
    return text


def _append_draft(text: str) -> None:
    from . import drafts  # written straight to the file when no server is there to take it

    drafts.append(text, "cli")


def send(text: str, port: int) -> str:
    """Add text to the editor's list; returns "" or a remark for the confirmation."""
    state = probe(port)
    if state == "ours":
        body = json.dumps({"append": text, "source": "cli"}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/draft", data=body,
                                         headers={"Content-Type": "application/json", "X-AnkiScribe": "1"})
        try:
            with _OPENER.open(request, timeout=10):
                return ""
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise CliError(_server_message(e))
            remark = "restart AnkiScribe to see it"  # it is an older version, without drafts
        except (OSError, ValueError) as e:
            raise CliError(f"couldn't reach AnkiScribe: {e}")
    else:
        remark = "AnkiScribe isn't running: saved for when it starts"
    try:
        _append_draft(text)
    except Exception as e:
        raise CliError(f"couldn't save the text: {e}")
    return remark


def _server_message(e: urllib.error.HTTPError) -> str:
    try:
        return str(json.loads(e.read())["error"])
    except Exception:
        return f"AnkiScribe answered HTTP {e.code}"


def notify(title: str, body: str, failed: bool = False) -> None:
    """A desktop notification; printed as well on a terminal, or instead when there is none."""
    tool = shutil.which("notify-send")
    shown = False
    if tool:
        try:
            shown = subprocess.run([tool, "-a", "AnkiScribe", "-i", str(ICON), "--", title,
                                    html.escape(body, quote=False)],  # the body is read as markup
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
    out = sys.stderr if failed else sys.stdout
    if out is not None and (failed or not shown or out.isatty()):
        print(f"{title}: {body}", file=out)


def preview(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first = lines[0] if len(lines[0]) <= 80 else lines[0][:79] + "…"
    more = len(lines) - 1
    return f"{first} (+{more} line{'' if more == 1 else 's'})" if more else first


def add(words: list, clipboard: bool, quiet: bool, port: int) -> int:
    try:
        text = gather_text(words, clipboard)
        remark = send(text, port)
    except CliError as e:
        notify("Couldn't add to AnkiScribe", str(e), failed=True)
        return 1
    if not quiet:
        notify("Added to AnkiScribe", preview(text) + (f"\n{remark}" if remark else ""))
    return 0


# ------------------------------------------------------------------ open

def _systemctl(*args: str) -> Optional[subprocess.CompletedProcess]:
    tool = shutil.which("systemctl")
    if not tool:
        return None
    env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}  # in case Anki launched us
    try:
        return subprocess.run([tool, "--user", *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None


def open_app(port: int, wait: float = 10) -> Optional[int]:
    """Open the editor, starting the service first if needed. None: nothing to start, so serve."""
    url = f"http://127.0.0.1:{port}/"
    state = probe(port)
    if state == "ours":
        webbrowser.open(url)
        return 0
    if state == "other":
        notify("Couldn't open AnkiScribe", f"port {port} is used by another program", failed=True)
        return 1
    found = _systemctl("cat", SERVICE)
    if found is None or found.returncode != 0:
        return None
    started = _systemctl("start", SERVICE)
    if started is None or started.returncode != 0:
        reason = (started.stderr.strip() if started else "") or "systemctl failed"
        notify("Couldn't start AnkiScribe", reason, failed=True)
        return 1
    end = time.monotonic() + wait
    while probe(port) != "ours":
        if time.monotonic() > end:
            notify("Couldn't open AnkiScribe", "the service doesn't answer: see "
                   "journalctl --user -u ankiscribe", failed=True)
            return 1
        time.sleep(0.3)
    webbrowser.open(url)
    return 0
