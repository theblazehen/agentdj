"""Sensors on recorded fixtures and synthetic signals; no devices are opened."""

import math
import struct
import time

import numpy as np

from agentdj.analyzers.essentia import EssentiaAnalyzer, parse_args
from agentdj.plugins import Bus, SensorContext, TypingTap
from agentdj.sensors.face import FaceSensor, bob_score
from agentdj.sensors.input import EV_FMT, EV_KEY, EV_REL, InputSensor, devices
from agentdj.sensors.mic import MicSensor
from agentdj.sensors.playback import tempo_from_onsets
from agentdj.sensors.window import WindowSensor
from agentdj_contrib import gaze
from agentdj_contrib.gaze import GazeSensor, Ridge, where
from agentdj_contrib.heartrate import pos_bpm
from agentdj_contrib.phone import parse as phone_parse
from agentdj_contrib.room import RoomSensor
from agentdj_contrib.room import parse as room_parse

PROC_DEVICES = """I: Bus=0003 Vendor=1050 Product=0407 Version=0110
N: Name="Yubico YubiKey OTP+FIDO+CCID"
H: Handlers=sysrq kbd leds event3

I: Bus=0019 Vendor=0000 Product=0001 Version=0000
N: Name="keyd virtual keyboard"
H: Handlers=sysrq kbd leds event7

I: Bus=0019 Vendor=0000 Product=0002 Version=0000
N: Name="keyd virtual pointer"
H: Handlers=mouse2 event8

I: Bus=0019 Vendor=0000 Product=0001 Version=0000
N: Name="Power Button"
H: Handlers=kbd event0
"""


def ev(t, typ, code, val):
    return struct.pack(EV_FMT, int(t), round((t % 1) * 1e6), typ, code, val)


def test_input_devices_skip_injectors_and_buttons():
    assert devices(PROC_DEVICES) == {"/dev/input/event7": "kbd", "/dev/input/event8": "mouse"}


def test_input_counts_and_timing():
    s = InputSensor({})
    s.ctx = SensorContext(Bus(), TypingTap(), lambda *a: None, lambda *a: [], lambda m: None, lambda *a: None)
    clicks = []
    s.ctx.bus.subscribe("click", clicks.append)
    t, data = 100.0, b""
    for i in range(6):  # six presses 0.2 s apart, then one after a 5 s pause
        data += ev(t + 0.2 * i, EV_KEY, 30, 1) + ev(t + 0.2 * i + 0.05, EV_KEY, 30, 0)
    data += ev(t + 6.0, EV_KEY, 30, 1)
    s.feed("kbd", data, 106.0)
    s.feed(
        "mouse",
        ev(107, EV_KEY, 272, 1) + ev(107, EV_REL, 0, -30) + ev(107, EV_REL, 1, 40) + ev(107, EV_REL, 8, 1),
        107.0,
    )
    out = s.take()
    assert out["keys"] == 7 and out["clicks"] == 1 and out["pauses"] == 1 and out["mouse_px"] == 70
    assert out["iki_ms"] == 200 and out["iki_cv"] == 0.0 and out["mouse_s"] == 1
    assert clicks == [107.0]
    assert s.take()["keys"] == 0  # take resets


def test_window_time_shares_and_switches(monkeypatch):
    w = WindowSensor({"include_titles": True})
    w.mark = 0.0
    for line, now in [
        ("activewindow>>firefox,Docs", 0.0),
        ("activewindowv2>>a1", 0.0),
        ("activewindow>>kitty,vim", 4.0),
        ("activewindowv2>>b2", 4.0),
        ("windowtitlev2>>b2,vim notes.md", 6.0),
        ("windowtitlev2>>zz,other window", 7.0),
    ]:
        w.event(line, now)
    monkeypatch.setattr("agentdj.sensors.window.time.time", lambda: 10.0)
    out = w.take()
    assert out["switches"] == 2
    assert out["win"] == {"?": 0.0, "firefox": 4.0, "kitty": 6.0}
    assert out["titles"] == {"kitty: vim notes.md": 4.0, "firefox: Docs": 4.0}


