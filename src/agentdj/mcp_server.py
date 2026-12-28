"""MCP server on stdio: a thin client of the daemon's API.

A small JSON-RPC 2.0 implementation (initialize, ping, tools, resources) rather than the MCP SDK,
because it pushes unsolicited custom notifications and declares an experimental capability.

Wakes reach the client three ways:
- `notifications/agentdj/wake` with {id, t, kind, text}, always;
- `notifications/claude/channel` with {content, meta: {kind, wake_id}} when started with
  claude_channel=True (Claude Code channels; the `claude/channel` capability is declared);
- the `wait` tool, which long-polls for at most 290 s and then returns "nothing yet".
The push stream and the wait tool keep their own cursors, both starting at the newest wake.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import IO, Any

from agentdj import __version__
from agentdj.api import ApiError, Client
from agentdj.cli import (
    fmt_block,
    fmt_history,
    fmt_hit,
    fmt_queue,
    fmt_requests,
    fmt_similar,
    fmt_skip,
    fmt_slate,
    fmt_status,
    fmt_wakes,
)

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
WAIT_MAX_S = 290.0
WAIT_SLICE_S = 5.0  # the wait tool polls the daemon in slices, so a cancelled call stops soon
WAIT_GRACE_S = 0.5  # time left for the daemon's reply after its block

INSTRUCTIONS = """agentdj is a local DJ daemon. It plays music one track ahead and wakes you when there is a pick
to make: a new track started (queue the next one), the queue is about to run dry, playback stopped,
the listener gave feedback, a load failed, and so on. Each wake has a kind and a text with the
context (track summaries with the listener's activity, music features).

Read wakes from `notifications/agentdj/wake`, from channel events, or by calling the `wait` tool
in a loop (it returns after at most ~5 minutes; call it again). React with `queue` (a search query
naming the artist, or an 11-character videoId), and use `search`, `similar`, `analyze` and
`history` to choose. Exactly one track is queued ahead; queueing again replaces the pick."""

CHANNEL_INSTRUCTIONS = """ Wakes also arrive as <channel source="agentdj" kind="..." wake_id="...">
events; they are one-way, act on them with the tools, no reply expected."""


def _obj(props: dict[str, Any], required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


STR, INT, BOOL = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "status",
        "description": "What plays now, what is loaded next, the agent's pick, presence, and recent track summaries.",
        "inputSchema": _obj({"n": {**INT, "description": "recent summaries to include"}}),
    },
    {
        "name": "queue",
        "description": "Make a song the next track. `query` is a search naming the artist (a hit whose "
        "artist is not in the query is refused) or an 11-character YouTube videoId (queued without search). Replaces "
        "the previous pick unless `after` is true (which appends to the multi-song request FIFO).",
        "inputSchema": _obj(
            {
                "query": STR,
                "pick": {**INT, "description": "which search hit (default 0)"},
                "tag": {**STR, "description": "experiment condition label"},
                "why": {**STR, "description": "why this song"},
                "after": {**BOOL, "description": "append behind the current pick instead of replacing it"},
            },
            ("query",),
        ),
    },
    {
        "name": "search",
        "description": "Search songs; marks songs played in the last 16 h.",
        "inputSchema": _obj({"query": STR}, ("query",)),
    },
    {
        "name": "analyze",
        "description": "Measure a song's mood, vocals, genre and texture (cached; first run takes "
        "about half a minute).",
        "inputSchema": _obj({"query": STR, "pick": INT}, ("query",)),
    },
    {
        "name": "similar",
        "description": "Radio candidates for a song; nothing gets queued.",
        "inputSchema": _obj({"query": STR, "pick": INT}, ("query",)),
    },
    {"name": "history", "description": "Recent track summaries (how each play went).", "inputSchema": _obj({"n": INT})},
    {
        "name": "feedback",
        "description": "Record the listener's feedback on the current track: like, dislike "
        "(optionally skipping it) or say (free text).",
        "inputSchema": _obj(
            {"kind": {"type": "string", "enum": ["like", "dislike", "say"]}, "text": STR, "skip": BOOL}, ("kind",)
        ),
    },
    {
        "name": "skip",
        "description": "Skip to the next track. Counts as the agent's skip unless `listener` is true.",
        "inputSchema": _obj({"listener": BOOL}),
    },
    {"name": "pause", "description": "Toggle pause.", "inputSchema": _obj({})},
    {
        "name": "volume",
        "description": "Change the volume by `delta` (percent points).",
        "inputSchema": _obj({"delta": INT}, ("delta",)),
    },
    {
        "name": "wait",
        "description": "Block until the next wake(s) and return them; returns 'nothing yet' after at "
        "most ~5 minutes so tool deadlines never hit. Call it again in a loop.",
        "inputSchema": _obj({"timeout_s": {"type": "number", "description": "at most 290"}}),
    },
    {
        "name": "block",
        "description": "Never auto-pick an artist's tracks as fallbacks (alone or with others), or unblock with "
        "`remove`. Without `artist`, lists the blocked artists.",
        "inputSchema": _obj({"artist": STR, "remove": BOOL}),
    },
    {
        "name": "slate",
        "description": "Anti-collapse candidate slate: audio neighbours of liked tracks, unplayed history deep cuts, "
        "under-sampled lane probes, daily-capped artists and an RNG pacing hint.",
        "inputSchema": _obj(
            {
                "n": {**INT, "description": "number of candidates (default 6)"},
                "raw": {**BOOL, "description": "skip texture gate"},
            }
        ),
    },
    {
        "name": "requests",
        "description": "List or clear explicit multi-song requests queued after the next pick.",
        "inputSchema": _obj({"clear": {**BOOL, "description": "clear all queued requests"}}),
    },
]

RESOURCES = [
    {
        "uri": "agentdj://plays/recent",
        "name": "recent track summaries",
        "mimeType": "text/plain",
        "description": "How the last 20 plays went: listener activity, feedback, music features.",
    },
    {
        "uri": "agentdj://notes",
        "name": "DJ notes",
        "mimeType": "text/markdown",
        "description": "The notes file configured for the daemon (rules and observations about the listener).",
    },
]


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Call:
    """One request being answered: when it arrived, whether the client cancelled it, and what
    to do once its reply is written (never when it is not) and once it is written or dropped."""

    def __init__(self, received: float | None = None) -> None:
        self.received = time.monotonic() if received is None else received
        self.cancelled = threading.Event()
        self.on_sent: list[Callable[[], None]] = []
        self.on_done: list[Callable[[], None]] = []


class McpServer:
    def __init__(
        self,
        socket_path: str,
        claude_channel: bool = False,
        inp: IO[bytes] | None = None,
        out: IO[bytes] | None = None,
    ) -> None:
        self.sock = socket_path
        self.channel = claude_channel
        self.inp = inp or sys.stdin.buffer
        self.out = out or sys.stdout.buffer
        self.out_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp")
        self.stopping = threading.Event()
        self.started = False
        start = self._newest()
        self.push_cursor: int | None = start
        self.wait_cursor: int | None = start
        self.wait_lock = threading.Lock()
        # a cancellation and a reply exclude each other: a reply is written only to a call not
        # cancelled, and its on_sent runs before a cancellation can land
        self.reply_lock = threading.Lock()
        self.inflight: dict[Any, Call] = {}  # request id -> the call answering it
        self.waits: set[threading.Thread] = set()  # waits still running (each removes itself when done)
        self.waits_lock = threading.Lock()

    # -- transport

    def send(self, msg: dict) -> None:
        data = json.dumps(msg, ensure_ascii=False).encode() + b"\n"
        with self.out_lock:
            self.out.write(data)
            self.out.flush()

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def serve(self) -> None:
        for line in self.inp:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if "method" not in msg:
                continue  # a response to something we never ask
            if "id" in msg:
                call = self.inflight[msg["id"]] = Call()
                if _is_wait(msg):
                    # waits block for minutes: each gets its own thread, timed from receipt, so
                    # overlapping waits never queue for (or occupy) the workers other tools use
                    t = threading.Thread(target=self._wait_request, args=(msg, call), daemon=True)
                    with self.waits_lock:
                        self.waits.add(t)
                    t.start()
                else:
                    self.pool.submit(self._request, msg, call)
            elif msg["method"] == "notifications/cancelled":
                if call := self.inflight.get((msg.get("params") or {}).get("requestId")):
                    with self.reply_lock:
                        call.cancelled.set()
            elif msg["method"] == "notifications/initialized" and not self.started:
                self.started = True
                threading.Thread(target=self._push, name="mcp-push", daemon=True).start()
        self.stopping.set()  # stdin closed: answer what was asked (waits end within a slice), then exit
        self.pool.shutdown(wait=True)
        with self.waits_lock:
            waits = list(self.waits)
        for t in waits:
            t.join()

    def _wait_request(self, msg: dict, call: Call) -> None:
        try:
            self._request(msg, call)
        finally:
            with self.waits_lock:
                self.waits.discard(threading.current_thread())

    def _request(self, msg: dict, call: Call) -> None:
        """Answer one request, unless the client cancelled it meanwhile (no reply is due then)."""
        try:
            try:
                reply: dict[str, Any] = {"result": self.handle(msg["method"], msg.get("params") or {}, call)}
            except RpcError as e:
                reply = {"error": {"code": e.code, "message": str(e)}}
            except Exception as e:
                reply = {"error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}
            with self.reply_lock:
                if not call.cancelled.is_set():
                    self.send({"jsonrpc": "2.0", "id": msg["id"], **reply})
                    for f in call.on_sent:
                        f()
        finally:
            self.inflight.pop(msg["id"], None)
            for f in call.on_done:
                f()

    # -- daemon access

    def call(self, method: str, timeout: float = 60.0, **params: Any) -> Any:
        c = Client(self.sock, timeout)
        try:
            return c.call(method, **params)
        finally:
            c.close()

    def _newest(self) -> int | None:
        try:
            return self.call("wait", block_s=0)["cursor"]
        except ApiError:
            return None

    def _push(self) -> None:
        while not self.stopping.is_set():
            try:
                res = self.call("wait", timeout=WAIT_MAX_S + 30, after=self.push_cursor, block_s=WAIT_MAX_S)
            except ApiError:
                self.stopping.wait(5)
                continue
            for w in res["wakes"]:
                self.notify(
                    "notifications/agentdj/wake", {"id": w["id"], "t": w["t"], "kind": w["kind"], "text": w["text"]}
                )
                if self.channel:
                    self.notify(
                        "notifications/claude/channel",
                        {"content": w["text"], "meta": {"kind": w["kind"], "wake_id": str(w["id"])}},
                    )
            self.push_cursor = res["cursor"]

    # -- MCP methods

    def handle(self, method: str, params: dict, call: Call) -> Any:
        if method == "initialize":
            want = params.get("protocolVersion")
            caps: dict[str, Any] = {"tools": {}, "resources": {}}
            if self.channel:
                caps["experimental"] = {"claude/channel": {}}
            return {
                "protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": caps,
                "serverInfo": {"name": "agentdj", "version": __version__},
                "instructions": INSTRUCTIONS + (CHANNEL_INSTRUCTIONS if self.channel else ""),
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return self.call_tool(params.get("name", ""), params.get("arguments") or {}, call)
        if method == "resources/list":
            return {"resources": RESOURCES}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "resources/read":
            return self.read_resource(params.get("uri", ""))
        raise RpcError(-32601, f"method not found: {method}")

    def read_resource(self, uri: str) -> dict:
        try:
            if uri == "agentdj://plays/recent":
                text, mime = fmt_history(self.call("history", n=20)), "text/plain"
            elif uri == "agentdj://notes":
                text, mime = self.call("notes")["text"] or "(no notes yet)", "text/markdown"
            else:
                raise RpcError(-32002, f"resource not found: {uri}")
        except ApiError as e:
            raise RpcError(-32603, str(e)) from e
        return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}

    def call_tool(self, name: str, args: dict, call: Call) -> dict:
        tools: dict[str, Callable[[dict], str]] = {
            "status": lambda a: fmt_status(self.call("status", n=a.get("n", 3))),
            "queue": lambda a: fmt_queue(
                self.call(
                    "queue",
                    query=a["query"],
                    pick=a.get("pick", 0),
                    tag=a.get("tag", ""),
                    why=a.get("why", ""),
                    **({"after": True} if a.get("after") else {}),
                )
            ),
            "search": lambda a: "\n".join(fmt_hit(h) for h in self.call("search", query=a["query"])["hits"]),
            "analyze": lambda a: (lambda r: fmt_hit(r["track"]) + "\n" + r["text"])(
                self.call("analyze", timeout=900, query=a["query"], pick=a.get("pick", 0))
            ),
            "similar": lambda a: fmt_similar(self.call("similar", query=a["query"], pick=a.get("pick", 0))),
            "history": lambda a: fmt_history(self.call("history", n=a.get("n", 10))),
            "feedback": self._feedback,
            "skip": lambda a: fmt_skip(self.call("skip", timeout=70, by="listener" if a.get("listener") else "agent")),
            "pause": lambda a: (self.call("pause"), "pause toggled")[1],
            "volume": lambda a: (self.call("volume", delta=int(a["delta"])), f"volume {int(a['delta']):+d}")[1],
            "wait": lambda a: self._wait(a, call),
            "block": lambda a: fmt_block(self.call("block", artist=a.get("artist", ""), remove=bool(a.get("remove")))),
            "slate": lambda a: fmt_slate(self.call("slate", n=a.get("n"), raw=bool(a.get("raw")))),
            "requests": lambda a: fmt_requests(self.call("requests", clear=bool(a.get("clear")))),
        }
        if name not in tools:
            raise RpcError(-32602, f"unknown tool: {name}")
        try:
            text, error = tools[name](args), False
        except (ApiError, KeyError) as e:
            text, error = f"error: {e}", True
        return {"content": [{"type": "text", "text": text}], "isError": error}

    def _feedback(self, a: dict) -> str:
        kind = a["kind"]
        params = (
            {"text": a.get("text", "")} if kind == "say" else {"skip": bool(a.get("skip"))} if kind == "dislike" else {}
        )
        res = self.call("feedback", kind=kind, **params)
        return f"{kind} recorded on {res.get('track') or 'nothing playing'}"

    def _wait(self, a: dict, call: Call) -> str:
        """Wakes since this server's wait cursor, within one deadline (at most 290 s) counted from
        when the call arrived, which also covers waiting for an earlier wait call to finish and
        bounds every daemon call. Wakes found move the cursor only once the reply carrying them is
        written (call.on_sent), and the next wait call starts only after that, so a wake is neither
        lost to a cancelled call nor returned twice."""
        block = max(0.0, min(float(a.get("timeout_s", WAIT_MAX_S)), WAIT_MAX_S))
        deadline = call.received + block
        if not self.wait_lock.acquire(timeout=max(deadline - time.monotonic(), 0.001)):
            return f"nothing yet (another wait call was running for {block:.0f}s); call wait again"
        handed_on = False
        try:
            while not call.cancelled.is_set() and not self.stopping.is_set():
                remaining = deadline - time.monotonic()
                # the daemon answers within `left`; the socket gives it until the deadline
                left = max(0.0, min(remaining - WAIT_GRACE_S, WAIT_SLICE_S))
                res = self.call("wait", timeout=max(remaining, WAIT_GRACE_S), after=self.wait_cursor, block_s=left)
                if call.cancelled.is_set():
                    break
                if res["wakes"]:
                    text = fmt_wakes(res["wakes"])
                    call.on_sent.append(lambda c=res["cursor"]: setattr(self, "wait_cursor", c))
                    call.on_done.append(self.wait_lock.release)
                    handed_on = True
                    return text
                if self.wait_cursor is None:
                    self.wait_cursor = res["cursor"]
                if time.monotonic() >= deadline - WAIT_GRACE_S:
                    return f"nothing yet (no wake within {time.monotonic() - call.received:.0f}s); call wait again"
            return "cancelled" if call.cancelled.is_set() else "nothing yet (the server is shutting down)"
        finally:
            if not handed_on:
                self.wait_lock.release()


def _is_wait(msg: dict) -> bool:
    return msg.get("method") == "tools/call" and (msg.get("params") or {}).get("name") == "wait"
