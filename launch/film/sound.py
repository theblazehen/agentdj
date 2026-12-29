#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["numpy", "scipy", "soundfile"]
# ///
"""The film's sound: three short original pieces, foley, and one excerpt of the OpenBSD 3.3 song.

uv run launch/film/sound.py song33.ogg OUT.wav
"""

import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timeline as T

SR = 48000
N = int(T.END * SR)
rng = np.random.default_rng(33)
music, fx = np.zeros((N, 2)), np.zeros((N, 2))


def filt(x, kind, hz, order=2):
    return sosfilt(butter(order, hz, kind, fs=SR, output="sos"), x, axis=0)


def tt(d):
    return np.arange(int(d * SR)) / SR


def put(bus, at, x, gain=1.0, pan=0.0):
    i = int(at * SR)
    if x.ndim == 1:
        x = np.stack([x * np.cos((pan + 1) * np.pi / 4), x * np.sin((pan + 1) * np.pi / 4)], 1) * 1.414
    if i < 0:
        x, i = x[-i:], 0
    x = x[: max(0, N - i)]
    bus[i : i + len(x)] += x * gain


def hz(n):
    return 440 * 2 ** ((n - 69) / 12)


def saw(f, d, voices=5, spread=0.09):
    t, out = tt(d), 0
    for v in np.linspace(-1, 1, voices):
        p = (t * f * 2 ** (v * spread / 12) + rng.random()) % 1
        out = out + 2 * p - 1
    return out / voices


def env(d, a=0.005, r=0.1, curve=0.0):
    t = tt(d)
    e = np.minimum(1, t / a) * np.minimum(1, np.maximum(0, d - t) / r)
    return e * np.exp(-curve * t)


def noise(d):
    return rng.standard_normal(int(d * SR))


def kick(hard=1.0):
    t = tt(0.32)
    return (
        np.tanh(2.2 * hard * np.sin(2 * np.pi * (48 * t + 26 * (1 - np.exp(-t * 34)))) * np.exp(-t * 11)) * 0.8
        + filt(noise(0.32), "highpass", 3000) * np.exp(-t * 300) * 0.2
    )


def snare(gate=0.16):
    t = tt(gate + 0.03)
    return (
        filt(noise(len(t) / SR), "bandpass", [500, 7500]) * 0.7 + np.sin(2 * np.pi * 190 * t) * np.exp(-t * 30)
    ) * np.minimum(1, np.maximum(0, gate - t) / 0.02 + 0.0)


def hat(d=0.05):
    return filt(noise(d), "highpass", 8500) * np.exp(-tt(d) * 70)


def room(x, secs=1.4, wet=0.25, tone=5200):
    ir = np.stack([filt(noise(secs), "lowpass", tone) * np.exp(-tt(secs) * 5 / secs) for _ in range(2)], 1)
    ir /= np.sqrt((ir**2).sum(0))
    y = np.stack([fftconvolve(x[:, c], ir[:, c])[: len(x)] for c in (0, 1)], 1)
    return x + wet * y


def cut_at(x, start, stop):
    """End a piece the way a lifted needle does: a quick slide down in pitch, then nothing."""
    n, m = int((stop - start) * SR), int(0.10 * SR)
    y = x[: n + m].copy()
    speed = np.linspace(1, 0.12, m)
    idx = np.clip(n + np.cumsum(speed), 0, len(x) - 1).astype(int)
    y[n : n + m] = x[idx] * np.linspace(1, 0, m)[:, None] ** 0.7
    return y


def song(bpm, bars, parts):
    beat = 60 / bpm
    x = np.zeros((int((bars * 4 * beat + 2) * SR), 2))
    parts(x, beat)
    return x


def add(x, at, s, gain=1.0, pan=0.0):
    i = int(at * SR)
    s = s[: max(0, len(x) - i)]
    x[i : i + len(s)] += (
        np.stack([s * np.cos((pan + 1) * np.pi / 4), s * np.sin((pan + 1) * np.pi / 4)], 1) * 1.414 * gain
    )


def harsh(x, b):  # "too screechy"
    for i in range(16):
        add(x, i * b, kick(1.3), 0.5)
        add(x, i * b + b / 2, filt(saw(hz(34), b / 2.2, 3), "lowpass", 900) * env(b / 2.2, curve=5), 0.5)
    for i, n in enumerate([89, 92, 94, 97, 96, 92, 94, 101] * 4):
        s = np.tanh(6 * saw(hz(n), b / 2, 3, 0.35) * env(b / 2, 0.002, 0.02))
        t = tt(len(s) / SR)
        add(x, i * b / 2, filt(s * (1 + 0.6 * np.sin(2 * np.pi * 2900 * t)), "highpass", 1500), 0.20, 0.2 * (-1) ** i)


