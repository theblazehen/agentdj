"""What a track sounds like, measured from its audio instead of guessed from its genre.

Essentia with MTG's pretrained models (https://essentia.upf.edu/models.html): Discogs-EffNet
embeddings feed mood, danceability, voice, timbre, engagement and genre heads; MusiCNN feeds the
emoMusic valence/arousal regressor. Plus plain DSP (tempo, key, brightness, noisiness, dynamics,
beta-range amplitude modulation), where the vocals sit, and lyric density from YouTube Music.

TensorFlow is heavy, so the daemon runs this module as its own niced process per track; it prints
one JSON object and never touches the store:

    python -m agentdj.analyzers.essentia --models DIR -- VIDEO_ID AUDIO_URL
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import struct
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SR = 16000
MAX_S = 600  # long mixes: the first 10 minutes are enough
PATCH_S = 62 * 256 / SR  # EffNet-Discogs patch hop: 62 mel frames of 256 samples

# feature -> (classifier head, the class whose probability is reported)
HEADS = {
    "aggressive": ("mood_aggressive", "aggressive"),
    "relaxed": ("mood_relaxed", "relaxed"),
    "happy": ("mood_happy", "happy"),
    "sad": ("mood_sad", "sad"),
    "party": ("mood_party", "party"),
    "dance": ("danceability", "danceable"),
    "voice": ("voice_instrumental", "voice"),
    "dark": ("nsynth_bright_dark", "dark"),
    "acoustic": ("mood_acoustic", "acoustic"),
    "electronic": ("mood_electronic", "electronic"),
}


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


def encode_embedding(vec: Any) -> str | None:
    """L2-normalise a 1D embedding vector and pack it as base64 little-endian float16."""
    import numpy as np

    v = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(v))
    if not v.size or norm <= 1e-12:
        return None
    return base64.b64encode((v / norm).astype("<f2").tobytes()).decode("ascii")


def decode_embedding(features: Mapping[str, Any] | None) -> list[float] | None:
    """Unpack `effnet_b64` from a feature dict using stdlib only (no numpy on the daemon path)."""
    if not features:
        return None
    raw_b64 = features.get("effnet_b64")
    if not isinstance(raw_b64, str) or not raw_b64:
        return None
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except ValueError:
        return None
    if not raw or len(raw) % 2:
        return None
    return list(struct.unpack(f"<{len(raw) // 2}e", raw))


def fmt_features(f: Mapping[str, Any] | None) -> str:
    if not f:
        return "music: not analysed yet"
    if f.get("error"):
        return f"music: analysis failed ({f['error']})"
    moods = " ".join(f"{k} {f.get(k)}" for k in HEADS)
    genres = ", ".join(f"{n.split('---')[-1]} {p}" for n, p in f.get("genres", []))
    lyr = (
        "no lyrics found" if f.get("lyric_words") is None else f"lyrics {f['lyric_words']} words ({f['lyric_wpm']}/min)"
    )
    extra = ""
    if f.get("mod_beta") is not None:
        extra += f" am12-20Hz {f['mod_beta']} (peak {f['mod_peak']}Hz)"
    if f.get("vocal_frac") is not None:
        start = "none" if f.get("vocal_start") is None else f"from {f['vocal_start']:.0f}s"
        extra += f" | vocals {f['vocal_frac']:.0%} {start}, longest instrumental {f['instr_max']:.0f}s"
    return (
        f"music: {moods} | valence {f.get('valence')} arousal {f.get('arousal')} (1-9) engagement "
        f"{f.get('engagement')} approachability {f.get('approachability')} | {f.get('bpm')}bpm {f.get('key')} bright "
        f"{f.get('centroid')}Hz noisy {f.get('flat')} hf {f.get('hf')} dyn {f.get('dyn')}dB{extra} | {genres} | "
        f"themes {', '.join(n for n, _ in f.get('themes', []))} | {lyr}"
    )


class EssentiaAnalyzer:
    name = "essentia"

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        c = dict(config or {})
        self.models = c.get("models") or os.path.expanduser("~/.local/share/agentdj/models/essentia")
        self.nice = int(c.get("nice", 15))
        self.python = c.get("python") or sys.executable  # an interpreter with the [analyze] extra

    def available(self) -> bool:
        if self.python == sys.executable and importlib.util.find_spec("essentia") is None:
            return False
        return Path(self.models, "discogs-effnet-bs64-1.pb").exists()

    def argv(self, video_id: str, url: str) -> list[str]:
        # a videoId may start with "-": the positionals go after "--"
        return [
            "nice",
            "-n",
            str(self.nice),
            self.python,
            "-m",
            "agentdj.analyzers.essentia",
            "--models",
            self.models,
            "--",
            video_id,
            url,
        ]

    def describe(self, features: dict | None) -> str:
        return fmt_features(features)


# ---------------------------------------------------------------- the subprocess side


def load_audio(url: str) -> Any:
    import numpy as np

    cmd = ["ffmpeg", "-loglevel", "error", "-i", url, "-t", str(MAX_S), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    return np.frombuffer(subprocess.run(cmd, capture_output=True, check=True, timeout=300).stdout, np.float32).copy()


def models(audio: Any, mdir: Path) -> dict:
    import essentia.standard as es
    import numpy as np

    def head(stem: str, emb: Any, base: str = "discogs-effnet-1") -> tuple[Any, list[str]]:
        """Per-patch predictions (patches x classes) and the class names."""
        meta = json.loads((mdir / f"{stem}-{base}.json").read_text())
        model = es.TensorflowPredict2D(
            graphFilename=str(mdir / f"{stem}-{base}.pb"),
            input=meta["schema"]["inputs"][0]["name"],
            output=meta["schema"]["outputs"][0]["name"],
        )
        return np.asarray(model(emb)), meta["classes"]

    emb = es.TensorflowPredictEffnetDiscogs(
        graphFilename=str(mdir / "discogs-effnet-bs64-1.pb"), output="PartitionedCall:1"
    )(audio)
    out: dict = {}
    if encoded := encode_embedding(np.asarray(emb, dtype=np.float32).mean(axis=0)):
        out["effnet_b64"] = encoded
    for feat, (stem, cls) in HEADS.items():
        p, classes = head(stem, emb)
        p = p[:, classes.index(cls)]
        out[feat] = r(p.mean())
        if feat == "voice":
            out.update(vocals(p))
    for feat in ("engagement", "approachability"):
        out[feat] = r(head(f"{feat}_regression", emb)[0].mean(axis=0)[0])
    for stem, key, n in (("genre_discogs400", "genres", 3), ("mtg_jamendo_moodtheme", "themes", 4)):
        p, classes = head(stem, emb)
        p = p.mean(axis=0)
        out[key] = [[classes[i], r(p[i])] for i in np.argsort(p)[::-1][:n]]
    mc = es.TensorflowPredictMusiCNN(graphFilename=str(mdir / "msd-musicnn-1.pb"), output="model/dense/BiasAdd")(audio)
    va = head("emomusic", mc, "msd-musicnn-2")[0].mean(axis=0)
    out["valence"], out["arousal"] = r(va[0], 1), r(va[1], 1)
    return out


def vocals(p: Any) -> dict:
    """Where the vocals sit, from per-patch (~1 s apart) voice probabilities: share of patches with
    voice, when it first appears, and the longest stretch without it. Start and stretches use a
    3-patch moving average so a single misfiring patch doesn't count."""
    import numpy as np

    sm = np.convolve(p, np.ones(3) / 3, mode="same") > 0.5 if len(p) >= 3 else p > 0.5
    runs, cur = [0], 0
    for v in sm:
        cur = 0 if v else cur + 1
        runs.append(cur)
    return {
        "vocal_frac": r((p > 0.5).mean()),
        "vocal_start": r(np.argmax(sm) * PATCH_S, 0) if sm.any() else None,
        "instr_max": r(max(runs) * PATCH_S, 0),
    }


