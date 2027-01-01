#!/usr/bin/env python3
"""release の前に通す E2E。使い方: python3 scripts/release_e2e.py <repo> <出すコミット> <前の release のタグ>

1. まっさらなインストール: launcher 経由の MCP で記録を作り、検索と check_in が通る
2. 前の版で作った DB を上げる: migration が全部当たり、データが読めて書ける

一時ディレクトリに専用の HOME と DB を作って動かす。CALM のポートが使われていれば
何もせず終了するので、動いている CALM は止めない。最後に "E2E PASSED" と出れば合格。
環境変数 E2E_REQUIRE_MEANING_SEARCH を立てると、出すコミットで意味の検索が動かないときも不合格にする。
"""
import asyncio
import glob
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

PORTS = (52836, 52837)


# ---- クライアント側 (各版の venv の中で動く) ----
def client(mode: str, root: str):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    async def main():
        # 前の版は DB を作れればよいので HTTP で直接呼ぶ
        # (1.12.0 の launcher は、初回のサーバー起動が30秒を超えると接続を諦める)
        transport = "http://localhost:52837/mcp" if mode == "seed" else StdioTransport(
            command=os.path.join(root, ".venv", "bin", "python"), args=["-m", "src.launcher"],
            env=dict(os.environ), cwd=root,
        )
        async with Client(transport, timeout=240) as c:
            def body(text):
                return json.JSONDecoder().raw_decode(text[text.index("{"):])[0]

            def jid(text, key):
                return body(text)[key]

            async def call(name, **args):
                for attempt in range(20):
                    r = await c.call_tool(name, args)
                    text = "".join(getattr(x, "text", "") for x in r.content)
                    # この2つは、1件が書けなくても全体はエラーにならず errors に入る
                    errors = body(text).get("errors") if name in ("add_decisions", "add_logs") else None
                    if not errors and '"error":' not in text[:40]:
                        return text
                    why = json.dumps(errors, ensure_ascii=False) if errors else text
                    # 1.12.0 は、起動直後の裏の書き込みと重なると待たずに落ちる。書かれていないので送り直す。
                    # 出すコミットで起きたら不具合なので、送り直さない
                    if mode != "seed" or "database is locked" not in why:
                        break
                    print(f"{name}: database is locked, retry {attempt + 1}")
                    await asyncio.sleep(0.5)
                raise AssertionError(f"{name}: {why[:300]}")

            state_path = os.environ["E2E_STATE"]
            if mode in ("fresh", "seed"):
                tid = jid(await call("add_topic", title="e2e-topic", description="e2e", tags=["domain:test"]), "topic_id")
                aid = jid(await call("add_activity", title="e2e-activity", description="e2e",
                                     tags=["domain:test", "intent:test"], check_in=False), "activity_id")
                await call("add_decisions", items=[{"topic_id": tid, "title": "e2e-decision", "decision": "e2eで作った決定", "reason": "確認"}])
                await call("add_logs", items=[{"topic_id": tid, "title": "e2e-log", "content": "e2eで作ったログ"}])
                await call("add_material", title="e2e-material", content="e2eの本文", tags=["domain:test"],
                           source="e2e", related=[{"type": "topic", "ids": [tid]}])
                json.dump({"tid": tid, "aid": aid}, open(state_path, "w"))
            st = json.load(open(state_path))
            assert "e2eで作った決定" in await call("get_decisions", entity_type="topic", entity_id=st["tid"]), "get_decisions"
            assert "e2eで作ったログ" in await call("get_logs", entity_type="topic", entity_id=st["tid"]), "get_logs"
            found = await call("search", keyword="e2eで作った")
            assert "e2e-decision" in found or "e2e-log" in found, "search: " + found[:300]
            assert "e2e-activity" in await call("check_in", activity_id=st["aid"]), "check_in"
            assert "e2e-material" in await call("search", keyword="e2e-material"), "material search"
            if mode == "verify":
                await call("add_logs", items=[{"topic_id": st["tid"], "title": "e2e-after", "content": "更新後に書いたログ"}])
                assert "更新後に書いたログ" in await call("get_logs", entity_type="topic", entity_id=st["tid"]), "write after upgrade"
            meaning = "vector" in found and '"degraded": true' not in found and "意味の検索は停止中" not in found
            if mode != "seed" and os.environ.get("E2E_REQUIRE_MEANING_SEARCH"):
                assert meaning, "meaning search did not run: " + found[:300]
            print(f"RESULT {mode}: ok (tools={len(await c.list_tools())}, meaning_search={'ok' if meaning else 'NOT CHECKED'})")

    asyncio.run(main())


# ---- 全体の進行 ----
def port_busy(port):
    for fam, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(fam) as s:
                s.settimeout(1)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            pass
    return False


def wait_bindable(port):
    """1.12.0 は閉じた接続が残っている間 (TIME_WAIT) は起動に失敗するので待つ"""
    for _ in range(150):
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))
            return
        except OSError:
            time.sleep(1)
    raise SystemExit(f"port {port} did not become free")


