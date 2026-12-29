"""Keyboard and mouse activity from evdev (/dev/input/event*; needs read access, e.g. the input
group). Counts key presses, backspaces, clicks, seconds with pointer motion, pointer travel and
inter-key timing. Characters typed (US layout) go only to the in-memory typing tap."""

from __future__ import annotations

import os
import re
import select
import statistics
import struct
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agentdj.plugins import BaseSensor, Poll, Retention

EV_FMT = "llHHi"
EV_SIZE = struct.calcsize(EV_FMT)
EV_KEY, EV_REL = 1, 2
BACKSPACE, BTN_LEFT = 14, 272
CHARS = {  # evdev key code -> (plain, shifted)
    **dict(zip(range(2, 14), zip("1234567890-=", "!@#$%^&*()_+", strict=True), strict=True)),
    **{c: (k, k.upper()) for c, k in zip(range(16, 26), "qwertyuiop", strict=True)},
    **{c: (k, k.upper()) for c, k in zip(range(30, 39), "asdfghjkl", strict=True)},
    **{c: (k, k.upper()) for c, k in zip(range(44, 51), "zxcvbnm", strict=True)},
    26: ("[", "{"),
    27: ("]", "}"),
    39: (";", ":"),
    40: ("'", '"'),
    41: ("`", "~"),
    43: ("\\", "|"),
    51: (",", "<"),
    52: (".", ">"),
    53: ("/", "?"),
    57: (" ", " "),
    28: ("\n", "\n"),
    15: ("\t", "\t"),
}
SHIFT, MODS = {42, 54}, {29, 97, 56, 100, 125, 126}  # ctrl/alt/meta held: a shortcut, not text
# Not typing: key injectors (Yubikey OTP, snippet expanders), buttons, controllers
DEFAULT_IGNORE = r"Yubico|Power Button|Sound Device|vicinae|DualSense|Controller"


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


def devices(text: str, ignore: str = DEFAULT_IGNORE) -> dict[str, str]:
    """/dev/input/eventN -> "kbd" | "mouse", from /proc/bus/input/devices. A remapper such as keyd
    grabs the physical devices and re-emits through virtual ones, which must be read too; a grabbed
    device stays silent, so nothing is counted twice."""
    found: dict[str, str] = {}
    skip = re.compile(ignore, re.I) if ignore else None
    for block in text.split("\n\n"):
        name = re.search(r'^N: Name="(.*)"', block, re.M)
        handlers = re.search(r"^H: Handlers=(.*)$", block, re.M)
        event = handlers and re.search(r"\bevent\d+\b", handlers.group(1))
        if not (name and handlers and event) or (skip and skip.search(name.group(1))):
            continue
        words = handlers.group(1).split()
        kind = "mouse" if any(w.startswith("mouse") for w in words) else "kbd" if "kbd" in words else None
        if kind:
            found[f"/dev/input/{event.group(0)}"] = kind
    return found


class InputSensor(BaseSensor):
    name = "input"
    retention: Mapping[str, Retention] = dict.fromkeys(
        ("keys", "bksp", "clicks", "mouse_s", "mouse_px", "iki_ms", "iki_cv", "pauses"), "raw"
    )

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.ignore = self.config.get("ignore", DEFAULT_IGNORE)
        self.keys = self.clicks = self.pauses = self.bksp = self.mouse_px = 0
        self.mouse_secs: set[int] = set()
        self.last_input = time.time()
        self.last_key: float | None = None
        self.ikis: list[float] = []  # seconds between key presses inside a typing burst
        self.held: set[int] = set()

    def take(self) -> dict[str, Any]:
        with self.lock:
            ik = self.ikis
            out = {
                "keys": self.keys,
                "bksp": self.bksp,
                "clicks": self.clicks,
                "mouse_s": len(self.mouse_secs),
                "mouse_px": self.mouse_px,  # pointer travel in device units
                "iki_ms": r(statistics.median(ik) * 1000, 0) if len(ik) >= 5 else None,
                "iki_cv": r(statistics.pstdev(ik) / statistics.fmean(ik)) if len(ik) >= 5 else None,
                "pauses": self.pauses,  # 2-30 s gaps between key presses: thinking/reading breaks
            }
            self.keys = self.clicks = self.pauses = self.bksp = self.mouse_px = 0
            self.mouse_secs = set()
            self.ikis = []
        return out

    def poll(self, now: float) -> Poll:
        return Poll(live={"last_input": self.last_input})

    def feed(self, kind: str, data: bytes, now: float) -> None:
        """Process raw input_event structs read from one device."""
        typed: list[str | None] = []  # characters, None = backspace
        clicks: list[float] = []
        with self.lock:
            for off in range(0, len(data) - EV_SIZE + 1, EV_SIZE):
                sec, usec, typ, code, val = struct.unpack_from(EV_FMT, data, off)
                t = sec + usec / 1e6
                if typ == EV_KEY and kind == "kbd":
                    if code in SHIFT or code in MODS:
                        (self.held.add if val else self.held.discard)(code)
                    elif val and not self.held & MODS:
                        if code == BACKSPACE:
                            typed.append(None)
                        elif code in CHARS:
                            typed.append(CHARS[code][bool(self.held & SHIFT)])
                if typ == EV_KEY and val == 1:
                    if kind == "kbd":
                        self.keys += 1
                        self.bksp += code == BACKSPACE
                        if self.last_key is not None:
                            gap = t - self.last_key
                            if gap < 2:
                                self.ikis.append(gap)
                            elif gap < 30:
                                self.pauses += 1
                        self.last_key = t
                    else:
                        self.clicks += 1
                        if code == BTN_LEFT:
                            clicks.append(t)
                    self.last_input = now
                elif typ == EV_REL and kind == "mouse":
                    self.mouse_secs.add(int(now))
                    if code in (0, 1):  # REL_X, REL_Y; not the wheel
                        self.mouse_px += abs(val)
                    self.last_input = now
        if self.ctx:
            for ch in typed:
                self.ctx.typing.backspace() if ch is None else self.ctx.typing.put(ch)
            for t in clicks:
                self.ctx.bus.publish("click", t)

    def run(self) -> None:
        fds: dict[int, str] = {}
        denied = 0
        for p, kind in devices(Path("/proc/bus/input/devices").read_text(), self.ignore).items():
            try:
                fds[os.open(p, os.O_RDONLY | os.O_NONBLOCK)] = kind
            except PermissionError:
                denied += 1
            except OSError as e:
                self.log(f"cannot open {p}: {e}")
        if denied:
            self.log(f"no permission to read {denied} input devices; that needs the `input` group")
        try:
            while fds and not self.stopping.is_set():
                ready, _, _ = select.select(list(fds), [], [], 1)
                for fd in ready:
                    try:
                        data = os.read(fd, EV_SIZE * 64)
                    except BlockingIOError:
                        continue
                    except OSError:
                        os.close(fd)
                        del fds[fd]
                        continue
                    self.feed(fds[fd], data, time.time())
        finally:
            for fd in fds:
                os.close(fd)
