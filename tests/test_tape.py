"""Behavioural tests for the single-volume tape (storage layer)."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tape.storage import (  # noqa: E402
    FileSpec,
    TapeError,
    TapeStore,
    UnknownReceipt,
)


def f(name: str, content: str) -> FileSpec:
    return FileSpec(name, content)


class TempVolume(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="tape-test-")
        self.path = os.path.join(self.dir, "volume.db")
        self.store = TapeStore(self.path)

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class RetrievalTests(TempVolume):
    def test_first_read_starts_at_volume_start(self) -> None:
        self.store.append([f("a", "1"), f("b", "2"), f("c", "3")])
        r = self.store.retrieve(2)
        self.assertEqual(r.retention, 0)
        self.assertEqual(r.next_seq, 1)
        self.assertEqual([(s, x.name, x.content) for s, x in r.files],
                         [(1, "a", b"1"), (2, "b", b"2")])

    def test_append_only_reads_continue(self) -> None:
        self.store.append([f("a", "1"), f("b", "2")])
        r1 = self.store.retrieve(2)
        self.store.append([f("c", "3")])
        r2 = self.store.retrieve(2, r1.receipt_id)
        self.assertEqual(r2.retention, 2)  # first two still valid locally
        self.assertEqual([x.name for _, x in r2.files], ["c"])
        r3 = self.store.retrieve(5, r2.receipt_id)
        self.assertEqual(r3.files, ())
        self.assertEqual(r3.retention, 3)

    def test_retention_counts_prefix_at_each_read(self) -> None:
        self.store.append([f(str(i), str(i)) for i in range(1, 6)])
        receipt = None
        expected_retention = [0, 2, 4, 5]
        for expected, limit in zip(expected_retention, [2, 2, 2, 2]):
            r = self.store.retrieve(limit, receipt)
            self.assertEqual(r.retention, expected)
            receipt = r.receipt_id

    def test_overwrite_of_read_prefix_rereads_from_earliest_hit(self) -> None:
        self.store.append([f("a", "1"), f("b", "2"), f("c", "3"), f("d", "4")])
        r1 = self.store.retrieve(2, None)  # reads a,b
        # Overwrite tail starting at 2, reusing the very same name "b".
        self.store.replace(2, [f("b", "B2"), f("x", "X")])
        r2 = self.store.retrieve(2, r1.receipt_id)
        self.assertEqual(r2.retention, 1)
        self.assertEqual(r2.next_seq, 2)
        self.assertEqual(
            [(s, x.name, x.content) for s, x in r2.files],
            [(2, "b", b"B2"), (3, "x", b"X")],
        )

    def test_overwrite_after_read_point_is_not_reread(self) -> None:
        self.store.append([f("a", "1"), f("b", "2"), f("c", "3"), f("d", "4")])
        r1 = self.store.retrieve(2, None)  # reads a,b
        self.store.replace(3, [f("c", "C3"), f("d", "D4")])
        r2 = self.store.retrieve(2, r1.receipt_id)
        self.assertEqual(r2.retention, 2)
        self.assertEqual([(s, x.content) for s, x in r2.files],
                         [(3, b"C3"), (4, b"D4")])

    def test_truncation_and_same_named_rewrite(self) -> None:
        self.store.append([f("a", "1"), f("b", "2"), f("c", "3")])
        r1 = self.store.retrieve(3, None)  # read everything
        self.store.replace(1, [f("a", "A")])  # whole volume replaced
        r2 = self.store.retrieve(5, r1.receipt_id)
        self.assertEqual(r2.retention, 0)
        self.assertEqual([(s, x.name, x.content) for s, x in r2.files],
                         [(1, "a", b"A")])

    def test_overwrite_same_content_same_name_still_rereads(self) -> None:
        self.store.append([f("a", "1"), f("b", "2")])
        r1 = self.store.retrieve(1, None)
        self.store.replace(1, [f("a", "1"), f("b", "2")])
        r2 = self.store.retrieve(5, r1.receipt_id)
        self.assertEqual(r2.next_seq, 1)
        self.assertEqual([s for s, _ in r2.files], [1, 2])

    def test_beyond_end_returns_empty_batch(self) -> None:
        self.store.append([f("a", "1")])
        r = self.store.retrieve(10)
        self.assertEqual([x.name for _, x in r.files], ["a"])
        r = self.store.retrieve(10, r.receipt_id)
        self.assertEqual(r.files, ())
        self.assertEqual(r.next_seq, 2)

    def test_unknown_receipt(self) -> None:
        with self.assertRaises(UnknownReceipt):
            self.store.retrieve(1, "nope")

    def test_limit_validation(self) -> None:
        self.store.append([f("a", "1")])
        for bad in (0, -1, "x", True, 1.5):
            with self.assertRaises(TapeError):
                self.store.retrieve(bad)


class WriteTests(TempVolume):
    def test_replace_must_start_within_or_at_end(self) -> None:
        self.store.append([f("a", "1")])
        with self.assertRaises(TapeError):
            self.store.replace(3, [f("b", "2")])
        self.store.replace(2, [f("b", "2")])  # head+1 == append
        self.assertEqual(self.store.state()["head_seq"], 2)

    def test_empty_batch_truncates(self) -> None:
        self.store.append([f("a", "1"), f("b", "2")])
        self.store.replace(2, [])
        self.assertEqual(self.store.state()["head_seq"], 1)
        r = self.store.retrieve(5)
        self.assertEqual([x.name for _, x in r.files], ["a"])

    def test_invalid_file_makes_batch_atomic(self) -> None:
        self.store.append([f("a", "1")])
        with self.assertRaises(TapeError):
            self.store.append([f("b", "2"), {"name": "bad/name", "content": "x"}])
        with self.assertRaises(TapeError):
            self.store.append([f("b", "2"), {"name": "b"}])
        self.assertEqual(self.store.state()["head_seq"], 1)

    def test_names_are_normalised(self) -> None:
        self.store.append([{"name": "a.txt", "content": "héllo"}])
        r = self.store.retrieve(1)
        self.assertEqual(r.files[0][1].content, "héllo".encode())

    def test_loose_payload_shapes(self) -> None:
        self.store.append({"files": {"a.txt": "one", "b.txt": "two"}})
        self.store.append([{"filename": "c.txt", "text": "three"}])
        self.store.append([{"name": "d", "content": 4}, {"name": "e", "content": True}])
        r = self.store.retrieve(10)
        self.assertEqual(
            [(x.name, x.content) for _, x in r.files],
            [("a.txt", b"one"), ("b.txt", b"two"), ("c.txt", b"three"),
             ("d", b"4"), ("e", b"true")],
        )

    def test_empty_append_is_a_noop(self) -> None:
        self.store.append([f("a", "1")])
        gen = self.store.state()["generation"]
        self.store.append([])
        self.assertEqual(self.store.state()["head_seq"], 1)
        self.assertEqual(self.store.state()["generation"], gen)

    def test_base64_content(self) -> None:
        import base64

        blob = bytes([0, 255, 1, 2])
        self.store.append([{"name": "b.bin", "content_base64":
                            base64.b64encode(blob).decode()}])
        self.assertEqual(self.store.retrieve(1).files[0][1].content, blob)


class DurabilityTests(TempVolume):
    def test_state_survives_reopen(self) -> None:
        self.store.append([f("a", "1"), f("b", "2")])
        r = self.store.retrieve(1, None)
        receipt = r.receipt_id
        self.store.close()
        self.store = TapeStore(self.path)
        r2 = self.store.retrieve(5, receipt)
        self.assertEqual([x.name for _, x in r2.files], ["b"])

    def _child(self, payload: str) -> subprocess.Popen:
        code = textwrap.dedent(
            f"""
            import sys, time
            sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r})
            from tape.storage import TapeStore, FileSpec
            s = TapeStore({self.path!r}, commit_delay=3.0)
            {payload}
            """
        )
        return subprocess.Popen([sys.executable, "-c", code])

    def test_hard_stop_before_commit_leaves_volume_untouched(self) -> None:
        self.store.append([f("a", "1"), f("b", "2")])
        r = self.store.retrieve(1, None)
        receipt = r.receipt_id
        self.store.close()

        child = self._child(
            "s.append([FileSpec('c','3'), FileSpec('d','4')])"
        )
        time.sleep(0.8)  # child is inside the batch, past every insert
        child.send_signal(signal.SIGKILL)
        child.wait()

        self.store = TapeStore(self.path)
        self.assertEqual(self.store.state()["head_seq"], 2)
        r2 = self.store.retrieve(5, receipt)
        self.assertEqual([x.name for _, x in r2.files], ["b"])

    def test_confirmed_write_survives_later_stop(self) -> None:
        self.store.append([f("a", "1")])
        self.store.close()

        child = self._child("s.replace(1, [FileSpec('z','Z')])")
        time.sleep(0.8)
        child.send_signal(signal.SIGKILL)
        child.wait()

        self.store = TapeStore(self.path)
        self.assertEqual(self.store.state()["head_seq"], 1)
        self.assertEqual(self.store.retrieve(1).files[0][1].content, b"1")


if __name__ == "__main__":
    unittest.main()
