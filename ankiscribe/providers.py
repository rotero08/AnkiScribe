"""AI back ends: the CLIs you are already signed in to, or plain API keys.

Every provider takes one prompt and returns the reply text. The CLIs run in an
empty private directory with tools switched off, so they only answer.
"""

from __future__ import annotations

import atexit
import concurrent.futures.thread  # noqa: F401  (its exit hook must be registered before ours)
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from . import config

NO_TOOLS = (
    "You are running as a text-only backend. Do not use any tools, do not read or "
    "write files, do not run commands. Answer directly with the requested JSON only.\n\n"
)

LABELS = {
    "claude_cli": "Claude (claude CLI)",
    "agy": "Gemini (Antigravity CLI)",
    "opencode": "OpenCode (opencode CLI)",
    "anthropic_api": "Claude API key",
    "gemini_api": "Gemini API key",
}
NAMES = {"claude_cli": "Claude CLI", "agy": "Antigravity CLI", "opencode": "OpenCode",
         "anthropic_api": "Claude API", "gemini_api": "Gemini API"}
FIXES = {
    "claude_cli": "run `claude auth login`", "agy": "run `agy login`", "opencode": "run `opencode auth login`",
    "anthropic_api": "check the Claude API key in Settings", "gemini_api": "check the Gemini API key in Settings",
}
INSTALL = {"claude_cli": "install Claude Code, then run `claude auth login`",
           "agy": "install the Antigravity CLI, then run `agy login`",
           "opencode": "install OpenCode, then run `opencode auth login`"}

# argv entries are capped at 128 KiB on Linux; the agy prompt goes there.
ARG_LIMIT = 120_000
POSIX = os.name == "posix"

# the CLIs answer only: agy may not run, read, write or fetch anything
AGY_SETTINGS = json.dumps({"permissions": {"deny": [
    "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "unsandboxed(*)", "mcp(*)",
]}})
OPENCODE_ENV = {
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    "OPENCODE_CONFIG_CONTENT": json.dumps({"agent": {"ankiscribe": {
        "mode": "primary", "tools": {"*": False}, "permission": {"*": "deny"}}}}),
}


class ProviderError(RuntimeError):
    def __init__(self, message: str, kind: str = "other"):
        super().__init__(message)
        # not_installed, signed_out, usage_limit, rate_limit, truncated, refused,
        # timeout, too_long, cancelled, parse, other
        self.kind = kind


# ---------------------------------------------------------------- errors

_KINDS = (
    ("signed_out", r"/login\b|not (logged|signed) ?in|invalid api key|api key not valid|authentication"
                   r"|\b401\b|unauthorized|token (has )?expired"),
    ("too_long", r"prompt is too long|too many (input )?tokens|context (length|window)|request too large"
                 r"|argument list too long"),
    ("rate_limit", r"per.?minute|requests per|tokens per"),
    ("usage_limit", r"usage limit|(?<!rate )(?<!rate-)limit reached|quota|credit balance"),
    ("rate_limit", r"rate.?limit|\b429\b|\b529\b|overloaded|resource.?exhausted|too many requests"),
)


def classify(text: str) -> str:
    for kind, pattern in _KINDS:
        if re.search(pattern, text or "", re.I):
            return kind
    return "other"


def _fail(detail: str, kind: str | None = None) -> ProviderError:
    return ProviderError(detail, kind or classify(detail))


def _local_times(text: str) -> str:
    """"…limit reached|1759872000" -> "…limit reached (resets Tue 14:00)"."""
    return re.sub(r"\s*\|\s*(\d{10})(?!\d)",
                  lambda m: time.strftime(" (resets %a %H:%M)", time.localtime(int(m.group(1)))), text)


# "…usage limit reached (resets Tue 14:00)": the CLI's words for what we say ourselves
_LIMIT_AGAIN = re.compile(r"[\w\s'’-]{0,40}?(?:usage |5-hour |weekly )?limit reached\b(.*)", re.I | re.S)


def _usage_limit(who: str, detail: str) -> str:
    """Said once, with when it resets."""
    again = _LIMIT_AGAIN.fullmatch(detail.strip())
    rest = again[1].strip(" .·∙|-:") if again else detail
    when = re.fullmatch(r"\(?(resets?\b[^()]*)\)?", rest, re.I)
    if when:
        return f"{who} has reached its usage limit ({when[1].strip()})."
    return f"{who} has reached its usage limit. {rest}".rstrip()


