"""Screen on/off, foreground app, charging and battery of one Android phone, over (wireless) adb.
The phone's address can move, so it is found among `adb devices` by its model name."""

from __future__ import annotations

import re
import subprocess
import time
from collections import Counter
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import BaseSensor, Retention

Sample = tuple[bool, str | None, bool | None, int | None]  # on, app, charging, battery %
QUERY = (
    "dumpsys power | grep -m1 mWakefulness=; dumpsys window | grep -m1 mCurrentFocus; "
    "dumpsys battery | grep -E 'powered:|  level:'"
)


def parse(out: str) -> Sample | None:
    if "mWakefulness" not in out:  # dropped off wifi or debugging restarted
        return None
    app = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([^/\s}]+)", out)
    level = re.search(r"level: (\d+)", out)
    powered = re.findall(r"powered: (true|false)", out)
    return (
        "Awake" in out,
        app.group(1) if app else None,
        "true" in powered if powered else None,
        int(level.group(1)) if level else None,
    )


class PhoneSensor(BaseSensor):
    name = "phone"
    retention: Mapping[str, Retention] = dict.fromkeys(("phone_on", "phone_app", "phone_chg", "phone_batt"), "raw")

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.model = self.config.get("model", "")
        self.every_s = float(self.config.get("every_s", 10))
        self.samples: list[Sample] = []
        self.serial: str | None = None
        self.next_scan = 0.0

    def take(self) -> dict[str, Any]:
        with self.lock:
            s, self.samples = self.samples, []
        apps = Counter(app for on, app, _, _ in s if on and app)
        chg = [c for _, _, c, _ in s if c is not None]
        return {
            "phone_on": round(sum(on for on, *_ in s) / len(s), 2) if s else None,
            "phone_app": apps.most_common(1)[0][0] if apps else None,
            "phone_chg": round(sum(chg) / len(chg), 2) if chg else None,  # on the charger: likely not in hand
            "phone_batt": s[-1][3] if s else None,
        }

    def _find(self) -> str | None:
        devices = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10).stdout
        for line in devices.splitlines()[1:]:
            serial, _, state = line.partition("\t")
            if state.strip() != "device":
                continue
            model = subprocess.run(
                ["adb", "-s", serial, "shell", "getprop ro.product.model"], capture_output=True, text=True, timeout=10
            ).stdout.strip()
            if not self.model or model == self.model:
                return serial
        return None

    def _poll(self) -> Sample | None:
        if self.serial is None:
            if time.time() < self.next_scan:
                return None
            self.next_scan = time.time() + 60  # rescan at most once a minute
            self.serial = self._find()
            if self.serial is None:
                return None
        out = subprocess.run(["adb", "-s", self.serial, "shell", QUERY], capture_output=True, text=True, timeout=10)
        sample = parse(out.stdout)
        if sample is None:
            self.serial = None
        return sample

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                sample = self._poll()
            except (subprocess.TimeoutExpired, OSError):
                sample = None
            if sample:
                with self.lock:
                    self.samples.append(sample)
            self.stopping.wait(self.every_s)
