"""The CLI against an in-process daemon with a fake player, catalog and sensors."""

import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agentdj import cli
from agentdj import queue as queue_mod
from agentdj import summary as summ
from agentdj.api import ApiError, ApiServer
from agentdj.daemon import Daemon, _Cmd
from agentdj.learners.bandit import BanditLearner
from agentdj.players.mpv import MpvPlayer
from agentdj.plugins import Track
from agentdj.queue import Pick
from agentdj.store import Store
from tests.conftest import TRACKS, FakeCatalog, FakePlayer, FakeSensor, until
from tests.test_mpv import MovingMpv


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
    until(lambda: d.cur and d.cur["key"] == "Teardrop — Massive Attack")
    run(d, capsys, "queue", "opus prydz")
    until(lambda: player.state().ahead)
    player.finish()
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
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
    assert "ccccccccc_3" in d.failed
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


def wakes(d, kind):
    return [r["text"] for r in d.store.q("SELECT text FROM wakes WHERE kind = ? ORDER BY id", (kind,))]


def test_dislike_skip_wake_names_the_disliked_track(make_daemon, capsys):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "queue", "opus prydz")
    until(lambda: player.state().ahead)
    voodoo = d.cur["id"]
    player.pos = 75
    run(d, capsys, "dislike", "--skip")
    until(lambda: wakes(d, "feedback"))
    (row,) = d.store.q("SELECT text, play_id FROM wakes WHERE kind = 'feedback'")
    assert row["text"] == "you: dislike + skip on Voodoo People — The Prodigy at 1:15" and row["play_id"] == voodoo
    until(lambda: d.store.plays())
    assert d.store.plays()[0]["ended"] == "dislike_skip"


def test_natural_end_with_nothing_ahead_closes_the_play(make_daemon, capsys):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    d.ended_by = (d.cur["id"], "agent_skip")  # a skip that landed after the track had ended on its own
    player.finish()
    until(lambda: d.cur is None)
    (p,) = d.store.plays()
    assert p["ended"] == "natural" and p["end_reliability"] == "exact"
    until(lambda: wakes(d, "stopped")[-1:] == ["playback stopped after Voodoo People — The Prodigy; nothing queued."])
    d.bucket(time.time())
    assert d.store.last_bucket()["play_id"] is None  # idle time belongs to no play
    assert cli.main(["--socket", d.cfg["daemon"]["socket"], "like"]) == 0  # on the track that just ended
    (p,) = d.store.plays()
    assert d.store.feedback_for(p["id"]) == ["like"] and p["feedback"] == ["like"]
    until(lambda: wakes(d, "feedback"))
    assert wakes(d, "feedback")[0].startswith("you: like on Voodoo People — The Prodigy")
    assert "stopped after Voodoo People" in run(d, capsys, "status")[1]


def test_entry_the_player_cannot_play_fails_once(make_daemon, capsys):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    player.unplayable.add("fake://ccccccccc_3")
    d = make_daemon(player=player, catalog=catalog)
    run(d, capsys, "queue", "teardrop massive")
    until(lambda: wakes(d, "load_failed"))
    time.sleep(0.3)
    assert wakes(d, "load_failed") == [
        "couldn't load Teardrop — Massive Attack: the player could not play it (error). Queue something else."
    ]
    assert catalog.resolved.count("ccccccccc_3") == 1 and "ccccccccc_3" in d.failed
    assert d.store.q("SELECT COUNT(*) AS n FROM plays")[0]["n"] == 0


