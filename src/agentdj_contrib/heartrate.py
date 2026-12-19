"""Webcam heart rate (rPPG, POS method) from forehead and cheek skin colour over ~12 s, only while
the head is still. Needs the face sensor (bus topics "face.frame" and "face.landmarks") and numpy.
Noisy on ordinary webcams; estimates below an SNR threshold are reported separately as hr_any."""

from __future__ import annotations

import statistics
from collections import Counter, deque
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import BaseSensor, Retention

SNR_MIN = 0.6


def rois(pts: Any, w: int, h: int) -> list[tuple[int, int, int, int]] | None:
    """Forehead and both lower cheeks in pixels: the skin with the strongest pulse signal."""

    def px(i: int) -> tuple[float, float]:
        return pts[i].x * w, pts[i].y * h

    half = 0.035 * w
    boxes = [(px(109)[0], px(10)[1], px(338)[0], px(151)[1])]
    boxes += [(x - half, y - half, x + half, y + half) for x, y in (px(205), px(425))]
    out = []
    for x0, y0, x1, y1 in boxes:
        xa, xb = sorted((int(max(0, x0)), int(min(w, x1))))
        ya, yb = sorted((int(max(0, y0)), int(min(h, y1))))
        if xb - xa >= 4 and yb - ya >= 4:
            out.append((xa, ya, xb, yb))
    return out or None


def pos_bpm(samples: list[tuple[float, float, float, float]], fs: float) -> tuple[float, float] | None:
    """(bpm, snr) from (time, mean R, G, B) skin samples by the POS projection; None when the
    samples span less than 10 s once resampled to fs."""
    import numpy as np

    a = np.array(samples)
    tu = np.arange(a[0, 0], a[-1, 0], 1 / fs)
    if len(tu) < fs * 10:
        return None
    c = np.stack([np.interp(tu, a[:, 0], a[:, i]) for i in (1, 2, 3)])
    n, win = c.shape[1], int(1.6 * fs)
    h = np.zeros(n)
    proj = np.array([[0.0, 1, -1], [-2, 1, 1]])
    for e in range(win, n + 1):
        cw = c[:, e - win : e]
        s = proj @ (cw / cw.mean(axis=1, keepdims=True))
        hw = s[0] + s[0].std() / (s[1].std() + 1e-9) * s[1]
        h[e - win : e] += hw - hw.mean()
    x = np.arange(n)
    h -= np.polyval(np.polyfit(x, h, 2), x)
    spec = np.abs(np.fft.rfft(h * np.hanning(n), 4096)) ** 2
    f = np.fft.rfftfreq(4096, 1 / fs)
    band = (f >= 0.75) & (f <= 3.0)  # 45-180 bpm
    i = int(np.argmax(np.where(band, spec, 0)))
    near = band & ((np.abs(f - f[i]) <= 0.1) | (np.abs(f - 2 * f[i]) <= 0.1))
    snr = float(spec[near].sum() / max(spec[band & ~near].sum(), 1e-12))
    return float(f[i] * 60), snr


class HeartRateSensor(BaseSensor):
    name = "heartrate"
    retention: Mapping[str, Retention] = {"hr": "raw", "hr_any": "raw", "hr_snr": "raw", "hr_skip": "aggregated"}

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.fs = float(self.config.get("camera_fps", 24))
        self.lm_fps = int(self.config.get("landmark_fps", 8))
        self.W, self.H = int(self.config.get("width", 640)), int(self.config.get("height", 360))
        self.ppg: deque[tuple[float, float, float, float]] = deque(maxlen=int(self.fs * 12))
        self.nose: deque[float] = deque(maxlen=self.lm_fps * 2)
        self.boxes: list[tuple[int, int, int, int]] | None = None
        self.k = 0
        self.hrs: list[tuple[float, float]] = []
        self.skips: Counter[str] = Counter()

    def start(self, ctx: Any) -> None:
        self.ctx = ctx
        ctx.bus.subscribe("face.frame", self._frame)
        ctx.bus.subscribe("face.landmarks", self._landmarks)

    def _landmarks(self, now: float, frame: Any, pts: Any, bs: Any, head: Any) -> None:
        with self.lock:
            if pts is None:
                self.boxes = None
                self.ppg.clear()
                self.nose.clear()
            else:
                self.boxes = rois(pts, self.W, self.H)
                self.nose.append(pts[1].y)

    def _frame(self, now: float, frame: Any) -> None:
        import numpy as np

        with self.lock:
            boxes = self.boxes
        if boxes:
            px = np.concatenate([frame[y0:y1, x0:x1].reshape(-1, 3) for x0, y0, x1, y1 in boxes])
            self.ppg.append((now, *px.mean(axis=0)))
        self.k += 1
        if self.k % int(self.fs * 2) == 0:
            self._estimate()

    def _estimate(self) -> None:
        if len(self.ppg) < self.fs * 10:
            reason = "short"
        elif len(self.nose) < self.lm_fps or statistics.pstdev(self.nose) > 0.015:
            reason = "moving"  # motion swamps the colour signal
        else:
            res = pos_bpm(list(self.ppg), self.fs)
            if res is not None:
                with self.lock:
                    self.hrs.append(res)
                return
            reason = "span"  # frames arrived slower than the camera rate
        with self.lock:
            self.skips[reason] += 1

    def take(self) -> dict[str, Any]:
        with self.lock:
            hrs, skips, self.hrs, self.skips = self.hrs, self.skips, [], Counter()
        good = [b for b, s in hrs if s >= SNR_MIN]
        return {
            "hr": round(statistics.median(good)) if good else None,
            "hr_any": round(statistics.median(b for b, _ in hrs)) if hrs else None,
            "hr_snr": round(statistics.median(s for _, s in hrs), 2) if hrs else None,
            "hr_skip": dict(skips),
        }
