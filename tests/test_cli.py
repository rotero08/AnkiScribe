"""`ankiscribe add` / `ankiscribe open` and starting the app on a busy port."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ankiscribe import __main__ as app
from ankiscribe import cli

ROOT = Path(__file__).resolve().parent.parent
posix = pytest.mark.skipif(os.name != "posix", reason="needs a POSIX shell for the fake tools")


class Fake:
    """A stand-in server: by default AnkiScribe, recording what it is sent."""

    def __init__(self, server="AnkiScribe/0.2.0", draft_status=200):
        fake = self
        self.posts = []

        class Handler(BaseHTTPRequestHandler):
            server_version, sys_version = server, ""

            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.reply(200, {"app": "ankiscribe"})

            def do_POST(self):
                sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.posts.append((self.path, self.headers.get("X-AnkiScribe"), sent))
                self.reply(draft_status, {"error": "too big for the list", "code": "x"} if draft_status != 200 else {})

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    made = []

    def make(**kw):
        made.append(Fake(**kw))
        return made[-1]

    yield make
    for fake in made:
        fake.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def path(tmp_path, monkeypatch):
    """Every test: PATH holds only what it puts there (no real notify-send, clipboard or systemctl)."""
    folder = tmp_path / "tools"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    for name in ("WAYLAND_DISPLAY", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    return folder


@pytest.fixture
def tools(path):
    def make(name, body):
        script = path / name
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
        return script

    return make


@pytest.fixture
def saved(monkeypatch):
    texts = []
    monkeypatch.setattr(cli, "_append_draft", texts.append)
    return texts


def note_log(tools, tmp_path):
    log = tmp_path / "notify.log"
    tools("notify-send", f'printf "%s\\n" "$@" >> {shlex.quote(str(log))}')
    return lambda: log.read_text() if log.exists() else ""


# ------------------------------------------------------------------ add

def test_add_sends_the_words_to_the_running_app(server, saved, capsys):
    fake = server()
    assert cli.add(["猫", "to eat"], clipboard=False, quiet=False, port=fake.port) == 0
    assert fake.posts == [("/api/draft", "1", {"append": "猫 to eat", "source": "cli"})]
    assert not saved and "Added to AnkiScribe: 猫 to eat" in capsys.readouterr().out


@posix
def test_add_notifies_with_escaped_text_and_counts_lines(server, saved, tools, tmp_path):
    shown = note_log(tools, tmp_path)
    fake = server()
    assert cli.add(["<b>x</b> & y\nsecond\n\nthird"], False, False, fake.port) == 0
    log = shown()
    assert "-a\nAnkiScribe\n-i\n" in log and "Added to AnkiScribe" in log
    assert "&lt;b&gt;x&lt;/b&gt; &amp; y (+2 lines)" in log
    assert cli.add(["quiet"], False, True, fake.port) == 0
    assert "quiet" not in shown()


@pytest.mark.parametrize("state", ["down", "other", "old"])
def test_add_saves_to_the_list_when_the_app_cannot_take_it(server, saved, capsys, state):
    if state == "down":
        port = free_port()
    else:
        fake = server(server="nginx/1" if state == "other" else "AnkiScribe/0.1.0",
                      draft_status=404)
        port = fake.port
    assert cli.add(["犬"], False, False, port) == 0
    assert saved == ["犬"]
    assert ("restart AnkiScribe" if state == "old" else "isn't running") in capsys.readouterr().out


def test_add_shows_the_servers_error(server, saved, capsys):
    fake = server(draft_status=413)
    assert cli.add(["x"], False, False, fake.port) == 1
    assert not saved and "too big for the list" in capsys.readouterr().err


def test_add_reports_a_draft_that_cannot_be_saved(monkeypatch, capsys):
    def fail(text):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "_append_draft", fail)
    assert cli.add(["x"], False, False, free_port()) == 1
    assert "disk full" in capsys.readouterr().err


class Stdin:
    def __init__(self, data: bytes, tty=False):
        import io

        self.buffer, self.tty = io.BytesIO(data), tty

    def isatty(self):
        return self.tty


def test_add_reads_piped_text_and_normalises_it(monkeypatch, saved):
    monkeypatch.setattr(sys, "stdin", Stdin("\ufeffone\r\ntwo\rthree".encode()))
    assert cli.add([], False, True, free_port()) == 0
    assert saved == ["one\ntwo\nthree"]


@pytest.mark.parametrize("data, message", [
    (b"", "no text"), (b"  \n\t", "no text"), (b"a\0b", "binary"), (b"\xff\xfe\x00", "binary"),
    (b"caf\xe9", "UTF-8"), (b"x" * 200_001, "200 KB"),
])
def test_add_refuses_text_that_is_not_text(monkeypatch, saved, capsys, data, message):
    monkeypatch.setattr(sys, "stdin", Stdin(data))
    assert cli.add([], False, False, free_port()) == 1
    assert not saved and message in capsys.readouterr().err


def test_add_needs_something(monkeypatch, saved, capsys):
    monkeypatch.setattr(sys, "stdin", Stdin(b"", tty=True))
    assert cli.add([], False, False, free_port()) == 1
    assert cli.add(["x"], True, False, free_port()) == 1
    err = capsys.readouterr().err
    assert "nothing to add" in err and "not both" in err and not saved


@posix
def test_add_from_the_clipboard(tools, saved, capsys):
    assert cli.add([], True, False, free_port()) == 1
    assert "no clipboard tool" in capsys.readouterr().err

    tools("xclip", "exit 1")
    tools("xsel", "printf '  from\\r\\nxsel  '")
    assert cli.add([], True, True, free_port()) == 0
    assert saved == ["  from\nxsel  "]


@posix
def test_an_empty_wayland_clipboard_is_not_replaced_by_the_x11_one(tools, saved, monkeypatch, capsys):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    tools("wl-paste", "echo 'Nothing is copied' >&2; exit 1")
    tools("xclip", "printf 'stale words'")
    assert cli.add([], True, False, free_port()) == 1
    assert not saved and "Nothing is copied" in capsys.readouterr().err


# ------------------------------------------------------------------ open

@pytest.fixture
def opened(monkeypatch):
    urls = []
    monkeypatch.setattr(cli.webbrowser, "open", urls.append)
    return urls


def test_open_when_it_is_running(server, opened):
    fake = server()
    assert cli.open_app(fake.port) == 0
    assert opened == [f"http://127.0.0.1:{fake.port}/"]


def test_open_refuses_a_port_used_by_another_program(server, opened, capsys):
    fake = server(server="nginx/1")
    assert cli.open_app(fake.port) == 1
    assert not opened and "another program" in capsys.readouterr().err


@posix
@pytest.mark.parametrize("unit", ["installed", "missing"])
def test_open_starts_the_service_if_installed(tools, tmp_path, opened, monkeypatch, unit):
    log = tmp_path / "systemctl.log"
    tools("systemctl", f'echo "$*" >> {shlex.quote(str(log))}\n'
                       f'[ "$2" != cat ] || [ {unit} = installed ]')
    port = free_port()
    states = iter(["down", "down", "ours"])
    monkeypatch.setattr(cli, "probe", lambda p, path="/api/ping": next(states, "ours"))
    result = cli.open_app(port)
    if unit == "installed":
        assert result == 0 and opened == [f"http://127.0.0.1:{port}/"]
        assert log.read_text().splitlines() == ["--user cat ankiscribe.service",
                                                "--user start ankiscribe.service"]
    else:
        assert result is None and not opened  # the caller serves it itself


@posix
def test_open_reports_a_service_that_will_not_start(tools, opened, capsys):
    tools("systemctl", '[ "$2" = cat ] && exit 0; echo "Unit is masked." >&2; exit 1')
    assert cli.open_app(free_port()) == 1
    assert "Unit is masked." in capsys.readouterr().err and not opened


# ------------------------------------------------------------------ the command line

def test_port_comes_from_the_option_or_the_environment(monkeypatch):
    monkeypatch.setenv("ANKISCRIBE_PORT", "9001")
    assert app.parse([]).port == 9001
    assert app.parse(["--port", "9002", "add", "x"]).port == 9002
    assert app.parse(["add", "--port", "9003", "x"]).port == 9003
    assert app.parse(["open", "--port", "9004"]).port == 9004
    monkeypatch.delenv("ANKISCRIBE_PORT")
    assert app.parse([]).port == 8977
    args = app.parse(["add", "--clipboard", "--quiet"])
    assert args.command == "add" and args.clipboard and args.quiet and args.words == []


def run_app(tmp_path, *args, **env):
    full = {"PATH": str(tmp_path / "tools"), "HOME": str(tmp_path), "ANKISCRIBE_HOME": str(tmp_path / "cfg"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8", **env}
    return subprocess.run([sys.executable, "-m", "ankiscribe", *args], env=full, capture_output=True,
                          encoding="utf-8", timeout=60)


def test_a_busy_port_is_explained(server, tmp_path):
    ours, other = server(), server(server="nginx/1")
    done = run_app(tmp_path, "--no-browser", "--port", str(ours.port))
    assert done.returncode == 1 and "already running" in done.stdout, done.stdout + done.stderr
    done = run_app(tmp_path, "--no-browser", "--port", str(other.port))
    assert done.returncode == 1 and "used by another program" in done.stderr
    assert "Traceback" not in done.stderr


@posix
def test_a_second_start_opens_the_running_one(server, tmp_path):
    ours = server()
    log = tmp_path / "browser.log"
    browser = tmp_path / "browser"
    browser.write_text(f"#!/bin/sh\necho \"$1\" >> {shlex.quote(str(log))}\n")
    browser.chmod(0o755)
    done = run_app(tmp_path, "--port", str(ours.port), BROWSER=f"{shlex.quote(str(browser))} %s")
    assert done.returncode == 0, done.stderr
    assert log.read_text().strip() == f"http://127.0.0.1:{ours.port}/"


def test_add_from_the_command_line_writes_the_shared_draft(tmp_path):
    pytest.importorskip("ankiscribe.drafts")
    done = run_app(tmp_path, "add", "--port", str(free_port()), "雨", "rain")
    assert done.returncode == 0, done.stderr
    assert "雨 rain" in (tmp_path / "cfg" / "draft.json").read_text(encoding="utf-8")
