"""Memory-mapped copy of the dense vectors, so a query is one BLAS matmul instead of a sqlite-vec scan.

sqlite-vec answers a KNN query by brute force over every stored vector. With ~250k field chunks of
1024 float32 that took 1-3 s per query, and 13-15 s with a project/source restriction. The same
vectors in a flat file, memory-mapped and multiplied with numpy, take ~15 ms, with identical results.
File-backed pages live in the OS page cache: every process that maps the file shares one copy, and
the OS can evict them under memory pressure (unlike a model loaded into each MCP server).

vec_documents stays the source of truth; this file is a cache of (document_id, vector) records.
- The indexer appends records as it embeds (append) and makes the file match vec_documents at the
  end of every run (reconcile): it backfills what is missing and compacts away what was deleted.
- index_meta names the current file (vector_cache_token) and how many of its records are committed
  (vector_cache_rows). Both are written in the same SQLite transaction as the vectors themselves,
  so a reader never trusts a record the database has not committed.
- search_documents ids are AUTOINCREMENT and never reused, and a chunk's text is never changed once
  it has a vector. A stale record can therefore only name a deleted document, which callers already
  drop when they map documents to turns.
- A compaction writes a new file under a new token instead of replacing the old one in place, so a
  reader that still maps the old file keeps working (and Windows never has to replace a mapped file).

Whenever the cache is missing or inconsistent, open_reader returns None and callers use sqlite-vec.
"""

import logging
import os
import secrets
import sqlite3
import struct
import threading
from pathlib import Path

import numpy as np

logger = logging.getLogger("claude-history.vector-cache")

MAGIC = b"CHVECS01"
TOKEN_BYTES = 8
HEADER_SIZE = 64  # MAGIC, dim (u32), token, zero padding
TOKEN_KEY = "vector_cache_token"
ROWS_KEY = "vector_cache_rows"
COMPACT_MIN_STALE = 2_048
COMPACT_STALE_FRACTION = 0.10
BACKFILL_BATCH = 512


def record_dtype(dim: int) -> np.dtype:
    # norm2 lets readers compute exact L2 distances (what sqlite-vec returns) from one matmul.
    return np.dtype([("id", "<i8"), ("norm2", "<f4"), ("vec", "<f4", (dim,))])


def cache_file(db_path: Path | str, token: str) -> Path:
    db_path = Path(db_path)
    # "history.db-*" is already ignored by git alongside SQLite's -wal and -shm files.
    return db_path.with_name(f"{db_path.name}-vectors-{token}")


def _header(dim: int, token: str) -> bytes:
    return (MAGIC + struct.pack("<I", dim) + bytes.fromhex(token)).ljust(HEADER_SIZE, b"\0")


def _read_header(path: Path) -> tuple[int, str] | None:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(HEADER_SIZE)
    except OSError:
        return None
    if len(raw) < HEADER_SIZE or raw[:8] != MAGIC:
        return None
    return struct.unpack("<I", raw[8:12])[0], raw[12:12 + TOKEN_BYTES].hex()


def main_db_path(conn: sqlite3.Connection) -> Path | None:
    for _seq, name, filename in conn.execute("PRAGMA database_list"):
        if name == "main":
            return Path(filename) if filename else None
    return None


def _meta(conn: sqlite3.Connection) -> tuple[str, int] | None:
    try:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM index_meta WHERE key IN (?, ?)",
                (TOKEN_KEY, ROWS_KEY),
            ).fetchall()
        )
    except sqlite3.OperationalError:  # no index_meta table yet
        return None
    if TOKEN_KEY not in rows or ROWS_KEY not in rows:
        return None
    return rows[TOKEN_KEY], int(rows[ROWS_KEY])


def _set_meta(conn: sqlite3.Connection, token: str, rows: int) -> None:
    conn.executemany(
        "INSERT INTO index_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        ((TOKEN_KEY, token), (ROWS_KEY, str(rows))),
    )


def _records(vectors: np.ndarray, document_ids, dim: int) -> np.ndarray:
    vectors = np.ascontiguousarray(vectors, dtype=np.float32).reshape(-1, dim)
    records = np.empty(len(vectors), dtype=record_dtype(dim))
    records["id"] = np.asarray(document_ids, dtype=np.int64)
    records["norm2"] = np.einsum("ij,ij->i", vectors, vectors)
    records["vec"] = vectors
    return records


