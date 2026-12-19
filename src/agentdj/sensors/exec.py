"""Exec sensors: any executable is a sensor when it speaks JSON lines on stdout, like Telegraf's
exec/execd inputs. A `[sensors.<name>]` table with a `command` makes `<name>` one (see
docs/exec-sensors.md for the protocol and how to write one).

- `mode = "stream"`: one long-running process, read continuously; restarted with backoff when it
  exits, killed on stop.
- `mode = "poll"`: run every `interval_s`; it prints its lines and exits (killed after `timeout_s`).

The first line is a hello declaring every field with a type and a retention; the store enforces
the retention exactly as for in-process sensors, and fields the hello did not declare, or values of
the wrong type, are rejected. Readings are averaged into the 10 s bucket. Wakes become sensor
candidates whose text is sensor text (kept only for [retention] sensor_text_h). Everything runs on
the sensor's own threads: `poll()` and `take()` only read memory, so a hung or crashing process
never stalls the daemon tick.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import IO, Any

from agentdj.plugins import FIELD_NAME, Candidate, Poll, Retention, SensorContext
from agentdj.summary import FIELD_TYPES

TYPES = ("number", "text", "map")
RETENTIONS = ("raw", "aggregated", "discarded")
KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")
CORE_KINDS = {
    "track",
    "early",
    "queue_empty",
    "stopped",
    "paused",
    "away",
    "back",
    "feedback",
    "load_failed",
    "no_player",
}
MAX_LINE = 65536  # longer stdout lines are dropped
TEXT_MAX = 200  # characters in a text field
WAKE_TEXT_MAX = 500
READINGS_MAX = 1000  # readings kept per field per bucket
MAP_KEYS_MAX = 256  # distinct keys of one map field kept per bucket
HEALTHY_S = 60.0  # a stream process that ran this long restarts with the initial backoff again


class HelloError(ValueError):
    pass


def parse_hello(line: bytes | str) -> tuple[str, dict[str, tuple[str, Retention]]]:
    """The hello line -> (name, {field: (type, retention)}); HelloError when it is not one."""
    try:
        msg = json.loads(line)
    except ValueError as e:
        raise HelloError(f"first line is not JSON ({e})") from None
    h = msg.get("hello") if isinstance(msg, dict) else None
    if not isinstance(h, dict) or not isinstance(h.get("name"), str) or not isinstance(h.get("fields"), dict):
        raise HelloError('first line must be {"hello": {"name": ..., "fields": {...}}}')
    fields: dict[str, tuple[str, Retention]] = {}
    for f, spec in h["fields"].items():
        if not FIELD_NAME.fullmatch(f):
            raise HelloError(f"field name {f!r} must be a letter or _ followed by up to 63 letters, digits or _")
        if not isinstance(spec, dict) or spec.get("type") not in TYPES or spec.get("retention") not in RETENTIONS:
            raise HelloError(f"field {f!r} needs a type (number|text|map) and a retention (raw|aggregated|discarded)")
        if (builtin := FIELD_TYPES.get(f)) is not None and builtin != spec["type"]:
            raise HelloError(f"field {f!r} is a built-in field of type {builtin}; declare it as that or rename it")
        fields[f] = (spec["type"], spec["retention"])
    return h["name"], fields


def _number(v: Any) -> bool:
    """A finite number a float can hold (a JSON integer may have hundreds of digits)."""
    if not isinstance(v, int | float) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def valid(kind: str, v: Any) -> bool:
    if kind == "number":
        return _number(v)
    if kind == "text":
        return isinstance(v, str) and len(v) <= TEXT_MAX
    return isinstance(v, dict) and all(isinstance(k, str) and _number(x) for k, x in v.items())


def fold(kind: str, values: list[Any]) -> Any:
    """A bucket's readings of a number or text field: numbers averaged, the last text."""
    if kind == "number":
        return round(statistics.fmean(values), 4)
    return values[-1]


