"""OpenCode v2 session messages and v1 SQLite message/part adapters."""

from __future__ import annotations

import json
import os
from pathlib import Path

from source_utils import append_text, append_tool, new_turn, read_database, timestamp_ms
from tool_normalization import normalize_tool_call, retains_agent_result


def default_database() -> Path:
    if os.environ.get("OPENCODE_DB"):
        return Path(os.environ["OPENCODE_DB"]).expanduser()
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "opencode/opencode.db"


OPENCODE_DB = default_database()


def _json(value, default=None):
    if value is None:
        return {} if default is None else default
    return json.loads(value) if isinstance(value, str) else value


def _result_text(state: dict) -> str:
    if isinstance(state.get("output"), str):
        return state["output"]
    return "\n".join(
        block.get("text", "") for block in state.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    )


def parse_opencode_session(session: dict, messages: list[dict], source_path: str = "") -> dict:
    raw_id = session["id"]
    parent = session.get("parent_id") or session.get("parentID") or session.get("fork_session_id")
    model = _json(session.get("model"))
    meta = dict(
        session_id=f"opencode:{raw_id}", source="opencode", source_path=source_path,
        project=session.get("directory"), start_time=timestamp_ms(session.get("time_created")),
        end_time=timestamp_ms(session.get("time_updated")), version=session.get("version"),
        git_branch=None, summary=None, title=session.get("title"),
        forked_from_id=f"opencode:{parent}" if parent else None, originator="OpenCode",
        thread_source="subagent" if session.get("parent_id") or session.get("parentID") else "user",
        model=model.get("id") or model.get("modelID"), reasoning_effort=model.get("variant"),
    )
    turns = []
    current = None
    for message in messages:
        typ = message.get("type") or message.get("role")
        timestamp = timestamp_ms(message.get("time_created") or message.get("time", {}).get("created"))
        if typ == "user":
            parts = message.get("content", [])
            # v2 text can append UI quote/reference envelopes. displayText is
            # the actual authored message, including long pasted documents.
            display = message.get("metadata", {}).get("displayText")
            text = display if isinstance(display, str) else message.get("text")
            if text is None:
                text = "\n".join(p.get("text", "") for p in parts
                                 if p.get("type") == "text" and not p.get("synthetic") and not p.get("ignored"))
            if not text.strip():
                continue
            current = new_turn(timestamp, text.strip())
            turns.append(current)
        elif typ == "assistant":
            # v1 compaction summaries are stored as assistant messages; retain
            # the original messages, not this generated replay of them.
            if message.get("summary") is True:
                continue
            if current is None:
                current = new_turn(timestamp)
                turns.append(current)
            model = message.get("model") or {}
            if not isinstance(model, dict):
                model = {}
            meta["model"] = model.get("id") or model.get("modelID") or message.get("modelID") or meta["model"]
            meta["reasoning_effort"] = model.get("variant") or meta["reasoning_effort"]
            for part in message.get("content", []):
                kind = part.get("type")
                if kind in {"text", "reasoning"}:
                    append_text(current, part.get("text", ""), thinking=kind == "reasoning")
                elif kind == "tool":
                    name = part.get("name") or part.get("tool") or ""
                    state = part.get("state", {})
                    tool = normalize_tool_call("opencode", name, state.get("input", {}))
                    if tool is None:
                        continue
                    tool["is_error"] = state.get("status") in {"error", "failed"}
                    if retains_agent_result(tool["tool_kind"]):
                        tool["agent_result"] = _result_text(state) or None
                    append_tool(current, tool)
        elif typ == "synthetic" and current is not None:
            metadata = message.get("metadata", {})
            if metadata.get("source") != "subagent":
                continue
            # These messages carry the full async subagent result, whereas
            # the original tool result may only contain a job/session ID.
            tool = normalize_tool_call("opencode", "subagent_result", {"description": message.get("description", "")})
            tool["agent_result"] = message.get("text") or None
            tool["is_error"] = metadata.get("state") in {"error", "failed"}
            append_tool(current, tool)
        # system, idle, compaction, model-switch and progress events are noise.
    turns = [t for t in turns if any(t[k] for k in ("user_text", "assistant_text", "thinking", "tools"))]
    return {"meta": meta, "turns": turns}


def process_opencode_database(path: Path) -> list[dict]:
    """Read only conversation tables, including all archived/child sessions."""
    with read_database(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"session_v2", "session_message"} <= tables:
            sessions = [dict(r) for r in conn.execute("SELECT * FROM session_v2 ORDER BY time_created,id")]
            streamed_parts = {}
            if "session_part" in tables:
                for row in conn.execute("SELECT message_id,ordinal,type,data FROM session_part ORDER BY message_id,ordinal"):
                    part = _json(row["data"])
                    part.setdefault("type", row["type"])
                    streamed_parts.setdefault(row["message_id"], {})[row["ordinal"]] = part
            grouped = {}
            for row in conn.execute("SELECT id,session_id,type,time_created,data FROM session_message ORDER BY session_id,seq,id"):
                message = _json(row["data"])
                message.update(id=row["id"], type=row["type"], time_created=row["time_created"])
                if row["id"] in streamed_parts:
                    # In-progress v2 messages can keep their latest content in
                    # session_part. Overlay by ordinal to avoid duplicate text.
                    content = dict(enumerate(message.get("content", [])))
                    content.update(streamed_parts[row["id"]])
                    message["content"] = [part for _, part in sorted(content.items())]
                grouped.setdefault(row["session_id"], []).append(message)
        elif {"session", "message", "part"} <= tables:
            sessions = [dict(r) for r in conn.execute("SELECT * FROM session ORDER BY time_created,id")]
            parts = {}
            for row in conn.execute("SELECT message_id,data FROM part ORDER BY time_created,id"):
                parts.setdefault(row["message_id"], []).append(_json(row["data"]))
            grouped = {}
            for row in conn.execute("SELECT id,session_id,time_created,data FROM message ORDER BY time_created,id"):
                message = _json(row["data"])
                message.update(id=row["id"], time_created=row["time_created"], content=parts.get(row["id"], []))
                grouped.setdefault(row["session_id"], []).append(message)
        else:
            raise ValueError(f"Unsupported OpenCode conversation schema: {path}")
        return [parse_opencode_session(s, grouped.get(s["id"], []), str(path)) for s in sessions]
