"""Shared helpers for local SQLite conversation sources.

Read stable copies of the main database and its WAL. This works for both live
databases and closed Antigravity databases whose WAL headers remain enabled
without sidecar files. Never open the original database for writing.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from urllib.parse import unquote, urlparse


SOURCES = (
    "claude",
    "codex",
    "antigravity",
    "opencode",
    "gemini",
    "cursor",
    "copilot",
    "cline",
    "roo",
    "kilo",
)
SOURCE_ALIASES = {
    "cc": "claude",
    "claude_code": "claude",
    "claude-code": "claude",
    "agy": "antigravity",
    "gemini-cli": "gemini",
    "gemini_cli": "gemini",
    "github-copilot": "copilot",
    "github_copilot": "copilot",
    "vscode-copilot": "copilot",
    "roo-code": "roo",
    "roo_code": "roo",
    "roocode": "roo",
    "kilo-code": "kilo",
    "kilo_code": "kilo",
    "kilocode": "kilo",
}


def normalize_source(source: str) -> str:
    source = SOURCE_ALIASES.get(source.lower(), source.lower())
    if source not in SOURCES:
        allowed = ", ".join(f"'{s}'" for s in SOURCES)
        raise ValueError(f"source must be one of {allowed}")
    return source


def _file_state(path: Path) -> tuple:
    state = []
    for p in (path, Path(str(path) + "-wal")):
        try:
            stat = p.stat()
            state.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            state.append(None)
    return tuple(state)


@contextmanager
def read_database(path: Path):
    """Yield a consistent, read-only snapshot including committed WAL data."""
    with tempfile.TemporaryDirectory(prefix="claude-history-snapshot-") as temp:
        copy = Path(temp) / "source.db"
        wal = Path(str(path) + "-wal")
        for _ in range(3):
            before = _file_state(path)
            if before[0] is None:
                raise FileNotFoundError(path)
            Path(str(copy) + "-wal").unlink(missing_ok=True)
            try:
                shutil.copyfile(path, copy)
                if before[1] is not None:
                    shutil.copyfile(wal, Path(str(copy) + "-wal"))
            except FileNotFoundError:
                continue
            if before == _file_state(path):
                break
        else:
            raise OSError(f"Conversation database is changing; retry import: {path}")
        conn = sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()


def timestamp_ms(value) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(float(value) / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def local_path(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return uri
    path = unquote(parsed.path)
    return f"//{parsed.netloc}{path}" if parsed.netloc and parsed.netloc != "localhost" else path


def new_turn(timestamp: str | None, user_text: str = "") -> dict:
    return dict(timestamp=timestamp, user_text=user_text, assistant_text="", thinking="", tools=[], blocks=[])


def append_text(turn: dict, text: str, *, thinking: bool = False) -> None:
    text = text.strip()
    if not text:
        return
    field = "thinking" if thinking else "assistant_text"
    turn[field] = "\n".join(filter(None, [turn[field], text]))
    turn["blocks"].append({"type": "thinking" if thinking else "text", "text": text})


def append_tool(turn: dict, tool: dict) -> None:
    turn["tools"].append(tool)
    turn["blocks"].append({"type": "tool_use", **{k: tool[k] for k in ("tool_name", "tool_kind", "summary")}})


def fingerprint(data: dict) -> str:
    """Version the cleaned projection, independent of unrelated DB activity."""
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()
