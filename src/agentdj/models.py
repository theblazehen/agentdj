"""Model files for the sensors, fetched on first use into the configured models directory."""

from __future__ import annotations

import hashlib
import os
import threading
import urllib.request
from pathlib import Path

DEFAULT_DIR = os.path.expanduser(os.path.join(os.environ.get("XDG_DATA_HOME", "~/.local/share"), "agentdj", "models"))

MODELS = {  # file name -> (URL, SHA-256)
    "face_landmarker.task": (
        "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task",
        "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff",
    ),
    "pose_landmarker_lite.task": (
        "https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task",
        "59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a",
    ),
    "yamnet.tflite": (
        "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite",
        "4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf",
    ),
    # HSEmotion (EfficientNet-B0, AffectNet): 8 emotions + valence + arousal from a face crop
    "enet_b0_8_va_mtl.onnx": (
        "https://github.com/av-savchenko/face-emotion-recognition/raw/8de2d590c5d6174cd6c381848db64da54daff46f/models/affectnet_emotions/onnx/enet_b0_8_va_mtl.onnx",
        "c43e056ad388d4a8dc911832b8291435b2af537f967e5870ebd731574ec7e812",
    ),
    # gaze yaw/pitch from a face crop (MobileOne-S0 trained on Gaze360), yakhyo/gaze-estimation
    "mobileone_s0_gaze.onnx": (
        "https://github.com/yakhyo/gaze-estimation/releases/download/weights/mobileone_s0_gaze.onnx",
        "8b4fdc4e3da44733c9a82e7776b411e4a39f94e8e285aee0fc85a548a55f7d9f",
    ),
}


def model_path(name: str, directory: str | None = None) -> str:
    p = Path(directory or DEFAULT_DIR) / name
    if not p.exists():
        url, sha = MODELS[name]
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".part")
        urllib.request.urlretrieve(url, tmp)
        if (got := hashlib.sha256(tmp.read_bytes()).hexdigest()) != sha:
            tmp.unlink()
            raise RuntimeError(f"{name}: the downloaded file has SHA-256 {got}, expected {sha}")
        tmp.replace(p)
    return str(p)


_MEDIAPIPE_IMPORT = threading.Lock()


def import_mediapipe_tasks() -> None:
    """Import mediapipe.tasks, one thread at a time. The face and mic sensors import it on their
    own threads at start; concurrent first imports can deadlock on the module lock and kill one
    sensor. Called from those threads, so a minimal install never imports mediapipe."""
    with _MEDIAPIPE_IMPORT:
        import mediapipe.tasks.python  # noqa: F401
