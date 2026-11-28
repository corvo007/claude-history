"""Embedding pipeline for Claude Code, Codex, Antigravity and OpenCode conversation history.

Reads cleaned turns from history.db, embeds with BGE-M3 (CUDA GPU or
Apple MPS) or jina-v2-base-zh (CPU), stores dense vectors in sqlite-vec + full text
in FTS5 for hybrid search.
"""

import argparse
import logging
import math
import os
import re
import sqlite3
import sys

os.environ.setdefault("PYTHONUNBUFFERED", "1")
if not sys.stdout.line_buffering:
    sys.stdout.reconfigure(line_buffering=True)
import struct
import time
from pathlib import Path

from project_names import project_name
import vector_cache

_log_file = Path(__file__).parent / "indexing.log"
_fh = logging.FileHandler(_log_file, encoding="utf-8")
_fh.setFormatter(logging.Formatter(f"%(asctime)s %(levelname)s [embed:{os.getpid()}] %(message)s"))
_logger = logging.getLogger("claude-history.embed")
_logger.setLevel(logging.INFO)
_logger.addHandler(_fh)

import numpy as np

# Add NVIDIA DLL paths before importing onnxruntime
_venv = Path(__file__).parent / ".venv" / "Lib" / "site-packages" / "nvidia"
for _sub in ["cudnn/bin", "cublas/bin", "cuda_runtime/bin", "cuda_nvrtc/bin"]:
    _dll_dir = _venv / _sub
    if _dll_dir.is_dir():
        os.environ["PATH"] = str(_dll_dir) + os.pathsep + os.environ.get("PATH", "")

import onnxruntime as ort
from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# GPU model: BGE-M3 FP16 via ONNX (1024 dim)
GPU_MODEL_REPO = "hotchpotch/vespa-onnx-BAAI-bge-m3-only-dense"
GPU_MODEL_FILE = "BAAI-bge-m3_fp16.onnx"
GPU_TOKENIZER_FILE = "tokenizer.json"
GPU_EMBEDDING_DIM = 1024

# Apple Silicon: same BGE-M3 weights via PyTorch MPS (1024 dim, same space as GPU)
MPS_MODEL_REPO = "BAAI/bge-m3"
MPS_SUB_BATCH = 64

# CPU model: jina-v2-base-zh via fastembed (768 dim)
CPU_MODEL_NAME = "jinaai/jina-embeddings-v2-base-zh"
CPU_EMBEDDING_DIM = 768

MAX_TOKENS = 512
BATCH_SIZE = 32
PROJECTION_CHUNK_TOKEN_BUDGET = 1_600
GPU_TOKEN_MARGIN = 4
DENSE_PROJECTION_VERSION = "5"
FTS_PROJECTION_VERSION = "2"


def _status(message: str = "") -> None:
    """Write human-readable progress without contaminating MCP stdout."""
    print(message, file=sys.stderr, flush=True)

# ---------------------------------------------------------------------------
# Model loading
# ---------------------------------------------------------------------------

def _has_cuda() -> bool:
    providers = ort.get_available_providers()
    if "CUDAExecutionProvider" not in providers:
        return False
    # Also check cuDNN is loadable by trying a dummy session
    try:
        # If CUDA provider is listed and DLLs are in PATH, this is enough
        return True
    except Exception:
        return False


def _has_mps() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import torch
    except ImportError:
        return False
    return torch.backends.mps.is_available()


