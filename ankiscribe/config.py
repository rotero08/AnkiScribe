"""Settings stored as JSON in ~/.config/ankiscribe/settings.json (mode 600)."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .fieldroles import ROLES

CONFIG_DIR = Path(os.environ.get("ANKISCRIBE_HOME", Path.home() / ".config" / "ankiscribe"))
SETTINGS_FILE = CONFIG_DIR / "settings.json"

DEFAULTS: dict = {
    "provider": "claude_cli",
    "providers": {
        "claude_cli": {"bin": "claude", "model": "sonnet"},
        "agy": {"bin": "agy", "model": "gemini-3.8-flash-medium"},
        "opencode": {"bin": "opencode", "model": ""},
        "anthropic_api": {"api_key": "", "model": "claude-sonnet-5-5"},
        "gemini_api": {"api_key": "", "model": "gemini-flash-latest"},
    },
    "anki": {"url": "http://127.0.0.1:8765", "api_key": ""},
    "audio": {
        # word audio: try the Yomitan local audio server first, then TTS
        "word_source": "local_then_tts",  # local_then_tts | tts | local
        "local_url": "http://127.0.0.1:5050",
        # sentence audio (and word audio when no recording exists):
        # aivis = AivisSpeech (most natural Japanese, runs locally), voicevox, or edge (Microsoft, online)
        "tts_engine": "aivis",
        "aivis_url": "http://127.0.0.1:10101",
        "aivis_speaker": 0,  # style id; 0 = the engine's first voice
        "speed": 1.0,
        "voices": {
            "ja": "ja-JP-NanamiNeural",
            "en": "en-US-AriaNeural",
            "es": "es-ES-ElviraNeural",
            "de": "de-DE-KatjaNeural",
            "fr": "fr-FR-DeniseNeural",
            "zh": "zh-CN-XiaoxiaoNeural",
            "ko": "ko-KR-SunHiNeural",
            "pt": "pt-BR-FranciscaNeural",
            "it": "it-IT-ElsaNeural",
            "ru": "ru-RU-SvetlanaNeural",
            "nl": "nl-NL-ColetteNeural",
            "pl": "pl-PL-ZofiaNeural",
            "tr": "tr-TR-EmelNeural",
            "vi": "vi-VN-HoaiMyNeural",
            "th": "th-TH-PremwadeeNeural",
            "id": "id-ID-GadisNeural",
            "ar": "ar-SA-ZariyahNeural",
            "hi": "hi-IN-SwaraNeural",
            "sv": "sv-SE-SofieNeural",
        },
        "voicevox_url": "http://127.0.0.1:50021",
        "voicevox_speaker": 2,
    },
    "chat": {"history": 12},
    "images": {
        "source": "search",  # search | gemini
        "gemini_model": "gemini-3.1-flash-lite-image",
        "max_width": 640,
    },
    "bulk": {
        "deck": "",
        "model": "",
        "instructions": "",
        "image_mode": "auto",  # auto | always | never
        "word_audio": True,
        "sentence_audio": True,
        "tags": "ankiscribe",
        "allow_duplicates": False,
        "review_before_add": True,
        "batch_size": 8,
        "concurrency": 3,
    },
    # per note type: {"fields": {name: {role, prompt, value}}, "instructions": str}
    "note_types": {},
}

SECRET_KEYS = {("providers", "anthropic_api", "api_key"), ("providers", "gemini_api", "api_key"), ("anki", "api_key")}
MASK = "••••••••"
MODEL_RE = r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]*"
NAME_RE = r"[A-Za-z0-9._-]+"  # names that go into a URL path
_NOTE_TYPE_KEYS = ("term_field", "reading_field", "sentence_field", "instructions")

log = logging.getLogger("ankiscribe")
_lock = threading.RLock()


class SettingsError(ValueError):
    """A setting that can't be saved; the message names it."""


# ---------------------------------------------------------------- types

def _text(value, key):
    if not isinstance(value, str):
        raise SettingsError(f"{key} must be text")
    return value


def _flag(value, key):
    if not isinstance(value, bool):
        raise SettingsError(f"{key} must be true or false")
    return value


def _number(low: float, high: float, whole: bool = False):
    def coerce(value, key):
        try:
            if isinstance(value, bool):
                raise ValueError
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
        except (TypeError, ValueError):
            raise SettingsError(f"{key} must be a number")
        number = min(high, max(low, number))
        return int(round(number)) if whole else number
    return coerce


def _speaker(value, key):
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    raise SettingsError(f"{key} must be a voice number")


def _voices(value, key):
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise SettingsError(f"{key} must map languages to voice names")
    return value


