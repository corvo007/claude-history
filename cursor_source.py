"""Cursor IDE conversation history adapter.

Reads Cursor's global SQLite database (``state.vscdb`` -> ``cursorDiskKV``) via a
WAL-aware read-only snapshot without modifying the live database.

Supports:
- ``composerData:<composerId>`` with ``fullConversationHeadersOnly`` bubble ordering.
- ``bubbleId:<composerId>:<bubbleId>`` user/assistant text, thinking blocks, and ``toolFormerData``.
- Workspace resolution from Cursor 3.0+ ``composerHeaders`` / ``workspaceIdentifier`` and
  legacy ``workspaceStorage/*/workspace.json`` + ``state.vscdb``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

from source_utils import append_text, append_tool, local_path, new_turn, read_database, timestamp_ms
from tool_normalization import normalize_tool_call


def default_cursor_db() -> Path:
    if os.environ.get("CURSOR_STATE_DB"):
        return Path(os.environ["CURSOR_STATE_DB"]).expanduser()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Cursor"
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        base = Path(appdata) / "Cursor"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
        base = Path(xdg) / "Cursor"
    return base / "User" / "globalStorage" / "state.vscdb"


CURSOR_STATE_DB = default_cursor_db()


def _decode_json(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return obj if isinstance(obj, dict) else None
    return raw if isinstance(raw, dict) else None


def _extract_workspace_path(header: dict[str, Any]) -> str | None:
    ws = header.get("workspaceIdentifier")
    if isinstance(ws, dict):
        uri = ws.get("uri") or ws.get("folder")
        if isinstance(uri, dict):
            uri = uri.get("fsPath") or uri.get("path") or uri.get("external")
        if isinstance(uri, str) and uri.strip():
            return local_path(uri.strip())
    for key in ("workspacePath", "projectPath", "cwd"):
        val = header.get(key)
        if isinstance(val, str) and val.strip():
            return local_path(val.strip())
    return None


def _extract_thinking(bubble: dict[str, Any]) -> str:
    thinking = bubble.get("thinking")
    if isinstance(thinking, str):
        return thinking.strip()
    if isinstance(thinking, dict):
        for key in ("text", "content", "thinking"):
            val = thinking.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_tool_args(tool_data: dict[str, Any]) -> dict[str, Any]:
    for field in ("rawArgs", "params"):
        val = tool_data.get(field)
        if isinstance(val, dict):
            return val
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return {}


def _load_workspace_map(global_db_path: Path) -> dict[str, str]:
    """Best-effort map of composerId -> folder path from sibling workspaceStorage."""
    mapping: dict[str, str] = {}
    ws_root = global_db_path.parent.parent / "workspaceStorage"
    if not ws_root.is_dir():
        return mapping
    for ws_dir in ws_root.iterdir():
        if not ws_dir.is_dir():
            continue
        ws_json = ws_dir / "workspace.json"
        ws_db = ws_dir / "state.vscdb"
        if not ws_json.is_file() or not ws_db.is_file():
            continue
        try:
            meta = json.loads(ws_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        folder = meta.get("folder") or meta.get("workspace")
        if not isinstance(folder, str) or not folder.strip():
            continue
        project_path = local_path(folder.strip())
        try:
            with read_database(ws_db) as conn:
                row = conn.execute(
                    "SELECT value FROM ItemTable WHERE key='composer.composerData'"
                ).fetchone()
        except Exception:
            continue
        if not row:
            continue
        data = _decode_json(row[0])
        if not data:
            continue
        for comp in data.get("allComposers") or []:
            if isinstance(comp, dict) and isinstance(comp.get("composerId"), str):
                mapping[comp["composerId"]] = project_path
    return mapping


def parse_cursor_composer(
    composer_id: str,
    composer: dict[str, Any],
    bubbles: list[dict[str, Any]],
    *,
    source_path: str = "",
    project: str | None = None,
) -> dict[str, Any]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    timestamps: list[str] = []

    for bubble in bubbles:
        if not isinstance(bubble, dict):
            continue
        btype = bubble.get("type")
        ts = timestamp_ms(bubble.get("createdAt")) if isinstance(bubble.get("createdAt"), (int, float)) else None
        if ts:
            timestamps.append(ts)
        text = str(bubble.get("text") or "").strip()

        if btype == 1:
            if not text:
                continue
            current = new_turn(ts, text)
            turns.append(current)
        elif btype == 2:
            thinking = _extract_thinking(bubble)
            tool_data = bubble.get("toolFormerData") if isinstance(bubble.get("toolFormerData"), dict) else None
            if not text and not thinking and not tool_data:
                continue
            if current is None:
                current = new_turn(ts)
                turns.append(current)
            if thinking:
                append_text(current, thinking, thinking=True)
            if text:
                append_text(current, text)
            if tool_data:
                raw_name = str(tool_data.get("name") or tool_data.get("tool") or "")
                if raw_name:
                    args = _extract_tool_args(tool_data)
                    tool = normalize_tool_call("cursor", raw_name, args)
                    if tool:
                        status = str(tool_data.get("status") or "").lower()
                        tool["is_error"] = status in {"error", "failed", "cancelled"}
                        append_tool(current, tool)

    created = composer.get("createdAt")
    updated = composer.get("lastUpdatedAt")
    start_time = (
        timestamp_ms(created) if isinstance(created, (int, float))
        else (timestamps[0] if timestamps else None)
    )
    end_time = (
        timestamp_ms(updated) if isinstance(updated, (int, float))
        else (timestamps[-1] if timestamps else start_time)
    )
    title = str(composer.get("name") or "").strip() or None
    model_cfg = composer.get("modelConfig") if isinstance(composer.get("modelConfig"), dict) else {}
    model = model_cfg.get("modelName") if isinstance(model_cfg.get("modelName"), str) else None

    meta = dict(
        session_id=f"cursor:{composer_id}",
        source="cursor",
        source_path=source_path,
        project=project or _extract_workspace_path(composer),
        start_time=start_time,
        end_time=end_time,
        version=str(composer.get("_v")) if composer.get("_v") is not None else None,
        git_branch=None,
        summary=title,
        forked_from_id=None,
        originator="Cursor",
        title=title,
        thread_source=composer.get("unifiedMode"),
        model=model,
        reasoning_effort=None,
    )
    return {"meta": meta, "turns": turns}


def process_cursor_database(path: Path) -> list[dict[str, Any]]:
    workspace_map = _load_workspace_map(path)
    with read_database(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "cursorDiskKV" not in tables:
            raise ValueError(f"Unsupported Cursor database schema (missing cursorDiskKV): {path}")

        # Optional Cursor 3.0+ header metadata
        if "ItemTable" in tables:
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key='composer.composerHeaders'"
            ).fetchone()
            headers_obj = _decode_json(row[0]) if row else None
            if headers_obj:
                for comp in headers_obj.get("allComposers") or []:
                    if isinstance(comp, dict) and isinstance(comp.get("composerId"), str):
                        ws = _extract_workspace_path(comp)
                        if ws:
                            workspace_map.setdefault(comp["composerId"], ws)

        composers: dict[str, dict[str, Any]] = {}
        for key, value in conn.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
        ):
            cid = key[len("composerData:"):]
            obj = _decode_json(value)
            if obj is not None:
                composers[cid] = obj

        bubbles_by_composer: dict[str, dict[str, tuple[int, dict[str, Any]]]] = {}
        for rowid, key, value in conn.execute(
            "SELECT rowid, key, value FROM cursorDiskKV WHERE key LIKE 'bubbleId:%' ORDER BY rowid"
        ):
            parts = key.split(":", 2)
            if len(parts) != 3:
                continue
            _, cid, bid = parts
            obj = _decode_json(value)
            if obj is not None:
                bubbles_by_composer.setdefault(cid, {})[bid] = (rowid, obj)

    results: list[dict[str, Any]] = []
    all_ids = sorted(set(composers.keys()) | set(bubbles_by_composer.keys()))
    for cid in all_ids:
        composer = composers.get(cid, {})
        bubble_map = bubbles_by_composer.get(cid, {})
        headers = composer.get("fullConversationHeadersOnly")
        ordered: list[dict[str, Any]] = []
        if isinstance(headers, list) and headers:
            seen: set[str] = set()
            for h in headers:
                bid = h.get("bubbleId") if isinstance(h, dict) else None
                if isinstance(bid, str) and bid in bubble_map:
                    ordered.append(bubble_map[bid][1])
                    seen.add(bid)
            # Append any remaining bubbles not listed in headers, in rowid order
            for bid, (_, obj) in sorted(bubble_map.items(), key=lambda kv: kv[1][0]):
                if bid not in seen:
                    ordered.append(obj)
        else:
            ordered = [obj for _, obj in sorted(bubble_map.values(), key=lambda kv: kv[0])]

        parsed = parse_cursor_composer(
            cid,
            composer,
            ordered,
            source_path=str(path),
            project=workspace_map.get(cid),
        )
        if parsed["turns"]:
            results.append(parsed)
    return results