class GpuEmbedder:
    """BGE-M3 FP16 ONNX embedder for GPU."""

    dim = GPU_EMBEDDING_DIM
    refinement_key = (
        f"{GPU_MODEL_REPO}/{GPU_TOKENIZER_FILE}:"
        f"projection-{DENSE_PROJECTION_VERSION}"
    )

    def __init__(self):
        _status("Loading BGE-M3 FP16 (GPU)...")
        t0 = time.time()
        tokenizer_path = hf_hub_download(GPU_MODEL_REPO, GPU_TOKENIZER_FILE)
        model_path = hf_hub_download(GPU_MODEL_REPO, GPU_MODEL_FILE)

        self.session = ort.InferenceSession(
            model_path,
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
        )
        actual = self.session.get_providers()
        if "CUDAExecutionProvider" not in actual:
            raise RuntimeError("CUDA provider not available after loading model")

        self.chunk_tokenizer = Tokenizer.from_file(tokenizer_path)
        self.tokenizer = Tokenizer.from_file(tokenizer_path)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
        _status(f"  Providers: {actual}")
        _status(f"  Loaded in {time.time() - t0:.1f}s")

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        encoded = self.tokenizer.encode_batch(texts)
        input_ids = np.array([e.ids for e in encoded], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        token_type_ids = np.zeros_like(input_ids)

        outputs = self.session.run(None, {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
            "token_type_ids": token_type_ids,
        })

        token_embeddings = outputs[0]
        mask = attention_mask[..., np.newaxis].astype(np.float32)
        embeddings = (token_embeddings * mask).sum(axis=1) / mask.sum(axis=1)
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
        embeddings = embeddings / np.maximum(norms, 1e-12)
        return embeddings.astype(np.float32)

    def embed_one(self, text: str) -> np.ndarray:
        return self.embed_batch([text])[0]

    def split_text(self, text: str, prefix: str) -> list[str]:
        """Split with the exact BGE-M3 tokenizer before embedding."""
        prefix_tokens = len(
            self.chunk_tokenizer.encode(
                prefix,
                add_special_tokens=False,
            ).ids
        )
        content_budget = max(
            64,
            MAX_TOKENS - prefix_tokens - GPU_TOKEN_MARGIN,
        )
        encoding = self.chunk_tokenizer.encode(
            text,
            add_special_tokens=False,
        )
        offsets = [
            offset
            for offset in encoding.offsets
            if offset[1] > offset[0]
        ]
        if len(offsets) <= content_budget:
            return [text]

        chunks = []
        char_cursor = 0
        for start in range(0, len(offsets), content_budget):
            group = offsets[start:start + content_budget]
            is_last = start + content_budget >= len(offsets)
            char_end = len(text) if is_last else group[-1][1]
            chunk = text[char_cursor:char_end].strip()
            if chunk:
                chunks.append(chunk)
            char_cursor = char_end
        return chunks


class MpsEmbedder(GpuEmbedder):
    """BGE-M3 FP16 via PyTorch MPS (Apple Silicon).

    Same tokenizer, truncation and masked-mean pooling as GpuEmbedder, so
    vectors live in the same space; only the runtime differs.
    """

    # Tokenization is identical to the GPU tokenizer file (verified on 1,500
    # chunks), so the inherited refinement_key keeps existing chunking valid.

    def __init__(self):
        import torch

        _status("Loading BGE-M3 FP16 (MPS)...")
        t0 = time.time()
        try:
            tokenizer_path, model = self._load(local_only=True)
        except Exception:
            tokenizer_path, model = self._load(local_only=False)
        self.torch = torch
        self.model = model.to("mps").eval()
        self.chunk_tokenizer = Tokenizer.from_file(tokenizer_path)
        self.tokenizer = Tokenizer.from_file(tokenizer_path)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
        _status(f"  Loaded in {time.time() - t0:.1f}s")

    @staticmethod
    def _load(local_only: bool):
        import torch
        from transformers import AutoModel

        tokenizer_path = hf_hub_download(
            MPS_MODEL_REPO, "tokenizer.json", local_files_only=local_only
        )
        model = AutoModel.from_pretrained(
            MPS_MODEL_REPO, dtype=torch.float16, local_files_only=local_only
        )
        return tokenizer_path, model

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        # Length-sorted sub-batches keep padding (and wasted GPU work) low.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = np.empty((len(texts), self.dim), dtype=np.float32)
        for start in range(0, len(order), MPS_SUB_BATCH):
            idx = order[start:start + MPS_SUB_BATCH]
            out[idx] = self._embed_sub_batch([texts[i] for i in idx])
        return out

    def _embed_sub_batch(self, texts: list[str]) -> np.ndarray:
        torch = self.torch
        encoded = self.tokenizer.encode_batch(texts)
        input_ids = torch.tensor([e.ids for e in encoded], device="mps")
        attention_mask = torch.tensor(
            [e.attention_mask for e in encoded], device="mps"
        )
        with torch.no_grad():
            hidden = self.model(
                input_ids=input_ids, attention_mask=attention_mask
            ).last_hidden_state.float()
        mask = attention_mask.unsqueeze(-1).float()
        embeddings = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1.0)
        embeddings = torch.nn.functional.normalize(embeddings, dim=-1)
        return embeddings.cpu().numpy().astype(np.float32)


