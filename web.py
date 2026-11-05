"""FastAPI backend for Claude Code conversation history WebUI."""

import json
import os
import sqlite3
import struct
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from project_names import project_name
from source_utils import normalize_source

import numpy as np
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from search import has_complete_vectors, unified_search

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DB_PATH = os.environ.get(
    "CLAUDE_HISTORY_DB",
    str(Path(__file__).parent / "history.db"),
)

WEB_DIST = Path(__file__).parent / "web_dist"

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except Exception:
        pass
    try:
        yield conn
    finally:
        conn.close()


def has_vectors(conn: sqlite3.Connection) -> bool:
    return has_complete_vectors(conn)


# ---------------------------------------------------------------------------
# Embedder singleton
# ---------------------------------------------------------------------------

_embedder = None
_embedder_lock = threading.Lock()


def _get_embedder():
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                venv = (
                    Path(__file__).parent
                    / ".venv"
                    / "Lib"
                    / "site-packages"
                    / "nvidia"
                )
                for sub in [
                    "cudnn/bin",
                    "cublas/bin",
                    "cuda_runtime/bin",
                    "cuda_nvrtc/bin",
                ]:
                    dll_dir = venv / sub
                    if dll_dir.is_dir():
                        os.environ["PATH"] = (
                            str(dll_dir) + os.pathsep + os.environ.get("PATH", "")
                        )
                from embed import create_embedder

                _embedder = create_embedder()
    return _embedder


def _serialize_f32(vec: np.ndarray) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class ToolCallOut(BaseModel):
    id: int
    tool_name: str
    tool_kind: str
    summary: str | None
    agent_prompt: str | None
    agent_result: str | None
    is_error: bool


class Block(BaseModel):
    type: str
    text: str | None = None
    tool_name: str | None = None
    tool_kind: str | None = None
    summary: str | None = None


def _parse_blocks(raw: str | None) -> list[Block]:
    try:
        return [Block(**b) for b in json.loads(raw or "[]")]
    except (json.JSONDecodeError, Exception):
        return []


class TurnOut(BaseModel):
    id: int
    turn_index: int
    timestamp: str | None
    user_text: str | None
    assistant_blocks: list[Block]
    tool_calls: list[ToolCallOut]


class SessionOut(BaseModel):
    session_id: str
    source: str
    project: str | None
    project_name: str
    start_time: str | None
    end_time: str | None
    git_branch: str | None
    turn_count: int
    preview: str


class SearchHit(BaseModel):
    turn_id: int
    score: float
    duplicate_count: int
    session_id: str
    source: str
    project_name: str
    timestamp: str | None
    turn_index: int
    user_preview: str
    assistant_preview: str
    tool_names: list[str]


class SearchRequest(BaseModel):
    query: str
    mode: str = "hybrid"
    limit: int = 20
    project: str | None = None
    source: str | None = None


class SearchResponse(BaseModel):
    hits: list[SearchHit]
    mode_used: str
    elapsed_ms: int


class SessionDetailResponse(BaseModel):
    session: SessionOut
    turns: list[TurnOut]


class StatsOut(BaseModel):
    session_count: int
    turn_count: int
    has_vectors: bool
    db_size_bytes: int


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    yield


app = FastAPI(title="claude-history", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/api/projects")
def get_projects(conn=Depends(get_db)) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT project FROM sessions WHERE project IS NOT NULL ORDER BY project"
    ).fetchall()
    seen: dict[str, None] = {}
    for r in rows:
        name = project_name(r["project"], "") or None
        if name and name not in seen:
            seen[name] = None
    return list(seen.keys())


@app.get("/api/branches")
def get_branches(conn=Depends(get_db)) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT git_branch FROM sessions WHERE git_branch IS NOT NULL AND git_branch != '' ORDER BY git_branch"
    ).fetchall()
    return [r["git_branch"] for r in rows]