# ---------------------------------------------------------------------------
# Reader
# ---------------------------------------------------------------------------

class Reader:
    def __init__(self, path: Path, token: str, dim: int, records: np.ndarray):
        self.path = path
        self.token = token
        self.dim = dim
        self._records = records  # the whole mapped file; only a committed prefix is ever read

    def knn(
        self,
        query: np.ndarray,
        k: int,
        rows: int,
        allowed_document_ids: np.ndarray | None = None,
    ) -> list[tuple[int, float]]:
        """Exact L2 nearest neighbours among the first `rows` records: [(document_id, distance)]."""
        records = self._records[:rows]
        query = np.asarray(query, dtype=np.float32).reshape(-1)
        dot = records["vec"] @ query
        squared = records["norm2"] - 2.0 * dot + float(query @ query)
        np.maximum(squared, 0.0, out=squared)
        ids = records["id"]
        candidates = None
        if allowed_document_ids is not None:
            candidates = np.flatnonzero(np.isin(ids, allowed_document_ids, assume_unique=False))
            squared = squared[candidates]
        k = min(k, len(squared))
        if k <= 0:
            return []
        top = np.argpartition(squared, k - 1)[:k] if k < len(squared) else np.arange(len(squared))
        top = top[np.argsort(squared[top], kind="stable")]
        positions = top if candidates is None else candidates[top]
        distances = np.sqrt(squared[top])
        return [(int(ids[p]), float(d)) for p, d in zip(positions, distances)]


_readers: dict[Path, Reader] = {}
_readers_lock = threading.Lock()


