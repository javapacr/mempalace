"""The memory page: its routes, its sign-in, and the trash behind its deletes."""

import http.client
import json
import threading
from types import SimpleNamespace

import pytest

from mempalace import cli, mcp_server as mcp, ui
from mempalace.revisions import append_drawer_revision
from mempalace.ui import trash

TOKEN = "test-ui-token"


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """A running hub that requires a token, on a fresh palace."""
    palace = tmp_path / "palace"
    palace.mkdir()
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", TOKEN)
    monkeypatch.setattr(
        mcp,
        "_config",
        SimpleNamespace(
            palace_path=str(palace), collection_name="mempalace_drawers", chunk_size=800
        ),
    )
    monkeypatch.setattr(mcp, "_READ_ONLY", False)
    monkeypatch.setattr(ui, "_codes", {})
    httpd = mcp._build_http_server("127.0.0.1", 0)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    yield SimpleNamespace(port=httpd.server_address[1], palace=str(palace))
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def _request(hub, method, path, body=None, *, token=TOKEN, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=5)
    try:
        send = {"Content-Type": "application/json"} if method == "POST" else {}
        if token:
            send["Authorization"] = f"Bearer {token}"
        send.update(headers or {})
        raw = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
        conn.request(method, path, body=raw if method == "POST" else None, headers=send)
        response = conn.getresponse()
        return response.status, response.read(), response.headers
    finally:
        conn.close()


def _api(hub, name, body=None, **kwargs):
    status, raw, _ = _request(hub, "POST", f"/ui/api/{name}", body, **kwargs)
    return status, json.loads(raw)


class FakeCollection:
    """Just enough of a collection for a delete and a restore."""

    def __init__(self, rows):
        self.rows = dict(rows)

    def get(self, *, ids, include):
        found = [i for i in ids if i in self.rows]
        return {
            "ids": found,
            "documents": [self.rows[i][0] for i in found],
            "metadatas": [self.rows[i][1] for i in found],
        }

    def delete(self, *, ids):
        for drawer_id in ids:
            self.rows.pop(drawer_id, None)

    def upsert(self, *, ids, documents, metadatas):
        self.rows.update(zip(ids, zip(documents, metadatas)))


@pytest.fixture
def collection(hub, monkeypatch):
    col = FakeCollection({"d1": ("exact\r\nwords", {"wing": "w", "room": "r", "filed_at": "2026"})})
    monkeypatch.setattr(mcp, "_get_collection", lambda create=False: col)
    monkeypatch.setattr(mcp, "_is_chroma_backend", lambda: False)
    monkeypatch.setattr(mcp, "_mcp_tool_preflight_refusal", lambda *a, **k: None)
    monkeypatch.setattr(mcp, "_wal_log", lambda *a, **k: None)
    monkeypatch.setattr(mcp, "_invalidate_overview_caches", lambda: None)
    monkeypatch.setattr("mempalace.palace.drawers_removed", lambda *a, **k: {"closets_deleted": 0})
    return col


# --- routes ---------------------------------------------------------------


@pytest.mark.parametrize("path", ["/ui/", "/ui/app.js", "/ui/app.css"])
def test_static_files_need_no_token_and_carry_the_policy(hub, path):
    status, body, headers = _request(hub, "GET", path, token=None)
    assert status == 200 and body
    policy = headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy


def test_page_root_redirects_and_unknown_files_are_not_found(hub):
    status, _, headers = _request(hub, "GET", "/ui")
    assert (status, headers["Location"]) == (302, "/ui/")
    assert _request(hub, "GET", "/ui/../config.py")[0] == 404
    assert _request(hub, "POST", "/ui/api/nope")[0] == 404


@pytest.mark.parametrize("name", sorted(p.rsplit("/ui/api/")[-1] for p in ui._ACTIONS))
def test_every_action_but_the_code_exchange_needs_the_token(hub, name):
    status, _, _ = _request(hub, "POST", f"/ui/api/{name}", token=None)
    assert status == (403 if name == "session" else 401)


def test_foreign_pages_are_refused(hub):
    evil = {"Origin": "https://evil.example"}
    assert _request(hub, "GET", "/ui/", headers=evil)[0] == 403
    assert _request(hub, "POST", "/ui/api/info", headers=evil)[0] == 403
    assert _request(hub, "POST", "/ui/api/info", headers={"Content-Type": "text/plain"})[0] == 415


