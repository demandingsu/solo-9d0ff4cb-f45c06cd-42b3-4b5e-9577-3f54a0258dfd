"""HTTP-level tests: retrieval batches, concurrent overwrite, restart."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tape import server  # noqa: E402


def _request(url: str, payload: dict | None = None, method: str | None = None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method or ("POST" if data is not None else "GET"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class ServerCase(unittest.TestCase):
    write_delay = 0.0
    commit_delay = 0.0
    read_delay = 0.0

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="tape-http-")
        self.volume = os.path.join(self.dir, "volume.db")
        self.httpd = server.make_server(
            self.volume,
            "127.0.0.1",
            0,
            write_delay=self.write_delay,
            commit_delay=self.commit_delay,
            read_delay=self.read_delay,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.dir, ignore_errors=True)

    def post(self, path: str, payload: dict):
        return _request(self.base + path, payload)

    def get(self, path: str):
        return _request(self.base + path)


class HttpTests(ServerCase):
    def test_full_cycle(self) -> None:
        status, out = self.post("/append", {"files": [
            {"name": "a", "content": "1"},
            {"name": "b", "content": "2"},
        ]})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["head_seq"], 2)

        status, r1 = self.post("/retrieve", {"limit": 1})
        self.assertEqual(status, 200, r1)
        self.assertEqual(r1["retention"], 0)
        self.assertEqual(r1["files"][0]["name"], "a")
        self.assertEqual(r1["files"][0]["content"], "1")

        self.post("/append", {"files": [{"name": "c", "content": "3"}]})
        status, r2 = self.post("/retrieve", {"limit": 2, "receipt": r1["receipt"]})
        self.assertEqual(status, 200, r2)
        self.assertEqual(r2["retention"], 1)
        self.assertEqual([x["name"] for x in r2["files"]], ["b", "c"])

    def test_overwrite_reports_earliest_hit_through_same_name(self) -> None:
        self.post("/append", {"files": [
            {"name": "a", "content": "1"},
            {"name": "b", "content": "2"},
            {"name": "c", "content": "3"},
        ]})
        _, r1 = self.post("/retrieve", {"limit": 2})
        self.post("/replace", {"from_seq": 2, "files": [
            {"name": "b", "content": "B2"},
        ]})
        _, r2 = self.post("/retrieve", {"limit": 5, "receipt": r1["receipt"]})
        self.assertEqual(r2["retention"], 1)
        self.assertEqual(r2["files"][0]["name"], "b")
        self.assertEqual(r2["files"][0]["content"], "B2")

    def test_alias_paths_and_get_retrieve(self) -> None:
        self.post("/write", {"files": {"a": "1"}})
        _, r = self.get("/read?limit=1")
        self.assertEqual(r["files"][0]["content"], "1")
        _, r2 = self.get("/api/retrieve?limit=1&receipt=" + r["receipt"])
        self.assertEqual(r2["files"], [])

    def test_error_shapes(self) -> None:
        status, out = self.get("/retrieve?limit=0")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"]["code"], "invalid_request")
        status, out = self.post("/retrieve", {"limit": 1, "receipt": "bogus"})
        self.assertEqual(status, 404)
        self.assertEqual(out["error"]["code"], "unknown_receipt")
        status, out = self.get("/nope")
        self.assertEqual(status, 404)

    def test_batch_is_all_or_nothing_on_bad_input(self) -> None:
        status, _ = self.post("/append", {"files": [
            {"name": "a", "content": "1"},
            {"name": "bad/name", "content": "x"},
        ]})
        self.assertEqual(status, 400)
        _, state = self.get("/state")
        self.assertEqual(state["head_seq"], 0)


class ConcurrentOverwriteTests(ServerCase):
    read_delay = 0.6

    def test_batch_and_receipt_follow_snapshot_at_start(self) -> None:
        self.post("/append", {"files": [
            {"name": "a", "content": "1"},
            {"name": "b", "content": "2"},
            {"name": "c", "content": "3"},
        ]})
        result: dict = {}

        def reader() -> None:
            result["r"] = self.post("/retrieve", {"limit": 3})

        t = threading.Thread(target=reader)
        t.start()
        time.sleep(0.2)  # read has captured its snapshot, still streaming
        status, w = self.post("/replace", {"from_seq": 1, "files": [
            {"name": "x", "content": "X"},
        ]})
        self.assertEqual(status, 200, w)
        t.join(timeout=10)

        _, r = result["r"]
        # The batch reflects the volume as it was when the read began.
        self.assertEqual([x["content"] for x in r["files"]], ["1", "2", "3"])
        self.assertEqual(r["retention"], 0)

        # The receipt still works and detects the overwrite.
        _, resumed = self.post("/retrieve", {"limit": 3, "receipt": r["receipt"]})
        self.assertEqual(resumed["retention"], 0)
        self.assertEqual([x["content"] for x in resumed["files"]], ["X"])


class RestartTests(unittest.TestCase):
    """Hard stop in the middle of a write; restart; receipts remain valid."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="tape-restart-")
        self.volume = os.path.join(self.dir, "volume.db")

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def _start(self, port_file: str, *, commit_delay: float = 0.0) -> subprocess.Popen:
        if os.path.exists(port_file):
            os.unlink(port_file)
        code = f"""
import sys
sys.path.insert(0, {ROOT!r})
from tape import server
httpd = server.make_server({self.volume!r}, '127.0.0.1', 0,
                           commit_delay={commit_delay})
tmp = {port_file!r} + '.tmp'
open(tmp, 'w').write(str(httpd.server_address[1]))
__import__('os').replace(tmp, {port_file!r})
httpd.serve_forever()
"""
        return subprocess.Popen([sys.executable, "-c", code])

    def _wait_port(self, port_file: str) -> int:
        for _ in range(100):
            try:
                with open(port_file) as handle:
                    return int(handle.read())
            except (OSError, ValueError):
                time.sleep(0.05)
        raise RuntimeError("server did not start")

    def test_kill_mid_batch_and_restart_keeps_receipt_and_volume(self) -> None:
        port_file = os.path.join(self.dir, "port")
        proc = self._start(port_file)
        port = self._wait_port(port_file)
        base = f"http://127.0.0.1:{port}"
        try:
            _request(base + "/append", {"files": [
                {"name": "a", "content": "1"},
                {"name": "b", "content": "2"},
            ]})
            _, r1 = _request(base + "/retrieve?limit=2")
        finally:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)

        # Second start: a write is confirmed; a third is killed mid-transfer.
        proc = self._start(port_file, commit_delay=5.0)
        port = self._wait_port(port_file)
        base = f"http://127.0.0.1:{port}"
        try:
            w = threading.Thread(
                target=lambda: self._safe_post(base + "/replace",
                                               {"from_seq": 2, "files": [
                                                   {"name": "c", "content": "3"}]})
            )
            w.start()
            time.sleep(1.0)  # inside the batch, before the durable commit
            proc.send_signal(signal.SIGKILL)
            proc.wait(timeout=10)
            w.join(timeout=10)
        finally:
            pass

        proc = self._start(port_file)
        port = self._wait_port(port_file)
        base = f"http://127.0.0.1:{port}"
        try:
            _, state = _request(base + "/state")
            self.assertEqual(state["head_seq"], 2)
            _, r2 = _request(base + "/retrieve?limit=5&receipt=" + r1["receipt"])
            self.assertEqual(r2["retention"], 2)
            self.assertEqual(r2["files"], [])
        finally:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)

    @staticmethod
    def _safe_post(url: str, payload: dict) -> None:
        try:
            _request(url, payload)
        except Exception:  # noqa: BLE001 - the server may die mid-request
            pass


if __name__ == "__main__":
    unittest.main()