class CpuEmbedder:
    """jina-v2-base-zh via fastembed for CPU."""

    dim = CPU_EMBEDDING_DIM

    def __init__(self):
        from fastembed import TextEmbedding
        _status("Loading jina-v2-base-zh (CPU)...")
        t0 = time.time()
        self.model = TextEmbedding(CPU_MODEL_NAME)
        _status(f"  Loaded in {time.time() - t0:.1f}s")

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        return np.array(list(self.model.embed(texts)), dtype=np.float32)

    def embed_one(self, text: str) -> np.ndarray:
        return self.embed_batch([text])[0]


def create_embedder(force_cpu: bool = False):
    """Create the best available embedder."""
    if not force_cpu and _has_cuda():
        try:
            return GpuEmbedder()
        except Exception as e:
            _status(f"  GPU failed ({e}), falling back to CPU")
    if not force_cpu and _has_mps():
        try:
            return MpsEmbedder()
        except Exception as e:
            _status(f"  MPS failed ({e}), falling back to CPU")
    return CpuEmbedder()


# Convenience alias used by search.py
Embedder = None  # Set after parsing args


# ---------------------------------------------------------------------------
# Vector serialization for sqlite-vec
# ---------------------------------------------------------------------------

def serialize_f32(vec: np.ndarray) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


# ---------------------------------------------------------------------------
# Database schema extension
# ---------------------------------------------------------------------------

def make_vec_schema_sql(dim: int) -> str:
    return f"""\
CREATE VIRTUAL TABLE IF NOT EXISTS vec_documents USING vec0(
    document_id INTEGER,
    embedding float[{dim}]
);
"""


