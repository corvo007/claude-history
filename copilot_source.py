"""GitHub Copilot Chat (VS Code / VS Code Insiders) conversation history adapter.

Reads VS Code's local chat session files:
- ``<User>/workspaceStorage/<hash>/chatSessions/*.{jsonl,json}``
- ``<User>/globalStorage/emptyWindowChatSessions/*.{jsonl,json}``

Supports both modern append-only JSONL mutation logs (``kind: 0`` snapshot,
``kind: 1`` set path ``k``, ``kind: 2`` append/splice array at path ``k``)
and legacy monolithic ``.json`` session files.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

from source_utils import append_text, append_tool, local_path, new_turn, timestamp_ms
from tool_normalization import normalize_tool_call


def default_vscode_user_dirs() -> list[Path]:
    if os.environ.get("COPILOT_CHAT_DIR"):
        return [Path(os.environ["COPILOT_CHAT_DIR"]).expanduser()]
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return [base / product / "User" for product in ("Code", "Code - Insiders")]


def discover_copilot_sessions(roots: list[Path] | Path) -> list[Path]:
    """Find Copilot Chat session files under VS Code User dirs or a custom directory."""
    if isinstance(roots, Path):
        roots = [roots]
    by_stem: dict[tuple[Path, str], Path] = {}
    for root in roots:
        if not root.is_dir():
            continue
        candidates: list[Path] = []
        ws_storage = root / "workspaceStorage"
        if ws_storage.is_dir():
            candidates.extend(sorted(ws_storage.glob("*/chatSessions/*.json")))
            candidates.extend(sorted(ws_storage.glob("*/chatSessions/*.jsonl")))
        empty_dir = root / "globalStorage" / "emptyWindowChatSessions"
        if empty_dir.is_dir():
            candidates.extend(sorted(empty_dir.glob("*.json")))
            candidates.extend(sorted(empty_dir.glob("*.jsonl")))
        # Only scan root directly when the caller pointed straight at a chatSessions dir
        if not ws_storage.is_dir() and not empty_dir.is_dir():
            candidates.extend(sorted(root.glob("*.json")))
            candidates.extend(sorted(root.glob("*.jsonl")))
        for path in candidates:
            if not path.is_file():
                continue
            key = (path.parent, path.stem)
            if key not in by_stem or path.suffix == ".jsonl":
                by_stem[key] = path
    return sorted(by_stem.values())


def _set_by_path(state: dict[str, Any], path: list[Any], value: Any) -> None:
    if not path:
        return
    cur: Any = state
    for idx, key in enumerate(path[:-1]):
        next_key = path[idx + 1]
        if isinstance(cur, dict):
            if key not in cur or cur[key] is None:
                cur[key] = [] if isinstance(next_key, int) else {}
            cur = cur[key]
        elif isinstance(cur, list) and isinstance(key, int):
            while len(cur) <= key:
                cur.append([] if isinstance(next_key, int) else {})
            cur = cur[key]
        else:
            return
    last = path[-1]
    if isinstance(cur, dict):
        cur[last] = value
    elif isinstance(cur, list) and isinstance(last, int):
        while len(cur) <= last:
            cur.append(None)
        cur[last] = value


def _splice_by_path(state: dict[str, Any], path: list[Any], value: Any, index: int | None) -> None:
    if not path:
        return
    cur: Any = state
    for idx, key in enumerate(path):
        is_last = idx == len(path) - 1
        if isinstance(cur, dict):
            if key not in cur or cur[key] is None:
                cur[key] = [] if is_last else ({} if not isinstance(path[idx + 1], int) else [])
            cur = cur[key]
        elif isinstance(cur, list) and isinstance(key, int):
            while len(cur) <= key:
                cur.append([] if is_last else {})
            cur = cur[key]
        else:
            return
    if not isinstance(cur, list):
        return
    items = value if isinstance(value, list) else ([value] if value is not None else [])
    if isinstance(index, int) and 0 <= index <= len(cur):
        cur[index:] = items
    else:
        cur.extend(items)


def load_copilot_session(path: Path) -> dict[str, Any] | None:
    if path.suffix == ".json":
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    state: dict[str, Any] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("kind")
        if kind == 0 and isinstance(rec.get("v"), dict):
            state = rec["v"]
        elif kind == 1 and isinstance(rec.get("k"), list):
            _set_by_path(state, rec["k"], rec.get("v"))
        elif kind == 2 and isinstance(rec.get("k"), list):
            _splice_by_path(state, rec["k"], rec.get("v"), rec.get("i"))
    return state or None


def _resolve_workspace_project(path: Path) -> str | None:
    # .../workspaceStorage/<hash>/chatSessions/<id>.jsonl -> sibling workspace.json
    if path.parent.name != "chatSessions":
        return None
    ws_json = path.parent.parent / "workspace.json"
    if not ws_json.is_file():
        return None
    try:
        meta = json.loads(ws_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    uri = meta.get("folder") or meta.get("workspace")
    return local_path(uri.strip()) if isinstance(uri, str) and uri.strip() else None


def _extract_markdown_value(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        inner = val.get("value")
        return inner.strip() if isinstance(inner, str) else ""
    return ""


def parse_copilot_session(
    state: dict[str, Any],
    *,
    source_path: str = "",
    project: str | None = None,
) -> dict[str, Any]:
    raw_id = str(state.get("sessionId") or Path(source_path).stem)
    turns: list[dict[str, Any]] = []
    timestamps: list[str] = []
    model: str | None = None

    input_state = state.get("inputState") if isinstance(state.get("inputState"), dict) else {}
    sel_model = input_state.get("selectedModel") if isinstance(input_state.get("selectedModel"), dict) else {}
    if isinstance(sel_model.get("identifier"), str):
        model = sel_model["identifier"]

    for req in state.get("requests") or []:
        if not isinstance(req, dict):
            continue
        msg = req.get("message")
        user_text = ""
        if isinstance(msg, dict):
            user_text = str(msg.get("text") or "").strip()
        elif isinstance(msg, str):
            user_text = msg.strip()

        req_ts = req.get("timestamp")
        ts = timestamp_ms(req_ts) if isinstance(req_ts, (int, float)) else None
        if ts:
            timestamps.append(ts)
        if not model and isinstance(req.get("modelId"), str):
            model = req["modelId"]

        turn = new_turn(ts, user_text)
        response_parts = req.get("response")
        if isinstance(response_parts, list):
            for part in response_parts:
                if not isinstance(part, dict):
                    continue
                pkind = part.get("kind")
                if pkind is None:
                    text = _extract_markdown_value(part.get("value"))
                    append_text(turn, text)
                elif pkind == "thinking":
                    text = _extract_markdown_value(part.get("value"))
                    append_text(turn, text, thinking=True)
                elif pkind == "toolInvocationSerialized":
                    tool_id = str(part.get("toolId") or part.get("toolName") or "tool")
                    inv_msg = _extract_markdown_value(
                        part.get("pastTenseMessage") or part.get("invocationMessage")
                    )
                    args: dict[str, Any] = {}
                    if inv_msg:
                        args["description"] = inv_msg
                    tool = normalize_tool_call("copilot", tool_id, args)
                    if tool:
                        if inv_msg and not tool["summary"]:
                            tool["summary"] = inv_msg[:300]
                        tool["is_error"] = bool(part.get("isError"))
                        append_tool(turn, tool)
                elif pkind == "textEditGroup":
                    uri = part.get("uri")
                    fpath = ""
                    if isinstance(uri, dict):
                        fpath = str(uri.get("fsPath") or uri.get("path") or "")
                    elif isinstance(uri, str):
                        fpath = local_path(uri)
                    if fpath:
                        tool = normalize_tool_call("copilot", "edit_file", {"file_path": fpath})
                        if tool:
                            append_tool(turn, tool)

        if turn["user_text"] or turn["assistant_text"] or turn["thinking"] or turn["tools"]:
            turns.append(turn)

    created = state.get("creationDate")
    start_time = (
        timestamp_ms(created) if isinstance(created, (int, float))
        else (timestamps[0] if timestamps else None)
    )
    end_time = timestamps[-1] if timestamps else start_time
    title = str(state.get("customTitle") or "").strip() or None

    meta = dict(
        session_id=f"copilot:{raw_id}",
        source="copilot",
        source_path=source_path,
        project=project,
        start_time=start_time,
        end_time=end_time,
        version=str(state.get("version")) if state.get("version") is not None else None,
        git_branch=None,
        summary=title,
        forked_from_id=None,
        originator="GitHub Copilot",
        title=title,
        thread_source=state.get("initialLocation"),
        model=model,
        reasoning_effort=None,
    )
    return {"meta": meta, "turns": turns}


def process_copilot_file(path: Path) -> dict[str, Any] | None:
    state = load_copilot_session(path)
    if not state:
        return None
    project = _resolve_workspace_project(path)
    return parse_copilot_session(state, source_path=str(path), project=project)
