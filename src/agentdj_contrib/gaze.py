"""Where on the screens the listener looks (Hyprland, multi-monitor). Needs the face sensor and
the input sensor, the [face] extra, and the MobileOne gaze ONNX model.

Calibrated implicitly: people look at what they click, so each left click pairs the face's gaze
features with the cursor position, and a ridge regression maps features to desktop coordinates.
Monitor-level accuracy, not pixels. Calibration samples (features + cursor position, no images)
are kept in the store so the fit survives restarts.
"""

from __future__ import annotations

import time
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from typing import Any

from agentdj.models import model_path
from agentdj.plugins import BaseSensor, Poll, Retention
from agentdj.sensors.face import crop
from agentdj.sensors.window import hypr


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


class Ridge:
    """Ridge regression from gaze features to desktop (x, y), refit every 10 new samples, with a
    5-fold cross-validated median error for the log."""

    MIN, KEEP = 25, 600

    def __init__(self, samples: Sequence[Mapping[str, Any]] = ()) -> None:
        self.samples = list(samples)[-self.KEEP :]
        self.model: tuple[Any, Any, Any] | None = None
        self.err: float | None = None
        self.new = 0  # samples added since the last fit (the window itself stops growing at KEEP)
        self.fit()

    def add(self, s: Mapping[str, Any]) -> bool:
        self.samples = [*self.samples, s][-self.KEEP :]
        self.new += 1
        if self.new >= 10:
            return self.fit()
        return False

    def fit(self) -> bool:
        import numpy as np

        n = len(self.samples)
        if n < self.MIN:
            return False
        X = np.array([s["f"] for s in self.samples], float)
        Y = np.array([[s["x"], s["y"]] for s in self.samples], float)
        mu, sd = X.mean(0), X.std(0) + 1e-6
        Z = np.hstack([(X - mu) / sd, np.ones((n, 1))])

        def solve(z: Any, y: Any) -> Any:
            return np.linalg.solve(z.T @ z + np.eye(z.shape[1]), z.T @ y)

        fold = np.arange(n) % 5
        errs = [
            np.linalg.norm(Z[fold == k] @ solve(Z[fold != k], Y[fold != k]) - Y[fold == k], axis=1) for k in range(5)
        ]
        self.err = float(np.median(np.concatenate(errs)))
        self.model, self.new = (mu, sd, solve(Z, Y)), 0
        return True

    def predict(self, feat: Sequence[float]) -> tuple[float, float] | None:
        import numpy as np

        if (m := self.model) is None:
            return None
        mu, sd, w = m
        x, y = np.append((np.asarray(feat) - mu) / sd, 1.0) @ w
        return float(x), float(y)


def where(pts: list[tuple[float, float]], mons: list[dict], clients: list[dict]) -> tuple[dict, dict]:
    """Shares of gaze points per monitor and per visible window class."""
    if not pts:
        return {}, {}
    # named workspaces have no numeric id, so match by name
    shown = {m[w]["name"] for m in mons for w in ("activeWorkspace", "specialWorkspace") if w in m} - {""}
    wins = [c for c in clients if c["workspace"]["name"] in shown and not c.get("hidden")]

    def inside(x: float, y: float, at: Sequence[float], size: Sequence[float]) -> bool:
        return at[0] <= x < at[0] + size[0] and at[1] <= y < at[1] + size[1]

    mon: Counter[str] = Counter()
    win: Counter[str] = Counter()
    for x, y in pts:
        mon[
            next((m["name"] for m in mons if inside(x, y, [m["x"], m["y"]], [m["width"], m["height"]])), "off-screen")
        ] += 1
        if w := next((c["class"] for c in wins if inside(x, y, c["at"], c["size"])), None):
            win[w] += 1
    n = len(pts)
    return {k: r(v / n) for k, v in mon.most_common(3)}, {k: r(v / n) for k, v in win.most_common(3)}


