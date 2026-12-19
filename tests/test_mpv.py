"""The Player contract of the mpv plugin, against a fake mpv IPC server, plus one run against a real
mpv (null audio output, private socket, a generated tone) when mpv is installed."""

import json
import math
import shutil
import socket
import struct
import subprocess
import threading
import wave

import pytest

from agentdj.players.mpv import MpvError, MpvPlayer
from agentdj.plugins import Ended
from tests.conftest import until


class FakeMpv:
    """Enough of mpv's JSON IPC: properties, playlist edits, loadfile, playlist-next, end-file events."""

    def __init__(self, path: str, append_play_starts: bool = True) -> None:
        self.path = path
        self.append_play_starts = append_play_starts
        self.playlist: list[dict] = []
        self.cur = -1
        self.pause = False
        self.volume = 70
        self.next_id = 1
        self.events: list[dict] = []
        self.fail_urls: set[str] = set()  # loading these ends in an error at once
        self.log: list = []
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(path)
        self.srv.listen(1)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn, conn.makefile("rwb") as f:
                for line in f:
                    req = json.loads(line)
                    self.log.append(req["command"])
                    for ev in self.events:
                        f.write(json.dumps(ev).encode() + b"\n")
                    self.events = []
                    try:
                        reply = {"error": "success", "data": self.run(req["command"])}
                    except KeyError as e:
                        reply = {"error": str(e.args[0])}
                    f.write(json.dumps({**reply, "request_id": req["request_id"]}).encode() + b"\n")
                    f.flush()

    @property
    def idle(self) -> bool:
        return not 0 <= self.cur < len(self.playlist)

    def run(self, cmd):
        if isinstance(cmd, dict):
            assert cmd["name"] == "loadfile" and cmd["flags"] == "append-play"
            was_empty = not self.playlist
            self.playlist.append(
                {"filename": cmd["url"], "id": self.next_id, "title": cmd["options"]["force-media-title"]}
            )
            self.next_id += 1
            if cmd["url"] in self.fail_urls:  # reported before anyone has listed the new entry
                error = {"event": "end-file", "reason": "error", "file_error": "unrecognized file format"}
                self.events.append({**error, "playlist_entry_id": self.next_id - 1})
                return None
            if self.idle and was_empty and self.append_play_starts:
                self.cur = len(self.playlist) - 1
            return None
        name, *args = cmd
        if name == "get_property":
            prop = args[0]
            if prop == "idle-active":
                return self.idle
            if prop == "playlist":
                return [
                    {"filename": e["filename"], "id": e["id"], **({"current": True} if i == self.cur else {})}
                    for i, e in enumerate(self.playlist)
                ]
            if prop == "playlist-count":
                return len(self.playlist)
            if prop == "pause":
                return self.pause
            if self.idle:
                raise KeyError("property unavailable")
            return {"media-title": self.playlist[self.cur]["title"], "time-pos": 12.5, "duration": 200.0}[prop]
        if name == "playlist-remove":
            i = args[0]
            del self.playlist[i]
            if i < self.cur:
                self.cur -= 1
            return None
        if name == "playlist-play-index":
            self.cur = args[0]
            return None
        if name == "playlist-next":
            self.end("stop")
            return None
        if name == "cycle":
            self.pause = not self.pause
            return None
        if name == "add":
            self.volume += args[1]
            return None
        raise KeyError("invalid parameter")

    def end(self, reason: str) -> None:
        self.events.append({"event": "end-file", "reason": reason, "playlist_entry_id": self.playlist[self.cur]["id"]})
        self.cur += 1
        if self.cur >= len(self.playlist):
            self.cur = -1

    def close(self) -> None:
        self.srv.close()


@pytest.fixture
def fake(short_dir):
    f = FakeMpv(str(short_dir / "mpv.sock"))
    yield f
    f.close()