def modulation(audio: Any) -> dict:
    """Amplitude-modulation spectrum (Woods et al. 2024, Communications Biology: strong 12-20 Hz
    modulation helped sustained attention). Envelopes of four frequency bands at 200 Hz, modulation
    power spectra over 5 s windows of the non-quiet part, each band normalised to its own 1-40 Hz
    power and then averaged. mod_beta is the share of 1-40 Hz modulation power in 12-20 Hz;
    mod_peak the strongest modulation rate."""
    import numpy as np

    n, hop, fr = 256, SR // 200, 200
    f = np.fft.rfftfreq(n, 1 / SR)
    bands = [(f >= lo) & (f < hi) for lo, hi in ((30, 250), (250, 1000), (1000, 4000), (4000, 8000))]
    win = np.hanning(n).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(audio, n)[::hop]
    env = np.empty((len(bands), len(frames)), np.float32)
    for i in range(0, len(frames), 8192):
        s = np.abs(np.fft.rfft(frames[i : i + 8192] * win, axis=1)) ** 2
        for b, m in enumerate(bands):
            env[b, i : i + 8192] = np.sqrt(s[:, m].sum(1))
    seg, step = 1024, 512
    starts = np.arange(0, env.shape[1] - seg + 1, step)
    if len(starts) == 0:
        return {}
    loud = np.array([env[:, s : s + seg].sum() for s in starts])
    keep = starts[loud > np.percentile(loud, 20)] if len(starts) >= 5 else starts
    mwin = np.hanning(seg)
    mf = np.fft.rfftfreq(seg, 1 / fr)
    spec = np.zeros((len(bands), len(mf)))
    for s in keep:
        e = env[:, s : s + seg]
        spec += np.abs(np.fft.rfft((e - e.mean(1, keepdims=True)) * mwin, axis=1)) ** 2
    rng = (mf >= 1) & (mf <= 40)
    spec = (spec[:, rng] / (spec[:, rng].sum(1, keepdims=True) + 1e-20)).mean(0)
    mf = mf[rng]
    return {"mod_beta": r(spec[(mf >= 12) & (mf <= 20)].sum(), 3), "mod_peak": r(mf[np.argmax(spec)], 1)}


