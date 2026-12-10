"""Offline end-to-end test: graphd + fake kagent controller + real engine. No cluster, no LLM.

Run:  python tests/e2e.py
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
G_PORT, K_PORT = 18081, 18083
GRAPHD = f"http://127.0.0.1:{G_PORT}"
procs: list[subprocess.Popen] = []


def spawn(args, env_extra=None, name=""):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "app"), **(env_extra or {})}
    p = subprocess.Popen([PY, *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    p.name = name
    procs.append(p)
    return p


def wait_http(url, tries=60):
    for _ in range(tries):
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"{url} did not come up")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def contract_check():
    """Tool names bound in AgentTemplates must exist in graphd (kagent does not validate them)."""
    sys.path.insert(0, str(ROOT / "app"))
    import asyncio

    from loopkit import fetchd, graphd, reconsd, scand
    served = {"graphd": {t.name for t in asyncio.run(graphd.mcp.list_tools())},
              "fetchd": {t.name for t in asyncio.run(fetchd.mcp.list_tools())},
              "scand": {t.name for t in asyncio.run(scand.mcp.list_tools())},
              "reconsd": {t.name for t in asyncio.run(reconsd.mcp.list_tools())}}
    docs = list(yaml.safe_load_all((ROOT / "deploy/30-agents.yaml").read_text()))
    ok = True
    for d in docs:
        if d and d["kind"] == "AgentTemplate":
            for tool in d["spec"]["tools"]:
                m = tool["mcp"]
                srv = m["server"]["name"]
                if srv in served:
                    missing = set(m["tools"]) - served[srv]
                    if missing:
                        print(f"  missing tools in {srv}:", d["metadata"]["name"], missing)
                        ok = False
    # planner must not hold worker tools and vice versa
    tpl = {d["metadata"]["name"]: {t for tl in d["spec"]["tools"] if tl["mcp"]["server"]["name"] == "graphd"
                                   for t in tl["mcp"]["tools"]} for d in docs if d and d["kind"] == "AgentTemplate"}
    ok &= not (tpl["loop-planner"] & tpl["loop-worker"])
    check(ok, "tool-binding contract: templates only bind tools graphd serves; planner/worker sets disjoint")


def run_task(goal, timeout=90, **engine_env):
    t = httpx.post(f"{GRAPHD}/api/tasks", json={"goal": goal, "seed_assets": ["pod:demo/seed"]}).json()["task_id"]
    env = {"GRAPHD_URL": GRAPHD, "KAGENT_URL": f"http://127.0.0.1:{K_PORT}", "DEBOUNCE_S": "0.3",
           "POLL_S": "0.2", "WORKERS": "2", **{k: str(v) for k, v in engine_env.items()}}
    spawn(["-m", "loopkit.engine"], env, "engine")
    end = time.time() + timeout
    while time.time() < end:
        st = httpx.get(f"{GRAPHD}/api/tasks/{t}/state").json()
        if st["status"] != "running":
            return t, st
        time.sleep(0.3)
    return t, httpx.get(f"{GRAPHD}/api/tasks/{t}/state").json()


def main():
    contract_check()
    try:
        spawn(["-m", "loopkit.graphd"], {"PORT": str(G_PORT), "DB_PATH": ":memory:"}, "graphd")
        wait_http(f"{GRAPHD}/healthz")
        spawn([str(ROOT / "tests/fake_kagent.py"), str(K_PORT)], {"GRAPHD_URL": GRAPHD}, "fake")
        time.sleep(1.0)

        # --- 1 happy path
        t, st = run_task("find what is wrong")
        check(st["status"] == "done" and st["verdict"] == "proven", f"happy path ends done/proven ({st})")
        check(st["done"] >= 2 and st["failed"] == 1, f"2 intents done, crash intent failed ({st['done']}/{st['failed']})")
        check(st["tokens_used"] > 0, f"usage recorded ({st['tokens_used']} tokens)")
        rep = httpx.get(f"{GRAPHD}/api/tasks/{t}/report").text
        check("[MEDIUM] No limits" in rep and "resources: {}" in rep, "report has finding with verbatim evidence")
        check(re.search(r"coverage: \d+/\d+", rep) is not None, "report has coverage ledger")
        g = httpx.get(f"{GRAPHD}/api/tasks/{t}/graph").json()
        check({"goal", "intent", "fact", "finding"} <= {n["type"] for n in g["nodes"]}, "graph has goal/intent/fact/finding nodes")
        check(any(e["rel"] == "spawns" for e in g["edges"]) and any(e["rel"] == "proves" for e in g["edges"]), "graph has spawns/proves edges")

        # --- 2 planner never judges -> stalled
        t2, st2 = run_task("NEVER_JUDGE please")
        check(st2["status"] == "stalled", f"quiescent without verdict -> stalled ({st2['status']})")

        # --- 3 budget
        t3, st3 = run_task("BURN tokens", TASK_BUDGET_TOKENS=100000, RESERVE_TOKENS=10000)
        check(st3["status"] == "timeout", f"budget exceeded -> timeout ({st3['status']})")

        # --- 4 forged lease
        r = httpx.post(f"{GRAPHD}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "add_fact", "arguments": {"lease": "forged", "text": "x"}}},
            headers={"Accept": "application/json, text/event-stream"}).json()
        check(r["result"].get("isError") is True, "forged lease rejected")
        print("\nALL PASS")
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                out = p.communicate(timeout=5)[0]
                if "Traceback" in (out or "") or "FAKE AGENT ERROR" in (out or ""):
                    print(f"--- {p.name} log ---\n{out[-2500:]}")
            except Exception:
                p.kill()


if __name__ == "__main__":
    main()
