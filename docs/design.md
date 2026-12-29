# agentdj design (v0.1)

agentdj is a local daemon that plays music one track ahead, senses what the listener is doing, and
wakes an agent (any MCP client, or a person at the CLI) when there is a pick to make. It learns from
skips, likes and focus. This document covers the store, the plugin contracts and the wake engine.

## Components

```
            sensors ──► bucket (10 s) ──► store (SQLite, WAL)
               │  poll (1 s)                ▲
               ▼                            │
 player ◄── daemon tick (1 s) ──► wake engine ──► wakes table ──► API wait / MCP push
   ▲            │
 catalog ◄── loader thread          analyzer subprocess (nice 15) ──► features table
               ▲
  unix socket JSON API ◄── CLI (`agentdj ...`)  ◄── MCP server (`agentdj mcp`, stdio)
```

- **Daemon** (`agentdj.daemon`) owns the player, sensors, store and wake engine. Nothing else opens
  the database or the player socket.
- **API** (`agentdj.api`): newline-delimited JSON over a unix socket, default
  `$XDG_RUNTIME_DIR/agentdj.sock`, mode 0600. Request `{"id", "method", "params"}`, reply
  `{"id", "result"}` or `{"id", "error": {"message"}}`. Several requests may share a connection.
- **CLI** (`agentdj.cli`) and **MCP server** (`agentdj.mcp_server`) are thin clients of the API.
- **Store** (`agentdj.store`): one SQLite file, WAL mode, owned by the daemon process.
- **Wake engine** (`agentdj.wakes`): pure `step(state, tick, config) -> (state, wakes)`; the one
  costly input, the early read, is computed by the daemon only when `early_due(state, tick,
  config)` holds and passed in the tick.
- **Queue logic** (`agentdj.queue`): pure `plan_ahead(...)`, fallback choice, artist guard.
- **Summaries** (`agentdj.summary`): SQL aggregations over a play's buckets, and the one-line
  format the agent reads.
- **Importer** (`agentdj.importer`, `agentdj import DIR`): reads the history of the earlier `dj`
  prototype (`data/*.jsonl`, never written to) into the store. Those plays record keys/min that
  were counted wrongly before a cutoff; `[learner.bandit] kpm_valid_after` (a Unix time, default
  0) leaves earlier keys/min out of the reward.

The daemon loop runs every second: apply queued commands, read the player, close or open plays,
plan the track ahead, poll sensors, step the wake engine, store wakes. Every 10 s it takes a bucket
from each sensor. Resolving stream URLs and running the analyzer happen off the loop thread.

## Plugin contracts

Plugins are classes found through entry points, one group per kind, constructed with their TOML
table: `cls(config: dict)`. `agentdj.plugins` holds the Protocols.

```python
Retention = Literal["raw", "aggregated", "discarded"]

class Sensor(Protocol):                       # group "agentdj.sensors"
    name: str
    retention: Mapping[str, Retention]        # every field take() may return
    def start(self, ctx: SensorContext) -> None: ...
    def stop(self) -> None: ...
    def take(self) -> dict[str, Any]: ...     # contribution to the closing 10 s bucket; resets
    def poll(self, now: float) -> Poll: ...   # every tick: live values, wake candidates, context

@dataclass
class Poll:
    live: dict[str, Any]                      # memory only, e.g. present / absent_since
    candidates: list[Candidate]               # sensor-raised wakes, e.g. overheard (kind, text, gap_s, detail)
    context: str | None                       # one line appended to the track wake (sensor text)

class SensorContext:                          # given to start()
    bus: Bus                                  # in-process pub/sub, memory only (keys, clicks, frames)
    record(kind, row) -> None                 # derived rows: "typed"; "calib.<name>" (numbers only, newest 2000 kept)
    calib(kind, limit) -> list[dict]          # calibration samples kept across restarts
    log(msg) -> None
    declare(sensor, retention) -> None        # fields learned after start (exec sensors' hello)

class Player(Protocol):                       # group "agentdj.players"
    end_reliability: Mapping[EndReason, Reliability]   # declared: "exact" | "heuristic"
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def state(self) -> PlayerState: ...       # status, title, pos, length, current url, urls ahead
    def load_next(self, url: str, title: str) -> None: ...  # drop everything after current, append
                                              # url, restart playback if the player went idle
    def take_ended(self) -> list[Ended]: ...  # (url, reason) since the last call
    def skip(self) -> None: ...
    def toggle_pause(self) -> None: ...
    def add_volume(self, delta: int) -> None: ...
    def get_volume(self) -> float | None: ...

EndReason = Literal["natural", "skip", "error"]

class Catalog(Protocol):                      # group "agentdj.catalogs"
    def search(self, query: str, limit: int = 5) -> list[Track]: ...
    def radio(self, video_id: str, limit: int = 25) -> list[Track]: ...
    def lookup(self, video_id: str) -> Track | None: ...
    def resolve(self, video_id: str) -> str: ...   # playable stream URL (expires after hours)

class Analyzer(Protocol):                     # group "agentdj.analyzers"
    name: str
    def available(self) -> bool: ...
    def argv(self, video_id: str, url: str) -> list[str]: ...  # subprocess printing one JSON object
    def describe(self, features: dict | None) -> str: ...

class Learner(Protocol):                      # group "agentdj.learners"
    def scored(self, plays, features) -> list[tuple[dict, float | None, str | None]]: ...
    def lanes(self, plays, features, context, now) -> dict: ...
    def ntest(self, plays, features, tag_a, tag_b, metric) -> dict: ...
```