def explain(name: str, error: ProviderError) -> ProviderError:
    """The same error in words that say what to do."""
    detail, kind = _local_times(str(error)), error.kind
    who = NAMES.get(name, name)
    if kind == "signed_out":
        message = (f"The {who} key was rejected: {FIXES[name]}" if name.endswith("_api")
                   else f"{who} isn't signed in: {FIXES[name]}")
    elif kind == "not_installed":
        message = f"{who} is not installed or not on PATH: {INSTALL.get(name, 'see Settings')}"
    elif kind == "usage_limit":
        message = _usage_limit(who, detail)
    elif kind == "rate_limit":
        message = f"{who} is rate limited, try again in a minute. {detail}"
    elif kind == "cancelled":
        message = "Stopped."
    elif detail.startswith(who):
        message = detail
    else:
        message = f"{who}: {detail}"
    return ProviderError(message, kind)


# ---------------------------------------------------------------- running a CLI

_DROP_ENV = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT"} | {
    f"CLAUDE_CODE_{x}" for x in ("ENTRYPOINT", "SESSION_ID", "SESSION_ATTENDED", "CHILD_SESSION", "CHILD_NOTES_DIR",
                                 "MESSAGING_SOCKET", "MESSAGING_TOKEN", "EXECPATH", "SSE_PORT")}


def _clean_env() -> dict:
    """Ours, minus what marks a Claude Code session (sign-in variables stay)."""
    return {k: v for k, v in os.environ.items() if k not in _DROP_ENV and not k.startswith("CLAUDE_CODE_STARTER_")}


def _version(folder: Path) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", folder.parent.name))


def find_bin(name: str) -> str | None:
    """A CLI on PATH, or where its installer puts it (a service has a short PATH)."""
    found = shutil.which(name)
    if found or os.sep in name:
        return found
    home = Path.home()
    folders = [home / ".local" / "bin", home / ".opencode" / "bin",
               *sorted(home.glob(".nvm/versions/node/*/bin"), key=_version, reverse=True)]
    for folder in folders:
        candidate = folder / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


_scope = threading.local()


@contextmanager
def cancel_scope(event: threading.Event | None):
    """CLIs started by this thread are stopped when `event` is set."""
    previous = getattr(_scope, "event", None)
    _scope.event = event
    try:
        yield
    finally:
        _scope.event = previous


_live: set = set()
_closing = threading.Event()  # the program is exiting: killed CLIs were stopped, not broken


def _kill(proc: subprocess.Popen) -> None:
    """Stop a CLI and everything it started (its own process group)."""
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.killpg(proc.pid, sig) if POSIX else proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
            break
        except subprocess.TimeoutExpired:
            continue
    if POSIX:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # anything left behind
        except OSError:
            pass
    try:
        proc.communicate(timeout=1)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass


def _kill_all() -> None:
    _closing.set()
    for proc in list(_live):
        _kill(proc)


atexit.register(_kill_all)
if hasattr(threading, "_register_atexit"):  # before the threads waiting on CLIs are joined
    threading._register_atexit(_kill_all)


def _run(cmd: list[str], stdin: str | None, timeout: int, env: dict | None = None) -> str:
    event = getattr(_scope, "event", None)
    if (event is not None and event.is_set()) or _closing.is_set():
        raise ProviderError("stopped", "cancelled")
    full_env = _clean_env()
    argv = list(cmd)
    if not shutil.which(argv[0]):
        found = find_bin(argv[0])
        if found:  # e.g. an nvm install: its folder also has the "node" it needs
            argv[0] = found
            full_env["PATH"] = os.path.dirname(found) + os.pathsep + full_env.get("PATH", "")
    full_env.update(env or {})
    base = config.CONFIG_DIR / "run"  # private: a CLI reads config from the folders around its cwd
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    with tempfile.TemporaryDirectory(dir=base, prefix="ai-", ignore_cleanup_errors=True) as cwd, \
            tempfile.TemporaryFile(dir=base) as feed:
        if stdin is not None:
            feed.write(stdin.encode("utf-8", "replace"))
            feed.seek(0)
        try:
            proc = subprocess.Popen(
                argv, stdin=feed if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=full_env,
                text=True, encoding="utf-8", errors="replace", start_new_session=POSIX,
            )
        except FileNotFoundError:
            raise ProviderError(f"'{cmd[0]}' is not installed or not on PATH", "not_installed")
        except OSError as e:
            raise _fail(f"could not start '{cmd[0]}': {e.strerror or e}")
        _live.add(proc)
        try:
            end = time.monotonic() + timeout
            while True:
                try:
                    out, err = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if event is not None and event.is_set():
                        raise ProviderError("stopped", "cancelled")
                    if time.monotonic() > end:
                        raise ProviderError(f"'{cmd[0]}' took longer than {timeout}s", "timeout")
        finally:
            if proc.poll() is None:
                _kill(proc)
            _live.discard(proc)
    if _closing.is_set():
        raise ProviderError("stopped", "cancelled")
    if proc.returncode != 0 and not out.strip():
        raise _fail(f"{cmd[0]} failed: {(err or '').strip()[-600:]}")
    return out


