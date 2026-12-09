"""HTTP front-end for the single-volume tape.

Run it::

    python -m tape.server --volume /data/volume.db --port 8000

Endpoints (JSON in, JSON out; all of them also accept GET where it makes sense):

    POST /retrieve        {"limit": N, "receipt": "<id>"}   (receipt omitted on first read)
                          {"limit": N}                       first read starts at file 1
    GET  /retrieve?limit=N&receipt=<id>
    POST /append          {"files": [{"name": "...", "content": "..."}, ...]}
    POST /replace         {"from_seq": N, "files": [...]}
    GET  /state           volume summary
    POST /format          erase the volume (test/demo helper)

Aliases ``/read``, ``/write``, ``/files/append``, ``/files/replace``,
``/volume/retrieve`` and the ``/api`` prefixed forms are accepted as well.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import payload
from .storage import FileSpec, TapeError, TapeStore, UnknownReceipt, UnknownVolume

MAX_BODY = 64 * 1024 * 1024

RETRIEVE_PATHS = {
    "/retrieve",
    "/retrieval",
    "/retrieve-files",
    "/retrieve_files",
    "/read",
    "/get",
    "/fetch",
    "/files",
    "/files/retrieve",
    "/volume/retrieve",
    "/tape/retrieve",
    "/api/retrieve",
}
APPEND_PATHS = {
    "/append",
    "/append-files",
    "/append_files",
    "/write",
    "/push",
    "/files/append",
    "/volume/append",
    "/tape/append",
    "/api/append",
}
REPLACE_PATHS = {
    "/replace",
    "/overwrite",
    "/rewrite",
    "/replace-tail",
    "/replace_tail",
    "/truncate",
    "/files/replace",
    "/volume/replace",
    "/tape/replace",
    "/api/replace",
}
STATE_PATHS = {"/state", "/volume", "/status", "/statusz", "/api/state"}
FORMAT_PATHS = {"/format", "/erase", "/volume/format", "/api/format"}

ALSO_GET = RETRIEVE_PATHS | STATE_PATHS | {"/", "/health", "/healthz"}


def _normalise(path: str) -> str:
    path = urlsplit(path).path.rstrip("/") or "/"
    for prefix in ("/api/v1", "/api/v2", "/api"):
        if path == prefix or path.startswith(prefix + "/"):
            path = path[len(prefix):]
            if not path.startswith("/"):
                path = "/" + path
            break
    return path.rstrip("/") or "/"


def _content_fields(content: bytes) -> dict[str, Any]:
    try:
        text = content.decode("utf-8")
        decodable = True
    except UnicodeDecodeError:
        text = None
        decodable = False
    out: dict[str, Any] = {
        "content": text,
        "data": base64.b64encode(content).decode("ascii"),
        "content_base64": base64.b64encode(content).decode("ascii"),
        "size": len(content),
    }
    return out


class TapeHandler(BaseHTTPRequestHandler):
    server_version = "SingleVolumeTape/1.0"
    protocol_version = "HTTP/1.1"

    # -- plumbing ---------------------------------------------------------
    store: TapeStore

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        if os.environ.get("TAPE_ACCESS_LOG"):
            sys.stderr.write("tape: " + fmt % args + "\n")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _read_body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length")
        if length is None:
            return {}
        try:
            size = int(length)
        except ValueError:
            raise TapeError("invalid Content-Length")
        if size > MAX_BODY:
            raise TapeError("request body too large")
        raw = self.rfile.read(size)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TapeError(f"invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            # A bare list is treated as a file batch.
            if isinstance(parsed, list):
                return {"files": parsed}
            raise TapeError("JSON body must be an object or a file list")
        return parsed

    def _request(self) -> tuple[str, dict[str, Any]]:
        path = _normalise(self.path)
        params: dict[str, Any] = {}
        query = urlsplit(self.path).query
        if query:
            for key, values in parse_qs(query, keep_blank_values=True).items():
                params[key] = values[-1]
        if self.command in ("POST", "PUT", "PATCH"):
            body = self._read_body()
            params = {**params, **body}
        elif path not in ALSO_GET and self._body_waiting():
            # GET used as a transport for writes (some clients forget the verb):
            # accept it when the caller clearly sent a payload.
            params = {**params, **self._read_body()}
        return path, params

    def _body_waiting(self) -> bool:
        return self.headers.get("Content-Length") not in (None, "0") or bool(
            self.headers.get("Transfer-Encoding")
        )

    # -- verbs ------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch()

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch()

    def _dispatch(self) -> None:
        try:
            path, params = self._request()
            if path in RETRIEVE_PATHS:
                self._retrieve(params)
            elif path in APPEND_PATHS:
                self._append(params)
            elif path in REPLACE_PATHS:
                self._replace(params)
            elif path in STATE_PATHS:
                self._state()
            elif path in FORMAT_PATHS:
                self._format()
            elif path in ("/", "/health", "/healthz"):
                self._state()
            else:
                # Path-style forms: /replace/<from_seq>, /files/<seq>...
                head, _, tail = path.rpartition("/")
                if head in REPLACE_PATHS and tail.isdigit():
                    params.setdefault("from_seq", tail)
                    self._replace(params)
                elif head in REPLACE_PATHS and self.command == "DELETE":
                    params.setdefault("from_seq", tail)
                    params.setdefault("files", [])
                    self._replace(params)
                else:
                    self._error(404, "not_found", f"no route for {path}")
        except UnknownReceipt as exc:
            self._error(404, exc.code, str(exc))
        except UnknownVolume as exc:
            self._error(409, exc.code, str(exc))
        except TapeError as exc:
            self._error(400, exc.code, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self._error(500, "internal_error", f"{type(exc).__name__}: {exc}")

    # -- routes -----------------------------------------------------------
    def _retrieve(self, params: dict[str, Any]) -> None:
        started = self.store.retrieve(
            limit=payload.limit_of(params, default=1),
            receipt_id=payload.receipt_of(params),
            start_seq=payload.start_of(params),
        )
        files = [
            {
                "seq": seq,
                "index": seq - 1,
                "name": spec.name,
                **_content_fields(spec.content),
            }
            for seq, spec in started.files
        ]
        body = {
            "ok": True,
            # How many leading files of this retrieval are still valid locally.
            "retention": started.retention,
            "retained": started.retention,
            "local_prefix": started.retention,
            # Sequence number of the first returned file (1-based).
            "next_seq": started.next_seq,
            "start_seq": started.next_seq,
            "files": files,
            "receipt": started.receipt_id,
            "receipt_id": started.receipt_id,
            "head_seq": started.head_seq,
            "generation": started.generation,
            "at_end": started.next_seq > started.head_seq,
            "batch_ok": started.batch_ok,
        }
        self._send_json(200, body)

    def _append(self, params: dict[str, Any]) -> None:
        body = payload.unwrap(params)
        result = self.store.append(payload.files_of(body, required=False))
        self._send_json(
            200,
            {
                "ok": True,
                "head_seq": result.head_seq,
                "generation": result.generation,
                "first_seq": result.first_seq,
                "count": result.count,
            },
        )

    def _replace(self, params: dict[str, Any]) -> None:
        start = payload.start_of(params)
        if start is None:
            raise TapeError("missing 'from_seq'")
        result = self.store.replace(start, payload.files_of(params, required=False))
        self._send_json(
            200,
            {
                "ok": True,
                "head_seq": result.head_seq,
                "generation": result.generation,
                "first_seq": result.first_seq,
                "count": result.count,
            },
        )

    def _state(self) -> None:
        state = self.store.state()
        state = {"ok": True, "status": "ready", **state}
        self._send_json(200, state)

    def _format(self) -> None:
        self.store.wipe()
        self._send_json(200, {"ok": True, "status": "formatted", "head_seq": 0})


def _first(params: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in params and params[key] is not None:
            return params[key]
    return default


class TapeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], store: TapeStore):
        super().__init__(address, TapeHandler)
        TapeHandler.store = store


def make_server(
    volume: str,
    host: str = "0.0.0.0",
    port: int = 8000,
    *,
    write_delay: float = 0.0,
    commit_delay: float = 0.0,
    read_delay: float = 0.0,
) -> TapeServer:
    store = TapeStore(
        volume,
        write_delay=write_delay,
        commit_delay=commit_delay,
        read_delay=read_delay,
    )
    return TapeServer((host, port), store)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="single-volume tape service")
    parser.add_argument("--volume", default=os.environ.get("TAPE_VOLUME", "data/volume.db"))
    parser.add_argument("--host", default=os.environ.get("TAPE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TAPE_PORT", "8000")))
    parser.add_argument(
        "--write-delay", type=float, default=float(os.environ.get("TAPE_WRITE_DELAY", "0"))
    )
    parser.add_argument(
        "--commit-delay", type=float, default=float(os.environ.get("TAPE_COMMIT_DELAY", "0"))
    )
    parser.add_argument(
        "--read-delay", type=float, default=float(os.environ.get("TAPE_READ_DELAY", "0"))
    )
    args = parser.parse_args(argv)

    server = make_server(
        args.volume,
        args.host,
        args.port,
        write_delay=args.write_delay,
        commit_delay=args.commit_delay,
        read_delay=args.read_delay,
    )

    def _stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    sys.stderr.write(f"tape: listening on {args.host}:{args.port} volume={args.volume}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
