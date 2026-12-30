"""The MCP server over in-memory pipes, against an in-process daemon with fakes."""

import json
import os
import queue
import threading
import time

import pytest

from agentdj import mcp_server
from agentdj.mcp_server import Call, McpServer
from tests.conftest import FakePlayer, until


class Session:
    def __init__(self, sock: str, channel: bool) -> None:
        a_r, a_w = os.pipe()
        b_r, b_w = os.pipe()
        self.to_server = os.fdopen(a_w, "wb")
        self.from_server = os.fdopen(b_r, "rb")
        self.server = McpServer(sock, claude_channel=channel, inp=os.fdopen(a_r, "rb"), out=os.fdopen(b_w, "wb"))
        threading.Thread(target=self.server.serve, daemon=True).start()
        self.msgs: queue.Queue = queue.Queue()
        self.pending: list[dict] = []
        threading.Thread(target=self._read, daemon=True).start()
        self.rid = 0

    def _read(self) -> None:
        for line in self.from_server:
            self.msgs.put(json.loads(line))

    def send(self, msg: dict) -> None:
        self.to_server.write(json.dumps(msg).encode() + b"\n")
        self.to_server.flush()

    def next(self, pred, timeout: float = 10.0) -> dict:
        for i, m in enumerate(self.pending):
            if pred(m):
                return self.pending.pop(i)
        while True:
            m = self.msgs.get(timeout=timeout)
            if pred(m):
                return m
            self.pending.append(m)

    def request(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        self.rid += 1
        rid = self.rid
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        return self.next(lambda m: m.get("id") == rid, timeout)

    def tool(self, name: str, **args) -> dict:
        res = self.request("tools/call", {"name": name, "arguments": args}, timeout=30)["result"]
        return {"text": res["content"][0]["text"], "error": res["isError"]}

    def start(self) -> dict:
        init = self.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
        )
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return init

    def close(self) -> None:
        self.to_server.close()


@pytest.fixture
def session(make_daemon):
    made = []

    def make(channel=False, **kw):
        d = make_daemon(**kw)
        s = Session(d.cfg["daemon"]["socket"], channel)
        made.append(s)
        return d, s

    yield make
    for s in made:
        s.close()


def test_initialize_capabilities(session):
    _, s = session()
    r = s.start()["result"]
    assert r["protocolVersion"] == "2025-06-18" and r["serverInfo"]["name"] == "agentdj"
    assert r["capabilities"] == {"tools": {}, "resources": {}}
    assert "wait" in r["instructions"]
    assert s.request("ping")["result"] == {}
    assert s.request("nope/nothing")["error"]["code"] == -32601


def test_channel_capability_declared(session):
    _, s = session(channel=True)
    r = s.start()["result"]
    assert r["capabilities"]["experimental"] == {"claude/channel": {}}
    assert "<channel source=" in r["instructions"]


def test_tools_list(session):
    _, s = session()
    s.start()
    names = {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    assert names == {
        "status",
        "queue",
        "search",
        "analyze",
        "similar",
        "history",
        "feedback",
        "skip",
        "pause",
        "volume",
        "wait",
        "block",
        "slate",
        "requests",
    }


def test_queue_tool_and_artist_guard(session):
    d, s = session()
    s.start()
    r = s.tool("queue", query="voodoo")
    assert "not queued" in r["text"] and d.store.pick() is None
    r = s.tool("queue", query="voodoo prodigy", tag="probe", why="energy")
    assert "queued next: Voodoo People — The Prodigy" in r["text"]
    assert d.store.pick()["why"] == "energy"
    r = s.tool("search", query="voodoo")
    assert "Voodoo Child — Jimi Hendrix" in r["text"]
    assert s.tool("queue", query="zzz")["error"]  # no hits: an error result, not a protocol error
    r_after = s.tool("queue", query="teardrop massive", after=True)
    assert "queued after (#1): Teardrop — Massive Attack" in r_after["text"]
    assert "1. Teardrop — Massive Attack" in s.tool("requests")["text"]
    assert "cleared 1" in s.tool("requests", clear=True)["text"]
    assert "pacing:" in s.tool("slate")["text"]


def test_wakes_are_pushed_and_waitable(session):
    player = FakePlayer()
    d, s = session(channel=True, player=player)
    s.start()
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    until(lambda: "nothing yet" in s.tool("wait", timeout_s=0.2)["text"])  # drain the startup "stopped" wake
    s.tool("queue", query="voodoo prodigy")
    until(lambda: d.cur)
    note = s.next(lambda m: m.get("method") == "notifications/agentdj/wake" and m["params"]["kind"] == "track")
    assert note["params"]["text"].startswith("now: Voodoo People — The Prodigy")
    chan = s.next(
        lambda m: m.get("method") == "notifications/claude/channel" and m["params"]["meta"]["kind"] == "track"
    )
    assert chan["params"]["content"] == note["params"]["text"]
    assert chan["params"]["meta"] == {"kind": "track", "wake_id": str(note["params"]["id"])}
    r = s.tool("wait", timeout_s=5)
    assert r["text"].startswith("WAKE track | now: Voodoo People")
    s.tool("feedback", kind="say", text="love this one")
    r = s.tool("wait", timeout_s=5)
    assert 'WAKE feedback | you said: "love this one"' in r["text"]
    assert "nothing yet" in s.tool("wait", timeout_s=0.2)["text"]


def test_controls(session):
    player = FakePlayer()
    d, s = session(player=player)
    s.start()
    s.tool("queue", query="voodoo prodigy")
    until(lambda: d.cur)
    s.tool("pause")
    assert player.paused
    s.tool("volume", delta=5)
    assert player.volume == 75
    s.tool("queue", query="opus prydz")
    until(lambda: player.state().ahead)
    s.tool("skip")
    until(lambda: d.cur and d.cur["key"] == "Opus — Eric Prydz")
    assert d.store.plays()[-1]["ended"] == "agent_skip"
    assert "playing: Opus — Eric Prydz" in s.tool("status")["text"] or "paused: Opus" in s.tool("status")["text"]
    assert "Voodoo People — The Prodigy" in s.tool("history")["text"]


def test_resources(session, tmp_path):
    _d, s = session()
    s.start()
    uris = {r["uri"] for r in s.request("resources/list")["result"]["resources"]}
    assert uris == {"agentdj://plays/recent", "agentdj://notes"}
    (tmp_path / "notes.md").write_text("# DJ notes\nno screechy synths in focus time\n")
    c = s.request("resources/read", {"uri": "agentdj://notes"})["result"]["contents"][0]
    assert "screechy" in c["text"] and c["mimeType"] == "text/markdown"
    c = s.request("resources/read", {"uri": "agentdj://plays/recent"})["result"]["contents"][0]
    assert c["text"] == "no plays yet"
    assert s.request("resources/read", {"uri": "agentdj://nope"})["error"]["code"] == -32002


def test_cancelled_wait_leaves_its_wakes_for_the_next_call(session):
    d, s = session()
    s.start()
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    until(lambda: "nothing yet" in s.tool("wait", timeout_s=0.2)["text"])
    s.rid += 1
    rid = s.rid
    s.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "wait", "arguments": {}}})
    time.sleep(0.2)
    s.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}})
    s.tool("feedback", kind="say", text="hello")
    t0 = time.monotonic()
    assert 'WAKE feedback | you said: "hello"' in s.tool("wait", timeout_s=10)["text"]
    assert time.monotonic() - t0 < 8
    with pytest.raises(queue.Empty):
        s.next(lambda m: m.get("id") == rid, timeout=0.5)  # no reply to a cancelled request


