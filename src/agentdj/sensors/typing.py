"""What the listener is typing about, without keeping the text. Needs the [typing] extra and the
input sensor (which feeds the in-memory typing tap).

Once a minute the characters typed (held only in memory) become, before they are dropped:
- a model2vec embedding (potion-base-8M, numpy only) and the nearest-prototype label;
- topic words: the vocabulary tokens nearest the embedding. The model is static (a text vector is
  the mean of its token vectors), so this recovers the gist as a bag of words, not the text;
- concept scores: projections on hand-made directions (each concept's example phrases minus a
  neutral baseline), e.g. frustration, uncertainty, music talk;
- shape stats: lengths, punctuation, code/digit/caps shares, swear count.
Only those derived values are recorded (store table `typed`); the text is never stored or logged.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import BaseSensor, Retention

PROTOTYPES = {
    "code": [
        "def load(self, path): return json.loads(path.read_text())",
        "if not x: raise ValueError(f'bad {x}')",
        "const ids = items.map((d) => d.id).filter(Boolean);",
        "for i in range(n): total += xs[i]",
    ],
    "shell": [
        "cd ~/Projects/app && git status",
        "git commit -am 'fix' && git push",
        "sudo systemctl restart nginx",
        "ls -la | grep log",
        "uv run pytest -x",
    ],
    "chat": [
        "lol yeah that sounds good",
        "haha ok see you tomorrow",
        "omg thats so cute",
        "ty! will do",
        "wanna grab food later?",
    ],
    "review": [
        "nit: could we rename this to something clearer?",
        "looks good to me, one question about the retry",
        "why is this needed? can we drop it",
        "lgtm, please add a test for the edge case",
    ],
    "agent": [
        "can you fix the bug where the queue stops after a skip",
        "please implement the fallback and run the tests",
        "why did it break? check the logs",
        "make it so that it restarts automatically",
    ],
    "writing": [
        "The plan is to migrate the service next week, after the review.",
        "We decided against it because the cost outweighs the benefit.",
        "Summary of the meeting and next steps for the team.",
    ],
    "search": [
        "how to install rocm on nixos",
        "python numpy ridge regression",
        "best synthwave albums",
        "hyprland bind lua",
    ],
}
NEUTRAL = ["ok", "the file is in the folder", "then we do the next step", "it is what it is", "sure, that works"]
CONCEPTS = {
    "positive": ["this is great", "nice, love it", "awesome, works perfectly", "banger", "thanks so much!"],
    "frustrated": [
        "wtf why is this broken again",
        "ugh ffs",
        "this keeps failing",
        "annoying, not working",
        "this sucks",
    ],
    "unsure": ["maybe, idk", "i guess so?", "not sure if this works", "perhaps, could be", "hmm hard to say"],
    "urgent": ["asap please", "need this right now", "quick, hurry", "urgent fix", "before the deadline today"],
    "asking": [
        "how does this work?",
        "why did it do that?",
        "what is the difference?",
        "can you explain?",
        "is there a way to",
    ],
    "instructing": ["do this", "make it so that", "fix the bug", "add a test", "run it again and check"],
    "music": [
        "this song is a banger",
        "skip this track",
        "play the album",
        "nice beat and vocals",
        "the dj picked a good tune",
    ],
    "hardware": [
        "firmware build for the board",
        "flash the chip",
        "sensor readings on the pcb",
        "ICD revision",
        "i2c bus voltage",
    ],
    "software": [
        "deploy the service",
        "refactor the function",
        "the api returns an error",
        "write unit tests",
        "merge the pull request",
    ],
    "social": ["dinner tonight?", "see you tomorrow", "love you", "lets meet up", "call me later"],
    "gaming": ["build more bases", "send the troops", "the raid starts", "drones and turrets", "level up and loot"],
    "tired": ["so tired", "need sleep", "brain is fried", "need coffee", "exhausted today"],
    "excited": ["omg yes!", "this is so cool", "cant wait", "hell yeah", "lets go!"],
}
SWEARS = {"fuck", "fucking", "shit", "damn", "wtf", "ffs", "ugh", "crap"}
CODE_CHARS = set("{}()[];=<>_/\\|&*#$`")
MIN_WORDS = 4


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


def text_stats(text: str) -> dict[str, float]:
    toks, n = text.split(), max(len(text), 1)
    return {
        "chars": len(text),
        "word_len": r(statistics.fmean(len(t) for t in toks), 1) if toks else 0.0,
        "questions": text.count("?"),
        "exclaims": text.count("!"),
        "lines": text.count("\n"),
        "code_frac": r(sum(c in CODE_CHARS for c in text) / n, 3),
        "digit_frac": r(sum(c.isdigit() for c in text) / n, 3),
        "caps_frac": r(sum(c.isupper() for c in text) / n, 3),
        "swears": sum(t.strip(".,!?").lower() in SWEARS for t in toks),
    }


class TypingSensor(BaseSensor):
    name = "typing"
    retention: Mapping[str, Retention] = {"typed": "raw", "typed_mood": "raw"}

    def __init__(self, config: Mapping[str, Any] | None = None, model: Any = None) -> None:
        super().__init__(config)
        self.model_name = self.config.get("model", "minishlab/potion-base-8M")
        self.minute_s = float(self.config.get("minute_s", 60))
        self.model = model
        self.latest: tuple[float, str, list[str]] | None = None
        if model is not None:
            self._prepare(model)

    @staticmethod
    def _unit(v: Any) -> Any:
        import numpy as np

        return v / (np.linalg.norm(v, axis=-1, keepdims=True) + 1e-9)

    def _prepare(self, model: Any) -> None:
        import numpy as np

        inv = {i: t for t, i in model.tokenizer.get_vocab().items()}
        self.vocab = [inv.get(i, "") for i in range(len(model.embedding))]
        # whole-word vocab only: continuation pieces ("##ette") are generic and crowd out topics
        self.vocab_ok = np.array([len(t) > 2 and t.isalpha() for t in self.vocab])
        self.vocab_vecs = self._unit(np.asarray(model.embedding, np.float32))
        self.labels = list(PROTOTYPES)
        self.protos = np.stack([self._unit(model.encode(PROTOTYPES[k]).mean(0)) for k in self.labels])
        neutral = self._unit(model.encode(NEUTRAL).mean(0))
        self.axes = {c: self._unit(model.encode(ex).mean(0)) - neutral for c, ex in CONCEPTS.items()}
        self.model = model

    def decode_topic(self, e: Any, k: int = 15) -> list[str]:
        """Vocabulary words nearest an embedding; used for per-play folds of several minutes too."""
        import numpy as np

        if self.model is None:
            return []
        top = np.argsort(np.where(self.vocab_ok, self.vocab_vecs @ np.asarray(e, np.float32), -9.0))[::-1][:k]
        return [self.vocab[int(i)] for i in top]

    def take(self) -> dict[str, Any]:
        with self.lock:
            x = self.latest
        fresh = x is not None and time.time() - x[0] < 70
        return {"typed": x[1] if fresh and x else None, "typed_mood": x[2] if fresh and x else None}

    def minute(self, now: float) -> dict | None:
        """Take the last minute's characters from the tap, record their derived values, drop them."""
        assert self.ctx is not None
        text = self.ctx.typing.take()
        words = len(text.split())
        if words < MIN_WORDS or self.model is None:
            return None
        failed = None
        try:
            e = self._unit(self.model.encode([text])[0])
            stats = text_stats(text)
        except Exception as exc:
            # an encoder's message may quote its input: only the exception type leaves this block
            failed = type(exc).__name__
        finally:
            del text
        if failed is not None:
            self.log(f"minute skipped: the encoder raised {failed}")
            return None
        sims = self.protos @ e
        label = self.labels[int(sims.argmax())]
        concepts = {c: r(float(e @ a), 3) for c, a in self.axes.items()}
        mood = [c for c, _ in sorted(concepts.items(), key=lambda kv: -(kv[1] or 0))[:2]]
        with self.lock:
            self.latest = (now, label, mood)
        row = {
            "t": round(now),
            "words": words,
            "label": label,
            "topic": self.decode_topic(e),
            "topic_sim": r(float((self.vocab_vecs[self.vocab_ok] @ e).max())),
            "concepts": concepts,
            "stats": stats,
            "scores": {k: r(s) for k, s in zip(self.labels, sims, strict=True)},
            "emb": [r(v, 3) for v in e],
        }
        self.ctx.record("typed", row)
        return row

    def run(self) -> None:
        """Load the model, then open the typing tap; the tap closes (and drops what it holds)
        whenever this thread ends, so it never holds text without a consumer."""
        assert self.ctx is not None
        try:
            if self.model is None:
                from model2vec import StaticModel

                self._prepare(StaticModel.from_pretrained(self.model_name))
            self.ctx.typing.open(max_age_s=self.minute_s * 1.5)
            while not self.stopping.wait(self.minute_s):
                self.minute(time.time())
        finally:
            self.ctx.typing.close()