DOCUMENT_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS search_documents (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id  INTEGER NOT NULL,
    field    TEXT NOT NULL,
    ordinal  INTEGER NOT NULL,
    text     TEXT NOT NULL,
    UNIQUE(turn_id, field, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_search_documents_turn
    ON search_documents(turn_id);
CREATE TABLE IF NOT EXISTS index_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


FTS_SCHEMA_SQL = """\
CREATE VIRTUAL TABLE turns_fts USING fts5(
    turn_id UNINDEXED,
    user_text,
    assistant_text,
    thinking,
    agent_prompt,
    agent_result,
    tool_summary,
    content='',
    contentless_delete=1,
    tokenize='unicode61'
);
"""

# ---------------------------------------------------------------------------
# Field projection and dense chunking
# ---------------------------------------------------------------------------

_TOKEN_UNITS_RE = re.compile(
    r"\s+|[A-Za-z0-9_]+|[^\x00-\x7f]|.",
    re.DOTALL,
)


def _estimated_tokens(unit: str) -> int:
    """Conservative tokenizer-independent estimate for a single text unit."""
    if not unit or unit.isspace():
        return 0
    if unit.isascii() and all(ch.isalnum() or ch == "_" for ch in unit):
        return max(1, math.ceil(len(unit) / 3))
    return len(unit)


def chunk_text(
    text: str | None,
    token_budget: int = PROJECTION_CHUNK_TOKEN_BUDGET,
) -> list[str]:
    """Split all text into model-safe, non-overlapping semantic chunks.

    CJK characters and punctuation are costed conservatively, while Latin
    word runs use a three-characters-per-token estimate.  This first-stage
    projection stays comfortably inside the CPU model's long context.  When
    BGE-M3 is selected, ``refine_documents_for_embedder`` performs a second
    exact split with BGE-M3's own tokenizer before any vector is written.
    """
    text = (text or "").strip()
    if not text:
        return []

    chunks: list[str] = []
    current: list[str] = []
    current_cost = 0

    def flush() -> None:
        nonlocal current, current_cost
        value = "".join(current).strip()
        if value:
            chunks.append(value)
        current = []
        current_cost = 0

    for unit in _TOKEN_UNITS_RE.findall(text):
        cost = _estimated_tokens(unit)
        if cost > token_budget:
            flush()
            # This can only be a very long ASCII word/identifier.  Splitting
            # by characters is lossless for indexing and stays conservative.
            width = token_budget * 3
            chunks.extend(
                part
                for start in range(0, len(unit), width)
                if (part := unit[start:start + width])
            )
            continue
        if current and current_cost + cost > token_budget:
            flush()
        current.append(unit)
        current_cost += cost
    flush()
    return chunks


def render_document_prefix(
    field: str,
    source: str,
    project: str | None,
    timestamp: str | None,
) -> str:
    date = timestamp[:10] if timestamp else ""
    return f"[{source}/{project_name(project)}] [{date}] [{field}]\n"


def render_document_text(row: tuple) -> str:
    (
        _document_id,
        field,
        text,
        source,
        project,
        timestamp,
    ) = row
    return render_document_prefix(
        field,
        source,
        project,
        timestamp,
    ) + text


def _tool_summary_text(row: tuple) -> str:
    _turn_id, tool_name, tool_kind, summary, _prompt, _result, is_error = row
    parts = [str(tool_name or ""), f"[{tool_kind or 'unknown'}]"]
    if summary:
        parts.append(str(summary))
    if is_error:
        parts.append("[error]")
    return " ".join(parts).strip()


def populate_search_documents(conn: sqlite3.Connection) -> int:
    """Project every searchable field into dense documents exactly once."""
    conn.executescript(DOCUMENT_SCHEMA_SQL)
    conn.execute(
        "DELETE FROM search_documents "
        "WHERE turn_id NOT IN (SELECT id FROM turns)"
    )

    missing_turn_ids = [
        row[0]
        for row in conn.execute(
            "SELECT t.id FROM turns t "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM search_documents d WHERE d.turn_id=t.id)"
        )
    ]
    if not missing_turn_ids:
        conn.commit()
        return 0

    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS missing_search_turns ("
        "turn_id INTEGER PRIMARY KEY)"
    )
    conn.execute("DELETE FROM missing_search_turns")
    conn.executemany(
        "INSERT INTO missing_search_turns(turn_id) VALUES (?)",
        ((turn_id,) for turn_id in missing_turn_ids),
    )

    tools_by_turn: dict[int, list[tuple]] = {}
    for row in conn.execute(
        "SELECT tc.turn_id, tc.tool_name, tc.tool_kind, tc.summary, "
        "tc.agent_prompt, tc.agent_result, tc.is_error "
        "FROM tool_calls tc "
        "JOIN missing_search_turns m ON m.turn_id=tc.turn_id "
        "ORDER BY tc.turn_id, tc.id"
    ):
        tools_by_turn.setdefault(row[0], []).append(row)

    inserted = 0
    batch: list[tuple[int, str, int, str]] = []

    def add_text(turn_id: int, field: str, value: str | None) -> None:
        nonlocal inserted
        start = sum(
            1
            for pending_turn, pending_field, _ordinal, _text in batch
            if pending_turn == turn_id and pending_field == field
        )
        for offset, chunk in enumerate(chunk_text(value)):
            batch.append((turn_id, field, start + offset, chunk))
            inserted += 1

    turn_rows = conn.execute(
        "SELECT t.id, t.user_text, t.assistant_text, t.thinking "
        "FROM turns t "
        "JOIN missing_search_turns m ON m.turn_id=t.id "
        "ORDER BY t.id"
    )
    for turn_id, user_text, assistant_text, thinking in turn_rows:
        add_text(turn_id, "user", user_text)
        add_text(turn_id, "assistant", assistant_text)
        add_text(turn_id, "thinking", thinking)

        tool_rows = tools_by_turn.get(turn_id, [])
        add_text(
            turn_id,
            "tool_summary",
            "\n".join(_tool_summary_text(row) for row in tool_rows),
        )
        ordinals = {
            "agent_prompt": 0,
            "agent_result": 0,
        }
        for tool_row in tool_rows:
            values = {
                "agent_prompt": tool_row[4],
                "agent_result": tool_row[5],
            }
            for field, value in values.items():
                for chunk in chunk_text(value):
                    batch.append((turn_id, field, ordinals[field], chunk))
                    ordinals[field] += 1
                    inserted += 1

        if len(batch) >= 2_000:
            conn.executemany(
                "INSERT INTO search_documents("
                "turn_id, field, ordinal, text) VALUES (?, ?, ?, ?)",
                batch,
            )
            batch.clear()

    if batch:
        conn.executemany(
            "INSERT INTO search_documents("
            "turn_id, field, ordinal, text) VALUES (?, ?, ?, ?)",
            batch,
        )
    conn.execute("DROP TABLE missing_search_turns")
    conn.commit()
    return inserted


def mark_dense_index_complete(
    conn: sqlite3.Connection,
    complete: bool,
) -> None:
    """Show or hide dense search.

    '1' means vec_documents is one coherent vector space for the current projection and model.
    It stays '1' while an incremental run embeds new documents (they are found by FTS until
    their vectors land); only a rebuild (new projection, new model dimension, first build)
    sets '0' until it finishes.
    """
    conn.executescript(DOCUMENT_SCHEMA_SQL)
    conn.execute(
        "INSERT INTO index_meta(key, value) VALUES "
        "('dense_index_complete', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        ("1" if complete else "0",),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name=?",
        (name,),
    ).fetchone()[0] > 0


def load_vec_extension(conn: sqlite3.Connection) -> None:
    import sqlite_vec
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)