def test_stale_entry_that_fails_to_resolve_is_replaced_not_retried(make_daemon, capsys):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    d = make_daemon(player=player, catalog=catalog)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "queue", "teardrop massive")
    until(lambda: player.state().ahead == ("fake://ccccccccc_3",))
    catalog.bad.add("ccccccccc_3")
    meta = {k: v for k, v in d.store.loaded()["fake://ccccccccc_3"].items() if k != "loaded_at"}
    d.store.set_loaded("fake://ccccccccc_3", meta, time.time() - 5 * 3600)
    until(lambda: wakes(d, "load_failed"))
    time.sleep(0.3)
    assert len(wakes(d, "load_failed")) == 1 and catalog.resolved.count("ccccccccc_3") == 2
    run(d, capsys, "queue", "opus prydz")
    until(lambda: player.state().ahead == ("fake://ddddddddd-4",))


class GatedCatalog(FakeCatalog):
    """Resolving Opus waits for the test to open the gate."""

    def __init__(self, tracks):
        super().__init__(tracks)
        self.gate = threading.Event()

    def resolve(self, video_id):
        if video_id == "ddddddddd-4":
            self.gate.wait(5)
        return super().resolve(video_id)


def test_now_plays_the_latest_pick_once_it_has_loaded(make_daemon, capsys):
    player, catalog = FakePlayer(), GatedCatalog(TRACKS)
    d = make_daemon(player=player, catalog=catalog)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "queue", "teardrop massive")
    until(lambda: player.state().ahead == ("fake://ccccccccc_3",))
    run(d, capsys, "queue", "opus prydz")  # still resolving when `now` comes
    done = threading.Thread(target=d.api_skip, args=("agent",))
    done.start()
    time.sleep(0.3)
    assert d.cur["key"] == "Voodoo People — The Prodigy"
    catalog.gate.set()
    done.join(10)
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    catalog.bad.add("aaaaaaaaaa1")
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: "aaaaaaaaaa1" in d.failed)
    with pytest.raises(LookupError, match="could not be loaded"):
        d.api_skip("agent")
    assert d.cur["key"] == "Opus — Eric Prydz"


def test_cli_wait_cursor_moves_only_once_the_wakes_are_printed(make_daemon, capsys):
    d = make_daemon()
    until(lambda: wakes(d, "stopped"))
    run(d, capsys, "wait", "--timeout", "0")
    d.store.add_wake(time.time(), "x", "hello", True)
    first = d.api_wait(consumer="cli", block_s=0)  # a consumer that died before printing
    assert [w["text"] for w in first["wakes"]] == ["hello"]
    assert "WAKE x | hello" in run(d, capsys, "wait", "--timeout", "1")[1]
    assert "no wake" in run(d, capsys, "wait", "--timeout", "0")[1]
    d.api_ack("cli", 0)
    assert d.store.cursor("cli") == first["cursor"]  # never moves back


def test_eleven_letter_word_is_searched_when_no_song_has_that_id(make_daemon, capsys):
    catalog = FakeCatalog([*TRACKS, Track("eeeeeeeeee5", "Soundgarden", ("Soundgarden",), 300.0)])
    d = make_daemon(catalog=catalog)
    code, out = run(d, capsys, "queue", "Soundgarden")
    assert code == 0 and "queued next: Soundgarden — Soundgarden" in out


def test_daemon_never_replaces_a_file_at_its_socket_path(short_dir):
    p = short_dir / "api.sock"
    p.write_text("precious")
    with pytest.raises(ApiError, match="not a socket"):
        ApiServer(str(p), {})
    assert p.read_text() == "precious"


def test_skip_with_nothing_ahead_is_held_until_an_entry_loads(make_daemon, capsys):
    player, catalog = FakePlayer(), GatedCatalog(TRACKS)
    d = make_daemon(player=player, catalog=catalog)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    voodoo = d.cur["id"]
    run(d, capsys, "queue", "opus prydz")  # still resolving: nothing ahead yet
    run(d, capsys, "skip")
    time.sleep(0.2)
    assert d.cur["id"] == voodoo and d.pending_skip == voodoo  # the player would ignore it now
    catalog.gate.set()
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    assert d.store.plays()[0]["ended"] == "user_skip" and d.pending_skip is None