def stop_mine(work):
    """一時ディレクトリから起動したプロセスだけを止める"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
        for line in out.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if (work + "/") in cmd and int(pid) != os.getpid():
                try:
                    os.kill(int(pid), sig)
                except ProcessLookupError:
                    pass
        for _ in range(20):
            if not any(map(port_busy, PORTS)):
                return
            time.sleep(0.5)
    raise SystemExit("could not stop test servers")


def db_facts(path):
    c = sqlite3.connect(path)
    try:
        facts = {"migrations": c.execute("select count(*) from _yoyo_migration").fetchone()[0],
                 "integrity": c.execute("pragma integrity_check").fetchone()[0]}
        for t in ("discussion_topics", "activities", "decisions", "discussion_logs", "materials"):
            facts[t] = c.execute(f"select count(*) from {t}").fetchone()[0]
        return facts
    finally:
        c.close()


def main(repo, commit, prev):
    if any(map(port_busy, PORTS)):
        raise SystemExit("CALM ports are in use (a real server may be running). Run this on a clean machine.")
    real_home = os.path.expanduser("~")
    work = os.path.realpath(tempfile.mkdtemp(prefix="calm-e2e-"))
    shutil.copy(__file__, f"{work}/e2e.py")
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("CALM_", "CCM_", "CC_MEMORY_", "DISCUSSION_", "RELAY_", "CLAUDE_"))}
    base.setdefault("UV_CACHE_DIR", f"{real_home}/.cache/uv")
    base.setdefault("HF_HOME", f"{real_home}/.cache/huggingface")

    def install(name, ref):
        d = f"{work}/{name}"
        os.makedirs(d)
        ar = subprocess.run(["git", "-C", repo, "archive", ref], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", d], input=ar, check=True)
        subprocess.run(["uv", "sync", "-q", "--frozen"], cwd=d, env=base, check=True)
        return d

    def run(mode, d, label):
        home = f"{work}/home-{label}"
        os.makedirs(home, exist_ok=True)
        env = dict(base, HOME=home, CALM_DB_PATH=f"{home}/calm.db", E2E_STATE=f"{home}/state.json",
                   CALM_UNATTENDED_PICKUP="0", CALM_HABITS_RULES_EXPORT="0", RELAY_STATE_DIR=f"{home}/relay",
                   CALM_PROJECT_ROOT=d, CLAUDE_PLUGIN_ROOT=d)
        env["NO_PROXY"] = env["no_proxy"] = ",".join(filter(None, [base.get("NO_PROXY"), "localhost,127.0.0.1,::1"]))
        try:
            if mode == "seed":
                wait_bindable(52837)
                with open(f"{home}/server.log", "w") as log:
                    server = subprocess.Popen([f"{d}/.venv/bin/python", "-m", "src.main", "--transport", "http"],
                                              cwd=d, env=env, stdout=log, stderr=log)
                for _ in range(360):
                    if port_busy(52837):
                        break
                    if server.poll() is not None:
                        raise SystemExit("old server died: " + open(f"{home}/server.log").read()[-2000:])
                    time.sleep(0.5)
            subprocess.run([f"{d}/.venv/bin/python", f"{work}/e2e.py", "--client", mode, d],
                           env=env, cwd=home, check=True, timeout=420)
        finally:
            stop_mine(work)
        return f"{home}/calm.db"

    try:
        new = install("new", commit)
        old = install("old", prev)
        # 前の版を先に動かす。1.12.0 は別のサーバーを止めた直後だと起動できない
        db = run("seed", old, "upgrade")
        before = db_facts(db)
        run("verify", new, "upgrade")
        after = db_facts(db)
        run("fresh", new, "fresh")
        print("before", before)
        print("after ", after)
        want = len(glob.glob(f"{new}/migrations/*.sql")) + len(glob.glob(f"{new}/migrations/*.py"))
        had = len(glob.glob(f"{old}/migrations/*.sql")) + len(glob.glob(f"{old}/migrations/*.py"))
        print(f"migration files {had} -> {want}; applied +{after['migrations'] - before['migrations']}")
        assert after["migrations"] - before["migrations"] == want - had, "migration count"
        assert after["integrity"] == "ok", "integrity"
        for t in ("discussion_topics", "activities", "decisions", "materials"):
            assert after[t] >= before[t], f"rows lost in {t}"
        assert after["discussion_logs"] >= before["discussion_logs"] + 1, "rows lost in logs"
        print("E2E PASSED", commit, "from", prev)
    finally:
        if not os.environ.get("E2E_KEEP"):
            shutil.rmtree(work, ignore_errors=True)
        else:
            print("kept", work)


if __name__ == "__main__":
    if sys.argv[1] == "--client":
        client(sys.argv[2], sys.argv[3])
    else:
        main(*sys.argv[1:4])
