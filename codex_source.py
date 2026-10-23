"""Parse Codex rollout JSONL files into the shared conversation model.

The rollout event stream is the conversation source of truth.  The Codex
state SQLite database is used only to enrich session metadata such as title,
thread source, and the current project path.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from tool_normalization import normalize_tool_call, retains_agent_result


CODEX_HOME = Path.home() / ".codex"
CODEX_SESSIONS_DIR = CODEX_HOME / "sessions"

_INJECTED_USER_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<collaboration_mode>",
    "<skills_instructions>",
)


def _normalize_path(value: str | None) -> str | None:
    if not value:
        return value
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def _text_content(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = (
            block.get("text")
            or block.get("input_text")
            or block.get("output_text")
        )
        if text:
            parts.append(str(text))
    return "\n".join(parts).strip()


def _is_injected_user_text(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in _INJECTED_USER_PREFIXES)


def _clean_user_text(text: str) -> str:
    """Remove Codex UI/runtime envelopes while preserving the user's request."""
    text = text.strip()
    request_marker = "## My request for Codex:"
    if "# Response annotations:" in text and request_marker in text:
        text = text.split(request_marker, 1)[1].strip()
    return "" if _is_injected_user_text(text) else text


def _output_is_error(output, status: str | None = None) -> bool:
    if status in {"failed", "error"}:
        return True
    if not isinstance(output, str):
        return False
    lowered = output.lower()
    if '"is_error":true' in lowered or '"success":false' in lowered:
        return True
    try:
        decoded = json.loads(output)
    except json.JSONDecodeError:
        return False
    if not isinstance(decoded, dict):
        return False
    if decoded.get("is_error") is True or decoded.get("success") is False:
        return True
    exit_code = decoded.get("exit_code")
    return isinstance(exit_code, int) and exit_code != 0


def _new_turn(timestamp: str | None, user_text: str) -> dict:
    return {
        "timestamp": timestamp,
        "user_text": user_text,
        "assistant_text": "",
        "thinking": "",
        "tools": [],
        "blocks": [],
    }


def _append_text(turn: dict, text: str, phase: str | None = None) -> None:
    text = text.strip()
    if not text:
        return
    if any(
        block.get("type") == "text" and block.get("text") == text
        for block in turn["blocks"]
    ):
        return
    block = {"type": "text", "text": text}
    if phase:
        block["phase"] = phase
    turn["blocks"].append(block)
    if turn["assistant_text"]:
        turn["assistant_text"] += "\n" + text
    else:
        turn["assistant_text"] = text


def _append_thinking(turn: dict, text: str) -> None:
    text = text.strip()
    if not text:
        return
    existing = turn["thinking"].splitlines()
    if existing and existing[-1] == text:
        return
    if turn["thinking"]:
        turn["thinking"] += "\n" + text
    else:
        turn["thinking"] = text


def _tool_call(payload: dict, line_number: int) -> tuple[str, dict] | None:
    payload_type = payload.get("type", "")
    if payload_type == "function_call":
        name = payload.get("name", "")
        raw_arguments = payload.get("arguments")
        call_id = payload.get("call_id") or f"function:{line_number}"
    elif payload_type == "custom_tool_call":
        name = payload.get("name", "")
        raw_arguments = payload.get("input")
        call_id = payload.get("call_id") or f"custom:{line_number}"
    elif payload_type == "web_search_call":
        name = "web_search"
        raw_arguments = payload.get("action")
        call_id = payload.get("call_id") or payload.get("id") or f"web:{line_number}"
    elif payload_type == "tool_search_call":
        name = "tool_search"
        raw_arguments = payload.get("arguments")
        call_id = payload.get("call_id") or f"tool-search:{line_number}"
    elif payload_type == "image_generation_call":
        name = "image_generation"
        raw_arguments = {"prompt": payload.get("revised_prompt", "")}
        call_id = payload.get("id") or f"image:{line_number}"
    else:
        return None

    tool = normalize_tool_call(
        "codex",
        str(name),
        raw_arguments,
        namespace=payload.get("namespace"),
    )
    if tool is None:
        return None
    tool["_tool_use_id"] = str(call_id)
    tool["is_error"] = payload.get("status") in {"failed", "error"}
    return str(call_id), tool