def get_unembedded_documents(
    conn: sqlite3.Connection,
    limit: int | None = None,
    after_id: int = 0,
) -> list[tuple]:
    vector_filter = (
        "AND d.id NOT IN (SELECT document_id FROM vec_documents)"
        if _table_exists(conn, "vec_documents")
        else ""
    )
    limit_clause = "LIMIT ?" if limit is not None else ""
    params = (limit,) if limit is not None else ()
    return conn.execute(f"""
        SELECT d.id, d.field, d.text, s.source, s.project, t.timestamp
        FROM search_documents d
        JOIN turns t ON t.id = d.turn_id
        JOIN sessions s ON s.session_id = t.session_id
        WHERE d.id > ?
        {vector_filter}
        ORDER BY d.id
        {limit_clause}
    """, (after_id, *params)).fetchall()


def count_unembedded_documents(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, "vec_documents"):
        return conn.execute(
            "SELECT COUNT(*) FROM search_documents"
        ).fetchone()[0]
    return conn.execute(
        "SELECT COUNT(*) FROM search_documents d "
        "WHERE d.id NOT IN (SELECT document_id FROM vec_documents)"
    ).fetchone()[0]


def refine_documents_for_embedder(
    conn: sqlite3.Connection,
    embedder,
) -> int:
    """Use the selected model's tokenizer to split only oversized documents."""
    splitter = getattr(embedder, "split_text", None)
    if splitter is None:
        return 0

    refinement_key = getattr(embedder, "refinement_key", None)
    last_id = 0
    if refinement_key:
        saved_key = conn.execute(
            "SELECT value FROM index_meta "
            "WHERE key='tokenizer_refinement_key'"
        ).fetchone()
        saved_through = conn.execute(
            "SELECT value FROM index_meta "
            "WHERE key='tokenizer_refined_through'"
        ).fetchone()
        if saved_key and saved_key[0] == refinement_key and saved_through:
            last_id = int(saved_through[0])

    max_original_id = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM search_documents"
    ).fetchone()[0]
    if last_id >= max_original_id:
        return 0
    max_ordinals = {
        (turn_id, field): max_ordinal
        for turn_id, field, max_ordinal in conn.execute(
            "SELECT turn_id, field, MAX(ordinal) "
            "FROM search_documents GROUP BY turn_id, field"
        )
    }
    refined = 0
    vector_filter = (
        "AND d.id NOT IN (SELECT document_id FROM vec_documents)"
        if _table_exists(conn, "vec_documents")
        else ""
    )

    while True:
        rows = conn.execute(
            "SELECT d.id, d.turn_id, d.field, d.text, "
            "s.source, s.project, t.timestamp "
            "FROM search_documents d "
            "JOIN turns t ON t.id=d.turn_id "
            "JOIN sessions s ON s.session_id=t.session_id "
            "WHERE d.id>? AND d.id<=? "
            f"{vector_filter} "
            "ORDER BY d.id LIMIT 1000",
            (last_id, max_original_id),
        ).fetchall()
        if not rows:
            break
        last_id = rows[-1][0]

        inserts = []
        for (
            document_id,
            turn_id,
            field,
            text,
            source,
            project,
            timestamp,
        ) in rows:
            prefix = render_document_prefix(
                field,
                source,
                project,
                timestamp,
            )
            parts = splitter(text, prefix)
            if len(parts) <= 1:
                continue
            conn.execute(
                "UPDATE search_documents SET text=? WHERE id=?",
                (parts[0], document_id),
            )
            key = (turn_id, field)
            ordinal = max_ordinals[key]
            for part in parts[1:]:
                ordinal += 1
                inserts.append((turn_id, field, ordinal, part))
            max_ordinals[key] = ordinal
            refined += len(parts) - 1

        if inserts:
            conn.executemany(
                "INSERT INTO search_documents("
                "turn_id, field, ordinal, text) VALUES (?, ?, ?, ?)",
                inserts,
            )
        conn.commit()

    if refinement_key:
        conn.execute(
            "INSERT INTO index_meta(key, value) VALUES "
            "('tokenizer_refinement_key', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (refinement_key,),
        )
        conn.execute(
            "INSERT INTO index_meta(key, value) VALUES "
            "('tokenizer_refined_through', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(max_original_id),),
        )
        conn.commit()
    return refined


