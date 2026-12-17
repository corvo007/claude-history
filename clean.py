"""Claude Code, Codex, Antigravity and OpenCode conversation history cleaner.

Reads native JSONL and SQLite session records and produces one structured
SQLite database with cleaned conversation data.
"""

import argparse
import json
import logging
import os
import re
import sqlite3
import sys

os.environ.setdefault("PYTHONUNBUFFERED", "1")
if not sys.stdout.line_buffering:
    sys.stdout.reconfigure(line_buffering=True)
from pathlib import Path

from codex_source import (
    CODEX_SESSIONS_DIR,
    discover_codex_sessions,
    discover_state_db,
    load_thread_metadata,
    process_codex_file,
)
from antigravity_source import (
    ANTIGRAVITY_CONVERSATIONS_DIR,
    load_conversation_metadata,
    process_antigravity_database,
)
from cline_source import (
    CLINE_ORIGINATORS,
    default_cline_roots,
    discover_cline_tasks,
    load_task_history_index,
    process_cline_file,
)
from copilot_source import (
    default_vscode_user_dirs,
    discover_copilot_sessions,
    process_copilot_file,
)
from cursor_source import CURSOR_STATE_DB, process_cursor_database
from gemini_source import GEMINI_TMP_DIR, discover_gemini_sessions, process_gemini_file
from opencode_source import OPENCODE_DB, process_opencode_database
from source_utils import SOURCES, fingerprint
from tool_normalization import (
    classify_tool,
    normalize_tool_call,
    retains_agent_result,
)

_log_file = Path(__file__).parent / "indexing.log"
_fh = logging.FileHandler(_log_file, encoding="utf-8")
_fh.setFormatter(logging.Formatter(f"%(asctime)s %(levelname)s [clean:{os.getpid()}] %(message)s"))
_logger = logging.getLogger("claude-history.clean")
_logger.setLevel(logging.INFO)
_logger.addHandler(_fh)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"
CLEAN_PROJECTION_VERSION = "3"

SKIP_TYPES = frozenset({
    "system", "progress", "queue-operation", "file-history-snapshot",
    "permission-mode", "last-prompt", "attachment", "agent-name",
    "custom-title", "teleported-from",
})

SKIP_USER_PREFIXES = (
    "Context: This summary will be shown",
)

_STRIP_TAGS = re.compile(
    r"<(system-reminder|task-notification|local-command-caveat"
    r"|local-command-stdout|command-name|command-message|command-args"
    r"|bash-input|bash-stdout|bash-stderr|user-prompt-submit-hook)"
    r">[\s\S]*?</\1>",
)

# ---------------------------------------------------------------------------
# SQLite schema
# ---------------------------------------------------------------------------

SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    source       TEXT NOT NULL DEFAULT 'claude',
    source_path  TEXT,
    project      TEXT,
    start_time   TEXT,
    end_time     TEXT,
    version      TEXT,
    git_branch   TEXT,
    summary      TEXT,
    forked_from_id TEXT,
    originator   TEXT,
    title        TEXT,
    thread_source TEXT,
    model        TEXT,
    reasoning_effort TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL REFERENCES sessions(session_id),
    turn_index     INTEGER NOT NULL,
    timestamp      TEXT,
    user_text      TEXT,
    assistant_text TEXT,
    thinking       TEXT,
    assistant_blocks TEXT
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id       INTEGER NOT NULL REFERENCES turns(id),
    tool_name     TEXT,
    tool_kind     TEXT NOT NULL DEFAULT 'unknown',
    summary       TEXT,
    agent_prompt  TEXT,
    agent_result  TEXT,
    is_error      INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sync_state (
    file_path  TEXT PRIMARY KEY,
    mtime      REAL,
    size       INTEGER
);

