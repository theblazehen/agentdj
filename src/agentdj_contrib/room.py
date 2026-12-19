"""Speech from an always-on room recorder whose transcripts (diarized JSONL) live on another host,
read over ssh. The transcripts run minutes behind, so they give social context after the fact and
catch remarks about the music, not live state. Lyrics from the speakers can get transcribed too.

Raises `overheard` wakes for short lines about music (long run-on lines are a video or podcast
narrating); the wake engine delivers them only while music plays, at most every 10 minutes.
Transcript lines are held in memory for two hours. What reaches the agent (the latest line in the
track wake's context, the quoted lines of an overheard wake) is sensor text: delivered with the
wake, and kept in the store only for [retention] sensor_text_h hours, never in the daemon's log.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import Counter
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import BaseSensor, Candidate, Poll, Retention

MUSIC_TALK = r"\b(song|music|track|tune|banger|skip|playlist|dj|volume|turn (it|this|that) (up|down|off))\b"
TAGS = re.compile(r"[(\[][^)\]]*[)\]]")
KEEP_S = 7200


def parse(raw: str) -> list[dict]:
    """Transcript JSONL -> speech lines; sweeps and bracketed noise markers ("[music]") dropped."""
    lines = []
    for row in raw.splitlines():
        try:
            d = json.loads(row)
        except ValueError:
            continue
        text = (d.get("text") or "").strip()
        if d.get("pass") == "sweep" or not text or text.startswith("[") or "start_ms" not in d:
            continue
        lines.append({"ms": d["start_ms"], "t": d["start_ms"] / 1000, "speaker": d.get("speaker"), "text": text})
    return lines


class RoomSensor(BaseSensor):
    name = "room"
    retention: Mapping[str, Retention] = {}

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        c = self.config
        self.host = c.get("host", "")
        self.path = c.get("path", "")  # remote JSONL path; {date} becomes YYYY-MM-DD
        self.every_s = float(c.get("every_s", 60))
        self.max_words = int(c.get("max_words", 30))
        self.talk = re.compile(c.get("music_talk", MUSIC_TALK), re.I)
        self.lines: dict[int, dict] = {}
        self.mentions: list[dict] = []
        self.started = time.time()

    def fetch(self, n: int = 150) -> list[dict]:
        path = self.path.format(date=time.strftime("%Y-%m-%d"))
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", self.host, f"tail -n {n} {path}"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
        return parse(out)

    def add(self, lines: list[dict], now: float) -> None:
        with self.lock:
            for x in lines:
                # older lines were pruned; re-reading them must not count as new
                if x["ms"] in self.lines or x["t"] < now - KEEP_S:
                    continue
                self.lines[x["ms"]] = x
                spoken = TAGS.sub("", x["text"])  # "(Music)", "[Applause]": the transcriber's sound labels, not speech
                if x["t"] > self.started and len(spoken.split()) <= self.max_words and self.talk.search(spoken):
                    self.mentions.append(x)
            cutoff = (now - KEEP_S) * 1000
            self.lines = {k: v for k, v in self.lines.items() if k > cutoff}

    def recent(self, now: float, mins: float = 15) -> str:
        with self.lock:
            lines = [x for x in self.lines.values() if x["t"] > now - mins * 60]
            newest = max((x["t"] for x in self.lines.values()), default=None)
        if newest is None:
            return "room: no transcript yet"
        who = Counter(x["speaker"] for x in lines)
        last = max(lines, key=lambda x: x["t"]) if lines else None
        said = f'; latest: {last["speaker"]}: "{last["text"]}"' if last else ""
        return (
            f"room (transcript runs {int((now - newest) / 60)} min behind): last {mins:.0f} min {len(lines)} "
            f"speech lines, {dict(who.most_common(3))}{said}"
        )

    def poll(self, now: float) -> Poll:
        with self.lock:
            said, self.mentions = self.mentions, []
        cands = []
        if said:
            quotes = "; ".join(
                f'{x["speaker"]} at {time.strftime("%H:%M", time.localtime(x["t"]))}: "{x["text"]}"' for x in said
            )
            cands.append(
                Candidate(
                    "overheard",
                    "music talk in the room transcript (runs minutes behind; may be lyrics)",
                    gap_s=600,
                    detail=quotes,
                )
            )
        return Poll(candidates=cands, context=self.recent(now))

    def run(self) -> None:
        if not (self.host and self.path):
            self.log("needs host and path")
            return
        while not self.stopping.is_set():
            try:
                self.add(self.fetch(), time.time())
            except (subprocess.TimeoutExpired, OSError) as e:
                self.log(str(e))
            self.stopping.wait(self.every_s)
