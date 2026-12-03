"""Session IDs printed by the MCP tools must be usable as-is by `read`.

OpenCode and Antigravity IDs carry a source prefix ("opencode:ses_…",
"antigravity:…"), so a shortened ID showed only the prefix and every session
of that source looked the same.
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from clean import SCHEMA_SQL
from embed import populate_fts
import mcp_server
from search import find_sessions

SESSIONS = [
    ("opencode:ses_e59427be7ffeMqDT5lr353TAYW", "opencode", "2026-11-01T10:00:00"),
    ("opencode:ses_e59427be7ffeZZZZZZZZZZZZZZ", "opencode", "2026-11-02T10:00:00"),
    ("antigravity:3487509e-46d0-4553-9b89-d9191d6d7789", "antigravity", "2026-11-03T10:00:00"),
    ("antigravity:9999509e-46d0-4553-9b89-d9191d6d7789", "antigravity", "2026-11-04T10:00:00"),
    ("019ff0cb-cc71-70e0-aefc-7ad446175c83", "codex", "2026-11-05T10:00:00"),
    ("019ff0cb-cc72-70e0-aefc-7ad446175c83", "codex", "2026-11-06T10:00:00"),
]


class SessionIdOutputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        db_path = Path(self.temp.name) / "history.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(SCHEMA_SQL)
        for sid, source, start in SESSIONS:
            conn.execute(
                "INSERT INTO sessions(session_id, source, project, start_time) "
                "VALUES (?, ?, ?, ?)",
                (sid, source, "/work/demo", start),
            )
            conn.execute(
                "INSERT INTO turns(session_id, turn_index, user_text, assistant_text) "
                "VALUES (?, 0, 'shared question', ?)",
                (sid, f"answer from {sid}"),
            )
        conn.commit()
        populate_fts(conn)
        conn.close()
        self.original_db = mcp_server.DB_PATH
        mcp_server.DB_PATH = str(db_path)

    def tearDown(self):
        mcp_server.DB_PATH = self.original_db
        self.temp.cleanup()

    def test_search_and_list_print_full_ids(self):
        found = mcp_server.search("shared question", mode="fts", limit=20)
        listed = mcp_server.list_sessions(limit=20)
        for sid, _, _ in SESSIONS:
            self.assertIn(f"`{sid}`", found)
            self.assertIn(f"`{sid}`", listed)

    def test_every_printed_id_reads_exactly_one_session(self):
        for sid, _, _ in SESSIONS:
            out = mcp_server.read(sid)
            self.assertIn(f"**Session:** `{sid}`", out)
            self.assertIn(f"answer from {sid}", out)

    def test_old_shortened_form_is_tolerated(self):
        rows = find_sessions_for("019ff0cb-cc71…")
        self.assertEqual([r[0] for r in rows], [SESSIONS[4][0]])
        rows = find_sessions_for("`opencode:ses_e59427be7ffeMqDT...`")
        self.assertEqual([r[0] for r in rows], [SESSIONS[0][0]])

    def test_ambiguous_prefix_lists_all_matches_with_full_ids(self):
        out = mcp_server.read("antigravity:")
        self.assertIn("Multiple sessions match", out)
        self.assertIn(f"`{SESSIONS[2][0]}`", out)
        self.assertIn(f"`{SESSIONS[3][0]}`", out)

    def test_exact_id_wins_over_longer_ids_containing_it(self):
        conn = sqlite3.connect(mcp_server.DB_PATH)
        conn.execute(
            "INSERT INTO sessions(session_id, source, project) VALUES (?, 'claude', '/w')",
            ("abc",),
        )
        conn.execute(
            "INSERT INTO sessions(session_id, source, project) VALUES (?, 'claude', '/w')",
            ("abcdef",),
        )
        conn.commit()
        self.assertEqual([r[0] for r in find_sessions(conn, "abc")], ["abc"])
        conn.close()


def find_sessions_for(ref):
    conn = sqlite3.connect(mcp_server.DB_PATH)
    try:
        return find_sessions(conn, ref)
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()
