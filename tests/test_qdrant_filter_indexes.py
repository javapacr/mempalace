# tests/test_qdrant_filter_indexes.py
"""
Tests for qdrant filter-field payload indexes (C9 follow-up -- project-mine
skip-check performance).

`file_already_mined`, its in-lock recheck, and stale-drawer purges all filter
on ``metadata.source_file``. On an unindexed payload field qdrant full-scans
the collection for every such query (~5-9s per file at CVP scale, 458k
points). QdrantCollection now ensures a keyword payload index per
_FILTER_INDEX_FIELDS with these guarantees, each covered here:

  1. Once-per-collection creation, decided by SERVER state: an open checks
     the collection's index list and creates only what is missing. In
     steady state (index present) zero creation calls are ever issued --
     any process, any host.
  2. New collections create the filter indexes at birth (no listing needed).
  3. Any failure (listing or creation) degrades to today's unindexed-scan
     behavior with a warning -- never a failed mine.
"""

import sys
import types
from unittest import mock

import pytest

# ── Stub heavy deps so we can import mempalace modules in isolation ─────────
# Same pattern as tests/test_qdrant_bulk_metadata_scroll.py (see that file's
# documented rationale: autouse fixture, monkeypatch.setitem teardown).
_STUB_MODULE_NAMES = [
    "mempalace.knowledge_graph",
    "mempalace.searcher",
    "mempalace.palace_graph",
    "mempalace.config",
]


def _build_stub(name: str) -> types.ModuleType:
    m = types.ModuleType(name)
    m.KnowledgeGraph = lambda: types.SimpleNamespace()  # type: ignore[attr-defined]
    m.search_memories = lambda *a, **kw: []  # type: ignore[attr-defined]
    m.traverse = lambda *a, **kw: {}  # type: ignore[attr-defined]
    m.find_tunnels = lambda *a, **kw: {}  # type: ignore[attr-defined]
    m.graph_stats = lambda *a, **kw: {}  # type: ignore[attr-defined]
    m.MempalaceConfig = lambda: types.SimpleNamespace(  # type: ignore[attr-defined]
        palace_path="~/.mempalace/palace", collection_name="mempalace"
    )
    return m


@pytest.fixture(autouse=True)
def _stub_heavy_deps(monkeypatch):
    for name in _STUB_MODULE_NAMES:
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, _build_stub(name))
    yield


import numpy  # noqa: E402,F401

from mempalace.backends import qdrant as qdrant_mod  # noqa: E402
from mempalace.backends.base import PalaceRef  # noqa: E402
from mempalace.backends.qdrant import (  # noqa: E402
    QdrantCollection,
    _QdrantConfig,
    _QdrantRESTClient,
)

SOURCE_INDEX_FIELD = f"{qdrant_mod._PAYLOAD_METADATA}.source_file"
WING_INDEX_FIELD = f"{qdrant_mod._PAYLOAD_METADATA}.wing"
ROOM_INDEX_FIELD = f"{qdrant_mod._PAYLOAD_METADATA}.room"
FILED_AT_INDEX_FIELD = f"{qdrant_mod._PAYLOAD_METADATA}.filed_at"
ALL_INDEX_FIELDS = [field for field, _ in qdrant_mod._FILTER_INDEX_FIELDS]
INDEX_SCHEMAS = dict(qdrant_mod._FILTER_INDEX_FIELDS)


def _make_qdrant_collection(scroll_pages, marker_exists=True):
    """QdrantCollection with a mocked REST client (same shape as
    test_qdrant_bulk_metadata_scroll._make_qdrant_collection). scroll_pages:
    list[tuple[list[dict_point], next_offset]] served in order."""
    config = _QdrantConfig(url="http://localhost:6333")
    client = mock.MagicMock()
    client.scroll_points.side_effect = lambda collection, **kwargs: (
        scroll_pages.pop(0) if scroll_pages else ([], None)
    )
    client.collection_exists.return_value = True
    client.list_payload_indexes.return_value = [SOURCE_INDEX_FIELD]

    backend = mock.MagicMock()
    backend._closed = False
    backend._marker_exists.return_value = marker_exists

    palace = PalaceRef(id="/tmp/fake-palace", local_path="/tmp/fake-palace")
    col = QdrantCollection(
        backend=backend,
        client=client,
        config=config,
        palace=palace,
        collection_name="mempalace",
        remote_collection="mempalace_abc123_mempalace",
    )
    return col, client


