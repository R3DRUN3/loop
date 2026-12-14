"""Lease gate for the out-of-sandbox tool servers (fetchd, scand, reconsd).

Every domain tool takes the worker's `lease`. Before running, the tool server asks graphd
whether that lease is live (its intent is `running` and not past `lease_expires`); a dead
or forged lease gets no scan. After running, the result is recorded in graphd under the
lease, which is what lets `add_finding` check that evidence quotes really came from tool
output (evidence grounding).

Both calls carry TOOL_TOKEN, a secret only tool servers and graphd hold. Set LEASE_GATE=0
to run a tool server standalone, without graphd (no gating, nothing recorded).
"""
from __future__ import annotations

import functools
import logging
import os

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from . import netguard

log = logging.getLogger("toolgate")


def _graphd_url() -> str:
    """GRAPHD_URL if set; else the Service-link env Kubernetes injects for the graphd Service, which
    needs no DNS (k3d's tool pods use public resolvers and can't resolve *.svc.cluster.local);
    else the cluster DNS name."""
    if os.environ.get("GRAPHD_URL"):
        return os.environ["GRAPHD_URL"].rstrip("/")
    host, port = os.environ.get("GRAPHD_SERVICE_HOST"), os.environ.get("GRAPHD_SERVICE_PORT", "8080")
    if host:
        return f"http://{host}:{port}"
    return "http://graphd.kagent.svc.cluster.local:8080"


GRAPHD = _graphd_url()
TOKEN = os.environ.get("TOOL_TOKEN", "")
ENABLED = os.environ.get("LEASE_GATE", "1") != "0"


def _headers() -> dict:
    return {"X-Loop-Tool-Token": TOKEN} if TOKEN else {}


def run(lease: str, tool: str, fn):
    if not ENABLED:
        return fn()
    try:
        r = httpx.post(f"{GRAPHD}/api/leases/check", json={"lease": lease}, headers=_headers(), timeout=10)
        r.raise_for_status()
        body = r.json()
        valid = body.get("valid") is True
    except Exception as e:  # fail closed: no graphd, no scanning
        raise ToolError(f"cannot verify lease with graphd ({e!r}); refusing to run {tool}") from e
    if not valid:
        # graphd may explain WHY (e.g. per-intent tool-call budget reached); surface that verbatim so
        # the worker wraps up instead of retrying. Fall back to the generic lease message otherwise.
        raise ToolError(body.get("reason") or
                        "invalid or expired lease: pass the exact lease from your task message. "
                        "Tools only run while your intent is running.")
    # the task's authorized-target allowlist travels with the lease check; empty => no restriction
    with netguard.scope(body.get("targets")):
        result = fn()
    try:
        httpx.post(f"{GRAPHD}/api/leases/outputs", json={"lease": lease, "tool": tool, "result": result},
                   headers=_headers(), timeout=30).raise_for_status()
    except Exception as e:  # the scan already ran; return it, but say its quotes won't be grounded
        log.warning("recording %s output failed: %r", tool, e)
        if isinstance(result, dict):
            result["evidence_note"] = "output was not recorded; quotes from it will show as ungrounded"
    return result


def leased(fn):
    """Decorator for an MCP tool whose first parameter is `lease`. functools.wraps keeps the
    signature, so the MCP SDK still builds the tool schema from the original function.
    Argument errors are re-raised as ToolError so their text reaches the agent."""
    @functools.wraps(fn)
    def wrapper(lease: str, *args, **kwargs):
        try:
            return run(lease, fn.__name__, lambda: fn(lease, *args, **kwargs))
        except (ValueError, PermissionError) as e:  # bad arguments: show the agent why (see graphd.tool)
            raise ToolError(str(e)) from e
    return wrapper
