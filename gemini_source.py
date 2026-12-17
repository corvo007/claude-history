"""Gemini CLI conversation history adapter.

Reads Gemini CLI session files from ``~/.gemini/tmp/<project_hash>/chats/``:
- Modern append-only JSONL (``session-*.jsonl``) with ``$patch``, ``$set``, and ``$rewindTo`` records.
- Legacy monolithic JSON (``session-*.json``) containing a full ``ConversationRecord``.

Schema follows ``google-gemini/gemini-cli`` ``packages/core/src/services/chatRecordingTypes.ts``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from source_utils import append_text, append_tool, new_turn
from tool_normalization import normalize_tool_call


def default_gemini_dir() -> Path:
    base = Path(os.environ["GEMINI_CLI_HOME"]).expanduser() if os.environ.get("GEMINI_CLI_HOME") else Path.home()
    return base / ".gemini" / "tmp"


GEMINI_TMP_DIR = default_gemini_dir()


def discover_gemini_sessions(root: Path) -> list[Path]:
    """Return session files under ``<root>/*/chats/session-*.{jsonl,json}``.

    When both ``.jsonl`` and ``.json`` exist for the same stem, keep ``.jsonl``.
    """
    if not root.is_dir():
        return []
    by_stem: dict[tuple[Path, str], Path] = {}
    for pattern in ("*/chats/session-*.json", "*/chats/session-*.jsonl"):
        for path in sorted(root.glob(pattern)):
            if path.is_file():
                key = (path.parent, path.stem)
                if key not in by_stem or path.suffix == ".jsonl":
                    by_stem[key] = path
    return sorted(by_stem.values())


