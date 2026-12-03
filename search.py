"""Hybrid search over cleaned Claude Code, Codex, Antigravity and OpenCode conversation history.

Combines dense vector similarity (sqlite-vec + BGE-M3) with
FTS5 keyword matching for best retrieval quality.
"""

import argparse
import hashlib
import logging
import os
import sqlite3
import struct
import sys
import time
from pathlib import Path

from project_names import project_name
from source_utils import SOURCES, SOURCE_ALIASES, normalize_source
import vector_cache

# Fix Windows terminal encoding
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import numpy as np

# ---------------------------------------------------------------------------
# Vector deserialization
# ---------------------------------------------------------------------------

EMBEDDING_DIM = 1024


def serialize_f32(vec: np.ndarray) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def format_tool_overview(
    rows: list[tuple],
    *,
    total_count: int | None = None,
    max_items: int = 8,
    item_limit: int = 160,
) -> str:
    """Build a bounded tool-call preview without dropping stored details."""
    total = len(rows) if total_count is None else total_count
    pieces = []
    for row in rows[:max_items]:
        raw_name = str(row[0] or "")
        tool_kind = str(row[1] or "unknown") if len(row) > 1 else "unknown"
        summary = str(row[2] or "") if len(row) > 2 else ""
        summary = " ".join(summary.split())
        if len(summary) > item_limit:
            summary = summary[:item_limit].rstrip() + "…"
        label = f"[{raw_name}/{tool_kind}]"
        pieces.append(f"{label} {summary}".rstrip())
    if total > max_items:
        pieces.append(f"… +{total - max_items} more")
    return "; ".join(pieces)


# ---------------------------------------------------------------------------
# Search functions
# ---------------------------------------------------------------------------

def has_complete_vectors(conn: sqlite3.Connection) -> bool:
    table = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='vec_documents'"
    ).fetchone()[0] > 0
    if not table:
        return False
    meta_table = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='index_meta'"
    ).fetchone()[0] > 0
    if not meta_table:
        return False
    row = conn.execute(
        "SELECT value FROM index_meta WHERE key='dense_index_complete'"
    ).fetchone()
    return bool(row and row[0] == "1")


def _session_filter(project, source):
    conditions, params = [], []
    if project:
        conditions.append("s.project LIKE ?")
        params.append(f"%{project}%")
    if source:
        conditions.append("s.source=?")
        params.append(source)
    return " AND ".join(conditions), params


def _search_vector_cache(conn, query_vec: bytes, document_limit: int, condition: str, params: list):
    """Exact KNN over the memory-mapped vector copy (see vector_cache.py); None means use sqlite-vec."""
    try:
        query = np.frombuffer(query_vec, dtype=np.float32)
        opened = vector_cache.open_reader(conn, len(query))
        if opened is None:
            return None
        reader, rows = opened
        allowed = None
        if condition:
            # Sessions first: with a LIKE filter SQLite otherwise scans every search document.
            allowed = np.fromiter(
                (row[0] for row in conn.execute(
                    "SELECT d.id FROM sessions s "
                    "CROSS JOIN turns t ON t.session_id=s.session_id "
                    "CROSS JOIN search_documents d ON d.turn_id=t.id "
                    f"WHERE {condition}",
                    params,
                )),
                dtype=np.int64,
            )
        return reader.knn(query, document_limit, rows, allowed)
    except Exception:
        logging.getLogger("claude-history.search").warning(
            "vector cache unavailable, using sqlite-vec", exc_info=True
        )
        return None


