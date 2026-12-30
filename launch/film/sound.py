#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["numpy", "scipy", "soundfile", "pyloudnorm"]
# ///
"""The film's sound: seven songs, and the noises of the turntable or the radio that changes them.

uv run launch/film/sound.py TRACKS_DIR OUT.wav --version turntable|radio

TRACKS_DIR holds s1 to s7, each .wav or .mp3, and tracks.json:

    {"s1": {"start": 61.2}, ..., "s7": {"start": 40.0, "gain": -1}}

start: seconds into the file where the section begins. For s4, the lock-in song, a downbeat.
gain:  optional, dB on top of the automatic loudness matching.

The songs' licence allows cutting them to fit and nothing else, so a song is only ever cut, faded and
turned up or down as a whole. No filter, limiter or change of speed may touch the music.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pyloudnorm
import soundfile as sf
from scipy.ndimage import minimum_filter1d
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timeline as T

SR = 48000
N = int(T.END * SR)
args = argparse.ArgumentParser()
args.add_argument("tracks", type=Path)
args.add_argument("out", type=Path)
args.add_argument("--version", choices=("turntable", "radio"), default="turntable")
args = args.parse_args()

FILM, CEILING = -14.0, -1.7  # LUFS, dBTP
SONG, LOCK_IN = -14.0, -13.0  # LUFS of each section's music, and of s4
rng = np.random.default_rng(33)
music, fx = np.zeros((N, 2)), np.zeros((N, 2))


def filt(x, kind, hz, order=2):
    return sosfilt(butter(order, hz, kind, fs=SR, output="sos"), x, axis=0)


def tt(d):
    return np.arange(int(d * SR)) / SR


def put(bus, at, x, gain=1.0, pan=0.0):
    i = round(at * SR)
    if x.ndim == 1:
        x = np.stack([x * np.cos((pan + 1) * np.pi / 4), x * np.sin((pan + 1) * np.pi / 4)], 1) * 1.414
    if i < 0:
        x, i = x[-i:], 0
    x = x[: max(0, N - i)]
    bus[i : i + len(x)] += x * gain


def env(d, a=0.005, r=0.1):
    t = tt(d)
    return np.minimum(1, t / a) * np.minimum(1, np.maximum(0, d - t) / r)


def noise(d):
    return rng.standard_normal(int(d * SR))


def room(x, secs, wet, tone):
    ir = np.stack([filt(noise(secs), "lowpass", tone) * np.exp(-tt(secs) * 5 / secs) for _ in range(2)], 1)
    ir /= np.sqrt((ir**2).sum(0))
    y = np.stack([fftconvolve(x[:, c], ir[:, c])[: len(x)] for c in (0, 1)], 1)
    return x + wet * y


def db(x):
    return 10 ** (x / 20)


def lufs(x):
    return pyloudnorm.Meter(SR).integrated_loudness(x)


def upsample(x):
    return resample_poly(x, 4, 1, axis=0)


def true_peak(x):
    return np.abs(upsample(x)).max()


def make_room(noises, song):
    """Turn the noises down, over 10 ms each side, wherever their sum with the song would pass CEILING."""
    top, s, f = db(CEILING), upsample(song), upsample(noises)
    fits = np.where(np.abs(s + f) > top, np.maximum(0, top - np.abs(s)) / np.maximum(np.abs(f), 1e-9), 1)
    w = int(0.02 * SR) | 1
    gain = minimum_filter1d(np.minimum(1, fits.min(1).reshape(-1, 4).min(1)), w)
    bell = np.hanning(w + 2)[1:-1]
    gain = np.convolve(np.pad(gain, w // 2, mode="edge"), bell / bell.sum(), "valid")
    return noises * gain[:, None]


# ------------------------------------------------------------------ music

CUT = 0.005  # seconds of fade after a cut, against a click
FADE = 2.4  # seconds of fade under the logo
NAMES = ("s1", "s2", "s3", "s4", "s5", "s6", "s7")
STARTS = (0.0, *(c["needle"] or c["land"] for c in T.CHANGES))
STOPS = (*(c["lift"] for c in T.CHANGES), T.END)
SECTIONS = {n: (round(a * SR), round(b * SR)) for n, a, b in zip(NAMES, STARTS, STOPS, strict=True)}


def load(name, start, n):
    """n samples of a song from `start` seconds, in stereo at SR."""
    path = next((p for p in (args.tracks / f"{name}.wav", args.tracks / f"{name}.mp3") if p.exists()), None)
    if not path:
        sys.exit(f"no {name}.wav or {name}.mp3 in {args.tracks}")
    with sf.SoundFile(path) as f:
        sr, want = f.samplerate, int((n / SR + 0.05) * f.samplerate)
        f.seek(min(round(start * sr), f.frames))
        x = f.read(want, always_2d=True)[:, [0, -1]]
    if (short := n / SR - len(x) / sr) > 0:
        print(f"warning: {path.name} ends {short:.2f} s before its section does", file=sys.stderr)
    x = np.pad(x, ((0, want - len(x)), (0, 0)))
    return (resample_poly(x, SR, sr, axis=0) if sr != SR else x)[:n]


tracks = json.loads((args.tracks / "tracks.json").read_text())
for name, (i, j) in SECTIONS.items():
    track, n = tracks[name], j - i
    if name == "s7":
        x = load(name, track["start"], n)
        x *= np.cos(np.pi / 2 * np.clip(1 - (n - 1 - np.arange(n)) / (FADE * SR), 0, 1))[:, None] ** 2
    else:
        cut = int(CUT * SR)
        x = load(name, track["start"], n + cut)
        x[n:] *= np.linspace(1, 0, cut)[:, None]
    x[:48] *= np.linspace(0, 1, 48)[:, None]  # 1 ms
    level = lufs(x[:n])
    if not np.isfinite(level):
        sys.exit(f"{name} is silent at {track['start']} s")
    want = (LOCK_IN if name == "s4" else SONG) - level + track.get("gain", 0)
    put(music, i / SR, x, min(db(want), db(CEILING) / true_peak(x)))

# ------------------------------------------------------------------ the turntable

# Seconds from the throw until the record passes the lens, and how big it sounds.
PASS = {"e": (0.40, 1.0), "f": (0.60, 1.7)}


def thud(d=0.4, f=62, knock=0.5):
    t = tt(d)
    return np.sin(2 * np.pi * (f * t + 5 * (1 - np.exp(-t * 40)))) * np.exp(-t * 13) + knock * filt(
        noise(d), "bandpass", [180, 1300]
    ) * np.exp(-t * 55)


def whoosh(d, lo, hi):
    t = tt(d) / d
    n, out = noise(d), np.zeros(int(d * SR))
    for k, f in enumerate(np.geomspace(lo, hi, 7)):  # a band that sweeps past
        out += filt(n, "bandpass", [f * 0.75, f * 1.35]) * np.exp(-(((t - (k + 0.5) / 7) / 0.13) ** 2))
    return out * np.sin(np.pi * t) ** 0.7


def flyby(near, size):
    """A spinning record passing your head after `near` seconds: it swells, drops in pitch, and is gone."""
    t = tt(near + 0.3 + 0.3 * size)
    s = (t - near) / (0.055 * size)
    close = np.minimum(1, t / 0.05) * np.minimum(1, (t[-1] - t) / 0.1) / (1 + s**2)
    pitch = 1 - 0.35 * np.tanh(s)
    turned = np.cumsum(pitch)  # samples of its own sound heard so far

    def air(lo, hi):
        return np.interp(turned, np.arange(2 * len(t)), filt(noise(2 * len(t) / SR), "bandpass", [lo, hi]))

    flutter = 1 + 0.45 * np.cos(2 * np.pi * 14 * (turned / SR - near))
    body = np.sin(2 * np.pi * 88 / size**0.5 * turned / SR)
    return (air(300 / size, 1700) * flutter + 0.5 * air(2200, 6000) * close) * close**0.8 + 0.5 * size * body * close


def scratch(d=0.16):
    t = tt(d)
    f = 1900 * np.exp(-t * 9) + 300
    return (
        filt(noise(d) * 0.6 + np.sign(np.sin(2 * np.pi * np.cumsum(f) / SR)) * 0.4, "bandpass", [500, 6000])
        * np.sin(np.pi * t / d) ** 0.5
    )


def pop():
    t = tt(0.05)
    return filt(noise(0.05), "bandpass", [700, 5000]) * np.exp(-t * 220) + 0.7 * np.sin(2 * np.pi * 110 * t) * np.exp(
        -t * 90
    )


def turntable():
    for ch in T.CHANGES:
        lock_in = ch["old"] == "d"
        put(fx, ch["lift"] - 0.02, scratch(0.30 if lock_in else 0.15), 0.45 if lock_in else 0.30, 0.25)
        if ch["throw"] == "camera":
            near, size = PASS[ch["old"]]
            sound = flyby(near, size)
            put(fx, ch["eject"], sound, 0.42 * size**0.7, 0.7 * np.clip((tt(len(sound) / SR) - near) / 0.12, 0, 1))
        else:
            put(fx, ch["eject"], whoosh(0.42, 260, 2400), 0.60, -0.5)
        put(fx, ch["land"] - 0.34, whoosh(0.34, 1800, 260), 0.22)
        put(fx, ch["land"], thud(), 0.62)
        put(fx, ch["land"] + 0.15, thud(0.2, 84, 0.3), 0.18)
        if ch["needle"]:
            d = ch["needle"] - ch["land"]  # the arm swings back in
            put(fx, ch["land"], filt(noise(d), "bandpass", [300, 900]) * env(d, 0.1, 0.1), 0.035, 0.4)
            put(fx, ch["needle"] - 0.015, pop(), 0.42, 0.1)
            for dt in np.cumsum(rng.exponential(0.03, 40)):  # crackle of the lead-in groove
                if ch["needle"] + dt < next(s for s in STOPS if s > ch["needle"]):
                    crack = filt(noise(0.006), "highpass", 1800) * np.exp(-tt(0.006) * 900)
                    level = 0.3 * np.exp(-2.5 * dt) * rng.uniform(0.3, 1)
                    put(fx, ch["needle"] + dt, crack, level, rng.uniform(-0.6, 0.6))


# ------------------------------------------------------------------ the radio


def tuning(d, sweep):
    """Static for d seconds. The dial moves for the first `sweep`, whistling as it nears and leaves stations."""
    t = tt(d)
    u = np.clip(t / sweep, 0, 1)
    dial = u * u * (3 - 2 * u)
    off = np.abs(dial[:, None] - [0.0, 0.3, 0.64, 1.0]).min(1)  # distance to the nearest station
    hiss = filt(noise(d), "bandpass", [400, 4200])
    crackle = filt((rng.random(len(t)) < 30 / SR) * rng.uniform(-1, 1, len(t)), "bandpass", [600, 4000])
    static = 0.11 * hiss * (0.5 + 0.5 * np.minimum(1, off / 0.08)) + 0.6 * crackle
    pitch = 9000 * off
    whistle = 0.10 * np.sin(2 * np.pi * np.cumsum(pitch) / SR) * np.minimum(1, pitch / 150)
    return (static + whistle) * env(d, 0.005, 0.005)


def radio():
    for ch in T.CHANGES:
        lock = ch["needle"] or ch["land"]
        d = lock - ch["lift"]
        put(fx, ch["lift"], tuning(d, 0.35 if ch["throw"] == "camera" else d))  # the skips are quick flicks
        t = tt(0.04)
        snap = filt(noise(0.04), "bandpass", [1200, 4500]) * np.exp(-t * 260) + 0.5 * np.sin(
            2 * np.pi * 180 * t
        ) * np.exp(-t * 120)
        put(fx, lock - 0.004, snap, 0.35)


# ------------------------------------------------------------------ both


def key(row):
    d = 0.05
    t = tt(d)
    if row == 0:  # your keyboard
        body = filt(noise(d), "bandpass", [1500 * rng.uniform(0.85, 1.2), 5200]) * np.exp(-t * 170)
        return body * 1.1 + 0.5 * np.sin(2 * np.pi * rng.uniform(170, 215) * t) * np.exp(-t * 110)
    return 0.35 * np.sign(np.sin(2 * np.pi * rng.choice([1320, 1480]) * t)) * np.exp(-t * 190)  # the display


for at, row in T.keystrokes():
    put(
        fx,
        at + rng.uniform(-0.004, 0.004),
        key(row),
        (0.28 if row == 0 else 0.12) * rng.uniform(0.75, 1.1),
        rng.uniform(-0.25, 0.25),
    )

click = filt(noise(0.03), "bandpass", [1800, 7000]) * np.exp(-tt(0.03) * 320)
put(fx, T.CLICK, click, 0.8)
put(fx, T.CLICK + 0.07, click, 0.4)
if args.version == "turntable":
    turntable()
fx = 1.1 * room(fx, 0.8, 0.14, 4200)
if args.version == "radio":  # after the room: this one comes out of a speaker
    radio()

# ------------------------------------------------------------------ mix

gain, most = 1.0, db(CEILING) / true_peak(music)
for _ in range(20):
    out = music * gain + make_room(fx * gain, music * gain)
    miss = FILM - lufs(out)
    if abs(miss) < 0.05 or (gain == most and miss > 0):
        break
    gain = min(most, gain * db(miss))
sf.write(args.out, out, SR, subtype="PCM_24")

print("section    from     to   music     mix  (LUFS)")
for name, (i, j) in SECTIONS.items():
    print(f"{name:7s} {i / SR:7.2f} {j / SR:6.2f} {lufs(music[i:j] * gain):7.1f} {lufs(out[i:j]):7.1f}")
print(f"film {lufs(out):.1f} LUFS, true peak {20 * np.log10(true_peak(out)):.1f} dBTP")