CREATE TABLE IF NOT EXISTS source_sync_state (
    source_path TEXT NOT NULL,
    session_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (source_path, session_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, turn_index);
CREATE INDEX IF NOT EXISTS idx_tool_calls_turn ON tool_calls(turn_id);
CREATE INDEX IF NOT EXISTS idx_tool_calls_name ON tool_calls(tool_name);
"""

# ---------------------------------------------------------------------------
# Tool summary extraction
# ---------------------------------------------------------------------------

def summarize_tool(name: str, inp: dict) -> str:
    """Backward-compatible wrapper around the shared normalizer."""
    normalized = normalize_tool_call("claude", name, inp)
    return normalized["summary"] if normalized else ""


# ---------------------------------------------------------------------------
# JSONL parsing
# ---------------------------------------------------------------------------

def _strip_system_tags(text: str) -> str:
    """Remove system-injected XML blocks from text."""
    return _STRIP_TAGS.sub("", text).strip()


def extract_text_from_content(content) -> str:
    """Extract plain text from a message content field."""
    if isinstance(content, str):
        return _strip_system_tags(content)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return _strip_system_tags("\n".join(parts))
    return ""


def extract_thinking_from_content(content) -> str:
    """Extract thinking blocks from assistant content."""
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "thinking":
            parts.append(block.get("thinking", ""))
    return "\n".join(parts)


def extract_tool_uses(content) -> list[dict]:
    """Extract tool_use blocks from assistant content."""
    if not isinstance(content, list):
        return []
    tools = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            tools.append({
                "id": block.get("id", ""),
                "name": block.get("name", ""),
                "input": block.get("input", {}),
            })
    return tools


def extract_tool_results(content) -> dict[str, dict]:
    """Extract tool_result blocks, keyed by tool_use_id."""
    if not isinstance(content, list):
        return {}
    results = {}
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            tool_use_id = block.get("tool_use_id", "")
            result_content = block.get("content", "")
            if isinstance(result_content, list):
                # Extract text from structured content
                text_parts = []
                for sub in result_content:
                    if isinstance(sub, dict) and sub.get("type") == "text":
                        text_parts.append(sub.get("text", ""))
                result_content = "\n".join(text_parts)
            is_error = block.get("is_error", False)
            results[tool_use_id] = {
                "content": result_content,
                "is_error": is_error,
            }
    return results


def _is_system_injected(text: str) -> bool:
    """Check if text is a system-injected prompt (not real user input)."""
    stripped = text.strip()
    return any(stripped.startswith(p) for p in SKIP_USER_PREFIXES)


def has_user_text(content) -> bool:
    """Check if a user message has actual text (not just tool_results or system injections)."""
    if isinstance(content, str):
        return bool(content.strip()) and not _is_system_injected(content)
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "").strip()
                if text and not _is_system_injected(text):
                    return True
    return False


def parse_session(lines: list[dict]) -> dict:
    """Parse a session's JSONL lines into structured data.

    Returns {meta: {...}, turns: [{user_text, assistant_text, thinking, tools, timestamp}, ...]}
    """
    meta = {
        "session_id": None,
        "source": "claude",
        "source_path": None,
        "project": None,
        "start_time": None,
        "end_time": None,
        "version": None,
        "git_branch": None,
        "summary": None,
        "forked_from_id": None,
        "originator": "Claude Code",
        "title": None,
        "thread_source": "user",
        "model": None,
        "reasoning_effort": None,
    }
    turns: list[dict] = []
    current_turn = None

    # Pending tool calls: ordinary results update only error status; sub-agent
    # results are also retained in full.
    pending_tools: dict[str, dict] = {}

    _summary_re = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)

    for obj in lines:
        msg_type = obj.get("type", "")

        if msg_type in SKIP_TYPES:
            continue

        # Extract session metadata from any message that has it
        if not meta["session_id"] and obj.get("sessionId"):
            meta["session_id"] = obj.get("sessionId")
        if not meta["project"] and obj.get("cwd"):
            meta["project"] = obj.get("cwd")
        if not meta["version"] and obj.get("version"):
            meta["version"] = obj.get("version")
        if not meta["git_branch"] and obj.get("gitBranch"):
            meta["git_branch"] = obj.get("gitBranch")

        timestamp = obj.get("timestamp")
        if timestamp:
            if not meta["start_time"]:
                meta["start_time"] = timestamp
            meta["end_time"] = timestamp

        if msg_type == "user":
            msg = obj.get("message", {})
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")

            # Always correlate tool_results first.  Ordinary output content is
            # discarded; sub-agent output is retained in full.
            if current_turn is not None:
                tool_results = extract_tool_results(content)
                for tool_use_id, result in tool_results.items():
                    tool = pending_tools.pop(tool_use_id, None)
                    if tool is not None:
                        tool["is_error"] = result["is_error"]
                        if retains_agent_result(tool["tool_kind"]):
                            for tc in current_turn["tools"]:
                                if tc.get("_tool_use_id") != tool_use_id:
                                    continue
                                tc["agent_result"] = result["content"]
                                break

            # User message with tool_results only → part of ongoing turn
            if not has_user_text(content):
                continue

            # New turn starts
            if current_turn is not None:
                turns.append(current_turn)

            current_turn = {
                "timestamp": timestamp,
                "user_text": extract_text_from_content(content),
                "assistant_text": "",
                "thinking": "",
                "tools": [],
                "blocks": [],
            }
            pending_tools = {}

        elif msg_type == "assistant":
            if current_turn is None:
                # Assistant message before any user message — create implicit turn
                current_turn = {
                    "timestamp": timestamp,
                    "user_text": "",
                    "assistant_text": "",
                    "thinking": "",
                    "tools": [],
                    "blocks": [],
                }

            msg = obj.get("message", {})
            if not isinstance(msg, dict):
                continue
            content = msg.get("content", [])

            # Extract summary from raw content before stripping
            if not meta["summary"]:
                raw_text = ""
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            raw_text += block.get("text", "")
                elif isinstance(content, str):
                    raw_text = content
                m = _summary_re.search(raw_text)
                if m:
                    meta["summary"] = m.group(1).strip()

            # Build ordered blocks + accumulate flat fields
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type", "")

                    if btype == "text":
                        text = _strip_system_tags(block.get("text", ""))
                        if text:
                            current_turn["blocks"].append({"type": "text", "text": text})
                            if current_turn["assistant_text"]:
                                current_turn["assistant_text"] += "\n" + text
                            else:
                                current_turn["assistant_text"] = text

                    elif btype == "thinking":
                        thinking = block.get("thinking", "")
                        if thinking:
                            current_turn["blocks"].append({"type": "thinking", "text": thinking})
                            if current_turn["thinking"]:
                                current_turn["thinking"] += "\n" + thinking
                            else:
                                current_turn["thinking"] = thinking

                    elif btype == "tool_use":
                        tool_name = block.get("name", "")
                        tool_input = block.get("input", {})
                        tool_id = block.get("id", "")
                        tc = normalize_tool_call(
                            "claude",
                            tool_name,
                            tool_input,
                        )
                        if tc is None:
                            continue
                        tc["_tool_use_id"] = tool_id
                        current_turn["blocks"].append({
                            "type": "tool_use",
                            "tool_name": tool_name,
                            "tool_kind": tc["tool_kind"],
                            "summary": tc["summary"],
                        })
                        current_turn["tools"].append(tc)
                        pending_tools[tool_id] = tc

            elif isinstance(content, str):
                text = _strip_system_tags(content)
                if text:
                    current_turn["blocks"].append({"type": "text", "text": text})
                    if current_turn["assistant_text"]:
                        current_turn["assistant_text"] += "\n" + text
                    else:
                        current_turn["assistant_text"] = text

    # Don't forget the last turn
    if current_turn is not None:
        turns.append(current_turn)

    # Drop empty turns and summary-only turns
    def _is_real_turn(t: dict) -> bool:
        if t["user_text"]:
            return True
        asst = (t["assistant_text"] or "").strip()
        if not asst:
            return bool(t.get("tools")) or bool(t.get("thinking"))
        # Drop turns that are only a <summary> block
        cleaned = _summary_re.sub("", asst).strip()
        return bool(cleaned)

    turns = [t for t in turns if _is_real_turn(t)]

    # Drop sessions where no turn has user text (summary prompt artifacts)
    if turns and not any(t["user_text"] for t in turns):
        turns = []

    return {"meta": meta, "turns": turns}


# ---------------------------------------------------------------------------
# SQLite output
# ---------------------------------------------------------------------------

def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA_SQL)

    migrations = {
        "sessions": {
            "summary": "TEXT",
            "source": "TEXT NOT NULL DEFAULT 'claude'",
            "source_path": "TEXT",
            "forked_from_id": "TEXT",
            "originator": "TEXT",
            "title": "TEXT",
            "thread_source": "TEXT",
            "model": "TEXT",
            "reasoning_effort": "TEXT",
        },
        "turns": {
            "assistant_blocks": "TEXT",
        },
        "tool_calls": {
            "tool_kind": "TEXT NOT NULL DEFAULT 'unknown'",
        },
    }
    for table, columns in migrations.items():
        existing = {
            row[1] for row in conn.execute(f"PRAGMA table_info({table})")
        }
        for column, declaration in columns.items():
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {declaration}"
                )

    conn.execute(
        "UPDATE sessions SET source='claude' "
        "WHERE source IS NULL OR source=''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tool_calls_kind "
        "ON tool_calls(tool_kind)"
    )
    # Some recovered Claude sessions no longer have raw JSONL files.  Their
    # existing summaries and conversation text are valuable, so migrate the
    # canonical kind from the raw name instead of deleting or re-parsing them.
    legacy_tools = conn.execute(
        "SELECT id, tool_name FROM tool_calls "
        "WHERE tool_kind IS NULL OR tool_kind='unknown'"
    ).fetchall()
    kind_updates = []
    for tool_id, tool_name in legacy_tools:
        tool_kind = classify_tool(tool_name or "")
        if tool_kind != "unknown":
            kind_updates.append((tool_kind, tool_id))
    if kind_updates:
        conn.executemany(
            "UPDATE tool_calls SET tool_kind=? WHERE id=?",
            kind_updates,
        )
        mark_dense_index_stale(conn)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS clean_meta ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    projection_row = conn.execute(
        "SELECT value FROM clean_meta WHERE key='projection_version'"
    ).fetchone()
    if not projection_row or projection_row[0] != CLEAN_PROJECTION_VERSION:
        # Parser rules changed.  Clearing sync_state makes the next
        # incremental run re-read every raw file instead of leaving old rows
        # with unknown kinds or obsolete summaries.
        conn.execute("DELETE FROM sync_state")
        conn.execute(
            "INSERT INTO clean_meta(key, value) VALUES "
            "('projection_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (CLEAN_PROJECTION_VERSION,),
        )
    conn.commit()
    return conn


def mark_dense_index_stale(conn: sqlite3.Connection) -> None:
    """Hide dense vectors until the next embed run; used by the legacy tool_kind migration."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS index_meta ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO index_meta(key, value) VALUES "
        "('dense_index_complete', '0') "
        "ON CONFLICT(key) DO UPDATE SET value='0'"
    )