def search_dense(conn: sqlite3.Connection, query_vec: bytes, limit: int = 20, *, project=None, source=None) -> list[tuple]:
    """Search field chunks and collapse each turn to its best distance."""
    document_limit = min(max(limit * 20, 200), 5_000)
    condition, params = _session_filter(project, source)
    document_rows = _search_vector_cache(conn, query_vec, document_limit, condition, params)
    if document_rows is None:
        restriction = (
            "AND document_id IN (SELECT d.id FROM search_documents d "
            "JOIN turns t ON t.id=d.turn_id JOIN sessions s ON s.session_id=t.session_id "
            f"WHERE {condition})" if condition else ""
        )
        document_rows = conn.execute(f"""
            SELECT document_id, distance
            FROM vec_documents
            WHERE embedding MATCH ?
            {restriction}
            ORDER BY distance
            LIMIT ?
        """, (query_vec, *params, document_limit)).fetchall()
    if not document_rows:
        return []

    document_ids = [row[0] for row in document_rows]
    turn_by_document: dict[int, int] = {}
    for start in range(0, len(document_ids), 900):
        batch = document_ids[start:start + 900]
        placeholders = ",".join("?" * len(batch))
        turn_by_document.update(
            conn.execute(
                f"SELECT id, turn_id FROM search_documents "
                f"WHERE id IN ({placeholders})",
                batch,
            ).fetchall()
        )

    best_by_turn: dict[int, float] = {}
    for document_id, distance in document_rows:
        turn_id = turn_by_document.get(document_id)
        if turn_id is None:
            continue
        previous = best_by_turn.get(turn_id)
        if previous is None or distance < previous:
            best_by_turn[turn_id] = distance
    return sorted(best_by_turn.items(), key=lambda item: item[1])[:limit]


def search_fts(conn: sqlite3.Connection, query: str, limit: int = 20, *, project=None, source=None) -> list[tuple]:
    """FTS5 keyword search. Returns [(turn_id, rank), ...]."""
    # Wrap in quotes to treat as phrase, escape internal quotes
    safe_query = '"' + query.replace('"', '""') + '"'
    condition, params = _session_filter(project, source)
    # "+rowid" keeps the filter out of FTS5's xBestIndex. Offered "rowid IN (...)", FTS5 runs
    # the MATCH once per allowed turn, which is 10-20x slower than matching once and filtering.
    restriction = (
        "AND +rowid IN (SELECT t.id FROM turns t "
        f"JOIN sessions s ON s.session_id=t.session_id WHERE {condition})"
        if condition else ""
    )
    try:
        rows = conn.execute(f"""
            SELECT rowid, rank
            FROM turns_fts
            WHERE turns_fts MATCH ?
            {restriction}
            ORDER BY rank
            LIMIT ?
        """, (safe_query, *params, limit)).fetchall()
        if rows:
            return rows
    except Exception:
        pass

    # A valid phrase query can still return no rows when all terms exist but
    # are not adjacent. Fall back to broad recall in that case as well.
    terms = query.split()
    if not terms:
        return []
    parts = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
    return conn.execute(f"""
        SELECT rowid, rank
        FROM turns_fts
        WHERE turns_fts MATCH ?
        {restriction}
        ORDER BY rank
        LIMIT ?
    """, (parts, *params, limit)).fetchall()


def hybrid_search(
    conn: sqlite3.Connection,
    query_vec: bytes,
    query_text: str,
    limit: int = 10,
    dense_weight: float = 0.6,
    fts_weight: float = 0.4,
    dense_k: int = 30,
    fts_k: int = 30,
    *, project=None, source=None,
) -> list[tuple]:
    """Hybrid search combining dense and FTS5 results via RRF (Reciprocal Rank Fusion).

    Returns [(turn_id, score), ...] sorted by score descending.
    """
    # Get results from both channels
    dense_results = search_dense(conn, query_vec, dense_k, project=project, source=source)
    fts_results = search_fts(conn, query_text, fts_k, project=project, source=source)

    # RRF scoring: score = weight * 1/(k+rank)
    K = 60  # RRF constant
    scores: dict[int, float] = {}

    for rank, (turn_id, _distance) in enumerate(dense_results):
        scores[turn_id] = scores.get(turn_id, 0) + dense_weight / (K + rank)

    for rank, (turn_id, _fts_rank) in enumerate(fts_results):
        scores[turn_id] = scores.get(turn_id, 0) + fts_weight / (K + rank)

    # Sort by score descending
    ranked = sorted(scores.items(), key=lambda x: -x[1])
    return ranked[:limit]


# ---------------------------------------------------------------------------
# Fork-aware result collapsing
# ---------------------------------------------------------------------------

def _update_fingerprint(digest, value) -> None:
    """Add one nullable scalar to a length-delimited content fingerprint."""
    if value is None:
        digest.update(b"\x00")
        return
    encoded = str(value).encode("utf-8")
    digest.update(b"\x01")
    digest.update(len(encoded).to_bytes(8, "big"))
    digest.update(encoded)


