"""Tiny A2A client for the kagent 1.0 controller (HTTP JSON-RPC transport).

Contract (kagent 1.0 docs, "Call an agent over A2A"):
  POST {controller}/agents/{namespace}/{name}      header  A2A-Version: 1.0
  method  SendMessage  -> blocks until the turn ends (or pauses for a human)
  omitting contextId starts a NEW Session; the reply text is in task.artifacts[].parts[].text
  token usage: task.metadata["https://kagent.dev/extensions/usage/v1"].totalTokens

Every call here omits contextId on purpose: agents are stateless, state lives in graphd.
"""
from __future__ import annotations

import uuid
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


async def cancel(client: httpx.AsyncClient, base: str, ns: str, agent: str, task_id: str) -> None:
    try:
        await rpc(client, base, ns, agent, "CancelTask", {"id": task_id}, 15)
    except Exception:  # best effort
        pass