def test_room_filters_long_lines_noise_and_old_lines():
    raw = "\n".join(
        [
            '{"start_ms": 2000000, "speaker": "A", "text": "skip this song please"}',
            '{"start_ms": 2001000, "speaker": "B", "text": "[music]"}',
            '{"start_ms": 2002000, "speaker": "B", "text": "x", "pass": "sweep"}',
            '{"start_ms": 2003000, "speaker": "C", "text": "' + " ".join(["the song"] * 20) + '"}',
            '{"start_ms": 1000, "speaker": "A", "text": "turn it down"}',
            "not json",
        ]
    )
    lines = room_parse(raw)
    assert [x["speaker"] for x in lines] == ["A", "C", "A"]
    r = RoomSensor({"host": "h"})
    r.started = 1999.0
    r.add(lines, now=2010.0)
    p = r.poll(2010.0)
    assert len(p.candidates) == 1 and '"skip this song please"' in p.candidates[0].detail
    assert "skip this" not in p.candidates[0].text  # the quote is sensor text, kept only briefly
    assert p.candidates[0].kind == "overheard" and p.candidates[0].gap_s == 600
    assert p.context.startswith("room (transcript runs 0 min behind): last 15 min 2 speech lines")
    r.add(lines, now=2010.0)
    assert r.poll(2011.0).candidates == []  # seen lines don't count again


def test_room_sound_tags_are_not_music_talk():
    raw = "\n".join(
        [
            '{"start_ms": 2000000, "speaker": "A", "text": "(Music)"}',
            '{"start_ms": 2001000, "speaker": "B", "text": "[Music] [Applause]"}',
            '{"start_ms": 2002000, "speaker": "C", "text": "(music) great song though"}',
        ]
    )
    r = RoomSensor({"host": "h"})
    r.started = 1999.0
    r.add(room_parse(raw), now=2010.0)
    cands = r.poll(2010.0).candidates
    assert len(cands) == 1 and "great song though" in cands[0].detail


def test_phone_parse():
    out = (
        "  mWakefulness=Awake\n  mCurrentFocus=Window{abc u0 org.telegram.messenger/org.Main}\n"
        "  AC powered: false\n  USB powered: true\n  level: 81\n"
    )
    assert phone_parse(out) == (True, "org.telegram.messenger", True, 81)
    assert phone_parse("error: device offline") is None


def test_mic_aggregates_scores():
    m = MicSensor({})
    m.add({"Speech": 0.6, "Music": 0.3, "Laughter": 0.1}, 1e-4)
    m.add({"Music": 0.8, "Conversation": 0.2}, 1e-4)
    out = m.take()
    assert out["room_speech"] == 0.4 and out["room_music"] == 0.55 and out["mic_db"] == -40.0
    assert out["room_top"] in ("Speech", "Music") and m.take()["mic_db"] is None


def test_playback_tempo_from_onsets():
    fps = 11025 / 256
    onset = [1.0 if (i % round(fps * 60 / 120)) == 0 else 0.0 for i in range(int(fps * 6))]
    assert abs(tempo_from_onsets(onset, fps) - 120) < 4


def test_face_bob_score_finds_head_bobbing():
    t = [i / 8 for i in range(64)]
    y = [0.5 + 0.01 * math.sin(2 * math.pi * 2.0 * x) for x in t]  # 2 Hz = 120 bpm
    score, hz = bob_score(t, y)
    assert score > 0.35 and abs(hz - 2.0) < 0.15
    assert bob_score(t, [0.5] * 64)[0] == 0.0


def test_face_take_without_frames():
    f = FaceSensor({})
    out = f.take()
    assert out["face"] is None and out["blinks"] == 0 and set(out) <= set(FaceSensor.retention)
    assert f.poll(0).live == {"camera_ok": False, "present": False, "absent_since": None}


def test_heartrate_pos_recovers_a_pulse():
    fs, bpm = 24.0, 72.0
    t = np.arange(0, 12, 1 / fs)
    pulse = 0.5 * np.sin(2 * np.pi * bpm / 60 * t)
    samples = [(x, 150 + 0.3 * p, 100 + p, 80 + 0.5 * p) for x, p in zip(t, pulse, strict=True)]
    got, snr = pos_bpm(samples, fs)
    assert abs(got - bpm) < 3 and snr > 0.6