def _session_fork_roots(conn: sqlite3.Connection) -> dict[str, str]:
    """Resolve every session to the oldest known ancestor in its fork lineage."""
    parents: dict[str, str | None] = {
        str(session_id): str(parent_id) if parent_id else None
        for session_id, parent_id in conn.execute(
            "SELECT session_id, forked_from_id FROM sessions"
        )
    }
    roots: dict[str, str] = {}

    for session_id in parents:
        if session_id in roots:
            continue

        path: list[str] = []
        seen: set[str] = set()
        current = session_id
        while current not in seen:
            if current in roots:
                root = roots[current]
                break

            seen.add(current)
            path.append(current)
            parent = parents.get(current)
            if not parent:
                root = current
                break
            if parent not in parents:
                # Preserve a shared external parent ID so sibling forks still
                # collapse even when the parent's rollout was not imported.
                root = parent
                break
            current = parent
        else:
            # Corrupt cyclic ancestry should remain deterministic and must not
            # make search loop forever.
            root = min(seen)

        for member in path:
            roots[member] = root

    return roots


def _collapse_fork_duplicates(
    conn: sqlite3.Connection,
    results: list[tuple[int, float]],
) -> list[tuple[int, float, int]]:
    """Collapse exact copies of one turn within the same fork lineage.

    The fingerprint covers all stored turn content and tool/subagent payloads.
    Turn index is part of the grouping key, so a user intentionally repeating
    the same message later in one conversation remains a separate result.
    """
    if not results:
        return []

    turn_ids = [turn_id for turn_id, _score in results]
    turn_rows: dict[int, tuple] = {}
    tools_by_turn: dict[int, list[tuple]] = {}

    for start in range(0, len(turn_ids), 900):
        batch = turn_ids[start:start + 900]
        placeholders = ",".join("?" * len(batch))
        rows = conn.execute(
            f"""
            SELECT t.id, t.session_id, t.turn_index, t.user_text,
                   t.assistant_text, t.thinking, t.assistant_blocks,
                   s.source, s.project
            FROM turns t
            JOIN sessions s ON s.session_id=t.session_id
            WHERE t.id IN ({placeholders})
            """,
            batch,
        ).fetchall()
        turn_rows.update((row[0], row) for row in rows)

        tool_rows = conn.execute(
            f"""
            SELECT turn_id, tool_name, tool_kind, summary,
                   agent_prompt, agent_result, is_error
            FROM tool_calls
            WHERE turn_id IN ({placeholders})
            ORDER BY turn_id, id
            """,
            batch,
        ).fetchall()
        for tool_row in tool_rows:
            tools_by_turn.setdefault(tool_row[0], []).append(tool_row[1:])

    fork_roots = _session_fork_roots(conn)
    group_positions: dict[tuple, int] = {}
    collapsed: list[tuple[int, float, int]] = []

    for turn_id, score in results:
        row = turn_rows.get(turn_id)
        if row is None:
            collapsed.append((turn_id, score, 1))
            continue

        (
            _turn_id,
            session_id,
            turn_index,
            user_text,
            assistant_text,
            thinking,
            assistant_blocks,
            source,
            project,
        ) = row

        digest = hashlib.sha256()
        for value in (
            user_text,
            assistant_text,
            thinking,
            assistant_blocks,
        ):
            _update_fingerprint(digest, value)
        for tool_row in tools_by_turn.get(turn_id, []):
            digest.update(b"\x02")
            for value in tool_row:
                _update_fingerprint(digest, value)

        key = (
            source or "",
            project or "",
            fork_roots.get(session_id, session_id),
            turn_index,
            digest.digest(),
        )
        existing_position = group_positions.get(key)
        if existing_position is None:
            group_positions[key] = len(collapsed)
            collapsed.append((turn_id, score, 1))
            continue

        representative_id, representative_score, duplicate_count = (
            collapsed[existing_position]
        )
        collapsed[existing_position] = (
            representative_id,
            representative_score,
            duplicate_count + 1,
        )

    return collapsed


# ---------------------------------------------------------------------------
# Unified search (single entry point for all callers)
# ---------------------------------------------------------------------------

