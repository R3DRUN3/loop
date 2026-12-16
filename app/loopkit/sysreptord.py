"""sysreptord: publish a task's report to SysReptor as a note. Optional: deployed only with SYSREPTOR=cloud.

What it is for
--------------
Delivery, not research. When a run has produced its report, a worker calls `publish_report` and this
server pushes the consolidated markdown report into SysReptor (https://sysreptor.com) as a NOTE,
either in a pentest project (SYSREPTOR_PROJECT_ID) or in the API user's personal notes. That gives
the human a copy of loop's findings inside their reporting tool without copy-paste.

Unlike searchd, sending engagement data OUT is the whole point here: the report names the target and
quotes evidence, and it goes to the SysReptor instance the operator configured -- nowhere else. The
destination is fixed (SYSREPTOR_URL), operator-set, never agent-controlled, so there is no target to
netguard (same as searchd/Tavily); the pod is still under 28-tool-egress (loop-role: tool): public
egress only, no cluster access.

How it gets the report (no control-API creds in this pod)
---------------------------------------------------------
`publish_report` is lease-gated like every tool server (toolgate). It fetches the report from graphd
via POST /api/leases/report with the worker's lease and the shared TOOL_TOKEN: graphd resolves the
lease to its task, so a worker can publish only its OWN task's report. The result is recorded under
the lease for audit, but it is a NON_EVIDENCE_TOOL in graphd, so a note url never grounds a finding.

SysReptor API (docs.sysreptor.com), verbatim where it matters
-------------------------------------------------------------
  * Auth header: ``Authorization: Bearer <token>`` (token from <base>/users/self/apitokens/).
  * Create note: POST <base>/api/v1/pentestprojects/{project_id}/notes/  (a project note), or
                 POST <base>/api/v1/pentestusers/self/notes/            (a personal note).
  * Body: {"order": null, "parent": null, "checked": null, "title": "...", "text": "..."};
    ``text`` is Markdown (Note dataclass: "text (str) - Note text content (markdown)").

Env: SYSREPTOR_URL (required, e.g. https://demo.sysre.pt), SYSREPTOR_API_TOKEN (required),
SYSREPTOR_PROJECT_ID (optional default project; without it, and without a project_id arg, notes go to
personal notes), SYSREPTOR_TIMEOUT_S (default 30), SYSREPTOR_MAX_CHARS (report text cap, default
500000), SYSREPTOR_URL override for tests via SYSREPTOR_URL + an injected transport.
"""
from __future__ import annotations

import os
import re

import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from . import toolgate
from .toolgate import leased

TIMEOUT_S = float(os.environ.get("SYSREPTOR_TIMEOUT_S", "30"))
MAX_CHARS = max(1000, int(os.environ.get("SYSREPTOR_MAX_CHARS", "500000")))
MAX_TITLE = 255
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")   # SysReptor ids are UUIDs; it goes in the URL path
# SysReptor status -> what the worker should do about it
_ERRORS = {
    400: "SysReptor rejected the note (bad request body)",
    401: "SysReptor publishing is misconfigured (API token missing or invalid)",
    403: "the SysReptor API token lacks permission for this project (or the project is read-only)",
    404: "the SysReptor project was not found (check SYSREPTOR_PROJECT_ID)",
    413: "the report is too large for SysReptor; it was not published",
    429: "SysReptor rate limit hit; try publishing again later",
}

mcp = MCPServer("sysreptord", instructions="Publish a task's report to SysReptor as a note, for a sandboxed worker.")
_transport: httpx.BaseTransport | None = None  # tests inject an httpx.MockTransport for the SysReptor call


def _base_url() -> str:
    return os.environ.get("SYSREPTOR_URL", "").strip().rstrip("/")


def _token() -> str:
    return os.environ.get("SYSREPTOR_API_TOKEN", "").strip()


