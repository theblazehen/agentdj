"""Typing: characters go from evdev events to the in-memory tap, become derived values once a
minute, and the text itself never reaches the store (nor its WAL), a bucket or a log."""

import hashlib
import struct
import sys
import time

import numpy as np
import pytest

from agentdj.plugins import Bus, SensorContext, TypingTap
from agentdj.sensors.input import CHARS, EV_FMT, EV_KEY, InputSensor
from agentdj.sensors.typing import TypingSensor
from agentdj.store import Store
from agentdj.summary import typing_fold
from tests.conftest import until

SECRET = "Zyxwvut quokkas whisper PASSWORD hunter2 tonight"
VOCAB = [
    "music",
    "banger",
    "deploy",
    "service",
    "sleep",
    "coffee",
    "tired",
    "code",
    "shell",
    "skip",
    "track",
    "ab",
    "##ing",
]


class FakeModel:
    """model2vec-shaped: a static embedding per vocabulary token; unknown words hash to vectors."""

    def __init__(self, dim: int = 16) -> None:
        rng = np.random.default_rng(0)
        self.embedding = rng.normal(size=(len(VOCAB), dim)).astype(np.float32)
        self.dim = dim
        self.tokenizer = type("Tok", (), {"get_vocab": staticmethod(lambda: {w: i for i, w in enumerate(VOCAB)})})()

    def _word(self, w: str) -> np.ndarray:
        if w in VOCAB:
            return self.embedding[VOCAB.index(w)]
        seed = int.from_bytes(hashlib.sha256(w.encode()).digest()[:4], "little")
        return np.random.default_rng(seed).normal(size=self.dim).astype(np.float32)

    def encode(self, texts):
        return np.stack(
            [np.mean([self._word(w) for w in t.lower().split()] or [np.zeros(self.dim)], axis=0) for t in texts]
        )


def key_events(text: str) -> bytes:
    rev = {}
    for code, (plain, shifted) in CHARS.items():
        rev.setdefault(plain, (code, False))
        rev.setdefault(shifted, (code, True))
    out, t = b"", 1000.0
    for ch in text:
        code, shift = rev[ch]
        seq = ([(42, 1)] if shift else []) + [(code, 1), (code, 0)] + ([(42, 0)] if shift else [])
        for c, v in seq:
            t += 0.05
            out += struct.pack(EV_FMT, int(t), int((t % 1) * 1e6), EV_KEY, c, v)
    return out


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "t.db", log=lambda m: None)
    logs: list[str] = []
    ctx = SensorContext(
        Bus(), TypingTap(), lambda kind, row: store.add_typed(row), store.calib, logs.append, store.declare
    )
    typing = TypingSensor({}, model=FakeModel())
    typing.ctx = ctx
    ctx.typing.open()  # what TypingSensor.run does once the model is ready, without its minute loop
    inp = InputSensor({})
    inp.ctx = ctx
    yield store, ctx, inp, typing, logs, tmp_path
    store.close()


def db_bytes(path) -> bytes:
    return b"".join(p.read_bytes() for p in path.parent.glob(path.name + "*"))


def test_typed_text_becomes_derived_values_only(setup):
    store, ctx, inp, typing, logs, tmp = setup
    inp.feed("kbd", key_events(SECRET), 1000.0)
    now = time.time()
    row = typing.minute(now)
    assert row is not None and row["words"] == len(SECRET.split())
    assert set(row) == {"t", "words", "label", "topic", "topic_sim", "concepts", "stats", "scores", "emb"}
    assert all(w in VOCAB for w in row["topic"])
    assert ctx.typing.take() == ""  # the minute's text is gone from memory
    (stored,) = store.typed_between(now - 10, now + 10)
    assert stored["stats"]["chars"] == len(SECRET) and stored["label"] in typing.labels
    raw = db_bytes(tmp / "t.db")
    for fragment in (SECRET, "Zyxwvut", "quokkas", "hunter2", "PASSWORD"):
        assert fragment.encode() not in raw
    assert not any("quokkas" in m for m in logs)
    take = typing.take()
    assert take["typed"] == row["label"] and "quokkas" not in str(take)


def test_an_encoder_error_quoting_its_input_never_reaches_the_log(setup):
    store, ctx, inp, typing, logs, _ = setup

    class Leaky(FakeModel):
        def encode(self, texts):
            raise ValueError(f"cannot tokenize {texts!r}")

    typing.model = Leaky()
    inp.feed("kbd", key_events(SECRET), 1000.0)
    assert typing.minute(time.time()) is None
    assert ctx.typing.take() == "" and store.typed_between(0, 2e9) == []
    assert logs and not any("quokkas" in m or "hunter2" in m for m in logs)
    assert any("ValueError" in m for m in logs)


