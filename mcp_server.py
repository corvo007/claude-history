"""MCP server for unified Claude Code, Codex, Antigravity and OpenCode conversation history search.

Replaces episodic-memory with a lightweight server backed by history.db.
Exposes search, read, and list tools over stdio.
Auto-indexes new conversations on startup.
"""

import logging
import json
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from project_names import project_name
from source_utils import normalize_source

import numpy as np
from fastmcp import FastMCP
from search import format_tool_overview, has_complete_vectors, unified_search

logger = logging.getLogger("claude-history")
_log_file = Path(__file__).parent / "mcp_server.log"
logging.basicConfig(
    level=logging.INFO,
    format=f"%(asctime)s %(levelname)s [mcp:{os.getpid()}] %(message)s",
    handlers=[
        logging.FileHandler(_log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ],
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DB_PATH = os.environ.get(
    "CLAUDE_HISTORY_DB",
    str(Path(__file__).parent / "history.db"),
)

mcp = FastMCP(
    "claude-history",
    instructions=(
        "Search and read the user's past Claude Code, Codex, Antigravity and OpenCode conversations. "
        "Use 'search' to find relevant past discussions by topic. "
        "Use 'read' to read the full conversation of a specific session. "
        "Use 'list_sessions' to browse available sessions.\n\n"
        "WHEN TO SEARCH:\n"
        "- Before making technology choices, architecture decisions, or design trade-offs — "
        "the user may have already evaluated and rejected an option in a prior session\n"
        "- When the user references past work ('we discussed', 'last time', 'before', "
        "'之前', '上次', '我们讨论过')\n"
        "- When starting a feature or investigation that may have prior context\n"
        "- When encountering a pattern or decision whose rationale is unclear — "
        "search for why it was done that way\n\n"
        "SEARCH TIPS:\n"
        "- Try 2-3 query variants (Chinese + English, different angles) for better recall\n"
        "- Leave 'source' empty to search all agents, or use 'claude', 'codex', 'antigravity' or 'opencode'\n"
        "- Use 'project' filter to narrow results when the topic is project-specific\n"
        "- After finding a relevant result, use 'read' to get the full conversation context"
    ),
)

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    # Load sqlite-vec if available
    try:
        import sqlite_vec
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except Exception:
        pass
    return conn


def _has_vectors(conn: sqlite3.Connection) -> bool:
    return has_complete_vectors(conn)


_embedder = None
_embedder_lock = threading.Lock()
_index_ready = threading.Event()
_index_thread: threading.Thread | None = None


def _get_embedder():
    """Lazy-load embedder on first search that needs it."""
    global _embedder
    if _embedder is not None:
        return _embedder

    with _embedder_lock:
        if _embedder is None:
            from embed import create_embedder
            _embedder = create_embedder()
    return _embedder


def _serialize_f32(vec: np.ndarray) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def search(
    query: str,
    mode: str = "hybrid",
    limit: int = 10,
    project: str | None = None,
    source: str | None = None,
) -> str:
    """Search past Claude Code, Codex, Antigravity and OpenCode conversations.

    Args:
        query: Search query (Chinese or English)
        mode: "hybrid" (semantic + keyword, default), "fts" (keyword only, fast), or "dense" (semantic only)
        limit: Max results (default 10)
        project: Filter by project name substring
        source: Optional source filter: "claude"/"cc", "codex", "antigravity"/"agy", or "opencode"
    """
    if (
        mode != "fts"
        and _index_thread is not None
        and not _index_ready.wait(timeout=_SEARCH_INDEX_WAIT_SECONDS)
    ):
        logger.warning("Timed out waiting for background indexing; searching existing vectors")

    conn = _get_conn()

    embed_fn = None
    if mode != "fts" and _has_vectors(conn):
        embedder = _get_embedder()
        embed_fn = lambda q: _serialize_f32(embedder.embed_one(q))

    results = unified_search(
        conn,
        query,
        mode=mode,
        limit=limit,
        project=project,
        source=source,
        embed_fn=embed_fn,
    )

    if not results:
        conn.close()
        return "No results found."

    lines = []
    for i, (tid, score, duplicate_count) in enumerate(results, 1):
        row = conn.execute("""
            SELECT t.user_text, t.assistant_text, t.timestamp,
                   s.project, s.source, t.session_id, t.turn_index
            FROM turns t JOIN sessions s ON s.session_id = t.session_id
            WHERE t.id = ?
        """, (tid,)).fetchone()
        if not row:
            continue

        user_text, asst_text, ts, proj, result_source, sid, turn_idx = row
        proj_name = Path(proj).name if proj else "?"
        date = ts[:10] if ts else "?"

        tools = conn.execute(
            "SELECT tool_name, tool_kind, summary FROM tool_calls "
            "WHERE turn_id=? ORDER BY id LIMIT 8",
            (tid,),
        ).fetchall()
        tool_count = conn.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE turn_id=?",
            (tid,),
        ).fetchone()[0]
        tool_str = format_tool_overview(
            tools,
            total_count=tool_count,
        )

        user_preview = (user_text or "")[:300]
        asst_preview = (asst_text or "")[:500]

        duplicate_note = (
            f"; +{duplicate_count - 1} fork copies collapsed"
            if duplicate_count > 1
            else ""
        )
        lines.append(
            f"### Result {i} — [{result_source}/{proj_name}] {date} "
            f"(session {sid[:8]}… turn {turn_idx}{duplicate_note})"
        )
        if tool_str:
            lines.append(f"**Tools ({tool_count}):** {tool_str}")
        lines.append(f"**User:** {user_preview}")
        lines.append(f"**Assistant:** {asst_preview}")
        lines.append("")

    conn.close()
    return "\n".join(lines)


@mcp.tool()
def read(
    session: str,
    offset: int = 0,
    limit: int = 20,
    verbose: bool = False,
) -> str:
    """Read turns from a specific conversation session.

    Args:
        session: Session ID or substring to match
        offset: Start from this turn index (default 0)
        limit: Number of turns to read (default 20)
        verbose: Return full thinking and agent prompt/result text. Keep limit
                 small for very large turns.
    """
    conn = _get_conn()

    sessions = conn.execute(
        "SELECT session_id, source, project, start_time, end_time "
        "FROM sessions WHERE session_id LIKE ?",
        (f"%{session}%",),
    ).fetchall()

    if not sessions:
        conn.close()
        return f"No session found matching '{session}'"

    if len(sessions) > 1:
        lines = [f"Multiple sessions match '{session}':"]
        for sid, result_source, proj, start, _ in sessions:
            proj_name = Path(proj).name if proj else "?"
            lines.append(
                f"- `{sid}` [{result_source}/{proj_name}] {start or '?'}"
            )
        conn.close()
        return "\n".join(lines)

    sid, result_source, project, start_time, end_time = sessions[0]
    proj_name = project_name(project, "?")

    total = conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=?", (sid,)).fetchone()[0]

    turns = conn.execute("""
        SELECT t.id, t.turn_index, t.timestamp, t.user_text, t.assistant_text, t.thinking
        FROM turns t WHERE t.session_id = ?
        ORDER BY t.turn_index LIMIT ? OFFSET ?
    """, (sid, limit, offset)).fetchall()

    lines = []
    lines.append(f"**Session:** `{sid}`")
    lines.append(f"**Source:** {result_source}")
    lines.append(f"**Project:** {proj_name}")
    lines.append(f"**Time:** {start_time or '?'} → {end_time or '?'}")
    lines.append(f"**Turns:** {total} total, showing {offset}–{offset + len(turns) - 1}")
    lines.append("")

    for turn_id, turn_idx, ts, user_text, asst_text, thinking in turns:
        tools = conn.execute(
            "SELECT tool_name, tool_kind, summary, agent_prompt, agent_result "
            "FROM tool_calls WHERE turn_id=?",
            (turn_id,),
        ).fetchall()

        date_str = ts[:19].replace("T", " ") if ts else ""
        lines.append(f"---")
        lines.append(f"#### Turn {turn_idx} [{date_str}]")

        if user_text:
            lines.append(f"**User:** {user_text}")
        if thinking:
            thinking_text = (
                thinking
                if verbose
                else thinking[:500] + ("…" if len(thinking) > 500 else "")
            )
            lines.append(f"**Thinking:** {thinking_text}")
        if asst_text:
            lines.append(f"**Assistant:** {asst_text}")
        if tools:
            tool_lines = []
            for tn, tk, ts_, ap, ar in tools:
                tool_lines.append(f"- [{tn} / {tk}] {ts_ or ''}")
                if ap:
                    prompt_text = (
                        ap
                        if verbose
                        else ap[:300] + ("…" if len(ap) > 300 else "")
                    )
                    tool_lines.append(f"  - Prompt: {prompt_text}")
                if ar:
                    result_text = (
                        ar
                        if verbose
                        else ar[:300] + ("…" if len(ar) > 300 else "")
                    )
                    tool_lines.append(f"  - Result: {result_text}")
            lines.append("**Tools:**\n" + "\n".join(tool_lines))
        lines.append("")

    if offset + limit < total:
        lines.append(f"*More turns available. Use offset={offset + limit} to continue.*")

    conn.close()
    return "\n".join(lines)


@mcp.tool()
def list_sessions(
    project: str | None = None,
    limit: int = 20,
    source: str | None = None,
) -> str:
    """List conversation sessions.

    Args:
        project: Filter by project name substring
        source: Optional source filter: "claude"/"cc", "codex", "antigravity"/"agy", or "opencode"
        limit: Max sessions to list (default 20)
    """
    conn = _get_conn()

    query = """SELECT s.session_id, s.source, s.project, s.start_time, COUNT(t.id) as turns
               FROM sessions s LEFT JOIN turns t ON s.session_id = t.session_id"""
    params: list = []
    conditions = []
    if project:
        conditions.append("s.project LIKE ?")
        params.append(f"%{project}%")
    if source:
        try:
            normalized_source = normalize_source(source)
        except ValueError as exc:
            conn.close()
            return str(exc)
        conditions.append("s.source = ?")
        params.append(normalized_source)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " GROUP BY s.session_id ORDER BY s.start_time DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    conn.close()

    if not rows:
        return "No sessions found."

    lines = [
        "| Session | Source | Project | Date | Turns |",
        "|---------|--------|---------|------|-------|",
    ]
    for sid, result_source, proj, start, turns in rows:
        proj_name = Path(proj).name if proj else "?"
        date = start[:10] if start else "?"
        lines.append(
            f"| `{sid[:12]}…` | {result_source} | "
            f"{proj_name} | {date} | {turns} |"
        )

    lines.append(f"\n{len(rows)} sessions")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Background indexing
# ---------------------------------------------------------------------------

_LOCK_FILE = Path(__file__).parent / "indexing.lock"
_LOCK_WAIT_TIMEOUT = 4 * 60 * 60
_SEARCH_INDEX_WAIT_SECONDS = 5


def _pid_is_running(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            process_query_limited_information,
            False,
            pid,
        )
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _create_lock() -> bool:
    try:
        fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"pid": os.getpid(), "time": time.time()}, handle)
    return True


