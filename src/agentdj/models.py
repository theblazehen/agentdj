"""Model files for the sensors, fetched on first use into the configured models directory."""

from __future__ import annotations

import os
import urllib.request
from pathlib import Path

DEFAULT_DIR = os.path.expanduser(os.path.join(os.environ.get("XDG_DATA_HOME", "~/.local/share"), "agentdj", "models"))

URLS = {
    "face_landmarker.task": "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task",
    "pose_landmarker_lite.task": "https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task",
    "yamnet.tflite": "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite",
    # HSEmotion (EfficientNet-B0, AffectNet): 8 emotions + valence + arousal from a face crop
    "enet_b0_8_va_mtl.onnx": "https://github.com/av-savchenko/face-emotion-recognition/raw/main/models/affectnet_emotions/onnx/enet_b0_8_va_mtl.onnx",
    # gaze yaw/pitch from a face crop (MobileOne-S0 trained on Gaze360), yakhyo/gaze-estimation
    "mobileone_s0_gaze.onnx": "https://github.com/yakhyo/gaze-estimation/releases/download/weights/mobileone_s0_gaze.onnx",
}


def model_path(name: str, directory: str | None = None) -> str:
    p = Path(directory or DEFAULT_DIR) / name
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".part")
        urllib.request.urlretrieve(URLS[name], tmp)
        tmp.replace(p)
    return str(p)
