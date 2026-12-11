"""Lightweight live progress inspection for running tickets (API / dashboard only).

Reads executor log tails and worktree spec checklists on demand so the Kanban
board can show elapsed time, recent tool activity, and requirement progress
without adding polling state to the domain or scheduler.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chantier.specs import parse_spec

MAX_LOG_BYTES = 262_144
MAX_ACTIVITY_LEN = 72


def run_activity(log_path: str | None, *, recent_limit: int = 8) -> dict[str, Any]:
    """Summarize recent activity from a live executor log file."""
    empty = {"steps": 0, "activity": "", "recent": [], "updated_at": None}
    if not log_path:
        return empty
    path = Path(log_path)
    try:
        stat = path.stat()
    except OSError:
        return empty
    updated_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
    text = _read_tail(path, MAX_LOG_BYTES)
    if not text:
        return {**empty, "updated_at": updated_at}

    events: list[str] = []
    step_count = 0
    max_step_index = 0
    fallback_line = ""

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parsed = _parse_log_line(line)
        if parsed is not None:
            label, step_idx, counts_as_step = parsed
            if step_idx is not None:
                max_step_index = max(max_step_index, step_idx)
            if counts_as_step:
                step_count += 1
            if label and (not events or events[-1] != label):
                events.append(label)
        elif not line.startswith("#") and not line.startswith("->"):
            fallback_line = line

    steps = max(step_count, max_step_index)
    if not events and fallback_line:
        events.append(_clip(fallback_line))
    recent = events[-recent_limit:]
    return {
        "steps": steps,
        "activity": recent[-1] if recent else "",
        "recent": recent,
        "updated_at": updated_at,
    }


def spec_checklist_progress(worktree: Path, spec_path: str) -> dict[str, int] | None:
    """Count resolved vs total checkboxes in a ticket's worktree spec file."""
    if not spec_path:
        return None
    full = worktree / spec_path
    try:
        text = full.read_text(encoding="utf-8")
    except OSError:
        return None
    doc = parse_spec(full.stem, text)
    total = len(doc.checkboxes)
    if total == 0:
        return None
    checked = total - len(doc.unresolved)
    return {"checked": checked, "total": total}


def _read_tail(path: Path, max_bytes: int) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    if start > 0:
        nl = text.find("\n")
        if nl != -1:
            text = text[nl + 1 :]
    return text


def _parse_log_line(line: str) -> tuple[str, int | None, bool] | None:
    """Return (label, explicit_step_index, counts_as_step) or None if unstructured."""
    if line.startswith("tool "):
        return _parse_ollama_tool(line), None, True
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None

    # Antigravity CLI stream-json
    if obj.get("event") == "step_update":
        step = obj.get("step_update") or {}
        idx = step.get("step_index")
        step_idx = int(idx) if isinstance(idx, int) else None
        stype = step.get("step_type")
        if stype == "tool":
            info = step.get("tool_info") or {}
            name = str(step.get("tool_name") or info.get("name") or "tool")
            params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            return _format_tool(name, params), step_idx, False
        if stype == "agent_response":
            return "writing response", step_idx, False
        return "", step_idx, False

    # Claude Code stream-json
    if obj.get("type") == "assistant":
        content = (obj.get("message") or {}).get("content") or []
        for block in reversed(content):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = str(block.get("name") or "tool")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                return _format_tool(name, inp), None, True
        return "thinking", None, False

    # Codex CLI json
    if obj.get("type") == "item.completed":
        item = obj.get("item") or {}
        if item.get("type") == "command_execution":
            cmd = str(item.get("command") or "")
            return _clip(f"cmd {cmd}"), None, True
        if item.get("type") == "agent_message":
            return "writing response", None, False

    return "", None, False


def _parse_ollama_tool(line: str) -> str:
    rest = line[5:].strip()
    name, _, raw_args = rest.partition(" ")
    params: dict[str, Any] = {}
    if raw_args:
        try:
            loaded = json.loads(raw_args)
            if isinstance(loaded, dict):
                params = loaded
        except json.JSONDecodeError:
            pass
    return _format_tool(name, params)


def _format_tool(name: str, params: dict[str, Any]) -> str:
    short_name = name.removeprefix("default_api:")
    for key in ("path", "file_path", "target_file", "AbsolutePath", "Path"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return _clip(f"{short_name} {_short_path(val.strip())}")
    for key in ("command", "CommandLine", "cmd"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return _clip(f"{short_name} {val.strip()}")
    for key in ("query", "Query", "pattern"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return _clip(f"{short_name} {val.strip()}")
    return _clip(short_name)


def _short_path(path: str) -> str:
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if len(parts) <= 2:
        return "/".join(parts)
    return "/".join(parts[-2:])


def _clip(text: str, limit: int = MAX_ACTIVITY_LEN) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"