@app.get("/api/sessions")
def get_sessions(
    source: str | None = Query(None),
    project: str | None = Query(None),
    branch: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    conn=Depends(get_db),
) -> list[SessionOut]:
    query = """
        SELECT s.session_id, s.source, s.project, s.start_time, s.end_time,
               s.git_branch, s.summary, COUNT(t.id) as turn_count
        FROM sessions s
        LEFT JOIN turns t ON s.session_id = t.session_id
    """
    conditions = []
    params: list = []

    if source:
        try:
            source = normalize_source(source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        conditions.append("s.source = ?")
        params.append(source)

    if project:
        conditions.append("s.project LIKE ?")
        params.append(f"%{project}%")
    if branch:
        conditions.append("s.git_branch = ?")
        params.append(branch)
    if date_from:
        conditions.append("s.start_time >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("s.start_time <= ?")
        params.append(date_to + "T23:59:59")

    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " GROUP BY s.session_id ORDER BY s.start_time DESC"

    rows = conn.execute(query, params).fetchall()

    # Fallback previews for sessions without summary
    no_summary_ids = [r["session_id"] for r in rows if not r["summary"]]
    fallbacks: dict[str, str] = {}
    if no_summary_ids:
        placeholders = ",".join("?" * len(no_summary_ids))
        fb_rows = conn.execute(
            f"""SELECT session_id, user_text FROM turns
                WHERE session_id IN ({placeholders})
                  AND user_text IS NOT NULL AND user_text != ''
                ORDER BY session_id, turn_index""",
            no_summary_ids,
        ).fetchall()
        for fb in fb_rows:
            if fb["session_id"] not in fallbacks:
                fallbacks[fb["session_id"]] = (fb["user_text"] or "")[:150]

    return [
        SessionOut(
            session_id=r["session_id"],
            source=r["source"],
            project=r["project"],
            project_name=project_name(r["project"]),
            start_time=r["start_time"],
            end_time=r["end_time"],
            git_branch=r["git_branch"],
            turn_count=r["turn_count"],
            preview=r["summary"] or fallbacks.get(r["session_id"], ""),
        )
        for r in rows
    ]


@app.get("/api/sessions/{session_id}/turns")
def get_session_turns(session_id: str, conn=Depends(get_db)) -> SessionDetailResponse:
    session = conn.execute(
        """SELECT s.session_id, s.source, s.project, s.start_time, s.end_time,
                  s.git_branch, s.summary, COUNT(t.id) as turn_count
           FROM sessions s
           LEFT JOIN turns t ON s.session_id = t.session_id
           WHERE s.session_id = ?
           GROUP BY s.session_id""",
        (session_id,),
    ).fetchone()

    if not session:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")

    turns = conn.execute(
        """SELECT id, turn_index, timestamp, user_text, assistant_blocks
           FROM turns WHERE session_id = ? ORDER BY turn_index""",
        (session_id,),
    ).fetchall()

    turn_ids = [t["id"] for t in turns]
    tool_calls_map: dict[int, list[ToolCallOut]] = {tid: [] for tid in turn_ids}

    if turn_ids:
        placeholders = ",".join("?" * len(turn_ids))
        tc_rows = conn.execute(
            f"""SELECT id, turn_id, tool_name, tool_kind, summary,
                       agent_prompt, agent_result, is_error
                FROM tool_calls WHERE turn_id IN ({placeholders})
                ORDER BY id""",
            turn_ids,
        ).fetchall()
        for tc in tc_rows:
            tool_calls_map[tc["turn_id"]].append(
                ToolCallOut(
                    id=tc["id"],
                    tool_name=tc["tool_name"],
                    tool_kind=tc["tool_kind"],
                    summary=tc["summary"],
                    agent_prompt=tc["agent_prompt"],
                    agent_result=tc["agent_result"],
                    is_error=bool(tc["is_error"]),
                )
            )

    return SessionDetailResponse(
        session=SessionOut(
            session_id=session["session_id"],
            source=session["source"],
            project=session["project"],
            project_name=(
                project_name(session["project"])
            ),
            start_time=session["start_time"],
            end_time=session["end_time"],
            git_branch=session["git_branch"],
            turn_count=session["turn_count"],
            preview=session["summary"] or "",
        ),
        turns=[
            TurnOut(
                id=t["id"],
                turn_index=t["turn_index"],
                timestamp=t["timestamp"],
                user_text=t["user_text"],
                assistant_blocks=_parse_blocks(t["assistant_blocks"]),
                tool_calls=tool_calls_map.get(t["id"], []),
            )
            for t in turns
        ],
    )


@app.post("/api/search")
def do_search(req: SearchRequest, conn=Depends(get_db)) -> SearchResponse:
    t0 = time.time()
    mode_used = req.mode
    if req.source:
        try:
            req.source = normalize_source(req.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    embed_fn = None
    if req.mode != "fts" and has_vectors(conn):
        try:
            embedder = _get_embedder()
            embed_fn = lambda q: _serialize_f32(embedder.embed_one(q))
        except Exception:
            mode_used = "fts"
    else:
        mode_used = "fts"

    results = unified_search(
        conn, req.query, mode=req.mode, limit=req.limit,
        project=req.project, source=req.source, embed_fn=embed_fn,
    )

    hits = []
    for tid, score, duplicate_count in results:
        row = conn.execute(
            """SELECT t.user_text, t.assistant_text, t.timestamp,
                      s.project, s.source, t.session_id, t.turn_index
               FROM turns t JOIN sessions s ON s.session_id = t.session_id
               WHERE t.id = ?""",
            (tid,),
        ).fetchone()
        if not row:
            continue

        tools = conn.execute(
            "SELECT tool_name FROM tool_calls WHERE turn_id=?", (tid,)
        ).fetchall()

        hits.append(
            SearchHit(
                turn_id=tid,
                score=score,
                duplicate_count=duplicate_count,
                session_id=row["session_id"],
                source=row["source"],
                project_name=(
                    project_name(row["project"])
                ),
                timestamp=row["timestamp"],
                turn_index=row["turn_index"],
                user_preview=(row["user_text"] or "")[:300],
                assistant_preview=(row["assistant_text"] or "")[:400],
                tool_names=[t["tool_name"] for t in tools],
            )
        )

    elapsed = int((time.time() - t0) * 1000)
    return SearchResponse(hits=hits, mode_used=mode_used, elapsed_ms=elapsed)


@app.get("/api/stats")
def get_stats(conn=Depends(get_db)) -> StatsOut:
    session_count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    turn_count = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    db_size = Path(DB_PATH).stat().st_size if Path(DB_PATH).exists() else 0
    return StatsOut(
        session_count=session_count,
        turn_count=turn_count,
        has_vectors=has_vectors(conn),
        db_size_bytes=db_size,
    )


# ---------------------------------------------------------------------------
# Static files (production)
# ---------------------------------------------------------------------------

if WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(WEB_DIST), html=True), name="spa")
