"""Single-volume virtual tape: catalogue, retrieval receipts, atomic writes.

Concepts
--------
* The volume holds a contiguous, ordered sequence of files numbered from 1.
  ``head_seq`` is the number of files currently on it.
* Every successful *write* (append or tail replacement) advances a monotonic
  ``generation``.  Each file stores the generation it was written in
  (``written_gen``).  Reads never advance it.
* A retrieval receipt is an opaque cursor that remembers two things:
  ``next_seq``     -- the first sequence number the archivist has not read yet
  ``snapshot_gen`` -- the volume generation at the moment that read happened
* Receipts minted by this version are self-contained, URL-safe cursor tokens
  (``rt1-...``).  They need no row write at issue time, so a retrieval can
  hand out its receipt *while another process holds an uncommitted overwrite
  open*: the token carries the same cursor information the old ``receipts``
  table row used to store and stays valid across restarts and upgrades.
* Classic receipts are 32-hex ids persisted in the ``receipts`` table by
  earlier versions.  They are still accepted: the table is read on use, so a
  receipt issued before an upgrade keeps working.
* When a receipt is used for the next retrieval, the prefix ``1..next_seq-1``
  is checked for files that have been rewritten since the snapshot
  (``written_gen > snapshot_gen``) or removed.  The earliest such sequence is
  where the re-read starts.  Because an overwrite always replaces a whole
  suffix, this single generation check detects the overwrite position even if
  the replacement file happens to have the same name.
* ``retention`` reported to the caller is always ``start - 1``: the leading
  files that are still valid locally, immediately followed by the batch being
  returned.

Durability
----------
Every mutating request stages its rows inside one SQLite transaction
(``synchronous=FULL``, WAL) and commits before the HTTP success response.
A hard stop therefore leaves each write batch either fully applied or not
applied at all, and any cursor receipt the archivist already holds stays
usable after the service restarts (tokens are self-contained; classic receipts
live in the same durable database).

Concurrency
-----------
Writes are serialised by a process-wide ``fcntl`` lock (plus an in-process
lock and SQLite's own writer lock); each write batch is one atomic
transaction.

Reads never take that exclusive lock and never start a write transaction:
they open a ``query_only`` connection and pin one WAL snapshot with a read
transaction.  A reader therefore sees the last *committed* volume even while
a writer has staged an overwrite and is lingering before commit -- ``/state``
and ``/retrieve`` answer immediately with the old generation and contents
instead of queueing behind the open write.  The batch and the new receipt are
captured from that snapshot before the connection is released; a overwrite
that commits in the meantime does not change what the caller receives.
"""

from __future__ import annotations

import base64
import json
import fcntl
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

FORMAT = "single-volume-tape/v1"
MAX_RETRIEVAL = 256

