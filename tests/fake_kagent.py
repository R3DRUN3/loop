"""Fake kagent controller for offline tests.

Speaks the A2A HTTP JSON-RPC endpoint (POST /agents/{ns}/{name}) and plays scripted
planner/worker agents that call graphd over *real* MCP JSON-RPC, so the whole
engine <-> A2A <-> graphd path is exercised without a cluster or an LLM.

Goal-text switches:  NEVER_JUDGE (planner never judges)   BURN (every turn reports huge usage)
                     ENUM (a worker reports the email-vs-word 'username enumeration' false positive)
The verifier agent refutes ENUM's finding with same-format controls and confirms the others by re-fetching.
An intent titled with 'crash' returns without calling complete_intent.
The 'web' worker fetches /page (served here) through a real fetchd, so its finding's evidence is
grounded in recorded tool output; fabricated evidence and dead/forged leases must be rejected.
"""
import json
import os
import re
import sys

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

GRAPHD = os.environ["GRAPHD_URL"]
FETCHD = os.environ["FETCHD_URL"]
PORT = int(sys.argv[1])
WAKES: dict[str, int] = {}  # per-task planner wake counter (for LATE_DISPATCH)
PAGE = "apiVersion: v1\nkind: Pod\nmetadata:\n  name: web-1\nspec:\n  containers:\n  - name: web\n    resources: {}\n"
USAGE = "https://kagent.dev/extensions/usage/v1"
_id = 0


def mcp(tool: str, args: dict, base: str = GRAPHD):
    global _id
    _id += 1
    r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": _id, "method": "tools/call",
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
    if "LATE_DISPATCH" in goal:
        # whiff the first two wakes (dispatch nothing), then behave: the engine's planner_retries
        # must keep the task alive instead of declaring it exhausted on the first empty turn.
        WAKES[tid] = WAKES.get(tid, 0) + 1
        if WAKES[tid] < 3 and not intents:
            return 1500
        if not intents:
            mcp("add_intent", {"task_id": tid, "title": "inspect web", "instructions": "do it"})
        elif not pending and ov["findings"]:
            mcp("judge_goal", {"task_id": tid, "verdict": "proven", "summary": "recovered after empty turns"})
        return 1500
    if "ENUM" in goal and not intents:
        mcp("add_intent", {"task_id": tid, "title": "enum login", "instructions": "test login"})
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
    if "enum" in title:
        a = login(lease, "info@mail.com")
        b = login(lease, "jOrnrandom")
        r = mcp("add_finding", {"lease": lease, "title": "Username enumeration on login", "severity": "medium",
                                "description": "errors differ, so info@mail.com exists", "evidence": [a, b]})
        assert "finding_id" in r, r
        selfok = mcp("verify_finding", {"lease": lease, "verdict": "confirmed", "reason": "sure", "evidence": [a]})
        assert "_error" in selfok, "a worker must not verify its own finding"
        mcp("complete_intent", {"lease": lease, "status": "done", "summary": "found enumeration"})
        return 1200
    if "web" in title:
        mcp("add_asset", {"lease": lease, "kind": "pod", "key": "demo/web-1"})
        page = mcp("fetch_url", {"lease": lease, "url": f"http://127.0.0.1:{PORT}/page"}, FETCHD)
        assert page.get("status") == 200, page
        mcp("add_fact", {"lease": lease, "text": "web has no resource limits", "asset_keys": ["pod:demo/web-1"]})
        forged = mcp("fetch_url", {"lease": "forged", "url": f"http://127.0.0.1:{PORT}/page"}, FETCHD)
        assert "_error" in forged and "lease" in forged["_error"], f"fetchd must refuse a forged lease: {forged}"
        fake = mcp("add_finding", {"lease": lease, "title": "Runs as root", "severity": "high",
                                   "description": "made up", "evidence": ["securityContext: runAsUser: 0"]})
        assert "_error" in fake and "not found verbatim" in fake["_error"], f"strict mode must reject: {fake}"
        bad = mcp("add_finding", {"lease": lease, "title": "No limits", "severity": "medium",
                                  "description": "d", "evidence": [], "asset_keys": ["pod:demo/web-1"]})
        assert "_error" in bad, "finding without evidence must be rejected"
        mcp("add_finding", {"lease": lease, "title": "No limits", "severity": "medium",
                            "description": "pod runs unbounded",
                            "evidence": ["- name: web\n      resources: {}"],  # whitespace-insensitive
                            "impact": "a runaway pod can starve the node",
                            "poc": "kubectl -n demo get pod web-1 -o yaml | grep -A2 resources",
                            "remediation": "set resources.requests/limits on the container",
                            "asset_keys": ["pod:demo/web-1"]})
    else:
        mcp("add_asset", {"lease": lease, "kind": "pod", "key": "demo/api-1"})
    mcp("complete_intent", {"lease": lease, "status": "done", "summary": f"{title} ok"})
    # lease must now be dead
    late = mcp("add_fact", {"lease": lease, "text": "late write"})
    assert "_error" in late, "write after completion must be rejected"
    if "web" in title:
        dead = mcp("fetch_url", {"lease": lease, "url": f"http://127.0.0.1:{PORT}/page"}, FETCHD)
        assert "_error" in dead, "tools must refuse a completed intent's lease"
    return 1200