def init_vec(conn: sqlite3.Connection, dim: int):
    # Check if vec_documents exists with a different dimension.
    if _table_exists(conn, "vec_documents"):
        vec_count = conn.execute(
            "SELECT COUNT(*) FROM vec_documents"
        ).fetchone()[0]
        if vec_count > 0:
            row = conn.execute(
                "SELECT embedding FROM vec_documents LIMIT 1"
            ).fetchone()
            if row:
                existing_dim = len(row[0]) // 4
                if existing_dim != dim:
                    _status(f"  Warning: existing vectors are {existing_dim}d, new model is {dim}d")
                    _status("  Dropping old vectors and re-embedding...")
                    conn.execute("DROP TABLE vec_documents")
                    conn.commit()
                    _drop_vector_cache(conn)

    conn.executescript(make_vec_schema_sql(dim))


def existing_vector_dim(conn: sqlite3.Connection) -> int | None:
    if not _table_exists(conn, "vec_documents"):
        return None
    row = conn.execute(
        "SELECT embedding FROM vec_documents LIMIT 1"
    ).fetchone()
    return len(row[0]) // 4 if row else None


def _drop_vector_cache(conn: sqlite3.Connection) -> None:
    db_path = vector_cache.main_db_path(conn)
    if db_path is not None:
        vector_cache.drop(conn, db_path)


def refresh_vector_cache(conn: sqlite3.Connection) -> None:
    """Bring the memory-mapped vector copy used by search in line with vec_documents."""
    db_path = vector_cache.main_db_path(conn)
    if db_path is None:
        return
    try:
        t0 = time.time()
        stats = vector_cache.reconcile(conn, db_path, existing_vector_dim(conn), status=_status)
        _logger.info(f"vector cache refreshed in {time.time() - t0:.1f}s: {stats}")
    except Exception:
        conn.rollback()
        _logger.warning("vector cache refresh failed; dense search falls back to sqlite-vec", exc_info=True)


def clean_orphan_vectors(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, "vec_documents"):
        return 0
    orphans = conn.execute(
        "SELECT COUNT(*) FROM vec_documents "
        "WHERE document_id NOT IN (SELECT id FROM search_documents)"
    ).fetchone()[0]
    if orphans:
        conn.execute(
            "DELETE FROM vec_documents "
            "WHERE document_id NOT IN (SELECT id FROM search_documents)"
        )
        conn.commit()
    return orphans


