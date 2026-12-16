"""Tool-call latency benchmark for CALM (local, isolated).

Starts the CALM MCP app (src.main.mcp, stateless HTTP, same as `--transport http`)
in-process on a private port with a throwaway DB and HOME, then N concurrent
simulated sessions each POST `tools/call roll_dice` M times. Each session sends
its own X-Calm-Bridge-Session-Id (like launcher); a few send only Mcp-Session-Id
(like remote connectors) and one sends neither. Reports median / p95 / p99 of
client-observed wall time per call.

With BENCH_MARKS=1, every bridge session also sends an X-Calm-Marks header on
every call (the worst case: the real launcher sends it only when it changes);
the value changes every 50 calls so the background write path is exercised too.

usage: python bench_toolcall.py <repo_path> [sessions] [calls_per_session] [rounds]
"""
import asyncio
import json
import os
import statistics
import sys
import tempfile
import threading
import time

repo = os.path.abspath(sys.argv[1])
SESSIONS = int(sys.argv[2]) if len(sys.argv) > 2 else 8
CALLS = int(sys.argv[3]) if len(sys.argv) > 3 else 300
ROUNDS = int(sys.argv[4]) if len(sys.argv) > 4 else 3
PORT = 52991

tmp = tempfile.mkdtemp(prefix="calm-bench-")
os.environ["HOME"] = tmp
os.environ["DISCUSSION_DB_PATH"] = os.path.join(tmp, "bench.db")
os.environ["CALM_DB_PATH"] = os.path.join(tmp, "bench.db")
os.environ["CALM_TELEMETRY"] = "0"
os.environ["CALM_EMBEDDING_DISABLED"] = "1"
sys.path.insert(0, repo)
os.chdir(repo)

import logging  # noqa: E402

logging.disable(logging.WARNING)

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from src.db import init_database  # noqa: E402

init_database()
import src.main as main  # noqa: E402

app = main.mcp.http_app(stateless_http=True)
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="error", lifespan="on"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.05)

URL = f"http://127.0.0.1:{PORT}/mcp"
BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "roll_dice", "arguments": {"sides": 6}}})


def headers_for(i: int) -> dict:
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
         "MCP-Protocol-Version": "2025-06-18"}
    if os.environ.get("BENCH_ALL_BRIDGE"):
        h["X-Calm-Bridge-Session-Id"] = f"bench-bridge-{i}"
        return h
    if i == SESSIONS - 1:
        return h  # no identity at all
    if i >= SESSIONS - 3:
        h["Mcp-Session-Id"] = f"remote-sess-{i}"  # remote-style identity
    else:
        h["X-Calm-Bridge-Session-Id"] = f"bench-bridge-{i}"
    return h


def marks_header(i: int, n: int) -> str:
    return _marks_header(i, 0 if os.environ.get("BENCH_MARKS_STATIC") else n // 50)


@__import__("functools").lru_cache(maxsize=None)
def _marks_header(i: int, version: int) -> str:
    import base64
    n = version * 50
    payload = {"v": 1, "harness": "claude_code", "host": "bench", "repo": "isizono/calm",
               "branch": f"bench-{i}", "files": [f"src/f{k}.py" for k in range(20)] + [f"src/v{n // 50}.py"],
               "cwd_miss": 0}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


async def one_session(client, i, out):
    h = headers_for(i)
    marks = os.environ.get("BENCH_MARKS") and "X-Calm-Bridge-Session-Id" in h
    for n in range(CALLS):
        if marks:
            h = {**h, "X-Calm-Marks": marks_header(i, n)}
        t0 = time.perf_counter()
        r = await client.post(URL, content=BODY, headers=h)
        dt = time.perf_counter() - t0
        if r.status_code != 200 or '"isError":true' in r.text:
            raise SystemExit(f"bad response {r.status_code}: {r.text[:300]}")
        out.append(dt * 1000)


async def run_round():
    out = []
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        # warmup
        await asyncio.gather(*(client.post(URL, content=BODY, headers=headers_for(i)) for i in range(SESSIONS)))
        await asyncio.gather(*(one_session(client, i, out) for i in range(SESSIONS)))
    return out


all_samples = []
for r in range(ROUNDS):
    s = asyncio.run(run_round())
    s.sort()
    all_samples += s
    print(f"round {r+1}: n={len(s)} median={statistics.median(s):.2f}ms "
          f"p95={s[int(len(s)*0.95)]:.2f}ms p99={s[int(len(s)*0.99)]:.2f}ms")
all_samples.sort()
n = len(all_samples)
print(f"ALL: n={n} median={statistics.median(all_samples):.2f}ms p95={all_samples[int(n*0.95)]:.2f}ms "
      f"p99={all_samples[int(n*0.99)]:.2f}ms")
time.sleep(1.5)  # let background writers flush
import sqlite3  # noqa: E402

c = sqlite3.connect(os.environ["CALM_DB_PATH"])
if os.environ.get("BENCH_MARKS"):
    print("marks rows:", c.execute("SELECT count(*) FROM session_marks").fetchone()[0],
          "counters:", c.execute("SELECT harness, name, count FROM session_mark_counters").fetchall())
print("ledger rows:", c.execute("SELECT session_id, id_kind, last_tool_call_at, ended_reason FROM sessions ORDER BY session_id").fetchall())
server.should_exit = True
