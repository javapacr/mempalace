"""Newest-first reads on Qdrant, ordered by its ``filed_at`` datetime index."""

from datetime import datetime, timezone
from unittest import mock

from mempalace.backends import qdrant as qdrant_mod
from mempalace.backends.base import PalaceRef

FILED_AT = "metadata.filed_at"


def _instant(value):
    """A stored timestamp as Qdrant reads it: naive text is taken as UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class FakeQdrant:
    """The REST calls a newest-first read makes, over a list of rows."""

    def __init__(self, rows, *, indexed=True):
        self.rows = rows
        self.indexed = indexed
        self.full_scans = 0

    def _matching(self, qdrant_filter):
        def holds(meta, doc_id, clause):
            if "must" in clause:
                return all(holds(meta, doc_id, child) for child in clause["must"])
            if "has_id" in clause:
                return qdrant_mod._point_id(doc_id) in clause["has_id"]
            if "range" in clause:
                if "filed_at" not in meta:
                    return False
                at, bound = _instant(meta["filed_at"]), clause["range"]
                if "lte" in bound and at > _instant(bound["lte"]):
                    return False
                return at >= _instant(bound["gte"])
            return meta.get(clause["key"].split(".", 1)[1]) == clause["match"]["value"]

        return [
            (doc_id, meta)
            for doc_id, meta in self.rows
            if not qdrant_filter or holds(meta, doc_id, qdrant_filter)
        ]

    def _point(self, doc_id, meta):
        payload = {"mempalace_id": doc_id, "document": f"text of {doc_id}", "metadata": meta}
        return {"id": doc_id, "payload": payload}

    def collection_exists(self, _collection):
        return True

    def list_payload_indexes(self, _collection):
        return [field for field, _ in qdrant_mod._FILTER_INDEX_FIELDS]

    def ordered_points(self, _collection, *, key, limit, qdrant_filter=None):
        assert key == FILED_AT
        if not self.indexed:
            raise qdrant_mod._QdrantHTTPError(400, "no range index for order_by key")
        dated = [row for row in self._matching(qdrant_filter) if "filed_at" in row[1]]
        dated.sort(key=lambda row: _instant(row[1]["filed_at"]), reverse=True)
        return [self._point(*row) for row in dated[:limit]]

    def count_filtered(self, _collection, qdrant_filter=None):
        return len(self._matching(qdrant_filter))

    def scroll_points(self, _collection, *, qdrant_filter=None, **_kwargs):
        if not (qdrant_filter and "has_id" in str(qdrant_filter)):
            self.full_scans += 1
        return [self._point(*row) for row in self._matching(qdrant_filter)], None


def _collection(client):
    backend = mock.MagicMock()
    backend._closed = False
    return qdrant_mod.QdrantCollection(
        backend=backend,
        client=client,
        config=qdrant_mod._QdrantConfig(url="http://localhost:6333"),
        palace=PalaceRef(id="/tmp/p", local_path="/tmp/p"),
        collection_name="mempalace",
        remote_collection="mempalace_x_mempalace",
    )


def _rows(*stamps, wing="w"):
    return [
        (f"d{i}", {"wing": wing, **({"filed_at": stamp} if stamp else {})})
        for i, stamp in enumerate(stamps)
    ]


def test_newest_first_without_reading_the_whole_wing():
    client = FakeQdrant(_rows(*(f"2026-01-{day:02d}T10:00:00+00:00" for day in range(1, 21))))

    got = _collection(client).get_recent(limit=3, where={"wing": "w"})

    assert got.ids == ["d19", "d18", "d17"]
    assert got.documents[0] == "text of d19"
    assert client.full_scans == 0


def test_ties_at_the_cut_give_the_same_order_at_every_page_size():
    client = FakeQdrant(_rows(*["2026-01-01T10:00:00+00:00"] * 6))
    collection = _collection(client)

    short = collection.get_recent(limit=2, include=[]).ids
    long = collection.get_recent(limit=5, include=[]).ids

    assert long[:2] == short == ["d0", "d1"]


def test_naive_local_times_are_ordered_by_their_instant(monkeypatch):
    # Qdrant takes naive text as UTC; here it was written five hours ahead of it.
    def local_instant(value):
        naive = isinstance(value, str) and value.endswith("10:00:00")
        return (2, _instant(value + "+05:00" if naive else value), value)

    monkeypatch.setattr(qdrant_mod, "recency_key", local_instant)
    client = FakeQdrant(_rows("2026-01-02T10:00:00", "2026-01-02T08:00:00+00:00"))

    assert _collection(client).get_recent(limit=1, include=[]).ids == ["d1"]


def test_undated_rows_come_last():
    client = FakeQdrant(_rows(None, "2026-01-01T10:00:00+00:00", None))

    got = _collection(client).get_recent(limit=3, include=[])

    assert got.ids[0] == "d1"
    assert sorted(got.ids[1:]) == ["d0", "d2"]


def test_without_the_index_every_row_is_read():
    client = FakeQdrant(
        _rows("2026-01-01T10:00:00+00:00", "2026-01-03T10:00:00+00:00"), indexed=False
    )

    assert _collection(client).get_recent(limit=1, include=[]).ids == ["d1"]
    assert client.full_scans == 1


def test_count_matching_counts_in_qdrant():
    client = FakeQdrant(_rows("2026-01-01T10:00:00+00:00", None))

    assert _collection(client).count_matching({"wing": "w"}) == 2
    assert _collection(client).count_matching({"$or": [{"wing": "w"}, {"wing": "v"}]}) is None