def test_gaze_click_calibration_records_float32_landmarks(tmp_path, monkeypatch):
    """The whole path from a face frame (NumPy float32 landmarks and head pose, as mediapipe and
    the transformation matrix give them) and a click to a stored calibration sample."""
    from agentdj.store import Store

    store = Store(tmp_path / "g.db", log=lambda m: None)
    recorded = []

    def record(kind, row):
        recorded.append(kind)
        store.add_calib(kind.removeprefix("calib."), row["t"], {k: v for k, v in row.items() if k != "t"})

    g = GazeSensor({"every": 1})
    g.ctx = SensorContext(Bus(), TypingTap(), record, store.calib, lambda m: None, lambda *a: None)
    g.sess = type("Sess", (), {"run": lambda self, out, feed: [np.zeros((1, 90), np.float32)] * 2})()
    monkeypatch.setattr(gaze, "crop", lambda *a: np.zeros((1, 3, 448, 448), np.float32))
    monkeypatch.setattr(gaze, "hypr", lambda q: {"x": 640, "y": 360})
    pt = type("Pt", (), {"x": np.float32(0.5), "y": np.float32(0.4)})()
    bs = {f"eyeLook{d}{s}": np.float32(0.1) for d in ("In", "Out", "Up", "Down") for s in ("Left", "Right")}
    head = (np.float64(3.0), np.float64(-2.0), *np.array([0.1, 0.2, 40.0], np.float32))
    now = time.time()
    g._landmarks(now, np.zeros((360, 640, 3), np.uint8), [pt] * 478, bs, head)
    g._click(now)
    g.poll(now + 0.2)
    assert recorded == ["calib.gaze"]
    (s,) = store.calib("gaze", 10)
    assert (s["x"], s["y"]) == (640, 360) and len(s["f"]) == 19 and all(type(v) is float for v in s["f"])
    store.close()


def test_gaze_ridge_and_screen_shares():
    rng = np.random.default_rng(1)
    samples = []
    for _ in range(60):
        f = rng.normal(size=5).tolist()
        samples.append({"f": f, "x": 1000 + 300 * f[0], "y": 500 - 200 * f[1]})
    r = Ridge(samples)
    assert r.model is not None and r.err < 60
    x, y = r.predict([1, 0, 0, 0, 0])
    assert abs(x - 1300) < 60 and abs(y - 500) < 60
    full = Ridge(samples * 10)  # a full window of 600 samples
    assert [full.add(s) for s in samples[:20]].count(True) == 2  # refits every 10 new samples
    mons = [
        {
            "name": "DP-1",
            "x": 0,
            "y": 0,
            "width": 1920,
            "height": 1080,
            "activeWorkspace": {"name": "1"},
            "specialWorkspace": {"name": ""},
        }
    ]
    clients = [{"class": "kitty", "at": [0, 0], "size": [960, 1080], "workspace": {"name": "1"}}]
    assert where([(100, 100), (1500, 100), (5000, 100)], mons, clients) == (
        {"DP-1": 0.67, "off-screen": 0.33},
        {"kitty": 0.33},
    )


def test_a_failing_bus_subscriber_is_logged_once_and_stops_nothing():
    logs, got = [], []
    bus = Bus(log=logs.append)

    def broken(*a):
        raise ValueError("bad frame")

    bus.subscribe("face.frame", broken)
    bus.subscribe("face.frame", got.append)
    bus.publish("face.frame", 1)
    bus.publish("face.frame", 2)
    assert got == [1, 2] and len(logs) == 1 and "ValueError: bad frame" in logs[0]


def test_analyzer_takes_video_ids_starting_with_a_hyphen():
    argv = EssentiaAnalyzer({"models": "/m"}).argv("-xyzxyzxyz1", "https://a/b")
    a = parse_args(argv[argv.index("agentdj.analyzers.essentia") + 1 :])
    assert (a.video_id, a.url, a.models) == ("-xyzxyzxyz1", "https://a/b", "/m")


def test_window_titles_are_left_out_unless_asked_for():
    w = WindowSensor({})
    w.mark = 0.0
    w.event("activewindow>>firefox,Your bank balance", 0.0)
    w.event("activewindow>>kitty,vim", 4.0)
    assert w.take()["titles"] == {}
