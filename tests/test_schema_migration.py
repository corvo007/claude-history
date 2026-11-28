import sqlite3
import tempfile
import unittest
from pathlib import Path

from clean import init_db, mark_dense_index_stale, write_session


class SchemaMigrationTests(unittest.TestCase):
    def test_writing_searchable_data_keeps_dense_search_available(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "current-history.db"
            conn = init_db(db)
            mark_dense_index_stale(conn)
            conn.execute(
                "INSERT INTO index_meta(key, value) VALUES "
                "('dense_index_complete', '1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'"
            )
            conn.commit()

            write_session(
                conn,
                {
                    "meta": {
                        "session_id": "new-session",
                        "source": "codex",
                        "source_path": "rollout.jsonl",
                        "project": "D:/work",
                        "start_time": "2026-07-24T00:00:00Z",
                        "end_time": "2026-07-24T00:00:01Z",
                        "version": "test",
                        "git_branch": "main",
                    },
                    "turns": [
                        {
                            "timestamp": "2026-07-24T00:00:00Z",
                            "user_text": "new searchable text",
                            "assistant_text": "answer",
                            "thinking": None,
                            "blocks": [],
                            "tools": [],
                        }
                    ],
                },
            )
            conn.commit()
            try:
                dense_complete = conn.execute(
                    "SELECT value FROM index_meta "
                    "WHERE key='dense_index_complete'"
                ).fetchone()[0]
            finally:
                conn.close()

            # New turns are found by FTS until embedded; existing vectors stay searchable.
            self.assertEqual(dense_complete, "1")

    def test_adds_source_columns_before_creating_source_index(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "old-history.db"
            conn = sqlite3.connect(db)
            conn.execute(
                """
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY,
                    project TEXT,
                    start_time TEXT,
                    end_time TEXT,
                    version TEXT,
                    git_branch TEXT,
                    summary TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO sessions(session_id, project) VALUES (?, ?)",
                ("old-claude-session", r"D:\work"),
            )
            conn.commit()
            conn.close()

            migrated = init_db(db)
            try:
                columns = {
                    row[1]
                    for row in migrated.execute(
                        "PRAGMA table_info(sessions)"
                    )
                }
                source = migrated.execute(
                    "SELECT source FROM sessions WHERE session_id=?",
                    ("old-claude-session",),
                ).fetchone()[0]
                indexes = {
                    row[1]
                    for row in migrated.execute(
                        "PRAGMA index_list(sessions)"
                    )
                }
            finally:
                migrated.close()

            self.assertIn("source", columns)
            self.assertIn("source_path", columns)
            self.assertEqual(source, "claude")
            self.assertIn("idx_sessions_source", indexes)

    def test_adds_tool_kind_and_invalidates_old_clean_projection(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "old-tools.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY,
                    source TEXT,
                    source_path TEXT,
                    project TEXT,
                    start_time TEXT,
                    end_time TEXT,
                    version TEXT,
                    git_branch TEXT,
                    summary TEXT,
                    forked_from_id TEXT,
                    originator TEXT,
                    title TEXT,
                    thread_source TEXT,
                    model TEXT,
                    reasoning_effort TEXT
                );
                CREATE TABLE turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    turn_index INTEGER,
                    timestamp TEXT,
                    user_text TEXT,
                    assistant_text TEXT,
                    thinking TEXT,
                    assistant_blocks TEXT
                );
                CREATE TABLE tool_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_id INTEGER,
                    tool_name TEXT,
                    summary TEXT,
                    agent_prompt TEXT,
                    agent_result TEXT,
                    is_error INTEGER DEFAULT 0
                );
                CREATE TABLE sync_state (
                    file_path TEXT PRIMARY KEY,
                    mtime REAL,
                    size INTEGER
                );
                INSERT INTO sync_state VALUES ('old.jsonl', 1, 2);
                INSERT INTO sessions(
                    session_id, source, project
                ) VALUES ('legacy', 'claude', 'D:/work');
                INSERT INTO turns(
                    session_id, turn_index, user_text
                ) VALUES ('legacy', 0, 'legacy turn');
                INSERT INTO tool_calls(
                    turn_id, tool_name, summary
                ) VALUES (1, 'Bash', 'rg parser');
                """
            )
            conn.commit()
            conn.close()

            migrated = init_db(db)
            try:
                tool_columns = {
                    row[1]
                    for row in migrated.execute(
                        "PRAGMA table_info(tool_calls)"
                    )
                }
                sync_count = migrated.execute(
                    "SELECT COUNT(*) FROM sync_state"
                ).fetchone()[0]
                legacy_kind = migrated.execute(
                    "SELECT tool_kind FROM tool_calls WHERE tool_name='Bash'"
                ).fetchone()[0]
                dense_complete = migrated.execute(
                    "SELECT value FROM index_meta "
                    "WHERE key='dense_index_complete'"
                ).fetchone()[0]
            finally:
                migrated.close()

            self.assertIn("tool_kind", tool_columns)
            self.assertEqual(sync_count, 0)
            self.assertEqual(legacy_kind, "command")
            self.assertEqual(dense_complete, "0")


if __name__ == "__main__":
    unittest.main()
