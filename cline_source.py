"""Cline, Roo Code, and Kilo Code conversation history adapter.

All three VS Code / IDE extensions share the same task persistence layout under
``<Editor>/User/globalStorage/<extension-id>/``:
- ``state/taskHistory.json`` (optional metadata: workspace, task title, timestamps, parentTaskId)
- ``tasks/<taskId>/api_conversation_history.json`` (Anthropic/OpenAI message array)

Extension IDs:
- ``cline``: ``saoudrizwan.claude-dev``
- ``roo``:   ``rooveterinaryinc.roo-cline``
- ``kilo``:  ``kilocode.kilo-code``
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from source_utils import append_text, append_tool, new_turn, timestamp_ms
from tool_normalization import normalize_tool_call

CLINE_EXTENSION_IDS: dict[str, str] = {
    "cline": "saoudrizwan.claude-dev",
    "roo": "rooveterinaryinc.roo-cline",
    "kilo": "kilocode.kilo-code",
}

CLINE_ORIGINATORS: dict[str, str] = {
    "cline": "Cline",
    "roo": "Roo Code",
    "kilo": "Kilo Code",
}

_EDITOR_PRODUCTS = ("Code", "Code - Insiders", "Cursor", "Windsurf", "VSCodium")

# Cline/Roo/Kilo wrap runtime environment snapshots and tool results inside user messages.
_STRIP_BLOCKS = re.compile(
    r"<(environment_details|file_content|workspace_details|system-reminder|feedback)"
    r"[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_TASK_TAG = re.compile(r"<task>([\s\S]*?)</task>", re.IGNORECASE)


def _editor_global_storage_dirs() -> list[Path]:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return [base / product / "User" / "globalStorage" for product in _EDITOR_PRODUCTS]


def default_cline_roots(source: str) -> list[Path]:
    env_key = f"{source.upper()}_STORAGE_DIR"
    if os.environ.get(env_key):
        return [Path(os.environ[env_key]).expanduser()]
    ext_id = CLINE_EXTENSION_IDS[source]
    return [gs / ext_id for gs in _editor_global_storage_dirs()]


def discover_cline_tasks(roots: list[Path] | Path) -> list[Path]:
    """Return ``api_conversation_history.json`` files under ``<root>/tasks/<taskId>/``."""
    if isinstance(roots, Path):
        roots = [roots]
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        tasks_dir = root / "tasks" if (root / "tasks").is_dir() else root
        for path in sorted(tasks_dir.glob("*/api_conversation_history.json")):
            if path.is_file():
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(path)
    return found


def load_task_history_index(roots: list[Path] | Path) -> dict[str, dict[str, Any]]:
    """Load ``state/taskHistory.json`` entries indexed by task id."""
    if isinstance(roots, Path):
        roots = [roots]
    index: dict[str, dict[str, Any]] = {}
    for root in roots:
        hist_file = root / "state" / "taskHistory.json"
        if not hist_file.is_file():
            continue
        try:
            items = json.loads(hist_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    index[item["id"]] = item
    return index


def _clean_user_text(raw: str) -> str:
    text = _STRIP_BLOCKS.sub("", raw).strip()
    m = _TASK_TAG.search(text)
    if m:
        text = m.group(1).strip()
    # Skip pure tool-result envelopes injected as user messages in XML-tool mode
    if text.startswith("[") and "] Result:" in text[:80]:
        return ""
    return text.strip()


def _extract_user_message(content: Any) -> str:
    if isinstance(content, str):
        return _clean_user_text(content)
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                cleaned = _clean_user_text(block)
                if cleaned:
                    parts.append(cleaned)
            elif isinstance(block, dict) and block.get("type") == "text":
                cleaned = _clean_user_text(str(block.get("text") or ""))
                if cleaned:
                    parts.append(cleaned)
        return "\n".join(parts).strip()
    return ""


def parse_cline_task(
    source: str,
    task_id: str,
    messages: list[dict[str, Any]],
    *,
    source_path: str = "",
    history_item: dict[str, Any] | None = None,
) -> dict[str, Any]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    timestamps: list[str] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("isSummary") or msg.get("isTruncationMarker"):
            continue

        role = msg.get("role")
        ts_val = msg.get("ts")
        ts = timestamp_ms(ts_val) if isinstance(ts_val, (int, float)) else None
        if ts:
            timestamps.append(ts)

        if role == "user":
            text = _extract_user_message(msg.get("content"))
            if not text:
                continue
            current = new_turn(ts, text)
            turns.append(current)
        elif role == "assistant":
            if current is None:
                current = new_turn(ts)
                turns.append(current)
            # DeepSeek / OpenRouter interleaved reasoning fields
            if isinstance(msg.get("reasoning_content"), str):
                append_text(current, msg["reasoning_content"], thinking=True)
            if msg.get("type") == "reasoning" and isinstance(msg.get("text"), str):
                append_text(current, msg["text"], thinking=True)

            content = msg.get("content")
            if isinstance(content, str):
                append_text(current, content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        append_text(current, str(block.get("text") or ""))
                    elif btype in {"thinking", "reasoning"}:
                        append_text(
                            current,
                            str(block.get("thinking") or block.get("text") or ""),
                            thinking=True,
                        )
                    elif btype == "tool_use":
                        name = str(block.get("name") or "")
                        args = block.get("input") if isinstance(block.get("input"), dict) else {}
                        tool = normalize_tool_call(source, name, args)
                        if tool:
                            append_tool(current, tool)

    item = history_item or {}
    item_ts = item.get("ts")
    start_time = (
        timestamp_ms(item_ts) if isinstance(item_ts, (int, float))
        else (timestamps[0] if timestamps else (timestamp_ms(int(task_id)) if task_id.isdigit() and len(task_id) >= 12 else None))
    )
    end_time = timestamps[-1] if timestamps else start_time
    title = str(item.get("task") or "").strip() or None
    parent_id = item.get("parentTaskId")
    project = item.get("workspace") if isinstance(item.get("workspace"), str) else None

    meta = dict(
        session_id=f"{source}:{task_id}",
        source=source,
        source_path=source_path,
        project=project,
        start_time=start_time,
        end_time=end_time,
        version=None,
        git_branch=None,
        summary=title[:200] if title else None,
        forked_from_id=f"{source}:{parent_id}" if isinstance(parent_id, str) and parent_id else None,
        originator=CLINE_ORIGINATORS.get(source, source),
        title=title[:200] if title else None,
        thread_source=item.get("mode"),
        model=item.get("apiConfigName"),
        reasoning_effort=None,
    )
    return {"meta": meta, "turns": turns}


def process_cline_file(
    source: str,
    path: Path,
    *,
    history_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    try:
        messages = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(messages, list):
        return None
    task_id = path.parent.name
    item = (history_index or {}).get(task_id)
    return parse_cline_task(
        source,
        task_id,
        messages,
        source_path=str(path),
        history_item=item,
    )
