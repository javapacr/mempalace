"""The memory page's trash: drawers it deleted, kept so they can be put back.

Only deletes made from the page land here. An MCP or CLI delete stays final,
as those tools document. The file sits in the palace directory, the same
privacy domain as the drawers and ``drawer_revisions.jsonl``, and holds every
stored row verbatim, so a restore needs no re-chunking and keeps the original
ids and dates. Nothing expires; the page offers "delete forever".
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
from pathlib import Path
from uuid import uuid4

from ..fsio import atomic_write_bytes, make_private_dir
from ..stored_text import dumps_internal
from ..timeutil import utc_now_iso

_TRASH_FILENAME = "ui_trash.jsonl"

# Set around one delete. The handler runs on the request's own thread, so a
# concurrent MCP delete never sees it.
_keep_deleted: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mempalace_ui_keep_deleted", default=False
)


@contextlib.contextmanager
def keeping_deleted():
    """Deletes inside this block save each drawer to the trash first."""
    token = _keep_deleted.set(True)
    try:
        yield
    finally:
        _keep_deleted.reset(token)


def trash_path(palace_path: str) -> Path:
    return Path(palace_path) / _TRASH_FILENAME


def _locked(palace_path: str):
    from ..palace import mine_lock

    return mine_lock(os.path.abspath(str(trash_path(palace_path))))


def _read(palace_path: str) -> tuple[list[dict], list[bytes]]:
    """Entries oldest first, and any lines that do not parse (kept as they are)."""
    try:
        raw = trash_path(palace_path).read_bytes()
    except FileNotFoundError:
        return [], []
    entries, unreadable = [], []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        if isinstance(entry, dict) and entry.get("trash_id") and entry.get("ids"):
            entries.append(entry)
        else:
            unreadable.append(line)
    return entries, unreadable


def _write(palace_path: str, entries: list[dict], unreadable: list[bytes]) -> None:
    lines = unreadable + [dumps_internal(e, default=str).encode("utf-8") for e in entries]
    path = trash_path(palace_path)
    if not lines:
        path.unlink(missing_ok=True)
        return
    make_private_dir(path.parent)
    atomic_write_bytes(path, b"\n".join(lines) + b"\n")


def keep_if_requested(palace_path: str, drawer_id: str, record: dict) -> None:
    """Save ``record`` when the page asked for this delete.

    Raises ``OSError`` when it cannot be saved; the caller must not delete then.
    """
    if not _keep_deleted.get():
        return
    if not palace_path:
        raise OSError("no palace path to keep the deleted drawer in")
    entry = {
        "trash_id": uuid4().hex,
        "drawer_id": drawer_id,
        "deleted_at": utc_now_iso(),
        "ids": list(record["ids"]),
        "documents": list(record["documents"]),
        "metadatas": list(record["metadatas"]),
    }
    with _locked(palace_path):
        entries, unreadable = _read(palace_path)
        _write(palace_path, [*entries, entry], unreadable)


def list_trash(palace_path: str) -> list[dict]:
    """Every entry, most recently deleted first."""
    return _read(palace_path)[0][::-1]


def get_entry(palace_path: str, trash_id: str) -> dict | None:
    return next((e for e in _read(palace_path)[0] if e["trash_id"] == trash_id), None)


def remove_entries(palace_path: str, trash_ids=None) -> int:
    """Drop the named entries, or all of them when ``trash_ids`` is None."""
    with _locked(palace_path):
        entries, unreadable = _read(palace_path)
        if trash_ids is None:
            kept, unreadable = [], []
        else:
            wanted = set(trash_ids)
            kept = [e for e in entries if e["trash_id"] not in wanted]
        if len(kept) != len(entries) or trash_ids is None:
            _write(palace_path, kept, unreadable)
        return len(entries) - len(kept)
