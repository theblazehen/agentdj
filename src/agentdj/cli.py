"""`agentdj`: run the daemon or the MCP server, or talk to a running daemon over its API.

The text formatters here are shared with the MCP server, so both faces print the same thing."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from agentdj import __version__
from agentdj import config as cfgmod
from agentdj.api import ApiError, Client
from agentdj.wakes import mmss


def fmt_hit(h: dict, played: str = "already played") -> str:
    when = f" ({played} at {h['played_at']})" if h.get("played_at") else ""
    mark = "*" if h.get("chosen") else " "
    return f"{mark} {h['i']}: {h['title']} — {h['artist']} ({mmss(h.get('length'))}) {h['videoId']}{when}"


def fmt_status(res: dict) -> str:
    out = []
    p, t = res.get("player"), res.get("play")
    if not res.get("player_ok"):
        out.append("player unavailable")
    if p and p["key"]:
        heard = f" heard {mmss(t['heard'])}" if t else ""
        out.append(f"{p['status']}: {p['key']} {mmss(p['pos'])}/{mmss(p['length'])}{heard}")
        if t and (t.get("why") or t.get("tag")):
            out.append("picked: " + " ".join(x for x in (t.get("tag") and f"[{t['tag']}]", t.get("why")) if x))
    elif p:
        after = t["key"] if t else res.get("last_key")
        out.append(f"{p['status']}" + (f" after {after}" if after else ""))
    pick = res.get("pick")
    out.append(f"loaded next: {res.get('upcoming')} | agent's pick: {pick and pick['title'] + ' — ' + pick['artist']}")
    if reqs := res.get("requests"):
        out.append("queued after: " + ", ".join(f"{r['title']} — {r['artist']}" for r in reqs))
    sensed = []
    if res.get("camera_ok") is not None:
        sensed.append(f"camera_ok={res['camera_ok']} present={res.get('present')}")
    if res.get("last_input_s_ago") is not None:
        sensed.append(f"last_input {res['last_input_s_ago']}s ago")
    sensed += [f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in (res.get("live") or {}).items()]
    if sensed:
        out.append(" ".join(sensed))
    out.append(f"last bucket: {json.dumps(res.get('last_bucket'))}")
    out += ["- " + x["line"] for x in res.get("recent", [])]
    return "\n".join(out)


def fmt_skip(res: dict) -> str:
    if res.get("skipped") is False:
        return f"not skipped: {res.get('track') or 'the pick'} is already playing"
    return f"skipped {res.get('track') or '(nothing playing)'}"


def fmt_queue(res: dict) -> str:
    lines = [fmt_hit(h) for h in res["hits"]]
    if res.get("refused"):
        lines.append(res["refused"])
    else:
        q = res["queued"]
        if res.get("after"):
            pos = len(res.get("requests") or [])
            lines.append(f"queued after (#{pos}): {q['title']} — {q['artist']}")
        else:
            lines.append(f"queued next: {q['title']} — {q['artist']}")
    return "\n".join(lines)


def fmt_similar(res: dict) -> str:
    return "\n".join([fmt_hit(res["seed"]), "radio:", *(fmt_hit(h, "played") for h in res["radio"])])


def fmt_history(res: dict) -> str:
    return "\n".join("- " + x["line"] for x in res["plays"]) or "no plays yet"


def fmt_slate(res: dict) -> str:
    out = [f"pacing: {res['pacing']} ({res['pacing_why']})"]
    if res.get("recent_lanes"):
        out.append("recent lanes: " + " -> ".join(res["recent_lanes"]))
    if (tw := res.get("taste_weights")) and tw.get("n_obs", 0) >= 5:
        pos = ", ".join(f"{k} {v:+.2f}" for k, v in tw.get("positive", []))
        neg = ", ".join(f"{k} {v:+.2f}" for k, v in tw.get("negative", []))
        parts = [x for x in (f"+[{pos}]" if pos else "", f"-[{neg}]" if neg else "") if x]
        if parts:
            out.append(f"LinTS ({tw['n_obs']} plays): {'  '.join(parts)}")
    if res.get("capped_artists"):
        out.append("at daily cap: " + ", ".join(res["capped_artists"]))
    for c in res.get("candidates", []):
        tex = []
        if c.get("hf") is not None:
            tex.append(f"hf {c['hf']}")
        if c.get("flat") is not None:
            tex.append(f"flat {c['flat']}")
        if c.get("lane"):
            tex.append(c["lane"])
        if pr := c.get("pred"):
            tex.append(f"LinTS {pr['mean']:+.2f}±{pr['sd']:.2f}")
        meta = f" [{', '.join(tex)}]" if tex else ""
        out.append(f"  [{c['bucket']}] {c['title']} — {c['artist']} {c['videoId']}{meta} | {c['reason']}")
    if not res.get("candidates"):
        out.append("  (no eligible candidates)")
    return "\n".join(out)


def fmt_requests(res: dict) -> str:
    if res.get("cleared"):
        return f"cleared {res['cleared']} queued request(s)"
    reqs = res.get("requests") or []
    if not reqs:
        return "no queued requests after next"
    return "\n".join(f"{i + 1}. {r['title']} — {r['artist']} ({r['videoId']})" for i, r in enumerate(reqs))


def fmt_lanes(res: dict) -> str:
    ctx = res["context"]
    out = [
        f"context: {ctx['daypart']}, {'at desk' if ctx['at_desk'] else 'away'}",
        f"{'lane':10} {'mean':>6} {'sd':>5} {'n':>3} {'n_all':>5} {'draw':>6}",
    ]
    for p in res["lanes"]:
        out.append(f"{p['lane']:10} {p['mean']:+6.2f} {p['sd']:5.2f} {p['n']:3d} {p['n_lane']:5d} {p['draw']:+6.2f}")
    out.append(f"suggested: {res['suggested']} ({res['suggested_text']})")
    out.append(f"explore (about 1 pick in {res['explore_every']}): {res['explore']} ({res['explore_text']})")
    return "\n".join(out)


def fmt_reward(res: dict) -> str:
    out = []
    for t in res["plays"]:
        rs = "  -  " if t["reward"] is None else f"{t['reward']:+5.2f}"
        out.append(
            f"{time.strftime('%d %H:%M', time.localtime(t['start']))} {rs} {t['lane'] or '?':9} "
            f"{(t['ended'] or '')[:12]:12} {t['artist'][:20]} - {t['title'][:34]}"
        )
    return "\n".join(out)


def fmt_ntest(res: dict) -> str:
    head = f"{res['metric']}: {res['tag_a']} n={res['n_a']} vs {res['tag_b']} n={res['n_b']}"
    if res["p"] is None:
        return head + "\nnot enough plays on one side"
    return (
        head + f"\nmean {res['mean_a']:.2f} vs {res['mean_b']:.2f}, effect {res['effect']:+.2f}, "
        f"permutation p={res['p']:.3f}"
    )


def fmt_wakes(wakes: list[dict]) -> str:
    return "\n".join(f"WAKE {w['kind']} | {w['text']}" for w in wakes)


def fmt_block(res: dict) -> str:
    return "blocked: " + (", ".join(res["blocked"]) or "nobody")


def _wait(c: Client, timeout: float) -> int:
    """Block until the daemon has wakes this consumer hasn't seen, then print them. The cursor is
    kept by the daemon (consumer "cli") and moves only once the wakes are printed, so nothing is
    lost between two waits, nor by an interrupted one."""
    deadline = time.monotonic() + timeout
    while True:
        left = max(0.0, deadline - time.monotonic())
        res = c.call("wait", timeout=min(left, 290) + 30, consumer="cli", block_s=min(left, 290))
        if res["wakes"]:
            print(fmt_wakes(res["wakes"]), flush=True)
            c.call("ack", consumer="cli", cursor=res["cursor"])
            return 0
        if deadline - time.monotonic() <= 0:
            print(f"no wake within {timeout:.0f}s")
            return 0


QUERY_HELP = 'search query, or an 11-character videoId (one starting with "-" goes after "--")'


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="agentdj", description="agent DJ daemon and its command line")
    ap.add_argument("--version", action="version", version=f"agentdj {__version__}")
    ap.add_argument("--socket", help="daemon API socket (default from config)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="run the daemon in the foreground")
    m = sub.add_parser("mcp", help="run the MCP server on stdio")
    m.add_argument("--claude-channel", action="store_true", help="also push wakes as Claude Code channel events")
    wb = sub.add_parser("web", help="serve the now-playing page")
    wb.add_argument(
        "--host", default="127.0.0.1", help="0.0.0.0 to open it from a phone or tablet, with the printed link"
    )
    wb.add_argument("--port", type=int, default=8765)
    sub.add_parser("doctor", help="check mpv, YouTube, the sensors and the daemon")
    q = sub.add_parser("queue", help="make a song the next track (search query, or an 11-character videoId)")
    q.add_argument("query", help=QUERY_HELP)
    q.add_argument("--pick", type=int, default=0, help="which search hit to queue")
    q.add_argument("--tag", default="", help="experiment condition label")
    q.add_argument("--why", default="", help="why this song, for the play log")
    q.add_argument("--after", action="store_true", help="append behind the current pick (FIFO request queue)")
    sub.add_parser("now", help="agent: skip to the queued track")
    st = sub.add_parser("status", help="what plays, what's next, recent track summaries")
    st.add_argument("-n", type=int, default=3)
    st.add_argument("--json", action="store_true", help="everything the daemon reports, e.g. for a status bar")
    s = sub.add_parser("search", help="search songs; marks songs played in the last 16 h")
    s.add_argument("query")
    for name, text in (
        ("analyze", "measure a song's mood, vocals, genre and texture"),
        ("similar", "list radio candidates for a song"),
    ):
        x = sub.add_parser(name, help=text)
        x.add_argument("query", help=QUERY_HELP)
        x.add_argument("--pick", type=int, default=0)
    h = sub.add_parser("history", help="recent track summaries")
    h.add_argument("-n", type=int, default=10)
    sub.add_parser("skip", help="you: skip this song")
    sub.add_parser("like", help="you: you like this song")
    d = sub.add_parser("dislike", help="you: you dislike this song")
    d.add_argument("--skip", action="store_true", help="and skip it")
    y = sub.add_parser("say", help="free-text feedback for the DJ (wakes the agent)")
    y.add_argument("text")
    sub.add_parser("pause", help="toggle pause")
    v = sub.add_parser("vol", help="change volume by DELTA")
    v.add_argument("delta", type=int)
    mk = sub.add_parser("mark", help="log context such as coffee, a meeting or a task switch")
    mk.add_argument("text")
    sub.add_parser("lanes", help="bandit over music lanes: posteriors and a suggested lane")
    rw = sub.add_parser("reward", help="recent plays with their reward and lane")
    rw.add_argument("-n", type=int, default=15)
    nt = sub.add_parser("ntest", help="permutation test between two tags (trailing * = prefix)")
    nt.add_argument("tag_a")
    nt.add_argument("tag_b")
    nt.add_argument("--metric", choices=("reward", "kpm"), default="reward")
    w = sub.add_parser("wait", help="agent: block until the next wake(s)")
    w.add_argument("--timeout", type=float, default=3500)
    im = sub.add_parser("import", help="import the prototype's data/*.jsonl history (read only)")
    im.add_argument("dir")
    b = sub.add_parser("block", help="never auto-pick an artist as a fallback; without ARTIST, list blocked ones")
    b.add_argument("artist", nargs="?", default="")
    b.add_argument("--remove", action="store_true", help="unblock ARTIST")
    sl = sub.add_parser("slate", help="anti-collapse candidate slate: liked neighbours, deep cuts, probes and pacing")
    sl.add_argument("-n", type=int, default=6)
    sl.add_argument("--raw", action="store_true", help="skip the focus hf/flat texture gate")
    rq = sub.add_parser("requests", help="list or clear multi-song requests queued after the next pick")
    rq.add_argument("--clear", action="store_true", help="clear all queued requests")
    return ap


def run(a: argparse.Namespace, c: Client) -> int:
    cmd = a.cmd
    if cmd == "status":
        res = c.call("status", n=a.n)
        print(json.dumps(res, ensure_ascii=False) if a.json else fmt_status(res))
    elif cmd == "queue":
        qkw = {"after": True} if a.after else {}
        res = c.call("queue", query=a.query, pick=a.pick, tag=a.tag, why=a.why, **qkw)
        print(fmt_queue(res))
        return 1 if res.get("refused") else 0
    elif cmd == "search":
        print("\n".join(fmt_hit(h) for h in c.call("search", query=a.query)["hits"]))
    elif cmd == "similar":
        print(fmt_similar(c.call("similar", query=a.query, pick=a.pick)))
    elif cmd == "analyze":
        res = c.call("analyze", timeout=900, query=a.query, pick=a.pick)
        print(fmt_hit(res["track"]) + "\n" + res["text"])
    elif cmd == "history":
        print(fmt_history(c.call("history", n=a.n)))
    elif cmd == "lanes":
        print(fmt_lanes(c.call("lanes")))
    elif cmd == "reward":
        print(fmt_reward(c.call("reward", n=a.n)))
    elif cmd == "ntest":
        print(fmt_ntest(c.call("ntest", tag_a=a.tag_a, tag_b=a.tag_b, metric=a.metric)))
    elif cmd == "wait":
        return _wait(c, a.timeout)
    elif cmd == "import":
        print(json.dumps(c.call("import", timeout=3600, path=str(Path(a.dir).expanduser().resolve()))))
    elif cmd == "block":
        print(fmt_block(c.call("block", artist=a.artist, remove=a.remove)))
    elif cmd == "slate":
        print(fmt_slate(c.call("slate", n=a.n, raw=a.raw)))
    elif cmd == "requests":
        print(fmt_requests(c.call("requests", clear=a.clear)))
    elif cmd in ("skip", "now"):
        # `now` waits for the pick to load
        print(fmt_skip(c.call("skip", timeout=60, by="listener" if cmd == "skip" else "agent")))
    elif cmd in ("like", "dislike", "say"):
        params: dict[str, Any] = {"text": a.text} if cmd == "say" else {"skip": a.skip} if cmd == "dislike" else {}
        c.call("feedback", kind=cmd, **params)
    elif cmd == "pause":
        c.call("pause")
    elif cmd == "vol":
        c.call("volume", delta=a.delta)
    elif cmd == "mark":
        c.call("mark", text=a.text)
        print(f"marked: {a.text}")
    return 0


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if a.cmd == "daemon":
        from agentdj.daemon import main as daemon_main

        cfg = cfgmod.load()
        if a.socket:
            cfg["daemon"]["socket"] = a.socket
        daemon_main(cfg)
        return 0
    sock = a.socket or cfgmod.load()["daemon"]["socket"]
    if a.cmd == "mcp":
        from agentdj.mcp_server import McpServer

        McpServer(sock, claude_channel=a.claude_channel).serve()
        return 0
    if a.cmd == "web":
        from agentdj.web import serve

        return serve(sock, a.host, a.port)
    if a.cmd == "doctor":
        from agentdj.doctor import main as doctor_main

        return doctor_main(cfgmod.load(), sock)
    c = Client(sock)
    try:
        return run(a, c)
    except ApiError as e:
        print(f"agentdj: {e}", file=sys.stderr)
        return 1
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
