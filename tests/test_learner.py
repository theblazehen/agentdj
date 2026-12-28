import random

import pytest

from agentdj.learners.bandit import BanditLearner, daypart, lane, reward


def t(**kw):
    base = {"start": 1_800_000_000.0, "ended": "natural", "heard": 200, "heard_frac": 1.0, "face": 0.9, "feedback": []}
    return {**base, **kw}


@pytest.mark.parametrize(
    ("track", "expected"),
    [
        (t(feedback=["like"]), 2.3),
        (t(feedback=["dislike"], ended="dislike_skip", heard=20, heard_frac=0.1), -3.5),
        (t(feedback=["said: what a banger"]), 1.8),
        (t(feedback=["said: less of this please"]), -0.45),
        (t(ended="user_skip", heard=200, heard_frac=0.9), -0.3),
        (t(ended="agent_skip"), None),
        (t(ended="natural", face=0.1), None),
        (t(ended="user_skip", heard=10, heard_frac=0.05, face=0.0), -1.5),
    ],
)
def test_reward(track, expected):
    got = reward(track)
    assert got == (pytest.approx(expected) if expected is not None else None)


def test_behaviour_terms_use_the_rolling_baseline():
    base = {"kpm": (50.0, 10.0), "frown": (0.02, 0.01), "smile": (0.02, 0.01)}
    assert reward(t(kpm=70, frown=0.02, smile=0.02), base) == pytest.approx(0.3 + 0.5)
    assert reward(t(kpm=500, frown=0.02, smile=0.02), base) == pytest.approx(0.3 + 0.75)  # clipped at 3 sd


def test_lane_from_features():
    f = {"aggressive": 0.8, "relaxed": 0.1, "voice": 0.4, "electronic": 0.9, "genres": [["Electronic---Electro", 0.5]]}
    assert lane({"music": f}, {}) == "driving"
    assert lane({"videoId": "v"}, {"v": {**f, "aggressive": 0.3}}) in ("house", "synthwave")
    assert lane({"videoId": "none"}, {}) is None


def test_ntest_exact_permutation():
    plays = [t(tag="a", feedback=["like"]) for _ in range(3)] + [
        t(tag="b-1", ended="user_skip", heard=5) for _ in range(3)
    ]
    res = BanditLearner().ntest(plays, {}, "a", "b*")
    assert (res["n_a"], res["n_b"]) == (3, 3) and res["effect"] == pytest.approx(3.8)
    assert res["p"] == pytest.approx(0.1)  # 2 of 20 splits are as extreme


def test_lanes_suggests_a_known_lane():
    f = {"aggressive": 0.8, "relaxed": 0.1, "voice": 0.2, "electronic": 0.9, "genres": [["Electronic---Big Beat", 0.6]]}
    plays = [t(videoId="v", feedback=["like"]) for _ in range(5)]
    res = BanditLearner().lanes(plays, {"v": f}, ("morning", True), 1_800_000_000.0, rng=random.Random(0))
    by = {x["lane"]: x for x in res["lanes"]}
    assert by["driving"]["n_lane"] == 5 and res["lanes"][0]["lane"] == "driving"


def test_active_typing_counts_as_at_desk_when_camera_misses_face():
    base = {"kpm": (50.0, 10.0), "frown": (0.02, 0.01), "smile": (0.02, 0.01)}
    # Low face coverage (4%) while actively typing (127 kpm): must NOT be dropped as away,
    # must score kpm z-score (clipped at +3 sd -> +0.75), and must NOT score noisy frown/smile.
    got = reward(t(face=0.04, kpm=127, frown=0.9, smile=0.0), base)
    assert got == pytest.approx(0.3 + 0.75)
    # Same low face with no keyboard/mouse input stays None (away).
    assert reward(t(face=0.04, kpm=0, cpm=0), base) is None


def test_baselines_and_posteriors_include_low_face_active_typing():
    f = {"aggressive": 0.8, "relaxed": 0.1, "voice": 0.2, "electronic": 0.9, "genres": [["Electronic---Big Beat", 0.6]]}
    plays = [t(videoId="v", face=0.05, kpm=100, frown=0.5, start=1_800_000_000.0 + i * 300) for i in range(6)]
    res = BanditLearner().lanes(
        plays, {"v": f}, (daypart(1_800_000_000.0), True), 1_800_002_000.0, rng=random.Random(0)
    )
    by = {x["lane"]: x for x in res["lanes"]}
    assert by["driving"]["n_lane"] == 6 and by["driving"]["n"] == 6
