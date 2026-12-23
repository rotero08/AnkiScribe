"""Audio and images for notes.

Word audio: the Yomitan local audio server (real recordings, e.g. NHK) when it
knows the word, otherwise text-to-speech. Sentence audio: text-to-speech.
Images: a free image search (Openverse, then Wikimedia Commons) or Gemini.
Everything is written to a cache folder and only copied into Anki on "Add".
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .anki import is_local

CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ankiscribe" / "media"
UA = {"User-Agent": "AnkiScribe/0.2 (personal flashcard tool)"}
SAFE_NAME = re.compile(r"^ankiscribe_[0-9a-f]{16}\.(mp3|ogg|wav|aac|m4a|opus|jpg|jpeg|png|webp|gif)$")
MAX_DOWNLOAD = 10 * 1024 * 1024
AUDIO_TYPES = ("mp3", "ogg", "opus", "wav", "aac", "m4a")
IMAGE_TYPES = ("jpg", "png", "gif", "webp")


class MediaError(RuntimeError):
    pass


class EngineDown(MediaError):
    """Nothing is listening where the speech engine should be."""


def _save(data: bytes, ext: str) -> str:
    CACHE.mkdir(parents=True, exist_ok=True)
    name = f"ankiscribe_{hashlib.sha1(data).hexdigest()[:16]}.{ext.lower().lstrip('.')}"
    path = CACHE / name
    try:
        if path.stat().st_size == len(data):
            return name  # (a cut-off file has another size and is written again)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=CACHE, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return name


def _kind(data: bytes) -> str | None:
    """The file type by its first bytes: a server's names and content types are not trusted."""
    head = data[:12]
    if head.startswith(b"ID3"):
        return "mp3"
    if len(head) > 1 and head[0] == 0xFF:
        if head[1] & 0xF6 == 0xF0:
            return "aac"
        if head[1] & 0xE0 == 0xE0 and head[1] & 0x06:
            return "mp3"
    if head.startswith(b"OggS"):
        return "opus" if b"OpusHead" in data[:64] else "ogg"
    if head.startswith(b"RIFF"):
        return {b"WAVE": "wav", b"WEBP": "webp"}.get(head[8:12])
    if head[4:8] == b"ftyp":
        return None if head[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1", b"msf1") else "m4a"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    return None


def _save_as(data: bytes, kinds: tuple) -> str:
    kind = _kind(data)
    if kind not in kinds:
        raise MediaError("the file is not a supported " + ("sound" if kinds == AUDIO_TYPES else "picture"))
    return _save(data, kind)


def path_of(name: str) -> Path | None:
    if not SAFE_NAME.match(name or ""):
        return None
    p = CACHE / name
    return p if p.exists() else None


def b64_of(name: str) -> str:
    p = path_of(name)
    if not p:
        raise MediaError(f"media file {name} is gone from the cache")
    return base64.b64encode(p.read_bytes()).decode()


def _scheme(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        return ""


class _HttpOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _scheme(newurl) not in ("http", "https"):
            raise MediaError("redirected to an address that is not http(s)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(req: urllib.request.Request, timeout: float):
    # the audio server and speech engine on this computer never go through an http_proxy
    local = [urllib.request.ProxyHandler({})] if is_local(req.full_url) else []
    return urllib.request.build_opener(_HttpOnly(), *local).open(req, timeout=timeout)


def _get(url: str, timeout: float = 20, headers: dict | None = None) -> tuple[bytes, str]:
    """Download over http(s) only, at most 10 MB."""
    if _scheme(url) not in ("http", "https"):
        raise MediaError(f"not a web address: {url[:80]}")
    try:
        req = urllib.request.Request(url, headers={**UA, **(headers or {})})
        with _open(req, timeout) as r:
            data = r.read(MAX_DOWNLOAD + 1)
            length = r.headers.get("content-length", "")
            content_type = r.headers.get("content-type", "")
    except urllib.error.URLError as e:
        raise MediaError(str(e.reason))
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise MediaError(f"{type(e).__name__}: {e}")
    if len(data) > MAX_DOWNLOAD:
        raise MediaError("the file is larger than 10 MB")
    if length.isdigit() and len(data) < int(length):
        raise MediaError("the download was cut off")
    return data, content_type


# ---------------------------------------------------------------- audio

def local_sources(settings: dict, term: str, reading: str = "") -> list[dict]:
    """What the Yomitan local audio server knows about a word."""
    base = settings["audio"].get("local_url", "").rstrip("/")
    if not base or not term:
        return []
    q = {"term": term}
    if reading:
        q["reading"] = reading
    try:
        raw, _ = _get(f"{base}/?{urllib.parse.urlencode(q)}", timeout=5)
        return [s for s in json.loads(raw).get("audioSources") or [] if isinstance(s, dict)]
    except (MediaError, ValueError, AttributeError, TypeError):
        return []


def local_word_audio(settings: dict, term: str, reading: str = "") -> dict | None:
    """Ask the Yomitan local audio server for a recording of a word."""
    sources = local_sources(settings, term, reading)
    base = settings["audio"].get("local_url", "").rstrip("/")
    for src in sources[:3]:
        url = str(src.get("url") or "")
        if not url:
            continue
        try:
            data, _ = _get(urllib.parse.urljoin(base + "/", url), timeout=10)
            file = _save_as(data, AUDIO_TYPES)
        except (MediaError, ValueError):
            continue
        return {"file": file, "source": str(src.get("name") or "local audio"), "pitch": _pitch_from(sources)}
    return None


def local_pitch(settings: dict, term: str, reading: str = "") -> int | None:
    return _pitch_from(local_sources(settings, term, reading))


def _pitch_from(sources: list[dict]) -> int | None:
    """The pitch downstep, from names like "NHK16 ネ＼コ [1]", else from NHK file names."""
    for src in sources:
        m = re.search(r"\[(\d{1,2})", str(src.get("name") or ""))
        if m:
            return int(m.group(1))
    for src in sources:
        # ..._ヘーテー_0_へいてい_平定.mp3 — the digit is the downstep.
        label = f"{src.get('name', '')} {urllib.parse.unquote(str(src.get('url') or ''))}"
        m = re.search(r"nhk[^/]*?_(\d{1,2})_[^_/]+_[^_/]+\.\w+", label, re.I)
        if m:
            return int(m.group(1))
    return None


ENGINES = {
    # VOICEVOX-compatible engines: same HTTP API, different voices and port
    "aivis": {"label": "AivisSpeech", "url_key": "aivis_url", "speaker_key": "aivis_speaker"},
    "voicevox": {"label": "VOICEVOX", "url_key": "voicevox_url", "speaker_key": "voicevox_speaker"},
}
FALLBACK_VOICE = "en-US-AvaMultilingualNeural"  # for languages with no voice of their own
LAST_ENGINE_ERROR: dict = {}  # engine -> (reason, nothing was listening), cleared on success


def normalise_lang(lang: str) -> str:
    """"ja-JP" or "jp" -> "ja" (empty means Japanese)."""
    code = re.split(r"[-_]", str(lang or "").strip().lower())[0]
    return "ja" if code in ("", "jp") else code


def tts(settings: dict, text: str, lang: str = "ja", engine: str | None = None, voice=None) -> dict:
    """Speak text. Japanese goes to the chosen engine; if it isn't running, Microsoft voices take over."""
    text = (text or "").strip()
    if not text:
        raise MediaError("nothing to speak")
    a = settings["audio"]
    engine = engine or a.get("tts_engine") or "edge"
    lang = normalise_lang(lang)
    speed = float(a.get("speed") or 1.0)
    edge_voice = voice if engine == "edge" else None
    note = ""
    if engine in ENGINES and lang == "ja":
        e = ENGINES[engine]
        try:
            base = a.get(e["url_key"]) or ""
            wav, speaker = _vv_synth(base, voice if voice is not None else a.get(e["speaker_key"]), text, speed)
            data, _ = _compress(wav)
            res = {"file": _save_as(data, AUDIO_TYPES), "source": f"{e['label']} · {_vv_name(base, speaker)}",
                   "fallback": False}
            LAST_ENGINE_ERROR.pop(engine, None)
            return res
        except MediaError as err:
            down = isinstance(err, EngineDown)
            note = f"{e['label']} isn't running" if down else f"{e['label']} failed: {err}"
            LAST_ENGINE_ERROR[engine] = (note, down)  # the readiness panel shows it
            if voice is not None:
                raise
    v = edge_voice or a.get("voices", {}).get(lang) or FALLBACK_VOICE
    try:
        data = _edge(text, v, speed)
    except MediaError as err:
        LAST_ENGINE_ERROR["edge"] = (str(err), False)
        raise
    LAST_ENGINE_ERROR.pop("edge", None)
    return {"file": _save(data, "mp3"), "source": v + (f" ({note})" if note else ""), "fallback": bool(note)}


def _edge(text: str, voice: str, speed: float = 1.0) -> bytes:
    try:
        import edge_tts
    except ImportError:
        raise MediaError("edge-tts is not installed (run: pip install edge-tts)")
    rate = f"{round((speed - 1) * 100):+d}%"

    async def run() -> bytes:
        buf = bytearray()
        async for chunk in edge_tts.Communicate(text, voice, rate=rate).stream():
            if chunk["type"] == "audio":
                buf += chunk["data"]
        return bytes(buf)

    try:
        data = asyncio.run(run())
    except Exception as e:  # edge-tts raises several of its own types
        raise MediaError(f"edge-tts failed: {e}")
    if not data:
        raise MediaError("edge-tts returned no audio")
    return data


def _engine(base: str, path: str, data: bytes | None = None, method: str = "GET", timeout: float = 60) -> bytes:
    url = base.rstrip("/") + path
    if _scheme(url) not in ("http", "https"):
        raise MediaError(f"not a web address: {base}")
    try:
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"content-type": "application/json"} if data else {})
        with _open(req, timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            body = str(json.loads(body)["detail"])  # engines explain themselves in {"detail": ...}
        except (ValueError, KeyError, TypeError):
            pass
        raise MediaError(f"engine error {e.code}: {body[:200]}")
    except urllib.error.URLError as e:
        down = isinstance(e.reason, ConnectionRefusedError)
        raise (EngineDown if down else MediaError)(f"not reachable at {base}: {e.reason}")
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise MediaError(f"no answer from {base}: {type(e).__name__}: {e}")


_speaker_cache: dict = {}


def engine_voices(base: str) -> list[dict]:
    """[{id, name}] for every style of every speaker of a VOICEVOX-compatible engine."""
    raw = _engine(base, "/speakers", timeout=180)  # long enough for an on-demand engine to boot
    try:
        out = [{"id": st["id"], "name": f"{sp['name']} · {st['name']}"}
               for sp in json.loads(raw) for st in sp.get("styles", [])]
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise MediaError(f"unexpected voice list from {base}: {e}")
    _speaker_cache[base] = {v["id"]: v["name"] for v in out}
    return out


def _vv_name(base, speaker) -> str:
    try:
        names = _speaker_cache.get(base) or {v["id"]: v["name"] for v in engine_voices(base)}
        return names.get(int(speaker), str(speaker))
    except (MediaError, TypeError, ValueError):
        return str(speaker)


def _vv_synth(base: str, speaker, text: str, speed: float) -> tuple[bytes, int]:
    if not base:
        raise MediaError("no engine address set")
    if speaker in (None, "", 0, "0"):
        voices = engine_voices(base)
        if not voices:
            raise MediaError("the engine has no voices installed")
        speaker = voices[0]["id"]
    try:
        speaker = int(speaker)
    except (TypeError, ValueError):
        raise MediaError(f"unknown voice {speaker!r}")
    q = urllib.parse.urlencode({"text": text, "speaker": speaker})
    raw = _engine(base, f"/audio_query?{q}", method="POST", timeout=120)
    try:
        query = json.loads(raw)
        query["speedScale"] = speed
    except (ValueError, TypeError) as e:
        raise MediaError(f"unexpected reply from {base}: {e}")
    wav = _engine(base, f"/synthesis?speaker={speaker}", data=json.dumps(query).encode(), method="POST", timeout=120)
    return wav, speaker


def _compress(wav: bytes) -> tuple[bytes, str]:
    """WAV -> MP3 with ffmpeg when it's installed (Anki media stays small)."""
    if not shutil.which("ffmpeg"):
        return wav, "wav"
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-codec:a", "libmp3lame", "-q:a", "4", "-f", "mp3", "pipe:1"],
            input=wav, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return wav, "wav"
    return (out.stdout, "mp3") if out.returncode == 0 and out.stdout else (wav, "wav")


_voice_cache: list | None = None


def edge_voices() -> list[dict]:
    global _voice_cache
    if _voice_cache is None:
        try:
            import edge_tts
            _voice_cache = asyncio.run(edge_tts.list_voices())
        except Exception:
            return []
    return [{"name": v["ShortName"], "locale": v["Locale"], "gender": v.get("Gender", "")} for v in _voice_cache]


# ---------------------------------------------------------------- images

def image_candidates(query: str, limit: int = 8) -> list[dict]:
    """Free-licence pictures for a search query, best first."""
    out: list[dict] = []
    q = urllib.parse.quote(query)
    try:
        raw, _ = _get(f"https://api.openverse.org/v1/images/?q={q}&page_size={limit}&mature=false", timeout=15)
        for r in json.loads(raw).get("results", []):
            if r.get("thumbnail"):
                out.append({"url": r["thumbnail"], "title": r.get("title") or "", "credit": f"Openverse · {r.get('license', '')}"})
    except (MediaError, ValueError, AttributeError, TypeError):
        pass
    if len(out) < 3:
        try:
            raw, _ = _get(
                "https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search"
                f"&gsrsearch={q}%20filetype:bitmap&gsrnamespace=6&gsrlimit={limit}"
                "&prop=imageinfo&iiprop=url|mime&iiurlwidth=640",
                timeout=15,
            )
            pages = json.loads(raw).get("query", {}).get("pages", {})
            for p in sorted(pages.values(), key=lambda p: p.get("index", 0)):
                info = (p.get("imageinfo") or [{}])[0]
                if info.get("thumburl"):
                    out.append({"url": info["thumburl"], "title": p.get("title", ""), "credit": "Wikimedia Commons"})
        except (MediaError, ValueError, AttributeError, TypeError):
            pass
    return out


def fetch_image(url: str) -> str:
    try:
        data, _ = _get(url, timeout=20)
    except MediaError as e:
        raise MediaError(f"could not download image: {e}")
    return _save_as(data, IMAGE_TYPES)


def search_image(query: str, skip: int = 0) -> dict:
    # A very specific query ("rime ice trees Zao") often finds nothing; drop words from the end.
    words = query.split()
    tries = [" ".join(words[:n]) for n in range(len(words), 0, -1)][:3]
    for q in tries:
        cands = image_candidates(q)
        start = skip % len(cands) if cands else 0  # "Other" goes round the results
        for c in cands[start:] + cands[:start]:
            try:
                return {"file": fetch_image(c["url"]), "source": c["credit"], "query": q}
            except MediaError:
                continue
    raise MediaError(f"no image found for “{query}”")


def gemini_image(settings: dict, prompt: str) -> dict:
    key = settings["providers"]["gemini_api"].get("api_key")
    if not key:
        raise MediaError("Gemini image generation needs a Gemini API key (Settings)")
    model = settings["images"].get("gemini_model") or "gemini-3.1-flash-lite-image"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", model):
        raise MediaError("that Gemini image model name is not valid (Settings)")
    body = {
        "contents": [{"parts": [{"text": f"A clear, simple illustration for a flashcard: {prompt}. No text in the image."}]}],
        "generationConfig": {"responseModalities": ["IMAGE"]},
    }
    try:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json", "x-goog-api-key": key},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise MediaError(f"Gemini image: HTTP {e.code} {e.read().decode(errors='replace')[:300]}")
    except urllib.error.URLError as e:
        raise MediaError(f"Gemini image: {e.reason}")
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise MediaError(f"Gemini image: {type(e).__name__}: {e}")
    reason = ""
    try:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or ""
        for candidate in data.get("candidates") or []:
            reason = reason or candidate.get("finishReason") or ""
            for part in (candidate.get("content") or {}).get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data")
                if inline:
                    return {"file": _save_as(base64.b64decode(inline["data"]), IMAGE_TYPES), "source": model,
                            "query": prompt}
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise MediaError(f"Gemini image: unexpected reply ({e})")
    raise MediaError("Gemini returned no image" + (f" ({reason})" if reason and reason != "STOP" else ""))


def make_image(settings: dict, query: str, prompt: str = "", skip: int = 0) -> dict:
    if settings["images"].get("source") == "gemini":
        return gemini_image(settings, prompt or query)
    return search_image(query, skip)