def _fetch_report(lease: str) -> dict:
    """Get the consolidated report for the lease's task from graphd (TOOL_TOKEN-authenticated)."""
    try:
        r = httpx.post(f"{toolgate.GRAPHD}/api/leases/report", json={"lease": lease},
                       headers=toolgate._headers(), timeout=30)
    except httpx.HTTPError as e:
        raise ValueError(f"could not reach graphd to fetch the report ({type(e).__name__})") from e
    if r.status_code == 403:
        raise ValueError("invalid or expired lease: the report can only be published while your intent is running")
    r.raise_for_status()
    return r.json()


def publish(lease: str, report_text: str, goal: str, task_id: str, *, title: str | None = None,
            project_id: str | None = None, personal: bool = False) -> dict:
    """The tool body, separate from the MCP/lease wrapper so tests can drive it with a mock SysReptor
    transport. `report_text`/`goal`/`task_id` come from graphd; this only builds the note and POSTs it."""
    base = _base_url()
    key = _token()
    if not base or not key:
        raise ValueError("SysReptor publishing is not configured on this deployment "
                         "(SYSREPTOR_URL / SYSREPTOR_API_TOKEN unset)")
    text = (report_text or "").strip()
    if not text:
        raise ValueError("the report is empty; nothing to publish")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rstrip() + "\n\n_[report truncated by sysreptord]_"
    title = " ".join((title or f"loop: {goal}").split())[:MAX_TITLE] or f"loop report {task_id}"

    pid = (project_id or os.environ.get("SYSREPTOR_PROJECT_ID", "")).strip()
    if personal or not pid:
        url, target = f"{base}/api/v1/pentestusers/self/notes/", "personal notes"
    else:
        if not _PROJECT_ID_RE.match(pid):
            raise ValueError("project_id must be a SysReptor project id (letters, digits, hyphens)")
        url, target = f"{base}/api/v1/pentestprojects/{pid}/notes/", f"project {pid}"

    body = {"order": None, "parent": None, "checked": None, "title": title, "text": text}
    try:
        with httpx.Client(timeout=TIMEOUT_S, transport=_transport) as c:
            r = c.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as e:
        raise ValueError(f"could not reach SysReptor ({type(e).__name__}); try again later") from e
    if r.status_code not in (200, 201):
        detail = ""
        try:
            detail = str(r.json())[:300]
        except Exception:  # noqa: BLE001 - non-JSON error body
            pass
        msg = _ERRORS.get(r.status_code, f"SysReptor returned HTTP {r.status_code}")
        raise ValueError(f"{msg}{f': {detail}' if detail and r.status_code in (400, 404) else ''}")
    note = r.json() if r.content else {}
    note_id = note.get("id", "")
    return {"published": True, "target": target, "title": title, "note_id": note_id,
            "chars": len(text), "task_id": task_id}


@mcp.tool()
@leased
def publish_report(lease: str, title: str = "", project_id: str = "", personal: bool = False) -> dict:
    """Publish THIS task's consolidated report to SysReptor as a note (Markdown). Call this when your
    intent is to deliver/publish the report -- typically a final reporting intent once the goal is
    proven or exhausted. The report is fetched from loop's own graph (findings with evidence, facts,
    coverage, lineage); you do not pass the text. By default it goes to the configured SysReptor
    project (SYSREPTOR_PROJECT_ID); set personal=True to post to your SysReptor personal notes, or
    pass project_id to target a specific project. Returns the created note id and where it landed.
    Options: title (defaults to "loop: <goal>"). This publishes engagement data (target, evidence)
    to the operator's SysReptor instance -- that is intended, unlike web_search.
    `lease`: the lease token from your task message (required).
    """
    rep = _fetch_report(lease)
    return publish(lease, rep.get("report", ""), rep.get("goal", ""), rep.get("task_id", ""),
                   title=title or None, project_id=project_id or None, personal=bool(personal))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request):
    return PlainTextResponse("ok")


def build_app():
    return mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def main():
    uvicorn.run(build_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), log_level="info")


if __name__ == "__main__":
    main()
