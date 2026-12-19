import hashlib
import shutil
import stat
from collections import Counter
from pathlib import Path

import pytest

from agentdj.importer import _summary, import_dir
from agentdj.learners.bandit import BanditLearner
from agentdj.store import Store
from agentdj.summary import fmt_summary, summarize

FIXTURE = Path(__file__).parent / "fixtures" / "proto"


def snapshot(d: Path) -> dict:
    return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in sorted(d.iterdir())}


@pytest.fixture
def src(tmp_path):
    """A read-only copy of the fixture: the importer must not need to write there."""
    d = tmp_path / "data"
    shutil.copytree(FIXTURE, d)
    for p in d.iterdir():
        p.chmod(stat.S_IRUSR)
    d.chmod(stat.S_IRUSR | stat.S_IXUSR)
    yield d
    d.chmod(stat.S_IRWXU)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "dj.db", aggregated_days=1, log=lambda m: None)
    yield s
    s.close()


def test_import(src, store):
    before = snapshot(src)
    out = import_dir(store, src, log=lambda m: None)
    assert snapshot(src) == before
    assert {k: out[k] for k in ("plays", "feedback", "features", "buckets", "wakes", "events", "typed", "calib")} == {
        "plays": 2,
        "feedback": 2,
        "features": 2,
        "buckets": 6,
        "wakes": 3,
        "events": 4,
        "typed": 2,
        "calib": 2,
    }
    assert out["dropped_fields"] == {"weird_debug": 1, "typed (value)": 1, "typed_mood (value)": 1}
    # only fields the imported buckets hold are claimed, and not as running: a sensor may take them
    held = {"bksp", "bs", "clicks", "face", "hr", "hr_skip", "iki_cv", "iki_ms", "keys", "mouse_px", "mouse_s"}
    held |= {"neck", "pauses", "phone_app", "phone_on", "smile", "switches", "titles", "typed", "typed_mood", "win"}
    assert set(store.fields()) <= held and "hr" in store.fields()
    store.declare("watch", {"hr": "raw"})
    assert store.fields()["hr"][0] == "watch"

    per_play = {r["play_id"]: r["n"] for r in store.q("SELECT play_id, COUNT(*) AS n FROM buckets GROUP BY play_id")}
    assert per_play == {None: 2, 1: 3, 2: 1}
    assert "hunter2" not in store.last_bucket()["data"].values()
    first = store.bucket(1)["data"]
    assert first["bs"] == {"jawOpen": 0.01} and first["hr_skip"] == {"moving": 2} and first["typed"] == "chat"
    assert "weird_debug" not in first

    assert store.wakes_after(0) == []  # history is never delivered again
    assert store.feedback_for(1) == ["like"] and store.feedback_for(2) == ["said: too shouty"]
    assert store.features("WMp9pKlguyo")["bpm"] == 100.0  # newest line wins
    assert store.features("XlppZKMYNys") == {"error": "ValueError: no audio"}
    assert [e["kind"] for e in store.events()] == ["loaded", "cmd", "mark", "handoff"]
    assert len(store.typed_between(0, 2e9)) == 2 and store.calib("gaze", 10)[1]["x"] == 6192
    assert out["blocked"] == 2 and store.blocked() == {"la dispute": "La Dispute", "nf": "NF"}

    plays = store.plays()
    assert [p["ended"] for p in plays] == ["natural", "user_skip"]
    line = fmt_summary(plays[1])
    assert line.startswith("Such Small Hands — La Dispute [agent pick tag=familiar-vocal-posthardcore] heard 0:30/1:36")
    assert "ended=user_skip feedback=said: too shouty" in line
    rewards = [r for _, r, _ in BanditLearner().scored(plays, store.all_features())]
    assert rewards[1] == -1.5  # an early user skip

    s = summarize(store, store.play(1), 1797332022.0, "natural")
    assert s["kpm"] == 24.0 and s["win"] == {"so.stencil.tern": 1.0} and s["titles"] == ["so.stencil.tern: WEBCAM"]

    with pytest.raises(ValueError, match="already imported"):
        import_dir(store, src, log=lambda m: None)


def test_imported_room_transcript_lines_expire_like_live_sensor_text(src, store):
    import_dir(store, src, log=lambda m: None)
    rows = {r["kind"]: dict(r) for r in store.q("SELECT kind, text, extra FROM wakes")}
    assert rows["track"]["text"] == "now: Our Demons (feat. Aja Volkman) — The Glitch Mob (5:16). Queue the next one."
    assert rows["track"]["extra"].startswith(" || room (transcript runs 3 min behind)")
    assert rows["overheard"]["text"] == "music talk in the room transcript (runs minutes behind; may be lyrics)"
    assert "that song again" in rows["overheard"]["extra"]
    store.prune(now=1797332400.0 + 7 * 3600)
    assert not any("Voice 12" in (r["text"] + (r["extra"] or "")) for r in store.q("SELECT text, extra FROM wakes"))


def test_import_then_prune_keeps_play_summaries(src, store):
    import_dir(store, src, log=lambda m: None)
    store.prune(now=2e9)
    assert set(store.bucket(1)["data"]) >= {"keys", "win", "face", "smile"}
    assert not {"titles", "bs", "hr_skip"} & set(store.bucket(1)["data"])
    assert store.plays()[0]["titles"] == ["so.stencil.tern: WEBCAM"]


def test_import_needs_a_prototype_dir(tmp_path, store):
    with pytest.raises(ValueError, match=r"no tracks\.jsonl"):
        import_dir(store, tmp_path, log=lambda m: None)


def test_import_never_replaces_a_better_analysis(src, store):
    store.put_features("XlppZKMYNys", {"bpm": 90.0}, analyzer="essentia", t=1797332000.0)  # older, but a success
    store.put_features("WMp9pKlguyo", None, error="analyzer exited 1", analyzer="essentia", t=1797339999.0)
    import_dir(store, src, log=lambda m: None)
    assert store.features("XlppZKMYNys") == {"bpm": 90.0}  # the imported failure is not taken
    assert store.features("WMp9pKlguyo")["bpm"] == 100.0  # the imported success replaces a failure


def test_imported_summaries_keep_derived_values_only():
    dropped: Counter[str] = Counter()
    leaky = {"minutes": 1, "words": 4, "topic": ["my password is hunter2"], "concepts": {}, "labels": {}}
    row = {"title": "T", "debug_dump": "raw text", "typing": leaky, "typed": {"chat": 1.0}}
    assert _summary(row, dropped) == {"title": "T", "typed": {"chat": 1.0}}
    assert dropped == {"summary.debug_dump": 1, "summary.typing": 1}