def _fake_point(doc_id: str) -> dict:
    return {
        "id": f"point-{doc_id}",
        "payload": {
            qdrant_mod._PAYLOAD_ID: doc_id,
            qdrant_mod._PAYLOAD_DOCUMENT: f"content for {doc_id}",
            qdrant_mod._PAYLOAD_METADATA: {"source_file": f"/t/{doc_id}.jsonl"},
        },
        "vector": None,
    }


def _index_creates(client) -> list[tuple]:
    return [call.args for call in client.create_payload_index.call_args_list]


class TestFilterIndexOncePerCollection:
    def test_missing_index_created_exactly_once(self):
        """Index absent server-side -> created on first open, and a second
        operation on the same object issues NO further creation calls."""
        page = ([_fake_point("d0")], None)
        col, client = _make_qdrant_collection([page])
        client.list_payload_indexes.return_value = []

        col.get_all_metadata()
        col.get_all_metadata()

        creates = [c for c in _index_creates(client) if c[1] == SOURCE_INDEX_FIELD]
        assert creates == [(col._remote_collection, SOURCE_INDEX_FIELD, "keyword")]

    def test_present_index_issues_zero_creation_calls(self):
        """Steady state (every later open, any host): the listing already
        shows every ensured index, so ZERO create calls are ever issued."""
        page = ([_fake_point("d0")], None)
        col, client = _make_qdrant_collection([page])
        client.list_payload_indexes.return_value = ["document", *ALL_INDEX_FIELDS]

        col.get_all_metadata()
        col.get_all_metadata()

        client.create_payload_index.assert_not_called()

    def test_wing_room_indexes_adopted_alongside_source_file(self):
        """Adoption covers every _FILTER_INDEX_FIELDS entry (source_file,
        wing, room as keyword, filed_at as datetime): absent server-side, all created on the
        first open, none re-created after."""
        page = ([_fake_point("d0")], None)
        col, client = _make_qdrant_collection([page])
        client.list_payload_indexes.return_value = []

        col.get_all_metadata()

        assert _index_creates(client) == [
            (col._remote_collection, field, INDEX_SCHEMAS[field]) for field in ALL_INDEX_FIELDS
        ]


class TestFilterIndexFailureDegradation:
    def test_listing_failure_degrades_to_unindexed_with_warning(self, caplog):
        page = ([_fake_point("d0")], None)
        col, client = _make_qdrant_collection([page])
        client.list_payload_indexes.side_effect = RuntimeError("server hiccup")

        result = col.get_all_metadata()

        assert [m["source_file"] for m in result] == ["/t/d0.jsonl"]
        client.create_payload_index.assert_not_called()
        assert "could not list payload indexes" in caplog.text

    def test_creation_failure_degrades_to_unindexed_with_warning(self, caplog):
        page = ([_fake_point("d0")], None)
        col, client = _make_qdrant_collection([page])
        client.list_payload_indexes.return_value = []
        client.create_payload_index.side_effect = RuntimeError("read-only user")

        result = col.get_all_metadata()

        assert [m["source_file"] for m in result] == ["/t/d0.jsonl"]
        assert "could not ensure payload index" in caplog.text

    def test_absent_remote_collection_skips_index_calls(self):
        """No remote collection (and no marker -> genuinely empty state, not
        the corrupted marker that raises CollectionNotInitializedError) ->
        nothing to index; ensure must not call list or create (the create
        path handles new collections at birth)."""
        col, client = _make_qdrant_collection([], marker_exists=False)
        client.collection_exists.return_value = False

        assert col.get_all_metadata() == []
        client.list_payload_indexes.assert_not_called()
        client.create_payload_index.assert_not_called()


