"""The CLI against an in-process daemon with a fake player, catalog and sensors."""

import sys
import time

from agentdj import cli
from agentdj.daemon import Daemon
from agentdj.learners.bandit import BanditLearner
from agentdj.store import Store
from tests.conftest import TRACKS, FakeCatalog, FakePlayer, FakeSensor, until


def run(d, capsys, *args):
    capsys.readouterr()
    code = cli.main(["--socket", d.cfg["daemon"]["socket"], *args])
    return code, capsys.readouterr().out


def test_queue_artist_guard_and_video_id(make_daemon, capsys):
    d = make_daemon()
    code, out = run(d, capsys, "queue", "voodoo")
    assert code == 1 and "not queued: pick 0's artist isn't in 'voodoo'" in out
    assert "0: Voodoo People — The Prodigy" in out and "1: Voodoo Child — Jimi Hendrix" in out
    assert d.store.pick() is None
    code, out = run(d, capsys, "queue", "voodoo prodigy", "--pick", "1")
    assert code == 1 and "pick 1's artist" in out
    code, out = run(d, capsys, "queue", "ddddddddd-4", "--tag", "probe", "--why", "long build")
    assert code == 0 and "queued next: Opus — Eric Prydz" in out
    assert d.store.pick()["tag"] == "probe"
    code, out = run(d, capsys, "queue", "voodoo prodigy")
    assert code == 0 and "queued next: Voodoo People — The Prodigy" in out  # replaces the earlier pick
    assert d.store.pick()["videoId"] == "aaaaaaaaaa1"


def test_play_loop_wakes_feedback_and_skip(make_daemon, capsys):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "wait", "--timeout", "0")  # sets the cli cursor: no history replay
    run(d, capsys, "queue", "voodoo prodigy", "--tag", "probe")
    until(lambda: player.state().title == "Voodoo People — The Prodigy")
    _code, out = run(d, capsys, "wait", "--timeout", "5")
    assert "WAKE track | now: Voodoo People — The Prodigy (3:20). Queue the next one." in out
    assert "music: not analysed" in out
    until(lambda: d.store.pick() is None)  # the pick is consumed once it starts

    run(d, capsys, "queue", "opus prydz")
    until(lambda: player.state().ahead == ("fake://ddddddddd-4",))
    run(d, capsys, "wait", "--timeout", "0")
    player.pos = 75
    run(d, capsys, "like")
    _, out = run(d, capsys, "wait", "--timeout", "5")
    assert "WAKE feedback | you: like on Voodoo People — The Prodigy at 1:15" in out

    run(d, capsys, "skip")
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    _, out = run(d, capsys, "wait", "--timeout", "5")
    assert "WAKE track | now: Opus — Eric Prydz (3:20)" in out
    assert "prev: Voodoo People — The Prodigy [agent pick tag=probe]" in out and "ended=user_skip feedback=like" in out
    (prev,) = d.store.plays()
    assert prev["ended"] == "user_skip" and prev["end_reliability"] == "exact" and prev["feedback"] == ["like"]

    _, out = run(d, capsys, "search", "voodoo")
    assert "Voodoo People — The Prodigy (4:05) aaaaaaaaaa1 (already played at " in out
    assert "Voodoo Child — Jimi Hendrix (5:00) bbbbbbbbbb2\n" in out
    _, out = run(d, capsys, "status")
    assert out.startswith("playing: Opus — Eric Prydz ?/3:20")
    assert "- Voodoo People — The Prodigy" in out
    _, out = run(d, capsys, "history")
    assert out.count("- ") == 1 and "ended=user_skip" in out


def test_agent_skip_and_natural_end(make_daemon, capsys):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "queue", "teardrop massive")
    until(lambda: player.state().ahead)
    run(d, capsys, "now")
    until(lambda: d.cur["key"] == "Teardrop — Massive Attack")
    run(d, capsys, "queue", "opus prydz")
    until(lambda: player.state().ahead)
    player.finish()
    until(lambda: d.cur["key"] == "Opus — Eric Prydz")
    ends = [(p["title"], p["ended"], p["end_reliability"]) for p in d.store.plays()]
    assert ends == [("Voodoo People", "agent_skip", "exact"), ("Teardrop", "natural", "exact")]


def test_stopped_and_load_failed_wakes(make_daemon, capsys):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    catalog.bad.add("ccccccccc_3")
    d = make_daemon(player=player, catalog=catalog)
    _, out = run(d, capsys, "status")
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    run(d, capsys, "wait", "--timeout", "0")
    run(d, capsys, "queue", "teardrop massive")
    _, out = run(d, capsys, "wait", "--timeout", "5")
    assert "WAKE load_failed | couldn't load Teardrop — Massive Attack: RuntimeError: Video unavailable." in out
    assert "Teardrop — Massive Attack" in d.failed
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "wait", "--timeout", "0")
    player.finish()
    _, out = run(d, capsys, "wait", "--timeout", "5")
    assert "WAKE stopped | playback stopped after Voodoo People — The Prodigy; nothing queued." in out


def test_fallback_plays_a_track_that_went_well(make_daemon, tmp_path, capsys):
    store = Store(tmp_path / "dj.db")
    old = time.time() - 3 * 86400
    store.start_play(
        video_id="ccccccccc_3", key="Teardrop — Massive Attack", title="Teardrop", artist="Massive Attack", start=old
    )
    store.update_play(
        1,
        end=old + 330,
        ended="natural",
        summary={
            "videoId": "ccccccccc_3",
            "title": "Teardrop",
            "artist": "Massive Attack",
            "length": 330,
            "start": old,
            "ended": "natural",
            "feedback": ["like"],
        },
    )
    store.close()
    player = FakePlayer()
    d = make_daemon(player=player)
    until(lambda: player.state().title == "Teardrop — Massive Attack")
    until(lambda: d.cur)
    assert d.cur["tag"] == "fallback" and not d.cur["queued"]
    run(d, capsys, "queue", "opus prydz")  # an agent pick replaces nothing here, it loads ahead
    until(lambda: player.state().ahead == ("fake://ddddddddd-4",))


