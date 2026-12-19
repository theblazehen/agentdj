"""What the speakers play: loudness and a rough tempo from the default sink's monitor (PipeWire),
used with head bobbing to tell whether the listener moves with the music. Needs numpy."""

from __future__ import annotations

import math
import statistics
import subprocess
from collections import deque
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import BaseSensor, Retention

RATE, HOP = 11025, 256


def tempo_from_onsets(onset: list[float], fps: float) -> float | None:
    """Tempo (70-180 bpm) from an onset-strength envelope by autocorrelation, with parabolic
    refinement of the best lag; None when there is no clear periodicity."""
    import numpy as np

    o = np.asarray(onset, float)
    o = o - o.mean()
    ac = np.correlate(o, o, "full")[len(o) - 1 :]
    if ac[0] <= 0:
        return None
    lo, hi = int(60 * fps / 180), int(60 * fps / 70) + 1
    i = lo + int(np.argmax(ac[lo:hi]))
    if ac[i] / ac[0] < 0.1:
        return None
    a, b, c = ac[i - 1], ac[i], ac[i + 1]
    denom = a - 2 * b + c
    lag = i + (0.5 * (a - c) / denom if denom else 0.0)
    return float(60 * fps / lag)


class PlaybackSensor(BaseSensor):
    name = "playback"
    retention: Mapping[str, Retention] = {"dbfs": "raw", "tempo": "raw"}

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.fps = RATE / HOP
        self.onset: deque[float] = deque(maxlen=int(self.fps * 6))
        self.prev: float | None = None
        self._reset()

    def _reset(self) -> None:
        self.rms_sum, self.rms_n = 0.0, 0
        self.tempos: list[float] = []

    def take(self) -> dict[str, Any]:
        with self.lock:
            rms = self.rms_sum / self.rms_n if self.rms_n else 0.0
            out = {
                "dbfs": round(20 * math.log10(rms), 1) if rms > 1e-6 else None,
                "tempo": round(statistics.median(self.tempos)) if self.tempos else None,
            }
            self._reset()
        return out

    def run(self) -> None:
        import numpy as np

        cmd = [
            "pw-record",
            "-P",
            "{ stream.capture.sink=true }",
            "--rate",
            str(RATE),
            "--channels",
            "1",
            "--format",
            "s16",
            "--raw",
            "-",
        ]
        n = HOP * 2
        while not self.stopping.is_set():
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert proc.stdout is not None
            k = 0
            while not self.stopping.is_set() and len(b := proc.stdout.read(n)) == n:
                x = np.frombuffer(b, np.int16).astype(np.float32) / 32768
                rms = float(np.sqrt(np.mean(x * x)))
                hp = np.diff(x)  # crude high-pass so drums dominate the onset envelope
                e = math.log(float(np.sqrt(np.mean(hp * hp))) + 1e-9)
                self.onset.append(max(0.0, e - self.prev) if self.prev is not None and rms > 1e-4 else 0.0)
                self.prev = e
                with self.lock:
                    self.rms_sum += rms
                    self.rms_n += 1
                k += 1
                if k % int(self.fps * 2) == 0 and len(self.onset) == self.onset.maxlen:
                    t = tempo_from_onsets(list(self.onset), self.fps)
                    if t:
                        with self.lock:
                            self.tempos.append(t)
            proc.kill()
            self.log("monitor capture ended; retrying in 10s")
            self.stopping.wait(10)
