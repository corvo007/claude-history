import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import mcp_server


class McpIndexLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_lock = mcp_server._LOCK_FILE
        mcp_server._LOCK_FILE = Path(self.temp.name) / "indexing.lock"

    def tearDown(self):
        mcp_server._LOCK_FILE = self.original_lock
        self.temp.cleanup()

    def _write_old_lock(self):
        mcp_server._LOCK_FILE.write_text(
            json.dumps(
                {
                    "pid": 12345,
                    "time": time.time() - mcp_server._LOCK_WAIT_TIMEOUT * 2,
                }
            ),
            encoding="utf-8",
        )

    def test_old_lock_is_not_removed_while_pid_is_alive(self):
        self._write_old_lock()
        with patch.object(
            mcp_server,
            "_pid_is_running",
            return_value=True,
        ):
            self.assertFalse(mcp_server._acquire_lock())
        self.assertTrue(mcp_server._LOCK_FILE.exists())
        self.assertEqual(
            json.loads(
                mcp_server._LOCK_FILE.read_text(encoding="utf-8")
            )["pid"],
            12345,
        )

    def test_dead_pid_lock_is_replaced(self):
        self._write_old_lock()
        with patch.object(
            mcp_server,
            "_pid_is_running",
            return_value=False,
        ):
            self.assertTrue(mcp_server._acquire_lock())
        current = json.loads(
            mcp_server._LOCK_FILE.read_text(encoding="utf-8")
        )
        self.assertEqual(current["pid"], mcp_server.os.getpid())
        mcp_server._release_lock()


if __name__ == "__main__":
    unittest.main()