def test_held_skip_is_dropped_when_the_track_ends_first(make_daemon, capsys):
    player, catalog = FakePlayer(), GatedCatalog(TRACKS)
    d = make_daemon(player=player, catalog=catalog)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)
    run(d, capsys, "queue", "opus prydz")
    run(d, capsys, "skip")
    until(lambda: d.pending_skip is not None)
    player.finish()
    until(lambda: d.cur is None)
    assert d.pending_skip is None
    catalog.gate.set()
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    time.sleep(0.2)
    assert d.cur["key"] == "Opus — Eric Prydz" and player.state().title == "Opus — Eric Prydz"  # not skipped
    assert d.store.plays()[0]["ended"] == "natural"


def manual(make_daemon, **kw):
    """A daemon whose ticks the test runs itself."""
    d = make_daemon(serve=False, overrides={"daemon": {"tick_s": 3600}}, **kw)

    def tick():
        d.tick(time.time())
        until(lambda: not d.resolving.is_set())

    return d, tick


def test_commands_act_on_the_entry_the_player_moved_to_since_the_last_tick(make_daemon):
    player = FakePlayer()
    d, tick = manual(make_daemon, player=player)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    voodoo = d.cur["id"]
    d.store.set_pick(Pick.from_track(TRACKS[2]).as_dict())
    tick()
    assert player.state().ahead == ("fake://ccccccccc_3",)
    player.finish()  # Voodoo People ends and Teardrop starts between two ticks
    res = d._apply(_Cmd("dislike", {"skip": True}), time.time())
    assert res["track"] == "Teardrop — Massive Attack" and res["skipped"]
    teardrop = d.cur["id"]
    assert teardrop != voodoo and d.store.feedback_for(teardrop) == ["dislike"]
    assert d.store.feedback_for(voodoo) == [] and d.store.plays()[0]["ended"] == "natural"


def test_a_deferred_now_does_not_skip_the_pick_once_it_plays(make_daemon):
    player = FakePlayer()
    d, tick = manual(make_daemon, player=player)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    d.store.set_pick(Pick.from_track(TRACKS[2]).as_dict())
    tick()
    player.finish()  # the pick starts between `now` finding it ahead and the command running
    res = d._apply(_Cmd("now", {"video_id": "ccccccccc_3"}), time.time())
    assert res["skipped"] is False and player.state().title == "Teardrop — Massive Attack"


def test_a_load_finishing_mid_tick_is_not_planned_again(make_daemon):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    player.unplayable.add("fake://ccccccccc_3")
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    gen = d.load_gen
    st = player.state()  # read before the load below finished
    d.store.set_pick(Pick.from_track(TRACKS[2]).as_dict())
    d._start_load(Pick.from_track(TRACKS[2]), d.store.pick())
    until(lambda: not d.resolving.is_set())
    d._keep_ahead(st, d.store.pick(), Pick.from_track(TRACKS[2]), time.time(), gen)
    assert not d.resolving.is_set() and catalog.resolved == ["ccccccccc_3"]
    tick()
    assert catalog.resolved == ["ccccccccc_3"] and "ccccccccc_3" in d.failed


def test_a_summary_that_fails_does_not_hold_up_playback(make_daemon, capsys, monkeypatch):
    player = FakePlayer()
    d = make_daemon(player=player)
    run(d, capsys, "queue", "voodoo prodigy")
    until(lambda: d.cur)

    def boom(*a, **kw):
        raise TypeError("a plugin value of the wrong type")

    monkeypatch.setattr(summ, "summarize", boom)
    run(d, capsys, "queue", "opus prydz")
    until(lambda: player.state().ahead)
    player.finish()
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    (p,) = d.store.plays()
    assert (p["title"], p["ended"], p["heard"] is not None) == ("Voodoo People", "natural", True)


