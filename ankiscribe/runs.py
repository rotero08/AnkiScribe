"""Runs kept on disk (~/.config/ankiscribe/runs), so a restart loses nothing."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path

from . import config
from .textutil import truncate

FORMAT = 1
KEEP = 100
INTERRUPTED = "Interrupted when AnkiScribe restarted"
NOT_MADE = "the audio and picture weren't made"
NOTHING = "nothing to fill"  # a mined card that already had everything: not a problem
_ID = re.compile(r"[0-9a-f]{12}")
log = logging.getLogger("ankiscribe")


def folder() -> Path:
    return config.CONFIG_DIR / "runs"


def _file(run_id: str) -> Path | None:
    return folder() / f"{run_id}.json" if isinstance(run_id, str) and _ID.fullmatch(run_id) else None


def write(run_id: str, data: str) -> None:
    """Atomically, readable by you only."""
    path = _file(run_id)
    if path is None:
        raise ValueError(f"bad run id {run_id!r}")
    folder().mkdir(parents=True, exist_ok=True)
    os.chmod(folder(), 0o700)
    fd, tmp = tempfile.mkstemp(dir=folder(), prefix=".run-", suffix=".tmp")  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read(run_id: str) -> dict | None:
    path = _file(run_id)
    if path is None:
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("can't read %s: %s", path, e)
        return None
    if not isinstance(data, dict) or data.get("id") != run_id or not isinstance(data.get("notes"), list):
        log.warning("%s is not a saved run", path)
        return None
    return data


def remove(run_id: str) -> bool:
    path = _file(run_id)
    if path is None:
        return False
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def ids() -> list[str]:
    try:
        names = os.listdir(folder())
    except FileNotFoundError:
        return []
    return [n[:-5] for n in names if n.endswith(".json") and _ID.fullmatch(n[:-5])]


def title(kind: str, opts: dict, text: str, notes: list) -> str:
    if kind == "fill":
        return f"Mined cards · {opts.get('model', '')}"
    terms = [str(n["term"]) for n in notes[:3] if n.get("term")]
    if terms:
        return "・".join(terms)
    return truncate(next((x.strip() for x in (text or "").splitlines() if x.strip()), ""), 60)


def summary(record: dict) -> dict:
    notes, opts = record.get("notes") or [], record.get("opts") or {}

    def count(*statuses) -> int:
        return sum(1 for n in notes if n.get("status") in statuses)

    waiting = [n for n in notes if n.get("status") in ("ready", "failed")]

    return {
        "id": record["id"], "kind": record.get("kind", "write"), "created": record.get("created", 0),
        "updated": record.get("updated", 0), "status": record.get("status", ""),
        "stopped": bool(record.get("stopped")),
        "title": title(record.get("kind", "write"), opts, record.get("text", ""), notes),
        "deck": opts.get("deck", ""), "model": opts.get("model", ""), "total": record.get("total", len(notes)),
        "ready": count("ready"), "added": count("added"),
        "unadded": len(waiting),  # written but not in Anki: deleting the run loses them
        "to_add": sum(1 for n in waiting if n.get("include", True)),  # ticked
        "dupes": count("dupe") + sum(1 for n in waiting if n.get("duplicate") and not n.get("include")),
        "problems": count("error", "failed", "stopped") - sum(1 for n in notes if n.get("error") == NOTHING)
        + len(record.get("failed_parts") or []),
    }


def interrupted(record: dict) -> bool:
    """Mark what a restart cut off. True if the record changed."""
    notes = record.get("notes") or []
    cut = record.get("status") in ("starting", "splitting", "filling", "adding") or \
        any(n.get("status") in ("pending", "filling", "media") for n in notes)
    if not cut and not any(n.get("busy") for n in notes):
        return False
    for n in notes:
        n["busy"] = ""
        if n.get("status") in ("pending", "filling"):
            n.update(status="stopped", include=False, _sys_off=True, error=INTERRUPTED)
        elif n.get("status") == "media":
            n.update(status="ready", error=NOT_MADE, _media_errors={}, _media_cut=True)
    if cut:
        record.update(status="ready" if notes else "stopped", stopped=True, message=INTERRUPTED)
    record["version"] = int(record.get("version") or 0) + 1000
    for n in notes:
        n["v"] = record["version"]
    return True


_cache: dict = {}  # path -> (what the file looked like, its summary)


def summaries() -> dict[str, dict]:
    out = {}
    for run_id in ids():
        path = _file(run_id)
        try:
            st = path.stat()
        except OSError:
            continue
        seen = (st.st_mtime_ns, st.st_size, st.st_ino)
        hit = _cache.get(path)
        if not hit or hit[0] != seen:
            record = read(run_id)
            if record is None:
                continue
            interrupted(record)
            hit = _cache[path] = (seen, summary(record))
        out[run_id] = hit[1]
    return out


def prune(protected: set, keep: int = KEEP) -> list[str]:
    """Delete runs beyond `keep`, the oldest fully added or empty ones first. Returns their ids."""
    saved = ids()
    if len(saved) <= keep:
        return []
    known = summaries()

    def order(run_id: str) -> tuple:
        s = known.get(run_id)
        if s is None:
            return (0, 0)  # unreadable
        finished = not s["total"] or s["added"] + s["dupes"] >= s["total"]
        return (0 if finished else 1, s["updated"])

    removed = sorted((i for i in saved if i not in protected), key=order)[: len(saved) - keep]
    for run_id in removed:
        remove(run_id)
    return removed
