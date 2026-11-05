"""Synthetic protobuf fixtures using the native Antigravity 2.28.2 schema."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from antigravity_source import decode_fields, parse_antigravity_steps, process_antigravity_database


def vi(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128); value >>= 7
    return bytes(result) + bytes([value])


def pb(*fields):
    result = b""
    for number, value in fields:
        if isinstance(value, int):
            result += vi(number << 3) + vi(value)
        else:
            value = value.encode() if isinstance(value, str) else value
            result += vi((number << 3) | 2) + vi(len(value)) + value
    return result


def row(idx, typ, number, payload, *, call=None, status=3):
    metadata = pb((1, pb((1, 1793798800 + idx))), *((4, call),) if call else ())
    return dict(idx=idx, step_type=typ, status=status, metadata=metadata,
                step_payload=pb((1, typ), (4, status), (5, metadata), (number, payload)), step_format=0)


class AntigravitySourceTests(unittest.TestCase):
    def test_full_text_reasoning_tool_dedup_and_noise_cleaning(self):
        question, answer, thought = "中文问题" * 500, "原始回答" * 600, "完整思考" * 700
        call = pb((1, "tool-1"), (2, "read_file"), (3, json.dumps({"Path": "/work/源码.py"})))
        rows = [
            row(0, 14, 19, pb((2, question), (3, pb((1, question))), (4, "INJECTED_CONTEXT"))),
            row(1, 15, 20, pb((1, answer), (8, answer), (3, thought), (4, "MODEL_SIGNATURE"), (7, call))),
            row(2, 132, 140, pb((2, pb((1, "ORDINARY_TOOL_OUTPUT")))), call=call, status=7),
            row(3, 101, 114, pb((1, "SYSTEM_MESSAGE"), (3, "task_notification"), (4, pb((4, "BACKGROUND_JOB_OUTPUT"))))),
            row(4, 14, 19, pb((2, "unanswered request"))),
        ]
        metadata = {"title": "Native title"}
        trajectory = pb((2, pb((1, 1793798800))), (7, "file:///work/%E9%A1%B9%E7%9B%AE"))
        data = parse_antigravity_steps("same-id", rows, trajectory=trajectory, metadata=metadata)
        self.assertEqual(data["meta"]["session_id"], "antigravity:same-id")
        self.assertEqual(data["meta"]["project"], "/work/项目")
        self.assertEqual(data["meta"]["title"], "Native title")
        self.assertEqual(len(data["turns"]), 2)
        turn = data["turns"][0]
        self.assertEqual((turn["user_text"], turn["assistant_text"], turn["thinking"]), (question, answer, thought))
        self.assertEqual(len(turn["tools"]), 1)
        self.assertEqual(turn["tools"][0]["summary"], "/work/源码.py")
        self.assertTrue(turn["tools"][0]["is_error"])
        for noise in ["INJECTED_CONTEXT", "MODEL_SIGNATURE", "ORDINARY_TOOL_OUTPUT", "SYSTEM_MESSAGE", "BACKGROUND_JOB_OUTPUT"]:
            self.assertNotIn(noise, json.dumps(data))

    def test_subagent_prompt_and_result_are_full_and_unknown_fields_are_ignored(self):
        prompt, result = "task prompt " * 1000, "full agent result " * 1000
        call = pb((1, "a"), (2, "invoke_subagent"), (3, json.dumps({"Prompt": prompt})))
        rows = [row(0, 14, 19, pb((2, "delegate"))),
                row(1, 15, 20, pb((7, call), (999, "UNKNOWN_MODEL_METADATA"))),
                row(2, 132, 140, pb((2, pb((1, result)))), call=call)]
        data = parse_antigravity_steps("id", rows)
        tool = data["turns"][0]["tools"][0]
        self.assertEqual(tool["agent_prompt"], prompt)
        self.assertEqual(tool["agent_result"], result)
        self.assertNotIn("UNKNOWN_MODEL_METADATA", json.dumps(data))

    def test_runtime_system_text_never_starts_a_user_turn(self):
        data = parse_antigravity_steps("id", [row(0, 101, 114, pb((1, "runtime only")))])
        self.assertEqual(data["turns"], [])

    def test_reads_native_closed_wal_database_and_uses_cascade_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "filename-is-not-identity.db"
            db = sqlite3.connect(path)
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("CREATE TABLE trajectory_meta(cascade_id); CREATE TABLE steps(idx,step_type,status,metadata,step_payload,step_format);")
            db.execute("INSERT INTO trajectory_meta VALUES ('real-id')")
            r = row(0, 14, 19, pb((2, "local source")))
            db.execute("INSERT INTO steps VALUES (?,?,?,?,?,?)", tuple(r[k] for k in ("idx", "step_type", "status", "metadata", "step_payload", "step_format")))
            db.commit(); db.close()
            self.assertFalse(Path(str(path) + "-wal").exists())
            data = process_antigravity_database(path)
            self.assertEqual(data["meta"]["session_id"], "antigravity:real-id")
            self.assertEqual(data["turns"][0]["user_text"], "local source")

    def test_rejects_truncation_and_unsupported_formats_instead_of_string_scraping(self):
        for blob in [b"\x80", b"\x00", b"\x0a\xff\x01text", b"\x0f"]:
            with self.assertRaises(ValueError):
                decode_fields(blob)
        broken = row(0, 14, 19, pb((2, "request")))
        broken["step_format"] = 99
        with self.assertRaisesRegex(ValueError, "format"):
            parse_antigravity_steps("id", [broken])
        broken["step_format"] = 0
        broken["step_type"] = 15
        with self.assertRaisesRegex(ValueError, "type"):
            parse_antigravity_steps("id", [broken])

    def test_mcp_wrapper_retains_selected_arguments_not_result_or_unknown_parameters(self):
        call = pb((1, "mcp"), (2, "call_mcp_tool"), (3, json.dumps({"ServerName": "papers", "ToolName": "search", "Arguments": {"query": "boron", "unknown": "DROP_SECRET"}})))
        data = parse_antigravity_steps("id", [row(0, 14, 19, pb((2, "find"))), row(1, 15, 20, pb((7, call)))])
        tool = data["turns"][0]["tools"][0]
        self.assertEqual(tool["tool_name"], "call_mcp_tool")
        self.assertEqual(tool["tool_kind"], "mcp")
        self.assertIn("boron", tool["summary"])
        self.assertIn("papers/search", tool["summary"])
        self.assertNotIn("DROP_SECRET", json.dumps(data))