def test_failed_analysis_is_cached_and_logged_not_retried_on_every_load(make_daemon):
    class Broken:
        name = "broken"

        def available(self):
            return True

        def argv(self, video_id, url):
            return [sys.executable, "-c", "import sys; sys.exit(3)"]

        def describe(self, f):
            return f"music: {f}"

    logs = []
    d = make_daemon(analyzer=Broken(), serve=False)
    d.log = logs.append
    d._analyze_logged("aaaaaaaaaa1", "fake://aaaaaaaaaa1")
    assert d.store.features("aaaaaaaaaa1") == {"error": "analyzer exited 3: "}
    assert any("analyze aaaaaaaaaa1: analyzer exited 3" in m for m in logs)
    assert d._analyze("aaaaaaaaaa1") == {"error": "analyzer exited 3: "} and not d.analyzing


def test_like_before_anything_played_is_refused_plainly(make_daemon, capsys):
    d = make_daemon()
    capsys.readouterr()
    assert cli.main(["--socket", d.cfg["daemon"]["socket"], "like"]) == 1
    assert (
        capsys.readouterr().err
        == "agentdj: like: nothing is playing, and nothing has played since the daemon started\n"
    )


def test_an_entry_playing_before_its_title_shows_is_not_loaded_again(make_daemon):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    player.untitled.add("fake://aaaaaaaaaa1")
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()  # loaded; the idle player starts it at once
    tick()
    tick()
    assert catalog.resolved == ["aaaaaaaaaa1"] and [u for u, _ in player.entries] == ["fake://aaaaaaaaaa1"]
    player.untitled.clear()
    tick()
    assert d.cur["key"] == "Voodoo People — The Prodigy" and d.store.pick() is None


def test_a_stale_entry_that_starts_while_it_is_resolved_again_is_not_loaded_twice(make_daemon):
    player, catalog = FakePlayer(), GatedCatalog(TRACKS)
    catalog.gate.set()
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    d.store.set_pick(Pick.from_track(TRACKS[3]).as_dict())
    tick()
    assert player.state().ahead == ("fake://ddddddddd-4",)
    d.store.clear_pick(d.store.pick())  # Opus is now an entry ahead like a fallback
    meta = {k: v for k, v in d.store.loaded()["fake://ddddddddd-4"].items() if k != "loaded_at"}
    d.store.set_loaded("fake://ddddddddd-4", meta, time.time() - 5 * 3600)
    catalog.gate.clear()
    d.tick(time.time())  # resolving Opus again, held at the gate
    assert d.resolving.is_set()
    player.finish()  # meanwhile Voodoo People ends and Opus starts
    catalog.gate.set()
    until(lambda: not d.resolving.is_set())
    assert catalog.resolved.count("ddddddddd-4") == 2
    assert player.state().current == "fake://ddddddddd-4" and player.state().ahead == ()


def test_commands_needing_the_current_track_are_refused_while_the_player_cannot_be_read(make_daemon):
    player = FakePlayer()
    d, tick = manual(make_daemon, player=player)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    player.fail = True
    for name, params in (("like", {}), ("dislike", {"skip": True}), ("skip", {})):
        with pytest.raises(ValueError, match="the player cannot be read"):
            d._apply(_Cmd(name, params), time.time())
    assert d._apply(_Cmd("say", {"text": "more bass"}), time.time())["track"] is None
    assert [(r["kind"], r["play_id"]) for r in d.store.q("SELECT kind, play_id FROM feedback")] == [("say", None)]


def test_a_command_the_tick_did_not_start_in_time_never_runs(make_daemon):
    player = FakePlayer()
    d, tick = manual(make_daemon, player=player)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    with pytest.raises(TimeoutError, match="not applied"):
        d.command("pause", timeout=0.05)
    tick()
    assert not player.paused


