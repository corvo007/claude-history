import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from clean import SCHEMA_SQL
from embed import (
    DOCUMENT_SCHEMA_SQL,
    load_vec_extension,
    make_vec_schema_sql,
    mark_dense_index_complete,
    refresh_vector_cache,
    serialize_f32,
)
import search
import vector_cache

DIM = 8


class VectorCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "history.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.executescript(DOCUMENT_SCHEMA_SQL)
        load_vec_extension(self.conn)
        self.conn.executescript(make_vec_schema_sql(DIM))
        self.rng = np.random.default_rng(7)
        for source, project in (("claude", "/work/alpha"), ("codex", "/work/beta")):
            self.conn.execute(
                "INSERT INTO sessions(session_id, source, project) VALUES (?, ?, ?)",
                (source, source, project),
            )
        self.next_turn = 0
        self.add_documents(40, "claude")
        self.add_documents(40, "codex")
        mark_dense_index_complete(self.conn, True)
        vector_cache._readers.clear()

    def tearDown(self):
        vector_cache._readers.clear()
        self.conn.close()
        self.tmp.cleanup()

    def add_documents(self, count, session_id, *, append=False):
        ids, vectors = [], []
        for _ in range(count):
            turn_id = self.conn.execute(
                "INSERT INTO turns(session_id, turn_index, user_text) VALUES (?, ?, 'q')",
                (session_id, self.next_turn),
            ).lastrowid
            self.next_turn += 1
            for ordinal in range(2):
                document_id = self.conn.execute(
                    "INSERT INTO search_documents(turn_id, field, ordinal, text) "
                    "VALUES (?, 'user', ?, 'text')",
                    (turn_id, ordinal),
                ).lastrowid
                vector = self.rng.standard_normal(DIM).astype(np.float32)
                self.conn.execute(
                    "INSERT INTO vec_documents(document_id, embedding) VALUES (?, ?)",
                    (document_id, serialize_f32(vector)),
                )
                ids.append(document_id)
                vectors.append(vector)
        if append:
            vector_cache.append(self.conn, self.db_path, ids, np.array(vectors))
        self.conn.commit()
        return ids

    def sqlite_vec_results(self, query, limit=10, **filters):
        with mock.patch.object(search, "_search_vector_cache", return_value=None):
            return search.search_dense(self.conn, serialize_f32(query), limit, **filters)

    def cached_results(self, query, limit=10, **filters):
        """search_dense, failing the test if it did not answer from the cache."""
        returned = []
        real = search._search_vector_cache

        def spy(*args):
            returned.append(real(*args))
            return returned[-1]

        with mock.patch.object(search, "_search_vector_cache", side_effect=spy):
            results = search.search_dense(self.conn, serialize_f32(query), limit, **filters)
        self.assertIsNotNone(returned[0], "search fell back to sqlite-vec")
        return results

    def assert_same_ranking(self, cached, expected):
        self.assertEqual([turn for turn, _ in cached], [turn for turn, _ in expected])
        np.testing.assert_allclose(
            [distance for _, distance in cached],
            [distance for _, distance in expected],
            rtol=1e-4,
            atol=1e-5,
        )

    def query(self):
        return self.rng.standard_normal(DIM).astype(np.float32)

    def test_without_cache_search_uses_sqlite_vec(self):
        self.assertIsNone(vector_cache.open_reader(self.conn, DIM))
        query = self.query()
        self.assert_same_ranking(
            search.search_dense(self.conn, serialize_f32(query), 10),
            self.sqlite_vec_results(query),
        )

    def test_refresh_builds_cache_with_identical_results(self):
        refresh_vector_cache(self.conn)
        opened = vector_cache.open_reader(self.conn, DIM)
        self.assertIsNotNone(opened)
        self.assertEqual(opened[1], 160)
        for _ in range(5):
            query = self.query()
            self.assert_same_ranking(self.cached_results(query), self.sqlite_vec_results(query))

    def test_project_and_source_filters_match_sqlite_vec(self):
        refresh_vector_cache(self.conn)
        query = self.query()
        for filters in ({"project": "alpha"}, {"source": "codex"}, {"project": "beta", "source": "claude"}):
            self.assert_same_ranking(
                self.cached_results(query, **filters),
                self.sqlite_vec_results(query, **filters),
            )

    def test_appended_vectors_are_searchable_without_refresh(self):
        refresh_vector_cache(self.conn)
        self.assertEqual(vector_cache.open_reader(self.conn, DIM)[1], 160)
        self.add_documents(5, "claude", append=True)
        self.assertEqual(vector_cache.open_reader(self.conn, DIM)[1], 170)
        query = self.query()
        self.assert_same_ranking(self.cached_results(query, 50), self.sqlite_vec_results(query, 50))

    def test_rolled_back_append_is_invisible_and_overwritten(self):
        refresh_vector_cache(self.conn)
        vector_cache.append(self.conn, self.db_path, [999_999], self.rng.standard_normal((1, DIM)))
        self.conn.rollback()
        reader, rows = vector_cache.open_reader(self.conn, DIM)
        self.assertEqual(rows, 160)
        self.add_documents(1, "codex", append=True)
        reader, rows = vector_cache.open_reader(self.conn, DIM)
        self.assertEqual(rows, 162)
        self.assertNotIn(999_999, set(reader._records["id"][:rows].tolist()))

    def test_deleted_documents_are_dropped_then_compacted(self):
        refresh_vector_cache(self.conn)
        old_token = vector_cache._meta(self.conn)[0]
        doomed = [row[0] for row in self.conn.execute(
            "SELECT id FROM search_documents ORDER BY id LIMIT 60"
        )]
        placeholders = ",".join("?" * len(doomed))
        self.conn.execute(f"DELETE FROM search_documents WHERE id IN ({placeholders})", doomed)
        self.conn.execute(f"DELETE FROM vec_documents WHERE document_id IN ({placeholders})", doomed)
        self.conn.commit()

        query = self.query()
        # Before compaction the stale records are still in the file but never reach results.
        self.assert_same_ranking(self.cached_results(query, 30), self.sqlite_vec_results(query, 30))

        with mock.patch.object(vector_cache, "COMPACT_MIN_STALE", 10):
            refresh_vector_cache(self.conn)
        new_token, rows = vector_cache._meta(self.conn)
        self.assertNotEqual(new_token, old_token)
        self.assertEqual(rows, 100)
        self.assertFalse(vector_cache.cache_file(self.db_path, old_token).exists())
        self.assert_same_ranking(self.cached_results(query, 30), self.sqlite_vec_results(query, 30))

    def test_missing_vectors_are_backfilled(self):
        refresh_vector_cache(self.conn)
        self.add_documents(3, "codex")  # inserted without append, like an older indexer would
        self.assertEqual(vector_cache.open_reader(self.conn, DIM)[1], 160)
        refresh_vector_cache(self.conn)
        self.assertEqual(vector_cache.open_reader(self.conn, DIM)[1], 166)

    def test_dimension_mismatch_falls_back(self):
        refresh_vector_cache(self.conn)
        self.assertIsNone(vector_cache.open_reader(self.conn, DIM * 2))

    def test_empty_vector_table_drops_cache(self):
        refresh_vector_cache(self.conn)
        token = vector_cache._meta(self.conn)[0]
        self.conn.execute("DELETE FROM vec_documents")
        self.conn.commit()
        refresh_vector_cache(self.conn)
        self.assertIsNone(vector_cache._meta(self.conn))
        self.assertFalse(vector_cache.cache_file(self.db_path, token).exists())


if __name__ == "__main__":
    unittest.main()