def _acquire_lock() -> bool:
    """Try to acquire indexing lock. Returns True if acquired."""
    if _create_lock():
        return True

    try:
        lock_data = json.loads(_LOCK_FILE.read_text(encoding="utf-8"))
        old_pid = lock_data.get("pid")
        age = time.time() - lock_data.get("time", 0)
        if _pid_is_running(old_pid):
            logger.info(f"indexing lock held by pid={old_pid} ({age:.0f}s ago), waiting")
            return False
        logger.info(
            f"removing stale lock for dead pid={old_pid} "
            f"(age={age:.0f}s)"
        )
    except Exception:
        logger.info("removing unreadable indexing lock")

    try:
        _LOCK_FILE.unlink()
    except FileNotFoundError:
        pass

    if _create_lock():
        return True

    if _LOCK_FILE.exists():
        try:
            lock_data = json.loads(_LOCK_FILE.read_text(encoding="utf-8"))
            old_pid = lock_data.get("pid")
            age = time.time() - lock_data.get("time", 0)
            logger.info(f"indexing lock won by pid={old_pid} ({age:.0f}s ago), waiting")
        except Exception:
            pass
    return False


def _release_lock():
    try:
        lock_data = json.loads(_LOCK_FILE.read_text(encoding="utf-8"))
        if lock_data.get("pid") == os.getpid():
            _LOCK_FILE.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("Failed to release indexing lock", exc_info=True)