def test_typing_fields_in_buckets_hold_labels_and_concepts_only(setup):
    store, *_ = setup
    store.declare("typing", TypingSensor.retention)
    ok = store.add_bucket(1.0, 10, None, True, {"typing": {"typed": "chat", "typed_mood": ["tired", "music"]}})
    assert store.bucket(ok)["data"] == {"typed": "chat", "typed_mood": ["tired", "music"]}
    leak = store.add_bucket(2.0, 10, None, True, {"typing": {"typed": SECRET, "typed_mood": ["hunter2"]}})
    assert store.bucket(leak)["data"] == {}


def test_short_minutes_are_dropped_not_kept(setup):
    store, ctx, inp, typing, *_ = setup
    inp.feed("kbd", key_events("ok sure"), 1000.0)
    assert typing.minute(2000.0) is None
    assert ctx.typing.take() == "" and store.typed_between(0, 3000) == []


def test_backspace_and_shortcuts_edit_the_tap(setup):
    _, ctx, inp, *_ = setup
    ctrl_c = struct.pack(EV_FMT, 1, 0, EV_KEY, 29, 1) + struct.pack(EV_FMT, 1, 1, EV_KEY, 46, 1)
    ctrl_c += struct.pack(EV_FMT, 1, 2, EV_KEY, 46, 0) + struct.pack(EV_FMT, 1, 3, EV_KEY, 29, 0)
    bksp = struct.pack(EV_FMT, 2, 0, EV_KEY, 14, 1) + struct.pack(EV_FMT, 2, 1, EV_KEY, 14, 0)
    inp.feed("kbd", key_events("abc") + ctrl_c + bksp, 3.0)
    assert ctx.typing.take() == "ab"
    counts = inp.take()
    assert counts["keys"] == 6 and counts["bksp"] == 1


def test_tap_keeps_nothing_without_a_typing_sensor():
    tap = TypingTap()
    ctx = SensorContext(Bus(), tap, lambda *a: None, lambda *a: [], lambda m: None, lambda *a: None)
    inp = InputSensor({})
    inp.ctx = ctx
    inp.feed("kbd", key_events("nobody is listening here"), 1.0)
    tap.open()
    assert tap.take() == ""


def test_tap_is_bounded():
    tap = TypingTap()
    tap.open()
    for _ in range(TypingTap.LIMIT + 50):
        tap.put("x")
    assert len(tap.take()) == TypingTap.LIMIT


def test_per_play_fold(setup):
    store, _, inp, typing, *_ = setup
    for i, text in enumerate(("deploy the service tonight now", "skip this track please now", "need coffee so tired")):
        inp.feed("kbd", key_events(text), 1000.0 + i)
        typing.minute(2000.0 + 60 * i)
    fold = typing_fold(store.typed_between(1900, 2300), typing.decode_topic)
    assert fold["minutes"] == 3 and fold["words"] == 14
    whole_words = [w for w in VOCAB if len(w) > 2 and w.isalpha()]
    assert fold["topic"][: len(whole_words)] and set(fold["topic"][: len(whole_words)]) == set(whole_words)
    assert len(fold["concepts"]) == 4 and sum(fold["labels"].values()) == 3
    no_model = typing_fold(store.typed_between(1900, 2300), None)
    assert no_model["topic"] and all(w in VOCAB for w in no_model["topic"])


def test_tap_opens_only_while_the_typing_sensor_runs(monkeypatch):
    tap = TypingTap()
    ctx = SensorContext(Bus(), tap, lambda *a: None, lambda *a: [], lambda m: None, lambda *a: None)
    monkeypatch.setitem(sys.modules, "model2vec", None)  # the [typing] extra is missing
    broken = TypingSensor({})
    broken.start(ctx)
    broken._thread.join(5)
    tap.put("x")
    assert not tap.active and tap.take() == ""

    working = TypingSensor({"minute_s": 60}, model=FakeModel())
    working.start(ctx)
    until(lambda: tap.active)
    for ch in "my password is hunter2":
        tap.put(ch)
    working.stop()
    working._thread.join(5)
    assert not tap.active and tap.take() == ""  # stopping drops what the tap held


def test_tap_drops_text_nobody_took_in_time():
    tap = TypingTap()
    tap.open(max_age_s=0.05)
    for ch in "hunter2":
        tap.put(ch)
    time.sleep(0.1)
    assert tap.take() == ""
