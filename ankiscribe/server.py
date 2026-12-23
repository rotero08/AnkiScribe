"""Local web server: the editor page plus a small JSON API.

Listens on 127.0.0.1 only. Requests must name this server in the Host header,
every POST must carry the X-AnkiScribe header from a same-origin page (or from
the Anki add-on or the command line), and the API refuses browser requests made
by other sites, so they can't drive it.
"""

from __future__ import annotations

import json
import mimetypes
import re
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, chat, config, drafts, fieldroles, health, media, pipeline, providers
from .anki import AnkiError

WEB = Path(__file__).parent / "web"
MAX_BODY = 8 * 1024 * 1024
DRAIN = 32 * 1024 * 1024  # a too large body is read (and dropped) so the client gets the answer
QUIET = ("/api/status", "/api/ping", "/api/draft", "/api/jobs/")  # polled GETs stay out of the log
CSP = ("default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self'; "
       "style-src-attr 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'")


class ApiError(Exception):
    CODES = {400: "bad_request", 403: "forbidden", 404: "not_found", 409: "busy", 413: "too_large"}

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status
        self.code = self.CODES.get(status, "internal")


def _typed(body: dict, key: str, kind, default=None):
    """body[key] if it has the right type; missing or null gives the default."""
    value = body.get(key)
    if value is None:
        return default
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ApiError(f"“{key}” is not valid")
    return value


def _ai(body: dict) -> tuple:
    """(provider, model, effort) asked for in a request."""
    provider = _typed(body, "provider", str) or None
    model = _typed(body, "provider_model", str) or None
    effort = _typed(body, "effort", str)
    if provider and provider not in providers.LABELS:
        raise ApiError(f"unknown AI: {provider}")
    for name, value in (("model", model), ("effort", effort)):
        if value and not re.fullmatch(config.MODEL_RE, value):
            raise ApiError(f"that {name} name is not valid")
    return provider, model, effort


def _tags(body: dict):
    return _typed(body, "tags", (str, list))