def _parts_to_text(content: Any) -> str:
    """Extract text from Gemini ``PartListUnion`` while skipping binary/inline blobs."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        text = content.get("text")
        return text.strip() if isinstance(text, str) else ""
    if isinstance(content, list):
        chunks = [_parts_to_text(part) for part in content]
        return "\n".join(c for c in chunks if c)
    return ""


def _resolve_project(path: Path, record: dict[str, Any]) -> str | None:
    dirs = record.get("directories")
    if isinstance(dirs, list):
        for entry in dirs:
            if isinstance(entry, str) and entry.strip():
                return entry.strip()
    # Gemini CLI may store a .project_root marker inside ~/.gemini/tmp/<hash>/
    project_root_marker = path.parent.parent / ".project_root"
    if project_root_marker.is_file():
        try:
            text = project_root_marker.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            pass
    project_hash = record.get("projectHash")
    if isinstance(project_hash, str) and project_hash.strip():
        return project_hash.strip()
    if path.parent.name == "chats" and path.parent.parent.name:
        return path.parent.parent.name
    return None


def _apply_patch(messages: list[dict[str, Any]], patch: dict[str, Any]) -> list[dict[str, Any]]:
    by_id = {m["id"]: m for m in messages if isinstance(m.get("id"), str)}

    def _update_one(item: dict[str, Any]) -> None:
        mid = item.get("id")
        target = by_id.get(mid) if isinstance(mid, str) else None
        if target is None:
            return
        if "content" in item:
            target["content"] = item["content"]
        if isinstance(item.get("toolCalls"), list) and isinstance(target.get("toolCalls"), list):
            tc_by_id = {tc["id"]: tc for tc in target["toolCalls"] if isinstance(tc, dict) and isinstance(tc.get("id"), str)}
            for tc_patch in item["toolCalls"]:
                if not isinstance(tc_patch, dict):
                    continue
                tc = tc_by_id.get(tc_patch.get("id"))
                if tc is not None and "result" in tc_patch:
                    tc["result"] = tc_patch["result"]

    if isinstance(patch.get("id"), str):
        _update_one(patch)
    for item in patch.get("updates") or []:
        if isinstance(item, dict):
            _update_one(item)

    remove_ids = set(patch.get("removeIds") or [])
    if remove_ids:
        messages = [m for m in messages if m.get("id") not in remove_ids]

    order_ids = patch.get("orderIds")
    if isinstance(order_ids, list) and order_ids:
        current = {m.get("id"): m for m in messages}
        ordered = [current[mid] for mid in order_ids if mid in current]
        seen = set(order_ids)
        ordered.extend(m for m in messages if m.get("id") not in seen)
        messages = ordered

    return messages


def _load_conversation_record(path: Path) -> dict[str, Any] | None:
    if path.suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    # JSONL append-only recording format
    meta: dict[str, Any] = {}
    messages: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue

        if isinstance(rec.get("$rewindTo"), str):
            target_id = rec["$rewindTo"]
            for idx, msg in enumerate(messages):
                if msg.get("id") == target_id:
                    messages = messages[: idx + 1]
                    break
        elif isinstance(rec.get("$patch"), dict):
            messages = _apply_patch(messages, rec["$patch"])
        elif isinstance(rec.get("$set"), dict):
            patch_meta = dict(rec["$set"])
            legacy_msgs = patch_meta.pop("messages", None)
            meta.update(patch_meta)
            if isinstance(legacy_msgs, list):
                messages = [m for m in legacy_msgs if isinstance(m, dict)]
        elif isinstance(rec.get("sessionId"), str) and isinstance(rec.get("projectHash"), str):
            base = dict(rec)
            initial_msgs = base.pop("messages", None)
            meta.update(base)
            if isinstance(initial_msgs, list):
                messages = [m for m in initial_msgs if isinstance(m, dict)]
        elif isinstance(rec.get("id"), str) and "type" in rec:
            messages.append(rec)

    if not meta and not messages:
        return None
    meta["messages"] = messages
    return meta


def parse_gemini_record(record: dict[str, Any], source_path: str = "", project: str | None = None) -> dict[str, Any]:
    raw_id = str(record.get("sessionId") or Path(source_path).stem)
    subagent_meta = record.get("subagentMetadata") if isinstance(record.get("subagentMetadata"), dict) else {}
    parent_id = subagent_meta.get("parentSessionId")
    model = subagent_meta.get("model")

    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    timestamps: list[str] = []

    for msg in record.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        ts = msg.get("timestamp") if isinstance(msg.get("timestamp"), str) else None
        if ts:
            timestamps.append(ts)

        if mtype == "user":
            text = _parts_to_text(msg.get("displayContent") or msg.get("content"))
            if not text:
                continue
            current = new_turn(ts, text)
            turns.append(current)
        elif mtype == "gemini":
            if not model and isinstance(msg.get("model"), str):
                model = msg["model"]
            if current is None:
                current = new_turn(ts)
                turns.append(current)
            for thought in msg.get("thoughts") or []:
                if not isinstance(thought, dict):
                    continue
                subject = str(thought.get("subject") or "").strip()
                desc = str(thought.get("description") or "").strip()
                piece = f"{subject}: {desc}" if subject and desc else (subject or desc)
                append_text(current, piece, thinking=True)
            text = _parts_to_text(msg.get("content"))
            append_text(current, text)
            for tc in msg.get("toolCalls") or []:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                tool = normalize_tool_call("gemini", name, args)
                if not tool:
                    continue
                status = str(tc.get("status") or "").lower()
                tool["is_error"] = status in {"error", "failed", "cancelled"}
                append_tool(current, tool)

    start_time = record.get("startTime") or (timestamps[0] if timestamps else None)
    end_time = record.get("lastUpdated") or (timestamps[-1] if timestamps else start_time)
    summary = record.get("summary")
    if isinstance(summary, str):
        summary = summary.strip() or None
    else:
        summary = None

    meta = dict(
        session_id=f"gemini:{raw_id}",
        source="gemini",
        source_path=source_path,
        project=project,
        start_time=start_time,
        end_time=end_time,
        version=None,
        git_branch=None,
        summary=summary,
        forked_from_id=f"gemini:{parent_id}" if parent_id else None,
        originator="Gemini CLI",
        title=summary,
        thread_source=record.get("kind"),
        model=model,
        reasoning_effort=None,
    )
    return {"meta": meta, "turns": turns}


def process_gemini_file(path: Path) -> dict[str, Any] | None:
    record = _load_conversation_record(path)
    if not record:
        return None
    project = _resolve_project(path, record)
    return parse_gemini_record(record, source_path=str(path), project=project)