def _matches(pattern: str):
    def check(value, key):
        if value and not re.fullmatch(pattern, value):
            raise SettingsError(f"{key}: “{value[:60]}” is not a valid name")
    return check


def _web_url(value, key):
    if not value:
        return
    try:
        url = urlsplit(value)
        ok = url.scheme in ("http", "https") and bool(url.netloc)
    except ValueError:
        ok = False
    if not ok:
        raise SettingsError(f"{key} must be an http:// or https:// address")


def _one_of(*values):
    def check(value, key):
        if value not in values:
            raise SettingsError(f"{key} must be one of: {', '.join(values)}")
    return check


def _note_types(value, key):
    """{name: None (forget it) or the fields' setup}."""
    if not isinstance(value, dict):
        raise SettingsError(f"{key} must be an object")
    out = {}
    for name, cfg in value.items():
        where = f"{key}.{name}"
        if cfg is None:
            out[name] = None
            continue
        if not isinstance(cfg, dict) or not isinstance(cfg.get("fields", {}), dict):
            raise SettingsError(f"{where} must be an object with fields")
        fields = {}
        for field, setup in cfg.get("fields", {}).items():
            if not isinstance(setup, dict):
                raise SettingsError(f"{where}.fields.{field} must be an object")
            fields[field] = {k: _text(setup[k], f"{where}.fields.{field}.{k}")
                             for k in ("role", "prompt", "value") if k in setup}
            if fields[field].get("role", "text") not in ROLES:
                raise SettingsError(f"{where}.fields.{field}.role must be one of: {', '.join(ROLES)}")
        out[name] = {k: _text(cfg[k], f"{where}.{k}") for k in _NOTE_TYPE_KEYS if k in cfg}
        out[name]["fields"] = fields
    return out


def _schema() -> dict:
    """Every setting the page may change: (type check, format check)."""
    model = (_text, _matches(MODEL_RE))
    providers = {}
    for name, cfg in DEFAULTS["providers"].items():
        providers[name] = {"model": model, "effort": model}
        if "api_key" in cfg:
            providers[name]["api_key"] = (_text, None)
    providers["gemini_api"]["model"] = (_text, _matches(NAME_RE))
    url, text, flag = (_text, _web_url), (_text, None), (_flag, None)
    return {
        "provider": (_text, _one_of(*DEFAULTS["providers"])),
        "providers": providers,
        "anki": {"url": url, "api_key": text},
        "audio": {
            "word_source": (_text, _one_of("local_then_tts", "tts", "local")),
            "local_url": url,
            "tts_engine": (_text, _one_of("aivis", "voicevox", "edge")),
            "aivis_url": url,
            "aivis_speaker": (_speaker, None),
            "speed": (_number(0.5, 2), None),
            "voices": (_voices, None),
            "voicevox_url": url,
            "voicevox_speaker": (_speaker, None),
        },
        "chat": {"history": (_number(1, 40, whole=True), None)},
        "images": {
            "source": (_text, _one_of("search", "gemini")),
            "gemini_model": (_text, _matches(NAME_RE)),
            "max_width": (_number(100, 2000, whole=True), None),
        },
        "bulk": {
            "deck": text, "model": text, "instructions": text,
            "image_mode": (_text, _one_of("auto", "always", "never")),
            "word_audio": flag, "sentence_audio": flag, "tags": text,
            "allow_duplicates": flag, "review_before_add": flag,
            "batch_size": (_number(1, 30, whole=True), None),
            "concurrency": (_number(1, 8, whole=True), None),
        },
        "note_types": (_note_types, None),
    }


SCHEMA = _schema()


def _validate(patch, schema: dict, current, prefix: str = "") -> dict:
    if not isinstance(patch, dict):
        raise SettingsError(f"{prefix.rstrip('.') or 'settings'} must be an object")
    out = {}
    for k, value in patch.items():
        rule = schema.get(k)
        if rule is None:
            continue  # unknown keys (and the CLIs' "bin") are ignored
        key = prefix + k
        stored = current.get(k) if isinstance(current, dict) else None
        if isinstance(rule, dict):
            out[k] = _validate(value, rule, stored, key + ".")
            continue
        if k != "note_types" and value == stored and type(value) is type(stored):
            out[k] = value  # sent back unchanged
            continue
        coerce, check = rule
        value = coerce(value, key)
        if check:
            check(value, key)
        out[k] = value
    return out


