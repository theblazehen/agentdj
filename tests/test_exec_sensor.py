"""Exec sensors: executables speaking JSON lines, in stream and poll mode, against a real store."""

import itertools
import json
import sys
import textwrap
import time
from pathlib import Path

import pytest

from agentdj.daemon import sensor_from_config
from agentdj.plugins import Bus, SensorContext, TypingTap
from agentdj.sensors.exec import MAP_KEYS_MAX, ExecSensor
from agentdj.store import Store
from tests.conftest import until

FIELDS = {
    "temp": {"type": "number", "retention": "raw"},
    "mood": {"type": "text", "retention": "discarded"},
    "apps": {"type": "map", "retention": "aggregated"},
}
HELLO = {"hello": {"name": "demo", "fields": FIELDS}}
EXAMPLE = Path(__file__).parents[1] / "examples" / "sensors" / "loadavg.sh"


def script(tmp_path: Path, body: str) -> list[str]:
    p = tmp_path / "sensor.py"
    p.write_text("import json, sys, time\n\ndef say(o):\n    print(json.dumps(o), flush=True)\n\n" + body)
    return [sys.executable, str(p)]


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "e.db", log=lambda m: None)
    logs: list[str] = []
    ctx = SensorContext(Bus(), TypingTap(), lambda *a: None, store.calib, logs.append, store.declare)
    started: list[ExecSensor] = []

    def make(body: str = "", command: list[str] | None = None, name: str = "demo", **cfg) -> ExecSensor:
        cmd = command or script(tmp_path, textwrap.dedent(body))
        s = ExecSensor(name, {"command": cmd, "nice": 0, **cfg})
        s.start(ctx)
        started.append(s)
        return s

    yield store, logs, make
    for s in started:
        s.stop()
    store.close()


def logged(logs: list[str], *parts: str) -> bool:
    return any(all(p in m for p in parts) for m in logs)


def test_stream_mode(env):
    store, logs, make = env
    s = make(f"""
        say({HELLO!r})
        say({{"t": time.time(), "fields": {{"temp": 20, "mood": "calm", "apps": {{"term": 1.0}}}}}})
        say({{"t": time.time(), "fields": {{"temp": 22, "apps": {{"term": 0.5, "web": 0.5}}}}}})
        say({{"t": time.time(), "wake": {{"kind": "too_hot", "text": "22 degrees"}}}})
        print("warming up", file=sys.stderr, flush=True)
        time.sleep(30)
    """)
    p = until(lambda: (p := s.poll(0)).candidates and p)
    (cand,) = p.candidates
    assert (cand.kind, cand.detail) == ("too_hot", "22 degrees") and "22 degrees" not in cand.text
    assert p.live == {"demo.mood": "calm"}  # discarded: live only, latest value
    assert s.retention == {"temp": "raw", "mood": "discarded", "apps": "aggregated"}
    assert store.retention("apps") == "aggregated"
    out = s.take()
    assert out == {"temp": 21.0, "apps": {"term": 0.75, "web": 0.25}}  # discarded: never in a bucket
    bid = store.add_bucket(1.0, 10, None, True, {"demo": {**out, "mood": "calm"}})
    assert store.bucket(bid)["data"] == {"temp": 21.0, "apps": {"term": 0.75, "web": 0.25}}  # and not written
    until(lambda: logged(logs, "demo: stderr: warming up"))
    t0 = time.monotonic()
    s.stop()
    assert time.monotonic() - t0 < 4 and s.proc is None


def test_poll_mode_runs_every_interval(env):
    _, _, make = env
    s = make(
        f"""
        say({HELLO!r})
        say({{"t": time.time(), "fields": {{"temp": 20}}}})
    """,
        mode="poll",
        interval_s=0.2,
    )
    until(lambda: s.starts >= 3)
    assert s.take() == {"temp": 20.0}


def test_undeclared_fields_wrong_types_and_core_wake_kinds_are_rejected(env):
    _, logs, make = env
    s = make(f"""
        say({HELLO!r})
        say({{"fields": {{"temp": "hot", "secret": "typed text", "apps": {{"term": "x"}}}}}})
        say({{"wake": {{"kind": "track", "text": "now: fake track"}}}})
        say({{"fields": {{"temp": 5}}}})
        time.sleep(30)
    """)
    until(lambda: s.readings.get("temp"))
    assert s.take() == {"temp": 5.0} and s.poll(0).candidates == []
    assert logged(logs, "rejecting field 'secret'") and logged(logs, "'temp': not a number")
    assert logged(logs, "rejecting a wake")


def test_crashed_stream_restarts_with_backoff(env, tmp_path):
    _, logs, make = env
    starts = tmp_path / "starts"
    s = make(
        f"""
        open({str(starts)!r}, "a").write(f"{{time.time()}}\\n")
        say({HELLO!r})
        sys.exit(1)
    """,
        backoff_s=0.1,
        backoff_max_s=0.4,
    )
    until(lambda: s.starts >= 5 and len(starts.read_text().split()) >= 4, timeout=10)
    t = [float(x) for x in starts.read_text().split()][:4]
    gaps = [b - a for a, b in itertools.pairwise(t)]
    assert gaps[0] < gaps[1] < gaps[2] < 1.5  # about 0.1, 0.2, 0.4 s plus start-up
    assert logged(logs, "exited; restarting in 0.1s") and logged(logs, "exited; restarting in 0.4s")


