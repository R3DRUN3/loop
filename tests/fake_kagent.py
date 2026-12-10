"""Fake kagent controller for offline tests.

Speaks the A2A HTTP JSON-RPC endpoint (POST /agents/{ns}/{name}) and plays scripted
planner/worker agents that call graphd over *real* MCP JSON-RPC, so the whole
engine <-> A2A <-> graphd path is exercised without a cluster or an LLM.

Goal-text switches:  NEVER_JUDGE (planner never judges)   BURN (every turn reports huge usage)
An intent titled with 'crash' returns without calling complete_intent.
"""
import json
import os
import re
import sys

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

GRAPHD = os.environ["GRAPHD_URL"]
PORT = int(sys.argv[1])
USAGE = "https://kagent.dev/extensions/usage/v1"
_id = 0


def mcp(tool: str, args: dict):
    global _id
    _id += 1
    r = httpx.post(f"{GRAPHD}/mcp", json={"jsonrpc": "2.0", "id": _id, "method": "tools/call",
                                          "params": {"name": tool, "arguments": args}},
                   headers={"Accept": "application/json, text/event-stream",
                            "Host": "graphd.kagent.svc.cluster.local:8080"}, timeout=20)
    r.raise_for_status()
    res = r.json()["result"]
    if res.get("isError"):
        return {"_error": res["content"][0]["text"]}
    if res.get("structuredContent") is not None:
        sc = res["structuredContent"]
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(res["content"][0]["text"])


def burn(goal: str) -> int:
    return 900000 if "BURN" in goal else 1500


def planner(tid: str) -> int:
    ov = mcp("graph_overview", {"task_id": tid})
    goal = ov["task"]["goal"]
    intents = ov["intents_newest_first"]
    titles = {i["title"] for i in intents}
    pending = [i for i in intents if i["status"] in ("pending", "running")]
    if "BURN" in goal and not intents:
        mcp("add_intent", {"task_id": tid, "title": "burn", "instructions": "x"})
        return burn(goal)
    if "NEVER_JUDGE" in goal:
        return 1500
    if not intents:
        mcp("set_todolist", {"task_id": tid, "text": "1 inspect 2 probe"})
        for t in ("inspect web", "inspect api", "crash probe"):
            mcp("add_intent", {"task_id": tid, "title": t, "instructions": f"do {t}"})
        # duplicate must be rejected by the program
        dup = mcp("add_intent", {"task_id": tid, "title": "Inspect  WEB", "instructions": "again"})
        assert dup.get("created") is False, dup
        return 1500
    if not pending and ov["findings"] and ov["coverage"]["total"] >= 0:
        mcp("judge_goal", {"task_id": tid, "verdict": "proven", "summary": "found the planted issue"})
    return burn(goal)


def worker(lease: str) -> int:
    it = mcp("get_intent", {"lease": lease})
    title = it["title"]
    if "crash" in title:
        return 1000  # returns without complete_intent
    if "web" in title:
        mcp("add_asset", {"lease": lease, "kind": "pod", "key": "demo/web-1"})
        mcp("add_fact", {"lease": lease, "text": "web has no resource limits", "asset_keys": ["pod:demo/web-1"]})
        bad = mcp("add_finding", {"lease": lease, "title": "No limits", "severity": "medium",
                                  "description": "d", "evidence": [], "asset_keys": ["pod:demo/web-1"]})
        assert "_error" in bad, "finding without evidence must be rejected"
        mcp("add_finding", {"lease": lease, "title": "No limits", "severity": "medium",
                            "description": "pod runs unbounded", "evidence": ["resources: {}"],
                            "asset_keys": ["pod:demo/web-1"]})
    else:
        mcp("add_asset", {"lease": lease, "kind": "pod", "key": "demo/api-1"})
    mcp("complete_intent", {"lease": lease, "status": "done", "summary": f"{title} ok"})
    # lease must now be dead
    late = mcp("add_fact", {"lease": lease, "text": "late write"})
    assert "_error" in late, "write after completion must be rejected"
    return 1200


async def handle(req):
    body = await req.json()
    text = body["params"]["message"]["parts"][0]["text"]
    try:
        if "lease:" in text:
            tokens = worker(re.search(r"lease: (\w+)", text).group(1))
        else:
            tokens = planner(re.search(r"Task id: (\S+)", text).group(1))
        state, out = "TASK_STATE_COMPLETED", "ok"
    except Exception as e:  # surface script errors to the test log
        print("FAKE AGENT ERROR", repr(e), flush=True)
        tokens, state, out = 0, "TASK_STATE_FAILED", repr(e)
    return JSONResponse({"jsonrpc": "2.0", "id": body["id"], "result": {"task": {
        "id": "t1", "contextId": "c1", "status": {"state": state},
        "artifacts": [{"parts": [{"text": out}]}],
        "metadata": {USAGE: {"totalTokens": tokens}}}}})


app = Starlette(routes=[Route("/agents/{ns}/{name}", handle, methods=["POST"])])
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