@pytest.mark.parametrize("raw", [b"{", b"[]", b"\xff"])
def test_a_body_that_is_not_an_object_is_refused(hub, raw):
    assert _request(hub, "POST", "/ui/api/info", raw)[0] == 400


def test_oversized_body_is_refused(hub, monkeypatch):
    monkeypatch.setattr(ui, "_MAX_BODY_BYTES", 10)
    assert _request(hub, "POST", "/ui/api/info", b" " * 11)[0] == 413


def test_info_reports_read_only(hub, monkeypatch):
    monkeypatch.setattr(mcp, "_READ_ONLY", True)
    status, body = _api(hub, "info")
    assert status == 200 and body["read_only"] is True and body["palace"] == hub.palace


# --- sign-in --------------------------------------------------------------


def test_a_launch_code_works_once(hub):
    code = _api(hub, "launch")[1]["code"]
    assert _api(hub, "session", {"code": code}, token=None) == (200, {"token": TOKEN})
    assert _api(hub, "session", {"code": code}, token=None)[0] == 403


def test_an_expired_code_is_refused_and_swept(hub, monkeypatch):
    monkeypatch.setattr(ui, "_CODE_TTL_S", -1.0)
    code = _api(hub, "launch")[1]["code"]
    assert _api(hub, "session", {"code": code}, token=None)[0] == 403
    stale = _api(hub, "launch")[1]["code"]
    _api(hub, "launch")
    assert stale not in ui._codes


# --- delete, trash, restore -----------------------------------------------


def test_delete_then_restore_returns_the_exact_rows(hub, collection):
    before = dict(collection.rows)
    status, body = _api(hub, "delete", {"drawer_ids": ["d1", "missing"]})
    assert status == 200 and body["deleted"] == ["d1"]
    assert [e["drawer_id"] for e in body["errors"]] == ["missing"]
    assert collection.rows == {}

    [item] = _api(hub, "trash/list")[1]["items"]
    assert (item["wing"], item["room"], item["preview"]) == ("w", "r", "exact\r\nwords")
    assert _api(hub, "trash/restore", {"trash_id": item["trash_id"]}) == (200, {"drawer_id": "d1"})
    assert collection.rows == before
    assert _api(hub, "trash/list")[1]["items"] == []
    assert _api(hub, "trash/restore", {"trash_id": item["trash_id"]})[0] == 404


def test_restore_never_overwrites_a_drawer_in_the_palace(hub, collection):
    _api(hub, "delete", {"drawer_ids": ["d1"]})
    collection.rows["d1"] = ("newer", {})
    [item] = _api(hub, "trash/list")[1]["items"]
    assert _api(hub, "trash/restore", {"trash_id": item["trash_id"]})[0] == 409
    assert collection.rows["d1"][0] == "newer"
    assert len(trash.list_trash(hub.palace)) == 1


def test_a_restore_that_cannot_be_confirmed_keeps_the_trash_copy(hub, collection, monkeypatch):
    _api(hub, "delete", {"drawer_ids": ["d1"]})
    monkeypatch.setattr(collection, "upsert", lambda **kwargs: None)
    [item] = trash.list_trash(hub.palace)
    assert _api(hub, "trash/restore", {"trash_id": item["trash_id"]})[0] == 500
    assert len(trash.list_trash(hub.palace)) == 1


def test_nothing_is_deleted_when_the_trash_cannot_be_written(hub, collection, monkeypatch):
    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(trash, "_write", full)
    body = _api(hub, "delete", {"drawer_ids": ["d1"]})[1]
    assert body["deleted"] == [] and "disk full" in body["errors"][0]["error"]
    assert "d1" in collection.rows


def test_an_agent_delete_does_not_use_the_trash(hub, collection):
    assert mcp.tool_delete_drawer("d1")["success"]
    assert trash.list_trash(hub.palace) == []


@pytest.mark.parametrize("ids", [None, [], "d1", [1], [""], ["x"] * 201])
def test_delete_refuses_a_bad_id_list(hub, ids):
    assert _api(hub, "delete", {"drawer_ids": ids})[0] == 400


def test_read_only_refuses_every_change(hub, collection, monkeypatch):
    _api(hub, "delete", {"drawer_ids": ["d1"]})
    [item] = trash.list_trash(hub.palace)
    collection.rows["d2"] = ("kept", {})
    monkeypatch.undo()
    monkeypatch.setattr(mcp, "_READ_ONLY", True)
    monkeypatch.setattr(mcp, "_config", SimpleNamespace(palace_path=hub.palace))
    assert _api(hub, "delete", {"drawer_ids": ["d2"]})[1]["deleted"] == []
    assert _api(hub, "trash/restore", {"trash_id": item["trash_id"]})[0] == 409
    assert _api(hub, "trash/purge", {"all": True})[0] == 403
    assert len(trash.list_trash(hub.palace)) == 1


