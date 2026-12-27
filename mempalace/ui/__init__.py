"""The memory page: a browser view of the palace, served by the HTTP hub at ``/ui/``.

The page reads and edits through the hub's own ``POST /mcp`` tools. This
module adds only what those tools lack: the static files, a trash behind the
page's deletes, a drawer's earlier versions, and a one-time code that signs
the browser in without the bearer token ever appearing in a URL or an argv.

The static files hold no palace data, so they need no credential; everything
under ``/ui/api/`` does, except exchanging a one-time code. Host and Origin
checks are the hub's own and apply to every route.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from pathlib import Path

from . import trash

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC = {
    "/ui/": ("index.html", "text/html; charset=utf-8"),
    "/ui/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/ui/app.css": ("app.css", "text/css; charset=utf-8"),
}
# Memory text is untrusted. The page renders it as text only; this policy is
# the second line of defence, and keeps the page from loading or sending
# anything beyond the hub itself.
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_MAX_BODY_BYTES = 1024 * 1024
_MAX_BULK = 200
_MAX_HISTORY = 50
_PREVIEW_CHARS = 2000
_CODE_TTL_S = 60.0
_codes: dict[str, float] = {}
_codes_lock = threading.Lock()


class UIError(Exception):
    """A refusal the page shows to the person as it is."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def owns(path: str) -> bool:
    return path == "/ui" or path.startswith("/ui/")


def handle_get(handler, path: str) -> None:
    if handler._request_rejected(require_auth=False):
        return
    if path == "/ui":
        handler._send_bytes(302, b"", "text/plain; charset=utf-8", headers={"Location": "/ui/"})
        return
    entry = _STATIC.get(path)
    if entry is None:
        handler.send_error(404, "Not Found")
        return
    name, content_type = entry
    handler._send_bytes(200, (_STATIC_DIR / name).read_bytes(), content_type, headers=_HEADERS)


def handle_post(handler, path: str) -> bool:
    """Answer a POST under ``/ui``. False means the path is not the page's."""
    if not owns(path):
        return False
    _answer_post(handler, path)
    return True