def test_feedback_wakes_go_out_even_when_planning_ahead_fails(make_daemon, monkeypatch):
    player = FakePlayer()
    d, tick = manual(make_daemon, player=player)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    player.pos = 75
    d._apply(_Cmd("like", {}), time.time())

    def boom(*a):
        raise OSError("mpv socket: timed out")

    monkeypatch.setattr(d, "_keep_ahead", boom)
    tick()
    assert wakes(d, "feedback") == ["you: like on Voodoo People — The Prodigy at 1:15"]


def test_cached_features_are_described_in_words_without_an_analyzer(make_daemon):
    d = make_daemon(serve=False)
    text = d._describe({"aggressive": 0.1, "relaxed": 0.8, "bpm": 92.0, "genres": [["Electronic---Ambient", 0.6]]})
    assert text.startswith("music: ") and "relaxed 0.8" in text and "Ambient 0.6" in text and "{" not in text
    assert d._describe(None) == "music: not analysed"


def test_a_video_id_starting_with_a_hyphen_is_queued_after_double_dash(make_daemon, capsys):
    catalog = FakeCatalog([*TRACKS, Track("-eeeeeeeee5", "Hyphen", ("Dash",), 100.0)])
    d = make_daemon(catalog=catalog)
    code, out = run(d, capsys, "queue", "--", "-eeeeeeeee5")
    assert code == 0 and "queued next: Hyphen — Dash" in out


def test_commands_land_on_an_entry_that_started_before_its_title_shows(make_daemon):
    player = FakePlayer()
    d, tick = manual(make_daemon, player=player)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    voodoo = d.cur["id"]
    d.store.set_pick(Pick.from_track(TRACKS[2]).as_dict())
    tick()
    player.untitled.add("fake://ccccccccc_3")
    player.finish()  # Teardrop starts, its title not shown yet
    res = d._apply(_Cmd("dislike", {"skip": True}), time.time())
    assert res["track"] == "Teardrop — Massive Attack" and res["skipped"]
    assert d.store.feedback_for(voodoo) == []
    # an entry the daemon did not load and the player has not named: no track to put feedback on
    player.entries, player.cur = [("file:///elsewhere.mp3", "Elsewhere")], 0
    player.untitled.add("file:///elsewhere.mp3")
    for name in ("like", "skip"):
        with pytest.raises(ValueError, match="has not named yet"):
            d._apply(_Cmd(name, {}), time.time())
    assert [r["kind"] for r in d.store.q("SELECT kind FROM feedback")] == ["dislike"]


def test_a_url_that_played_before_and_now_fails_to_load_joins_the_failed_set(make_daemon):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    tick()
    tick()
    player.finish()
    tick()
    assert d.cur is None and d.store.plays()[0]["ended"] == "natural"
    player.unplayable.add("fake://aaaaaaaaaa1")  # the same URL, now refused by the player
    d.store.set_pick(Pick.from_track(TRACKS[0]).as_dict())
    for _ in range(4):
        tick()
    assert "aaaaaaaaaa1" in d.failed and catalog.resolved.count("aaaaaaaaaa1") == 2
    assert d.store.q("SELECT COUNT(*) AS n FROM wakes WHERE kind = 'load_failed'")[0]["n"] == 1


def test_block_keeps_an_artist_out_of_fallbacks(make_daemon, capsys):
    d = make_daemon()
    assert run(d, capsys, "block", "The Glitch Mob")[1] == "blocked: The Glitch Mob\n"
    run(d, capsys, "block", "NF")
    assert set(d.store.blocked()) == {"the glitch mob", "nf"}
    assert run(d, capsys, "block", "the glitch mob", "--remove")[1] == "blocked: NF\n"


