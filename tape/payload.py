"""JSON body dissection: unwrap envelopes, pull a file payload out of any shape.

Input arrives from people, scripts and language models.  Historically these do
not agree on where ``limit`` / ``receipt`` / ``files`` live, so accept the
common spellings and nested envelopes instead of rejecting a request the
caller plainly meant.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

from .storage import FileSpec, TapeError

_TAKE_KEYS = ("take", "take_count", "num_files", "nfiles", "amount", "how_many", "k")
_LIMIT_KEYS = ("limit", "count", "n", "num", "files_count", "take", "amount",
               "batch_size", "size", "max", "how_many", "count_limit")
_RECEIPT_KEYS = ("receipt", "receipt_id", "receiptId", "receiptID", "token",
                 "cursor", "after", "checkpoint", "resume", "ticket", "mark",
                 "since", "from_receipt", "prev_receipt", "last_receipt",
                 "retrieval_receipt", "retrieval_token")
_START_KEYS = ("start_seq", "from_seq", "first_seq", "start_index", "from_index",
               "begin", "start_at", "seq", "start")
_FILES_KEYS = ("files", "batch", "items", "entries", "documents", "docs", "payload",
               "objects", "records", "writes", "archive")
_ENVELOPES = ("request", "params", "parameters", "arguments", "args", "input",
              "body", "data", "query", "content")

__all__ = [
    "unwrap",
    "pick",
    "receipt_of",
    "limit_of",
    "start_of",
    "files_of",
    "coerce_file",
    "coerce_files",
]


def unwrap(params: dict[str, Any]) -> dict[str, Any]:
    """Merge nested request envelopes into one flat mapping."""
    if not isinstance(params, dict):
        return {}
    flat = dict(params)
    for key in _ENVELOPES:
        inner = flat.get(key)
        if isinstance(inner, str):
            inner = _maybe_json(inner)
        if isinstance(inner, dict):
            for k, v in inner.items():
                flat.setdefault(k, v)
    return flat


def _maybe_json(value: str) -> Any:
    stripped = value.strip()
    if stripped[:1] not in ("{", "["):
        return value
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return value


def pick(params: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    if not isinstance(params, dict):
        return default
    for key in keys:
        if key in params and params[key] is not None:
            return params[key]
    # Last resort: case-insensitive spelling.
    lowered = {k.lower(): k for k in params}
    for key in keys:
        actual = lowered.get(key.lower())
        if actual is not None and params[actual] is not None:
            return params[actual]
    return default


def receipt_of(params: dict[str, Any]) -> str | None:
    value = pick(unwrap(params), _RECEIPT_KEYS)
    if isinstance(value, dict):
        value = pick(value, _RECEIPT_KEYS)
    if value is None:
        return None
    return str(value)


def _cadence_to_limit(value: str) -> Any:
    """Map a human batch size like ``"3 files"`` / ``"a batch of five"``."""
    number = re.search(r"\d+", value)
    if number:
        return int(number.group())
    words = {
        "one": 1, "single": 1, "two": 2, "pair": 2, "three": 3, "four": 4,
        "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    }
    lowered = value.lower()
    for word, count in words.items():
        if re.search(rf"\b{word}\b", lowered):
            return count
    return None


def limit_of(params: dict[str, Any], default: Any = 1) -> Any:
    value = pick(unwrap(params), _LIMIT_KEYS, default)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    if isinstance(value, str) and not value.strip().isdigit():
        converted = _cadence_to_limit(value)
        return default if converted is None else converted
    return value


def start_of(params: dict[str, Any]) -> Any:
    return pick(unwrap(params), _START_KEYS)


def _hunt_files(flat: dict[str, Any]) -> Any:
    """Find the batch under a non-obvious key, e.g. ``write`` or ``docs``."""
    for value in flat.values():
        if isinstance(value, (list, tuple)) and value and all(
            isinstance(item, dict)
            and any(k in item for k in ("name", "filename", "content", "data", "text"))
            for item in value
        ):
            return value
    return None


def files_of(params: dict[str, Any], *, required: bool = True) -> list[FileSpec] | Any:
    """Return the batch as ``list[FileSpec]``.

    Accepts ``{"files": [...]}``, ``{"files": {"name": {"content": ...}}}``,
    ``{"files": "..."}`` (JSON string), a bare list as the whole body, and
    one-file bodies such as ``{"name": "a", "content": "b"}``.  When no key
    matches, a single list of file-shaped objects anywhere in the request is
    used.
    """
    flat = unwrap(params)
    raw = pick(flat, _FILES_KEYS)
    if raw is None:
        raw = _hunt_files(flat)
    if raw is None:
        if all(k in flat for k in ("name", "content")) or (
            "name" in flat and "data" in flat
        ):
            return [coerce_file(flat)]
        if required:
            raise TapeError("missing 'files'")
        return []
    if isinstance(raw, str):
        raw = _maybe_json(raw)
        if isinstance(raw, str):
            raise TapeError("'files' must be a list, object or JSON string")
    if isinstance(raw, dict):
        if "name" in raw and ("content" in raw or "data" in raw or "content_base64" in raw):
            return [coerce_file(raw)]
        if all(isinstance(value, dict) for value in raw.values()) or (
            "name" in raw or "filename" in raw
        ):
            return [coerce_file({"name": name, "content": value})
                    if not isinstance(value, dict)
                    else coerce_file({"name": name, **value})
                    for name, value in raw.items()]
        return [coerce_file({"name": name, "content": value})
                for name, value in raw.items()]
    if isinstance(raw, (list, tuple)):
        return [coerce_file(item, position=i) for i, item in enumerate(raw)]
    raise TapeError("'files' must be a list of file objects")


def coerce_files(items: Any) -> list[FileSpec]:
    """Normalise a batch, transparently unwrapping ``{"files": ...}``."""
    if isinstance(items, FileSpec):
        return [items]
    if isinstance(items, dict) and any(k in items for k in _FILES_KEYS + ("name",)):
        if "name" not in items:
            return files_of(items)
    if isinstance(items, (list, tuple)):
        return [coerce_file(item, i) for i, item in enumerate(items)]
    return files_of({"files": items})


def coerce_file(item: Any, position: int = 0) -> FileSpec:
    if isinstance(item, FileSpec):
        return item
    if isinstance(item, str):
        # Bare content, numbered name.
        return FileSpec(f"file-{position + 1}", item)
    if not isinstance(item, dict):
        raise TapeError("each file must be an object, a string or a FileSpec")
    name = pick(item, ("name", "filename", "file_name", "path", "title", "id", "key"))
    if name is None or name == "":
        name = f"file-{position + 1}"
    data = None
    b64 = pick(item, ("content_base64", "content_b64", "base64", "b64"))
    if b64:
        try:
            data = base64.b64decode(str(b64), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise TapeError(f"invalid base64 content for {name!r}") from exc
    elif "content" in item:
        data = item["content"]
    elif "data" in item:
        data = item["data"]
    elif "text" in item:
        data = item["text"]
    elif "body" in item:
        data = item["body"]
    elif "value" in item:
        data = item["value"]
    if data is None:
        raise TapeError(f"file {name!r} has no 'content'")
    if isinstance(data, (dict, list)):
        data = json.dumps(data, ensure_ascii=False)
    if isinstance(data, bool):
        data = "true" if data else "false"
    if isinstance(data, int):
        data = str(data)
    if isinstance(data, float):
        data = repr(data)
    if isinstance(data, (bytes, bytearray)):
        data = bytes(data)
    if not isinstance(data, (str, bytes)):
        raise TapeError(f"file {name!r}: 'content' must be a string, number"
                        " or bytes")
    return FileSpec(str(name), data)
