"""Read Antigravity 2.x conversation SQLite/protobuf records.

Field numbers are from the Step, CortexStepUserInput/PlannerResponse/Generic,
ChatToolCall and trajectory metadata descriptors shipped in Antigravity
2.28.2. Decode only known fields: executor prompts, context snapshots, model
signatures and arbitrary tool payloads must never become conversation text.
No running application or private API is required.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from source_utils import append_text, append_tool, local_path, new_turn, read_database
from tool_normalization import normalize_tool_call, retains_agent_result


ANTIGRAVITY_CONVERSATIONS_DIR = Path.home() / ".gemini/antigravity/conversations"


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise ValueError("Truncated protobuf varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError("Oversized protobuf varint")


def decode_fields(data: bytes) -> dict[int, list]:
    """Strict protobuf wire reader; never guess that a blob contains text."""
    result = {}
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        number, wire = key >> 3, key & 7
        if number == 0 or number > 536_870_911:
            raise ValueError("Invalid protobuf field number")
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire in {1, 2, 5}:
            if wire == 2:
                size, pos = _varint(data, pos)
            else:
                size = 8 if wire == 1 else 4
            if size > len(data) - pos:
                raise ValueError("Truncated protobuf field")
            value = data[pos:pos + size]
            pos += size
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire}")
        result.setdefault(number, []).append(value)
    return result


def _first(fields: dict, number: int, default=b""):
    return fields.get(number, [default])[0]


def _message(fields: dict, number: int) -> dict:
    value = _first(fields, number)
    if not isinstance(value, bytes):
        raise ValueError(f"Expected protobuf message at field {number}")
    return decode_fields(value)


def _text(fields: dict, number: int) -> str:
    value = _first(fields, number)
    if not isinstance(value, bytes):
        raise ValueError(f"Expected protobuf text at field {number}")
    return value.decode("utf-8")


def _timestamp(fields: dict, number: int = 1) -> str | None:
    stamp = _message(fields, number)
    seconds = _first(stamp, 1, 0)
    nanos = _first(stamp, 2, 0)
    if not seconds:
        return None
    return datetime.fromtimestamp(seconds + nanos / 1e9, timezone.utc).isoformat().replace("+00:00", "Z")


def load_conversation_metadata(source_dir: Path) -> dict[str, dict]:
    path = source_dir.parent / "conversation_summaries.db"
    if not path.is_file():
        return {}
    with read_database(path) as conn:
        return {r["conversation_id"]: dict(r) for r in conn.execute(
            "SELECT conversation_id,title,workspace_uris,parent_conversation_id,agent_name FROM conversation_summaries"
        )}


def _tool_call(raw: bytes) -> tuple[str, dict] | None:
    call = decode_fields(raw)
    name = _text(call, 2)
    if not name:
        return None
    tool = normalize_tool_call("antigravity", name, _text(call, 3))
    return (_text(call, 1), tool) if tool is not None else None


def parse_antigravity_steps(session_id: str, rows: list[dict], *, trajectory: bytes = b"", metadata: dict | None = None, source_path: str = "") -> dict:
    info = metadata or {}
    trajectory = decode_fields(trajectory)
    workspace = _message(trajectory, 1)
    uris = [_text({7: [v]}, 7) for v in trajectory.get(7, [])]
    if not uris and info.get("workspace_uris"):
        uris = json.loads(info["workspace_uris"])
    project = _text(workspace, 1) or (uris[0] if uris else None)
    parent = _text(trajectory, 5) or info.get("parent_conversation_id")
    meta = dict(
        session_id=f"antigravity:{session_id}", source="antigravity", source_path=source_path,
        project=local_path(project) if project else None,
        start_time=_timestamp(trajectory, 2), end_time=None, version=None,
        git_branch=_text(workspace, 4) or None, title=info.get("title"), summary=None,
        forked_from_id=f"antigravity:{parent}" if parent else None,
        originator="Antigravity", thread_source="subagent" if parent else "user",
        model=None, reasoning_effort=None,
    )
    turns = []
    current = None
    pending = {}
    for row in rows:
        if row.get("step_format", 0) != 0:
            raise ValueError(f"Unsupported Antigravity step format: {row['step_format']}")
        step = decode_fields(row["step_payload"])
        typ = _first(step, 1, 0)
        if typ != row["step_type"]:
            raise ValueError("Antigravity step type does not match its protobuf payload")
        step_meta = decode_fields(row["metadata"]) if row.get("metadata") else _message(step, 5)
        stamp = _timestamp(step_meta)
        meta["start_time"] = meta["start_time"] or stamp
        meta["end_time"] = _timestamp(step_meta, 8) or stamp or meta["end_time"]
        model_id = _first(step_meta, 11, 0)
        if model_id:
            # Preserve the actual enum ID; do not invent a marketing model name.
            meta["model"] = f"antigravity-model:{model_id}"
        if typ == 14:  # CortexStepUserInput
            payload = _message(step, 19)
            text = _text(payload, 2) or _text(payload, 1)
            if not text.strip():
                continue
            current = new_turn(stamp, text.strip())
            turns.append(current)
        elif typ == 15:  # CortexStepPlannerResponse
            payload = _message(step, 20)
            if current is None:
                current = new_turn(stamp)
                turns.append(current)
            append_text(current, _text(payload, 3) or _text(payload, 16), thinking=True)
            # modified_response duplicates response in ordinary records.
            append_text(current, _text(payload, 8) or _text(payload, 1))
            for call in payload.get(7, []):
                parsed = _tool_call(call)
                if parsed:
                    call_id, tool = parsed
                    append_tool(current, tool)
                    pending[call_id] = tool
        elif current is not None and 4 in step_meta:
            parsed = _tool_call(_first(step_meta, 4))
            if not parsed:
                continue
            call_id, tool = parsed
            existing = pending.get(call_id)
            if existing is None:
                existing = tool
                append_tool(current, existing)
                pending[call_id] = existing
            existing["is_error"] = bool(row.get("error_details")) or row.get("status") == 7
            if retains_agent_result(existing["tool_kind"]):
                generic_result = _message(_message(step, 140), 2)
                result = _text(generic_result, 1)
                if result:
                    existing["agent_result"] = result
        elif typ == 101 and current is not None:  # CortexStepSystemMessage
            payload = _message(step, 114)
            # task_notification is a background command result/progress event.
            # Real inter-agent messages retain content, without their envelope.
            if _text(payload, 3) not in {"agent_message", "subagent_message"}:
                continue
            message = _message(payload, 4)
            if _text(message, 4):
                tool = normalize_tool_call("antigravity", "agent_message", {"target": _text(message, 3)})
                tool["agent_result"] = _text(message, 4)
                append_tool(current, tool)
    return {"meta": meta, "turns": [t for t in turns if any(t[k] for k in ("user_text", "assistant_text", "thinking", "tools"))]}


def process_antigravity_database(path: Path, *, metadata: dict | None = None) -> dict:
    with read_database(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"steps", "trajectory_meta"} <= tables:
            raise ValueError(f"Unsupported Antigravity conversation schema: {path}")
        identity = conn.execute("SELECT cascade_id FROM trajectory_meta LIMIT 1").fetchone()
        if not identity or not identity[0]:
            raise ValueError(f"Missing Antigravity conversation identity: {path}")
        blob = conn.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone() if "trajectory_metadata_blob" in tables else None
        return parse_antigravity_steps(
            identity[0], [dict(r) for r in conn.execute("SELECT * FROM steps ORDER BY idx")],
            trajectory=blob[0] if blob else b"", metadata=(metadata or {}).get(identity[0], {}), source_path=str(path),
        )