def write_session(conn: sqlite3.Connection, data: dict):
    meta = data["meta"]
    session_id = meta["session_id"]
    if not session_id:
        return

    # Writing a session does not hide dense search: the replaced turns' search documents are
    # deleted below, so their old vectors are dropped at query time, and the new turns are found
    # by FTS until the embed step gives them vectors.

    # Upsert session
    conn.execute(
        """INSERT INTO sessions (
               session_id, source, source_path, project, start_time, end_time,
               version, git_branch, summary, forked_from_id, originator, title,
               thread_source, model, reasoning_effort
           )
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(session_id) DO UPDATE SET
               source=excluded.source,
               source_path=excluded.source_path,
               project=excluded.project,
               start_time=excluded.start_time,
               end_time=excluded.end_time,
               version=excluded.version,
               git_branch=excluded.git_branch,
               summary=excluded.summary,
               forked_from_id=excluded.forked_from_id,
               originator=excluded.originator,
               title=excluded.title,
               thread_source=excluded.thread_source,
               model=excluded.model,
               reasoning_effort=excluded.reasoning_effort""",
        (
            session_id,
            meta.get("source", "claude"),
            meta.get("source_path"),
            meta["project"],
            meta["start_time"],
            meta["end_time"],
            meta["version"],
            meta["git_branch"],
            meta.get("summary"),
            meta.get("forked_from_id"),
            meta.get("originator"),
            meta.get("title"),
            meta.get("thread_source"),
            meta.get("model"),
            meta.get("reasoning_effort"),
        ),
    )

    # Delete existing turns for this session (for re-processing)
    existing_turn_ids = [
        row[0] for row in
        conn.execute("SELECT id FROM turns WHERE session_id=?", (session_id,)).fetchall()
    ]
    if existing_turn_ids:
        placeholders = ",".join("?" * len(existing_turn_ids))
        conn.execute(f"DELETE FROM tool_calls WHERE turn_id IN ({placeholders})", existing_turn_ids)
        has_documents = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='search_documents'"
        ).fetchone()
        if has_documents:
            conn.execute(
                f"DELETE FROM search_documents "
                f"WHERE turn_id IN ({placeholders})",
                existing_turn_ids,
            )
        # FTS rebuild is handled by embed.py's populate_fts()
        conn.execute("DELETE FROM turns WHERE session_id=?", (session_id,))

    # Insert turns
    for i, turn in enumerate(data["turns"]):
        blocks_json = json.dumps(turn.get("blocks", []), ensure_ascii=False) if turn.get("blocks") else None
        cursor = conn.execute(
            """INSERT INTO turns (session_id, turn_index, timestamp, user_text, assistant_text, thinking, assistant_blocks)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (session_id, i, turn["timestamp"], turn["user_text"],
             turn["assistant_text"], turn["thinking"] or None, blocks_json),
        )
        turn_id = cursor.lastrowid

        for tc in turn["tools"]:
            conn.execute(
                """INSERT INTO tool_calls (
                       turn_id, tool_name, tool_kind, summary,
                       agent_prompt, agent_result, is_error
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (turn_id, tc["tool_name"], tc["tool_kind"], tc["summary"],
                 tc.get("agent_prompt"), tc.get("agent_result"),
                 1 if tc.get("is_error") else 0),
            )


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def discover_sessions(
    source_dir: Path,
    project_filter: str | None = None,
    session_filter: str | None = None,
) -> list[Path]:
    """Find all session JSONL files, excluding agent files."""
    files = []
    for project_dir in sorted(source_dir.iterdir()):
        if not project_dir.is_dir():
            continue
        if project_filter and project_filter not in str(project_dir):
            continue
        for f in sorted(project_dir.glob("*.jsonl")):
            if f.name.startswith("agent-"):
                continue
            if session_filter and session_filter not in f.stem:
                continue
            files.append(f)
    return files


def get_file_stat(fpath: Path) -> tuple[float, int]:
    """Return (mtime, size) for a file, captured once to avoid races."""
    stat = fpath.stat()
    return stat.st_mtime, stat.st_size


def should_process(conn: sqlite3.Connection, fpath: Path, mtime: float, size: int) -> bool:
    """Check if file needs reprocessing based on mtime/size."""
    row = conn.execute(
        "SELECT mtime, size FROM sync_state WHERE file_path=?",
        (str(fpath),),
    ).fetchone()
    if row and row[0] == mtime and row[1] == size:
        return False
    return True


def mark_processed(conn: sqlite3.Connection, fpath: Path, mtime: float, size: int):
    conn.execute(
        """INSERT INTO sync_state (file_path, mtime, size)
           VALUES (?, ?, ?)
           ON CONFLICT(file_path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size""",
        (str(fpath), mtime, size),
    )


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def process_file(fpath: Path) -> dict | None:
    """Read and parse a single JSONL session file."""
    lines = []
    with open(fpath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                lines.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if not lines:
        return None
    data = parse_session(lines)
    data["meta"]["source_path"] = str(fpath)
    return data


def import_database_sessions(conn, datasets, *, incremental=False, project=None, session=None):
    """Import SQLite projections per session, without caching filtered batches.

    Fingerprints cover cleaned data rather than database file stats. WAL-only
    updates, title edits and session deletion of all messages are detected;
    unrelated auth/account writes do not churn turn IDs and dense vectors.
    """
    processed = skipped = turns = tools = 0
    for data in datasets:
        meta = data["meta"]
        if project and project.lower() not in (meta.get("project") or "").lower():
            continue
        if session and session not in meta["session_id"]:
            continue
        digest = fingerprint(data)
        key = (meta["source_path"], meta["session_id"])
        previous = conn.execute(
            "SELECT fingerprint FROM source_sync_state WHERE source_path=? AND session_id=?", key,
        ).fetchone()
        if incremental and previous and previous[0] == digest:
            skipped += 1
            continue
        write_session(conn, data)
        conn.execute(
            "INSERT INTO source_sync_state VALUES (?, ?, ?) "
            "ON CONFLICT(source_path,session_id) DO UPDATE SET fingerprint=excluded.fingerprint",
            (*key, digest),
        )
        processed += 1
        turns += len(data["turns"])
        tools += sum(len(t["tools"]) for t in data["turns"])
    return processed, skipped, turns, tools


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Clean Claude Code, Codex, Antigravity and OpenCode history into one "
            "structured SQLite database."
        )
    )
    parser.add_argument(
        "--source", type=Path, default=CLAUDE_PROJECTS_DIR,
        help=f"Claude Code source directory (default: {CLAUDE_PROJECTS_DIR})",
    )
    parser.add_argument(
        "--codex-source", type=Path, default=CODEX_SESSIONS_DIR,
        help=f"Codex rollout directory (default: {CODEX_SESSIONS_DIR})",
    )
    parser.add_argument(
        "--source-type",
        choices=["all", *SOURCES],
        default="all",
        help="Sources to import (default: all available sources)",
    )
    parser.add_argument(
        "--codex-state-db",
        type=Path,
        default=None,
        help=(
            "Optional Codex state SQLite for titles and thread metadata "
            "(default: newest ~/.codex/state_*.sqlite)"
        ),
    )
    parser.add_argument(
        "--opencode-db", type=Path, default=OPENCODE_DB,
        help=f"OpenCode SQLite database (default: {OPENCODE_DB})",
    )
    parser.add_argument(
        "--antigravity-source", type=Path, default=ANTIGRAVITY_CONVERSATIONS_DIR,
        help=f"Antigravity conversation database directory (default: {ANTIGRAVITY_CONVERSATIONS_DIR})",
    )
    parser.add_argument(
        "--gemini-source", type=Path, default=GEMINI_TMP_DIR,
        help=f"Gemini CLI tmp directory (default: {GEMINI_TMP_DIR})",
    )
    parser.add_argument(
        "--cursor-db", type=Path, default=CURSOR_STATE_DB,
        help=f"Cursor global state.vscdb path (default: {CURSOR_STATE_DB})",
    )
    parser.add_argument(
        "--copilot-source", type=Path, default=None,
        help="VS Code User dir or chatSessions dir for GitHub Copilot Chat (default: auto-detect)",
    )
    parser.add_argument(
        "--cline-source", type=Path, default=None,
        help="Cline globalStorage extension directory (default: auto-detect across IDEs)",
    )
    parser.add_argument(
        "--roo-source", type=Path, default=None,
        help="Roo Code globalStorage extension directory (default: auto-detect across IDEs)",
    )
    parser.add_argument(
        "--kilo-source", type=Path, default=None,
        help="Kilo Code globalStorage extension directory (default: auto-detect across IDEs)",
    )
    parser.add_argument(
        "--db", type=Path, default=Path("history.db"),
        help="Output database path (default: ./history.db)",
    )
    parser.add_argument(
        "--project", type=str, default=None,
        help="Filter by project path substring",
    )
    parser.add_argument(
        "--session", type=str, default=None,
        help="Filter by session ID substring",
    )
    parser.add_argument(
        "--incremental", action="store_true",
        help="Skip files that haven't changed since last run",
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true",
        help="Suppress per-file progress details",
    )
    parser.add_argument(
        "--trigger", type=str, default="manual",
        help="Trigger source tag for logging (e.g. auto, manual, hook)",
    )
    args = parser.parse_args()

    _logger.info(f"START trigger={args.trigger} incremental={args.incremental} db={args.db}")

    source_files: list[tuple[str, Path]] = []
    codex_metadata: dict[str, dict] = {}

    if args.source_type in {"all", "claude"}:
        if args.source.is_dir():
            claude_files = discover_sessions(
                args.source,
                args.project,
                args.session,
            )
            source_files.extend(("claude", path) for path in claude_files)
            print(f"Found {len(claude_files)} Claude Code session files")
        elif args.source_type == "claude":
            _logger.error(f"Claude source directory not found: {args.source}")
            print(
                f"Error: Claude source directory not found: {args.source}",
                file=sys.stderr,
            )
            sys.exit(1)

    if args.source_type in {"all", "codex"}:
        if args.codex_source.is_dir():
            state_db = args.codex_state_db or discover_state_db(
                args.codex_source.parent
            )
            if state_db:
                try:
                    codex_metadata = load_thread_metadata(state_db)
                    _logger.info(
                        f"loaded {len(codex_metadata)} Codex thread metadata rows "
                        f"from {state_db}"
                    )
                except (OSError, sqlite3.Error) as exc:
                    _logger.warning(
                        f"Codex state metadata unavailable at {state_db}: {exc}"
                    )
                    print(
                        f"Warning: Codex state metadata unavailable: {exc}",
                        file=sys.stderr,
                    )
            codex_files = discover_codex_sessions(
                args.codex_source,
                project_filter=args.project,
                session_filter=args.session,
                thread_metadata=codex_metadata,
            )
            source_files.extend(("codex", path) for path in codex_files)
            print(f"Found {len(codex_files)} Codex rollout files")
        elif args.source_type == "codex":
            _logger.error(
                f"Codex rollout directory not found: {args.codex_source}"
            )
            print(
                f"Error: Codex rollout directory not found: "
                f"{args.codex_source}",
                file=sys.stderr,
            )
            sys.exit(1)

    database_sources = []
    if args.source_type in {"all", "opencode"}:
        if args.opencode_db.is_file():
            database_sources.append(("opencode", args.opencode_db))
        elif args.source_type == "opencode":
            parser.error(f"OpenCode database not found: {args.opencode_db}")
    if args.source_type in {"all", "antigravity"}:
        if args.antigravity_source.is_dir():
            database_sources.extend(("antigravity", p) for p in sorted(args.antigravity_source.glob("*.db")))
        elif args.source_type == "antigravity":
            parser.error(f"Antigravity conversation directory not found: {args.antigravity_source}")
    if args.source_type in {"all", "cursor"}:
        if args.cursor_db.is_file():
            database_sources.append(("cursor", args.cursor_db))
        elif args.source_type == "cursor":
            parser.error(f"Cursor state.vscdb not found: {args.cursor_db}")

    if args.source_type in {"all", "gemini"}:
        if args.gemini_source.is_dir():
            gemini_files = discover_gemini_sessions(args.gemini_source)
            source_files.extend(("gemini", p) for p in gemini_files)
            if gemini_files:
                print(f"Found {len(gemini_files)} Gemini CLI session files")
        elif args.source_type == "gemini":
            parser.error(f"Gemini CLI directory not found: {args.gemini_source}")

    if args.source_type in {"all", "copilot"}:
        copilot_roots = [args.copilot_source] if args.copilot_source else default_vscode_user_dirs()
        copilot_files = discover_copilot_sessions(copilot_roots)
        if copilot_files:
            source_files.extend(("copilot", p) for p in copilot_files)
            print(f"Found {len(copilot_files)} GitHub Copilot Chat session files")
        elif args.source_type == "copilot":
            parser.error(f"GitHub Copilot Chat sessions not found under: {copilot_roots}")

    cline_history_indices: dict[str, dict[str, dict]] = {}
    for cline_src, arg_path in (
        ("cline", args.cline_source),
        ("roo", args.roo_source),
        ("kilo", args.kilo_source),
    ):
        if args.source_type in {"all", cline_src}:
            roots = [arg_path] if arg_path else default_cline_roots(cline_src)
            task_files = discover_cline_tasks(roots)
            if task_files:
                cline_history_indices[cline_src] = load_task_history_index(roots)
                source_files.extend((cline_src, p) for p in task_files)
                print(f"Found {len(task_files)} {CLINE_ORIGINATORS[cline_src]} task files")
            elif args.source_type == cline_src:
                parser.error(f"{CLINE_ORIGINATORS[cline_src]} tasks not found under: {roots}")

    if not source_files and not database_sources:
        _logger.error("no conversation source files found")
        print("Error: no conversation source files found", file=sys.stderr)
        sys.exit(1)

    _logger.info(
        f"discovered {len(source_files)} total conversation files"
    )

    # Init database
    _logger.info("init_db...")
    conn = init_db(args.db)
    _logger.info("init_db OK")

    processed = 0
    skipped = 0
    total_turns = 0
    total_tools = 0

    errors = 0

    processed_by_source = dict.fromkeys(SOURCES, 0)

    antigravity_metadata = {}
    if any(source == "antigravity" for source, _ in database_sources):
        try:
            antigravity_metadata = load_conversation_metadata(args.antigravity_source)
        except (OSError, sqlite3.Error, ValueError) as exc:
            _logger.warning(f"Antigravity sidebar metadata unavailable: {exc}")

    for source_name, fpath in database_sources:
        try:
            if source_name == "opencode":
                datasets = process_opencode_database(fpath)
            elif source_name == "cursor":
                datasets = process_cursor_database(fpath)
            else:
                datasets = [process_antigravity_database(fpath, metadata=antigravity_metadata)]
            p, s, t, tc = import_database_sessions(
                conn, datasets, incremental=args.incremental, project=args.project, session=args.session,
            )
            conn.commit()
            processed += p
            skipped += s
            total_turns += t
            total_tools += tc
            processed_by_source[source_name] += p
            print(f"  [{source_name}] {fpath.name}: {p} imported, {s} unchanged, {t} turns, {tc} tools")
        except Exception as exc:
            conn.rollback()
            errors += 1
            _logger.exception(f"Error importing {source_name} database {fpath}")
            print(f"Error importing [{source_name}] {fpath.name}: {exc}", file=sys.stderr)

    for source_name, fpath in source_files:
        mtime, size = get_file_stat(fpath)

        if args.incremental and not should_process(conn, fpath, mtime, size):
            skipped += 1
            continue

        if not args.quiet:
            print(
                f"  Processing [{source_name}]: "
                f"{fpath.name} ({size:,} bytes)"
            )

        try:
            _logger.debug(
                f"processing source={source_name} {fpath.name} ({size:,}B)"
            )
            if source_name == "codex":
                data = process_codex_file(
                    fpath,
                    thread_metadata=codex_metadata,
                )
            elif source_name == "gemini":
                data = process_gemini_file(fpath)
            elif source_name == "copilot":
                data = process_copilot_file(fpath)
            elif source_name in {"cline", "roo", "kilo"}:
                data = process_cline_file(
                    source_name,
                    fpath,
                    history_index=cline_history_indices.get(source_name),
                )
            else:
                data = process_file(fpath)
            if data and data["meta"]["session_id"]:
                sid = data["meta"]["session_id"]
                if data["turns"]:
                    write_session(conn, data)
                    n_turns = len(data["turns"])
                    n_tools = sum(len(t["tools"]) for t in data["turns"])
                    total_turns += n_turns
                    total_tools += n_tools
                    processed += 1
                    processed_by_source[source_name] += 1
                    _logger.info(
                        f"indexed source={source_name} {sid[:12]} "
                        f"turns={n_turns} tools={n_tools}"
                    )
                    if not args.quiet:
                        print(f"    → {n_turns} turns, {n_tools} tool calls")
                else:
                    # Remove empty sessions from DB
                    old_ids = [r[0] for r in conn.execute(
                        "SELECT id FROM turns WHERE session_id=?", (sid,)
                    ).fetchall()]
                    if old_ids:
                        ph = ",".join("?" * len(old_ids))
                        conn.execute(f"DELETE FROM tool_calls WHERE turn_id IN ({ph})", old_ids)
                        has_documents = conn.execute(
                            "SELECT 1 FROM sqlite_master "
                            "WHERE name='search_documents'"
                        ).fetchone()
                        if has_documents:
                            conn.execute(
                                f"DELETE FROM search_documents "
                                f"WHERE turn_id IN ({ph})",
                                old_ids,
                            )
                    conn.execute("DELETE FROM turns WHERE session_id=?", (sid,))
                    conn.execute("DELETE FROM sessions WHERE session_id=?", (sid,))
                mark_processed(conn, fpath, mtime, size)
                conn.commit()
        except Exception as e:
            conn.rollback()
            errors += 1
            _logger.error(
                f"error processing source={source_name} {fpath.name}: {e}"
            )
            print(
                f"  Error processing [{source_name}] {fpath.name}: {e}",
                file=sys.stderr,
            )

    # Backfill summaries from session-meta (Claude Code's /insights data)
    session_meta_dir = Path.home() / ".claude" / "usage-data" / "session-meta"
    if session_meta_dir.is_dir():
        missing = conn.execute(
            "SELECT session_id FROM sessions "
            "WHERE source='claude' AND summary IS NULL"
        ).fetchall()
        filled = 0
        for (sid,) in missing:
            meta_file = session_meta_dir / f"{sid}.json"
            if meta_file.exists():
                try:
                    meta_json = json.loads(meta_file.read_text(encoding="utf-8"))
                    first_prompt = meta_json.get("first_prompt", "")
                    if first_prompt and first_prompt != "No prompt":
                        conn.execute(
                            "UPDATE sessions SET summary=? WHERE session_id=?",
                            (first_prompt[:200], sid),
                        )
                        filled += 1
                except Exception:
                    pass
        if filled:
            conn.commit()
            print(f"  Backfilled {filled} summaries from session-meta")

    # Final fallback: use first user_text for sessions still without summary
    conn.execute("""
        UPDATE sessions SET summary = (
            SELECT substr(t.user_text, 1, 200)
            FROM turns t
            WHERE t.session_id = sessions.session_id
              AND t.user_text IS NOT NULL AND t.user_text != ''
            ORDER BY t.turn_index LIMIT 1
        )
        WHERE summary IS NULL OR summary = '' OR summary = 'No prompt'
    """)
    conn.commit()

    # Print summary
    db_size = args.db.stat().st_size
    summary = f"processed={processed} skipped={skipped} errors={errors} turns={total_turns} tools={total_tools}"
    _logger.info(f"DONE trigger={args.trigger} {summary}")
    print(f"\nDone!")
    print(f"  Processed: {processed} sessions ({skipped} skipped, {errors} errors)")
    source_labels = {
        "claude": "Claude Code",
        "codex": "Codex",
        "antigravity": "Antigravity",
        "opencode": "OpenCode",
        "gemini": "Gemini CLI",
        "cursor": "Cursor",
        "copilot": "GitHub Copilot",
        "cline": "Cline",
        "roo": "Roo Code",
        "kilo": "Kilo Code",
    }
    counts_str = ", ".join(
        f"{source_labels[s]} {processed_by_source[s]}"
        for s in SOURCES
        if processed_by_source[s] or s in {"claude", "codex", "antigravity", "opencode"}
    )
    print(f"  Sources: {counts_str}")
    print(f"  Turns: {total_turns}")
    print(f"  Tool calls: {total_tools}")
    print(f"  Database: {args.db} ({db_size:,} bytes / {db_size/1024/1024:.1f} MB)")

    conn.close()

    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