def test_a_wait_cancelled_while_its_reply_is_made_keeps_its_wakes(session, monkeypatch):
    d, s = session()
    s.start()
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    until(lambda: "nothing yet" in s.tool("wait", timeout_s=0.2)["text"])
    s.rid += 1
    rid = s.rid
    fmt = mcp_server.fmt_wakes

    def cancelled_meanwhile(wakes):
        monkeypatch.setattr(mcp_server, "fmt_wakes", fmt)
        s.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}})
        assert s.server.inflight[rid].cancelled.wait(5)
        return fmt(wakes)

    monkeypatch.setattr(mcp_server, "fmt_wakes", cancelled_meanwhile)
    d.store.add_wake(time.time(), "x", "hello", True)
    s.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "wait", "arguments": {}}})
    with pytest.raises(queue.Empty):
        s.next(lambda m: m.get("id") == rid, timeout=1)
    assert "WAKE x | hello" in s.tool("wait", timeout_s=5)["text"]


def test_overlapping_waits_share_one_deadline(session):
    d, s = session()
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    s.server.wait_cursor = d.store.last_wake_id()
    took: list[float] = []

    def wait() -> None:
        t0 = time.monotonic()
        assert "nothing yet" in s.server._wait({"timeout_s": 1}, Call())
        took.append(time.monotonic() - t0)

    threads = [threading.Thread(target=wait) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(took) == 2 and max(took) < 1.8


def test_queued_waits_hold_up_no_other_tool_and_keep_their_deadline(session):
    d, s = session()
    s.start()
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    s.server.wait_cursor = d.store.last_wake_id()
    ids = []
    t0 = time.monotonic()
    for _ in range(10):  # more than the worker pool
        s.rid += 1
        ids.append(s.rid)
        s.send(
            {
                "jsonrpc": "2.0",
                "id": s.rid,
                "method": "tools/call",
                "params": {"name": "wait", "arguments": {"timeout_s": 2}},
            }
        )
    assert "loaded next" in s.tool("status")["text"]
    assert time.monotonic() - t0 < 1.5
    for rid in ids:
        assert "nothing yet" in s.next(lambda m, rid=rid: m.get("id") == rid, timeout=5)["result"]["content"][0]["text"]
    assert time.monotonic() - t0 < 3.5  # each within its own 2 s, counted from receipt


def test_skip_reports_when_nothing_was_skipped(session):
    player = FakePlayer()
    d, s = session(player=player)
    s.start()
    s.tool("queue", query="voodoo prodigy")
    until(lambda: d.cur)
    s.tool("queue", query="voodoo prodigy")  # the agent's pick is what plays already
    assert s.tool("skip")["text"] == "not skipped: Voodoo People — The Prodigy is already playing"
    assert d.cur["key"] == "Voodoo People — The Prodigy"


def test_closing_stdin_ends_an_outstanding_wait_within_a_slice(session):
    d, s = session()
    s.start()
    until(lambda: d.store.q("SELECT 1 FROM wakes WHERE kind = 'stopped'"))
    s.server.wait_cursor = d.store.last_wake_id()
    s.rid += 1
    rid = s.rid
    s.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "wait", "arguments": {}}})
    until(lambda: s.server.waits)
    s.close()
    reply = s.next(lambda m: m.get("id") == rid, timeout=mcp_server.WAIT_SLICE_S + 3)
    assert "shutting down" in reply["result"]["content"][0]["text"]
    until(lambda: not s.server.waits)  # a finished wait leaves the set