def dsp(audio: Any) -> dict:
    """Tempo, key, and per-frame spectrum stats over the non-quiet frames: brightness (centroid),
    noisiness (spectral flatness, high for distorted textures), energy above 4 kHz, dynamic range."""
    import essentia.standard as es
    import numpy as np

    key, scale, _ = es.KeyExtractor(sampleRate=SR)(audio)
    n = 2048
    f = np.fft.rfftfreq(n, 1 / SR)
    win = np.hanning(n).astype(np.float32)
    frames = audio[: len(audio) // n * n].reshape(-1, n)
    cen, flat, hf, power = [], [], [], []
    for i in range(0, len(frames), 512):
        s = np.abs(np.fft.rfft(frames[i : i + 512] * win, axis=1)) ** 2 + 1e-12
        tot = s.sum(1)
        cen.append((s * f).sum(1) / tot)
        flat.append(np.exp(np.log(s).mean(1)) / s.mean(1))
        hf.append(s[:, f >= 4000].sum(1) / tot)
        power.append(tot)
    p = np.concatenate(power)
    keep = p > np.percentile(p, 20)  # skip silence, intros and fades
    db = 10 * np.log10(p[keep])
    return {
        "bpm": r(es.PercivalBpmEstimator(sampleRate=SR)(audio), 0),
        "key": f"{key} {scale}",
        "centroid": r(np.median(np.concatenate(cen)[keep]), 0),
        "flat": r(np.median(np.concatenate(flat)[keep]), 3),
        "hf": r(np.median(np.concatenate(hf)[keep]), 3),
        "dyn": r(np.percentile(db, 95) - np.percentile(db, 10), 1),
    }


def lyrics(video_id: str, dur: float) -> dict:
    from agentdj.catalogs.ytmusic import YTMusicCatalog

    words = YTMusicCatalog().lyrics_words(video_id)
    return {"lyric_words": words, "lyric_wpm": r(words / (dur / 60), 0)} if words else {}


def analyze(video_id: str, url: str, mdir: Path) -> dict:
    t0 = time.time()
    try:
        audio = load_audio(url)
        dur = len(audio) / SR
        f = {"dur": r(dur, 0), **dsp(audio), **modulation(audio), **models(audio, mdir)}
        try:
            f.update(lyrics(video_id, dur))
        except Exception:
            pass
    except Exception as e:
        f = {"error": f"{type(e).__name__}: {e}"[:200]}
    f["secs"] = r(time.time() - t0, 1)
    return f


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="agentdj.analyzers.essentia")
    ap.add_argument("--models", required=True)
    ap.add_argument("video_id")
    ap.add_argument("url")
    return ap.parse_args(argv)


def main() -> None:
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
    a = parse_args()
    print(json.dumps(analyze(a.video_id, a.url, Path(a.models))), flush=True)


if __name__ == "__main__":
    main()