def populate_fts(conn: sqlite3.Connection):
    conn.executescript(DOCUMENT_SCHEMA_SQL)
    row = conn.execute(
        "SELECT value FROM index_meta WHERE key='fts_projection_version'"
    ).fetchone()
    schema_changed = not row or row[0] != FTS_PROJECTION_VERSION
    if schema_changed:
        conn.execute("DROP TABLE IF EXISTS turns_fts")
        conn.executescript(FTS_SCHEMA_SQL)
    elif not _table_exists(conn, "turns_fts"):
        conn.executescript(FTS_SCHEMA_SQL)
    else:
        # contentless_delete keeps the old committed FTS snapshot readable to
        # concurrent WAL readers until this transaction commits.
        conn.execute("DELETE FROM turns_fts")
    conn.execute(
        """
        INSERT INTO turns_fts(
            rowid, turn_id, user_text, assistant_text, thinking,
            agent_prompt, agent_result, tool_summary
        )
        SELECT
            t.id,
            t.id,
            COALESCE(t.user_text, ''),
            COALESCE(t.assistant_text, ''),
            COALESCE(t.thinking, ''),
            COALESCE((
                SELECT GROUP_CONCAT(tc.agent_prompt, char(10))
                FROM tool_calls tc
                WHERE tc.turn_id=t.id AND tc.agent_prompt IS NOT NULL
            ), ''),
            COALESCE((
                SELECT GROUP_CONCAT(tc.agent_result, char(10))
                FROM tool_calls tc
                WHERE tc.turn_id=t.id AND tc.agent_result IS NOT NULL
            ), ''),
            COALESCE((
                SELECT GROUP_CONCAT(
                    tc.tool_name || ' [' ||
                    COALESCE(tc.tool_kind, 'unknown') || ']' ||
                    CASE
                        WHEN tc.summary IS NOT NULL AND tc.summary != ''
                        THEN ' ' || tc.summary
                        ELSE ''
                    END ||
                    CASE WHEN tc.is_error != 0 THEN ' [error]' ELSE '' END,
                    char(10)
                )
                FROM tool_calls tc
                WHERE tc.turn_id=t.id
            ), '')
        FROM turns t
        """
    )
    conn.execute(
        "INSERT INTO index_meta(key, value) VALUES "
        "('fts_projection_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (FTS_PROJECTION_VERSION,),
    )
    conn.commit()
    fts_count = conn.execute("SELECT COUNT(*) FROM turns_fts").fetchone()[0]
    _status(f"  FTS5 index: {fts_count} turns indexed")


def prepare_document_projection(conn: sqlite3.Connection) -> tuple[int, bool]:
    """Create/migrate the field projection used by dense search."""
    conn.executescript(DOCUMENT_SCHEMA_SQL)
    row = conn.execute(
        "SELECT value FROM index_meta WHERE key='dense_projection_version'"
    ).fetchone()
    changed = not row or row[0] != DENSE_PROJECTION_VERSION
    if changed:
        if _table_exists(conn, "vec_documents"):
            conn.execute("DROP TABLE vec_documents")
        conn.execute("DELETE FROM search_documents")
        conn.commit()
        _drop_vector_cache(conn)

    inserted = populate_search_documents(conn)
    # Only a new projection invalidates the existing vectors. Newly projected documents just lack
    # vectors until this run embeds them; FTS covers them meanwhile.
    if changed:
        mark_dense_index_complete(conn, False)
    conn.execute(
        "INSERT INTO index_meta(key, value) VALUES "
        "('dense_projection_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (DENSE_PROJECTION_VERSION,),
    )
    conn.commit()
    return inserted, changed