def test_a_second_daemon_starts_nothing_when_the_socket_is_taken(make_daemon, tmp_path, capsys):
    d = make_daemon()
    started: list[str] = []
    s = FakeSensor("x", {"v": "raw"})
    s.start = lambda ctx: started.append("x")
    d2 = Daemon(
        d.cfg,
        Store(tmp_path / "other.db", log=lambda m: None),
        FakePlayer(),
        FakeCatalog(TRACKS),
        [s],
        log=lambda m: None,
        echo=lambda m: None,
    )
    with pytest.raises(ApiError, match="another agentdj daemon"):
        d2.start()
    d2.store.close()
    assert started == [] and run(d, capsys, "status")[0] == 0


def test_a_start_that_fails_halfway_stops_the_sensors_it_started(make_daemon, tmp_path):
    stopped: list[str] = []
    a, b = FakeSensor("a", {"va": "raw"}), FakeSensor("b", {"vb": "raw"})
    a.stop = lambda: stopped.append("a")

    def interrupted(ctx):
        raise KeyboardInterrupt

    b.start = interrupted
    cfg = make_daemon(serve=False).cfg
    store = Store(tmp_path / "half.db", log=lambda m: None)
    d = Daemon(cfg, store, FakePlayer(), FakeCatalog(TRACKS), [a, b], log=lambda m: None, echo=lambda m: None)
    with pytest.raises(KeyboardInterrupt):
        d.start(serve=False)
    d.store.close()
    assert "a" in stopped and d.loop_thread is None


def test_a_pick_that_starts_and_ends_between_two_ticks_is_recorded_and_consumed(make_daemon):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.api_queue("aaaaaaaaaa1")
    tick()
    tick()
    d.api_queue("ccccccccc_3", tag="x")
    tick()
    assert player.state().ahead == ("fake://ccccccccc_3",)
    player.finish()  # Voodoo People ends and Teardrop starts...
    player.skip()  # ...and is skipped before the next tick
    tick()
    tick()
    plays = d.store.plays()
    assert [(p["title"], p["ended"], p["tag"]) for p in plays] == [
        ("Voodoo People", "natural", ""),
        ("Teardrop", "skipped_via_player_controls", "x"),
    ]
    assert d.store.pick() is None and catalog.resolved.count("ccccccccc_3") == 1 and d.cur is None


def test_a_superseded_load_that_fails_does_not_fail_the_pick_queued_since(make_daemon):
    catalog = GatedCatalog(TRACKS)  # resolving Opus waits for the gate
    catalog.bad.add("ddddddddd-4")
    d, tick = manual(make_daemon, catalog=catalog)
    d.api_queue("ddddddddd-4", tag="a")
    d.tick(time.time())  # resolving the pick tagged a
    assert d.resolving.is_set()
    d.api_queue("ddddddddd-4", tag="b")  # queued again while it resolves
    catalog.gate.set()  # the first resolution fails
    until(lambda: not d.resolving.is_set())
    assert "ddddddddd-4" not in d.failed and not d.pending_failures
    catalog.bad.clear()
    tick()
    tick()
    assert (d.cur["key"], d.cur["tag"]) == ("Opus — Eric Prydz", "b")


def test_the_loaded_pick_queued_again_with_another_tag_plays_under_it(make_daemon):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.api_queue("aaaaaaaaaa1")
    tick()
    tick()
    d.api_queue("ccccccccc_3", tag="x")
    tick()
    d.api_queue("ccccccccc_3", tag="probe", why="check the drop")
    tick()
    player.finish()
    tick()
    assert (d.cur["key"], d.cur["tag"], d.cur["why"]) == ("Teardrop — Massive Attack", "probe", "check the drop")
    assert catalog.resolved.count("ccccccccc_3") == 1  # relabelled, not loaded again