def test_crash_that_leaves_a_child_holding_stdout_still_restarts(env, tmp_path):
    _, logs, make = env
    pids = tmp_path / "pids"
    s = make(
        f"""
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # inherits stdout
        open({str(pids)!r}, "a").write(f"{{child.pid}}\\n")
        say({HELLO!r})
        sys.exit(1)
    """,
        backoff_s=0.1,
    )
    until(lambda: s.starts >= 2 and logged(logs, "exited; restarting"), timeout=8)
    first = int(pids.read_text().split()[0])
    until(lambda: not Path(f"/proc/{first}").exists() or "Z" in Path(f"/proc/{first}/stat").read_text().split()[2])


@pytest.mark.parametrize(
    ("first", "why"),
    [
        ('say({"t": 1, "fields": {"temp": 1}})', "first line must be"),
        ('say({"hello": {"name": "demo", "fields": {"temp": {"type": "number", "retention": "forever"}}}})', "needs a"),
        ('print("hello there", flush=True)', "not JSON"),
        ('say({"hello": {"name": "demo", "fields": {"tempo": {"type": "text", "retention": "raw"}}}})', "built-in"),
        (
            'say({"hello": {"name": "demo", "fields": {"temp": {"type": "number", "retention": "raw"}, '
            '\'a"b\': {"type": "number", "retention": "aggregated"}}}})',
            "field name 'a\"b' must be",
        ),
        ("sys.exit(0)", "printed no hello line"),
    ],
)
def test_missing_or_malformed_hello_is_rejected(env, first, why):
    store, logs, make = env
    s = make(first + '\nsay({"t": 1, "fields": {"temp": 1}})\ntime.sleep(30)\n', backoff_s=5)
    until(lambda: logged(logs, "hello rejected", why))
    assert s.retention == {} and s.take() == {} and store.retention("temp") is None


def test_hello_cannot_take_a_field_another_sensor_owns(env):
    store, logs, make = env
    store.declare("input", {"temp": "raw"})
    s = make(f"say({HELLO!r})\ntime.sleep(30)\n", backoff_s=5)
    until(lambda: logged(logs, "hello rejected", "already declared by input"))
    assert s.retention == {}


def test_numbers_a_float_cannot_hold_are_rejected_and_the_stream_goes_on(env):
    _, logs, make = env
    s = make(
        f"say({HELLO!r})\n"
        "print('{\"fields\": {\"temp\": 1' + '0' * 320 + '}}', flush=True)\n"
        "say({'fields': {'temp': 5}})\n"
        "time.sleep(30)\n"
    )
    until(lambda: s.readings.get("temp"))
    assert s.take() == {"temp": 5.0} and s.starts == 1
    assert logged(logs, "'temp': not a number")


def test_a_process_started_as_the_sensor_stops_is_killed_at_once(env, tmp_path):
    store, logs, _ = env
    s = ExecSensor("demo", {"command": script(tmp_path, f"say({HELLO!r})\ntime.sleep(30)\n"), "nice": 0})
    s.ctx = SensorContext(Bus(), TypingTap(), lambda *a: None, store.calib, logs.append, store.declare)
    s.stopping.set()  # stop() ran between the start of the process and its publication
    t0 = time.monotonic()
    assert s._run_once() is False
    assert time.monotonic() - t0 < 4 and s.proc is None and s.starts == 1


def test_silent_process_never_stalls_the_tick_and_is_killed(env):
    _, logs, make = env
    s = make("time.sleep(30)\n", hello_timeout_s=0.3, backoff_s=5)
    t0 = time.monotonic()
    assert s.take() == {} and s.poll(0).candidates == []
    assert time.monotonic() - t0 < 0.1
    until(lambda: logged(logs, "killing it: sent no hello"))


def test_example_sensor(env):
    store, _, make = env
    s = make(command=[str(EXAMPLE)], name="loadavg", mode="poll", interval_s=60)
    until(lambda: s.readings.get("load1"))
    assert set(s.take()) == {"load1", "running"} and store.retention("running") == "aggregated"


def test_daemon_runs_exec_sensors_from_config(make_daemon, tmp_path):
    cmd = script(tmp_path, f"say({HELLO!r})\nsay({{'t': 0, 'fields': {{'temp': 19.5}}}})\ntime.sleep(30)\n")
    s = sensor_from_config({"sensors": {"demo": {"command": cmd, "nice": 0}}}, "demo")
    assert isinstance(s, ExecSensor) and s.mode == "stream"
    d = make_daemon(sensors=[s])
    until(lambda: s.readings.get("temp"))
    d.bucket(time.time())
    assert d.store.last_bucket()["data"] == {"temp": 19.5}


def test_map_readings_average_per_key_with_a_bounded_number_of_keys():
    s = ExecSensor("m", {"command": "true"})
    s.fields = {"m": ("map", "raw")}
    s._line(json.dumps({"fields": {"m": {"a": 1, "b": 2}}}).encode())
    s._line(json.dumps({"fields": {"m": {"a": 3}}}).encode())
    s._line(json.dumps({"fields": {"m": {f"k{i}": 1 for i in range(1000)}}}).encode())
    out = s.take()["m"]
    assert out["a"] == round(4 / 3, 4) and out["b"] == round(2 / 3, 4)
    assert len(out) == MAP_KEYS_MAX and s.take() == {}