def _ids(values) -> list[int]:
    if not isinstance(values, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        raise ApiError("a list of numbers is expected")
    return values


def _run_options(settings: dict, given: dict) -> dict:
    """The saved run options overlaid with the request's."""
    opts = dict(settings["bulk"])
    for key, value in given.items():
        if key not in opts or value is None:
            continue
        if key == "tags" and isinstance(value, list):
            value = " ".join(str(t) for t in value)
        kind = type(opts[key])
        if kind is int and isinstance(value, float):
            value = int(value)
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise ApiError(f"“{key}” is not valid")
        opts[key] = value
    if opts.get("image_mode") not in ("auto", "always", "never"):
        raise ApiError("image_mode must be auto, always or never")
    return opts


def _job(run_id: str) -> pipeline.Job:
    job = pipeline.get_job(run_id)
    if not job:
        raise ApiError("that run is gone", 404)
    return job


def _background(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = f"AnkiScribe/{__version__}"
    timeout = 60  # a client that stops sending doesn't keep a thread forever

    def log_message(self, fmt, *args):  # quieter console
        if getattr(self, "command", "") == "GET" and getattr(self, "path", "").startswith(QUIET):
            return
        super().log_message(fmt, *args)

    # ---- plumbing

    def _origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _allowed_host(self) -> bool:
        return (self.headers.get("Host") or "").lower() in self._origins()

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"),
                   "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def _error(self, status: int, message: str, code: str, **extra) -> None:
        self._json({"error": message, "code": code, **extra}, status)

    def _read(self) -> bytes:
        """The whole request body, before anything is answered: closing with unread data
        would reset the connection and lose the answer."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError("bad Content-Length")
        if n < 0 or n > MAX_BODY:
            self.unread = min(max(n, 0), DRAIN)
            raise ApiError("request too large", 413)
        return self.rfile.read(n) if n else b""

    def _drain(self) -> None:
        """Drop a refused body after answering: closing with unread data would reset the
        connection before the client has the answer."""
        try:
            self.connection.settimeout(5)
            while self.unread > 0 and (chunk := self.rfile.read1(65536)):
                self.unread -= len(chunk)
        except OSError:
            pass

    def _body(self) -> dict:
        try:
            data = json.loads(self.payload or b"{}")
        except (ValueError, RecursionError):
            raise ApiError("body is not JSON")
        if not isinstance(data, dict):
            raise ApiError("body must be a JSON object")
        return data

    def _guard_post(self) -> None:
        if self.headers.get("X-AnkiScribe") != "1":
            raise ApiError("missing X-AnkiScribe header", 403)
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{host}" for host in self._origins()}:
            raise ApiError("cross-site request refused", 403)

    def _dispatch(self, method: str) -> None:
        if not self._allowed_host():
            self._send(403, b"bad host", "text/plain")
            return
        url = urlparse(self.path)
        self.unread = 0
        try:
            if method == "POST":
                self.payload = self._read()
                self._guard_post()
            if url.path.startswith("/api/"):
                if url.path != "/api/ping" and self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                    raise ApiError("cross-site request refused", 403)
                self._api(method, url.path, {k: v[0] for k, v in parse_qs(url.query).items()})
            elif method == "GET":
                self._static(url.path)
            else:
                raise ApiError("not found", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page went away
        except ApiError as e:
            self._error(e.status, str(e), e.code)
        except pipeline.RunError as e:
            self._error(e.status, str(e), e.code)
        except config.SettingsError as e:
            self._error(400, str(e), "bad_request")
        except drafts.Conflict as e:
            self._error(409, str(e), "conflict", draft=e.draft)
        except drafts.TooLarge as e:
            self._error(413, str(e), "too_large")
        except drafts.BadDraft as e:
            self._error(400, str(e), "bad_request")
        except AnkiError as e:
            self._error(502, str(e), "anki", detail=e.detail)
        except providers.ProviderError as e:
            self._error(502, str(e), "ai", kind=e.kind)
        except media.MediaError as e:
            self._error(502, str(e), "media")
        except Exception as e:
            traceback.print_exc()
            self._error(500, f"{type(e).__name__}: {e}", "internal")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")
        if self.unread:
            self._drain()

    def _static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        target = (WEB / path.lstrip("/")).resolve()
        if WEB.resolve() not in target.parents or not target.is_file():
            raise ApiError("not found", 404)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype, {"Cache-Control": "no-cache", "Content-Security-Policy": CSP})

    # ---- API

    def _api(self, method: str, path: str, q: dict) -> None:
        if method == "GET" and path == "/api/ping":  # no Anki, CLI or disk work
            return self._json({"app": "ankiscribe", "version": __version__})
        s = config.load()
        if m := re.fullmatch(r"/api/jobs/(\w+)(/.*)?", path):
            return self._run_api(method, s, _job(m.group(1)), m.group(2) or "", q)
        if method == "GET":
            self._get(s, path, q)
        else:
            self._post(s, path)

    def _get(self, s: dict, path: str, q: dict) -> None:
        if path == "/api/status":
            self._json(health.status(s, refresh=q.get("refresh") == "1"))
        elif path == "/api/settings":
            self._json(config.public(s))
        elif path == "/api/anki/decks":
            self._json(pipeline.anki_from(s).decks())
        elif path == "/api/anki/models":
            self._json(pipeline.anki_from(s).models())
        elif path == "/api/anki/recent":
            self._json(pipeline.recent_destination(s))
        elif path == "/api/anki/notetype":
            name = q.get("name") or ""
            anki = pipeline.anki_from(s)
            fields = anki.fields(name)
            samples = anki.samples(name, q.get("deck", ""))
            cfg = fieldroles.merged(fields, samples, s["note_types"].get(name))
            self._json({"name": name, "fields": fields, "config": cfg, "saved": name in s["note_types"],
                        "samples": [{k: v[:500] for k, v in x.items() if k != "_tags"} for x in samples[:2]],
                        "roles": fieldroles.ROLES})
        elif path == "/api/ai/catalog":
            entries = providers.catalog(s, refresh=q.get("refresh") == "1")
            self._json({"provider": s["provider"], "providers": health.annotate(entries, s)})
        elif path == "/api/tts/voices":
            engine = q.get("engine") or s["audio"].get("tts_engine")
            if engine == "edge":
                self._json([{"id": v["name"], "name": f"{v['name']} · {v['gender']}", "locale": v["locale"]}
                            for v in media.edge_voices()])
            elif engine in media.ENGINES:
                self._json(media.engine_voices(s["audio"].get(media.ENGINES[engine]["url_key"]) or ""))
            else:
                raise ApiError("unknown engine")
        elif m := re.fullmatch(r"/api/providers/(\w+)/models", path):
            self._json(providers.list_models(s, m.group(1)))
        elif path == "/api/voices":
            self._json(media.edge_voices())
        elif m := re.fullmatch(r"/api/media/([\w.]+)", path):
            p = media.path_of(m.group(1))
            if not p:
                raise ApiError("not found", 404)
            self._send(200, p.read_bytes(), mimetypes.guess_type(p.name)[0] or "application/octet-stream",
                       {"Cache-Control": "max-age=86400"})
        elif path == "/api/runs":
            self._json(pipeline.list_runs())
        elif path == "/api/draft":
            draft = drafts.load()
            if q.get("since") == str(draft["rev"]):
                self._json({"rev": draft["rev"], "changed": False})
            else:
                self._json({"changed": True, **draft})
        elif path == "/api/mined":
            model, auto = q.get("model") or "", q.get("auto") == "1"
            if not (model or auto):
                raise ApiError("pick a note type first")
            days = q.get("days") or "1"
            if not days.isdigit():
                raise ApiError("days must be a number")
            find = pipeline.mined_cards if auto else pipeline.mined_notes
            self._json(find(s, model, q.get("deck") or "", min(365, max(1, int(days)))))
        else:
            raise ApiError("not found", 404)

    def _post(self, s: dict, path: str) -> None:
        if path == "/api/settings":
            self._json(config.public(config.update(self._body())))
        elif path == "/api/chat":
            body = self._body()
            run_s = pipeline.with_provider(s, *_ai(body))
            self._json(chat.run(run_s, _typed(body, "messages", list, []), _typed(body, "context", dict, {})))
        elif path == "/api/tts/preview":
            body = self._body()
            engine = _typed(body, "engine", str) or None
            if engine and engine not in ("edge", *media.ENGINES):
                raise ApiError("unknown engine")
            speed = body.get("speed") or s["audio"].get("speed") or 1.0
            if not isinstance(speed, (int, float)):
                raise ApiError("speed must be a number")
            voice = body.get("voice")
            tmp = {**s, "audio": {**s["audio"], "speed": min(2.0, max(0.5, float(speed)))}}
            self._json(media.tts(tmp, str(body.get("text") or "今日はいい天気ですね。")[:300],
                                 _typed(body, "lang", str) or "ja", engine=engine,
                                 voice=voice if voice not in (None, "") else None))
        elif m := re.fullmatch(r"/api/providers/(\w+)/test", path):
            reply = providers.complete(s, 'Reply with exactly this JSON: {"ok": true}', provider=m.group(1),
                                       timeout=120)
            self._json({"reply": reply[:300]})
        elif path == "/api/jobs":
            body = self._body()
            text = (_typed(body, "text", str) or "").strip()
            given = _typed(body, "options", dict, {})
            opts = _run_options(s, given)
            if not text:
                raise ApiError("the editor is empty")
            if not opts.get("deck") or not opts.get("model"):
                raise ApiError("pick a deck and a note type first")
            run_settings = pipeline.with_provider(s, *_ai(given))
            self._json({"id": pipeline.start_job(run_settings, text, opts).id})
        elif path == "/api/mined":
            body = self._body()
            model = _typed(body, "model", str)
            ids = _ids(body.get("note_ids"))
            if not model or not 0 < len(ids) <= 200:
                raise ApiError("pick a note type and 1 to 200 cards")
            opts = _run_options(s, {"model": model, "deck": _typed(body, "deck", str) or None})
            run_settings = pipeline.with_provider(s, *_ai(body))
            self._json({"id": pipeline.start_job(run_settings, "", opts, kind="fill", fill_ids=ids).id})
        elif path == "/api/fill":
            body = self._body()
            model = _typed(body, "model", str)
            notes = _typed(body, "notes", list, [])
            if not model or not notes or not all(isinstance(n, dict) and isinstance(n.get("fields"), dict)
                                                 for n in notes):
                raise ApiError("model and notes are required")
            options = _typed(body, "options", dict, {})
            options = {k: v for k, v in _run_options(s, options).items() if k in options}
            results = pipeline.fill_existing(s, model, notes, options, _typed(body, "samples", list))
            fatal = next((r["fatal"] for r in results if r.get("fatal")), None)
            for r in results:
                r.pop("fatal", None)
            self._json({"results": results, "fatal": fatal})
        elif path == "/api/anki/browse":
            self._json({"ok": True, "count": self._browse(s, self._body())})
        elif m := re.fullmatch(r"/api/runs/(\w+)/delete", path):
            pipeline.delete_run(m.group(1))
            self._json({"ok": True})
        elif path == "/api/draft":
            body = self._body()
            source = _typed(body, "source", str) or ""
            if "append" in body:
                draft = drafts.append(body["append"], source)
            elif "base_rev" in body:
                draft = drafts.replace(body["base_rev"], body.get("text"), body.get("instructions"), source)
            else:
                raise ApiError("send “append”, or “base_rev” with “text”")
            self._json({"changed": True, **draft})
        else:
            raise ApiError("not found", 404)

    def _browse(self, s: dict, body: dict) -> int:
        """Open Anki's card browser on the given, added or duplicate notes."""
        if "note_ids" in body:
            ids = _ids(body["note_ids"])
        else:
            job = _job(str(body.get("job") or ""))
            if "idx" in body:
                note = job.note_view(_typed(body, "idx", int, -1))
                ids = [note["note_id"]] if note["note_id"] else []
                if not ids and note["duplicate"]:
                    ids = pipeline.duplicates_of(pipeline.anki_from(s), job.opts["model"], note["fields"])
            else:
                ids = [n["note_id"] for n in job.snapshot()["notes"] if n["status"] == "added" and n["note_id"]]
        if not ids:
            raise ApiError("there is nothing to show in Anki", 404)
        pipeline.anki_from(s).gui_browse("nid:" + ",".join(map(str, ids)))
        return len(ids)

    def _run_api(self, method: str, s: dict, job: pipeline.Job, sub: str, q: dict) -> None:
        if method == "GET" and sub == "":
            since = q.get("since") or ""
            return self._json(job.snapshot(int(since) if since.isdigit() else None))
        if method != "POST":
            raise ApiError("not found", 404)
        body = self._body()
        if sub == "/cancel":
            job.cancel()
            self._json({"ok": True})
        elif sub == "/retry":
            plan, stop = job.begin_retry(self._override(s, job, body))
            _background(job.finish_retry, plan, stop)
            self._json({"ok": True, "notes": len(plan["rewrite"]) + len(plan["redo"]), "parts": len(plan["parts"])})
        elif sub == "/options":
            job.set_destination(_typed(body, "deck", str), _tags(body),
                                _typed(body, "allow_duplicates", bool))
            self._json({"ok": True, "version": job.version})
        elif sub == "/add":
            edits = _typed(body, "edits", dict, {})
            if not all(k.isdigit() and isinstance(v, dict) and isinstance(v.get("fields") or {}, dict)
                       for k, v in edits.items()):
                raise ApiError("edits are not valid")
            chosen, stop = job.begin_add(_ids(body.get("indexes") or []), _typed(body, "deck", str),
                                         _tags(body), _typed(body, "allow_duplicates", bool))
            _background(job.finish_add, chosen, edits, stop)
            self._json({"ok": True, "count": len(chosen)})
        elif sub == "/undo":
            self._json({"ok": True, **chat.undo(job, _typed(body, "snapshots", list, []))})
        elif m := re.fullmatch(r"/notes/(\d+)(/regen|/image|/fill-existing)?", sub):
            self._note_api(s, job, int(m.group(1)), m.group(2) or "", body)
        else:
            raise ApiError("not found", 404)

    def _override(self, s: dict, job: pipeline.Job, body: dict) -> dict | None:
        """Settings with the AI picked in the page; None keeps the run's own."""
        provider, model, effort = _ai(body)
        if not (provider or model or effort is not None):
            return None
        ai = job.ai or {}
        if not provider:
            provider, model = ai.get("provider"), model or ai.get("model")
            effort = ai.get("effort") if effort is None else effort
        return pipeline.with_provider(s, provider, model, effort)

    def _note_api(self, s: dict, job: pipeline.Job, i: int, action: str, body: dict) -> None:
        job.note_view(i)  # 404 if there is no such note
        if action == "" and body.get("keep") is True:
            job.keep_stale(i)
            self._json({"note": job.note_view(i), "errors": [], "version": job.version})
        elif action == "":
            errors = job.update_note(i, _typed(body, "fields", dict), _tags(body),
                                     _typed(body, "include", bool), _typed(body, "term", str))
            self._json({"note": job.note_view(i), "errors": errors, "version": job.version})
        elif action == "/regen":
            what = _typed(body, "what", str) or "text"
            kept = job.typed(i) if what == "text" else []
            errors = job.regen(i, what, self._override(s, job, body))
            self._json({"note": job.note_view(i), "errors": errors, "kept": kept, "version": job.version})
        elif action == "/image":
            if body.get("clear"):
                job.clear_image(i)
            else:
                job.new_image(i, (_typed(body, "query", str) or "").strip())
            self._json(job.note_view(i))
        else:
            filled = job.fill_existing_note(i)
            self._json({"ok": True, "note": job.note_view(i), "filled": filled})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def serve(port: int = 8977) -> ThreadingHTTPServer:
    return Server(("127.0.0.1", port), Handler)