def test_purge_one_then_all(hub, collection):
    for n in range(3):
        collection.rows[f"p{n}"] = (str(n), {})
    _api(hub, "delete", {"drawer_ids": ["p0", "p1", "p2"]})
    newest = trash.list_trash(hub.palace)[0]
    assert newest["drawer_id"] == "p2"
    assert _api(hub, "trash/purge", {"trash_id": newest["trash_id"]})[1] == {"purged": 1}
    assert _api(hub, "trash/purge", {})[0] == 400
    assert _api(hub, "trash/purge", {"all": True})[1] == {"purged": 2}
    assert not trash.trash_path(hub.palace).exists()


def test_an_unreadable_trash_line_survives_other_changes(tmp_path):
    palace = str(tmp_path)
    trash.trash_path(palace).write_bytes(b'{"torn\n')
    record = {"ids": ["a"], "documents": ["x"], "metadatas": [{}]}
    with trash.keeping_deleted():
        trash.keep_if_requested(palace, "a", record)
    [entry] = trash.list_trash(palace)
    trash.remove_entries(palace, [entry["trash_id"]])
    assert trash.trash_path(palace).read_bytes() == b'{"torn\n'


def test_history_is_newest_first_and_leaves_out_remined_text(hub):
    append_drawer_revision(hub.palace, "d1", "first")
    append_drawer_revision(hub.palace, "d1", "second")
    append_drawer_revision(hub.palace, "d1", "mined", {"revision_reason": "remine_overwrite"})
    versions = _api(hub, "history", {"drawer_id": "d1"})[1]["versions"]
    assert [v["content"] for v in versions] == ["second", "first"]
    assert _api(hub, "history")[0] == 400


def test_an_unexpected_failure_is_reported_not_dropped(hub, monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setitem(ui._ACTIONS, "/ui/api/info", broken)
    assert _api(hub, "info") == (500, {"error": "RuntimeError: boom"})


# --- mempalace ui ---------------------------------------------------------


class FakeHub:
    base_url = "http://127.0.0.1:8765"
    read_only = False

    def _open(self, url, body, timeout):
        assert url == f"{self.base_url}/ui/api/launch"
        reply = SimpleNamespace(read=lambda: b'{"code": "one-time"}')
        return _Context(reply)


class _Context:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *exc):
        return False


def _ui_args(tmp_path, **over):
    base = {"palace": str(tmp_path), "port": 9000, "read_only": False, "no_browser": False}
    return SimpleNamespace(**{**base, **over}, backend=None, global_backend="qdrant")


def test_ui_opens_a_running_hub_with_a_one_time_code(tmp_path, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(cli, "_ui_hub", lambda palace: FakeHub())
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    cli.cmd_ui(_ui_args(tmp_path))
    assert opened == ["http://127.0.0.1:8765/ui/#code=one-time"]
    assert "one-time" not in capsys.readouterr().out


def test_ui_starts_a_loopback_server_when_none_runs(tmp_path, monkeypatch, capsys):
    started = {}

    class Server:
        def __init__(self, argv, **kwargs):
            started["argv"] = argv

        def poll(self):
            return None if "stopped" not in started else 0

        def wait(self, timeout=None):
            if timeout is None:
                raise KeyboardInterrupt

        def terminate(self):
            started["stopped"] = True

    hubs = iter([None, None, FakeHub()])
    monkeypatch.setattr(cli, "_ui_hub", lambda palace: next(hubs))
    monkeypatch.setattr("subprocess.Popen", Server)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    cli.cmd_ui(_ui_args(tmp_path, no_browser=True, read_only=True))
    argv = started["argv"]
    assert argv[argv.index("serve") :] == [
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        "9000",
        "--read-only",
    ]
    assert argv[argv.index("--backend") + 1] == "qdrant"
    assert started["stopped"]
    assert "#code=one-time" in capsys.readouterr().out


def test_ui_says_so_when_the_server_does_not_start(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_ui_hub", lambda palace: None)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: SimpleNamespace(poll=lambda: 2))
    with pytest.raises(SystemExit) as stop:
        cli.cmd_ui(_ui_args(tmp_path))
    assert stop.value.code == 1
    assert "did not start" in capsys.readouterr().err
