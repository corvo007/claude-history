"""Tests for Gemini CLI, Cursor, GitHub Copilot Chat, and Cline/Roo/Kilo adapters."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from clean import init_db, write_session
from cline_source import (
    discover_cline_tasks,
    load_task_history_index,
    process_cline_file,
)
from copilot_source import discover_copilot_sessions, process_copilot_file
from cursor_source import process_cursor_database
from gemini_source import discover_gemini_sessions, process_gemini_file
from search import unified_search
from source_utils import SOURCES, normalize_source


class GeminiSourceTests(unittest.TestCase):
    def test_jsonl_patches_rewind_thoughts_and_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "abc123"
            chats = proj_dir / "chats"
            chats.mkdir(parents=True)
            (proj_dir / ".project_root").write_text("/work/demo-app\n", encoding="utf-8")

            # Legacy .json with same stem should be shadowed by .jsonl
            (chats / "session-2026-06-01-a1.json").write_text("{}", encoding="utf-8")
            jsonl = chats / "session-2026-06-01-a1.jsonl"
            lines = [
                {
                    "sessionId": "gem-1",
                    "projectHash": "abc123",
                    "startTime": "2026-06-01T10:00:00Z",
                    "lastUpdated": "2026-06-01T10:05:00Z",
                },
                {
                    "id": "m1",
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:01Z",
                    "content": [{"text": "Refactor the auth middleware"}],
                },
                {
                    "id": "m2",
                    "type": "gemini",
                    "timestamp": "2026-06-01T10:00:10Z",
                    "model": "gemini-2.5-pro",
                    "thoughts": [{"subject": "Plan", "description": "Inspect middleware first", "timestamp": "2026-06-01T10:00:05Z"}],
                    "content": "Initial draft",
                    "toolCalls": [
                        {"id": "tc1", "name": "run_shell_command", "args": {"command": "pytest"}, "status": "success", "timestamp": "2026-06-01T10:00:08Z"},
                    ],
                },
                {"$patch": {"id": "m2", "content": "Refactored auth middleware cleanly."}},
                {"id": "m3", "type": "user", "timestamp": "2026-06-01T10:01:00Z", "content": "discard me"},
                {"$rewindTo": "m2"},
                {"$set": {"summary": "Auth middleware refactor", "lastUpdated": "2026-06-01T10:06:00Z"}},
            ]
            jsonl.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            discovered = discover_gemini_sessions(root)
            self.assertEqual(discovered, [jsonl])

            data = process_gemini_file(jsonl)
            self.assertIsNotNone(data)
            self.assertEqual(data["meta"]["session_id"], "gemini:gem-1")
            self.assertEqual(data["meta"]["project"], "/work/demo-app")
            self.assertEqual(data["meta"]["model"], "gemini-2.5-pro")
            self.assertEqual(data["meta"]["summary"], "Auth middleware refactor")
            self.assertEqual(len(data["turns"]), 1)
            turn = data["turns"][0]
            self.assertEqual(turn["user_text"], "Refactor the auth middleware")
            self.assertEqual(turn["assistant_text"], "Refactored auth middleware cleanly.")
            self.assertIn("Inspect middleware first", turn["thinking"])
            self.assertEqual(turn["tools"][0]["tool_kind"], "command")


class CursorSourceTests(unittest.TestCase):
    def test_cursor_disk_kv_ordering_thinking_and_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.vscdb"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
            conn.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE, value BLOB)")

            headers = {
                "allComposers": [
                    {
                        "composerId": "comp-1",
                        "workspaceIdentifier": {"uri": "file:///work/cursor-proj"},
                    }
                ]
            }
            conn.execute(
                "INSERT INTO ItemTable VALUES (?, ?)",
                ("composer.composerHeaders", json.dumps(headers)),
            )

            composer_data = {
                "_v": 3,
                "name": "Fix SQLite WAL lock",
                "createdAt": 1750000000000,
                "lastUpdatedAt": 1750000060000,
                "unifiedMode": "agent",
                "modelConfig": {"modelName": "claude-sonnet-4"},
                "fullConversationHeadersOnly": [
                    {"bubbleId": "b1", "type": 1},
                    {"bubbleId": "b2", "type": 2},
                    {"bubbleId": "b3", "type": 2},
                ],
            }
            # Insert out of order to verify fullConversationHeadersOnly ordering
            conn.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("bubbleId:comp-1:b3", json.dumps({
                    "type": 2,
                    "text": "Switched to read-only WAL snapshot.",
                    "toolFormerData": {
                        "name": "edit_file",
                        "rawArgs": json.dumps({"target_file": "db.py"}),
                        "status": "completed",
                    },
                })),
            )
            conn.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("bubbleId:comp-1:b2", json.dumps({
                    "type": 2,
                    "text": "",
                    "thinking": {"text": "Check how SQLite handles WAL readers"},
                })),
            )
            conn.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("bubbleId:comp-1:b1", json.dumps({
                    "type": 1,
                    "text": "Why does state.vscdb lock?",
                    "createdAt": 1750000001000,
                })),
            )
            conn.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("composerData:comp-1", json.dumps(composer_data)),
            )
            conn.commit()
            conn.close()

            sessions = process_cursor_database(db)
            self.assertEqual(len(sessions), 1)
            s = sessions[0]
            self.assertEqual(s["meta"]["session_id"], "cursor:comp-1")
            self.assertEqual(s["meta"]["project"], "/work/cursor-proj")
            self.assertEqual(s["meta"]["title"], "Fix SQLite WAL lock")
            self.assertEqual(len(s["turns"]), 1)
            t = s["turns"][0]
            self.assertEqual(t["user_text"], "Why does state.vscdb lock?")
            self.assertEqual(t["assistant_text"], "Switched to read-only WAL snapshot.")
            self.assertIn("SQLite handles WAL", t["thinking"])
            self.assertEqual(t["tools"][0]["tool_kind"], "file_change")
            self.assertIn("db.py", t["tools"][0]["summary"])

    def test_missing_table_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "bad.vscdb"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE other (k TEXT)")
            conn.close()
            with self.assertRaises(ValueError):
                process_cursor_database(db)


class CopilotSourceTests(unittest.TestCase):
    def test_jsonl_mutation_log_and_workspace_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "Code" / "User"
            ws_dir = user_dir / "workspaceStorage" / "hash123"
            chat_dir = ws_dir / "chatSessions"
            chat_dir.mkdir(parents=True)
            (ws_dir / "workspace.json").write_text(
                json.dumps({"folder": "file:///work/copilot-app"}),
                encoding="utf-8",
            )

            session_file = chat_dir / "sess-1.jsonl"
            lines = [
                {
                    "kind": 0,
                    "v": {
                        "version": 3,
                        "sessionId": "sess-1",
                        "creationDate": 1750000000000,
                        "requests": [],
                    },
                },
                {"kind": 1, "k": ["customTitle"], "v": "Debug Docker build"},
                {
                    "kind": 2,
                    "k": ["requests"],
                    "v": [
                        {
                            "timestamp": 1750000005000,
                            "modelId": "copilot/gpt-5",
                            "message": {"text": "Why is Docker cache invalidated?"},
                            "response": [
                                {"kind": "thinking", "value": "Inspect Dockerfile COPY order"},
                                {"value": "Move COPY package.json before COPY ."},
                                {
                                    "kind": "toolInvocationSerialized",
                                    "toolId": "copilot_readFile",
                                    "pastTenseMessage": {"value": "Read Dockerfile"},
                                },
                                {
                                    "kind": "textEditGroup",
                                    "uri": {"fsPath": "/work/copilot-app/Dockerfile"},
                                },
                            ],
                        }
                    ],
                },
            ]
            session_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            discovered = discover_copilot_sessions(user_dir)
            self.assertEqual(discovered, [session_file])

            data = process_copilot_file(session_file)
            self.assertIsNotNone(data)
            self.assertEqual(data["meta"]["session_id"], "copilot:sess-1")
            self.assertEqual(data["meta"]["project"], "/work/copilot-app")
            self.assertEqual(data["meta"]["title"], "Debug Docker build")
            self.assertEqual(len(data["turns"]), 1)
            t = data["turns"][0]
            self.assertEqual(t["user_text"], "Why is Docker cache invalidated?")
            self.assertIn("COPY package.json", t["assistant_text"])
            self.assertIn("Dockerfile COPY order", t["thinking"])
            self.assertEqual(len(t["tools"]), 2)
            self.assertEqual(t["tools"][0]["tool_kind"], "file_read")
            self.assertEqual(t["tools"][1]["tool_kind"], "file_change")


class ClineFamilySourceTests(unittest.TestCase):
    def test_cline_roo_kilo_parsing_and_noise_stripping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "rooveterinaryinc.roo-cline"
            (root / "state").mkdir(parents=True)
            task_dir = root / "tasks" / "1750000000000"
            task_dir.mkdir(parents=True)

            (root / "state" / "taskHistory.json").write_text(
                json.dumps([
                    {
                        "id": "1750000000000",
                        "ts": 1750000000000,
                        "task": "Migrate API to FastAPI",
                        "workspace": "/work/backend",
                        "mode": "code",
                        "parentTaskId": "1749999999000",
                    }
                ]),
                encoding="utf-8",
            )

            api_history = [
                {
                    "role": "user",
                    "ts": 1750000001000,
                    "content": [
                        {"type": "text", "text": "<task>Migrate Flask routes to FastAPI</task>"},
                        {"type": "text", "text": "<environment_details>VSCode visible files...</environment_details>"},
                    ],
                },
                {
                    "role": "assistant",
                    "ts": 1750000005000,
                    "reasoning_content": "Check existing route decorators",
                    "content": [
                        {"type": "text", "text": "I will inspect app.py first."},
                        {"type": "tool_use", "name": "execute_command", "input": {"command": "pytest -q"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "[execute_command] Result:\n12 passed"}],
                },
                {
                    "role": "assistant",
                    "isSummary": True,
                    "content": "Condensed summary to skip",
                },
            ]
            hist_file = task_dir / "api_conversation_history.json"
            hist_file.write_text(json.dumps(api_history), encoding="utf-8")

            found = discover_cline_tasks(root)
            self.assertEqual(found, [hist_file])
            idx = load_task_history_index(root)

            data = process_cline_file("roo", hist_file, history_index=idx)
            self.assertIsNotNone(data)
            self.assertEqual(data["meta"]["session_id"], "roo:1750000000000")
            self.assertEqual(data["meta"]["project"], "/work/backend")
            self.assertEqual(data["meta"]["forked_from_id"], "roo:1749999999000")
            self.assertEqual(len(data["turns"]), 1)
            t = data["turns"][0]
            self.assertEqual(t["user_text"], "Migrate Flask routes to FastAPI")
            self.assertNotIn("environment_details", t["user_text"])
            self.assertEqual(t["assistant_text"], "I will inspect app.py first.")
            self.assertIn("route decorators", t["thinking"])
            self.assertEqual(t["tools"][0]["tool_kind"], "command")


class ExtendedSourceRegistryTests(unittest.TestCase):
    def test_all_ten_sources_and_aliases_normalize(self):
        self.assertEqual(len(SOURCES), 10)
        for src in SOURCES:
            self.assertEqual(normalize_source(src), src)
        self.assertEqual(normalize_source("gemini-cli"), "gemini")
        self.assertEqual(normalize_source("github-copilot"), "copilot")
        self.assertEqual(normalize_source("roo-code"), "roo")
        self.assertEqual(normalize_source("kilocode"), "kilo")

    def test_unified_search_filters_new_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = init_db(Path(tmp) / "history.db")
            for src in ("gemini", "cursor", "copilot", "cline", "roo", "kilo"):
                write_session(conn, {
                    "meta": {
                        "session_id": f"{src}:s1",
                        "source": src,
                        "source_path": f"/{src}/s1",
                        "project": "/work/proj",
                        "start_time": "2026-06-01T00:00:00Z",
                        "end_time": "2026-06-01T00:01:00Z",
                        "version": None,
                        "git_branch": None,
                        "summary": None,
                        "forked_from_id": None,
                        "originator": src,
                        "title": None,
                        "thread_source": None,
                        "model": None,
                        "reasoning_effort": None,
                    },
                    "turns": [{
                        "timestamp": "2026-06-01T00:00:01Z",
                        "user_text": f"shared needle query from {src}",
                        "assistant_text": "resolved",
                        "thinking": "",
                        "tools": [],
                        "blocks": [],
                    }],
                })
            conn.commit()
            from embed import populate_fts
            populate_fts(conn)

            all_hits = unified_search(conn, "shared needle query", mode="fts", limit=20)
            self.assertEqual(len(all_hits), 6)
            for src in ("gemini", "cursor", "copilot", "cline", "roo", "kilo"):
                hits = unified_search(conn, "shared needle query", mode="fts", source=src)
                self.assertEqual(len(hits), 1)
            conn.close()


if __name__ == "__main__":
    unittest.main()