def _tool_output(payload: dict) -> tuple[str, object, str | None] | None:
    payload_type = payload.get("type", "")
    if payload_type not in {
        "function_call_output",
        "custom_tool_call_output",
        "tool_search_output",
    }:
        return None
    call_id = payload.get("call_id")
    if not call_id:
        return None
    output = payload.get("output")
    if output is None and payload_type == "tool_search_output":
        output = json.dumps(payload.get("tools", []), ensure_ascii=False)
    return str(call_id), output, payload.get("status")


def load_thread_metadata(state_db: Path | None) -> dict[str, dict]:
    """Load optional Codex sidebar metadata without treating it as message data."""
    if state_db is None or not state_db.is_file():
        return {}

    conn = sqlite3.connect(
        f"file:{state_db.resolve().as_posix()}?mode=ro",
        uri=True,
    )
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
        ).fetchone()
        if not table:
            return {}
        available = {
            row[1] for row in conn.execute("PRAGMA table_info(threads)")
        }
        wanted = [
            "id",
            "cwd",
            "title",
            "first_user_message",
            "git_branch",
            "cli_version",
            "model",
            "reasoning_effort",
            "thread_source",
            "source",
        ]
        columns = [column for column in wanted if column in available]
        if "id" not in columns:
            return {}
        rows = conn.execute(
            f"SELECT {', '.join(columns)} FROM threads"
        ).fetchall()
        return {
            row[0]: dict(zip(columns, row))
            for row in rows
        }
    finally:
        conn.close()


