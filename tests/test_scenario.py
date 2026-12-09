"""Regression tests for the uncommitted-overwrite window.

Scenario (the task's acceptance story):

* The volume holds exactly A and B; the archivist has read A and holds its
  receipt.
* Another writer starts a replace from seq 2: a same-named new B plus a new
  C, and lingers before commit (a multi-second ``commit_delay`` widens the
  window).
* While the overwrite is uncommitted, ``/state`` must answer within the
  probe budget with the *original* generation and item count, and
  ``/retrieve`` with the archivist's receipt must return the *old* B plus a
  fresh receipt.
* After the overwrite commits, that fresh receipt retains A
  (``retention == 1``) and re-reads from the new B.
* If the process is SIGKILLed before commit and restarted, the same receipt
  retains A and B (``retention == 2``) and the batch is empty.
* Receipts minted by older versions (UUID rows in ``receipts``) keep
  working after an upgrade/restart.
"""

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
from tape.storage import TapeStore, UnknownReceipt  # noqa: E402


def _request(url: str, payload: dict | None = None, timeout: float = 10.0):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read()), time.monotonic() - started
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), time.monotonic() - started
    except Exception as exc:  # server killed mid-request, reset, timeout, ...
        return 0, {"_transport_error": f"{type(exc).__name__}: {exc}"}, (
            time.monotonic() - started
        )


class OverwriteWindowHttpTests(unittest.TestCase):
    """The live 5-second-style window, driven in-process over real HTTP."""

    commit_delay = 1.5
    hold_wait = 0.6
    probe_budget = 2.0

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="tape-window-")
        self.volume = os.path.join(self.dir, "volume.db")
        self.httpd = server.make_server(
            self.volume,
            "127.0.0.1",
            0,
            commit_delay=self.commit_delay,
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

    def test_state_and_retrieve_serve_committed_volume_during_hold(self) -> None:
        status, seeded, _ = _request(self.base + "/append", {"files": [
            {"name": "A", "content": "A-content"},
            {"name": "B", "content": "old-B-content"},
        ]}, timeout=20)
        self.assertEqual(status, 200, seeded)
        self.assertEqual((seeded["generation"], seeded["head_seq"]), (1, 2))

        status, r_a, _ = _request(
            self.base + "/retrieve", {"limit": 1}, timeout=10
        )
        self.assertEqual(status, 200, r_a)
        self.assertEqual(r_a["files"][0]["name"], "A")
        receipt_a = r_a["receipt"]

        writer_box: dict = {}

        def overwrite() -> None:
            writer_box["result"] = _request(
                self.base + "/replace",
                {"from_seq": 2, "files": [
                    {"name": "B", "content": "new-B-content"},
                    {"name": "C", "content": "C-content"},
                ]},
                timeout=20,
            )

        writer_thread = threading.Thread(target=overwrite)
        writer_thread.start()
        # Let the writer stage its batch and enter the pre-commit hold.
        time.sleep(self.hold_wait)

        probes: dict = {}

        def probe_state() -> None:
            probes["state"] = _request(self.base + "/state", timeout=self.probe_budget + 2)

        def probe_retrieve() -> None:
            probes["retrieve"] = _request(
                self.base + "/retrieve",
                {"limit": 5, "receipt": receipt_a},
                timeout=self.probe_budget + 2,
            )

        t_state = threading.Thread(target=probe_state)
        t_ret = threading.Thread(target=probe_retrieve)
        t_state.start()
        t_ret.start()
        t_state.join(timeout=15)
        t_ret.join(timeout=15)

        # Requirement 1: /state is fast and reports the ORIGINAL volume.
        st_state, state, state_dt = probes["state"]
        self.assertEqual(st_state, 200, state)
        self.assertLess(state_dt, self.probe_budget,
                        f"/state took {state_dt:.3f}s during the hold")
        self.assertEqual(state["generation"], 1, state)
        self.assertEqual(state["head_seq"], 2, state)
        self.assertEqual(state.get("count"), 2, state)
        self.assertEqual(state.get("files"), 2, state)

        # Requirement 2: the archivist gets OLD B + a fresh receipt pre-commit.
        st_ret, r_b_old, ret_dt = probes["retrieve"]
        self.assertEqual(st_ret, 200, r_b_old)
        self.assertLess(ret_dt, self.probe_budget,
                        f"/retrieve took {ret_dt:.3f}s during the hold")
        old_files = r_b_old["files"]
        self.assertEqual(
            [(f["seq"], f["name"], f["content"]) for f in old_files],
            [(2, "B", "old-B-content")],
            r_b_old,
        )
        receipt_b = r_b_old["receipt"]
        self.assertTrue(receipt_b, r_b_old)
        # The probe must have completed inside the hold window.
        self.assertLess(ret_dt + self.hold_wait, self.commit_delay + 0.5)

        writer_thread.join(timeout=20)
        self.assertIn("result", writer_box)
        st_w, w_out, _ = writer_box["result"]
        self.assertEqual(st_w, 200, w_out)
        self.assertEqual((w_out["generation"], w_out["head_seq"]), (2, 3), w_out)

        # Requirement 3: the pre-commit receipt keeps A and rereads from new B.
        st_next, r_next, _ = _request(
            self.base + "/retrieve", {"limit": 5, "receipt": receipt_b}, timeout=10
        )
        self.assertEqual(st_next, 200, r_next)
        self.assertEqual(r_next["retention"], 1, r_next)
        self.assertEqual(r_next["next_seq"], 2, r_next)
        self.assertEqual(
            [(f["seq"], f["name"], f["content"]) for f in r_next["files"]],
            [(2, "B", "new-B-content"), (3, "C", "C-content")],
            r_next,
        )


class PromptKillRestartTests(unittest.TestCase):
    """Requirement 4/5 over a real subprocess: kill inside the hold, restart,
    then use the receipt minted before the kill."""

    HOLD = 2.0

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="tape-window-kill-")
        self.volume = os.path.join(self.dir, "volume.db")
        self.port_file = os.path.join(self.dir, "port")

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def _start(self, *, commit_delay: float) -> subprocess.Popen:
        if os.path.exists(self.port_file):
            os.unlink(self.port_file)
        code = f"""
import sys
sys.path.insert(0, {ROOT!r})
from tape import server
httpd = server.make_server({self.volume!r}, '127.0.0.1', 0,
                           commit_delay={commit_delay!r})
tmp = {self.port_file!r} + '.tmp'
open(tmp, 'w').write(str(httpd.server_address[1]))
__import__('os').replace(tmp, {self.port_file!r})
httpd.serve_forever()
"""
        return subprocess.Popen([sys.executable, "-c", code])

    def _wait_port(self) -> int:
        for _ in range(100):
            try:
                with open(self.port_file) as handle:
                    return int(handle.read())
            except (OSError, ValueError):
                time.sleep(0.05)
        raise RuntimeError("server did not start")

    def test_kill_before_commit_then_restart_uses_window_receipt(self) -> None:
        proc = self._start(commit_delay=self.HOLD)
        try:
            port = self._wait_port()
            base = f"http://127.0.0.1:{port}"
            st, seeded, _ = _request(base + "/append", {"files": [
                {"name": "A", "content": "A-content"},
                {"name": "B", "content": "old-B-content"},
            ]}, timeout=20)
            self.assertEqual(st, 200, seeded)
            st, r_a, _ = _request(base + "/retrieve", {"limit": 1})
            self.assertEqual(st, 200, r_a)

            box: dict = {}

            def overwrite() -> None:
                box["res"] = _request(base + "/replace", {
                    "from_seq": 2,
                    "files": [
                        {"name": "B", "content": "new-B-content"},
                        {"name": "C", "content": "C-content"},
                    ],
                }, timeout=20)

            writer = threading.Thread(target=overwrite)
            writer.start()
            time.sleep(0.7)  # inside the pre-commit hold

            st, r_b, dt = _request(
                base + "/retrieve", {"limit": 5, "receipt": r_a["receipt"]},
                timeout=5,
            )
            self.assertEqual(st, 200, r_b)
            self.assertLess(dt, 2.0)
            self.assertEqual(r_b["files"][0]["content"], "old-B-content", r_b)
            receipt_b = r_b["receipt"]

            # Hard stop before the overwrite commits.
            proc.send_signal(signal.SIGKILL)
            proc.wait(timeout=10)
            writer.join(timeout=10)
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGKILL)
                proc.wait(timeout=10)

        # Restart with the normal (no-delay) configuration.
        proc = self._start(commit_delay=0.0)
        try:
            port = self._wait_port()
            base = f"http://127.0.0.1:{port}"
            st, state, _ = _request(base + "/state")
            self.assertEqual(st, 200, state)
            self.assertEqual((state["generation"], state["head_seq"]), (1, 2), state)

            st, r_after, _ = _request(
                base + "/retrieve", {"limit": 5, "receipt": receipt_b}
            )
            self.assertEqual(st, 200, r_after)
            self.assertEqual(r_after["retention"], 2, r_after)
            self.assertEqual(r_after["files"], [], r_after)

            # A fresh read still returns the untouched old A and B.
            st, r_fresh, _ = _request(base + "/retrieve", {"limit": 5})
            self.assertEqual(
                [(f["name"], f["content"]) for f in r_fresh["files"]],
                [("A", "A-content"), ("B", "old-B-content")],
                r_fresh,
            )
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


