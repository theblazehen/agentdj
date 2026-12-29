"""Focused window on Hyprland, from its event socket (socket2): time per window class, focus
switches and, with `include_titles`, time per window title. Titles are kept per bucket only for the
retention window; the per-play top titles outlive them in the play summary, which wakes the agent."""

from __future__ import annotations

import glob
import json
import os
import socket
import time
from collections import Counter
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import BaseSensor, Retention


def hypr_socket(name: str) -> str:
    found = glob.glob(f"{os.environ.get('XDG_RUNTIME_DIR', '/tmp')}/hypr/*/{name}")
    if not found:
        raise OSError(f"no Hyprland {name}")
    return found[0]


def hypr(cmd: str) -> Any:
    """One Hyprland IPC request such as "j/cursorpos" or "j/clients"."""
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(5)
        s.connect(hypr_socket(".socket.sock"))
        s.sendall(cmd.encode())
        raw = b""
        while chunk := s.recv(65536):
            raw += chunk
    finally:
        s.close()
    return json.loads(raw)


class WindowSensor(BaseSensor):
    name = "window"
    retention: Mapping[str, Retention] = {"switches": "raw", "win": "raw", "titles": "aggregated"}

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.addr, self.cls, self.title = "", "?", ""
        self.switches = 0
        self.mark = time.time()
        self.time_cls: Counter[str] = Counter()
        self.time_title: Counter[str] = Counter()

    def _account(self, now: float) -> None:
        dt, self.mark = now - self.mark, now
        self.time_cls[self.cls] += dt
        if self.config.get("include_titles"):
            self.time_title[f"{self.cls}: {self.title[:70]}"] += dt

    def take(self) -> dict[str, Any]:
        with self.lock:
            self._account(time.time())
            out = {
                "switches": self.switches,
                "win": {k: round(v, 1) for k, v in self.time_cls.items()},
                "titles": {k: round(v, 1) for k, v in self.time_title.most_common(2)},
            }
            self.switches, self.time_cls, self.time_title = 0, Counter(), Counter()
        return out

    def event(self, line: str, now: float) -> None:
        """One socket2 line, e.g. "activewindow>>firefox,Some page"."""
        ev, _, payload = line.rstrip("\n").partition(">>")
        with self.lock:
            if ev == "activewindow":
                cls, _, title = payload.partition(",")
                if (cls or "?", title) != (self.cls, self.title):
                    self._account(now)
                    self.cls, self.title = cls or "?", title
            elif ev == "activewindowv2":
                if payload != self.addr:
                    self.switches += 1
                self.addr = payload
            elif ev == "windowtitlev2":
                addr, _, title = payload.partition(",")
                if addr == self.addr and title != self.title:
                    self._account(now)
                    self.title = title

    def run(self) -> None:
        try:
            w = hypr("j/activewindow")
            with self.lock:
                self.addr = w.get("address", "").removeprefix("0x")
                self.cls, self.title = w.get("class") or "?", w.get("title", "")
        except (OSError, ValueError) as e:
            self.log(f"initial window unknown: {e}")
        said = ""
        while not self.stopping.is_set():
            try:
                s = socket.socket(socket.AF_UNIX)
                s.connect(hypr_socket(".socket2.sock"))
                for line in s.makefile("r", encoding="utf-8", errors="replace"):
                    self.event(line, time.time())
                    if self.stopping.is_set():
                        break
            except OSError as e:
                if str(e) != said:  # once per cause: there may never be a Hyprland to connect to
                    self.log(f"{e}; will keep trying")
                said = str(e)
                self.stopping.wait(5)