# ---------------------------------------------------------------- providers

def _claude_cli(cfg: dict, prompt: str, schema, timeout: int) -> str:
    cmd = [
        cfg.get("bin") or "claude", "-p",
        "--output-format", "json",
        "--tools", "",
        "--no-session-persistence",
        "--setting-sources", "",
        "--strict-mcp-config",
    ]
    if cfg.get("model"):
        cmd += ["--model", cfg["model"]]
    if cfg.get("effort"):
        cmd += ["--effort", cfg["effort"]]
    out = _run(cmd, NO_TOOLS + prompt, timeout)
    try:
        data = json.loads(out)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        raise _fail("claude CLI returned something that is not JSON: " + out[:300],
                    classify(out) if classify(out) != "other" else "parse")
    if data.get("is_error"):
        raise _fail(str(data.get("result") or data)[:600])
    if data.get("stop_reason") == "max_tokens":
        raise ProviderError("the reply was cut off (too long)", "truncated")
    return data.get("result") or ""


def _agy(cfg: dict, prompt: str, schema, timeout: int) -> str:
    full = NO_TOOLS + prompt
    if len(full.encode()) > ARG_LIMIT:
        raise ProviderError("prompt too long for the Antigravity CLI; use a smaller batch", "too_long")
    cmd = [cfg.get("bin") or "agy", "-p", full, "--output-format", "json", "--disable-slash-commands",
           "--sandbox", "--settings", AGY_SETTINGS]
    if cfg.get("model"):
        cmd += ["--model", cfg["model"]]
    if cfg.get("effort"):
        cmd += ["--effort", cfg["effort"]]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    out = _run(cmd, None, timeout)
    try:
        data = json.loads(out)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        raise _fail("agy returned something that is not JSON: " + out[:300],
                    classify(out) if classify(out) != "other" else "parse")
    if data.get("status") not in (None, "SUCCESS"):
        raise _fail("agy: " + str(data)[:600])
    if data.get("structured_output") is not None:
        return json.dumps(data["structured_output"], ensure_ascii=False)
    return data.get("response") or ""


def _opencode(cfg: dict, prompt: str, schema, timeout: int) -> str:
    cmd = [cfg.get("bin") or "opencode", "run", "--pure", "--agent", "ankiscribe", "--format", "json",
           "--title", "AnkiScribe"]
    if cfg.get("model"):
        cmd += ["-m", cfg["model"]]
    if cfg.get("effort"):
        cmd += ["--variant", cfg["effort"]]  # provider-specific; unknown variants are ignored
    out = _run(cmd, NO_TOOLS + prompt, timeout, env=OPENCODE_ENV)
    parts: list[str] = []
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "text":
            parts.append((ev.get("part") or {}).get("text", ""))
        elif ev.get("type") == "error":
            raise _fail("opencode: " + json.dumps(ev.get("error", ev))[:600])
    if not parts:
        raise _fail("opencode returned no text: " + out[-400:])
    return "".join(parts)


