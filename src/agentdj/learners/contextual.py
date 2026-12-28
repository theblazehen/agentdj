"""Bayesian linear contextual bandit (LinTS) over continuous acoustic texture, familiarity and
recency/fatigue features.

Pure stdlib (no numpy on the daemon path): fits a recency-weighted ridge posterior over ~14
interpretable track features in <2 ms, giving each candidate a predicted reward mean, epistemic
uncertainty sd, and Thompson-sampling draw without relying on coarse genre buckets.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Mapping
from typing import Any

from agentdj.learners.bandit import HALF_LIFE_H, baselines, reward

# (feature_name, center, scale) for continuous Essentia features.
# Order defines the model's weight vector (index 0 is always the bias term).
AUDIO_FEATURES: tuple[tuple[str, float, float], ...] = (
    ("hf", 0.018, 0.015),
    ("flat", 0.030, 0.025),
    ("centroid", 520.0, 260.0),
    ("aggressive", 0.42, 0.28),
    ("relaxed", 0.38, 0.26),
    ("dark", 0.42, 0.28),
    ("dance", 0.80, 0.24),
    ("electronic", 0.65, 0.36),
    ("acoustic", 0.16, 0.24),
    ("vocal_frac", 0.68, 0.28),
    ("valence", 4.8, 1.1),
    ("arousal", 5.7, 1.0),
)

FEATURE_NAMES: tuple[str, ...] = (
    "bias",
    *(name for name, _, _ in AUDIO_FEATURES),
    "log_history_plays",
    "fatigue_7d",
)


def track_features(
    f: Mapping[str, Any] | None,
    *,
    history_plays: int = 0,
    plays_7d: int = 0,
) -> list[float] | None:
    """Build the standardized contextual feature vector for one track, or None if unanalysed."""
    if not f or f.get("error"):
        return None
    vec = [1.0]
    present = 0
    for name, center, scale in AUDIO_FEATURES:
        val = f.get(name)
        if isinstance(val, (int, float)):
            z = max(-3.0, min(3.0, (float(val) - center) / scale))
            vec.append(z)
            present += 1
        else:
            vec.append(0.0)
    if present < 4:
        return None
    # Log-scaled familiarity in [0, ~2] and 7-day repeat fatigue in [0, ~2].
    vec.append(min(3.0, math.log1p(max(0, history_plays)) / 2.5))
    vec.append(min(3.0, float(max(0, plays_7d)) / 2.0))
    return vec


def _invert_spd(a: list[list[float]]) -> list[list[float]]:
    """Invert a small symmetric positive-definite matrix via Cholesky decomposition."""
    n = len(a)
    L = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = a[i][j] - sum(L[i][k] * L[j][k] for k in range(j))
            if i == j:
                L[i][j] = math.sqrt(max(s, 1e-9))
            else:
                L[i][j] = s / L[j][j]
    # Invert lower-triangular L: L_inv @ L = I
    Li = [[0.0] * n for _ in range(n)]
    for i in range(n):
        Li[i][i] = 1.0 / L[i][i]
        for j in range(i):
            Li[i][j] = -sum(L[i][k] * Li[k][j] for k in range(j, i)) / L[i][i]
    # A^{-1} = Li^T @ Li
    inv = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i, n):
            v = sum(Li[k][i] * Li[k][j] for k in range(j, n))
            inv[i][j] = inv[j][i] = v
    return inv


def _cholesky(a: list[list[float]]) -> list[list[float]]:
    n = len(a)
    L = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = a[i][j] - sum(L[i][k] * L[j][k] for k in range(j))
            if i == j:
                L[i][j] = math.sqrt(max(s, 1e-12))
            else:
                L[i][j] = s / L[j][j]
    return L


class ContextualBandit:
    """Bayesian linear contextual bandit (LinTS) over continuous track features."""

    def __init__(
        self,
        mean: list[float],
        cov: list[list[float]],
        n_obs: int,
        noise_var: float,
    ) -> None:
        self.mean = mean
        self.cov = cov
        self.n_obs = n_obs
        self.noise_var = noise_var
        self._chol = _cholesky(cov)

    @classmethod
    def fit(
        cls,
        plays: list[dict[str, Any]],
        features: Mapping[str, Mapping[str, Any]],
        now: float,
        *,
        kpm_valid_after: float = 0.0,
        history_counts: Mapping[str, int] | None = None,
        lam: float = 4.0,
        half_life_h: float = HALF_LIFE_H * 7.0,
    ) -> ContextualBandit:
        """Fit a recency-weighted ridge posterior over all scored plays with audio features.
        Uses a 7-day half-life (vs 24 h for lane posteriors) because spectral texture preferences
        are far steadier than short-term genre moods."""
        d = len(FEATURE_NAMES)
        A = [[lam if i == j else 0.0 for j in range(d)] for i in range(d)]
        b = [0.0] * d
        history_counts = history_counts or {}

        bases = baselines(plays, kpm_valid_after)
        obs: list[tuple[list[float], float, float]] = []
        # Track 7-day play count *prior* to each play to avoid target leakage.
        recent_starts: dict[str, list[float]] = {}
        for t, base in zip(plays, bases, strict=True):
            vid = t.get("videoId")
            start = float(t.get("start") or 0.0)
            prev_starts = [s for s in recent_starts.get(vid or "", []) if start - s < 7 * 86400]
            prior_7d = len(prev_starts)
            if vid:
                prev_starts.append(start)
                recent_starts[vid] = prev_starts
            r = reward(t, base, kpm_valid_after)
            if r is None or not vid:
                continue
            f = t.get("music") if isinstance(t.get("music"), Mapping) else features.get(vid)
            x = track_features(f, history_plays=history_counts.get(vid, 0), plays_7d=prior_7d)
            if x is None:
                continue
            w = 0.5 ** (max(0.0, now - start) / 3600.0 / half_life_h)
            obs.append((x, float(r), w))
            for i in range(d):
                xi = x[i] * w
                b[i] += xi * float(r)
                for j in range(i, d):
                    A[i][j] += xi * x[j]

        for i in range(d):
            for j in range(i):
                A[i][j] = A[j][i]

        A_inv = _invert_spd(A)
        mean = [sum(A_inv[i][j] * b[j] for j in range(d)) for i in range(d)]

        # Estimate residual variance (bounded below so exploration never collapses to zero).
        wsum = sum(w for _, _, w in obs)
        if wsum > 2.0:
            rss = sum(w * (r - sum(m * xi for m, xi in zip(mean, x, strict=True))) ** 2 for x, r, w in obs)
            noise_var = max(0.35, min(4.0, rss / wsum))
        else:
            noise_var = 1.0

        cov = [[noise_var * A_inv[i][j] for j in range(d)] for i in range(d)]
        return cls(mean, cov, len(obs), noise_var)

    def sample_weights(self, rng: random.Random | None = None) -> list[float]:
        """Draw one weight vector from the posterior N(mean, cov) for Thompson sampling."""
        rng = rng or random.Random()
        z = [rng.gauss(0.0, 1.0) for _ in self.mean]
        return [self.mean[i] + sum(self._chol[i][k] * z[k] for k in range(i + 1)) for i in range(len(self.mean))]

    def predict(
        self,
        f: Mapping[str, Any] | None,
        *,
        history_plays: int = 0,
        plays_7d: int = 0,
        sampled_w: list[float] | None = None,
    ) -> dict[str, float] | None:
        """Predicted reward mean, epistemic sd, and optional Thompson draw for one track."""
        x = track_features(f, history_plays=history_plays, plays_7d=plays_7d)
        if x is None:
            return None
        mu = sum(m * xi for m, xi in zip(self.mean, x, strict=True))
        var = sum(x[i] * self.cov[i][j] * x[j] for i in range(len(x)) for j in range(len(x)))
        sd = math.sqrt(max(0.0, var))
        draw = sum(w * xi for w, xi in zip(sampled_w, x, strict=True)) if sampled_w is not None else mu
        return {"mean": round(mu, 3), "sd": round(sd, 3), "draw": round(draw, 3)}

    def weights_summary(self, top_k: int = 4) -> dict[str, Any]:
        """Most influential learned positive and negative non-bias feature weights."""
        named = [(FEATURE_NAMES[i], round(self.mean[i], 3)) for i in range(1, len(FEATURE_NAMES))]
        pos = sorted((kv for kv in named if kv[1] > 0.01), key=lambda kv: -kv[1])[:top_k]
        neg = sorted((kv for kv in named if kv[1] < -0.01), key=lambda kv: kv[1])[:top_k]
        return {
            "n_obs": self.n_obs,
            "bias": round(self.mean[0], 3),
            "positive": pos,
            "negative": neg,
            "weights": dict(named),
        }


def history_count_map(history_cuts: list[dict[str, Any]] | None) -> Counter[str]:
    out: Counter[str] = Counter()
    for row in history_cuts or ():
        if vid := row.get("videoId"):
            out[vid] += int(row.get("plays") or 0)
    return out
