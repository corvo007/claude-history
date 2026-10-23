import sqlite3
import unittest

from clean import SCHEMA_SQL
from embed import populate_fts
from search import format_tool_overview, unified_search


class UnifiedSearchTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute(
            "INSERT INTO sessions(session_id, source, project) VALUES (?, ?, ?)",
            ("claude-session", "claude", "/work/alpha"),
        )
        self.conn.execute(
            "INSERT INTO sessions(session_id, source, project) VALUES (?, ?, ?)",
            ("codex-session", "codex", "/work/beta"),
        )
        self.conn.execute(
            """
            INSERT INTO turns(
                session_id, turn_index, user_text, assistant_text
            ) VALUES (?, ?, ?, ?)
            """,
            ("claude-session", 0, "history parser", "Claude result"),
        )
        self.conn.execute(
            """
            INSERT INTO turns(
                session_id, turn_index, user_text, assistant_text
            ) VALUES (?, ?, ?, ?)
            """,
            ("codex-session", 0, "history parser", "Codex result"),
        )
        self.conn.commit()
        populate_fts(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_searches_both_sources_by_default(self):
        results = unified_search(
            self.conn,
            "history parser",
            mode="fts",
            limit=10,
        )
        self.assertEqual(len(results), 2)

    def test_filters_codex_source(self):
        results = unified_search(
            self.conn,
            "history parser",
            mode="fts",
            source="codex",
            limit=10,
        )
        session_ids = {
            self.conn.execute(
                "SELECT session_id FROM turns WHERE id=?",
                (turn_id,),
            ).fetchone()[0]
            for turn_id, _score, _duplicate_count in results
        }
        self.assertEqual(session_ids, {"codex-session"})

    def test_accepts_cc_alias(self):
        results = unified_search(
            self.conn,
            "history parser",
            mode="fts",
            source="cc",
            limit=10,
        )
        session_ids = {
            self.conn.execute(
                "SELECT session_id FROM turns WHERE id=?",
                (turn_id,),
            ).fetchone()[0]
            for turn_id, _score, _duplicate_count in results
        }
        self.assertEqual(session_ids, {"claude-session"})

    def test_collapses_exact_turn_copies_within_fork_lineage(self):
        self.conn.executemany(
            """
            INSERT INTO sessions(
                session_id, source, project, forked_from_id
            ) VALUES (?, 'codex', '/work/beta', ?)
            """,
            [
                ("codex-fork-a", "codex-session"),
                ("codex-fork-b", "codex-session"),
            ],
        )

        turn_ids = []
        for session_id in (
            "codex-session",
            "codex-fork-a",
            "codex-fork-b",
        ):
            turn_id = self.conn.execute(
                """
                INSERT INTO turns(
                    session_id, turn_index, user_text, assistant_text,
                    thinking, assistant_blocks
                ) VALUES (?, 7, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    "forkcopyneedle user request",
                    "same assistant response",
                    "same thinking",
                    '[{"type":"text","text":"same assistant response"}]',
                ),
            ).lastrowid
            turn_ids.append(turn_id)
            self.conn.execute(
                """
                INSERT INTO tool_calls(
                    turn_id, tool_name, tool_kind, summary,
                    agent_prompt, agent_result, is_error
                ) VALUES (?, 'spawn_agent', 'agent', 'same subagent',
                          'same prompt', 'same result', 0)
                """,
                (turn_id,),
            )

        self.conn.commit()
        populate_fts(self.conn)
        results = unified_search(
            self.conn,
            "forkcopyneedle",
            mode="fts",
            limit=10,
        )

        self.assertEqual(len(results), 1)
        self.assertIn(results[0][0], turn_ids)
        self.assertEqual(results[0][2], 3)

    def test_keeps_identical_turns_from_independent_sessions(self):
        self.conn.executemany(
            """
            INSERT INTO sessions(session_id, source, project)
            VALUES (?, 'codex', '/work/beta')
            """,
            [("independent-a",), ("independent-b",)],
        )
        for session_id in ("independent-a", "independent-b"):
            self.conn.execute(
                """
                INSERT INTO turns(
                    session_id, turn_index, user_text, assistant_text,
                    thinking
                ) VALUES (?, 4, 'independentcopyneedle', 'same answer',
                          'same thinking')
                """,
                (session_id,),
            )

        self.conn.commit()
        populate_fts(self.conn)
        results = unified_search(
            self.conn,
            "independentcopyneedle",
            mode="fts",
            limit=10,
        )

        self.assertEqual(len(results), 2)
        self.assertEqual([count for _tid, _score, count in results], [1, 1])

    def test_keeps_forks_with_different_subagent_results(self):
        self.conn.execute(
            """
            INSERT INTO sessions(
                session_id, source, project, forked_from_id
            ) VALUES ('payload-fork', 'codex', '/work/beta',
                      'codex-session')
            """
        )
        turn_ids = []
        for session_id, agent_result in (
            ("codex-session", "result from original branch"),
            ("payload-fork", "different result from fork"),
        ):
            turn_id = self.conn.execute(
                """
                INSERT INTO turns(
                    session_id, turn_index, user_text, assistant_text,
                    thinking
                ) VALUES (?, 9, 'branchpayloadneedle', 'same answer',
                          'same thinking')
                """,
                (session_id,),
            ).lastrowid
            turn_ids.append(turn_id)
            self.conn.execute(
                """
                INSERT INTO tool_calls(
                    turn_id, tool_name, tool_kind, summary,
                    agent_prompt, agent_result, is_error
                ) VALUES (?, 'spawn_agent', 'agent', 'subagent',
                          'same prompt', ?, 0)
                """,
                (turn_id, agent_result),
            )

        self.conn.commit()
        populate_fts(self.conn)
        results = unified_search(
            self.conn,
            "branchpayloadneedle",
            mode="fts",
            limit=10,
        )

        self.assertEqual(len(results), 2)
        self.assertEqual({turn_id for turn_id, _score, _count in results},
                         set(turn_ids))
        self.assertEqual([count for _tid, _score, count in results], [1, 1])

    def test_tool_overview_is_bounded_but_reports_full_count(self):
        rows = [
            (
                "exec_command",
                "command",
                f"command\n{index}" if index == 0 else f"command {index}",
            )
            for index in range(12)
        ]
        overview = format_tool_overview(
            rows[:8],
            total_count=len(rows),
        )
        self.assertIn("[exec_command/command] command 0", overview)
        self.assertNotIn("\n", overview)
        self.assertNotIn("command 8", overview)
        self.assertTrue(overview.endswith("… +4 more"))


if __name__ == "__main__":
    unittest.main()