class LegacyReceiptUpgradeTests(unittest.TestCase):
    """UUID receipts stored by older versions remain resolvable."""

    def setUp(self) -> None:
        from tape.storage import FileSpec

        self.dir = tempfile.mkdtemp(prefix="tape-legacy-")
        self.path = os.path.join(self.dir, "volume.db")
        self.store = TapeStore(self.path)
        self.store.append([FileSpec("A", "A-content"), FileSpec("B", "old-B")])

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_classic_receipt_rows_still_continue_reading(self) -> None:
        from tape.storage import TapeStore as TS

        with self.store._write_txn() as conn:  # type: ignore[attr-defined]
            receipt_after_b = TS._insert_receipt(conn, 3, 1)
            receipt_after_a = TS._insert_receipt(conn, 2, 1)

        r_b = self.store.retrieve(5, receipt_after_b)
        self.assertEqual(r_b.retention, 2)
        self.assertEqual(r_b.files, ())

        r_a = self.store.retrieve(5, receipt_after_a)
        self.assertEqual(r_a.retention, 1)
        self.assertEqual(
            [(s, spec.name, spec.content) for s, spec in r_a.files],
            [(2, "B", b"old-B")],
        )

        with self.assertRaises(UnknownReceipt):
            self.store.retrieve(1, "definitely-not-a-receipt")

    def test_token_survives_reopen_like_a_persisted_receipt(self) -> None:
        first = self.store.retrieve(1)  # reads A -> token cursor next_seq=2
        token = first.receipt_id
        self.assertTrue(token.startswith("rt1-"))
        self.store.close()
        reopened = TapeStore(self.path)
        try:
            r = reopened.retrieve(5, token)
            self.assertEqual(r.retention, 1)
            self.assertEqual([x.name for _, x in r.files], ["B"])
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
