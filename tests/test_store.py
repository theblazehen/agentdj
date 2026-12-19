import json

import pytest

from agentdj.store import Store
from agentdj.summary import fmt_summary, summarize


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


def test_field_names_are_identifiers(store):
    with pytest.raises(ValueError, match="field name"):
        store.declare("a", {'x"y': "aggregated"})
    assert store.retention('x"y') is None


def test_prune_removes_any_number_of_aggregated_fields(store):
    names = [f"f{i}" for i in range(1000)]
    store.declare("many", {**dict.fromkeys(names, "aggregated"), "keep": "raw"})
    old = store.add_bucket(1.0, 10, None, True, {"many": {**dict.fromkeys(names, 1), "keep": 2}})
    assert store.prune(now=10 * 86400) == 1
    assert store.bucket(old)["data"] == {"keep": 2} and store.bucket(old)["pruned"] == 1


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
    refused = [
        {"stats": {"sample": "secret words"}},
        {"stats": {"chars": "secret words"}},
        {"topic": ["secret words typed"]},
        {"topic": ["secret\nwords"]},
        {"label": "my password is hunter2"},
        {"concepts": {"music": "my password is hunter2"}},
        {"concepts": {"my password is hunter2": 0.1}},
        {"scores": {"chat": "secret"}},
        {"emb": ["secret"]},
    ]
    for extra in refused:
        with pytest.raises(ValueError):
            store.add_typed({"t": 1, "words": 5, **extra})
    assert store.q("SELECT COUNT(*) AS n FROM typed")[0]["n"] == 0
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
    assert not store.clear_pick({"videoId": "y", "title": "u", "artist": "b"})  # a newer pick stays
    assert store.clear_pick(store.pick()) and store.pick() is None


def test_features_cache(store):
    store.put_features("v1", {"bpm": 120}, analyzer="essentia")
    store.put_features("v2", None, error="boom")
    assert store.features("v1") == {"bpm": 120}
    assert store.features("v2") == {"error": "boom"}
    assert store.features("v3") is None
    assert list(store.all_features()) == ["v1"]
    assert json.loads(store.q("SELECT data FROM features WHERE video_id='v1'")[0]["data"]) == {"bpm": 120}