def warm(x, b):
    for bar, (bass, chord) in enumerate(
        [(41, (60, 65, 69, 72)), (38, (57, 62, 65, 72)), (46, (58, 62, 65, 70)), (48, (60, 64, 67, 74))]
    ):
        at = bar * 4 * b
        for j, n in enumerate(chord):
            s = filt(saw(hz(n), 4 * b + 0.25, 7, 0.16), "lowpass", 1500) * env(4 * b + 0.25, 0.08 if bar else 0.02, 0.3)
            add(x, at, s, 0.16, (j - 1.5) / 2.2)
        for i in range(8):
            add(x, at + i * b / 2, filt(saw(hz(bass), b / 2.1, 3), "lowpass", 420) * env(b / 2.1, curve=3), 0.50)
        for i in (0, 2):
            add(x, at + i * b, kick(), 0.55)
            add(x, at + (i + 1) * b, snare(0.2), 0.26)
        for i, n in enumerate((chord[3] + 12, chord[2] + 12, chord[1] + 12, chord[2] + 12)):
            t = tt(b * 1.4)
            add(
                x,
                at + i * b,
                np.sin(2 * np.pi * hz(n) * t + 1.4 * np.sin(2 * np.pi * hz(n) * 2 * t) * np.exp(-6 * t))
                * env(b * 1.4, curve=3),
                0.13,
                0.35 * (-1) ** i,
            )


def lift(x, b):
    for bar in range(4):
        at = bar * 4 * b
        for i in range(4):
            add(x, at + i * b, kick(1.1), 0.60)
            add(x, at + i * b + b / 2, hat(0.09), 0.30)
            add(x, at + i * b + b / 4, hat(), 0.13, 0.4)
        for i in (1, 3):
            add(x, at + i * b, snare(0.11), 0.24)
        for st, ch in (
            (0, (64, 67, 71, 74)),
            (3, (64, 67, 71, 74)),
            (6, (60, 67, 71, 76)),
            (10, (60, 67, 71, 76)),
            (13, (62, 66, 69, 74)),
        ):
            for j, n in enumerate(ch):
                s = filt(saw(hz(n), 0.24, 5, 0.12), "lowpass", 2600 + 500 * bar) * env(0.24, 0.003, 0.06, 6)
                add(x, at + st * b / 4, s, 0.17, (j - 1.5) / 2)
        for i, n in enumerate((40, 40, 0, 40, 36, 0, 36, 38)):
            if n:
                t = tt(b / 2.2)
                add(x, at + i * b / 2, np.tanh(1.6 * np.sin(2 * np.pi * hz(n) * t)) * env(b / 2.2, 0.004, 0.03), 0.42)


a = room(song(134, 4, harsh), 0.7, 0.10)
off = int(4 * 60 / 134 * SR) - 1  # the film opens mid-song, on a beat
put(music, 0, cut_at(a[off + 1 :], 0, T.CHANGES[0]["lift"]), 0.75)
b_ = room(song(114, 4, warm), 1.8, 0.35)
put(music, T.CHANGES[0]["needle"], cut_at(b_, T.CHANGES[0]["needle"], T.CHANGES[1]["lift"]), 0.95)
c_ = room(song(130, 4, lift), 0.9, 0.18)
duck = np.ones(len(c_))
put(music, T.CHANGES[1]["needle"], cut_at(c_, T.CHANGES[1]["needle"], T.CHANGES[2]["lift"]), 0.74)

s, sr = sf.read(sys.argv[1], always_2d=True)
s = s[int((T.SONG_IN - 0.012) * sr) : int((T.SONG_IN + 7) * sr)]
if sr != SR:
    s = resample_poly(s, SR, sr, axis=0)
s = s / np.sqrt((s[: SR * 4] ** 2).mean()) * 0.31
put(music, T.SONG_AT - 0.012, cut_at(s, T.SONG_AT - 0.012, T.CHANGES[3]["lift"]), 1.0)

# ------------------------------------------------------------------ foley


def thud(d=0.4, f=62, knock=0.5):
    t = tt(d)
    return np.sin(2 * np.pi * (f * t + 5 * (1 - np.exp(-t * 40)))) * np.exp(-t * 13) + knock * filt(
        noise(d), "bandpass", [180, 1300]
    ) * np.exp(-t * 55)


def whoosh(d, lo, hi, up=True):
    t = tt(d) / d
    n, out = noise(d), np.zeros(int(d * SR))
    for k, f in enumerate(np.geomspace(lo, hi, 7)):  # a band that sweeps past
        at = (k + 0.5) / 7 if up else 1 - (k + 0.5) / 7
        out += filt(n, "bandpass", [f * 0.75, f * 1.35]) * np.exp(-(((t - at) / 0.13) ** 2))
    return out * np.sin(np.pi * t) ** 0.7


def scratch(d=0.16):
    t = tt(d)
    f = 1900 * np.exp(-t * 9) + 300
    return (
        filt(noise(d) * 0.6 + np.sign(np.sin(2 * np.pi * np.cumsum(f) / SR)) * 0.4, "bandpass", [500, 6000])
        * np.sin(np.pi * t / d) ** 0.5
    )


def pop(g=1.0):
    t = tt(0.05)
    return g * (
        filt(noise(0.05), "bandpass", [700, 5000]) * np.exp(-t * 220)
        + 0.7 * np.sin(2 * np.pi * 110 * t) * np.exp(-t * 90)
    )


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
        (0.20 if row == 0 else 0.075) * rng.uniform(0.75, 1.1),
        rng.uniform(-0.25, 0.25),
    )
