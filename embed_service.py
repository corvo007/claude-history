"""One embedding service shared by every claude-history process on the machine.

Each MCP server (one per Claude Code / Codex session) used to load BGE-M3 itself, for indexing at
startup and for its first semantic search, and keep it until the session closed: about 3.2 GB of
unified memory per session. On 2026-11-10 twelve open sessions held about 38 GB on a 16 GB Mac and
the machine panicked (watchdog timeout). Now one service process owns the model. The first client
that needs it starts it; it indexes and embeds queries for everyone, one model call at a time, and
exits after IDLE_SECONDS without requests. Clients never import torch.

Client API: embed_texts(texts) -> np.ndarray, index(db_path, trigger) -> int.
Service:    .venv/bin/python embed_service.py serve
"""

import base64
import json
import logging
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from process_utils import pid_is_running

HERE = Path(__file__).parent
STATE_FILE = HERE / "embedder.json"
SPAWN_LOCK = HERE / "embedder.spawn.lock"
LOG_FILE = HERE / "embedder.log"
IDLE_SECONDS = int(os.environ.get("CLAUDE_HISTORY_EMBEDDER_IDLE", "600"))
SPAWN_WAIT_SECONDS = 180  # model load is 4-15 s warm; a cold disk cache can take much longer
EMBED_TIMEOUT_SECONDS = 300
INDEX_TIMEOUT_SECONDS = 4 * 60 * 60

logger = logging.getLogger("claude-history.embed-service")


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

def _read_state() -> dict | None:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return state if pid_is_running(state.get("pid")) else None


def _clear_stale_spawn_lock() -> None:
    """A spawn lock names the service it started; it is stale once that process is gone."""
    try:
        raw = SPAWN_LOCK.read_text(encoding="utf-8")
        age = time.time() - SPAWN_LOCK.stat().st_mtime
    except FileNotFoundError:
        return
    try:
        owner = json.loads(raw).get("pid") if raw else None
    except json.JSONDecodeError:
        owner = None
    # Without a pid yet the spawner is between creating the lock and starting the service.
    if (owner is not None and not pid_is_running(owner)) or (owner is None and age > 30):
        SPAWN_LOCK.unlink(missing_ok=True)