class TestNewCollectionIndexesAtBirth:
    def test_create_branch_builds_document_and_filter_indexes(self):
        """A brand-new collection gets the document text index AND the filter
        indexes directly -- absent by construction, no listing needed."""
        col, client = _make_qdrant_collection([])
        client.collection_exists.return_value = False

        col._ensure_remote_collection(dimension=4)

        created = _index_creates(client)
        assert (col._remote_collection, "document", "text") in created
        for field in ALL_INDEX_FIELDS:
            assert (col._remote_collection, field, INDEX_SCHEMAS[field]) in created


class TestRealCollectionInfoEnvelope:
    """Regression tests for the listing source itself, driving the REAL
    _QdrantRESTClient.list_payload_indexes with a captured live response
    (CVP drawers, qdrant 1.18.3). The first implementation read a
    nonexistent /indexes endpoint; MagicMock clients kept CI green while
    the feature was dead in production. A captured-envelope test means an
    endpoint/envelope assumption can no longer pass CI while wrong."""

    def test_parses_captured_collection_info_payload_schema(self, monkeypatch):
        captured = {
            "result": {
                "status": "yellow",
                "points_count": 457970,
                "payload_schema": {
                    "document": {"data_type": "text", "points": 457968},
                    "metadata.source_file": {
                        "data_type": "keyword",
                        "points": 457970,
                    },
                },
            },
            "status": "ok",
            "time": 0.018,
        }
        client = _QdrantRESTClient(_QdrantConfig(url="http://localhost:6333"))
        monkeypatch.setattr(client, "request", lambda method, path, query=None, body=None: captured)

        assert sorted(client.list_payload_indexes("mempalace_cvp")) == [
            "document",
            "metadata.source_file",
        ]

    def test_tolerates_bare_envelope_without_result_wrapper(self, monkeypatch):
        client = _QdrantRESTClient(_QdrantConfig(url="http://localhost:6333"))
        monkeypatch.setattr(
            client,
            "request",
            lambda method, path, query=None, body=None: {
                "payload_schema": {"metadata.source_file": {"data_type": "keyword"}}
            },
        )

        assert client.list_payload_indexes("mempalace_cvp") == ["metadata.source_file"]

    def test_absent_payload_schema_returns_empty(self, monkeypatch):
        client = _QdrantRESTClient(_QdrantConfig(url="http://localhost:6333"))
        monkeypatch.setattr(
            client, "request", lambda method, path, query=None, body=None: {"result": {}}
        )

        assert client.list_payload_indexes("mempalace_cvp") == []