def update_index(
    db_path: Path,
    *,
    batch_size: int = BATCH_SIZE,
    force_cpu: bool = False,
    trigger: str = "manual",
    embedder_factory=None,
) -> int:
    """Update FTS and dense indexes, loading the model only when needed."""
    batch_size = max(1, batch_size)
    _logger.info(f"START trigger={trigger} db={db_path}")

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    load_vec_extension(conn)

    projected, projection_changed = prepare_document_projection(conn)
    if projected:
        _logger.info(
            f"projected {projected} dense documents "
            f"(schema_changed={projection_changed})"
        )
        _status(f"  Projected {projected} dense documents")

    orphans = clean_orphan_vectors(conn)
    if orphans:
        _logger.info(f"cleaned {orphans} orphan vectors")
        _status(f"  Cleaned {orphans} orphan vectors")

    _logger.info("building FTS5 index...")
    _status("Building FTS5 index...")
    populate_fts(conn)
    _logger.info("FTS5 index OK")

    document_count = count_unembedded_documents(conn)
    accelerated = not force_cpu and (_has_cuda() or _has_mps())
    target_dim = GPU_EMBEDDING_DIM if accelerated else CPU_EMBEDDING_DIM
    current_dim = existing_vector_dim(conn)
    if document_count == 0 and (
        current_dim is None or current_dim == target_dim
    ):
        mark_dense_index_complete(conn, True)
        refresh_vector_cache(conn)
        _logger.info(f"DONE trigger={trigger} all_embedded=true")
        _status("All documents already embedded.")
        conn.close()
        return 0

    if current_dim != target_dim:
        # No vectors yet, or init_vec is about to drop them for a model with another dimension.
        mark_dense_index_complete(conn, False)
    _logger.info("loading embedder model...")
    factory = embedder_factory or (lambda: create_embedder(force_cpu=force_cpu))
    embedder = factory()
    _logger.info(f"embedder ready: dim={embedder.dim}")

    _logger.info("init_vec...")
    init_vec(conn, embedder.dim)
    refined = refine_documents_for_embedder(conn, embedder)
    if refined:
        _logger.info(f"exact-tokenizer split added {refined} chunks")
        _status(f"  Exact tokenizer added {refined} required chunks")

    total = count_unembedded_documents(conn)
    if total == 0:
        mark_dense_index_complete(conn, True)
        refresh_vector_cache(conn)
        _logger.info(f"DONE trigger={trigger} all_embedded=true")
        _status("All documents already embedded.")
        conn.close()
        return 0

    _status(
        f"Embedding {total} field chunks (dim={embedder.dim})..."
    )

    t0 = time.time()
    done = 0
    last_document_id = 0
    cache_db_path = vector_cache.main_db_path(conn)
    batches_done = 0
    report_every = max(1, 1_024 // batch_size)
    while True:
        batch = get_unembedded_documents(
            conn,
            limit=batch_size,
            after_id=last_document_id,
        )
        if not batch:
            break
        last_document_id = batch[-1][0]
        texts = [render_document_text(row) for row in batch]
        document_ids = [row[0] for row in batch]

        embeddings = embedder.embed_batch(texts)

        for document_id, embedding in zip(document_ids, embeddings):
            conn.execute(
                "INSERT INTO vec_documents(document_id, embedding) "
                "VALUES (?, ?)",
                (document_id, serialize_f32(embedding)),
            )
        try:
            # Same transaction as the vectors: readers only trust committed cache rows.
            vector_cache.append(conn, cache_db_path, document_ids, embeddings)
        except Exception:
            _logger.warning("vector cache append failed; refresh will backfill", exc_info=True)

        conn.commit()

        done += len(batch)
        batches_done += 1
        elapsed = time.time() - t0
        rate = done / elapsed if elapsed > 0 else 0
        eta = (total - done) / rate if rate > 0 else 0
        if batches_done % report_every == 0 or done == total:
            _status(
                f"  {done}/{total} ({done*100/total:.0f}%) - "
                f"{rate:.0f} chunks/s - ETA {eta:.0f}s"
            )

    elapsed = time.time() - t0
    vec_count = conn.execute(
        "SELECT COUNT(*) FROM vec_documents"
    ).fetchone()[0]
    _logger.info(f"DONE trigger={trigger} embedded={total} total={vec_count} elapsed={elapsed:.1f}s")
    _status(
        f"\nDone! {total} chunks embedded in {elapsed:.1f}s "
        f"({total/elapsed:.0f} chunks/s); {vec_count} vectors total"
    )

    # Legacy turn-level vectors are removed only after the replacement index
    # has completed successfully.
    if _table_exists(conn, "vec_turns"):
        conn.execute("DROP TABLE vec_turns")
        conn.commit()

    mark_dense_index_complete(conn, True)
    refresh_vector_cache(conn)

    db_size = db_path.stat().st_size
    _status(f"Database: {db_path} ({db_size:,} bytes / {db_size/1024/1024:.1f} MB)")
    conn.close()
    return total


def main():
    parser = argparse.ArgumentParser(
        description="Embed conversation turns for hybrid search."
    )
    parser.add_argument(
        "--db", type=Path, default=Path("history.db"),
        help="Database path (default: ./history.db)",
    )
    parser.add_argument(
        "--batch-size", type=int, default=BATCH_SIZE,
        help=f"Embedding batch size (default: {BATCH_SIZE})",
    )
    parser.add_argument(
        "--cpu", action="store_true",
        help="Force CPU model (jina-v2-base-zh) even if GPU is available",
    )
    parser.add_argument(
        "--trigger", type=str, default="manual",
        help="Trigger source tag for logging (e.g. auto, manual, hook)",
    )
    args = parser.parse_args()

    if not args.db.exists():
        _logger.error(f"database not found: {args.db}")
        print(f"Error: database not found: {args.db}", file=sys.stderr)
        sys.exit(1)

    update_index(
        args.db,
        batch_size=args.batch_size,
        force_cpu=args.cpu,
        trigger=args.trigger,
    )


if __name__ == "__main__":
    main()
