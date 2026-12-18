"""graphd: the shared memory of the loop.

One process, two audiences:
  * MCP  (/mcp)  - tools that kagent agents call. Planner and worker get *different
                   subsets* of these tools, bound in their AgentTemplates (least privilege).
  * REST (/api)  - used by the engine (claim intents, record usage, set status) and by you.

Tool names here are a contract with deploy/30-agents.yaml. kagent does NOT validate
tool names at bind time, so run tests/e2e.py (or scripts/check-tools.sh) after any change.
"""
from __future__ import annotations

import base64
import binascii
import functools
import hmac
import logging
import os

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from .store import Store

# DATABASE_URL (postgres://...) lets graphd run as several replicas; else SQLite at DB_PATH (one replica).
STORE = Store(os.environ.get("DATABASE_URL") or os.environ.get("DB_PATH", ":memory:"),
              evidence_mode=os.environ.get("EVIDENCE_MODE", "strict"),
              lease_ttl_s=float(os.environ.get("LEASE_TTL_S", "480")),
              max_tool_calls_per_intent=int(os.environ.get("MAX_TOOL_CALLS_PER_INTENT", "12")),
              verify_findings=os.environ.get("VERIFY_FINDINGS", "on") != "off",
              verify_max_tool_calls=int(os.environ.get("VERIFY_MAX_TOOL_CALLS", "6")))
# Shared secret for the tool-server API (/api/leases/*). Agents never get it, so a worker cannot
# forge "tool output" to ground fabricated evidence. Empty = open (local dev only).
TOOL_TOKEN = os.environ.get("TOOL_TOKEN", "")
if not TOOL_TOKEN:
    logging.getLogger("graphd").warning("TOOL_TOKEN unset: /api/leases/* is unauthenticated (dev only)")

# HTTP Basic auth for the control API (/api/tasks, /api/intents, reports, ...). The engine and any
# external integration send it. Empty API_PASSWORD leaves the control API open (local dev only).
# The lease endpoints (/api/leases/*) keep their own TOOL_TOKEN; /healthz and /mcp stay open.
API_USER = os.environ.get("API_USER", "loop")
API_PASSWORD = os.environ.get("API_PASSWORD", "")
if not API_PASSWORD:
    logging.getLogger("graphd").warning("API_PASSWORD unset: the control API (/api/tasks ...) is unauthenticated (dev only)")

mcp = MCPServer(
    "graphd",
    instructions="Shared dual-graph memory for a planner/worker exploration loop.",
)