class GazeSensor(BaseSensor):
    name = "gaze"
    retention: Mapping[str, Retention] = dict.fromkeys(("gaze_yaw", "gaze_pitch", "gaze_mon", "gaze_win"), "raw")

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.models = self.config.get("models")
        self.W, self.H = int(self.config.get("width", 640)), int(self.config.get("height", 360))
        self.every = int(self.config.get("every", 4))  # landmark frames per gaze estimate (8 fps -> 2 Hz)
        self.sess: Any = None
        self.ridge = Ridge()
        self.hist: deque[tuple[float, list[float]]] = deque(maxlen=20)  # (time, gaze features), ~10 s
        self.clicks: deque[float] = deque(maxlen=50)
        self.k = 0
        self.ang: list[tuple[float, float]] = []
        self.pts: list[tuple[float, float]] = []

    def start(self, ctx: Any) -> None:
        import onnxruntime as ort

        self.ctx = ctx
        self.ridge = Ridge(ctx.calib("gaze", Ridge.KEEP))
        so = ort.SessionOptions()
        so.intra_op_num_threads = so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(
            model_path("mobileone_s0_gaze.onnx", self.models), so, providers=["CPUExecutionProvider"]
        )
        ctx.bus.subscribe("click", self._click)
        ctx.bus.subscribe("face.landmarks", self._landmarks)

    def _click(self, t: float) -> None:
        with self.lock:
            self.clicks.append(t)

    def _landmarks(self, now: float, frame: Any, pts: Any, bs: Mapping[str, float] | None, head: Any) -> None:
        """MobileOne gaze angles (Gaze360), head pose and position, iris position inside each eye, and
        the eye-direction blendshapes."""
        import numpy as np

        self.k += 1
        if (
            pts is None
            or bs is None
            or self.k % self.every
            or (img := crop(frame, pts, self.W, self.H, 448, 0.15)) is None
        ):
            return

        def angle(logits: Any) -> float:  # 90 bins of 4 degrees from -180
            p = np.exp(logits[0] - logits[0].max())
            return float((p / p.sum() * np.arange(90)).sum() * 4 - 180)

        def iris(c: int, a: int, b: int, top: int, bot: int) -> tuple[float, float]:
            w, h = (pts[b].x - pts[a].x) or 1e-6, (pts[bot].y - pts[top].y) or 1e-6
            return (pts[c].x - pts[a].x) / w, (pts[c].y - pts[top].y) / h

        gy, gp = (angle(o) for o in self.sess.run(None, {"input": img}))
        eyes = [bs[f"eyeLook{d}{s}"] for d in ("In", "Out", "Up", "Down") for s in ("Left", "Right")]
        # plain floats: landmarks and head pose arrive as NumPy float32, which JSON cannot store
        feat = [float(v) for v in (gy, gp, *head, *iris(468, 33, 133, 159, 145), *iris(473, 362, 263, 386, 374), *eyes)]
        pred = self.ridge.predict(feat)
        with self.lock:
            self.hist.append((now, feat))
            self.ang.append((gy, gp))
            if pred:
                self.pts.append(pred)

    def poll(self, now: float) -> Poll:
        """Pair each recent left click with the gaze features from the same moment and the cursor
        position (read up to a second later; the pointer rarely moves right after a click)."""
        with self.lock:
            clicks = [t for t in self.clicks if now - t < 1.5]
            self.clicks.clear()
            hist = list(self.hist)
        if clicks and hist:
            try:
                cur = hypr("j/cursorpos")
            except (OSError, ValueError):
                return Poll()
            for t in clicks:
                ht, feat = min(hist, key=lambda h: abs(h[0] - t))
                if abs(ht - t) < 0.5:
                    s = {"t": round(time.time()), "f": [round(float(v), 4) for v in feat], "x": cur["x"], "y": cur["y"]}
                    if self.ctx:
                        self.ctx.record("calib.gaze", s)
                    if self.ridge.add(s):
                        self.log(f"fitted on {len(self.ridge.samples)} clicks, median error {self.ridge.err:.0f}px")
        return Poll()

    def take(self) -> dict[str, Any]:
        with self.lock:
            ang, pts, self.ang, self.pts = self.ang, self.pts, [], []
        try:
            mon, win = where(pts, hypr("j/monitors"), hypr("j/clients")) if pts else ({}, {})
        except (OSError, ValueError):
            mon, win = {}, {}
        return {
            "gaze_yaw": r(sum(a for a, _ in ang) / len(ang), 1) if ang else None,
            "gaze_pitch": r(sum(b for _, b in ang) / len(ang), 1) if ang else None,
            "gaze_mon": mon,
            "gaze_win": win,
        }