class TestCreatePayloadIndexRequestShape:
    """Regression tests for index-adoption request shape (2026-09-01
    incident). The first-adoption PUT carried ``wait=true``, blocking until
    the server-side build completed; on the 458k-point CVP drawers
    collection that outran the 10s default client timeout, so every
    first-adoption open failed client-side while the server kept building.
    Adoption must be non-blocking (``wait=false``): the PUT returns once
    accepted. Creation on a brand-new collection keeps the blocking default
    (``wait=true``), so only the adoption path opts out. Driving the REAL _QdrantRESTClient.request (same
    captured-response pattern as TestRealCollectionInfoEnvelope) so a
    query-parameter regression can't pass CI while wrong."""

    @staticmethod
    def _client_capturing_request(monkeypatch):
        client = _QdrantRESTClient(_QdrantConfig(url="http://localhost:6333"))
        calls: list[dict] = []

        def fake_request(method, path, query=None, body=None):
            calls.append({"method": method, "path": path, "query": query, "body": body})
            # Live response shape for PUT /index with wait=false against
            # qdrant 1.18.3: acknowledged (accepted), not completed.
            return {
                "result": {"operation_id": 1827, "status": "acknowledged"},
                "status": "ok",
                "time": 0.004,
            }

        monkeypatch.setattr(client, "request", fake_request)
        return client, calls

    def test_create_request_defaults_to_wait_true(self, monkeypatch):
        """Without ``wait`` the PUT blocks (``wait=true``), as upstream's
        creation-time indexes expect; endpoint is /collections/{name}/index
        and the body names field + schema."""
        client, calls = self._client_capturing_request(monkeypatch)

        client.create_payload_index("mempalace_cvp", "metadata.source_file", "keyword")

        assert calls == [
            {
                "method": "PUT",
                "path": "/collections/mempalace_cvp/index",
                "query": {"wait": "true"},
                "body": {
                    "field_name": "metadata.source_file",
                    "field_schema": "keyword",
                },
            }
        ]

    def test_create_request_carries_wait_false_when_asked(self, monkeypatch):
        """``wait=False`` (the adoption path) makes the PUT non-blocking."""
        client, calls = self._client_capturing_request(monkeypatch)

        client.create_payload_index("mempalace_cvp", "metadata.source_file", "keyword", wait=False)

        assert calls == [
            {
                "method": "PUT",
                "path": "/collections/mempalace_cvp/index",
                "query": {"wait": "false"},
                "body": {
                    "field_name": "metadata.source_file",
                    "field_schema": "keyword",
                },
            }
        ]

    @staticmethod
    def _client_raising_http_error(monkeypatch, status: int):
        client = _QdrantRESTClient(_QdrantConfig(url="http://localhost:6333"))

        def raise_http_error(method, path, query=None, body=None):
            raise qdrant_mod._QdrantHTTPError(status, "already exists")

        monkeypatch.setattr(client, "request", raise_http_error)
        return client

    @pytest.mark.parametrize("status", [400, 409])
    def test_already_indexed_race_skips_cleanly(self, monkeypatch, status):
        """400/409 from the PUT (already-indexed race) must skip (debug-log +
        return), never raise -- the ensure path treats adoption as best-effort."""
        client = self._client_raising_http_error(monkeypatch, status)

        assert (
            client.create_payload_index("mempalace_cvp", "metadata.source_file", "keyword") is None
        )

    def test_other_http_errors_propagate(self, monkeypatch):
        """Only 400/409 are skipped; unexpected HTTP errors still surface."""
        client = self._client_raising_http_error(monkeypatch, 500)

        with pytest.raises(qdrant_mod._QdrantHTTPError) as excinfo:
            client.create_payload_index("mempalace_cvp", "metadata.source_file", "keyword")
        assert excinfo.value.status == 500


class TestAdoptionVsCreationWait:
    def test_adoption_passes_wait_false_creation_blocks(self):
        """Adoption on a pre-existing collection never blocks; creation of a
        new collection keeps upstream's blocking calls, each filter index
        created exactly once."""
        page = ([_fake_point("d0")], None)
        col, client = _make_qdrant_collection([page])
        client.list_payload_indexes.return_value = []

        col.get_all_metadata()

        adoption_calls = client.create_payload_index.call_args_list
        assert len(adoption_calls) == len(ALL_INDEX_FIELDS)
        assert all(call.kwargs == {"wait": False} for call in adoption_calls)

        col, client = _make_qdrant_collection([])
        client.collection_exists.return_value = False

        col._ensure_remote_collection(dimension=4)

        creation_calls = client.create_payload_index.call_args_list
        assert all("wait" not in call.kwargs for call in creation_calls)
        filter_creates = [call.args[1] for call in creation_calls if call.args[2] != "text"]
        assert sorted(filter_creates) == sorted(ALL_INDEX_FIELDS)


class TestFilterIndexFields:
    def test_filter_index_fields_follow_keyword_payload_fields(self):
        """The adopted indexes are exactly the ones a new collection gets."""
        assert qdrant_mod._FILTER_INDEX_FIELDS == (
            *(
                (f"{qdrant_mod._PAYLOAD_METADATA}.{field}", "keyword")
                for field in qdrant_mod._KEYWORD_PAYLOAD_FIELDS
            ),
            (FILED_AT_INDEX_FIELD, "datetime"),
        )