class MovingMpv(FakeMpv):
    """Moves on right after answering the next read of the playlist, before the rest of the state
    is read: the current entry ends with each reason in `move_after_playlist`, in turn."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.move_after_playlist: list[str] = []

    def run(self, cmd):
        out = super().run(cmd)
        if cmd == ["get_property", "playlist"] and self.move_after_playlist:
            for reason in self.move_after_playlist:
                self.end(reason)
            self.move_after_playlist = []
        return out


def player(path):
    p = MpvPlayer({"socket": path, "spawn": "none"})
    p.start()
    return p


def test_end_reasons_are_declared_exact():
    assert MpvPlayer.end_reliability == {"natural": "exact", "skip": "exact", "error": "exact"}


def test_idle_state(fake):
    st = player(fake.path).state()
    assert (st.status, st.title, st.current, st.ahead, st.pos, st.length) == ("stopped", None, None, (), 0.0, 0.0)


def test_load_one_ahead(fake):
    p = player(fake.path)
    p.load_next("u1", "One — A")
    st = p.state()
    assert (st.status, st.title, st.current, st.ahead, st.pos, st.length) == (
        "playing",
        "One — A",
        "u1",
        (),
        12.5,
        200.0,
    )
    p.load_next("u2", "Two — B")
    assert p.state().ahead == ("u2",)
    p.load_next("u3", "Three — C")  # replaces the entry ahead
    assert [e["filename"] for e in fake.playlist] == ["u1", "u3"]
    assert p.state().ahead == ("u3",)


def test_played_entries_are_dropped_when_loading(fake):
    p = player(fake.path)
    p.load_next("u1", "One — A")
    p.load_next("u2", "Two — B")
    fake.end("eof")
    p.load_next("u3", "Three — C")
    assert [e["filename"] for e in fake.playlist] == ["u2", "u3"] and p.state().current == "u2"


def test_end_reasons_from_end_file_events(fake):
    p = player(fake.path)
    p.load_next("u1", "One — A")
    p.load_next("u2", "Two — B")
    p.skip()
    p.state()
    fake.end("eof")
    p.state()
    assert [(e.url, e.reason) for e in p.take_ended()] == [("u1", "skip"), ("u2", "natural")]
    assert p.take_ended() == []
    assert p.state().status == "stopped"


def test_idle_player_restarts_on_load(short_dir):
    fake = FakeMpv(str(short_dir / "m.sock"), append_play_starts=False)
    try:
        p = player(fake.path)
        p.load_next("u1", "One — A")
        assert ["playlist-play-index", 0] in fake.log
        assert p.state().current == "u1"
    finally:
        fake.close()


def test_pause_and_volume(fake):
    p = player(fake.path)
    p.load_next("u1", "One — A")
    p.toggle_pause()
    assert p.state().status == "paused"
    p.add_volume(-5)
    assert fake.volume == 65


def test_errors_surface(fake):
    p = player(fake.path)
    with pytest.raises(MpvError):
        p.cmd(["frobnicate"])


def test_no_mpv_with_spawn_none(short_dir):
    with pytest.raises(MpvError):
        MpvPlayer({"socket": str(short_dir / "nothing.sock"), "spawn": "none"}).start()


# ---------------------------------------------------------------- a real mpv


def tone(path, secs=1.5, rate=8000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i * 0.2))) for i in range(int(secs * rate))))


@pytest.mark.skipif(shutil.which("mpv") is None, reason="mpv not installed")
def test_real_mpv(short_dir, tmp_path):
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    tone(a, 30)
    tone(b, 1.5)
    sock = str(short_dir / "real-mpv.sock")
    proc = subprocess.Popen(
        ["mpv", "--ao=null", "--idle=yes", "--no-video", "--no-terminal", "--no-config", f"--input-ipc-server={sock}"],
        stdin=subprocess.DEVNULL,
    )
    try:
        until(lambda: socket.socket(socket.AF_UNIX).connect_ex(sock) == 0)
        p = player(sock)
        p.load_next(str(a), "Long — Tone")
        st = until(lambda: (s := p.state()).title and s)  # media-title appears once the file is open
        assert st.title == "Long — Tone" and st.current == str(a)
        p.load_next(str(b), "Short — Tone")
        assert p.state().ahead == (str(b),)
        p.skip()
        until(lambda: p.state().current == str(b))
        until(lambda: p.state().status == "stopped", timeout=10)
        ends = [(e.url, e.reason) for e in p.take_ended()]
        assert ends == [(str(a), "skip"), (str(b), "natural")]
        p.load_next(str(b), "Short — Again")  # idle after the end: loading starts playback again
        assert until(lambda: p.state().title == "Short — Again")
        p.stop()
    finally:
        proc.kill()
        proc.wait(5)


def test_load_error_before_the_entry_is_listed_is_still_reported(fake):
    fake.fail_urls.add("bad://x")
    p = player(fake.path)
    p.load_next("bad://x", "T — A")
    assert Ended("bad://x", "error", "unrecognized file format") in p.take_ended()


def test_a_read_during_which_entries_end_describes_one_moment(short_dir):
    fake = MovingMpv(str(short_dir / "moving.sock"))
    try:
        p = player(fake.path)
        p.load_next("u1", "One — A")
        p.load_next("u2", "Two — B")
        fake.move_after_playlist = ["eof", "stop"]  # One ends, Two starts and is skipped mid-read
        st = p.state()
        assert (st.status, st.title, st.current, st.ahead) == ("stopped", None, None, ())
        assert [(e.url, e.reason) for e in p.take_ended()] == [("u1", "natural"), ("u2", "skip")]
    finally:
        fake.close()
