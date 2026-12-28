import json
import math
import random

from agentdj.analyzers.essentia import decode_embedding, encode_embedding
from agentdj.learners.bandit import BanditLearner
from agentdj.slate import (
    _pick_pacing,
    audio_similarity,
    build_slate,
    fmt_slate_compact,
    load_history_cuts,
    normalize_channel,
)

NOW = 1_800_000_000.0
DAY = 86400.0


def _feat(**kw):
    base = {
        "hf": 0.010,
        "flat": 0.015,
        "centroid": 380.0,
        "aggressive": 0.45,
        "relaxed": 0.35,
        "happy": 0.15,
        "sad": 0.10,
        "party": 0.80,
        "dance": 0.95,
        "voice": 0.40,
        "dark": 0.70,
        "acoustic": 0.02,
        "electronic": 0.96,
        "valence": 4.8,
        "arousal": 5.9,
        "bpm": 105.0,
        "vocal_frac": 0.35,
        "genres": [["Electronic---Electro", 0.5]],
    }
    return {**base, **kw}


def _play(vid, title, artist, start, **kw):
    return {
        "videoId": vid,
        "title": title,
        "artist": artist,
        "length": 220,
        "start": start,
        "ended": "natural",
        "heard": 220,
        "heard_frac": 1.0,
        "face": 0.8,
        "feedback": [],
        **kw,
    }


def test_embedding_encode_decode_roundtrip():
    b64 = encode_embedding([3.0, 4.0, 0.0, 0.0])
    assert isinstance(b64, str)
    dec = decode_embedding({"effnet_b64": b64})
    assert dec is not None and len(dec) == 4
    assert math.isclose(dec[0], 0.6, abs_tol=1e-3) and math.isclose(dec[1], 0.8, abs_tol=1e-3)
    assert encode_embedding([0.0, 0.0]) is None
    assert decode_embedding({"effnet_b64": "not-valid-base64!!!"}) is None
    assert decode_embedding({}) is None


def test_audio_similarity_prefers_effnet_and_falls_back_to_scalars():
    f_a = _feat(effnet_b64=encode_embedding([1.0, 0.0, 0.0, 0.0]))
    f_b = _feat(effnet_b64=encode_embedding([0.0, 1.0, 0.0, 0.0]))
    # Identical scalars, orthogonal EffNet embeddings -> EffNet wins (~0.0, not ~1.0).
    assert abs(audio_similarity(f_a, f_b)) < 0.01

    # Without EffNet embeddings, scalar fallback separates dark electronic from bright acoustic.
    dark_el = _feat()
    bright_ac = _feat(
        hf=0.04,
        flat=0.05,
        centroid=900.0,
        aggressive=0.05,
        relaxed=0.90,
        happy=0.80,
        dance=0.20,
        dark=0.05,
        acoustic=0.90,
        electronic=0.05,
        vocal_frac=0.95,
    )
    assert audio_similarity(dark_el, _feat(bpm=108.0)) > 0.9
    assert audio_similarity(dark_el, bright_ac) < 0.0


def test_history_cuts_normalizes_channels_and_filters_non_music(tmp_path):
    rows = [
        {"svc": "YouTube", "videoId": "aaaaaaaaaa1", "title": "Family", "channel": "BadflowerVEVO"},
        {"svc": "YouTube Music", "videoId": "aaaaaaaaaa1", "title": "Family", "channel": "Badflower - Topic"},
        {"svc": "YouTube", "videoId": "aaaaaaaaaa1", "title": "Family", "channel": "Badflower"},
        {"svc": "YouTube", "videoId": "aaaaaaaaaa1", "title": "Family", "channel": "BadflowerVEVO"},
        {"svc": "YouTube", "videoId": "bbbbbbbbbb2", "title": "How to build a PC review", "channel": "Linus Tech Tips"},
        {"svc": "YouTube", "videoId": "bbbbbbbbbb2", "title": "How to build a PC review", "channel": "Linus Tech Tips"},
        {"svc": "YouTube", "videoId": "bbbbbbbbbb2", "title": "How to build a PC review", "channel": "Linus Tech Tips"},
        {"svc": "YouTube", "videoId": "bbbbbbbbbb2", "title": "How to build a PC review", "channel": "Linus Tech Tips"},
    ]
    p = tmp_path / "plays.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert normalize_channel("BadflowerVEVO") == "Badflower"
    assert normalize_channel("Ren - Topic") == "Ren"
    cuts = load_history_cuts(p, min_plays=4)
    assert len(cuts) == 1
    assert cuts[0] == {"videoId": "aaaaaaaaaa1", "title": "Family", "artist": "Badflower", "plays": 4}


