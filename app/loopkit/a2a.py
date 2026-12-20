"""Tiny A2A client for the kagent 1.0 controller (HTTP JSON-RPC transport).

Contract (kagent 1.0 docs, "Call an agent over A2A"):
  POST {controller}/agents/{namespace}/{name}      header  A2A-Version: 1.0
  method  SendMessage           -> blocks until the turn ends; reply in task.artifacts[].parts[].text
  method  SendStreamingMessage  -> SSE stream; the FIRST event carries the server-assigned task id,
                                   so the caller can CancelTask an in-flight turn (SendMessage only
                                   hands back the id once the turn is already over, too late to cancel)
  method  CancelTask            -> stops an in-flight turn (-> TASK_STATE_CANCELED)
  omitting contextId starts a NEW Session
  token usage: task.metadata["https://kagent.dev/extensions/usage/v1"].totalTokens

Every call here omits contextId on purpose: agents are stateless, state lives in graphd.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import httpx

USAGE_URI = "https://kagent.dev/extensions/usage/v1"


class A2AError(RuntimeError):
    pass


@dataclass
class Reply:
    state: str
    text: str
    tokens: int
    task_id: str
    context_id: str


def _parse(data: dict) -> Reply:
    if "error" in data:
        raise A2AError(f"A2A error: {data['error']}")
    res = data.get("result", data)
    task = res.get("task", res)  # tolerate both {"task": {...}} and a bare task
    state = task.get("status", {}).get("state", "UNKNOWN")
    parts = [p.get("text", "") for a in task.get("artifacts", []) for p in a.get("parts", [])]
    if not parts:  # some turns answer in the status message instead of an artifact
        msg = task.get("status", {}).get("message") or {}
        parts = [p.get("text", "") for p in msg.get("parts", [])]
    tokens = int((task.get("metadata", {}).get(USAGE_URI) or {}).get("totalTokens", 0))
    return Reply(state, "\n".join(p for p in parts if p).strip(), tokens, task.get("id", ""), task.get("contextId", ""))


async def rpc(client: httpx.AsyncClient, base: str, ns: str, agent: str, method: str, params: dict,
              timeout: float) -> dict:
    r = await client.post(
        f"{base.rstrip('/')}/agents/{ns}/{agent}",
        json={"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params},
        headers={"A2A-Version": "1.0", "Content-Type": "application/json"},
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json()


async def send(client: httpx.AsyncClient, base: str, ns: str, agent: str, text: str,
               timeout: float = 600.0) -> Reply:
    params = {"message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": [{"text": text}]}}
    return _parse(await rpc(client, base, ns, agent, "SendMessage", params, timeout))


def _event_task_id(res: dict) -> str:
    # the id is on the full task (first/last snapshots) or carried as taskId on incremental events
    t = res.get("task") or res.get("statusUpdate") or res.get("artifactUpdate") or {}
    return t.get("id") or t.get("taskId") or ""


async def send_streaming(client: httpx.AsyncClient, base: str, ns: str, agent: str, text: str,
                         timeout: float = 600.0, on_task_id: Callable[[str], None] | None = None) -> Reply:
    """Like send(), but over SSE so the task id is known mid-flight. on_task_id is invoked once,
    as soon as the server-assigned id is seen, so the caller can CancelTask the turn while it runs.
    The reply is built from the last full task snapshot the stream emits."""
    params = {"message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": [{"text": text}]}}
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "SendStreamingMessage", "params": params}
    headers = {"A2A-Version": "1.0", "Content-Type": "application/json", "Accept": "text/event-stream"}
    url = f"{base.rstrip('/')}/agents/{ns}/{agent}"
    final: dict | None = None
    notified = False
    async with client.stream("POST", url, json=body, headers=headers, timeout=timeout) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            try:
                res = json.loads(line[5:].strip()).get("result") or {}
            except ValueError:
                continue
            if not notified:
                tid = _event_task_id(res)
                if tid:
                    notified = True
                    if on_task_id:
                        try:
                            on_task_id(tid)
                        except Exception:  # a bad callback must never break the turn
                            pass
            if isinstance(res.get("task"), dict):  # full snapshot; the last one wins
                final = res["task"]
    if final is not None:
        return _parse({"result": {"task": final}})
    raise A2AError("stream ended without a task snapshot")


async def cancel(client: httpx.AsyncClient, base: str, ns: str, agent: str, task_id: str) -> None:
    try:
        await rpc(client, base, ns, agent, "CancelTask", {"id": task_id}, 15)
    except Exception:  # best effort
        pass