class MapSum:
    """A bucket's readings of one map field, summed per key as they arrive (a key missing from a
    reading counts as 0), so folding them costs one pass over the keys. At most MAP_KEYS_MAX
    distinct keys are kept; keys first seen after that are dropped."""

    __slots__ = ("n", "sums")

    def __init__(self) -> None:
        self.n = 0
        self.sums: dict[str, float] = {}

    def __len__(self) -> int:
        return self.n

    def add(self, v: Mapping[str, float]) -> bool:
        """Add one reading; False when some of its keys were dropped."""
        self.n += 1
        kept = True
        for k, x in v.items():
            if k in self.sums:
                self.sums[k] += x
            elif len(self.sums) < MAP_KEYS_MAX:
                self.sums[k] = x
            else:
                kept = False
        return kept

    def mean(self) -> dict[str, float]:
        return {k: round(s / self.n, 4) for k, s in sorted(self.sums.items())}


class ExecSensor:
    def __init__(self, name: str, config: Mapping[str, Any]) -> None:
        c = dict(config)
        cmd = c.get("command")
        argv = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd or []]
        if not argv:
            raise ValueError(f"exec sensor {name}: empty command")
        self.name = name
        self.mode = c.get("mode", "stream")
        if self.mode not in ("stream", "poll"):
            raise ValueError(f"exec sensor {name}: mode must be stream or poll, not {self.mode!r}")
        self.interval_s = float(c.get("interval_s", 30))
        self.timeout_s = float(c.get("timeout_s", self.interval_s))
        self.hello_timeout_s = float(c.get("hello_timeout_s", 10))
        self.backoff_s = float(c.get("backoff_s", 1))
        self.backoff_max_s = float(c.get("backoff_max_s", 300))
        nice = int(c.get("nice", 10))
        self.argv = ["nice", "-n", str(nice), *argv] if nice and shutil.which("nice") else argv
        self.env = {**os.environ, **{str(k): str(v) for k, v in (c.get("env") or {}).items()}}
        self.cwd = os.path.expanduser(c["cwd"]) if c.get("cwd") else None
        self.fields: dict[str, tuple[str, Retention]] = {}
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.ctx: SensorContext | None = None
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.readings: dict[str, list[Any] | MapSum] = {}  # this bucket's, per field (MapSum for maps)
        self.candidates: list[Candidate] = []
        self.latest: dict[str, Any] = {}  # discarded fields' latest values, memory only
        self.starts = 0
        self._warned: set[str] = set()

    @property
    def retention(self) -> dict[str, Retention]:
        """As declared by the latest hello (nothing before the first one)."""
        return {f: r for f, (_, r) in self.fields.items()}

    def log(self, msg: str) -> None:
        if self.ctx:
            self.ctx.log(f"{self.name}: {msg}")

    def _warn(self, msg: str) -> None:
        if msg not in self._warned:
            self._warned.add(msg)
            self.log(msg)

    # -- Sensor protocol

    def start(self, ctx: SensorContext) -> None:
        self.ctx = ctx
        self.thread = threading.Thread(target=self._supervise, name=f"exec-{self.name}", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        with self.lock:
            proc = self.proc
        if proc:
            self._kill(proc)
        if self.thread:
            self.thread.join(5)

    def take(self) -> dict[str, Any]:
        with self.lock:
            readings, self.readings = self.readings, {}
            fields = dict(self.fields)
        return {
            f: vs.mean() if isinstance(vs, MapSum) else fold(fields[f][0], vs)
            for f, vs in readings.items()
            if f in fields and vs
        }

    def poll(self, now: float) -> Poll:
        """Wake candidates, and the latest value of each discarded field as live `<name>.<field>`
        (None before the first reading since the hello)."""
        with self.lock:
            cands, self.candidates = self.candidates, []
            live = {f"{self.name}.{f}": self.latest.get(f) for f, (_, r) in self.fields.items() if r == "discarded"}
        return Poll(live=live, candidates=cands)

    # -- the process

    def _supervise(self) -> None:
        delay = self.backoff_s
        while not self.stopping.is_set():
            t0 = time.monotonic()
            try:
                ok = self._run_once()
            except Exception as e:  # a protocol failure this module did not foresee: back off and restart
                self.log(f"{type(e).__name__}: {e}")
                ok = False
            if self.stopping.is_set():
                return
            ran = time.monotonic() - t0
            if self.mode == "poll":
                wait = max(self.interval_s - ran, 0.0) if ok else max(self.interval_s - ran, delay)
                delay = self.backoff_s if ok else min(delay * 2, self.backoff_max_s)
            else:  # a stream process is meant to run for good: any exit is a crash
                if ran >= HEALTHY_S:
                    delay = self.backoff_s
                wait, delay = delay, min(delay * 2, self.backoff_max_s)
                self.log(f"exited; restarting in {wait:g}s")
            self.stopping.wait(wait)

    def _run_once(self) -> bool:
        """Start the process, read its hello and lines until it exits. True when it said hello and
        (in poll mode) exited with 0."""
        try:
            proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
                cwd=self.cwd,
                start_new_session=True,  # its own process group: stop() kills its children too
            )
        except OSError as e:
            self.log(f"cannot start {self.argv[-1] if self.argv[0] == 'nice' else self.argv[0]}: {e}")
            return False
        self.starts += 1
        assert proc.stdout is not None and proc.stderr is not None
        # the process is watched apart from its stdout: once it exits it is reaped, and what it left
        # running in its group (which may hold stdout open) is killed, so the read below reaches EOF
        threading.Thread(target=self._watch, args=(proc,), daemon=True).start()
        with self.lock:
            stopping = self.stopping.is_set()  # stop() sets the flag, then reads self.proc under the lock
            if not stopping:
                self.proc = proc
        if stopping:
            self._kill(proc)
            proc.stdout.close()
            proc.stderr.close()
            return False
        threading.Thread(target=self._stderr, args=(proc.stderr,), daemon=True).start()
        hello = threading.Event()
        timers = [threading.Timer(self.hello_timeout_s, lambda: hello.is_set() or self._kill(proc, "sent no hello"))]
        if self.mode == "poll":
            timers.append(
                threading.Timer(self.timeout_s, self._kill, (proc, f"still running after {self.timeout_s:g}s"))
            )
        for t in timers:
            t.daemon = True
            t.start()
        ok = False
        try:
            first = self._readline(proc.stdout)
            if first is None:
                raise HelloError("printed no hello line")
            self._hello(first)
            hello.set()
            while (line := self._readline(proc.stdout)) is not None and not self.stopping.is_set():
                self._line(line)
            ok = True
        except HelloError as e:
            self.log(f"hello rejected: {e}")
        finally:
            for t in timers:
                t.cancel()
            if self.mode == "stream" or not ok:
                self._kill(proc)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(5)
            self._kill(proc)  # a poll process that closed stdout but did not exit
            proc.stdout.close()
            with self.lock:
                self.proc = None
        if ok and self.mode == "poll" and proc.returncode != 0:
            self.log(f"exited with {proc.returncode}")
            return False
        return ok

    def _readline(self, f: IO[bytes]) -> bytes | None:
        """The next line that fits MAX_LINE (longer ones are dropped); None at EOF."""
        while line := f.readline(MAX_LINE + 1):
            if len(line) <= MAX_LINE or line.endswith(b"\n"):
                return line
            self._warn(f"dropping stdout lines longer than {MAX_LINE} bytes")
            while (rest := f.readline(MAX_LINE + 1)) and not rest.endswith(b"\n"):
                pass
        return None

    def _hello(self, line: bytes) -> None:
        name, fields = parse_hello(line)
        if name != self.name:
            self._warn(f"hello names itself {name!r}; its fields are stored as sensor {self.name!r}")
        assert self.ctx is not None
        try:
            self.ctx.declare(self.name, {f: r for f, (_, r) in fields.items()})
        except ValueError as e:  # e.g. a field another sensor owns
            raise HelloError(str(e)) from None
        with self.lock:
            old = self.fields  # readings of a field whose type changed cannot be folded under the new one
            self.readings = {
                f: vs for f, vs in self.readings.items() if f in fields and old.get(f, ("",))[0] == fields[f][0]
            }
            self.fields = fields
            self.latest = {}

    def _line(self, line: bytes) -> None:
        if not line.strip():
            return
        try:
            msg = json.loads(line)
        except ValueError:
            self._warn("dropping stdout lines that are not JSON")
            return
        if not isinstance(msg, dict) or not ("fields" in msg or "wake" in msg):
            self._warn('dropping lines without "fields" or "wake"')
            return
        if isinstance(vals := msg.get("fields"), dict):
            with self.lock:
                for f, v in vals.items():
                    spec = self.fields.get(f)
                    if spec is None:
                        self._warn(f"rejecting field {f!r}: not declared in the hello")
                    elif not valid(spec[0], v):
                        self._warn(f"rejecting a value of {f!r}: not a {spec[0]}")
                    elif spec[1] == "discarded":  # never stored: only its latest value, live in status
                        self.latest[f] = v
                    elif spec[0] == "map":
                        acc = self.readings.setdefault(f, MapSum())
                        if len(acc) < READINGS_MAX and not acc.add(v):  # type: ignore[union-attr]
                            self._warn(f"dropping keys of {f!r} beyond {MAP_KEYS_MAX} distinct ones per bucket")
                    elif len(vs := self.readings.setdefault(f, [])) < READINGS_MAX:
                        vs.append(v)  # type: ignore[union-attr]
        if "wake" in msg:
            self._wake(msg["wake"])

    def _wake(self, w: Any) -> None:
        kind, text = (w.get("kind"), w.get("text")) if isinstance(w, dict) else (None, None)
        if not isinstance(kind, str) or not KIND.fullmatch(kind) or kind in CORE_KINDS:
            self._warn(f"rejecting a wake: kind must be a lower-case name other than {sorted(CORE_KINDS)}")
            return
        if not isinstance(text, str) or not text:
            self._warn("rejecting a wake without text")
            return
        gap = w.get("gap_s", 600)
        c = Candidate(kind, f"from sensor {self.name}", float(gap) if _number(gap) else 600.0, text[:WAKE_TEXT_MAX])
        with self.lock:
            self.candidates.append(c)

    def _stderr(self, f: IO[bytes]) -> None:
        with f:
            for line in f:
                if text := line.decode(errors="replace").rstrip():
                    self.log(f"stderr: {text[:500]}")

    def _watch(self, proc: subprocess.Popen) -> None:
        proc.wait()
        self._kill_group(proc)

    def _kill(self, proc: subprocess.Popen, why: str = "") -> None:
        """Stop the process and everything in its process group, even when the process itself has
        already exited and left children behind."""
        if why and proc.poll() is None:
            self.log(f"killing it: {why}")
        self._kill_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(2)

    @staticmethod
    def _kill_group(proc: subprocess.Popen) -> None:
        """SIGTERM the process group (its id is the process's pid: it was started in a new
        session), SIGKILL what is left after 2 s. Once the group is gone it is never signalled
        again, so a reused id cannot be hit."""
        if getattr(proc, "group_gone", False):
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            deadline = time.monotonic() + 2
            try:
                os.killpg(proc.pid, sig)
                while time.monotonic() < deadline:
                    time.sleep(0.02)
                    os.killpg(proc.pid, 0)
            except ProcessLookupError:
                proc.group_gone = True  # type: ignore[attr-defined]
                return
            except PermissionError:
                return
