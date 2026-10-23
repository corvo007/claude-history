import sqlite3
import unittest

import numpy as np

from clean import SCHEMA_SQL
from embed import (
    DOCUMENT_SCHEMA_SQL,
    chunk_text,
    load_vec_extension,
    make_vec_schema_sql,
    mark_dense_index_complete,
    populate_fts,
    populate_search_documents,
    refine_documents_for_embedder,
    serialize_f32,
)
from search import has_complete_vectors, search_dense, search_fts


class SearchDocumentTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute(
            "INSERT INTO sessions(session_id, source, project) "
            "VALUES ('s1', 'codex', 'D:/work/demo')"
        )
        cursor = self.conn.execute(
            """
            INSERT INTO turns(
                session_id, turn_index, user_text, assistant_text, thinking
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                "s1",
                0,
                "ordinary user text",
                "ordinary assistant text",
                "thinkingneedle " + ("推理" * 1_000) + " thinkingtail",
            ),
        )
        self.turn_id = cursor.lastrowid
        self.conn.execute(
            """
            INSERT INTO tool_calls(
                turn_id, tool_name, tool_kind, summary,
                agent_prompt, agent_result, is_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.turn_id,
                "spawn_agent",
                "agent_spawn",
                "toolsummaryneedle",
                "agentpromptneedle",
                "agentresultneedle",
                0,
            ),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_dense_projection_contains_every_searchable_field(self):
        inserted = populate_search_documents(self.conn)
        self.assertGreater(inserted, 0)
        fields = {
            row[0]
            for row in self.conn.execute(
                "SELECT DISTINCT field FROM search_documents"
            )
        }
        self.assertEqual(
            fields,
            {
                "user",
                "assistant",
                "thinking",
                "tool_summary",
                "agent_prompt",
                "agent_result",
            },
        )
        thinking = "".join(
            row[0]
            for row in self.conn.execute(
                "SELECT text FROM search_documents "
                "WHERE field='thinking' ORDER BY ordinal"
            )
        )
        self.assertIn("thinkingneedle", thinking)
        self.assertIn("thinkingtail", thinking)
        self.assertGreater(
            self.conn.execute(
                "SELECT COUNT(*) FROM search_documents "
                "WHERE field='thinking'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(populate_search_documents(self.conn), 0)

    def test_fts_indexes_thinking_agent_and_tool_fields(self):
        populate_fts(self.conn)
        # The second update exercises in-place contentless deletion instead
        # of dropping the table out from under concurrent readers.
        populate_fts(self.conn)
        for query in (
            "thinkingneedle",
            "agentpromptneedle",
            "agentresultneedle",
            "toolsummaryneedle",
            "agent_spawn",
            "spawn_agent",
        ):
            with self.subTest(query=query):
                results = search_fts(self.conn, query, 10)
                self.assertEqual(results[0][0], self.turn_id)

    def test_fts_falls_back_to_term_recall_when_phrase_is_absent(self):
        populate_fts(self.conn)
        results = search_fts(
            self.conn,
            "thinkingneedle words-that-are-not-adjacent agentresultneedle",
            10,
        )
        self.assertEqual(results[0][0], self.turn_id)

    def test_chunker_does_not_drop_long_content(self):
        text = ("甲" * 3_000) + "TAIL"
        chunks = chunk_text(text)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)

    def test_dense_search_collapses_multiple_chunks_to_one_turn(self):
        self.conn.executescript(DOCUMENT_SCHEMA_SQL)
        second = self.conn.execute(
            """
            INSERT INTO turns(
                session_id, turn_index, user_text, assistant_text
            ) VALUES ('s1', 1, 'second', 'answer')
            """
        ).lastrowid
        self.conn.executemany(
            "INSERT INTO search_documents(turn_id, field, ordinal, text) "
            "VALUES (?, 'thinking', ?, ?)",
            [
                (self.turn_id, 0, "first chunk"),
                (self.turn_id, 1, "second chunk"),
                (second, 0, "other turn"),
            ],
        )
        document_rows = self.conn.execute(
            "SELECT id, turn_id FROM search_documents ORDER BY id"
        ).fetchall()
        load_vec_extension(self.conn)
        self.conn.executescript(make_vec_schema_sql(2))
        vectors = {
            self.turn_id: np.array([1.0, 0.0], dtype=np.float32),
            second: np.array([0.8, 0.2], dtype=np.float32),
        }
        for document_id, turn_id in document_rows:
            self.conn.execute(
                "INSERT INTO vec_documents(document_id, embedding) "
                "VALUES (?, ?)",
                (document_id, serialize_f32(vectors[turn_id])),
            )
        self.assertFalse(has_complete_vectors(self.conn))
        mark_dense_index_complete(self.conn, True)
        self.assertTrue(has_complete_vectors(self.conn))
        results = search_dense(
            self.conn,
            serialize_f32(np.array([1.0, 0.0], dtype=np.float32)),
            10,
        )
        self.assertEqual(
            [turn_id for turn_id, _distance in results],
            [self.turn_id, second],
        )

    def test_exact_tokenizer_refinement_preserves_full_field(self):
        populate_search_documents(self.conn)

        class FakeEmbedder:
            @staticmethod
            def split_text(text, _prefix):
                if text == "agentresultneedle":
                    return ["agentresult", "needle"]
                return [text]

        before = self.conn.execute(
            "SELECT COUNT(*) FROM search_documents"
        ).fetchone()[0]
        added = refine_documents_for_embedder(
            self.conn,
            FakeEmbedder(),
        )
        after = self.conn.execute(
            "SELECT COUNT(*) FROM search_documents"
        ).fetchone()[0]
        result_text = "".join(
            row[0]
            for row in self.conn.execute(
                "SELECT text FROM search_documents "
                "WHERE field='agent_result' ORDER BY ordinal"
            )
        )
        self.assertEqual(added, 1)
        self.assertEqual(after, before + 1)
        self.assertEqual(result_text, "agentresultneedle")


if __name__ == "__main__":
    unittest.main()
