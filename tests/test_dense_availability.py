import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from clean import init_db, write_session
from embed import CPU_EMBEDDING_DIM, update_index
from search import has_complete_vectors


def session(session_id: str, texts: list[str]) -> dict:
    return {
        "meta": {
            "session_id": session_id,
            "source": "claude",
            "source_path": f"{session_id}.jsonl",
            "project": "/work/demo",
            "start_time": "2026-11-28T00:00:00Z",
            "end_time": "2026-11-28T00:00:01Z",
            "version": "test",
            "git_branch": "main",
        },
        "turns": [
            {
                "timestamp": "2026-11-28T00:00:00Z",
                "user_text": text,
                "assistant_text": f"answer to {text}",
                "thinking": None,
                "blocks": [],
                "tools": [],
            }
            for text in texts
        ],
    }


class DenseAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "history.db"
        conn = init_db(self.db)
        write_session(conn, session("first", ["alpha question", "beta question"]))
        write_session(conn, session("other", ["epsilon question"]))
        conn.commit()
        conn.close()
        self.observer = sqlite3.connect(self.db)
        self.visible_during_embedding: list[bool] = []

    def tearDown(self):
        self.observer.close()
        self.tmp.cleanup()

    def embedder(self):
        test = self

        class FakeEmbedder:
            dim = CPU_EMBEDDING_DIM

            def embed_batch(self, texts):
                # What a concurrent MCP search would see while this batch is being embedded.
                test.visible_during_embedding.append(has_complete_vectors(test.observer))
                rng = np.random.default_rng(len(texts))
                vectors = rng.standard_normal((len(texts), self.dim)).astype(np.float32)
                return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

        return FakeEmbedder()

    def index(self):
        self.visible_during_embedding.clear()
        return update_index(self.db, force_cpu=True, embedder_factory=self.embedder)

    def test_first_build_hides_dense_until_finished(self):
        self.assertGreater(self.index(), 0)
        self.assertEqual(set(self.visible_during_embedding), {False})
        self.assertTrue(has_complete_vectors(self.observer))

    def test_incremental_run_keeps_dense_visible(self):
        """A new session plus a re-imported one (its old vectors become orphans), as at MCP startup."""
        self.index()
        conn = sqlite3.connect(self.db)
        write_session(conn, session("second", ["gamma question"]))
        write_session(conn, session("first", ["alpha question", "beta question", "delta question"]))
        conn.commit()
        conn.close()
        self.assertTrue(has_complete_vectors(self.observer))

        self.assertGreater(self.index(), 0)
        self.assertTrue(self.visible_during_embedding)
        self.assertEqual(set(self.visible_during_embedding), {True})
        self.assertTrue(has_complete_vectors(self.observer))

    def test_projection_change_hides_dense_until_rebuilt(self):
        self.index()
        self.observer.execute(
            "UPDATE index_meta SET value='old' WHERE key='dense_projection_version'"
        )
        self.observer.commit()

        self.assertGreater(self.index(), 0)
        self.assertEqual(set(self.visible_during_embedding), {False})
        self.assertTrue(has_complete_vectors(self.observer))


if __name__ == "__main__":
    unittest.main()