def _post_json(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = f"HTTP {e.code}: {e.read().decode(errors='replace')[:600]}"
        kind = {401: "signed_out", 403: "signed_out", 408: "timeout", 413: "too_long", 504: "timeout",
                529: "rate_limit"}.get(e.code)
        raise _fail(detail, kind)
    except urllib.error.URLError as e:
        raise ProviderError(f"network error: {e.reason}", "timeout" if isinstance(e.reason, TimeoutError) else "other")
    except (OSError, http.client.HTTPException) as e:
        raise ProviderError(f"network error: {type(e).__name__}: {e}",
                            "timeout" if isinstance(e, TimeoutError) else "other")
    except ValueError:
        raise ProviderError("the reply was not JSON", "parse")


def _anthropic_api(cfg: dict, prompt: str, schema, timeout: int) -> str:
    if not cfg.get("api_key"):
        raise ProviderError("no Anthropic API key set (Settings)", "signed_out")
    body = {
        "model": cfg.get("model") or "claude-sonnet-5-5",
        "max_tokens": 16000,
        "thinking": {"type": "adaptive"},
        "messages": [{"role": "user", "content": prompt}],
    }
    if cfg.get("effort"):
        body["output_config"] = {"effort": cfg["effort"]}
    data = _post_json(
        "https://api.anthropic.com/v1/messages",
        body,
        {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01"},
        timeout,
    )
    reason = data.get("stop_reason")
    if reason == "max_tokens":
        raise ProviderError("the reply was cut off (too long)", "truncated")
    if reason == "refusal":
        raise ProviderError("the model declined to answer this", "refused")
    if reason == "model_context_window_exceeded":
        raise ProviderError("the request is too long for this model", "too_long")
    return "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")


def _gemini_api(cfg: dict, prompt: str, schema, timeout: int) -> str:
    if not cfg.get("api_key"):
        raise ProviderError("no Gemini API key set (Settings)", "signed_out")
    model = cfg.get("model") or "gemini-flash-latest"
    if not re.fullmatch(config.NAME_RE, model):
        raise ProviderError(f"“{model}” is not a model name", "other")
    gen: dict = {"responseMimeType": "application/json"}
    effort = cfg.get("effort")
    if effort:
        if "2.5" in model or "2.0" in model:  # older models take a token budget
            gen["thinkingConfig"] = {"thinkingBudget": {"low": 1024, "medium": 4096}.get(effort, -1)}
        else:
            gen["thinkingConfig"] = {"thinkingLevel": {"xhigh": "high", "max": "high"}.get(effort, effort)}
    data = _post_json(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen,
        },
        {"x-goog-api-key": cfg["api_key"]},
        timeout,
    )
    blocked = (data.get("promptFeedback") or {}).get("blockReason")
    candidates = data.get("candidates") or []
    if not candidates and blocked:
        raise ProviderError(f"Gemini refused this request ({blocked})", "refused")
    reason = candidates[0].get("finishReason") if candidates else None
    if reason == "MAX_TOKENS":
        raise ProviderError("the reply was cut off (too long)", "truncated")
    if reason in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"):
        raise ProviderError(f"Gemini refused this request ({reason})", "refused")
    try:
        parts = candidates[0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    except (KeyError, IndexError, TypeError, AttributeError):
        raise _fail("Gemini returned no text: " + json.dumps(data)[:600])


_IMPL = {
    "claude_cli": _claude_cli,
    "agy": _agy,
    "opencode": _opencode,
    "anthropic_api": _anthropic_api,
    "gemini_api": _gemini_api,
}


# ---------------------------------------------------------------- what we know about sign-ins

_seen: dict = {}  # (provider, key fingerprint) -> (time, signed in)


def _fingerprint(cfg: dict) -> str:
    return hashlib.sha256(str(cfg.get("api_key") or "").encode()).hexdigest()[:12]


def _remember(name: str, cfg: dict, ok: bool) -> None:
    _seen[(name, _fingerprint(cfg) if name.endswith("_api") else "")] = (time.time(), ok)


def remembered(name: str, cfg: dict) -> tuple[float, bool] | None:
    """(when, signed in) from the last request that told."""
    return _seen.get((name, _fingerprint(cfg) if name.endswith("_api") else ""))


def complete(settings: dict, prompt: str, schema: dict | None = None, timeout: int = 300,
             provider: str | None = None) -> str:
    name = provider or settings.get("provider") or "claude_cli"
    if name not in _IMPL:
        raise ProviderError(f"unknown provider {name}")
    cfg = settings.get("providers", {}).get(name, {})
    for key in ("model", "effort"):
        if str(cfg.get(key) or "").startswith("-"):  # it would be read as a command line option
            raise ProviderError(f"“{cfg[key]}” is not a valid {key}")
    try:
        reply = _IMPL[name](cfg, prompt, schema, timeout)
    except ProviderError as e:
        if e.kind == "signed_out":
            _remember(name, cfg, False)
        raise explain(name, e)
    _remember(name, cfg, True)
    return reply


def availability(settings: dict) -> dict:
    out = {}
    for name in _IMPL:
        cfg = settings.get("providers", {}).get(name, {})
        if name.endswith("_api"):
            ok = bool(cfg.get("api_key"))
            why = "" if ok else "no API key"
        else:
            ok = find_bin(cfg.get("bin") or name.split("_")[0]) is not None
            why = "" if ok else "CLI not found on PATH"
        out[name] = {"label": LABELS[name], "available": ok, "reason": why, "model": cfg.get("model", "")}
    return out


EFFORTS = {
    "claude_cli": ["low", "medium", "high", "xhigh", "max"],
    "agy": ["low", "medium", "high", "xhigh", "max"],
    "opencode": ["minimal", "low", "medium", "high", "max"],
    "anthropic_api": ["low", "medium", "high", "xhigh", "max"],
    "gemini_api": ["low", "medium", "high"],
}

NICE = {
    "haiku": "Claude Haiku (fast)", "sonnet": "Claude Sonnet", "opus": "Claude Opus (strongest)",
    "fable": "Claude Fable",
    "claude-haiku-5-5": "Claude Haiku 5.5", "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-sonnet-5-6": "Claude Sonnet 5.6", "claude-opus-5-5": "Claude Opus 5.5",
    "claude-opus-5-6": "Claude Opus 5.6",
}


# ---------------------------------------------------------------- model lists

_models: dict = {}  # key -> (time, models, error)
_listing: dict = {}  # key -> thread asking now
_models_lock = threading.Lock()


def _key(settings: dict, name: str) -> tuple:
    cfg = settings.get("providers", {}).get(name, {})
    return (name, cfg.get("bin", ""), _fingerprint(cfg))


def _fresh(key: tuple) -> tuple | None:
    hit = _models.get(key)
    return hit if hit and time.time() - hit[0] < (60 if hit[2] else 600) else None


def _ask_models(settings: dict, name: str) -> threading.Thread:
    """List one provider's models in the background (once at a time)."""
    key = _key(settings, name)
    with _models_lock:
        if key in _listing:
            return _listing[key]

        def work():
            try:
                found, error = _list_models(settings, name), ""
            except Exception as e:  # shown as the reason in the picker
                found, error = [], str(e)[:300] or type(e).__name__
            with _models_lock:
                _models[key] = (time.time(), found, error)
                _listing.pop(key, None)

        thread = _listing[key] = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread


def catalog(settings: dict, refresh: bool = False, wait: float = 20) -> dict:
    """Everything the model picker shows: providers, their models and effort levels."""
    if refresh:
        with _models_lock:
            _models.clear()
    avail = availability(settings)
    asking = [_ask_models(settings, n) for n, info in avail.items() if info["available"] and not _fresh(_key(settings, n))]
    end = time.monotonic() + wait
    for thread in asking:
        thread.join(max(0, end - time.monotonic()))
    out = {}
    for name, info in avail.items():
        hit = _models.get(_key(settings, name)) if info["available"] else None
        models = list(hit[1]) if hit else []
        cfg = settings.get("providers", {}).get(name, {})
        current = cfg.get("model") or ""
        if current and current not in models:
            models = [current] + models
        out[name] = {
            **info,
            "reason": info["reason"] or (hit[2] if hit else ""),
            "models": [{"id": m, "label": NICE.get(m, m)} for m in models],
            "efforts": EFFORTS[name],
            "effort": cfg.get("effort", ""),
        }
    return out


def list_models(settings: dict, name: str) -> list[str]:
    """Model names a provider offers (cached)."""
    if name not in _IMPL:
        raise ProviderError(f"unknown provider {name}")
    key = _key(settings, name)
    hit = _fresh(key)
    if not hit:
        _ask_models(settings, name).join(60)
        hit = _models.get(key)
    if not hit:
        raise ProviderError("listing the models takes too long", "timeout")
    if hit[2]:
        raise ProviderError(hit[2], classify(hit[2]))
    return hit[1]


def _list_models(settings: dict, name: str) -> list[str]:
    cfg = settings.get("providers", {}).get(name, {})
    if name == "claude_cli":
        return ["haiku", "sonnet", "opus", "fable"]
    if name == "anthropic_api":
        return ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-opus-5-5", "claude-opus-5-6"]
    if name == "agy":
        out = _run([cfg.get("bin") or "agy", "models"], None, 60)
        rows = [ln.split("\t", 1) for ln in out.splitlines() if "\t" in ln]
        NICE.update({mid.strip(): label.strip() for mid, label in rows})
        return [mid.strip() for mid, _ in rows]
    if name == "opencode":
        out = _run([cfg.get("bin") or "opencode", "models", "--pure"], None, 60, env=OPENCODE_ENV)
        return [ln.strip() for ln in out.splitlines() if "/" in ln]
    if name == "gemini_api" and cfg.get("api_key"):
        req = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
            headers={"x-goog-api-key": cfg["api_key"]},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        return [
            m["name"].split("/", 1)[1]
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
    return []
