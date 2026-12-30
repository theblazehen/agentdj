"""mpv over its JSON IPC socket.

By default mpv runs as its own systemd user unit (`agentdj-mpv`), so restarting the daemon never
interrupts the music. `spawn = "child"` runs it as a child process instead, `spawn = "none"` only
connects to an mpv someone else started with `--input-ipc-server`.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import Ended, EndReason, PlayerState, Reliability

BASE_ARGS = ["--idle=yes", "--no-video", "--no-terminal", "--prefetch-playlist=yes", "--gapless-audio=yes"]
REASONS: dict[str, EndReason] = {"eof": "natural", "stop": "skip", "error": "error"}
STATE_READS = 3  # reads of the player state while entries start or end during them


class MpvError(RuntimeError):
    pass


def has_user_systemd() -> bool:
    return bool(shutil.which("systemd-run")) and (
        subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0
    )


class MpvPlayer:
    # mpv's end-file event says why each entry ended
    end_reliability: Mapping[EndReason, Reliability] = {"natural": "exact", "skip": "exact", "error": "exact"}

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        c = dict(config or {})
        self.sock_path = c.get("socket") or os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "agentdj-mpv.sock")
        self.spawn = c.get("spawn", "auto")
        self.unit = c.get("unit", "agentdj-mpv")
        self.args = [*BASE_ARGS, f"--volume={c.get('volume', 70)}", *c.get("args", [])]
        self.lock = threading.Lock()
        self.rid = 0
        self.sock: socket.socket | None = None
        self.rf: Any = None
        self.child: subprocess.Popen | None = None
        self.ended: list[Ended] = []
        self.entries: dict[int, str] = {}  # mpv playlist entry id -> filename
        # end-file events for entry ids not seen yet (a load can fail before we list the playlist)
        self.orphans: dict[int, tuple[EndReason, str]] = {}
        self.file_events = 0  # start-file and end-file events received: the playlist moved

    # -- connection

    def start(self) -> None:
        try:
            self._connect()
            return
        except OSError:
            pass
        if self.spawn == "none":
            raise MpvError(f"no mpv listening on {self.sock_path}")
        mpv = shutil.which("mpv")
        if mpv is None:
            raise MpvError("mpv is not installed, or not on the PATH")
        argv = [mpv, *self.args, f"--input-ipc-server={self.sock_path}"]
        if self.spawn == "systemd-run" or (self.spawn == "auto" and has_user_systemd()):
            # a dead leftover unit would block the name; stopping a missing unit is harmless
            subprocess.run(["systemctl", "--user", "stop", self.unit], capture_output=True)
            subprocess.run(
                ["systemd-run", "--user", f"--unit={self.unit}", "--collect", "--quiet", *argv],
                check=True,
                capture_output=True,
            )
        else:
            self.child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        for _ in range(50):
            time.sleep(0.1)
            try:
                self._connect()
                return
            except OSError:
                pass
        raise MpvError("mpv did not start")

    def _connect(self) -> None:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        s.connect(self.sock_path)
        self.sock, self.rf = s, s.makefile("rb")

    def stop(self) -> None:
        if self.sock:
            self.sock.close()
            self.sock = None
        if self.child:
            self.child.terminate()
            self.child.wait(5)
            self.child = None

    def cmd(self, command: list | dict) -> Any:
        with self.lock:
            if self.sock is None:
                self._connect()
            self.rid += 1
            assert self.sock is not None
            try:
                self.sock.sendall(json.dumps({"command": command, "request_id": self.rid}).encode() + b"\n")
                while line := self.rf.readline():
                    msg = json.loads(line)
                    if "event" in msg:
                        self._event(msg)
                        continue
                    if msg.get("request_id") != self.rid:
                        continue
                    if msg["error"] == "property unavailable":
                        return None
                    if msg["error"] != "success":
                        raise MpvError(f"mpv {command}: {msg['error']}")
                    return msg.get("data")
            except OSError as e:
                self.sock = None
                raise MpvError(f"mpv socket: {e}") from e
            self.sock = None
            raise MpvError("mpv went away")

    def _event(self, msg: dict) -> None:
        if msg["event"] in ("start-file", "end-file"):
            self.file_events += 1
        if msg["event"] != "end-file" or (reason := REASONS.get(msg.get("reason", ""))) is None:
            return
        eid, detail = msg.get("playlist_entry_id", -1), msg.get("file_error", "")
        if url := self.entries.get(eid):
            self.ended.append(Ended(url, reason, detail))
        elif eid >= 0 and len(self.orphans) < 50:
            self.orphans[eid] = (reason, detail)

    def _register(self, playlist: list[dict]) -> None:
        with self.lock:
            for e in playlist:
                if "id" in e:
                    self.entries[e["id"]] = e["filename"]
                    if o := self.orphans.pop(e["id"], None):
                        self.ended.append(Ended(e["filename"], *o))

    def get(self, prop: str) -> Any:
        return self.cmd(["get_property", prop])

    # -- Player contract

    def state(self) -> PlayerState:
        """One consistent read: mpv answers one property at a time, so the read is repeated while
        an entry starts or ends during it (the properties could describe different entries)."""
        for _ in range(STATE_READS):
            with self.lock:
                seen = self.file_events
            idle = self.get("idle-active")
            playlist = self.get("playlist") or []
            paused = not idle and self.get("pause")
            title = None if idle else self.get("media-title")
            pos = float(self.get("time-pos") or 0.0)
            length = float(self.get("duration") or 0.0)
            with self.lock:
                if self.file_events == seen:
                    break
        self._register(playlist)
        cur_i = next((i for i, e in enumerate(playlist) if e.get("current")), -1)
        current = None if idle or cur_i < 0 else playlist[cur_i]["filename"]
        return PlayerState(
            status="stopped" if idle else "paused" if paused else "playing",
            title=title,
            pos=pos,
            length=length,
            current=current,
            ahead=tuple(e["filename"] for e in playlist[cur_i + 1 :]) if current else (),
        )

    def load_next(self, url: str, title: str) -> None:
        pl = self.get("playlist") or []
        cur_i = next((i for i, e in enumerate(pl) if e.get("current")), -1)
        for i in range(len(pl) - 1, cur_i, -1):  # the previous pick (or everything, when idle)
            self.cmd(["playlist-remove", i])
        for _ in range(max(cur_i, 0)):  # entries already played
            self.cmd(["playlist-remove", 0])
        added = self.cmd(
            {"name": "loadfile", "url": url, "flags": "append-play", "options": {"force-media-title": title}}
        )
        if isinstance(added, dict) and "playlist_entry_id" in added:  # mpv >= 0.38 says which entry it added
            self._register([{"id": added["playlist_entry_id"], "filename": url}])
        if self.get("idle-active"):  # a skip past the last entry leaves mpv idle; append-play won't restart it
            self.cmd(["playlist-play-index", (self.get("playlist-count") or 1) - 1])
        self._register(self.get("playlist") or [])

    def take_ended(self) -> list[Ended]:
        with self.lock:
            out, self.ended = self.ended, []
        return out

    def skip(self) -> None:
        self.cmd(["playlist-next", "force"])

    def toggle_pause(self) -> None:
        self.cmd(["cycle", "pause"])

    def add_volume(self, delta: int) -> None:
        self.cmd(["add", "volume", delta])

    def get_volume(self) -> float | None:
        return self.cmd(["get_property", "volume"])