def unified_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    mode: str = "hybrid",
    limit: int = 10,
    project: str | None = None,
    source: str | None = None,
    embed_fn=None,
) -> list[tuple[int, float, int]]:
    """High-level search with fetch-filter-trim pipeline.

    Args:
        embed_fn: callable(query_str) -> serialized_vector_bytes.
                  Required for dense/hybrid; omit to force FTS fallback.
    """
    limit = max(1, min(limit, 100))
    if source:
        source = normalize_source(source)

    fetch_multiplier = 20 if project or source else 10
    fetch_n = min(limit * fetch_multiplier, 1_000)
    has_vec = has_complete_vectors(conn)

    if mode == "fts" or not has_vec or not embed_fn:
        fts_results = search_fts(conn, query, fetch_n, project=project, source=source)
        results = [(tid, -rank) for tid, rank in fts_results]

    elif mode == "dense":
        query_vec = embed_fn(query)
        dense_results = search_dense(conn, query_vec, fetch_n, project=project, source=source)
        max_dist = max((d for _, d in dense_results), default=1.0) or 1.0
        results = [(tid, 1 - dist / max_dist) for tid, dist in dense_results]

    else:
        query_vec = embed_fn(query)
        results = hybrid_search(conn, query_vec, query, fetch_n,
                                dense_k=fetch_n, fts_k=fetch_n, project=project, source=source)

    if project or source:
        tids = [tid for tid, _ in results]
        if tids:
            ph = ",".join("?" * len(tids))
            session_rows = conn.execute(
                f"SELECT t.id, s.project, s.source FROM turns t "
                f"JOIN sessions s ON s.session_id=t.session_id "
                f"WHERE t.id IN ({ph})", tids,
            ).fetchall()
            session_map = {
                row[0]: (row[1], row[2])
                for row in session_rows
            }
            results = [
                (tid, score)
                for tid, score in results
                if (
                    not project
                    or project.lower()
                    in (session_map.get(tid, ("", ""))[0] or "").lower()
                )
                and (
                    not source
                    or session_map.get(tid, ("", ""))[1] == source
                )
            ]

    return _collapse_fork_duplicates(conn, results)[:limit]


# ---------------------------------------------------------------------------
# Result formatting
# ---------------------------------------------------------------------------

