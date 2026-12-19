"""Wake engine: one table row per scenario, each a sequence of ticks and the wakes the last tick
must produce (kind, text fragment, notify). Earlier ticks set up state."""

from dataclasses import replace

import pytest

from agentdj.plugins import Candidate
from agentdj.wakes import (
    EarlyRead,
    Feedback,
    NewPlay,
    PlayView,
    Presence,
    Tick,
    WakeConfig,
    WakeState,
    early_due,
    step,
)

CFG = WakeConfig()
P1 = PlayView(1, "Opus — Eric Prydz", 540.0, 30.0, "", 1)
P1_PROBE = PlayView(1, "Opus — Eric Prydz", 540.0, 30.0, "probe-vocal", 1)
P2 = PlayView(2, "Teardrop — Massive Attack", 330.0, 0.0, "", 0)


def early(at_desk=True):
    return EarlyRead("SUMMARY", at_desk)


def T(now, **kw):
    kw.setdefault("status", "playing")
    return Tick(now=now, **kw)


CASES = {
    "track change wakes with the rendered text": (
        [T(0, play=P1), T(1, play=P2, new_play=NewPlay(False, "now: Teardrop || prev: Opus"))],
        [("track", "now: Teardrop || prev: Opus", True)],
    ),
    "resumed play after daemon start does not wake": (
        [T(0, play=P1, new_play=NewPlay(True))],
        [],
    ),
    "resumed play gets no early read": (
        [T(0, play=P1, new_play=NewPlay(True)), T(1, play=P1, pos=70, early=early())],
        [],
    ),
    "early read wakes for probe tags at the desk": (
        [T(0, play=P1_PROBE), T(1, play=P1_PROBE, pos=61, early=early())],
        [("early", "1:01 into the track: SUMMARY", True)],
    ),
    "early read is only noted for other tags": (
        [T(0, play=P1), T(1, play=P1, pos=61, early=early())],
        [("early", "SUMMARY", False)],
    ),
    "early read is only noted when nobody is at the desk": (
        [T(0, play=P1_PROBE), T(1, play=P1_PROBE, pos=61, early=early(at_desk=False))],
        [("early", "SUMMARY", False)],
    ),
    "early read fires once per play": (
        [T(0, play=P1_PROBE, pos=61, early=early()), T(1, play=P1_PROBE, pos=62, early=early())],
        [],
    ),
    "early read waits for a third of a short track": (
        [T(0, play=PlayView(1, "Short — X", 90.0, 25, "probe", 1), pos=29, early=early())],
        [],
    ),
    "queue_empty under 40 s left with nothing queued": (
        [T(0, play=P1, pos=505)],
        [("queue_empty", "0:35 left of Opus — Eric Prydz and nothing queued!", True)],
    ),
    "queue_empty stays quiet with a pick queued": (
        [T(0, play=P1, pos=505, has_next=True)],
        [],
    ),
    "queue_empty once per play": (
        [T(0, play=P1, pos=505), T(1, play=P1, pos=506)],
        [],
    ),
    "queue_empty again for the next play": (
        [T(0, play=P1, pos=505), T(1, play=P2, pos=300)],
        [("queue_empty", "Teardrop", True)],
    ),
    "stopped with nothing playing and nothing queued": (
        [T(0, status="stopped")],
        [("stopped", "nothing playing and nothing queued.", True)],
    ),
    "stopped after a play": (
        [T(0, play=P1), T(1, play=P1, status="stopped")],
        [("stopped", "playback stopped after Opus — Eric Prydz; nothing queued.", True)],
    ),
    "stopped after the last play ended": (
        [T(0, play=P1), T(1, status="stopped", last_key="Opus — Eric Prydz")],
        [("stopped", "playback stopped after Opus — Eric Prydz; nothing queued.", True)],
    ),
    "stopped stays quiet while a pick is loading": (
        [T(0, play=P1, status="stopped", has_next=True)],
        [],
    ),
    "stopped once until playing again": (
        [T(0, play=P1, status="stopped"), T(1, play=P1, status="stopped")],
        [],
    ),
    "stopped again after playing resumed": (
        [T(0, play=P1, status="stopped"), T(1, play=P1), T(2, play=P1, status="stopped")],
        [("stopped", "playback stopped", True)],
    ),
    "paused for over 90 s": (
        [T(0, play=P1, status="paused"), T(95, play=P1, status="paused")],
        [("paused", "paused for 1:35, 0:30 into Opus — Eric Prydz.", True)],
    ),
    "paused under 90 s is quiet": (
        [T(0, play=P1, status="paused"), T(80, play=P1, status="paused")],
        [],
    ),
    "paused once per play": (
        [T(0, play=P1, status="paused"), T(95, play=P1, status="paused"), T(200, play=P1, status="paused")],
        [],
    ),
    "paused timer restarts after playing": (
        [
            T(0, play=P1, status="paused"),
            T(50, play=P1),
            T(100, play=P1, status="paused"),
            T(150, play=P1, status="paused"),
        ],
        [],
    ),
    "away after 180 s without a face while playing": (
        [T(300, play=P1, presence=Presence(True, False, 100.0))],
        [("away", "no face for 200s; music is playing.", True)],
    ),
    "away is suppressed while paused": (
        [T(300, play=P1, status="paused", presence=Presence(True, False, 100.0))],
        [],
    ),
    "away is not raised without a working camera": (
        [T(300, play=P1, presence=Presence(False, False, 100.0))],
        [],
    ),
    "back after away while playing": (
        [T(300, play=P1, presence=Presence(True, False, 100.0)), T(301, play=P1, presence=Presence(True, True, None))],
        [("back", "you're back at the desk.", True)],
    ),
    "back is suppressed while paused": (
        [
            T(300, play=P1, status="paused", presence=Presence(True, False, 100.0)),
            T(301, play=P1, status="paused", presence=Presence(True, True, None)),
        ],
        [],
    ),
    "away once until back": (
        [
            T(300, play=P1, presence=Presence(True, False, 100.0)),
            T(400, play=P1, presence=Presence(True, False, 100.0)),
        ],
        [],
    ),
    "like": (
        [T(0, play=P1, pos=75, feedback=(Feedback("like", key=P1.key, pos=75),))],
        [("feedback", "you: like on Opus — Eric Prydz at 1:15", True)],
    ),
    "dislike and skip names the disliked track, not the one the skip landed on": (
        [T(0, play=P2, pos=0, feedback=(Feedback("dislike", skip=True, key=P1.key, pos=75, play_id=1),))],
        [("feedback", "you: dislike + skip on Opus — Eric Prydz at 1:15", True)],
    ),
    "say": (
        [T(0, play=P1, pos=75, feedback=(Feedback("say", "too screechy", key=P1.key, pos=75),))],
        [("feedback", 'you said: "too screechy" (during Opus — Eric Prydz at 1:15)', True)],
    ),
    "say with nothing playing": (
        [T(0, status="stopped", has_next=True, feedback=(Feedback("say", "more bass"),))],
        [("feedback", 'you said: "more bass" (during nothing playing)', True)],
    ),
    "load_failed": (
        [T(0, play=P1, has_next=True, load_failures=(("X — Y", "Video unavailable"),))],
        [("load_failed", "couldn't load X — Y: Video unavailable. Queue something else.", True)],
    ),
    "overheard while playing": (
        [T(1000, play=P1, has_next=True, candidates=(Candidate("overheard", "music talk: skip this"),))],
        [("overheard", "music talk: skip this", True)],
    ),
    "overheard is only noted while paused": (
        [T(1000, play=P1, status="paused", candidates=(Candidate("overheard", "music talk"),))],
        [("overheard", "music talk", False)],
    ),
    "overheard at most once per gap": (
        [
            T(1000, play=P1, has_next=True, candidates=(Candidate("overheard", "a"),)),
            T(1300, play=P1, has_next=True, candidates=(Candidate("overheard", "b"),)),
        ],
        [("overheard", "b", False)],
    ),
    "overheard again after the gap": (
        [
            T(1000, play=P1, has_next=True, candidates=(Candidate("overheard", "a"),)),
            T(1700, play=P1, has_next=True, candidates=(Candidate("overheard", "b"),)),
        ],
        [("overheard", "b", True)],
    ),
    "no_player once": (
        [T(0, player_ok=False, player_error="refused"), T(1, player_ok=False, player_error="refused")],
        [],
    ),
    "no_player": (
        [T(0, player_ok=False, player_error="connection refused")],
        [("no_player", "player unavailable: connection refused", True)],
    ),
}


