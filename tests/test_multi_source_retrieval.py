import json
import sqlite3
import struct
import unittest

import sqlite_vec
from fastapi.testclient import TestClient

from clean import SCHEMA_SQL
from embed import populate_fts
from search import search_dense, unified_search
import web


class MultiSourceRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        for source in ("claude", "codex", "opencode", "antigravity"):
            self.conn.execute("INSERT INTO sessions(session_id,source,project) VALUES (?,?,?)", (source, source, "/work/" + source))
            self.conn.execute("INSERT INTO turns(session_id,turn_index,user_text,assistant_text,assistant_blocks) VALUES (?,0,'shared question','answer',?)", (source, json.dumps([{"type": "text", "text": "answer"}])))
        self.conn.commit(); populate_fts(self.conn)

    def tearDown(self):
        web.app.dependency_overrides.clear()
        self.conn.close()

    def test_default_search_includes_all_sources_and_each_filter_is_exact(self):
        self.assertEqual(len(unified_search(self.conn, "shared question", mode="fts")), 4)
        for source in ("claude", "codex", "opencode", "antigravity", "agy", "cc"):
            results = unified_search(self.conn, "shared question", mode="fts", source=source)
            self.assertEqual(len(results), 1)
            expected = {"cc": "claude", "agy": "antigravity"}.get(source, source)
            self.assertEqual(self.conn.execute("SELECT session_id FROM turns WHERE id=?", (results[0][0],)).fetchone()[0], expected)

    def test_source_filter_is_applied_before_global_candidate_limit(self):
        self.conn.executemany("INSERT INTO turns(session_id,turn_index,user_text,assistant_text) VALUES ('claude',?,'shared question','')", [(i,) for i in range(1, 1100)])
        self.conn.commit(); populate_fts(self.conn)
        self.assertEqual(len(unified_search(self.conn, "shared question", mode="fts", source="antigravity", limit=1)), 1)

    def test_dense_source_filter_restricts_vector_candidates(self):
        self.conn.enable_load_extension(True); sqlite_vec.load(self.conn)
        self.conn.execute("CREATE VIRTUAL TABLE vec_documents USING vec0(document_id INTEGER PRIMARY KEY,embedding float[2])")
        for tid, sid in self.conn.execute("SELECT id,session_id FROM turns").fetchall():
            self.conn.execute("INSERT INTO search_documents(id,turn_id,field,ordinal,text) VALUES (?,?,'user',0,'question')", (tid, tid))
            vector = [100., 100.] if sid == "opencode" else [0., 0.]
            self.conn.execute("INSERT INTO vec_documents VALUES (?,?)", (tid, struct.pack('2f', *vector)))
        results = search_dense(self.conn, struct.pack('2f', 0., 0.), 1, source="opencode")
        self.assertEqual(len(results), 1)
        self.assertEqual(self.conn.execute("SELECT session_id FROM turns WHERE id=?", (results[0][0],)).fetchone()[0], "opencode")

    def test_web_search_list_and_read_preserve_source_and_reject_invalid_filter(self):
        def db():
            yield self.conn
        web.app.dependency_overrides[web.get_db] = db
        # Do not run the production lifespan/indexer against this fixture.
        client = TestClient(web.app)
        sessions = client.get('/api/sessions?source=agy')
        self.assertEqual(sessions.status_code, 200)
        self.assertEqual([s['source'] for s in sessions.json()], ['antigravity'])
        hits = client.post('/api/search', json={'query': 'shared question', 'mode': 'fts', 'source': 'opencode'})
        self.assertEqual(hits.status_code, 200)
        self.assertEqual([h['source'] for h in hits.json()['hits']], ['opencode'])
        detail = client.get('/api/sessions/opencode/turns')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['session']['source'], 'opencode')
        self.assertEqual(client.get('/api/sessions?source=wrong').status_code, 400)
        self.assertEqual(client.post('/api/search', json={'query': 'q', 'mode': 'fts', 'source': 'wrong'}).status_code, 400)
