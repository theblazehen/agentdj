# Exec sensors

Any executable can be an agentdj sensor, in any language, if it prints JSON lines on stdout. The
daemon runs it, reads its lines, enforces the retention it declares, and stores what it reports in
the same 10 s buckets as the built-in sensors.

## Configure

A `[sensors.<name>]` table with a `command` makes `<name>` an exec sensor; enable it like any other
sensor:

```toml
[sensors]
enabled = ["input", "window", "loadavg"]

[sensors.loadavg]
command = ["~/bin/loadavg.sh"]   # a list, or a string split like a shell would
mode = "poll"                    # "stream" (default) or "poll"
interval_s = 10                  # poll: run every 10 s
timeout_s = 10                   # poll: kill a run after this long (default: interval_s)
env = { LOADAVG_BUSY = "8" }     # added to the daemon's environment
cwd = "~/bin"
nice = 10                        # niceness of the process (0: as the daemon)
hello_timeout_s = 10             # kill it when no hello arrives in time
backoff_s = 1                    # first wait before restarting a stream process that exited
backoff_max_s = 300              # the wait doubles per crash up to this
```

- `stream`: one long-running process that prints readings as it goes. When it exits it is started
  again after `backoff_s`, doubling per crash up to `backoff_max_s`; a run that lasted a minute or
  more starts the backoff over. The daemon kills it (and its process group) when it stops. When
  the process exits, anything it started in its process group is killed too.
- `poll`: the command runs every `interval_s`, prints its lines and exits. A run that fails (no
  hello, non-zero exit, timeout) delays the next one with the same backoff.

Whatever it prints on stderr goes to the daemon's log. The process never holds up the daemon: it
runs on its own threads, and a hung run is killed.

## Protocol

Every line on stdout is one JSON object.

1. The first line is a hello that declares every field the sensor will report, with its type and
   retention:

   ```json
   {"hello": {"name": "loadavg", "fields": {
     "load1": {"type": "number", "retention": "raw"},
     "running": {"type": "number", "retention": "aggregated"}}}}
   ```

   - A field name is a letter or `_` followed by up to 63 letters, digits or `_`.
   - `type`: `number`, `text` (up to 200 characters) or `map` (an object of names to numbers, such
     as time shares).
   - `retention`: `raw` (kept), `aggregated` (kept for `[retention] aggregated_days`, then only in
     the per-track summaries), or `discarded` (never written; `agentdj status` shows its latest
     value as `<name>.<field>`). A field's retention can be tightened
     in a later hello, which also applies to the values already stored, never loosened: a looser
     one keeps the stricter retention.
   - Each play's summary aggregates every stored field under `sensors.<name>`: numbers as their
     mean, text as its most common value, maps as the mean of each key. The agent sees it in the
     track summaries as `| <name>: field value ...`.
   - Fields are stored under the configured sensor name; a field name another running sensor uses
     is refused (one whose sensor is not running, such as a field from imported history or from
     this sensor under an earlier name, moves to this sensor), and so is a name the summary reads
     itself (such as `tempo`, `hr`, `smile`, `keys`) declared with another type than the summary
     expects. A process whose first line is not a valid hello is stopped (and restarted with
     backoff).

2. Then readings, as often as the sensor likes:

   ```json
   {"t": 1797331720, "fields": {"load1": 0.42, "running": 3}}
   ```

   `t` is the Unix time of the reading. Fields the hello did not declare, and values of the wrong
   type, are rejected and logged once. Within a 10 s bucket numbers and maps are averaged and the
   last text wins; a map keeps at most 256 distinct keys per bucket (keys first seen after that are
   dropped).

3. Optionally, wakes for the agent:

   ```json
   {"t": 1797331720, "wake": {"kind": "busy_machine", "text": "load average 17.2", "gap_s": 600}}
   ```

   `kind` is a lower-case name (letters, digits, `_`) other than the daemon's own wake kinds. Like
   other sensor wakes it reaches the agent only while music plays, at most once per `gap_s`
   (default 600 s) per kind. Its text is sensor text: delivered with the wake, kept in the store
   only for `[retention] sensor_text_h` hours, and left out of the daemon's log.

Lines longer than 64 KiB, and lines that are not JSON objects with `fields` or `wake`, are dropped.

## Example

[`examples/sensors/loadavg.sh`](../examples/sensors/loadavg.sh) is a poll-mode sensor in a few
lines of shell. A stream-mode sensor in Python:

```python
#!/usr/bin/env python3
import json, sys, time


def say(obj):
    print(json.dumps(obj), flush=True)  # flush: the daemon reads line by line


say({"hello": {"name": "clock", "fields": {"second": {"type": "number", "retention": "discarded"}}}})
while True:
    say({"t": time.time(), "fields": {"second": time.localtime().tm_sec}})
    time.sleep(1)
```