def test_buckets_keep_only_declared_fields(make_daemon):
    cam = FakeSensor("cam", {"smile": "raw", "present": "discarded"}, {"smile": 0.2, "present": True, "frame": "x"})
    d = make_daemon(sensors=[cam])
    d.bucket(time.time())
    assert d.store.last_bucket()["data"] == {"smile": 0.2}


def test_presence_from_sensor_live_values_drives_away_and_back(make_daemon, capsys):
    cam = FakeSensor("cam", {})
    player = FakePlayer()
    d = make_daemon(sensors=[cam], player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    cam.live = {"camera_ok": True, "present": False, "absent_since": time.time() - 500}
    until(
        lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'away' AND text LIKE 'no face for 50_s; music is playing.'")
    )
    cam.live = {"camera_ok": True, "present": True, "absent_since": None}
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'back'"))


def test_resume_after_daemon_restart(make_daemon, tmp_path, short_dir, capsys):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    time.sleep(0.2)
    d.stop()
    heard = d.store.play(d.cur["id"])["heard"]
    d.store.close()
    store = Store(tmp_path / "dj.db")
    d2 = Daemon(
        d.cfg, store, player, FakeCatalog(TRACKS), [], learner=BanditLearner(), log=lambda m: None, echo=lambda m: None
    )
    d2.start(serve=False)
    try:
        until(lambda: d2.cur)
        time.sleep(0.1)
        assert d2.cur["id"] == 1 and d2.cur["heard"] >= heard
        assert store.q("SELECT COUNT(*) AS n FROM plays")[0]["n"] == 1
        assert store.q("SELECT COUNT(*) AS n FROM wakes WHERE kind = 'track'")[0]["n"] == 1  # none for the resume
    finally:
        d2.stop()
        store.close()


def test_controls_and_mark(make_daemon, capsys):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "pause")
    assert player.paused
    run(d, capsys, "vol", "-10")
    assert player.volume == 60
    code, out = run(d, capsys, "mark", "coffee")
    assert code == 0 and out == "marked: coffee\n"
    assert d.store.events("mark")[-1]["data"] == {"text": "coffee"}
    run(d, capsys, "say", "more bass please")
    assert d.store.q("SELECT text FROM feedback WHERE kind = 'say'")[0]["text"] == "more bass please"


def test_daemon_unreachable(short_dir, capsys):
    code = cli.main(["--socket", str(short_dir / "none.sock"), "status"])
    assert code == 1 and "daemon not reachable" in capsys.readouterr().err


def test_learner_commands(make_daemon, capsys):
    d = make_daemon()
    now = time.time()
    feats = {
        "aggressive": 0.8,
        "relaxed": 0.1,
        "voice": 0.2,
        "electronic": 0.9,
        "genres": [["Electronic---Big Beat", 0.6]],
    }
    d.store.put_features("aaaaaaaaaa1", feats)
    for i, (tag, ended, fb) in enumerate(
        [("a", "natural", ["like"]), ("a", "natural", []), ("b", "user_skip", []), ("b", "natural", ["dislike"])]
    ):
        pid = d.store.start_play(
            video_id="aaaaaaaaaa1", key="k", title="Voodoo People", artist="The Prodigy", start=now - 3600 + i * 300
        )
        d.store.update_play(
            pid,
            summary={
                "videoId": "aaaaaaaaaa1",
                "title": "Voodoo People",
                "artist": "The Prodigy",
                "start": now - 3600 + i * 300,
                "ended": ended,
                "feedback": fb,
                "tag": tag,
                "heard": 100,
                "heard_frac": 0.5,
                "face": 0.9,
            },
        )
    _, out = run(d, capsys, "lanes")
    assert "suggested: " in out and "driving" in out
    _, out = run(d, capsys, "reward", "-n", "2")
    assert len(out.splitlines()) == 2 and "driving" in out
    _, out = run(d, capsys, "ntest", "a", "b")
    assert out.startswith("reward: a n=2 vs b n=2") and "permutation p=" in out


class FakeAnalyzer:
    """Runs a real subprocess, like the essentia analyzer, that prints noise and then one JSON line."""

    name = "fake"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def available(self) -> bool:
        return True

    def argv(self, video_id, url):
        self.calls.append(video_id)
        code = "import json; print('[ INFO ] loading'); print(json.dumps({'bpm': 128.0, 'secs': 0.1}))"
        return [sys.executable, "-c", code]

    def describe(self, f):
        return "music: not analysed yet" if not f else f"music: {f.get('bpm')}bpm"


def test_analyze_runs_a_subprocess_and_caches(make_daemon, capsys):
    an = FakeAnalyzer()
    player = FakePlayer()
    d = make_daemon(player=player, analyzer=an)
    code, out = run(d, capsys, "analyze", "opus prydz")
    assert code == 0 and "0: Opus — Eric Prydz" in out and "music: 128.0bpm" in out
    assert d.store.features("ddddddddd-4") == {"bpm": 128.0}
    run(d, capsys, "analyze", "opus prydz")
    assert an.calls == ["ddddddddd-4"]  # cached by videoId
    run(d, capsys, "queue", "voodoo prodigy")  # loading a track analyses it in the background
    until(lambda: d.store.features("aaaaaaaaaa1"))
    assert an.calls == ["ddddddddd-4", "aaaaaaaaaa1"]