@pytest.mark.parametrize("name", list(CASES))
def test_wake_rules(name):
    ticks, expected = CASES[name]
    state = WakeState()
    for t in ticks:
        state, wakes = step(state, t, CFG)
    got = [(w.kind, w.text, w.notify) for w in wakes]
    assert len(got) == len(expected), got
    for (kind, text, notify), (ekind, frag, enotify) in zip(got, expected, strict=True):
        assert kind == ekind and frag in text and notify == enotify, got


def test_step_is_pure():
    state = WakeState()
    tick = T(0, play=P1, pos=505)
    s1, w1 = step(state, tick, CFG)
    s2, w2 = step(state, tick, CFG)
    assert (s1, w1) == (s2, w2) and state == WakeState()


def test_early_read_is_computed_only_when_due():
    state, _ = step(WakeState(), T(0, play=P1_PROBE, pos=30), CFG)
    assert not early_due(state, T(1, play=P1_PROBE, pos=59), CFG)
    due = T(2, play=P1_PROBE, pos=61)
    assert early_due(state, due, CFG)
    state, wakes = step(state, replace(due, early=early()), CFG)
    assert [w.kind for w in wakes] == ["early"] and not early_due(state, T(3, play=P1_PROBE, pos=62), CFG)
    assert not early_due(WakeState(), T(0, play=P1, pos=70, new_play=NewPlay(True)), CFG)


def test_feedback_and_sensor_text_travel_with_the_wake():
    fb = Feedback("dislike", skip=True, key=P1.key, pos=75, play_id=1)
    cand = Candidate("overheard", "music talk", detail='A: "skip this"')
    _, wakes = step(WakeState(), T(0, play=P2, has_next=True, feedback=(fb,), candidates=(cand,)), CFG)
    got = [(w.kind, w.play_id, w.extra) for w in wakes]
    assert got == [("feedback", 1, ""), ("overheard", None, ': A: "skip this"')]


def test_thresholds_come_from_config():
    cfg = WakeConfig.from_config({"queue_empty_s": 10, "early_tags": ["x"], "candidate_gap_s": {"overheard": 0}})
    _, wakes = step(WakeState(), T(0, play=P1, pos=505), cfg)
    assert wakes == []
    s, _ = step(WakeState(), T(1000, play=P1, has_next=True, candidates=(Candidate("overheard", "a"),)), cfg)
    _, wakes = step(s, T(1001, play=P1, has_next=True, candidates=(Candidate("overheard", "b"),)), cfg)
    assert [w.notify for w in wakes] == [True]