v0.1 ships: sensors `input`, `window`, `face`, `mic`, `playback`, `typing`; player `mpv`; catalog
`ytmusic` (ytmusicapi + yt-dlp); analyzer `essentia` (run as `nice -n 15 python -m
agentdj.analyzers.essentia --models DIR -- ID URL`, result cached by videoId); learner `bandit` (reward, lane
Thompson bandit, permutation test). `agentdj_contrib` ships `gaze`, `room`, `phone`, `heartrate`,
all off by default.

Exec sensors: a `[sensors.<name>]` table with a `command` makes `<name>` an `ExecSensor`
(`agentdj.sensors.exec`), the one built-in adapter that runs any executable as a sensor, like
Telegraf's exec/execd. The process prints JSON lines: a hello declaring each field's type and
retention (passed to the store through `SensorContext.declare`, so it is enforced like any
sensor's), then readings and optional wakes. `stream` mode keeps one process running (restarted
with doubling backoff when it exits, killed on stop); `poll` mode runs it every `interval_s` with a
timeout. Undeclared fields and wrongly typed values are rejected, and so is a hello declaring a
field the summary reads by name (`summary.FIELD_TYPES`, e.g. `tempo`, `hr`) with another type;
wake text is sensor text. The process runs on the adapter's threads and `take()`/`poll()` only
read memory, so it cannot stall the tick. A watcher thread waits for the process itself, apart
from its stdout: once it exits, whatever it left in its process group is killed, so a child holding
stdout open cannot keep a crashed sensor from its restart. Protocol and examples:
`docs/exec-sensors.md`.

Heavy imports (mediapipe, onnxruntime, model2vec, essentia) happen inside `start()` or the
analyzer subprocess, so the declared retention of every sensor can be read without them. The face
and mic sensors import mediapipe on their own threads, one at a time (`models.import_mediapipe_tasks`):
concurrent first imports can deadlock on the module lock.

The analyzer runs once per videoId: a load starts it in the background, an `analyze` call for a
track being analysed waits for that run, and a failure is logged and cached as an error (loads do
not run it again; an explicit `analyze` does).

## Configuration

`$XDG_CONFIG_HOME/agentdj/config.toml`; every key has a default (`agentdj.config.DEFAULTS`).
`[sensors] enabled = [...]` picks sensors; `[sensors.<name>]` configures one. `[player] use`,
`[catalog] use`, `[analyzer] use` (empty string disables), `[learner] use` pick the others.
`[wakes]` holds the wake thresholds, `[retention]` the bucket retention window (`aggregated_days`)
and how long sensor text in wakes is kept (`sensor_text_h`).

## SQLite schema

```sql
tracks(video_id PK, title, artist, length)                       -- catalog identity
plays(id PK, video_id, key, title, artist, length, start, end, heard, last_pos,
      ended, end_reliability, queued, tag, why, summary JSON)    -- one row per play
buckets(id PK, t, dur, play_id, playing, data JSON, pruned)      -- 10 s sensor buckets
fields(name PK, sensor, retention)                               -- declared retention per field
events(id PK, t, kind, play_id, data JSON)                       -- commands, loads, marks
wakes(id PK, t, kind, text, notify, play_id, extra)              -- every wake; id is the cursor
cursors(name PK, wake_id)                                        -- persistent consumer cursors
feedback(id PK, t, play_id, kind, text, pos)                     -- like / dislike / say
features(video_id PK, t, secs, analyzer, error, data JSON)       -- analyzer cache
typed(id PK, t, words, label, topic, topic_sim, concepts, stats, scores, emb BLOB)  -- no text column
calib(id PK, t, kind, data JSON)                                 -- e.g. gaze click calibration
loaded(url PK, data JSON, loaded_at)                             -- player entries -> queued pick
queue(slot PK, data JSON, t)                                     -- the agent's next pick
blocked(key PK, name, t)                                         -- artists never auto-picked as fallback
meta(key PK, value)                                              -- schema version, imports
```

