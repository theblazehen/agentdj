"""What the desk microphone hears, as YAMNet sound-class scores (speech, laughter, singing,
typing, music) and level. Scores only; no audio is kept. The speakers' music is audible too, so
"music" stays high while something plays. Needs the [audio] extra and PipeWire's pw-record."""

from __future__ import annotations

import math
import subprocess
from collections import Counter
from collections.abc import Mapping
from typing import Any

from agentdj.models import import_mediapipe_tasks, model_path
from agentdj.plugins import BaseSensor, Retention

RATE = 16000
LABELS = {
    "speech": ("Speech", "Conversation", "Narration, monologue"),
    "laugh": ("Laughter", "Giggle", "Chuckle, chortle", "Snicker"),
    "sing": ("Singing", "Humming", "Whistling"),
    "typing": ("Typing", "Computer keyboard"),
    "music": ("Music",),
}


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


class MicSensor(BaseSensor):
    name = "mic"
    retention: Mapping[str, Retention] = {
        "mic_db": "raw",
        **{f"room_{k}": "raw" for k in LABELS},
        "room_top": "raw",
    }

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self.models = self.config.get("models")
        self.source = self.config.get("source")  # PipeWire node; default source when unset
        self._reset()

    def _reset(self) -> None:
        self.n, self.power = 0, 0.0
        self.sums = dict.fromkeys(LABELS, 0.0)
        self.top: Counter[str] = Counter()

    def take(self) -> dict[str, Any]:
        with self.lock:
            n = self.n
            out = {
                "mic_db": r(10 * math.log10(self.power / n), 1) if n and self.power > 0 else None,
                **{f"room_{k}": (r(v / n) if n else None) for k, v in self.sums.items()},
                "room_top": self.top.most_common(1)[0][0] if self.top else None,
            }
            self._reset()
        return out

    def add(self, scores: Mapping[str, float], power: float) -> None:
        """One classified second: YAMNet class -> score, and mean signal power."""
        with self.lock:
            self.n += 1
            self.power += power
            for k, names in LABELS.items():
                self.sums[k] += max(scores.get(n, 0.0) for n in names)
            if scores:
                self.top[max(scores, key=lambda k: scores[k])] += 1

    def run(self) -> None:
        import_mediapipe_tasks()
        import numpy as np
        from mediapipe.tasks.python import BaseOptions
        from mediapipe.tasks.python import audio as mpa
        from mediapipe.tasks.python.components.containers import audio_data

        clf = mpa.AudioClassifier.create_from_options(
            mpa.AudioClassifierOptions(
                base_options=BaseOptions(model_asset_path=model_path("yamnet.tflite", self.models)),
                running_mode=mpa.RunningMode.AUDIO_CLIPS,
            )
        )
        cmd = ["pw-record", "--rate", str(RATE), "--channels", "1", "--format", "f32", "--raw", "-"]
        if self.source:
            cmd[1:1] = ["--target", self.source]
        size = RATE * 4  # one second
        while not self.stopping.is_set():
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert proc.stdout is not None
            while not self.stopping.is_set() and len(b := proc.stdout.read(size)) == size:
                x = np.frombuffer(b, np.float32)
                res = clf.classify(audio_data.AudioData.create_from_array(x.astype(np.float64), RATE))
                for window in res:
                    scores = {c.category_name: c.score for c in window.classifications[0].categories}
                    self.add(scores, float(np.mean(x * x)))
            proc.kill()
            self.log("capture ended; retrying in 10s")
            self.stopping.wait(10)
