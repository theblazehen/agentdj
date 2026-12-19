"""Webcam: mediapipe face landmarks and blendshapes, head pose, HSEmotion valence/arousal and
emotions, pose landmarks for posture (neck height, hand at face), blinks and head bobbing.
Frames stay in memory; only derived numbers leave this module. Needs the [face] extra.

Other sensors can subscribe on the bus to "face.frame" (t, rgb frame) for every camera frame and
"face.landmarks" (t, rgb frame, landmarks or None, blendshapes, head pose) at the landmark rate.
"""

from __future__ import annotations

import math
import statistics
import subprocess
import time
from collections import Counter, deque
from collections.abc import Mapping
from typing import Any

from agentdj.models import import_mediapipe_tasks, model_path
from agentdj.plugins import BaseSensor, Poll, Retention

BLEND = {
    "smile": ("mouthSmileLeft", "mouthSmileRight"),
    "frown": ("browDownLeft", "browDownRight"),
    "browup": ("browInnerUp",),
    "jaw": ("jawOpen",),
    "lookdown": ("eyeLookDownLeft", "eyeLookDownRight"),  # eyes down: phone, notes, keyboard
    "squint": ("eyeSquintLeft", "eyeSquintRight"),
}
EMOTIONS = ("anger", "contempt", "disgust", "fear", "happy", "neutral", "sad", "surprise")  # HSEmotion's order


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


def bob_score(t: list[float], y: list[float]) -> tuple[float, float | None] | None:
    """Periodic vertical head motion in 0.7-3.2 Hz from nose heights over time: (peak share of
    spectral power, peak frequency in Hz when the score is over 0.35)."""
    import numpy as np

    ta, ya = np.asarray(t) - t[0], np.asarray(y)
    ya = ya - np.polyval(np.polyfit(ta, ya, 1), ta)
    spec = np.abs(np.fft.rfft(ya * np.hanning(len(ya)))) ** 2
    f = np.fft.rfftfreq(len(ya), ta[-1] / (len(ta) - 1))
    total = spec[1:].sum()
    if total <= 0:
        return None
    band = (f >= 0.7) & (f <= 3.2)
    i = int(np.argmax(np.where(band, spec, 0)))
    score = float(spec[i] / total) if ya.std() > 0.0025 else 0.0
    return score, (float(f[i]) if score > 0.35 else None)


def crop(frame: Any, pts: Any, w: int, h: int, size: int, margin: float) -> Any:
    """Face crop from the landmark bounding box, resized and ImageNet-normalized, as NCHW."""
    import cv2
    import numpy as np

    xs, ys = [p.x * w for p in pts], [p.y * h for p in pts]
    m = margin * (max(xs) - min(xs))
    xa, xb = int(max(0, min(xs) - m)), int(min(w, max(xs) + m))
    ya, yb = int(max(0, min(ys) - m)), int(min(h, max(ys) + m))
    if xb - xa < 32 or yb - ya < 32:
        return None
    img = cv2.resize(frame[ya:yb, xa:xb], (size, size)).astype(np.float32) / 255
    img = (img - (0.485, 0.456, 0.406)) / (0.229, 0.224, 0.225)
    return img.transpose(2, 0, 1)[None].astype(np.float32)