Track summaries are queries: `summary.summarize()` aggregates a play's buckets with SQLite JSON
functions (`AVG(json_extract(...))`, `json_each` for time shares and emotion means) and the
`typed`, `feedback` and `features` tables. Fields it reads by name are read with their type
(`summary.FIELD_TYPES`); a value of another type counts as missing. Every other stored field (exec
sensors' fields, face blendshapes, ...) is aggregated generically under `sensors.<sensor>.<field>`:
numbers their mean, text its most common value, maps the mean per key, lists the share of buckets
each item is in; the summary line shows them as `| sensor: field value ...`. When a play ends, its
end and its summary are written to the play row in one statement (`plays.summary`), because
aggregated bucket fields are later pruned (see retention); a summary that cannot be computed falls
back to the play's basics, and the play ends either way. Fallback picks, "already played at"
marks and learner inputs read `plays`.

## Retention model

Each sensor declares a retention for every field it returns from `take()`:

- `raw`: stored in the bucket row and kept.
- `aggregated`: stored in the bucket row for `[retention] aggregated_days` (default 2), then
  removed from the row (`json_remove`); only the per-play aggregate in `plays.summary` survives.
  The buckets of a play without a frozen summary (still open, or left open when the daemon
  stopped) are left alone until its summary is written, so a long pause, a short window or a long
  downtime cannot take readings out of its aggregate.
- `discarded`: never written; may be used live and is then dropped. An exec sensor's discarded
  fields show in `status` as `<sensor>.<field>` with their latest value.

The store enforces it: `declare()` registers field ownership (a field belongs to one sensor), and
`add_bucket()` writes only the `raw` and `aggregated` fields a sensor declared in this run; fields
it declared in an earlier run, and undeclared fields, are dropped and logged once. A field another
sensor owns is refused while that sensor runs (has declared in this run) and moves to the new
sensor otherwise (a renamed exec sensor, say); the importer claims only the fields its buckets hold,
and not as running. A declaration is checked whole before any of it applies, so one that is
refused changes nothing. A field's stored
retention only tightens (raw, aggregated, discarded): a looser declaration keeps the stricter one,
so values already written keep the cleanup they were written under, and a tighter one applies to
values already written too (buckets pruned before are pruned again). `prune()` runs hourly and
removes every non-raw field from buckets older than the window (except those of plays without a
frozen summary, see above). `Poll.live` values and everything on the bus are never stored.
Calibration rows (`calib.<name>`) hold only numbers and lists of numbers; the newest 2000 of each
kind are kept.

Sensor text: what a sensor adds to a wake (`Poll.context`, `Candidate.detail`, such as the room
recorder's latest line) is stored in `wakes.extra`, delivered after the wake text, left out of the
daemon's log, and removed by `prune()` once older than `[retention] sensor_text_h` (default 6).
Imported room transcript lines are stored there too.

Typing: characters typed are kept in memory only (`TypingTap`), capped at 20 000 characters, and
only while a typing sensor runs: it opens the tap once its model has loaded and closes it (dropping
what it holds) when its thread ends for any reason. Characters not taken within 1.5 minutes are
dropped regardless. Once a minute the typing sensor takes them, computes the embedding, decoded
topic words, concept axes and shape statistics, and drops the text. The `typed` table has no column
that can hold the text, and `Store.add_typed` checks every value against the derived schema
(`check_typed`): labels and score names from the typing sensor's fixed label set, concept names
from its concept set, numbers where numbers belong, topic entries single tokens without
whitespace. The importer applies the same schema to the typing values in imported track summaries
and keeps only the keys a summary has. The typing bucket fields are checked where buckets are
written, live or imported (`store.FIELD_CHECKS`): `typed` must be a typing label and `typed_mood`
a list of concept names. An encoder failure is logged by exception type only, since its message
may quote the input. The text is never logged, published to a wake, or written to a bucket.

## Wake rules

`wakes.step(state, tick, cfg)` returns the new state and a list of `Wake(kind, text, notify)`.
`notify=False` wakes are stored (for the record) but not delivered. Per-track flags reset when the
play changes. Thresholds come from `[wakes]`.

| kind | fires when | dedupe |
|---|---|---|
| `no_player` | the player cannot be reached | once until it is back |
| `track` | a new play starts, unless the player was already playing it when the daemon started: "now: KEY (M:SS). Queue the next one. \|\| now's MUSIC \|\| prev: SUMMARY \|\| CONTEXT" | once per play |
| `early` | `pos >= min(early_s, length/3)` and the play has a bucket; notify only for tags starting with `early_tags` while someone is at the desk | once per play |
| `queue_empty` | playing, under `queue_empty_s` (40 s) left, no next pick | once per play |
| `stopped` | player stopped with no next pick: "playback stopped after KEY (the last play)" | once until playing again |
| `paused` | paused for over `paused_s` (90 s): "paused for M:SS, M:SS into KEY." | once per play |
| `away` | camera works, no face for `away_s` (180 s), music playing | once until back; while paused the flag is set silently |
| `back` | face again after `away`; only while playing | with `away` |
| `feedback` | like / dislike (+ skip) / say from the listener, naming the track and position the command found (a skip in the same command does not change them); stored with that play | every time |
| `load_failed` | resolving a pick failed, or the player ended the entry in an error before this load of it became a play | once per failure (the videoId joins the failed set) |
| sensor candidate (e.g. `overheard`) | a sensor raises it; delivered only while playing and at most once per `gap_s` (600 s) per kind, otherwise (paused, no player) stored silently | per kind |

## Queue behaviour

- Tracks are told apart by videoId, not by title and artist (two recordings can share them):
  planning, adopting a fallback, consuming the pick, the failed set and `now` all compare videoIds.
- Exactly one track ahead of the current one. `plan_ahead()` decides, each tick: the agent's pick
  first, loaded unless it is already the one entry ahead, is the current track, or failed (loading
  replaces whatever is ahead); an entry ahead that already is the pick's video but was loaded
  under other metadata (a fallback, or the pick queued again with another tag or reason) is adopted
  (relabelled with the pick, no
  reload); an entry ahead whose URL is older than `stale_url_h` (4 h) is resolved again, once: if
  that fails, its videoId joins the failed set and the entry counts as nothing ahead; with nothing
  ahead, a fallback is loaded. A tick plans only when no load finished since it read the player
  (it would plan against a playlist that has changed).
- Fallback pool: plays liked, called a banger, or heard through (>= 85 %, natural end, at desk via
  face >= 0.5 or kpm >= 30) with focus (kpm >= 60 or smile >= 0.04); never anything skipped or
  disliked, nothing by a blocked artist or an artist already at `max_artist_per_day` in the last
  24 h, not played in the last 6 h, preferring texture-clean tracks (`max_hf`, `max_flat`) and this
  time of day, weighted inversely by 7-day play count.
- Explicit multi-song requests (`queue --after`, `requests`): stored in `queue` under `slot =
  'requests'` as a FIFO; when `next` starts playing and is consumed, the head of `requests` is
  promoted into `next` automatically so multi-track user requests play in order without altering
  the agent's one-track-ahead model.
- Anti-collapse candidate slate (`agentdj slate`, MCP `slate`, optional `[wakes] include_slate`):
  assembles liked-track audio neighbours (1280-d Discogs-EffNet `effnet_b64` cosine similarity,
  falling back to standardized scalar features), PPMI session co-listening neighbours from
  timestamped history (`agentdj.sessions.SessionGraph`), normalized unplayed/dormant history deep
  cuts, under-sampled lane probes, daily-capped artists, a pure-Python Bayesian linear contextual
  bandit (`agentdj.learners.contextual.ContextualBandit`, LinTS over continuous spectral/mood,
  familiarity and 7-day fatigue features) and a true-RNG pacing hint.
- A pick that fails to load (resolving fails, or the player ends this load of it in an error before
  it plays, even when the same URL played before) joins the failed set and raises `load_failed`.
- A load is planned against the agent's pick at that moment; if the agent queues something else
  (or the same song again) while the URL resolves, the result is dropped, a failure too (it does
  not join the failed set), and the next tick plans again. The entry's metadata is stored before
  the player can start it.
- The pick is consumed (cleared from `queue`) when its play starts, only if it is still the same
  pick.
- `now` (the agent's skip) waits up to 40 s for the agent's pick to be the entry ahead, and refuses
  to skip when the pick failed to load; if the pick is already playing, also by the time the
  command runs, it does not skip, and says so (`skipped: false`).
- `load_next` restarts an idle player (a skip past the last entry leaves mpv idle).
- A skip (listener, dislike + skip, or `now`) with nothing loaded ahead would be ignored by mpv: it
  is held and fires as soon as any entry is ahead (a fallback, or the pick once resolved). A held
  skip is dropped when its play ends first, so it never lands on the following song.
- Queue by search applies the artist guard (a word of two or more letters or digits, any script,
  other than a stopword such as "the", "feat", "of", "my", shared between the query and the hit's
  artists); an 11-character query is first looked up as a videoId and queued without search or
  guard, and searched like any query when no song has that id. Hits played within 16 h are marked
  "already played at HH:MM".

## Plays

A play opens for the entry the player is on, named by the player or, while it shows no title yet,
by the metadata stored when the daemon loaded that entry. A play ends as soon as the player leaves
it: another entry becomes current, or the player goes
idle. Its end reason and summary are recorded then, so idle buckets and feedback do not attach to
it; the next track wake shows it as "prev". A play that has not ended stays open in `plays` only
when the daemon stopped during it. When the daemon starts and the player is still on that track,
the play continues (heard time and buckets carry on) and no `track` wake fires. When the player has
moved on, the open play is closed with a heuristic end reason first. An entry the daemon loaded
that started and ended between two reads of the player (a skip within a second) still becomes a
play, ended at once with the reason the player reported; it consumes the pick it was, and fires no
`track` wake.

## End reasons

The player reports `natural`, `skip` or `error` per entry (mpv `end-file` reasons `eof`, `stop`,
`error`; an event for an entry not listed yet is kept until it is) and declares each as `exact`.
The daemon refines a reported skip with its own commands: `user_skip`, `dislike_skip`,
`agent_skip`; a skip it did not issue is `skipped_via_player_controls`. A command only claims the
play the player is on at that moment: like, dislike, say, skip and `now` first read the player and
bring the plays up to date (an entry that started since the last tick becomes the current play),
so feedback and the skip land on the same, current track. When the player cannot be read, or is on
an entry it has not named that the daemon did not load, like, dislike, skip and `now` are refused
and `say` is kept without a track. Only when the player has stopped do like
and dislike go to the play that ended last (its frozen summary takes the feedback). A command the
tick has not started within 10 s is cancelled, never applied later. A reported natural end or
error wins over a command. When no
report exists (the player restarted), it falls back to a heuristic (natural when within 15 s of
the end) and records `end_reliability = "heuristic"`. Imported plays record
`imported`. The learner scores `agent_skip`, `skipped_via_player_controls` and `error` only through
explicit feedback.

## Delivery of wakes

Every wake is a row in `wakes`; its id is the cursor.

1. MCP notification `notifications/agentdj/wake` with `{id, t, kind, text}` to every connected MCP
   client, after `notifications/initialized`.
2. With `agentdj mcp --claude-channel`, the server declares the experimental `claude/channel`
   capability and also sends `notifications/claude/channel` with `{content: text, meta: {kind,
   wake_id}}`.
3. The MCP `wait` tool long-polls the daemon (in 5 s slices) for up to 290 s, counted from when
   the call arrived; the deadline also covers waiting for an overlapping `wait` call and bounds
   every socket call to the daemon. Each `wait` runs on its own thread, so waits never occupy the
   workers other tools use. It returns the wakes since its cursor, or "nothing yet", so client
   tool deadlines never hit. A call cancelled by the client
   (`notifications/cancelled`) gets no reply and leaves its wakes for the next call: the cursor
   moves only once the reply with the wakes is written. When stdin closes, outstanding waits
   return "nothing yet" within a slice and the server exits. The push
   stream and the wait tool keep separate in-memory cursors that start at the newest wake when the
   server starts.

`agentdj wait` mirrors the tool with the persistent daemon-side cursor `cli` (first use starts at
the newest wake, so history is not replayed). The daemon returns wakes without moving the cursor;
the CLI acknowledges (`ack`) once it has printed them, and cursors only move forward.

The API socket is replaced at start only when it is a unix socket nobody listens on; any other
file at that path is left alone and the daemon refuses to start. The daemon claims the socket
before it starts any sensor or the player, so a second daemon stops there; a start that fails
halfway stops what it had started.

The MCP server is a small JSON-RPC 2.0 stdio implementation (initialize, ping, tools, resources)
rather than the `mcp` SDK: it must send unsolicited custom notifications and an experimental
capability, which the SDK's typed notification API does not model. The `[mcp]` extra is kept for
the documented install command and pulls nothing.

## Not in v0.1

- Camera stills or contact sheets of the listener: they would store images, which the
  derived-only retention model does not allow.
- Searching the room transcript: the room plugin feeds the track wake's context line and
  `overheard` wakes only.
- Players other than mpv, catalogs other than YouTube Music, window sensors other than Hyprland.