HARD = next(s for s, _, text, _ in T.TEXT if text.startswith("typing"))
for at in np.arange(HARD - 0.1, HARD + 1.5, 0.105):  # typing hard, in one burst
    put(fx, at + rng.uniform(0, 0.02), key(0), 0.13 * rng.uniform(0.7, 1.1), rng.uniform(-0.35, 0.35))

for ch in T.CHANGES:
    big = ch["old"] == "d"
    put(fx, ch["lift"] - 0.02, scratch(0.30 if big else 0.15), 0.62 if big else 0.30, 0.25)
    put(
        fx,
        ch["eject"],
        whoosh(0.62 if big else 0.42, 260, 3800 if big else 2400),
        1.3 if big else 0.60,
        0.1 if big else -0.5,
    )
    put(fx, ch["land"] - 0.34, whoosh(0.34, 1800, 260), 0.22)
    put(fx, ch["land"], thud(), 0.62)
    put(fx, ch["land"] + 0.15, thud(0.2, 84, 0.3), 0.18)
    if ch["needle"]:
        put(fx, ch["needle"] - 0.55, filt(noise(0.35), "bandpass", [300, 900]) * env(0.35, 0.1, 0.1), 0.035, 0.4)
        put(fx, ch["needle"] - 0.015, pop(1.3 if ch["new"] == "d" else 1), 0.42, 0.1)

for (t0, t1), g in zip(
    [(c["needle"], T.CHANGES[i + 1]["lift"]) for i, c in enumerate(T.CHANGES[:3])], (1.0, 0.6, 0.5), strict=True
):  # vinyl crackle under each side
    for at in t0 + np.cumsum(rng.exponential(0.085, 200)):
        if at < t1:
            put(
                fx,
                at,
                filt(noise(0.006), "highpass", 1800) * np.exp(-tt(0.006) * 900),
                0.14 * g * rng.uniform(0.2, 1) ** 2,
                rng.uniform(-0.6, 0.6),
            )

click = filt(noise(0.03), "bandpass", [1800, 7000]) * np.exp(-tt(0.03) * 320)
put(fx, T.CLICK, click, 0.8)
put(fx, T.CLICK + 0.07, click, 0.4)

# The thrown record lands somewhere behind you.
hit = 21.75
smash = (
    sum(
        np.sin(2 * np.pi * f * tt(0.9) * (1 + 0.002 * i)) * np.exp(-tt(0.9) * (9 + i))
        for i, f in enumerate(rng.uniform(1700, 6800, 14))
    )
    / 9
)
put(fx, hit, filt(noise(0.5), "bandpass", [900, 9000]) * np.exp(-tt(0.5) * 16), 0.34, 0.55)
put(fx, hit, smash, 0.30, 0.6)
put(fx, hit, thud(0.4, 90, 1.0), 0.45, 0.4)
for i, dt in enumerate((0.13, 0.21, 0.27, 0.32, 0.355, 0.385, 0.41)):  # it wobbles to a stop
    put(fx, hit + 0.12 + dt, pop(0.6) + 0.0, 0.26 * 0.86**i, 0.65)
fx = room(fx, 0.8, 0.14, 4200)

# Last chord: one warm stab per closing line.
LAST = [s for s, _, text, _ in T.TEXT if text][-2:]
for at, notes, g in ((LAST[0], (53, 60, 64, 67, 72), 0.8), (LAST[1], (41, 53, 60, 65, 69, 76), 1.0)):
    chord = np.zeros((int(3.4 * SR), 2))
    for j, n in enumerate(notes):
        t = tt(3.4)
        add(
            chord,
            0,
            np.sin(2 * np.pi * hz(n) * t + 1.1 * np.sin(2 * np.pi * hz(n) * t) * np.exp(-3 * t))
            * env(3.4, 0.006, 1.2, 1.2),
            0.15,
            (j - 2) / 4,
        )
        add(chord, 0, filt(saw(hz(n), 3.4, 5, 0.12), "lowpass", 900) * env(3.4, 0.01, 1.4, 1.4), 0.07, (2 - j) / 4)
    put(music, at, room(chord, 2.0, 0.4), g)

mix = np.tanh(1.05 * filt(music * 0.8 + fx, "highpass", 28))
mix *= np.minimum(1, (N - np.arange(N)) / (0.5 * SR))[:, None]
mix *= 0.86 / np.abs(mix).max()
sf.write(sys.argv[2], mix.astype(np.float32), SR, subtype="PCM_24")
for name, a0, a1 in (
    ("screechy", 0, 0.95),
    ("warm", 2.5, 6.3),
    ("lift", 7.6, 14.4),
    ("song", 16, 20.9),
    ("quiet", 22.35, 22.7),
    ("end", 22.8, 25.5),
):
    seg = mix[int(a0 * SR) : int(a1 * SR)]
    print(f"{name:9s} {20 * np.log10(np.sqrt((seg**2).mean()) + 1e-9):6.1f} dBFS")
