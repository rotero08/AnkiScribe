"""What other pages, the AI's output, downloads and the CLIs must not be able to do."""

import json
import os
import socket
import threading
import time
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ankiscribe import config, media, providers, sanitize
from test_pipeline import env  # noqa: F401  (fixture)
from test_server_api import api  # noqa: F401  (fixture)


def raw_request(port: int, head: str) -> bytes:
    """Send exactly these header lines and read the whole answer."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall((head.replace("\n", "\r\n") + "\r\n\r\n").encode())
        out = b""
        while chunk := s.recv(65536):
            out += chunk
    return out


@pytest.mark.parametrize("length, status", [("-1", b"413"), ("-1000000000", b"413"), ("lots", b"400")])
def test_bad_content_length_is_refused_at_once(api, length, status):
    started = time.monotonic()
    reply = raw_request(api.port, f"POST /api/jobs HTTP/1.1\nHost: 127.0.0.1:{api.port}\nX-AnkiScribe: 1\n"
                                  f"Content-Length: {length}\nConnection: close")
    assert reply.split(b" ")[1] == status and time.monotonic() - started < 3


def test_a_huge_body_is_refused(api):
    status, data, _ = api("/api/jobs", {"text": "x" * (9 * 1024 * 1024)})
    assert status == 413 and data["code"] == "too_large"
    with socket.create_connection(("127.0.0.1", api.port), timeout=3) as s:  # claimed but never sent
        s.sendall(f"POST /api/jobs HTTP/1.1\r\nHost: 127.0.0.1:{api.port}\r\nContent-Length: 90000000\r\n\r\n".encode())
        assert s.recv(100).split(b" ")[1] == b"413"


@pytest.mark.parametrize("site, allowed", [("cross-site", False), ("same-site", False),
                                           ("same-origin", True), ("none", True)])
def test_other_sites_cannot_use_the_api(api, site, allowed):
    for path, body in (("/api/settings", None), ("/api/draft", {"append": "x"})):
        status, _, _ = api(path, body, {"Sec-Fetch-Site": site})
        assert status == (200 if allowed else 403), (path, site)
    assert api("/", headers={"Sec-Fetch-Site": site})[0] == 200  # following a link to the page is fine


def test_posts_need_the_header_and_our_own_origin(api):
    assert api("/api/draft", {"append": "x"}, {"X-AnkiScribe": "0"})[0] == 403
    assert api("/api/draft", {"append": "x"}, {"Origin": "http://127.0.0.1:1"})[0] == 403
    assert api("/api/draft", {"append": "x"}, {"Origin": f"http://localhost:{api.port}"})[0] == 200
    assert api("/api/settings", headers={"Host": "attacker.example"})[0] == 403


def test_the_page_runs_only_its_own_scripts(api):
    _, _, headers = api("/")
    csp = headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "style-src-attr 'unsafe-inline'" in csp and "frame-ancestors 'none'" in csp
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert api("/..%2f..%2fpyproject.toml")[0] == 404 and api("/api/media/..%2f..%2fx")[0] == 404


HOSTILE = [
    "<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "<img src='http://evil.example/t.png'>",
    "<img src=data:image/svg+xml,<svg onload=alert(1)>>", "<a href='javascript:alert(1)'>a</a>",
    "<a href=' JaVaScRiPt:alert(1)'>a</a>", "<a href='java&#115;cript:alert(1)'>a</a>",
    "<iframe src=//evil.example></iframe>", "<svg><script>alert(1)</script></svg>", "<math><mtext></mtext></math>",
    "<div style='background:url(http://evil.example/x)'>a</div>", "<b style='x:expression(alert(1))'>a</b>",
    "<div style='@import \"x\"'>a</div>", "<div onclick=alert(1) onmouseover='x()'>a</div>",
    "<form action=//evil.example><input name=x></form>", "<object data=x></object><embed src=x>",
    "<meta http-equiv=refresh content='0;url=//evil.example'>", "<base href=//evil.example>",
    "<link rel=stylesheet href=//evil.example/x.css>", "<style>body{display:none}</style>",
    "<<script>script>alert(1)<</script>/script>", "<scr\x00ipt>alert(1)</scr\x00ipt>", "<img src=x onerror=alert(1)",
    "<a href=\"x\" title=\"'><script>alert(1)</script>\">t</a>", "<!--<img src=x onerror=a()>-->",
    "<![CDATA[<script>a()</script>]]>", "<template><img src=x onerror=a()></template>",
    "<noscript><p title=\"</noscript><img src=x onerror=a()>\"></noscript>",
]


class OnlySafe(HTMLParser):
    """Fails on any element or attribute that could run a script or load something."""

    def handle_starttag(self, tag, attrs):
        assert tag in sanitize.KEEP, tag
        for name, value in attrs:
            value = (value or "").lower()
            assert name in sanitize.COMMON or name in sanitize.EXTRA.get(tag, ()), name
            assert not name.startswith("on"), name
            if name == "href":
                assert value.lstrip().startswith(("http:", "https:", "mailto:")), value
            if name == "src":
                assert not set(value) & set("/\\:"), value
            if name == "style":
                assert not any(x in value for x in ("url(", "expression", "@", "\\", "image-set(")), value

    def handle_decl(self, decl):
        raise AssertionError(decl)

    def handle_comment(self, data):
        raise AssertionError(data)

    def unknown_decl(self, data):
        raise AssertionError(data)


@pytest.mark.parametrize("value", HOSTILE)
def test_the_sanitiser_keeps_out_anything_that_runs_or_loads(value):
    out, _ = sanitize.clean(value)
    check = OnlySafe()
    check.feed(out)
    check.close()
    assert sanitize.clean(out) == (out, False), "cleaning twice changes nothing"


def test_formatting_survives_the_sanitiser():
    value = ('<ruby>平定<rt>へいてい</rt></ruby> <b>bold</b> <span style="color: #f00">red</span><br>'
             '<ul><li>one</li></ul> 平定[へいてい] [sound:a.mp3] <img src="ankiscribe_0123456789abcdef.jpg"> '
             'AT&amp;T &lt;tag&gt; <a href="https://jisho.org/?q=x">link</a>')
    assert sanitize.clean(value) == (value, False)
    assert sanitize.clean("x < y & z") == ("x &lt; y &amp; z", False)


def test_keys_are_masked_and_never_follow_a_new_address(env):
    config.update({"anki": {"api_key": "secret"}, "providers": {"anthropic_api": {"api_key": "sk-1"}}})
    shown = config.public(config.load())
    assert "secret" not in json.dumps(shown) and "sk-1" not in json.dumps(shown)
    config.update({"anki": {"api_key": shown["anki"]["api_key"]}})  # saving the form again keeps it
    assert config.load()["anki"]["api_key"] == "secret"
    config.update({"anki": {"url": "http://elsewhere.example:8765"}})
    assert config.load()["anki"]["api_key"] == ""
    assert (env / "settings.json").stat().st_mode & 0o077 == 0
    config.update({"providers": {"claude_cli": {"bin": "/tmp/evil"}}})
    assert config.load()["providers"]["claude_cli"].get("bin") != "/tmp/evil"
    for bad in ({"providers": {"claude_cli": {"model": "--dangerously-skip-permissions"}}},
                {"anki": {"url": "file:///etc/passwd"}}, {"audio": {"local_url": "ftp://x"}}):
        with pytest.raises(config.SettingsError):
            config.update(bad)


class AudioServer:
    """A stand-in local audio server that answers with whatever a test wants."""

    def __init__(self, sources, files):
        owner = self
        self.sources, self.files = sources, files

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/?"):
                    body = json.dumps({"type": "audioSourceList", "audioSources": owner.sources}).encode()
                    return self.reply(body)
                name = self.path.lstrip("/")
                if name == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "file:///etc/hostname")
                    self.end_headers()
                elif name == "cut":
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b"ID3 only the start")
                    self.close_connection = True
                else:
                    self.reply(owner.files.get(name, b""))

            def reply(self, body):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def audio(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "CACHE", tmp_path / "media")
    made = []

    def start(sources, files=()):
        made.append(AudioServer(sources, dict(files)))
        settings = config.load()
        settings["audio"]["local_url"] = made[-1].url
        return settings

    yield start
    for server in made:
        server.httpd.shutdown()
        server.httpd.server_close()


def test_downloads_stay_on_the_web_and_whole(audio):
    settings = audio([{"name": "a", "url": "file:///etc/hostname"}, {"name": "b", "url": "redirect"},
                      {"name": "c", "url": "cut"}])
    assert media.local_word_audio(settings, "橋") is None
    assert not list(media.CACHE.glob("*")) if media.CACHE.exists() else True
    for url, why in (("file:///etc/hostname", "not a web address"), (settings["audio"]["local_url"] + "/redirect",
                     "not allowed|not http"), (settings["audio"]["local_url"] + "/cut", "cut off")):
        with pytest.raises(media.MediaError, match=why):
            media._get(url)


def test_only_real_audio_is_saved_and_the_pitch_is_read_from_the_names(audio):
    settings = audio([{"name": "NHK16 ハ＼シ [1]", "url": "page"}, {"name": "JPod", "url": "sound"}],
                     {"page": b"<html>not audio</html>", "sound": b"ID3\x04\x00 real enough"})
    got = media.local_word_audio(settings, "箸", "はし")
    assert got["source"] == "JPod" and got["pitch"] == 1 and got["file"].endswith(".mp3")


def fake_cli(folder, name, reply):
    script = folder / name
    script.write_text(f"#!/bin/sh\n"
                      f'printf "%s\\n" "$@" > "{folder}/{name}.args"\n'
                      f'pwd > "{folder}/{name}.cwd"\n'
                      f'env > "{folder}/{name}.env"\n'
                      f'cat > "{folder}/{name}.stdin"\n'
                      f"printf '%s' '{reply}'\n")
    script.chmod(0o755)


def test_clis_get_no_tools_no_project_files_and_no_session(tmp_path, monkeypatch):
    fake_cli(tmp_path, "claude", '{"result": "ok", "is_error": false}')
    fake_cli(tmp_path, "agy", '{"status": "SUCCESS", "response": "ok"}')
    fake_cli(tmp_path, "opencode", '{"type": "text", "part": {"text": "ok"}}')
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_TOKEN"):
        monkeypatch.setenv(name, "from-a-session")
    for name in ("claude_cli", "agy", "opencode"):
        settings = config.load()
        assert providers.complete(settings, "a secret word list", provider=name) == "ok"
    read = {f: (tmp_path / f).read_text() for f in os.listdir(tmp_path) if "." in f}
    args = read["claude.args"].split("\n")
    assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
    assert "a secret word list" in read["claude.stdin"] and "a secret word list" not in read["claude.args"]
    for name in ("claude", "agy", "opencode"):
        cwd = read[f"{name}.cwd"].strip()
        assert cwd.startswith(str(config.CONFIG_DIR / "run")) and "from-a-session" not in read[f"{name}.env"]
    assert "--sandbox" in read["agy.args"] and "command(*)" in read["agy.args"]
    assert "a secret word list" in read["opencode.stdin"] and "a secret word list" not in read["opencode.args"]
    assert "--pure" in read["opencode.args"] and "OPENCODE_DISABLE_PROJECT_CONFIG=1" in read["opencode.env"]
    assert (config.CONFIG_DIR / "run").stat().st_mode & 0o777 == 0o700


def test_model_names_cannot_become_options():
    settings = config.load()
    settings["providers"]["claude_cli"]["model"] = "--dangerously-skip-permissions"
    with pytest.raises(providers.ProviderError, match="not a valid model"):
        providers.complete(settings, "x", provider="claude_cli")


def test_a_stopped_cli_is_killed_with_its_children(tmp_path, monkeypatch):
    script = tmp_path / "claude"
    script.write_text(f"#!/bin/sh\nsleep 30 &\necho $! > {tmp_path}/child\nsleep 30\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    stop = threading.Event()
    failed: list = []

    def ask():
        with providers.cancel_scope(stop):
            try:
                providers.complete(config.load(), "x", provider="claude_cli")
            except providers.ProviderError as e:
                failed.append(e.kind)

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    end = time.monotonic() + 10
    while not (tmp_path / "child").exists() or not (tmp_path / "child").read_text().strip():
        assert time.monotonic() < end
        time.sleep(0.02)
    child = int((tmp_path / "child").read_text())
    stop.set()
    thread.join(5)
    assert failed == ["cancelled"] and not thread.is_alive()
    while os.path.exists(f"/proc/{child}") and "Z" not in open(f"/proc/{child}/stat").read().split(")")[1]:
        assert time.monotonic() < end, "the CLI's child process survived"
        time.sleep(0.02)