class FaceSensor(BaseSensor):
    name = "face"
    retention: Mapping[str, Retention] = {
        **dict.fromkeys(
            (
                "face",
                *BLEND,
                "yaw",
                "pitch",
                "near",
                "others",
                "light",
                "valence",
                "arousal",
                "emotion",
                "body",
                "neck",
                "hand_face",
                "blinks",
                "bob",
                "bob_bpm",
            ),
            "raw",
        ),
        "bs": "aggregated",  # all 52 blendshapes, for later analysis
    }

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        c = self.config
        self.device = c.get("device", "/dev/video0")
        self.models = c.get("models")
        self.W, self.H = int(c.get("width", 640)), int(c.get("height", 360))
        self.cam_fps = int(c.get("camera_fps", 24))  # heart rate needs every frame
        self.fps = int(c.get("landmark_fps", 8))
        self.ok = False
        self.present = False
        self.absent_since: float | None = None
        self.eyes_closed = False
        self.nose: deque[tuple[float, float]] = deque(maxlen=self.fps * 8)
        self.proc: subprocess.Popen | None = None  # the webcam stream
        self._reset()

    def _reset(self) -> None:
        self.frames = self.face_frames = self.blinks = self.others = 0
        self.sums = dict.fromkeys((*BLEND, "yaw", "pitch", "near"), 0.0)
        self.bs: Counter[str] = Counter()
        self.light = 0.0
        self.bobs: list[float] = []
        self.bob_hz: list[float] = []
        self.emo, self.va, self.emo_n = [0.0] * 8, [0.0, 0.0], 0
        self.pose_n = self.body = self.hand_face = 0
        self.neck = 0.0

    def take(self) -> dict[str, Any]:
        with self.lock:
            n, en, body = self.face_frames, self.emo_n, self.body
            out = {
                "face": r(n / self.frames) if self.frames else None,
                **{k: (r(v / n, 3) if n else None) for k, v in self.sums.items()},
                "others": r(self.others / n) if n else None,  # share of face frames with a second face
                "light": r(self.light / self.frames, 0) if self.frames else None,  # mean pixel value 0-255
                "valence": r(self.va[0] / en) if en else None,  # HSEmotion, about -1..1
                "arousal": r(self.va[1] / en) if en else None,
                "emotion": {e: r(p / en) for e, p in zip(EMOTIONS, self.emo, strict=True)} if en else None,
                "body": r(body / self.pose_n) if self.pose_n else None,  # shoulders visible
                "neck": r(self.neck / body) if body else None,  # nose above shoulders, in shoulder widths
                "hand_face": r(self.hand_face / body) if body else None,
                "blinks": self.blinks,
                "bob": r(sum(self.bobs) / len(self.bobs)) if self.bobs else None,
                "bob_bpm": r(statistics.median(self.bob_hz) * 60, 0) if self.bob_hz else None,
                "bs": {k: r(v / n, 3) for k, v in self.bs.items()} if n else None,
            }
            self._reset()
        return out

    def poll(self, now: float) -> Poll:
        return Poll(live={"camera_ok": self.ok, "present": self.present, "absent_since": self.absent_since})

    def _emotion(self, sess: Any, frame: Any, pts: Any) -> None:
        import numpy as np

        if (img := crop(frame, pts, self.W, self.H, 224, 0.1)) is None:
            return
        out = sess.run(None, {"input": img})[0][0]
        p = np.exp(out[:8] - out[:8].max())
        p = p / p.sum()
        with self.lock:
            self.emo = [a + float(b) for a, b in zip(self.emo, p, strict=True)]
            self.va = [self.va[0] + float(out[8]), self.va[1] + float(out[9])]
            self.emo_n += 1

    def _pose(self, pose: Any, image: Any, ts: int) -> None:
        """Posture from the pose landmarker: shoulders visible, head height over the shoulders
        (drops when slouching or leaning into the screen) and a hand at the face."""
        import numpy as np

        res = pose.detect_for_video(image, ts)
        with self.lock:
            self.pose_n += 1
            lm = res.pose_landmarks[0] if res.pose_landmarks else None
            if lm is None or min(lm[11].visibility, lm[12].visibility) < 0.5:
                return
            self.body += 1

            def px(i: int) -> Any:
                return np.array([lm[i].x * self.W, lm[i].y * self.H])

            sw = float(np.linalg.norm(px(11) - px(12))) or 1.0
            self.neck += ((px(11)[1] + px(12)[1]) / 2 - px(0)[1]) / sw
            wrists = [w for w in (15, 16) if lm[w].visibility > 0.3]
            self.hand_face += any(np.linalg.norm(px(w) - px(0)) < 0.6 * sw for w in wrists)

    def _run_guarded(self) -> None:
        """However the loop ends, the webcam is released and the camera no longer counts as
        working, so presence is not read from a stale frame."""
        try:
            super()._run_guarded()
        finally:
            self.ok = False
            if self.proc is not None:
                self.proc.kill()

    def run(self) -> None:
        import_mediapipe_tasks()
        import mediapipe as mp
        import numpy as np
        import onnxruntime as ort
        from mediapipe.tasks.python import BaseOptions, vision

        lm = vision.FaceLandmarker.create_from_options(
            vision.FaceLandmarkerOptions(
                base_options=BaseOptions(model_asset_path=model_path("face_landmarker.task", self.models)),
                running_mode=vision.RunningMode.VIDEO,
                num_faces=3,  # the biggest (nearest) face is the listener's; more mean company
                output_face_blendshapes=True,
                output_facial_transformation_matrixes=True,
            )
        )
        pose = vision.PoseLandmarker.create_from_options(
            vision.PoseLandmarkerOptions(
                base_options=BaseOptions(model_asset_path=model_path("pose_landmarker_lite.task", self.models)),
                running_mode=vision.RunningMode.VIDEO,
            )
        )
        so = ort.SessionOptions()
        so.intra_op_num_threads = so.inter_op_num_threads = 1
        emo = ort.InferenceSession(
            model_path("enet_b0_8_va_mtl.onnx", self.models), so, providers=["CPUExecutionProvider"]
        )
        cmd = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "v4l2",
            "-input_format",
            "mjpeg",
            "-video_size",
            f"{self.W}x{self.H}",
            "-i",
            self.device,
            "-vf",
            f"fps={self.cam_fps},scale={self.W}:{self.H}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
        size, every = self.W * self.H * 3, max(1, self.cam_fps // self.fps)
        bus = self.ctx.bus if self.ctx else None
        while not self.stopping.is_set():
            proc = self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
            assert proc.stdout is not None
            k = 0
            while not self.stopping.is_set() and len(buf := proc.stdout.read(size)) == size:
                self.ok = True
                now = time.time()
                frame = np.frombuffer(buf, np.uint8).reshape(self.H, self.W, 3)
                k += 1
                if bus:
                    bus.publish("face.frame", now, frame)
                if k % every:
                    continue
                i_lm = k // every
                ts = int(time.monotonic() * 1000)
                image = mp.Image(image_format=mp.ImageFormat.SRGB, data=frame)
                res = lm.detect_for_video(image, ts)
                pts = bs = head = None
                with self.lock:
                    self.frames += 1
                    self.light += float(frame[::8, ::8].mean())
                    if res.face_landmarks:
                        faces = res.face_landmarks
                        j = max(range(len(faces)), key=lambda f: abs(faces[f][33].x - faces[f][263].x))
                        pts = faces[j]
                        self.face_frames += 1
                        self.others += len(faces) > 1
                        self.present, self.absent_since = True, None
                        bs = {c.category_name: c.score for c in res.face_blendshapes[j]}
                        self.bs.update(bs)
                        for key, names in BLEND.items():
                            self.sums[key] += sum(bs[n] for n in names) / len(names)
                        self.sums["near"] += abs(pts[33].x - pts[263].x) * self.W  # eye-corner span: leaning in
                        closed = (bs["eyeBlinkLeft"] + bs["eyeBlinkRight"]) / 2 > 0.5
                        self.blinks += closed and not self.eyes_closed
                        self.eyes_closed = closed
                        rot = np.array(res.facial_transformation_matrixes[j])
                        hyaw = math.degrees(math.atan2(rot[0, 2], rot[2, 2]))
                        hpitch = math.degrees(math.asin(max(-1.0, min(1.0, -rot[1, 2]))))
                        self.sums["yaw"] += hyaw
                        self.sums["pitch"] += hpitch
                        head = (hyaw, hpitch, *rot[:3, 3])
                        self.nose.append((now, pts[1].y))
                    else:
                        self.nose.clear()
                        if self.present or self.absent_since is None:
                            self.absent_since = now
                        self.present = False
                    if i_lm % self.fps == 0 and len(self.nose) >= self.fps * 6:
                        b = bob_score([a for a, _ in self.nose], [y for _, y in self.nose])
                        if b:
                            self.bobs.append(b[0])
                            if b[1] is not None:
                                self.bob_hz.append(b[1])
                if bus:
                    bus.publish("face.landmarks", now, frame, pts, bs, head)
                if pts is not None and i_lm % self.fps == 0:  # 1 Hz
                    self._emotion(emo, frame, pts)
                if i_lm % max(1, self.fps // 2) == 0:  # 2 Hz
                    self._pose(pose, image, ts)
            self.ok = False
            proc.kill()
            self.log("webcam stream ended (busy or unplugged?); retrying in 30s")
            self.stopping.wait(30)