def open_reader(conn: sqlite3.Connection, dim: int) -> tuple[Reader, int] | None:
    """The cache for this connection's database and its committed row count, or None to use sqlite-vec."""
    db_path = main_db_path(conn)
    if db_path is None:
        return None
    meta = _meta(conn)
    if meta is None:
        return None
    token, rows = meta
    path = cache_file(db_path, token)
    with _readers_lock:
        reader = _readers.get(db_path)
        mapped_rows = len(reader._records) if reader is not None and reader.token == token else -1
        if mapped_rows < rows:  # first use, a new token, or the indexer appended since we mapped it
            header = _read_header(path)
            if header is None or header != (dim, token):
                return None
            try:
                size = path.stat().st_size
                count = max(0, (size - HEADER_SIZE) // record_dtype(dim).itemsize)
                records = np.memmap(
                    path, dtype=record_dtype(dim), mode="r", offset=HEADER_SIZE, shape=(count,)
                ) if count else np.empty(0, dtype=record_dtype(dim))
            except (OSError, ValueError):
                return None
            reader = Reader(path, token, dim, records)
            _readers[db_path] = reader
    return reader, min(rows, len(reader._records))


# ---------------------------------------------------------------------------
# Writer (the indexer only; it holds the indexing lock)
# ---------------------------------------------------------------------------

def _valid_writer_state(conn: sqlite3.Connection, db_path: Path, dim: int) -> tuple[Path, str, int] | None:
    meta = _meta(conn)
    if meta is None:
        return None
    token, rows = meta
    path = cache_file(db_path, token)
    if _read_header(path) != (dim, token):
        return None
    record_size = record_dtype(dim).itemsize
    if path.stat().st_size < HEADER_SIZE + rows * record_size:
        return None
    return path, token, rows


def _write_at(path: Path, rows: int, records: np.ndarray) -> int:
    """Write records after the committed prefix, over any tail an interrupted run left behind."""
    with open(path, "r+b") as handle:
        handle.seek(HEADER_SIZE + rows * records.dtype.itemsize)
        handle.write(records.tobytes())
    return rows + len(records)


def append(conn: sqlite3.Connection, db_path: Path | None, document_ids, vectors: np.ndarray) -> None:
    """Add freshly embedded vectors; the caller commits them together with vec_documents."""
    vectors = np.asarray(vectors, dtype=np.float32)
    if db_path is None or not len(vectors):
        return
    dim = vectors.shape[-1]
    state = _valid_writer_state(conn, db_path, dim)
    if state is None:
        return  # reconcile at the end of the run (re)builds the cache from vec_documents
    path, token, rows = state
    _set_meta(conn, token, _write_at(path, rows, _records(vectors, document_ids, dim)))


def _new_file(db_path: Path, dim: int) -> tuple[Path, str]:
    token = secrets.token_hex(TOKEN_BYTES)
    path = cache_file(db_path, token)
    with open(path, "wb") as handle:
        handle.write(_header(dim, token))
    return path, token


def _remove_other_files(db_path: Path, keep: str | None) -> None:
    for path in db_path.parent.glob(f"{db_path.name}-vectors-*"):
        if keep is not None and path.name == cache_file(db_path, keep).name:
            continue
        try:
            path.unlink()
        except OSError:
            pass  # still mapped on Windows; the next reconcile tries again


def drop(conn: sqlite3.Connection, db_path: Path) -> None:
    conn.execute("DELETE FROM index_meta WHERE key IN (?, ?)", (TOKEN_KEY, ROWS_KEY))
    conn.commit()
    _remove_other_files(db_path, keep=None)


def reconcile(conn: sqlite3.Connection, db_path: Path, dim: int | None, status=None) -> dict:
    """Make the cache hold exactly the vectors in vec_documents. Returns counts for the log."""
    status = status or (lambda _message: None)
    db_path = Path(db_path)
    if dim is None:
        if _meta(conn) is not None:
            drop(conn, db_path)
        return {"rows": 0}

    rowid_rows = conn.execute("SELECT rowid, document_id FROM vec_documents").fetchall()
    live = np.fromiter((document_id for _rowid, document_id in rowid_rows), dtype=np.int64, count=len(rowid_rows))
    rowid_by_document = {document_id: rowid for rowid, document_id in rowid_rows}

    state = _valid_writer_state(conn, db_path, dim)
    rebuilt = state is None
    if rebuilt:
        path, token = _new_file(db_path, dim)
        rows = 0
        records = np.empty(0, dtype=record_dtype(dim))
    else:
        path, token, rows = state
        records = np.memmap(path, dtype=record_dtype(dim), mode="r", offset=HEADER_SIZE, shape=(rows,)) if rows else np.empty(0, dtype=record_dtype(dim))

    cached = records["id"]
    _unique, first = np.unique(cached, return_index=True)
    keep = np.zeros(len(cached), dtype=bool)
    keep[first] = True
    keep &= np.isin(cached, live)
    stale = len(cached) - int(keep.sum())
    missing = np.setdiff1d(live, cached[keep], assume_unique=False)

    compacted = False
    if stale > max(COMPACT_MIN_STALE, COMPACT_STALE_FRACTION * len(cached)):
        new_path, new_token = _new_file(db_path, dim)
        new_rows = 0
        kept = np.flatnonzero(keep)
        for start in range(0, len(kept), 16_384):
            new_rows = _write_at(new_path, new_rows, np.asarray(records[kept[start:start + 16_384]]))
        path, token, rows, compacted = new_path, new_token, new_rows, True
    del records, cached

    if rebuilt or compacted:
        _set_meta(conn, token, rows)
        conn.commit()
        _remove_other_files(db_path, keep=token)
        if len(missing):
            status(f"  Building vector cache: {len(missing)} vectors from vec_documents...")

    # Backfill from vec_documents in small committed batches, so an interrupted run keeps its progress.
    for start in range(0, len(missing), BACKFILL_BATCH):
        batch = missing[start:start + BACKFILL_BATCH]
        rowids = [rowid_by_document[int(document_id)] for document_id in batch]
        placeholders = ",".join("?" * len(rowids))
        fetched = conn.execute(
            f"SELECT document_id, embedding FROM vec_documents WHERE rowid IN ({placeholders})",
            rowids,
        ).fetchall()
        vectors = np.frombuffer(b"".join(blob for _id, blob in fetched), dtype=np.float32)
        rows = _write_at(path, rows, _records(vectors, [document_id for document_id, _blob in fetched], dim))
        _set_meta(conn, token, rows)
        conn.commit()

    return {
        "rows": rows,
        "backfilled": int(len(missing)),
        "stale": stale,
        "rebuilt": rebuilt,
        "compacted": compacted,
    }