# Prefix of self-contained cursor receipts (versioned so legacy hex ids and
# forged/garbage strings can be distinguished).
RECEIPT_TOKEN_PREFIX = "rt1-"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    track          INTEGER PRIMARY KEY,
    format         TEXT    NOT NULL,
    generation     INTEGER NOT NULL,
    head_seq       INTEGER NOT NULL,
    created_at     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS tape_files (
    seq          INTEGER PRIMARY KEY,
    name         TEXT    NOT NULL,
    content      BLOB    NOT NULL,
    written_gen  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id   TEXT    PRIMARY KEY,
    next_seq     INTEGER NOT NULL,
    snapshot_gen INTEGER NOT NULL,
    issued_at    TEXT    NOT NULL
);
"""


class TapeError(ValueError):
    """The request cannot be satisfied."""

    code = "invalid_request"


class UnknownReceipt(TapeError):
    code = "unknown_receipt"


class UnknownVolume(TapeError):
    code = "unknown_volume"


@dataclass(frozen=True)
class FileSpec:
    name: str
    content: bytes

    def __post_init__(self) -> None:
        if isinstance(self.content, str):
            object.__setattr__(self, "content", self.content.encode("utf-8"))
        elif isinstance(self.content, (bytearray, memoryview)):
            object.__setattr__(self, "content", bytes(self.content))
        object.__setattr__(self, "name", str(self.name))


@dataclass(frozen=True)
class Retrieval:
    retention: int
    next_seq: int
    files: tuple[tuple[int, FileSpec], ...]
    receipt_id: str
    head_seq: int
    generation: int
    batch_ok: bool = True


@dataclass(frozen=True)
class WriteResult:
    head_seq: int
    generation: int
    first_seq: int
    count: int


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _valid_name(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise TapeError("file name must be a non-empty string")
    if "\x00" in value:
        raise TapeError("file name must not contain NUL")
    if "/" in value:
        raise TapeError("file name must not contain '/'")
    return value


def _as_files(files: Any) -> list[FileSpec]:
    """Normalise a batch from the storage layer's point of view.

    The HTTP layer already funnels payloads through ``tape.payload``; this keeps
    direct Python callers equally forgiving.
    """
    from . import payload as payload_mod

    if files is None:
        return []
    if isinstance(files, FileSpec):
        files = [files]
    if isinstance(files, dict):
        if any(key in files for key in payload_mod._FILES_KEYS + ("name", "filename")):
            return payload_mod.files_of(files)
        return payload_mod.files_of({"files": files})
    if isinstance(files, str):
        return payload_mod.files_of({"files": files})
    if isinstance(files, (list, tuple)):
        return payload_mod.coerce_files(files)
    raise TapeError("'files' must be a list of file objects")


def _check_int(value: Any, field: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        # Accept integral strings from simple JSON clients.
        if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            value = int(value.strip())
        else:
            raise TapeError(f"'{field}' must be an integer")
    if minimum is not None and value < minimum:
        raise TapeError(f"'{field}' must be >= {minimum}")
    return value


# ---------------------------------------------------------------- receipts

def _encode_cursor_receipt(next_seq: int, snapshot_gen: int) -> str:
    """Mint an opaque, self-contained cursor receipt.

    The token carries exactly the two facts a receipt row would store, so it
    can be validated after a restart (or an upgrade) without touching the
    database -- and it can be issued while a writer holds the volume's write
    lock for an extended pre-commit delay.
    """
    payload = json.dumps(
        {"n": int(next_seq), "g": int(snapshot_gen)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    return RECEIPT_TOKEN_PREFIX + encoded


def _decode_cursor_token(receipt_id: str) -> tuple[int, int] | None:
    """Return ``(next_seq, snapshot_gen)`` for a self-contained token.

    Returns ``None`` for legacy (non-token) receipt strings.  Raises
    :class:`UnknownReceipt` for a string that looks like a token but is
    malformed.
    """
    if not receipt_id.startswith(RECEIPT_TOKEN_PREFIX):
        return None
    blob = receipt_id[len(RECEIPT_TOKEN_PREFIX):]
    try:
        padded = blob + "=" * (-len(blob) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        next_seq = data["n"]
        snapshot_gen = data["g"]
    except Exception as exc:  # noqa: BLE001 - any malformed token is unknown
        raise UnknownReceipt(f"unknown receipt: {receipt_id}") from exc
    if (
        isinstance(next_seq, bool)
        or not isinstance(next_seq, int)
        or next_seq < 1
        or isinstance(snapshot_gen, bool)
        or not isinstance(snapshot_gen, int)
        or snapshot_gen < 0
    ):
        raise UnknownReceipt(f"unknown receipt: {receipt_id}")
    return next_seq, snapshot_gen


class TapeStore:
    """Persistent state of one tape volume.

    ``write_delay``/``commit_delay``/``read_delay`` are simulation knobs in
    seconds (tests and demos use them to widen crash/concurrency windows).
    They do not change semantics.
    """

    def __init__(
        self,
        path: str,
        *,
        write_delay: float = 0.0,
        commit_delay: float = 0.0,
        read_delay: float = 0.0,
    ):
        self.path = os.path.abspath(os.fspath(path))
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._write_delay = write_delay
        self._commit_delay = commit_delay
        self._read_delay = read_delay
        # Serialises write transactions inside this process.  Reads deliberately
        # do not take it: they use lock-free WAL snapshots.
        self._write_lock = threading.Lock()
        self._lock_path = self.path + ".lock"
        self._init_db()

    # ------------------------------------------------------------- plumbing
    def _connect_write(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None, check_same_thread=False
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _connect_read(self) -> sqlite3.Connection:
        """A connection that can only read and never blocks on a writer.

        In WAL mode a read transaction pins the last committed snapshot and is
        not blocked by an open (even uncommitted) writer transaction.
        """
        conn = sqlite3.connect(
            self.path, timeout=5, isolation_level=None, check_same_thread=False
        )
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect_write()
        try:
            conn.executescript(_SCHEMA)
            with conn:
                if conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0:
                    conn.execute(
                        "INSERT INTO meta (track, format, generation, head_seq, created_at)"
                        " VALUES (1, ?, 0, 0, ?)",
                        (FORMAT, _now()),
                    )
        finally:
            conn.close()

    @contextmanager
    def _write_txn(self) -> Iterator[sqlite3.Connection]:
        """Serialise state *changes* across threads and processes."""
        with self._write_lock:
            conn = self._connect_write()
            lock_file = open(self._lock_path, "a+b")
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
                lock_file.close()
                conn.close()

    @contextmanager
    def _read_txn(self) -> Iterator[sqlite3.Connection]:
        """Pin one committed WAL snapshot for a read-only operation."""
        conn = self._connect_read()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        finally:
            # Closing an open read transaction discards it; the connection is
            # query-only, so there is nothing to roll back.
            conn.close()

    def _read_meta(self) -> tuple[int, int, str]:
        with self._read_txn() as conn:
            return self._meta(conn)

    def _meta(self, conn: sqlite3.Connection) -> tuple[int, int, str]:
        row = conn.execute(
            "SELECT generation, head_seq, format FROM meta WHERE track = 1"
        ).fetchone()
        if row is None:
            raise UnknownVolume("volume has not been formatted")
        return int(row[0]), int(row[1]), str(row[2])

    @staticmethod
    def _insert_receipt(conn: sqlite3.Connection, next_seq: int, gen: int) -> str:
        """Persist a classic UUID receipt (used for legacy/raw write paths)."""
        receipt_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO receipts (receipt_id, next_seq, snapshot_gen, issued_at)"
            " VALUES (?, ?, ?, ?)",
            (receipt_id, next_seq, gen, _now()),
        )
        return receipt_id

    def _resolve_receipt(
        self, conn: sqlite3.Connection, receipt_id: str
    ) -> tuple[int, int]:
        """Resolve a client-supplied receipt to ``(next_seq, snapshot_gen)``.

        New tokens are self-contained; legacy UUID receipts are looked up in
        the durable ``receipts`` table so receipts issued by older versions
        remain usable after an upgrade/restart.
        """
        cursor = _decode_cursor_token(receipt_id)
        if cursor is not None:
            return cursor
        row = conn.execute(
            "SELECT next_seq, snapshot_gen FROM receipts"
            " WHERE receipt_id = ?",
            (receipt_id,),
        ).fetchone()
        if row is None:
            raise UnknownReceipt(f"unknown receipt: {receipt_id}")
        return int(row[0]), int(row[1])

    # --------------------------------------------------------------- writes
    def append(self, files: Any = None) -> WriteResult:
        """Append a batch at the end of the volume.

        The whole batch is committed or none of it is.
        """
        batch = _as_files(files)
        if not batch:
            gen, head, _fmt = self._read_meta()
            return WriteResult(head, gen, head + 1, 0)
        if self._write_delay > 0:
            time.sleep(self._write_delay)
        with self._write_txn() as conn:
            gen, head, _fmt = self._meta(conn)
            new_gen = gen + 1
            first = head + 1
            for offset, spec in enumerate(batch):
                conn.execute(
                    "INSERT INTO tape_files (seq, name, content, written_gen)"
                    " VALUES (?, ?, ?, ?)",
                    (first + offset, _valid_name(spec.name),
                     sqlite3.Binary(spec.content), new_gen),
                )
            self._finish_write(conn, new_gen, head + len(batch))
        return WriteResult(head + len(batch), new_gen, first, len(batch))

    def replace(self, from_seq: Any = None, files: Any = None) -> WriteResult:
        """Replace the old tape tail starting at ``from_seq``.

        ``from_seq`` may be ``head_seq + 1`` (an append).  The rest of the
        volume from ``from_seq`` onwards -- names, contents, sequence numbers --
        is removed and the batch is laid down in its place.  An empty batch
        truncates the volume at ``from_seq - 1``.
        """
        start = _check_int(from_seq, "from_seq", 1)
        batch = _as_files(files)
        if self._write_delay > 0:
            time.sleep(self._write_delay)
        with self._write_txn() as conn:
            gen, head, _fmt = self._meta(conn)
            if start > head + 1:
                raise TapeError(
                    f"from_seq {start} is beyond the end of the volume (head {head})"
                )
            new_gen = gen + 1
            conn.execute("DELETE FROM tape_files WHERE seq >= ?", (start,))
            for offset, spec in enumerate(batch):
                conn.execute(
                    "INSERT INTO tape_files (seq, name, content, written_gen)"
                    " VALUES (?, ?, ?, ?)",
                    (start + offset, _valid_name(spec.name),
                     sqlite3.Binary(spec.content), new_gen),
                )
            self._finish_write(conn, new_gen, start - 1 + len(batch))
        return WriteResult(start - 1 + len(batch), new_gen, start, len(batch))

    def _finish_write(self, conn: sqlite3.Connection, gen: int, head: int) -> None:
        conn.execute(
            "UPDATE meta SET generation = ?, head_seq = ? WHERE track = 1",
            (gen, head),
        )
        if self._commit_delay > 0:
            # Staging is complete but not durable yet.  A crash here must roll
            # the whole batch back; concurrent readers keep seeing the old
            # committed snapshot thanks to WAL MVCC.
            time.sleep(self._commit_delay)

    # --------------------------------------------------------------- reads
    def retrieve(
        self, limit: Any = 1, receipt_id: Any = None, start_seq: Any = None
    ) -> Retrieval:
        """Return the next ``limit`` files for a reader (first read starts at 1).

        With ``receipt_id`` the reader's prefix is re-validated first.  If an
        overwrite touched the already-read part, the earliest affected
        sequence is returned again, even when a file with the same name is
        present.  Otherwise reading simply continues.

        The whole decision -- snapshot generation/head, receipt cursor,
        resume point and batch rows -- is made inside one read-only WAL
        snapshot and the new receipt is minted from it, so a concurrent
        uncommitted overwrite cannot block or alter the answer.
        """
        count = _check_int(limit, "limit", 1)
        if count > MAX_RETRIEVAL:
            raise TapeError(f"limit must be at most {MAX_RETRIEVAL}")
        if receipt_id is not None and not isinstance(receipt_id, str):
            raise TapeError("'receipt' must be a string")

        with self._read_txn() as conn:
            gen, head, _fmt = self._meta(conn)
            if receipt_id is not None:
                next_seq_hint, snapshot_gen = self._resolve_receipt(conn, receipt_id)
                read_head = next_seq_hint - 1
                start = self._resume_point(conn, read_head, snapshot_gen, head)
            elif start_seq is not None:
                start = _check_int(start_seq, "start_seq", 1)
                if start > head + 1:
                    raise TapeError(
                        f"start_seq {start} is beyond the end of the volume"
                        f" (head {head})"
                    )
            else:
                start = 1

            rows = conn.execute(
                "SELECT seq, name, content FROM tape_files"
                " WHERE seq >= ? ORDER BY seq LIMIT ?",
                (start, count),
            ).fetchall()
            files = tuple(
                (int(r[0]), FileSpec(str(r[1]), bytes(r[2]))) for r in rows
            )
            last = files[-1][0] if files else start - 1
            # Self-contained cursor: no write lock needed, even if a writer is
            # currently holding the volume transaction open.
            new_receipt = _encode_cursor_receipt(last + 1, gen)
            retention = start - 1

        if self._read_delay > 0:
            time.sleep(self._read_delay)

        return Retrieval(
            retention=retention,
            next_seq=start,
            files=files,
            receipt_id=new_receipt,
            head_seq=head,
            generation=gen,
        )

    @staticmethod
    def _resume_point(
        conn: sqlite3.Connection, read_head: int, snapshot_gen: int, head: int
    ) -> int:
        """First sequence that the archivist must (re)read.

        Files that were written after the snapshot and lie inside the read
        prefix are overwritten material; the smallest such sequence is the
        earliest overwrite.  Files beyond the new head are gone and count as
        overwritten at ``head + 1``.  Everything before that is still valid.
        """
        if read_head <= 0:
            return 1
        limit_seq = min(read_head, head)
        row = conn.execute(
            "SELECT MIN(seq) FROM tape_files"
            " WHERE seq <= ? AND written_gen > ?",
            (limit_seq, snapshot_gen),
        ).fetchone()
        rewritten = row[0] if row is not None else None
        truncated = head + 1 if head < read_head else None
        candidates = [int(x) for x in (rewritten, truncated) if x is not None]
        if candidates:
            return min(candidates)
        return read_head + 1

    # -------------------------------------------------------------- helpers
    def state(self) -> dict[str, Any]:
        gen, head, fmt = self._read_meta()
        return {
            "format": fmt,
            "head_seq": head,
            "generation": gen,
            # ``files``/``count`` are the number of archived items (件数).
            "files": head,
            "count": head,
        }

    def close(self) -> None:
        """No persistent handle is kept; present for symmetry with ``open``."""

    def wipe(self) -> None:
        """Test helper: return the volume to an empty state."""
        with self._write_txn() as conn:
            conn.execute("DELETE FROM tape_files")
            conn.execute("DELETE FROM receipts")
            conn.execute(
                "UPDATE meta SET generation = 0, head_seq = 0, created_at = ?"
                " WHERE track = 1",
                (_now(),),
            )
