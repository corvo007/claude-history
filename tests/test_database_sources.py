import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from clean import import_database_sessions, init_db
from embed import populate_fts
from opencode_source import parse_opencode_session, process_opencode_database
from search import unified_search
from source_utils import read_database


SESSION = dict(id="same-id", directory="/work/example", title="Native title", version="2.2.5",
               time_created=1793798800000, time_updated=1793798801000)


class OpenCodeSourceTests(unittest.TestCase):
    def test_keeps_full_conversation_and_agents_while_removing_runtime_and_tool_noise(self):
        prompt, answer, thinking = "中文问题" * 400, "完整回答" * 500, "思考" * 600
        agent_prompt, agent_result = "研究任务" * 500, "研究结论" * 600
        messages = [
            dict(type="system", text="INJECTED_SYSTEM_SECRET"),
            dict(type="user", text=prompt + "\nThe user quoted RUNTIME_QUOTE_ENVELOPE", metadata={"displayText": prompt}, time_created=1793798800000),
            dict(type="assistant", content=[
                dict(type="reasoning", text=thinking, native={"signature": "HIDDEN_SIGNATURE"}),
                dict(type="text", text=answer),
                dict(type="tool", id="call-a", name="read", state=dict(status="completed", input={"filePath": "/work/a.py"}, content=[dict(type="text", text="ORDINARY_TOOL_OUTPUT")])),
                dict(type="tool", id="call-b", name="subagent", state=dict(status="completed", input={"prompt": agent_prompt, "description": "research"}, content=[dict(type="text", text=agent_result)])),
            ]),
            dict(type="synthetic", text="BACKGROUND_PROGRESS", metadata={"source": "command"}),
            dict(type="synthetic", text="ASYNC_AGENT_RESULT", metadata={"source": "subagent", "state": "completed"}),
            dict(type="compaction", summary="COMPACTION_REPLAY"),
            dict(type="idle", text="IDLE_EVENT"),
            dict(type="user", text="还没回答的问题"),
        ]
        data = parse_opencode_session(SESSION, messages)
        self.assertEqual(len(data["turns"]), 2)
        turn = data["turns"][0]
        self.assertEqual((turn["user_text"], turn["assistant_text"], turn["thinking"]), (prompt, answer, thinking))
        self.assertEqual(turn["tools"][1]["agent_prompt"], agent_prompt)
        self.assertEqual(turn["tools"][1]["agent_result"], agent_result)
        self.assertEqual(turn["tools"][2]["agent_result"], "ASYNC_AGENT_RESULT")
        self.assertEqual(turn["tools"][0]["summary"], "/work/a.py")
        serialized = json.dumps(data)
        for noise in ["ORDINARY_TOOL_OUTPUT", "INJECTED_SYSTEM_SECRET", "HIDDEN_SIGNATURE", "COMPACTION_REPLAY", "BACKGROUND_PROGRESS", "IDLE_EVENT", "RUNTIME_QUOTE_ENVELOPE"]:
            self.assertNotIn(noise, serialized)
        self.assertEqual(data["meta"]["session_id"], "opencode:same-id")

    def test_v1_parts_drop_synthetic_text_and_compaction_summaries(self):
        messages = [dict(role="user", content=[dict(type="text", text="real request"), dict(type="text", text="runtime injection", synthetic=True)]),
                    dict(role="assistant", summary=True, content=[dict(type="text", text="compaction replay")]),
                    dict(role="assistant", content=[dict(type="text", text="answer"), dict(type="tool", tool="shell", callID="a", state={"status": "error", "input": {"command": "false"}, "error": "noisy output"})])]
        data = parse_opencode_session({**SESSION, "parent_id": "parent"}, messages)
        self.assertEqual(data["turns"][0]["user_text"], "real request")
        self.assertEqual(data["turns"][0]["assistant_text"], "answer")
        self.assertTrue(data["turns"][0]["tools"][0]["is_error"])
        self.assertEqual(data["meta"]["forked_from_id"], "opencode:parent")

    def test_reads_native_v2_messages_in_seq_order_without_opening_account_tables(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "opencode.db"
            db = sqlite3.connect(p)
            db.executescript("CREATE TABLE session_v2(id,directory,title,version,time_created,time_updated); CREATE TABLE session_message(id,session_id,type,seq,time_created,data);")
            db.execute("CREATE TABLE session_part(message_id,ordinal,type,data)")
            db.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?)", tuple(SESSION[k] for k in ("id", "directory", "title", "version", "time_created", "time_updated")))
            db.executemany("INSERT INTO session_message VALUES (?,?,?,?,?,?)", [
                ("a", "same-id", "assistant", 2, 2, json.dumps({"content": [{"type": "text", "text": "answer"}]})),
                ("z", "same-id", "user", 1, 1, json.dumps({"text": "question"})),
            ])
            db.execute("INSERT INTO session_part VALUES ('a',0,'text',?)", (json.dumps({"text": "updated streamed answer"}),))
            db.commit(); db.close()
            data = process_opencode_database(p)
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["turns"][0]["user_text"], "question")
            self.assertEqual(data[0]["turns"][0]["assistant_text"], "updated streamed answer")

    def test_reads_native_v1_sqlite_parts(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "opencode.db"
            db = sqlite3.connect(p)
            db.executescript("CREATE TABLE session(id,directory,title,version,time_created,time_updated); CREATE TABLE message(id,session_id,time_created,data); CREATE TABLE part(id,message_id,time_created,data);")
            db.execute("INSERT INTO session VALUES (?,?,?,?,?,?)", tuple(SESSION[k] for k in ("id", "directory", "title", "version", "time_created", "time_updated")))
            db.execute("INSERT INTO message VALUES ('m','same-id',1,?)", (json.dumps({"role": "user"}),))
            db.execute("INSERT INTO part VALUES ('p','m',1,?)", (json.dumps({"type": "text", "text": "legacy request"}),))
            db.commit(); db.close()
            self.assertEqual(process_opencode_database(p)[0]["turns"][0]["user_text"], "legacy request")


class SQLiteImportTests(unittest.TestCase):
    def test_snapshot_includes_live_wal_and_never_edits_source(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "live.db"
            db = sqlite3.connect(p)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE messages(text)")
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            main_before = p.read_bytes()
            db.execute("INSERT INTO messages VALUES ('wal only')"); db.commit()
            before = {q.name: q.read_bytes() for q in (p, Path(str(p) + "-wal"))}
            self.assertEqual(p.read_bytes(), main_before)
            with read_database(p) as snapshot:
                self.assertEqual(snapshot.execute("SELECT text FROM messages").fetchone()[0], "wal only")
                with self.assertRaises(sqlite3.OperationalError):
                    snapshot.execute("DELETE FROM messages")
            self.assertEqual(before, {q.name: q.read_bytes() for q in (p, Path(str(p) + "-wal"))})
            db.close()

    def test_filtered_then_full_import_and_incremental_update_are_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            conn = init_db(Path(temp) / "history.db")
            a = parse_opencode_session(SESSION, [dict(type="user", text="searchable first")], "native.db")
            b = parse_opencode_session({**SESSION, "id": "other"}, [dict(type="user", text="second")], "native.db")
            self.assertEqual(import_database_sessions(conn, [a, b], incremental=True, session="other")[0], 1)
            self.assertEqual(import_database_sessions(conn, [a, b], incremental=True)[:2], (1, 1))
            ids = conn.execute("SELECT id FROM turns ORDER BY id").fetchall()
            self.assertEqual(import_database_sessions(conn, [a, b], incremental=True)[:2], (0, 2))
            self.assertEqual(ids, conn.execute("SELECT id FROM turns ORDER BY id").fetchall())
            a["turns"][0]["user_text"] = "updated searchable question"
            self.assertEqual(import_database_sessions(conn, [a, b], incremental=True)[:2], (1, 1))
            conn.commit(); populate_fts(conn)
            self.assertEqual(len(unified_search(conn, "updated searchable question", mode="fts", source="opencode")), 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM sessions").fetchone()[0], 2)
            conn.close()