def test_lanes_without_a_camera_use_the_away_context_past_plays_are_filed_under(make_daemon, monkeypatch):
    monkeypatch.setattr("agentdj.learners.bandit.daypart", lambda t: "morning")  # the plays are an hour old
    d = make_daemon(serve=False)  # no face sensor
    now = time.time()
    feats = {"aggressive": 0.8, "relaxed": 0.1, "voice": 0.2, "electronic": 0.9}
    d.store.put_features("aaaaaaaaaa1", {**feats, "genres": [["Electronic---Big Beat", 0.6]]})
    for i in range(5):
        start = now - 3600 + i * 300
        pid = d.store.start_play(
            video_id="aaaaaaaaaa1", key="k", title="Voodoo People", artist="The Prodigy", start=start
        )
        summary = {"videoId": "aaaaaaaaaa1", "title": "Voodoo People", "artist": "The Prodigy", "start": start}
        d.store.update_play(pid, summary={**summary, "ended": "natural", "feedback": ["like"], "heard_frac": 1.0})
    res = d.api_lanes()
    by = {x["lane"]: x for x in res["lanes"]}
    assert res["context"]["at_desk"] is False and by["driving"]["n"] == 5


def test_entries_that_end_while_mpv_is_read_are_recorded_and_consumed(make_daemon, short_dir):
    fake = MovingMpv(str(short_dir / "mpv.sock"))
    try:
        catalog = FakeCatalog(TRACKS)
        d, tick = manual(make_daemon, player=MpvPlayer({"socket": fake.path, "spawn": "none"}), catalog=catalog)
        d.api_queue("aaaaaaaaaa1")
        tick()
        tick()
        d.api_queue("ccccccccc_3", tag="x")
        tick()
        assert d.player.state().ahead == ("fake://ccccccccc_3",)
        # after mpv answers the playlist, Voodoo People ends and Teardrop starts and is skipped
        fake.move_after_playlist = ["eof", "stop"]
        tick()
        tick()
        plays = d.store.plays()
        assert [(p["title"], p["ended"], p["tag"]) for p in plays] == [
            ("Voodoo People", "natural", ""),
            ("Teardrop", "skipped_via_player_controls", "x"),
        ]
        assert d.store.pick() is None and catalog.resolved.count("ccccccccc_3") == 1 and d.cur is None
    finally:
        fake.close()


class StalePlayer(FakePlayer):
    """Answers reads from `stale` first: states from before the player moved on."""

    def __init__(self) -> None:
        super().__init__()
        self.stale: list = []

    def state(self):
        return self.stale.pop() if self.stale else super().state()


@pytest.mark.parametrize("stale_reads", [1, 3])
def test_a_read_older_than_the_players_end_reports_loses_no_play(make_daemon, stale_reads):
    player, catalog = StalePlayer(), FakeCatalog(TRACKS)
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.api_queue("aaaaaaaaaa1")
    tick()
    tick()
    d.api_queue("ccccccccc_3", tag="x")
    tick()
    before = player.state()
    player.finish()  # Voodoo People ends, Teardrop starts and is skipped...
    player.skip()
    player.stale = [before] * stale_reads  # ...while the daemon reads the player as it was before
    tick()
    tick()
    plays = d.store.plays()
    assert [(p["title"], p["ended"], p["tag"]) for p in plays] == [
        ("Voodoo People", "natural", ""),
        ("Teardrop", "skipped_via_player_controls", "x"),
    ]
    assert d.store.pick() is None and catalog.resolved.count("ccccccccc_3") == 1 and d.cur is None


def test_a_pick_queued_again_after_another_while_it_resolves_is_a_new_queue_write(make_daemon, monkeypatch):
    monkeypatch.setattr(queue_mod, "time", SimpleNamespace(time=lambda: 1_000_000.0))  # all in one second
    catalog = GatedCatalog(TRACKS)  # resolving Opus waits for the gate
    catalog.bad.add("ddddddddd-4")
    d, tick = manual(make_daemon, catalog=catalog)
    first = d.api_queue("ddddddddd-4", tag="a")["queued"]
    d.tick(time.time())  # resolving Opus as queued first
    assert d.resolving.is_set()
    d.api_queue("ccccccccc_3")
    again = d.api_queue("ddddddddd-4", tag="a")["queued"]  # Opus -> Teardrop -> Opus
    assert {**first, "rev": 0} == {**again, "rev": 0} and again["rev"] > first["rev"]
    catalog.gate.set()  # the first resolution fails
    until(lambda: not d.resolving.is_set())
    assert "ddddddddd-4" not in d.failed and not d.pending_failures
    catalog.bad.clear()
    tick()
    tick()
    assert d.cur["key"] == "Opus — Eric Prydz" and d.store.pick() is None