def _clean(data: dict, schema: dict = SCHEMA) -> dict:
    """Saved values of the wrong type are ignored (defaults apply); unknown keys are kept."""
    out = {}
    for k, value in data.items():
        rule = schema.get(k)
        if rule is None:
            out[k] = value
        elif k == "note_types":
            out[k] = _clean_note_types(value)
        elif isinstance(rule, dict):
            if isinstance(value, dict):
                out[k] = _clean(value, rule)
        else:
            try:
                out[k] = rule[0](value, k)
            except SettingsError as e:
                log.warning("ignoring a setting in %s: %s", SETTINGS_FILE, e)
    return out


def _clean_note_types(value) -> dict:
    out = {}
    for name, cfg in (value.items() if isinstance(value, dict) else ()):
        if not isinstance(cfg, dict):
            continue
        cfg = dict(cfg)
        fields = cfg.get("fields", {})
        cfg["fields"] = {
            f: {k: v for k, v in setup.items() if k not in ("role", "prompt", "value") or isinstance(v, str)}
            for f, setup in (fields.items() if isinstance(fields, dict) else ()) if isinstance(setup, dict)
        }
        for k in _NOTE_TYPE_KEYS:
            if k in cfg and not isinstance(cfg[k], str):
                del cfg[k]
        out[name] = cfg
    return out


# ---------------------------------------------------------------- reading and writing

def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _set_aside(reason) -> None:
    """Keep a broken settings file instead of overwriting it with defaults."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = SETTINGS_FILE.with_name(f"{SETTINGS_FILE.name}.corrupt-{stamp}")
    n = 1
    while target.exists():
        target = SETTINGS_FILE.with_name(f"{SETTINGS_FILE.name}.corrupt-{stamp}-{n}")
        n += 1
    try:
        os.replace(SETTINGS_FILE, target)
        log.warning("%s is not valid (%s): kept as %s", SETTINGS_FILE, reason, target.name)
    except OSError as e:
        log.warning("%s is not valid (%s) and could not be renamed: %s", SETTINGS_FILE, reason, e)


def _read() -> dict:
    try:
        raw = SETTINGS_FILE.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as e:
        log.warning("can't read %s: %s", SETTINGS_FILE, e)
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        _set_aside(e)
        return {}
    return data


def load() -> dict:
    with _lock:
        return _merge(DEFAULTS, _clean(_read()))


def _diff(full: dict, base: dict) -> dict:
    """Only what differs from the defaults is written, so new defaults reach old installs."""
    out = {}
    for k, v in full.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict) and k != "note_types":
            sub = _diff(v, base[k])
            if sub:
                out[k] = sub
        elif k not in base or base[k] != v:
            out[k] = v
    return out


def save(settings: dict) -> None:
    settings = _diff(settings, DEFAULTS)
    with _lock:
        try:
            SETTINGS_FILE.read_bytes()
        except FileNotFoundError:
            pass
        except OSError as e:
            raise SettingsError(f"{SETTINGS_FILE} can't be read, so it was not overwritten: {e}")
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=SETTINGS_FILE.parent, prefix=".settings-", suffix=".tmp")  # 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
            os.replace(tmp, SETTINGS_FILE)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _get(d: dict, path: tuple):
    for p in path:
        d = d.get(p, {}) if isinstance(d, dict) else {}
    return d


def _set(d: dict, path: tuple, value) -> None:
    for p in path[:-1]:
        d = d.setdefault(p, {})
    d[path[-1]] = value


def public(settings: dict) -> dict:
    """Settings safe to send to the browser: secrets replaced by a mask."""
    out = copy.deepcopy(settings)
    for path in SECRET_KEYS:
        if _get(out, path):
            _set(out, path, MASK)
    return out


def _address(url: str) -> str:
    return (url or DEFAULTS["anki"]["url"]).rstrip("/")


def update(patch: dict) -> dict:
    """Check and merge a patch from the browser; a masked secret keeps the stored value."""
    with _lock:
        current = load()
        patch = _validate(patch, SCHEMA, current)
        note_types = patch.pop("note_types", {})
        merged = _merge(current, patch)
        for path in SECRET_KEYS:
            if _get(merged, path) == MASK:
                _set(merged, path, _get(current, path))
        # a new AnkiConnect address must not receive the key saved for the old one
        anki = patch.get("anki", {})
        if "url" in anki and _address(anki["url"]) != _address(current["anki"]["url"]) \
                and anki.get("api_key", MASK) == MASK:
            merged["anki"]["api_key"] = ""
        # note_types entries are replaced whole, not merged, so deleted fields go away
        for name, cfg in note_types.items():
            if cfg is None:
                merged["note_types"].pop(name, None)
            else:
                merged["note_types"][name] = cfg
        save(merged)
        return merged