def format_results(conn: sqlite3.Connection, results: list[tuple], verbose: bool = False) -> str:
    """Format search results for display."""
    if not results:
        return "No results found."

    lines = []
    for i, (turn_id, score, duplicate_count) in enumerate(results, 1):
        row = conn.execute("""
            SELECT t.user_text, t.assistant_text, t.timestamp,
                   s.project, s.source, t.session_id, t.turn_index
            FROM turns t
            JOIN sessions s ON s.session_id = t.session_id
            WHERE t.id = ?
        """, (turn_id,)).fetchone()

        if not row:
            continue

        (
            user_text,
            assistant_text,
            timestamp,
            project,
            source,
            session_id,
            turn_index,
        ) = row
        project_label = project_name(project, "?")
        date = timestamp[:10] if timestamp else "?"

        # Tool calls for this turn
        tools = conn.execute(
            "SELECT tool_name, tool_kind, summary FROM tool_calls "
            "WHERE turn_id=? ORDER BY id LIMIT 8",
            (turn_id,),
        ).fetchall()
        tool_count = conn.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE turn_id=?",
            (turn_id,),
        ).fetchone()[0]
        tool_names = format_tool_overview(
            tools,
            total_count=tool_count,
        )

        lines.append(f"{'─' * 60}")
        duplicate_note = (
            f"  (+{duplicate_count - 1} fork copies collapsed)"
            if duplicate_count > 1
            else ""
        )
        lines.append(
            f"#{i}  score={score:.4f}  [{source}/{project_label}] {date}  "
            f"session={session_id} turn={turn_index}{duplicate_note}"
        )
        if tool_names:
            lines.append(f"  Tools: {tool_names}")

        # User text (truncated)
        user_preview = (user_text or "")[:200]
        if len(user_text or "") > 200:
            user_preview += "..."
        lines.append(f"  User: {user_preview}")

        # Assistant text (truncated)
        if verbose:
            asst_preview = (assistant_text or "")[:500]
            if len(assistant_text or "") > 500:
                asst_preview += "..."
        else:
            asst_preview = (assistant_text or "")[:150]
            if len(assistant_text or "") > 150:
                asst_preview += "..."
        lines.append(f"  Assistant: {asst_preview}")

    lines.append(f"{'─' * 60}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def find_sessions(conn: sqlite3.Connection, session_ref: str) -> list[tuple]:
    """Resolve a session reference to (session_id, source, project, start, end) rows.

    Accepts a full session ID or any substring of one. Surrounding backticks
    and a trailing ellipsis (as older output printed shortened IDs) are
    ignored. An exact ID match wins over substring matches.
    """
    ref = session_ref.strip().strip("`").strip()
    for suffix in ("…", "..."):
        if ref.endswith(suffix):
            ref = ref[: -len(suffix)].rstrip()
    if not ref:
        return []
    columns = "session_id, source, project, start_time, end_time"
    exact = conn.execute(
        f"SELECT {columns} FROM sessions WHERE session_id = ?",
        (ref,),
    ).fetchall()
    if exact:
        return exact
    return conn.execute(
        f"SELECT {columns} FROM sessions WHERE instr(session_id, ?) > 0 "
        "ORDER BY start_time DESC",
        (ref,),
    ).fetchall()


def read_session(conn: sqlite3.Connection, session_id: str, offset: int = 0, limit: int = 20, verbose: bool = False) -> str:
    """Read turns from a specific session."""
    sessions = find_sessions(conn, session_id)

    if not sessions:
        return f"No session found matching '{session_id}'"
    if len(sessions) > 1:
        lines = [f"Multiple sessions match '{session_id}':"]
        for sid, source, proj, start, _ in sessions:
            proj_name = Path(proj).name if proj else "?"
            lines.append(
                f"  {sid}  [{source}/{proj_name}]  {start or '?'}"
            )
        return "\n".join(lines)

    sid, source, project, start_time, end_time = sessions[0]
    project_label = project_name(project, "?")

    total_turns = conn.execute(
        "SELECT COUNT(*) FROM turns WHERE session_id=?", (sid,)
    ).fetchone()[0]

    turns = conn.execute("""
        SELECT t.id, t.turn_index, t.timestamp, t.user_text, t.assistant_text, t.thinking
        FROM turns t
        WHERE t.session_id = ?
        ORDER BY t.turn_index
        LIMIT ? OFFSET ?
    """, (sid, limit, offset)).fetchall()

    lines = []
    lines.append(f"Session: {sid}")
    lines.append(f"Source: {source}")
    lines.append(f"Project: {project_label}  ({project})")
    lines.append(f"Time: {start_time or '?'} → {end_time or '?'}")
    lines.append(f"Turns: {total_turns} total, showing {offset}-{offset + len(turns) - 1}")
    lines.append(f"{'═' * 60}")

    for turn_id, turn_idx, ts, user_text, asst_text, thinking in turns:
        tools = conn.execute(
            "SELECT tool_name, tool_kind, summary, agent_prompt, agent_result "
            "FROM tool_calls WHERE turn_id=?",
            (turn_id,),
        ).fetchall()

        date_str = ts[:19].replace("T", " ") if ts else ""
        lines.append(f"\n{'─' * 60}")
        lines.append(f"Turn {turn_idx}  [{date_str}]")

        if user_text:
            lines.append(f"\n  User: {user_text}")

        if thinking:
            preview = thinking if verbose else thinking[:300]
            if not verbose and len(thinking) > 300:
                preview += f"... ({len(thinking)} chars)"
            lines.append(f"\n  Thinking: {preview}")

        if asst_text:
            preview = asst_text if verbose else asst_text[:500]
            if not verbose and len(asst_text) > 500:
                preview += f"... ({len(asst_text)} chars)"
            lines.append(f"\n  Assistant: {preview}")

        if tools:
            lines.append(f"\n  Tools ({len(tools)}):")
            for tn, tk, ts_, ap, ar in tools:
                lines.append(f"    [{tn} / {tk}] {ts_ or ''}")
                if ap:
                    ap_preview = ap[:200] + "..." if len(ap) > 200 else ap
                    lines.append(f"      Prompt: {ap_preview}")
                if ar:
                    ar_preview = ar[:200] + "..." if len(ar) > 200 else ar
                    lines.append(f"      Result: {ar_preview}")

    lines.append(f"\n{'═' * 60}")
    if offset + limit < total_turns:
        lines.append(f"More turns available. Use --offset {offset + limit} to continue.")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description="Search or read Claude Code, Codex, Antigravity and OpenCode conversation history."
    )
    sub = parser.add_subparsers(dest="command", help="Command")

    # --- search subcommand ---
    p_search = sub.add_parser("search", help="Search conversations")
    p_search.add_argument("query", nargs="+", help="Search query")
    p_search.add_argument(
        "--limit", "-n", type=int, default=10,
        help="Number of results (default: 10)",
    )
    p_search.add_argument(
        "--mode", choices=["hybrid", "dense", "fts"], default="hybrid",
        help="Search mode (default: hybrid)",
    )
    p_search.add_argument(
        "--verbose", "-v", action="store_true",
        help="Show longer result previews",
    )
    p_search.add_argument(
        "--project", type=str, default=None,
        help="Filter by project name substring",
    )
    p_search.add_argument(
        "--source", choices=[*SOURCES, *SOURCE_ALIASES], default=None,
        help="Filter by conversation source",
    )

    # --- read subcommand ---
    p_read = sub.add_parser("read", help="Read a specific session")
    p_read.add_argument("session", help="Session ID (or substring)")
    p_read.add_argument(
        "--offset", type=int, default=0,
        help="Start from this turn index (default: 0)",
    )
    p_read.add_argument(
        "--limit", "-n", type=int, default=20,
        help="Number of turns to show (default: 20)",
    )
    p_read.add_argument(
        "--verbose", "-v", action="store_true",
        help="Show full text without truncation",
    )

    # --- list subcommand ---
    p_list = sub.add_parser("list", help="List sessions")
    p_list.add_argument(
        "--project", type=str, default=None,
        help="Filter by project name substring",
    )
    p_list.add_argument(
        "--source", choices=[*SOURCES, *SOURCE_ALIASES], default=None,
        help="Filter by conversation source",
    )
    p_list.add_argument(
        "--limit", "-n", type=int, default=20,
        help="Number of sessions to show (default: 20)",
    )

    # Common args
    parser.add_argument(
        "--db", type=Path, default=Path("history.db"),
        help="Database path (default: ./history.db)",
    )
    args = parser.parse_args()

    # Backward compat: no subcommand = search
    if args.command is None:
        parser.print_help()
        sys.exit(0)

    if not args.db.exists():
        print(f"Error: database not found: {args.db}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(str(args.db))

    if args.command == "list":
        query = (
            "SELECT s.session_id, s.source, s.project, s.start_time, "
            "COUNT(t.id) as turns FROM sessions s "
            "LEFT JOIN turns t ON s.session_id = t.session_id"
        )
        params = []
        conditions = []
        if args.project:
            conditions.append("s.project LIKE ?")
            params.append(f"%{args.project}%")
        if args.source:
            conditions.append("s.source = ?")
            params.append(normalize_source(args.source))
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " GROUP BY s.session_id ORDER BY s.start_time DESC LIMIT ?"
        params.append(args.limit)

        rows = conn.execute(query, params).fetchall()
        for sid, source, proj, start, turns in rows:
            proj_name = Path(proj).name if proj else "?"
            date = start[:10] if start else "?"
            print(
                f"  {sid}  {turns:4d} turns  "
                f"[{source}/{proj_name}]  {date}"
            )
        print(f"\n{len(rows)} sessions")

    elif args.command == "read":
        print(read_session(conn, args.session, args.offset, args.limit, args.verbose))

    elif args.command == "search":
        query = " ".join(args.query)

        # Check if the field-chunk vector index exists.
        has_vec = has_complete_vectors(conn)

        if args.mode in ("hybrid", "dense") and has_vec:
            import sqlite_vec
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)

        t0 = time.time()

        embed_fn = None
        if args.mode in ("hybrid", "dense") and has_vec:
            from embed_service import embed_texts
            embed_fn = lambda q: serialize_f32(embed_texts([q])[0])
        elif not has_vec and args.mode != "fts":
            print("Warning: no embeddings found, falling back to FTS search.", file=sys.stderr)

        results = unified_search(
            conn, query, mode=args.mode, limit=args.limit,
            project=args.project, source=args.source, embed_fn=embed_fn,
        )
        elapsed = time.time() - t0

        print(f'Search: "{query}" ({args.mode} mode, {elapsed:.2f}s)\n')
        print(format_results(conn, results, args.verbose))
        print(f"\n{len(results)} results")

    conn.close()


if __name__ == "__main__":
    main()