def test_build_slate_respects_texture_caps_blocks_and_populates_buckets():
    plays = [
        _play("liked000001", "Edge", "REZZ", NOW - 2 * DAY, feedback=["like"]),
        _play("capped00001", "Cap One", "CappedArt", NOW - 3600),
        _play("capped00002", "Cap Two", "CappedArt", NOW - 7200),
        _play("blocked0001", "No", "BlockedArt", NOW - 3 * DAY),
    ]
    tracks = {
        "liked000001": {"title": "Edge", "artist": "REZZ"},
        "clean_nbr01": {"title": "Acid Rain", "artist": "Lorn"},
        "screechy001": {"title": "Screech", "artist": "HarshArt"},
        "capped00003": {"title": "Cap Three", "artist": "CappedArt"},
        "blocked0002": {"title": "Still No", "artist": "BlockedArt"},
        "probe_tr001": {"title": "Slow Burn", "artist": "IndieBand"},
    }
    features = {
        "liked000001": _feat(),
        "clean_nbr01": _feat(hf=0.004, flat=0.005, bpm=110.0),
        "screechy001": _feat(hf=0.060, flat=0.090),
        "capped00003": _feat(hf=0.005, flat=0.005),
        "blocked0002": _feat(hf=0.005, flat=0.005),
        "probe_tr001": _feat(
            electronic=0.05, acoustic=0.60, dark=0.10, genres=[["Rock---Indie Rock", 0.7]], hf=0.012, flat=0.018
        ),
    }
    history_cuts = [
        {"videoId": "deepcut0001", "title": "Money Game, Pt. 2", "artist": "Ren", "plays": 44},
        {"videoId": "blocked0002", "title": "Still No", "artist": "BlockedArt", "plays": 99},
    ]
    res = build_slate(
        plays,
        features,
        tracks,
        now=NOW,
        blocked={"blockedart"},
        history_cuts=history_cuts,
        learner=BanditLearner(),
        n=6,
        max_artist_per_day=2,
        max_hf=0.030,
        max_flat=0.055,
        rng=random.Random(42),
    )
    vids = {c["videoId"] for c in res["candidates"]}
    buckets = {c["bucket"] for c in res["candidates"]}
    assert "clean_nbr01" in vids
    assert "deepcut0001" in vids
    assert "probe_tr001" in vids
    assert "screechy001" not in vids
    assert "capped00003" not in vids
    assert "blocked0002" not in vids
    assert {"liked_neighbor", "deep_cut", "probe"} <= buckets
    assert "cappedart" in res["capped_artists"]
    assert "slate: pacing=" in fmt_slate_compact(res)

    # Disabling the texture gate lets the harsh track enter.
    raw = build_slate(
        plays,
        features,
        tracks,
        now=NOW,
        blocked={"blockedart"},
        max_hf=None,
        max_flat=None,
        rng=random.Random(42),
    )
    assert "screechy001" in {c["videoId"] for c in raw["candidates"]}


def test_pacing_biases_toward_pivot_on_a_lane_streak():
    modes = [_pick_pacing(["driving", "driving", "driving"], random.Random(i))[0] for i in range(200)]
    assert modes.count("pivot") > modes.count("ride") * 3