def login(lease: str, user: str) -> str:
    return mcp("fetch_url", {"lease": lease, "url": f"http://127.0.0.1:{PORT}/login?user={user}"}, FETCHD)["body"]


def verifier(lease: str) -> int:
    it = mcp("get_intent", {"lease": lease})
    f = it["finding"]
    assert f["evidence"] and f["description"], f
    early = mcp("complete_intent", {"lease": lease, "status": "done", "summary": "x"})
    assert "_error" in early and "no verdict" in early["_error"], early
    reuse = mcp("verify_finding", {"lease": lease, "verdict": "confirmed", "reason": "r", "evidence": f["evidence"]})
    assert "_error" in reuse, "the original quotes must not confirm a finding"
    if "enumeration" in f["title"]:
        original, c1, c2 = (login(lease, u) for u in ("info@mail.com", "zq8x1@mail.com", "zq8x2@mail.com"))
        assert original == c1 == c2, (original, c1, c2)
        v = {"verdict": "refuted", "reason": "made-up emails get the same error; only the format differs",
             "evidence": [c1]}
    else:
        mcp("fetch_url", {"lease": lease, "url": f"http://127.0.0.1:{PORT}/page"}, FETCHD)
        v = {"verdict": "confirmed", "reason": "re-fetched the manifest", "evidence": f["evidence"]}
    r = mcp("verify_finding", {"lease": lease, **v})
    assert r.get("status") == v["verdict"], r
    mcp("complete_intent", {"lease": lease, "status": "done", "summary": v["verdict"]})
    return 900


async def handle(req):
    body = await req.json()
    text = body["params"]["message"]["parts"][0]["text"]
    try:
        # scripted agents block on HTTP (incl. fetchd calling back to /page here): run off-loop
        if "lease:" in text:
            agent = verifier if req.path_params["name"] == "loop-verifier" else worker
            tokens = await run_in_threadpool(agent, re.search(r"lease: (\w+)", text).group(1))
        else:
            tokens = await run_in_threadpool(planner, re.search(r"Task id: (\S+)", text).group(1))
        state, out = "TASK_STATE_COMPLETED", "ok"
    except Exception as e:  # surface script errors to the test log
        print("FAKE AGENT ERROR", repr(e), flush=True)
        tokens, state, out = 0, "TASK_STATE_FAILED", repr(e)
    return JSONResponse({"jsonrpc": "2.0", "id": body["id"], "result": {"task": {
        "id": "t1", "contextId": "c1", "status": {"state": state},
        "artifacts": [{"parts": [{"text": out}]}],
        "metadata": {USAGE: {"totalTokens": tokens}}}}})


async def page(_):
    return PlainTextResponse(PAGE, headers={"X-Test": "curlish", "X-Powered-By": "fake/1.0"})


async def login_page(req):
    # no enumeration oracle: every well-formed email gets one error; non-emails fail validation
    ok = "@" in req.query_params.get("user", "")
    return PlainTextResponse("Wrong email or password" if ok else "Invalid email format")


async def redir(_):
    # 302 -> /page, for exercising fetchd's manual (re-guarded) redirect following
    return PlainTextResponse("", status_code=302, headers={"Location": "/page", "X-Hop": "1"})


app = Starlette(routes=[Route("/agents/{ns}/{name}", handle, methods=["POST"]),
                        Route("/page", page, methods=["GET"]),
                        Route("/login", login_page, methods=["GET"]),
                        Route("/redir", redir, methods=["GET"])])
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