def test_a_sensor_writes_only_the_fields_it_declares_now(tmp_path):
    s = Store(tmp_path / "r.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"x": "raw", "y": "raw"})
    s.close()
    s = Store(tmp_path / "r.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"y": "raw"})
    assert s.bucket(s.add_bucket(1.0, 10, None, True, {"a": {"x": 1, "y": 2}}))["data"] == {"y": 2}
    s.close()


def test_retention_only_tightens(tmp_path):
    s = Store(tmp_path / "r.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"x": "aggregated"})
    old = s.add_bucket(1.0, 10, None, True, {"a": {"x": 1}})
    s.close()
    s = Store(tmp_path / "r.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"x": "discarded"})
    assert s.bucket(s.add_bucket(2.0, 10, None, True, {"a": {"x": 2}}))["data"] == {}
    s.prune(now=10 * 86400)
    assert s.bucket(old)["data"] == {}  # written as aggregated: still pruned
    s.declare("a", {"x": "raw"})
    assert s.retention("x") == "discarded"
    s.close()


def test_sensor_text_in_wakes_is_delivered_then_removed(tmp_path):
    s = Store(tmp_path / "w.db", sensor_text_h=1)
    s.add_wake(1000.0, "overheard", "music talk", True, extra=': A: "skip this"')
    assert s.wakes_after(0)[0]["text"] == 'music talk: A: "skip this"'
    s.prune(now=1000 + 3601)
    assert s.wakes_after(0)[0]["text"] == "music talk"
    s.close()


def test_summary_skips_null_dict_fields(store):
    store.declare("face", {"emotion": "raw", "face": "raw", "win": "raw"})
    pid = store.start_play(key="T — A", title="T", artist="A", length=100, start=0.0)
    store.add_bucket(10.0, 10, pid, True, {"face": {"emotion": None, "face": 1.0, "win": None}})
    s = summarize(store, store.play(pid), 20.0, "natural")
    assert s["emotion"] is None and s["win"] == {}
    store.add_bucket(20.0, 10, pid, True, {"face": {"emotion": {"happy": 0.5}, "win": {"term": 10}}})
    s = summarize(store, store.play(pid), 30.0, "natural")
    assert s["emotion"] == {"happy": 0.5} and s["win"] == {"term": 1.0}
    assert fmt_summary({**s, "valence": 0.1}).count("(happy 0.5)") == 1


def test_plugin_fields_get_a_per_play_aggregate_that_outlives_pruning(store):
    store.declare("box", {"load1": "aggregated", "state": "aggregated", "apps": "aggregated", "tags": "raw"})
    pid = store.start_play(key="T — A", title="T", artist="A", length=100, start=0.0)
    store.add_bucket(10.0, 10, pid, True, {"box": {"load1": 1.0, "state": "busy", "apps": {"a": 1.0}, "tags": ["x"]}})
    store.add_bucket(20.0, 10, pid, True, {"box": {"load1": 2, "state": "busy", "apps": {"a": 0.5, "b": 0.5}}})
    store.add_bucket(30.0, 10, pid, True, {"box": {"load1": 3.0, "state": "idle", "tags": ["x", "y"]}})
    s = summarize(store, store.play(pid), 40.0, "natural")
    assert s["sensors"] == {
        "box": {"apps": {"a": 0.75, "b": 0.25}, "load1": 2.0, "state": "busy", "tags": {"x": 1.0, "y": 0.5}}
    }
    store.update_play(pid, end=40.0, ended="natural", summary=s)
    store.prune(now=10 * 86400)
    assert store.bucket(1)["data"] == {"tags": ["x"]}  # aggregated fields gone from the bucket
    (kept,) = store.plays()
    assert kept["sensors"]["box"]["load1"] == 2.0
    assert "| box: apps {a 0.75, b 0.25} load1 2.0 state busy tags {x 1.0, y 0.5}" in fmt_summary(kept)


def test_wrongly_typed_builtin_fields_cannot_break_a_summary(store):
    store.declare("x", {"tempo": "raw", "hr": "raw", "smile": "raw", "phone_app": "raw"})
    pid = store.start_play(key="T — A", title="T", artist="A", length=100, start=0.0)
    store.add_bucket(10.0, 10, pid, True, {"x": {"tempo": "fast", "hr": [1], "smile": "wide", "phone_app": 3}})
    store.add_bucket(20.0, 10, pid, True, {"x": {"tempo": 120, "smile": 0.5}})
    s = summarize(store, store.play(pid), 30.0, "natural")
    assert (s["tempo"], s["hr"], s["smile"], s["phone_apps"]) == (120, None, 0.5, [])


def test_keys_without_backspace_still_summarize(store):
    store.declare("x", {"keys": "raw", "clicks": "raw"})
    pid = store.start_play(key="T — A", title="T", artist="A", length=100, start=0.0)
    store.add_bucket(10.0, 60, pid, True, {"x": {"keys": 120, "clicks": 3}})
    s = summarize(store, store.play(pid), 70.0, "natural")
    assert (s["kpm"], s["bksp_frac"]) == (120, None)


def test_tightened_retention_reaches_buckets_pruned_before(tmp_path):
    s = Store(tmp_path / "t.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"x": "raw", "y": "aggregated"})
    old = s.add_bucket(1.0, 10, None, True, {"a": {"x": 1, "y": 2}})
    s.prune(now=10 * 86400)
    assert s.bucket(old)["data"] == {"x": 1}
    s.close()
    s = Store(tmp_path / "t.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"x": "aggregated", "y": "aggregated"})
    s.prune(now=10 * 86400)
    assert s.bucket(old)["data"] == {}
    s.close()


def test_a_refused_declaration_changes_nothing(tmp_path):
    s = Store(tmp_path / "r.db", aggregated_days=1, log=lambda m: None)
    s.declare("a", {"x": "raw"})
    s.declare("b", {"y": "raw"})
    old = s.add_bucket(1.0, 10, None, True, {"a": {"x": 1}})
    with pytest.raises(ValueError, match="already declared by b"):
        s.declare("a", {"x": "discarded", "y": "raw"})  # tightens x, then collides on y
    s.prune(now=10 * 86400)
    assert s.retention("x") == "raw" and s.bucket(old)["data"] == {"x": 1}
    s.close()
    s = Store(tmp_path / "r.db", aggregated_days=1, log=lambda m: None)
    assert s.retention("x") == "raw"
    s.close()


def test_buckets_of_a_play_are_pruned_only_once_its_summary_is_frozen(store):
    store.declare("a", {"x": "aggregated"})
    pid = store.start_play(key="k", title="t", artist="a", start=1.0)  # open: e.g. the daemon stopped during it
    b = store.add_bucket(1.0, 10, pid, True, {"a": {"x": 1}})
    assert store.prune(now=10 * 86400) == 0
    assert store.bucket(b)["data"] == {"x": 1}
    store.update_play(pid, end=20.0, ended="natural", summary={"title": "t"})
    assert store.prune(now=10 * 86400) == 1
    assert store.bucket(b)["data"] == {}


def test_a_field_moves_to_a_new_sensor_only_while_its_owner_is_not_running(tmp_path):
    s = Store(tmp_path / "o.db", log=lambda m: None)
    s.declare("heartrate", {"hr": "aggregated"}, running=False)  # what the importer does
    s.declare("watch", {"hr": "raw"})  # an exec sensor reporting hr
    assert s.fields()["hr"] == ("watch", "aggregated")  # retention only tightens
    bid = s.add_bucket(1.0, 10, None, True, {"watch": {"hr": 60}, "heartrate": {"hr": 61}})
    assert s.bucket(bid)["data"] == {"hr": 60}
    with pytest.raises(ValueError, match="already declared by watch"):
        s.declare("heartrate", {"hr": "raw"})  # watch runs
    s.close()
    s = Store(tmp_path / "o.db", log=lambda m: None)  # next run: renamed in the config
    s.declare("pulse", {"hr": "raw"})
    assert s.fields()["hr"][0] == "pulse"
    s.close()


def test_calibration_samples_hold_numbers_only_and_are_capped(store, monkeypatch):
    import agentdj.store as store_mod

    with pytest.raises(ValueError):
        store.add_calib("gaze", 1.0, {"f": [0.1, 0.2], "note": "typed text"})
    with pytest.raises(ValueError):
        store.add_calib("gaze", 1.0, {"f": ["a"]})
    monkeypatch.setattr(store_mod, "CALIB_KEEP", 3)
    for i in range(5):
        store.add_calib("gaze", float(i), {"f": [0.1, 0.2], "x": i, "y": 2})
    store.add_calib("other", 9.0, {"x": 1})
    assert [r["x"] for r in store.calib("gaze", 10)] == [2, 3, 4]
    assert store.calib("other", 10) == [{"t": 9.0, "x": 1}]