def _wait_for_lock_release() -> bool:
    """Wait for the active indexer; return True if a stale lock was removed."""
    deadline = time.monotonic() + _LOCK_WAIT_TIMEOUT
    while time.monotonic() < deadline:
        if not _LOCK_FILE.exists():
            return False
        try:
            raw_lock = _LOCK_FILE.read_text(encoding="utf-8")
            lock_data = json.loads(raw_lock)
            old_pid = lock_data.get("pid")
            age = time.time() - lock_data.get("time", 0)
            if not _pid_is_running(old_pid):
                if _LOCK_FILE.read_text(encoding="utf-8") == raw_lock:
                    _LOCK_FILE.unlink()
                    logger.info(
                        f"removed stale lock while waiting "
                        f"(pid={old_pid}, age={age:.0f}s)"
                    )
                    return True
        except FileNotFoundError:
            return False
        except Exception:
            logger.warning("Failed to inspect indexing lock while waiting", exc_info=True)
        time.sleep(0.2)
    logger.warning("Timed out waiting for indexing lock release")
    return False


def _run_step(label: str, cmd: list[str], *, cwd: str, timeout: int):
    """Run a subprocess step with error logging. Returns True on success."""
    logger.info(f"Background indexing: {label}...")
    result = subprocess.run(
        cmd, cwd=cwd, capture_output=True, timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        logger.error(f"{label} failed (exit {result.returncode}): {stderr[-500:]}")
        return False
    stdout = result.stdout.decode("utf-8", errors="replace").strip()
    if stdout:
        logger.info(f"{label}: {stdout[-300:]}")
    return True


def _background_index():
    """Run the canonical clean + embed pipeline once per MCP startup group."""
    acquired = _acquire_lock()
    if not acquired:
        removed_stale_lock = _wait_for_lock_release()
        acquired = removed_stale_lock and _acquire_lock()
        if not acquired:
            _index_ready.set()
            return

    project_dir = Path(__file__).parent
    python = sys.executable
    cwd = str(project_dir)

    try:
        ok = _run_step(
            "clean",
            [python, str(project_dir / "clean.py"), "--incremental", "--quiet",
             "--db", DB_PATH, "--trigger", "auto"],
            cwd=cwd, timeout=300,
        )
        if not ok:
            return

        from embed import update_index
        update_index(
            Path(DB_PATH),
            trigger="auto",
            embedder_factory=_get_embedder,
        )
    except subprocess.TimeoutExpired as e:
        logger.error(f"Background indexing timed out at step: {e.cmd}")
    except Exception as e:
        logger.error(f"Background indexing failed: {e}", exc_info=True)
    finally:
        _release_lock()
        _index_ready.set()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Start background indexing (non-blocking)
    _index_thread = threading.Thread(target=_background_index, daemon=True)
    _index_thread.start()

    mcp.run(transport="stdio")
