import json

import pytest

from agentdj.store import Store


@pytest.fixture
def store(tmp_path):
    logs = []
    s = Store(tmp_path / "s.db", aggregated_days=1, log=logs.append)
    s.logs = logs
    yield s
    s.close()


def test_wal_mode(store):
    assert store.q("PRAGMA journal_mode")[0][0] == "wal"


def test_retention_is_enforced_per_field(store):
    store.declare("cam", {"smile": "raw", "bs": "aggregated", "present": "discarded"})
    bid = store.add_bucket(
        1000.0, 10, None, True, {"cam": {"smile": 0.1, "bs": {"jawOpen": 0.2}, "present": True, "frame_px": [1, 2, 3]}}
    )
    data = store.bucket(bid)["data"]
    assert data == {"smile": 0.1, "bs": {"jawOpen": 0.2}}  # discarded and undeclared fields never written
    assert any("frame_px" in m for m in store.logs)


def test_field_must_come_from_its_declaring_sensor(store):
    store.declare("a", {"x": "raw"})
    with pytest.raises(ValueError, match="already declared"):
        store.declare("b", {"x": "raw"})
    bid = store.add_bucket(1.0, 10, None, False, {"b": {"x": 5}})
    assert store.bucket(bid)["data"] == {}


def test_unknown_retention_rejected(store):
    with pytest.raises(ValueError):
        store.declare("a", {"x": "forever"})


def test_prune_drops_aggregated_fields_after_the_window_only(store):
    store.declare("w", {"win": "raw", "titles": "aggregated"})
    old = store.add_bucket(1000.0, 10, None, True, {"w": {"win": {"term": 10}, "titles": {"term: vim": 10}}})
    new = store.add_bucket(90000.0, 10, None, True, {"w": {"win": {"term": 10}, "titles": {"term: vim": 10}}})
    assert store.prune(now=1000.0 + 86400 + 1) == 1
    assert store.bucket(old)["data"] == {"win": {"term": 10}}
    assert store.bucket(new)["data"]["titles"] == {"term: vim": 10}
    assert store.prune(now=1000.0 + 86400 + 1) == 0  # already pruned


def test_retention_survives_reopen(tmp_path):
    s = Store(tmp_path / "r.db", aggregated_days=1)
    s.declare("w", {"titles": "aggregated"})
    s.add_bucket(1.0, 10, None, True, {"w": {"titles": {"a": 1}}})
    s.close()
    s2 = Store(tmp_path / "r.db", aggregated_days=1)
    assert s2.retention("titles") == "aggregated"
    s2.prune(now=10 * 86400)
    assert s2.last_bucket()["data"] == {}
    s2.close()


def test_typed_table_refuses_text(store):
    with pytest.raises(ValueError, match="non-derived"):
        store.add_typed({"t": 1, "words": 5, "text": "secret words typed here"})
    with pytest.raises(ValueError):
        store.add_typed({"t": 1, "words": 5, "stats": {"sample": "secret words"}})
    with pytest.raises(ValueError):
        store.add_typed({"t": 1, "words": 5, "topic": ["secret words typed"]})
    cols = {r["name"] for r in store.q("PRAGMA table_info(typed)")}
    assert "text" not in cols


def test_typed_roundtrip_keeps_embedding(store):
    store.add_typed(
        {
            "t": 100,
            "words": 6,
            "label": "chat",
            "topic": ["music"],
            "concepts": {"music": 0.2},
            "stats": {"questions": 1},
            "emb": [0.5, -0.25],
        }
    )
    (row,) = store.typed_between(0, 200)
    assert row["emb"] == [0.5, -0.25] and row["topic"] == ["music"] and row["stats"] == {"questions": 1}


def test_plays_and_summaries(store):
    pid = store.start_play(video_id="v" * 11, key="T — A", title="T", artist="A", length=100, start=10.0)
    assert store.open_play()["id"] == pid
    store.update_play(pid, end=110.0, ended="natural", summary={"title": "T", "artist": "A", "start": 10.0})
    assert store.open_play() is None
    assert store.plays() == [{"id": pid, "title": "T", "artist": "A", "start": 10.0}]
    assert store.played_since(0) == {"v" * 11: 10.0}
    assert store.q("SELECT title FROM tracks")[0]["title"] == "T"


def test_wake_cursors(store):
    a = store.add_wake(1, "track", "one", True)
    store.add_wake(2, "early", "quiet", False)
    c = store.add_wake(3, "stopped", "two", True)
    assert [w["id"] for w in store.wakes_after(0)] == [a, c]  # quiet wakes are kept but not delivered
    store.set_cursor("cli", a)
    assert store.cursor("cli") == a and store.cursor("other") is None


def test_loaded_keeps_last_30(store):
    for i in range(35):
        store.set_loaded(f"u{i}", {"key": f"k{i}"}, float(i))
    loaded = store.loaded()
    assert len(loaded) == 30 and "u0" not in loaded and loaded["u34"]["loaded_at"] == 34.0


def test_pick_slot(store):
    store.set_pick({"videoId": "x", "title": "t", "artist": "a"})
    assert store.pick()["title"] == "t"
    store.set_pick(None)
    assert store.pick() is None


def test_features_cache(store):
    store.put_features("v1", {"bpm": 120}, analyzer="essentia")
    store.put_features("v2", None, error="boom")
    assert store.features("v1") == {"bpm": 120}
    assert store.features("v2") == {"error": "boom"}
    assert store.features("v3") is None
    assert list(store.all_features()) == ["v1"]
    assert json.loads(store.q("SELECT data FROM features WHERE video_id='v1'")[0]["data"]) == {"bpm": 120}