def _take_spawn_lock() -> bool:
    """True when this client may start the service."""
    _clear_stale_spawn_lock()
    try:
        fd = os.open(SPAWN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _spawn() -> subprocess.Popen:
    detach = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    with open(LOG_FILE, "ab") as log:
        child = subprocess.Popen(
            [sys.executable, str(HERE / "embed_service.py"), "serve"],
            cwd=str(HERE),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            **detach,
        )
    SPAWN_LOCK.write_text(json.dumps({"pid": child.pid}), encoding="utf-8")
    return child


def _ensure_service() -> dict:
    deadline = time.monotonic() + SPAWN_WAIT_SECONDS
    child: subprocess.Popen | None = None
    while time.monotonic() < deadline:
        state = _read_state()
        if state is not None:
            return state
        if child is None and _take_spawn_lock():
            child = _spawn()
        elif child is not None and child.poll() is not None:
            raise RuntimeError(f"embedding service exited with code {child.returncode} (see {LOG_FILE})")
        time.sleep(0.2)
    raise TimeoutError(f"embedding service did not start within {SPAWN_WAIT_SECONDS}s (see {LOG_FILE})")


def _request(payload: dict, timeout: float) -> dict:
    # Two attempts: the service may exit on idle between reading its state and connecting.
    for attempt in range(2):
        state = _ensure_service()
        try:
            with socket.create_connection(("127.0.0.1", state["port"]), timeout=10) as conn:
                conn.settimeout(timeout)
                stream = conn.makefile("rwb")
                stream.write((json.dumps({**payload, "token": state["token"]}) + "\n").encode())
                stream.flush()
                line = stream.readline()
            if not line:
                raise ConnectionError("embedding service closed the connection")
        except OSError:
            if attempt == 1:
                raise
            continue
        reply = json.loads(line)
        if not reply.get("ok"):
            raise RuntimeError(f"embedding service: {reply.get('error')}")
        return reply
    raise AssertionError("unreachable")


def embed_texts(texts: list[str]) -> np.ndarray:
    reply = _request({"op": "embed", "texts": texts}, EMBED_TIMEOUT_SECONDS)
    vectors = np.frombuffer(base64.b64decode(reply["vectors"]), dtype=np.float32)
    return vectors.reshape(len(texts), reply["dim"])


def index(db_path: Path, trigger: str) -> int:
    """Run embed.update_index inside the service, where the model lives."""
    return _request({"op": "index", "db": str(db_path), "trigger": trigger}, INDEX_TIMEOUT_SECONDS)["embedded"]


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

INDEX_SLICE = 8  # texts per model call for the indexer (~0.3 s on MPS; 32 took ~1-2 s for ~9% more throughput)


class _Serialized:
    """The service's embedder, one model call at a time: index and query requests share it.

    The indexer's batches run as slices of INDEX_SLICE texts, and a waiting query always goes
    before the next slice, so a search during indexing waits for at most one slice instead of
    for whole batches.
    """

    def __init__(self, embedder):
        self._embedder = embedder
        self._cond = threading.Condition()
        self._busy = False
        self._queries_waiting = 0

    def __getattr__(self, name):
        return getattr(self._embedder, name)

    def _call(self, texts: list[str], *, query: bool) -> np.ndarray:
        with self._cond:
            self._queries_waiting += query
            try:
                while self._busy or (not query and self._queries_waiting):
                    self._cond.wait()
            finally:
                self._queries_waiting -= query
            self._busy = True
        try:
            return np.asarray(self._embedder.embed_batch(texts), dtype=np.float32)
        finally:
            with self._cond:
                self._busy = False
                self._cond.notify_all()

    def embed_query(self, texts: list[str]) -> np.ndarray:
        return self._call(texts, query=True)

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        """The indexer's entry point (embed.update_index calls it through embedder_factory)."""
        slices = [
            self._call(texts[start:start + INDEX_SLICE], query=False)
            for start in range(0, len(texts), INDEX_SLICE)
        ]
        return np.concatenate(slices) if slices else np.empty((0, self._embedder.dim), dtype=np.float32)

    def embed_one(self, text: str) -> np.ndarray:
        return self.embed_query([text])[0]


def serve() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s %(levelname)s [embed-service:{os.getpid()}] %(message)s",
    )
    try:
        from embed import create_embedder, update_index

        t0 = time.time()
        embedder = _Serialized(create_embedder())
        logger.info(f"model ready in {time.time() - t0:.1f}s, dim={embedder.dim}")
        token = secrets.token_hex(16)
        index_lock = threading.Lock()
        activity = {"last": time.monotonic(), "busy": 0}
        activity_lock = threading.Lock()

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                with activity_lock:
                    activity["busy"] += 1
                try:
                    request = json.loads(self.rfile.readline())
                    if request.get("token") != token:
                        reply = {"ok": False, "error": "bad token"}
                    elif request.get("op") == "embed":
                        vectors = embedder.embed_query(request["texts"])
                        reply = {
                            "ok": True,
                            "dim": int(vectors.shape[1]),
                            "vectors": base64.b64encode(vectors.tobytes()).decode(),
                        }
                    elif request.get("op") == "index":
                        with index_lock:
                            embedded = update_index(
                                Path(request["db"]),
                                trigger=request.get("trigger", "auto"),
                                embedder_factory=lambda: embedder,
                            )
                        reply = {"ok": True, "embedded": embedded}
                    else:
                        reply = {"ok": False, "error": f"unknown op {request.get('op')!r}"}
                except Exception as exc:
                    logger.error("request failed", exc_info=True)
                    reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                finally:
                    with activity_lock:
                        activity["busy"] -= 1
                        activity["last"] = time.monotonic()
                self.wfile.write((json.dumps(reply) + "\n").encode())

        # Non-daemon handler threads: closing the server waits for a request accepted just before an idle exit.
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        temp = STATE_FILE.with_suffix(".tmp")
        fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "port": server.server_address[1], "token": token}, handle)
        os.replace(temp, STATE_FILE)
    finally:
        SPAWN_LOCK.unlink(missing_ok=True)

    def watch_idle():
        while True:
            time.sleep(15)
            with activity_lock:
                idle = activity["busy"] == 0 and time.monotonic() - activity["last"] > IDLE_SECONDS
            if idle:
                logger.info(f"idle for {IDLE_SECONDS}s, exiting")
                # Withdraw the address first, so a new client starts a fresh service instead of retrying this one.
                _remove_own_state()
                server.shutdown()
                return

    threading.Thread(target=watch_idle, daemon=True).start()
    logger.info(f"listening on 127.0.0.1:{server.server_address[1]}")
    try:
        server.serve_forever()
    finally:
        _remove_own_state()
        server.server_close()


def _remove_own_state() -> None:
    try:
        if json.loads(STATE_FILE.read_text(encoding="utf-8")).get("pid") == os.getpid():
            STATE_FILE.unlink()
    except (FileNotFoundError, json.JSONDecodeError):
        pass


if __name__ == "__main__":
    if sys.argv[1:] != ["serve"]:
        sys.exit("usage: embed_service.py serve")
    serve()