def discover_state_db(codex_home: Path = CODEX_HOME) -> Path | None:
    candidates = sorted(
        codex_home.glob("state_*.sqlite"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _read_records(path: Path) -> list[dict]:
    records = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{path}:{line_number}: invalid JSON: {exc}"
                ) from exc
            record["_line_number"] = line_number
            records.append(record)
    return records


def parse_codex_rollout(
    records: list[dict],
    *,
    source_path: Path | None = None,
    thread_metadata: dict[str, dict] | None = None,
) -> dict | None:
    """Parse one rollout into the shared ``{meta, turns}`` representation."""
    first_meta = next(
        (
            record.get("payload", {})
            for record in records
            if record.get("type") == "session_meta"
        ),
        None,
    )
    if not isinstance(first_meta, dict):
        return None

    # ``id`` identifies this rollout.  Agent/sub-thread rollouts may also
    # carry ``session_id``, but that value is the root task's grouping ID and
    # is therefore shared by many distinct rollout files.
    session_id = first_meta.get("id") or first_meta.get("session_id")
    if not session_id:
        return None
    state = (thread_metadata or {}).get(str(session_id), {})

    git = first_meta.get("git")
    if not isinstance(git, dict):
        git = {}

    meta = {
        "session_id": str(session_id),
        "project": _normalize_path(first_meta.get("cwd") or state.get("cwd")),
        "start_time": first_meta.get("timestamp"),
        "end_time": first_meta.get("timestamp"),
        "version": first_meta.get("cli_version") or state.get("cli_version"),
        "git_branch": git.get("branch") or state.get("git_branch"),
        "summary": state.get("title") or None,
        "source": "codex",
        "source_path": str(source_path) if source_path else None,
        "forked_from_id": first_meta.get("forked_from_id"),
        "originator": first_meta.get("originator"),
        "title": state.get("title") or None,
        "thread_source": (
            first_meta.get("thread_source")
            or state.get("thread_source")
            or "user"
        ),
        "model": state.get("model"),
        "reasoning_effort": state.get("reasoning_effort"),
    }

    has_user_events = any(
        record.get("type") == "event_msg"
        and record.get("payload", {}).get("type") == "user_message"
        for record in records
    )
    has_agent_events = any(
        record.get("type") == "event_msg"
        and record.get("payload", {}).get("type") == "agent_message"
        for record in records
    )

    turns: list[dict] = []
    current_turn: dict | None = None
    pending_tools: dict[str, dict] = {}

    def finish_turn() -> None:
        nonlocal current_turn, pending_tools
        if current_turn is not None:
            if (
                current_turn["user_text"]
                or current_turn["assistant_text"]
                or current_turn["thinking"]
                or current_turn["tools"]
            ):
                turns.append(current_turn)
        current_turn = None
        pending_tools = {}

    for record in records:
        timestamp = record.get("timestamp")
        if timestamp:
            if not meta["start_time"]:
                meta["start_time"] = timestamp
            meta["end_time"] = timestamp

        record_type = record.get("type")
        payload = record.get("payload", {})
        if not isinstance(payload, dict):
            continue

        if record_type == "turn_context":
            meta["project"] = _normalize_path(
                meta["project"] or payload.get("cwd")
            )
            meta["model"] = meta["model"] or payload.get("model")
            meta["reasoning_effort"] = (
                meta["reasoning_effort"] or payload.get("effort")
            )
            continue

        if record_type == "event_msg":
            event_type = payload.get("type")
            if event_type == "user_message":
                user_text = _clean_user_text(
                    str(payload.get("message") or "")
                )
                if not user_text:
                    continue
                finish_turn()
                current_turn = _new_turn(
                    timestamp,
                    user_text,
                )
            elif event_type == "agent_message" and current_turn is not None:
                _append_text(
                    current_turn,
                    str(payload.get("message") or ""),
                    payload.get("phase"),
                )
            elif event_type == "agent_reasoning" and current_turn is not None:
                _append_thinking(
                    current_turn,
                    str(payload.get("text") or ""),
                )
            elif event_type == "task_complete" and current_turn is not None:
                if not current_turn["assistant_text"]:
                    _append_text(
                        current_turn,
                        str(payload.get("last_agent_message") or ""),
                        "final_answer",
                    )
            elif event_type == "thread_rolled_back":
                finish_turn()
                count = payload.get("num_turns", 0)
                if isinstance(count, int) and count > 0:
                    del turns[max(0, len(turns) - count):]
            continue

        if record_type != "response_item":
            continue

        payload_type = payload.get("type")
        if (
            payload_type == "message"
            and payload.get("role") == "user"
            and not has_user_events
        ):
            text = _clean_user_text(_text_content(payload.get("content")))
            if text:
                finish_turn()
                current_turn = _new_turn(timestamp, text)
            continue

        if (
            payload_type == "message"
            and payload.get("role") == "assistant"
            and not has_agent_events
            and current_turn is not None
        ):
            _append_text(
                current_turn,
                _text_content(payload.get("content")),
                payload.get("phase"),
            )
            continue

        if current_turn is None:
            continue

        call = _tool_call(payload, record.get("_line_number", 0))
        if call is not None:
            call_id, tool = call
            current_turn["tools"].append(tool)
            current_turn["blocks"].append(
                {
                    "type": "tool_use",
                    "tool_name": tool["tool_name"],
                    "tool_kind": tool["tool_kind"],
                    "summary": tool["summary"],
                }
            )
            pending_tools[call_id] = tool
            continue

        output = _tool_output(payload)
        if output is not None:
            call_id, raw_output, status = output
            tool = pending_tools.get(call_id)
            if tool is None:
                continue
            tool["is_error"] = tool["is_error"] or _output_is_error(
                raw_output,
                status,
            )
            if retains_agent_result(tool["tool_kind"]) and raw_output:
                tool["agent_result"] = (
                    raw_output
                    if isinstance(raw_output, str)
                    else json.dumps(raw_output, ensure_ascii=False)
                )

    finish_turn()

    if not meta["summary"]:
        meta["summary"] = (
            state.get("first_user_message")
            or next(
                (
                    turn["user_text"][:200]
                    for turn in turns
                    if turn["user_text"]
                ),
                None,
            )
        )

    return {"meta": meta, "turns": turns}


def process_codex_file(
    path: Path,
    *,
    thread_metadata: dict[str, dict] | None = None,
) -> dict | None:
    return parse_codex_rollout(
        _read_records(path),
        source_path=path,
        thread_metadata=thread_metadata,
    )


def discover_codex_sessions(
    source_dir: Path,
    *,
    project_filter: str | None = None,
    session_filter: str | None = None,
    thread_metadata: dict[str, dict] | None = None,
) -> list[Path]:
    files = []
    project_filter_lower = (
        project_filter.lower() if project_filter else None
    )
    for path in sorted(source_dir.rglob("rollout-*.jsonl")):
        if session_filter and session_filter not in path.stem:
            continue
        if project_filter_lower:
            session_id = path.stem.rsplit("-", 5)[-5:]
            session_id = "-".join(session_id)
            state = (thread_metadata or {}).get(session_id, {})
            project = _normalize_path(state.get("cwd")) or ""
            if not project:
                with path.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        record = json.loads(line)
                        if record.get("type") == "session_meta":
                            payload = record.get("payload", {})
                            project = _normalize_path(payload.get("cwd")) or ""
                            break
            if project_filter_lower not in project.lower():
                continue
        files.append(path)
    return files