@pytest.mark.parametrize("start", ["now", "natural end"])
def test_a_loaded_pick_queued_again_plays_under_its_new_tag_when_it_starts_before_a_tick(make_daemon, start):
    player, catalog = FakePlayer(), FakeCatalog(TRACKS)
    d, tick = manual(make_daemon, player=player, catalog=catalog)
    d.api_queue("aaaaaaaaaa1")
    tick()
    tick()
    d.api_queue("ccccccccc_3", tag="x")
    tick()
    d.api_queue("ccccccccc_3", tag="probe", why="check the drop")
    if start == "now":  # the agent plays it at once, before a tick relabels the loaded entry
        d._apply(_Cmd("now", {"video_id": "ccccccccc_3"}), time.time())
    else:
        player.finish()
    tick()
    assert (d.cur["key"], d.cur["tag"], d.cur["why"]) == ("Teardrop — Massive Attack", "probe", "check the drop")
    row = d.store.play(d.cur["id"])
    assert (row["tag"], row["why"]) == ("probe", "check the drop")
    assert d.store.pick() is None and catalog.resolved.count("ccccccccc_3") == 1


def test_multi_song_request_fifo_and_slate_cli(make_daemon, capsys):
    player = FakePlayer()
    d = make_daemon(player=player, overrides={"wakes": {"include_slate": True}})
    code, out = run(d, capsys, "queue", "voodoo prodigy")
    assert code == 0 and "queued next:" in out
    until(lambda: d.cur and d.cur["key"] == "Voodoo People — The Prodigy")

    # Queue next + two explicit --after requests
    code, out = run(d, capsys, "queue", "teardrop massive")
    assert code == 0 and "queued next:" in out
    code, out = run(d, capsys, "queue", "opus prydz", "--after")
    assert code == 0 and "queued after (#1): Opus — Eric Prydz" in out
    code, out = run(d, capsys, "queue", "bbbbbbbbbb2", "--after")
    assert code == 0 and "queued after (#2): Voodoo Child — Jimi Hendrix" in out

    _, st_out = run(d, capsys, "status")
    assert "queued after: Opus — Eric Prydz, Voodoo Child — Jimi Hendrix" in st_out
    _, rq_out = run(d, capsys, "requests")
    assert "1. Opus — Eric Prydz" in rq_out and "2. Voodoo Child — Jimi Hendrix" in rq_out
    # Teardrop starts -> Opus is promoted into `next`, Belfast remains in `requests`
    until(lambda: player.state().ahead)
    player.finish()
    until(lambda: d.cur and d.cur["key"] == "Teardrop — Massive Attack")
    assert d.store.pick()["videoId"] == "ddddddddd-4"
    assert [r["videoId"] for r in d.store.requests()] == ["bbbbbbbbbb2"]

    # Clearing remaining requests leaves `next` intact
    _, cl_out = run(d, capsys, "requests", "--clear")
    assert "cleared 1 queued request(s)" in cl_out
    assert d.store.requests() == [] and d.store.pick()["videoId"] == "ddddddddd-4"

    # Slate CLI returns pacing + candidates and include_slate appends slate to track wakes
    _, sl_out = run(d, capsys, "slate")
    assert "pacing:" in sl_out
    until(lambda: player.state().ahead)
    player.finish()
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    wakes = d.store.wakes_after(0)
    assert any(w["kind"] == "track" and "|| slate:" in w["text"] for w in wakes)