def _answer_post(handler, path: str) -> None:
    from .. import mcp_server as mcp

    if handler._request_rejected(require_auth=path != "/ui/api/session"):
        return
    action = _ACTIONS.get(path)
    if action is None:
        mcp._http_refuse(handler, 404, "Not Found")
        return
    # A cross-origin page cannot send JSON without a preflight the hub never grants.
    media_type = (handler.headers.get("Content-Type") or "").split(";", 1)[0]
    if media_type.strip().lower() != "application/json":
        mcp._http_refuse(handler, 415, "Unsupported Media Type")
        return
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = -1
    if not 0 <= length <= _MAX_BODY_BYTES:
        mcp._http_refuse(handler, 413, "Request too large")
        return
    try:
        body = json.loads(handler.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("not an object")
    except ValueError:
        _reply(handler, 400, {"error": "The request was not a JSON object."})
        return
    try:
        _reply(handler, 200, action(mcp, handler, body))
    except UIError as exc:
        _reply(handler, exc.status, {"error": str(exc)})
    except Exception as exc:
        logger.exception("memory page request failed: %s", path)
        _reply(handler, 500, {"error": f"{type(exc).__name__}: {exc}"})


def _reply(handler, status: int, payload: dict) -> None:
    from ..stored_text import dumps_client

    handler._send_bytes(
        status,
        dumps_client(payload).encode("utf-8"),
        "application/json; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


# --- signing the browser in -------------------------------------------------


def _launch(mcp, handler, body) -> dict:
    """Mint a one-time code. The caller already presented the bearer token."""
    code = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _codes_lock:
        for old in [c for c, expiry in _codes.items() if expiry <= now]:
            del _codes[old]
        _codes[code] = now + _CODE_TTL_S
    return {"code": code}


def _session(mcp, handler, body) -> dict:
    """Trade a one-time code for the bearer token."""
    code = body.get("code")
    with _codes_lock:
        expiry = _codes.pop(code, None) if isinstance(code, str) else None
    if expiry is None or expiry <= time.monotonic():
        raise UIError("This sign-in link was already used or has expired.", 403)
    return {"token": handler.server.auth_token or ""}


# --- palace operations ------------------------------------------------------


def _info(mcp, handler, body) -> dict:
    return {
        "version": mcp.__version__,
        "read_only": bool(mcp._READ_ONLY),
        "palace": mcp._config.palace_path or "",
    }


def _text_field(body: dict, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value:
        raise UIError(f"'{name}' is required.")
    return value


def _refuse_if_read_only(mcp) -> None:
    if mcp._READ_ONLY:
        raise UIError("This server is read-only.", 403)


def _delete(mcp, handler, body) -> dict:
    """Move drawers to the trash, through the same tool and guards agents use."""
    ids = body.get("drawer_ids")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= _MAX_BULK
        or not all(isinstance(i, str) and i for i in ids)
    ):
        raise UIError(f"'drawer_ids' must list 1 to {_MAX_BULK} ids.")
    deleted, errors = [], []
    for drawer_id in dict.fromkeys(ids):
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mempalace_delete_drawer", "arguments": {"drawer_id": drawer_id}},
        }
        with trash.keeping_deleted():
            response = mcp._http_dispatch(request)
        error = _tool_error(response)
        if error:
            errors.append({"drawer_id": drawer_id, "error": error})
        else:
            deleted.append(drawer_id)
    return {"deleted": deleted, "errors": errors}


def _tool_error(response) -> str | None:
    if "error" in response:
        return str(response["error"].get("message") or "The server refused the request.")
    result = json.loads(response["result"]["content"][0]["text"])
    if result.get("success"):
        return None
    return str(result.get("error") or "The delete failed.")


def _trash_list(mcp, handler, body) -> dict:
    items = []
    for entry in trash.list_trash(mcp._config.palace_path):
        content = "".join(doc or "" for doc in entry["documents"])
        meta = (entry.get("metadatas") or [{}])[0] or {}
        items.append(
            {
                "trash_id": entry["trash_id"],
                "drawer_id": entry["drawer_id"],
                "deleted_at": entry.get("deleted_at", ""),
                "wing": meta.get("wing", ""),
                "room": meta.get("room", ""),
                "preview": content[:_PREVIEW_CHARS],
                "chars": len(content),
            }
        )
    return {"items": items}


def _trash_restore(mcp, handler, body) -> dict:
    """Put a drawer back with its original ids, text and dates."""
    trash_id = _text_field(body, "trash_id")
    palace_path = mcp._config.palace_path
    with mcp._HTTP_REQUEST_LOCK:
        # Restoring is a vector write, so it passes the gates add_drawer does.
        refusal = mcp._mcp_tool_preflight_refusal(1, "mempalace_add_drawer")
        if refusal is not None:
            raise UIError(refusal["error"]["message"], 409)
        entry = trash.get_entry(palace_path, trash_id)
        if entry is None:
            raise UIError("That memory is no longer in the trash.", 404)
        col = mcp._get_collection()
        if not col:
            raise UIError("The palace could not be opened.", 503)
        ids = entry["ids"]
        if mcp._get_result_ids(col.get(ids=ids, include=[])):
            raise UIError("This memory is already in the palace, so it was not restored.", 409)
        mcp._wal_log("restore_drawer", {"drawer_id": entry["drawer_id"], "restored_ids": ids})
        col.upsert(ids=ids, documents=entry["documents"], metadatas=entry["metadatas"])
        if len(mcp._get_result_ids(col.get(ids=ids, include=[]))) != len(ids):
            raise UIError("The restore could not be confirmed. The trash copy was kept.", 500)
        mcp._invalidate_overview_caches()
        trash.remove_entries(palace_path, [trash_id])
    return {"drawer_id": entry["drawer_id"]}


def _trash_purge(mcp, handler, body) -> dict:
    _refuse_if_read_only(mcp)
    ids = None if body.get("all") is True else [_text_field(body, "trash_id")]
    return {"purged": trash.remove_entries(mcp._config.palace_path, ids)}


def _history(mcp, handler, body) -> dict:
    """What a drawer said before each edit, newest first."""
    from ..revisions import is_remine_revision, load_drawer_revisions

    rows = [
        {"recorded_at": row.get("recorded_at", ""), "content": row.get("content", "")}
        for row in load_drawer_revisions(mcp._config.palace_path, _text_field(body, "drawer_id"))
        if not is_remine_revision(row)
    ]
    return {"versions": rows[::-1][:_MAX_HISTORY]}


_ACTIONS = {
    "/ui/api/launch": _launch,
    "/ui/api/session": _session,
    "/ui/api/info": _info,
    "/ui/api/delete": _delete,
    "/ui/api/history": _history,
    "/ui/api/trash/list": _trash_list,
    "/ui/api/trash/restore": _trash_restore,
    "/ui/api/trash/purge": _trash_purge,
}