def tool(fn):
    """Register an MCP tool whose anticipated errors (bad lease, missing evidence, unknown id...)
    reach the agent verbatim. The SDK hides the text of any other exception type, so without this
    the agent would only see 'Error executing tool X' and could not fix its call."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ValueError, PermissionError, KeyError) as e:
            raise ToolError(str(e)) from e
    return mcp.tool()(wrapper)


# ============================================================== PLANNER TOOLS
@tool
def graph_overview(task_id: str) -> dict:
    """Read the whole situation: goal, status, todolist, intents (newest first), recent facts,
    findings and the coverage ledger (which in-scope assets are tested / untested).
    Call this FIRST on every wake-up."""
    return STORE.overview(task_id)


@tool
def list_intents(task_id: str, status: str = "") -> list[dict]:
    """List intents, optionally filtered by status (pending|running|done|failed)."""
    return STORE.list_intents(task_id, status)


@tool
def add_intent(task_id: str, title: str, instructions: str,
               asset_keys: list[str] | None = None, based_on_facts: list[str] | None = None) -> dict:
    """Dispatch ONE new unit of work for a worker. `title` must be short and unique;
    `instructions` must be self-contained with a clear stopping condition.
    `asset_keys` are existing assets as 'kind:key' (e.g. 'pod:demo/web-1') this intent targets.
    `based_on_facts` are fact ids that motivated it. Duplicates are rejected by the program."""
    return STORE.add_intent(task_id, title, instructions, asset_keys, based_on_facts)


@tool
def set_todolist(task_id: str, text: str) -> dict:
    """Overwrite your multi-step plan (kept across wake-ups). Use it for ordered chains where
    step N+1 needs facts from step N."""
    return STORE.set_todolist(task_id, text)


@tool
def search_graph(task_id: str, query: str) -> list[dict]:
    """Substring search over facts, findings and intents of this task."""
    return STORE.search(task_id, query)


@tool
def judge_goal(task_id: str, verdict: str, summary: str) -> dict:
    """Close or continue the goal. verdict: 'proven' (goal met, closes the task),
    'continue' (more work is queued), 'exhausted' (nothing left worth trying; only allowed
    when no intents are pending/running). Both closing verdicts are refused while findings are still
    being verified. `summary` is the final answer for a human."""
    return STORE.judge(task_id, verdict, summary)


# =============================================================== WORKER TOOLS
@tool
def get_intent(lease: str) -> dict:
    """Return your intent (title, instructions, target assets, facts already known about them).
    `lease` is the secret token from your task message."""
    return STORE.get_intent(lease)


@tool
def add_asset(lease: str, kind: str, key: str, parent: str = "") -> dict:
    """Report an entity you discovered. kind: short noun (pod, deployment, host, endpoint...).
    key: stable unique name. parent: optional 'kind:key' of the containing entity.
    The program deduplicates; just report what you see."""
    return STORE.add_asset(lease, kind, key, parent)


@tool
def add_fact(lease: str, text: str, asset_keys: list[str] | None = None) -> dict:
    """Record ONE atomic, verifiable observation (not an opinion). Anchor it to the assets it
    is about as 'kind:key'. Unknown assets are created."""
    return STORE.add_fact(lease, text, asset_keys)


@tool
def add_finding(lease: str, title: str, severity: str, description: str,
                evidence: list[str], asset_keys: list[str] | None = None,
                impact: str = "", poc: str = "", remediation: str = "") -> dict:
    """Record an issue/result worth a human's attention, in a pentest-report shape. severity:
    info|low|medium|high|critical.
    `evidence` MUST be 1+ short quotes copied verbatim from tool OUTPUT that prove it (grounded).
    `impact`: who/what is affected and why it matters (free text).
    `poc`: reproducible steps/commands a human can re-run to confirm it (free text, NOT grounded --
    this is where your curl/nmap/etc. commands go; do NOT put commands in `evidence`, they are
    inputs and would be rejected as ungrounded).
    `remediation`: how to fix it (free text).
    Anything above `info` is then re-tested by an independent verifier that tries to refute it.
    Re-recording the same finding later fills any of these left empty the first time."""
    return STORE.add_finding(lease, title, severity, description, evidence, asset_keys,
                             impact, poc, remediation)


@tool
def verify_finding(lease: str, verdict: str, reason: str, evidence: list[str] | None = None) -> dict:
    """VERIFIER ONLY: rule once on the finding your intent names.
    verdict: 'confirmed' (you reproduced it AND ruled out the benign explanations), 'refuted' (a benign
    explanation accounts for it) or 'inconclusive' (you could not settle it, e.g. a needed control is
    unavailable). `reason`: what you compared and why it leads to this verdict.
    `evidence`: short verbatim quotes from the output of tool calls YOU made under this lease; required
    for 'confirmed' (quotes from the original finding are not accepted)."""
    return STORE.verify_finding(lease, verdict, reason, evidence)


@tool
def search_facts(lease: str, query: str) -> list[dict]:
    """Substring search over everything recorded so far in your task (facts, findings, intents)."""
    return STORE.search(STORE.task_of_lease(lease), query)


@tool
def complete_intent(lease: str, status: str, summary: str) -> dict:
    """Finish your intent exactly once. status: 'done' or 'failed'. summary: 1-3 sentences.
    After this call your lease is dead; stop working."""
    return STORE.complete_intent(lease, status, summary)


# ==================================================================== REST API
def _j(data, status=200):
    return JSONResponse(data, status_code=status)


async def _body(req: Request) -> dict:
    try:
        return await req.json()
    except Exception:
        return {}


def _guard(fn):
    @functools.wraps(fn)
    async def wrapper(req: Request):
        try:
            return await fn(req)
        except KeyError as e:
            return _j({"error": str(e)}, 404)
        except ValueError as e:
            return _j({"error": str(e)}, 400)
        except PermissionError as e:
            return _j({"error": str(e)}, 403)
    return wrapper


def _api_auth(req: Request) -> bool:
    """HTTP Basic auth for the control API. Empty API_PASSWORD = open (dev only). The username and
    password are compared in constant time so a wrong one leaks nothing through timing."""
    if not API_PASSWORD:
        return True
    scheme, _, raw = req.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        user, _, pw = base64.b64decode(raw, validate=True).decode("utf-8", "replace").partition(":")
    except (binascii.Error, ValueError):
        return False
    ok_user = hmac.compare_digest(user, API_USER)
    ok_pw = hmac.compare_digest(pw, API_PASSWORD)
    return ok_user and ok_pw


def _api(fn):
    """Like _guard, but first require HTTP Basic auth (401 otherwise). For the control routes;
    the lease routes use _guard + TOOL_TOKEN instead."""
    guarded = _guard(fn)

    @functools.wraps(fn)
    async def wrapper(req: Request):
        if not _api_auth(req):
            return JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="loop", charset="UTF-8"'})
        return await guarded(req)
    return wrapper


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request):
    try:
        STORE.ping()  # not ready while the database is unreachable (matters with Postgres)
    except Exception as e:
        logging.getLogger("graphd").warning("healthz: database unreachable: %s", e)
        return PlainTextResponse("database unreachable", status_code=503)
    return PlainTextResponse("ok")


@mcp.custom_route("/api/tasks", methods=["GET", "POST"])
@_api
async def tasks(req: Request):
    if req.method == "POST":
        b = await _body(req)
        if not b.get("goal"):
            return _j({"error": "goal required"}, 400)
        return _j(STORE.create_task(b["goal"], b.get("brief", ""), b.get("scope", "default"),
                                    b.get("seed_assets"), b.get("seed", True), b.get("seed_intent"),
                                    b.get("targets")))
    return _j(STORE.list_tasks(req.query_params.get("status")))


@mcp.custom_route("/api/tasks/{tid}/state", methods=["GET"])
@_api
async def task_state(req: Request):
    return _j(STORE.state(req.path_params["tid"]))


@mcp.custom_route("/api/tasks/{tid}/claim", methods=["POST"])
@_api
async def task_claim(req: Request):
    b = await _body(req)
    return _j({"intent": STORE.claim_next(req.path_params["tid"], b.get("ttl_s"))})


@mcp.custom_route("/api/tasks/{tid}/requeue", methods=["POST"])
@_api
async def task_requeue(req: Request):
    return _j({"requeued": STORE.requeue_running(req.path_params["tid"])})


@mcp.custom_route("/api/tasks/{tid}/wrapup", methods=["POST"])
@_api
async def task_wrapup(req: Request):
    return _j(STORE.wrapup(req.path_params["tid"]))


@mcp.custom_route("/api/tasks/{tid}/usage", methods=["POST"])
@_api
async def task_usage(req: Request):
    b = await _body(req)
    STORE.record_usage(req.path_params["tid"], b.get("role", "?"), int(b.get("tokens", 0)))
    return _j({"ok": True})


@mcp.custom_route("/api/tasks/{tid}/status", methods=["POST"])
@_api
async def task_status(req: Request):
    b = await _body(req)
    return _j(STORE.set_status(req.path_params["tid"], b["status"], b.get("summary", "")))


@mcp.custom_route("/api/tasks/{tid}/report", methods=["GET"])
@_api
async def task_report(req: Request):
    # ?format=json returns the report as structured JSON (terminal-safe: JSON escapes the raw
    # evidence bytes that otherwise trip curl's binary guard on the markdown form). Default is
    # the full markdown report.
    tid = req.path_params["tid"]
    if req.query_params.get("format") == "json":
        return _j(STORE.report_json(tid))
    return PlainTextResponse(STORE.report(tid), media_type="text/markdown")


@mcp.custom_route("/api/tasks/{tid}/graph", methods=["GET"])
@_api
async def task_graph(req: Request):
    return _j(STORE.graph(req.path_params["tid"]))


@mcp.custom_route("/api/tasks/{tid}/findings", methods=["GET"])
@_api
async def task_findings(req: Request):
    # Structured, severity-ordered findings with no raw evidence bytes (counts + grounding label
    # only), so it is safe to print straight to a terminal. Reads the live graph: use it to watch
    # findings land mid-run. The full /report endpoint carries the verbatim evidence quotes.
    return _j(STORE.findings(req.path_params["tid"]))


@mcp.custom_route("/api/intents/{iid}", methods=["GET", "POST"])
@_api
async def intent(req: Request):
    iid = req.path_params["iid"]
    if req.method == "GET":
        return _j({"status": STORE.intent_status(iid)})
    b = await _body(req)
    return _j(STORE.finish_intent(iid, b.get("status", "failed"), b.get("summary", "")))


# ------------------------------------------------- tool-server API (toolgate.py)
def _tool_auth(req: Request) -> bool:
    return not TOOL_TOKEN or hmac.compare_digest(req.headers.get("x-loop-tool-token", ""), TOOL_TOKEN)


@mcp.custom_route("/api/leases/check", methods=["POST"])
@_guard
async def lease_check(req: Request):
    if not _tool_auth(req):
        return _j({"error": "bad tool token"}, 401)
    return _j(STORE.check_lease(str((await _body(req)).get("lease", ""))))


@mcp.custom_route("/api/leases/outputs", methods=["POST"])
@_guard
async def lease_output(req: Request):
    if not _tool_auth(req):
        return _j({"error": "bad tool token"}, 401)
    b = await _body(req)
    return _j(STORE.record_output(str(b.get("lease", "")), str(b.get("tool", "?")), b.get("result")))


@mcp.custom_route("/api/leases/report", methods=["POST"])
@_guard
async def lease_report(req: Request):
    # sysreptord fetches the task's consolidated report via the worker's lease (TOOL_TOKEN only,
    # no control-API creds). A dead/forged lease raises PermissionError -> 403 (see _guard).
    if not _tool_auth(req):
        return _j({"error": "bad tool token"}, 401)
    return _j(STORE.report_for_lease(str((await _body(req)).get("lease", ""))))


def build_app():
    # Disable DNS-rebinding protection: in-cluster callers use Host: graphd.<ns>.svc.cluster.local,
    # which the SDK's localhost-only default would reject. The Service is ClusterIP-only.
    return mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def main():
    try:
        uvicorn.run(build_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), log_level="info")
    finally:
        STORE.close()  # with Postgres: close the pool (its threads otherwise stall exit)


if __name__ == "__main__":
    main()
