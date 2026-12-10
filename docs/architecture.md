# Architecture

loopkit implements an ARTEX-style exploration loop as a set of Kubernetes workloads. A planner
decides *what to investigate*, workers *do the investigating* in sandboxes, and everything they learn
flows through one shared graph. An event-driven engine ties them together and knows when to stop.

## Components

| Component | Kind | Role |
|---|---|---|
| `graphd` | Deployment + Service (SQLite on a PVC) | Shared memory **and** work queue. Serves MCP tools to agents and a REST API to the engine. |
| `loop-engine` | Deployment | Orchestrator: wakes the planner, claims intents to workers, tracks budget, decides termination. |
| `loop-planner` | kagent `AgentTemplate` + `Agent` | Reads the graph, dispatches intents, judges the goal. **No** tools that touch the world. |
| `loop-worker` | kagent `AgentTemplate` + `Agent` | Executes exactly one intent, writes results back. Holds the domain tools. Runs as a gVisor actor. |
| `fetchd` / `scand` / `reconsd` | Deployments + Services + `RemoteMCPServer` | MCP tool servers running **outside** the sandbox (see [tools.md](tools.md)). |
| `50-demo-target` | Deployment set | A namespace with deliberate problems to exercise the loop. |

The LLM is a kagent `ModelConfig` (`deploy/10-model.yaml`), referenced by both agent templates — so
the model is swappable without code changes.

## Data model (graphd)

graphd keeps three linked structures plus bookkeeping, all in SQLite (`app/loopkit/store.py`):

- **Asset graph** — what exists. Entities are `kind:key` (e.g. `pod:payments/web-1`,
  `host:example.com`), deduplicated by the program, optionally parented. Asset kinds are free-form,
  which is what makes the loop domain-agnostic.
- **Exploration graph** — `nodes` of four `type`s:
  - `goal` — the task's objective.
  - `intent` — a unit of work the planner dispatched (states: `pending → running → done/failed`).
  - `fact` — an atomic observation a worker recorded.
  - `finding` — a real issue, which **must** carry verbatim evidence.
- **Edges & anchors** — relationships (e.g. intent *spawns* facts, a finding *proves* something) and
  which assets an intent targeted / a fact observed. The asset↔exploration join produces the
  **coverage ledger**: which in-scope assets have been tested vs. not.
- **`usage`** — per-role token accounting for the budget.

Backing tables: `tasks`, `assets`, `task_assets`, `nodes`, `edges`, `anchors`, `usage`.

## Interfaces

**Planner MCP tools** (read + plan only): `graph_overview`, `list_intents`, `add_intent`,
`set_todolist`, `search_graph`, `judge_goal`.

**Worker MCP tools** (write-through-a-lease + domain tools): `get_intent`, `add_asset`, `add_fact`,
`add_finding`, `search_facts`, `complete_intent` — plus `fetch_url`/`http_request` (fetchd),
`port_scan`/`run_nmap` (scand), `subfinder_enum`/`httpx_probe`/`katana_crawl`/`nuclei_scan`
(reconsd), and read-only Kubernetes tools (`k8s_get_resources`, `k8s_get_pod_logs`).

**Engine REST API** (served by graphd): `POST /api/tasks`, `GET …/state`, `POST …/claim`,
`POST …/requeue`, `POST …/usage`, `POST …/status`, `GET …/report`, `GET …/graph`,
`GET|POST /api/intents/{iid}`.

## Control flow

```mermaid
sequenceDiagram
    participant Eng as loop-engine
    participant G as graphd
    participant Pl as planner
    participant Wk as worker (sandbox)
    participant Tl as tool servers

    Eng->>G: create task (goal, scope)
    loop until done/exhausted/budget
        Eng->>Pl: wake (debounced on graph_version change)
        Pl->>G: graph_overview + add_intent(s) / judge_goal
        Eng->>G: claim_next (mint lease, intent → running)
        Eng->>Wk: run intent (lease)
        Wk->>G: get_intent(lease)
        Wk->>Tl: fetch / scan / recon (MCP)
        Tl-->>Wk: output as DATA
        Wk->>G: add_asset / add_fact / add_finding (evidence)
        Wk->>G: complete_intent(lease)
        Wk-->>Eng: done/failed
        Eng->>G: record usage (tokens)
    end
    Eng->>G: final report (coverage ledger + findings)
```

Three invariants are enforced in graphd, not in prompts:

1. **Leases.** A worker can write only while its intent is `running`; the lease is minted at
   `claim_next` in a single transaction, so no two parallel workers win the same intent. A forged or
   expired lease is rejected.
2. **`graph_version` discipline.** Only worker/engine writes bump `graph_version`; planner writes
   don't — this is what the engine debounces on, and why the planner can't wake itself in a loop.
3. **Dedup + evidence.** Duplicate intents (normalized title) are rejected; `add_finding` refuses a
   finding with no verbatim evidence.

## Engine configuration (env on `loop-engine`)

| Var | Default | Meaning |
|---|---|---|
| `WORKERS` | `2` (manifest sets `4`) | Max intents run in parallel. |
| `DEBOUNCE_S` | `3` | Quiet period before waking the planner after a graph change. |
| `POLL_S` | `2` | Engine poll interval. |
| `INTENT_TIMEOUT_S` | `420` | Per-intent worker timeout. |
| `PLANNER_TIMEOUT_S` | `300` | Planner call timeout. |
| `TASK_BUDGET_TOKENS` | `600000` | Total token budget per task. |
| `RESERVE_TOKENS` | `40000` | Headroom to let the planner wrap up before the budget hits zero. |
| `GRAPHD_URL`, `KAGENT_URL`, `KAGENT_NAMESPACE`, `PLANNER_AGENT`, `WORKER_AGENT` | cluster defaults | Wiring. |

## ARTEX → Kubernetes mapping

| ARTEX concept | loopkit |
|---|---|
| Asset graph + exploration graph + anchors + coverage ledger | `graphd` (SQLite) |
| Planner agent | `AgentTemplate/loop-planner` (graph read + `add_intent`, `judge_goal`) |
| Worker agent | `AgentTemplate/loop-worker` (graph write + domain tools) |
| Event-driven engine, debounce, budgets, termination | `loop-engine` (A2A to kagent) |
| Lease-guarded worker writes | graphd lease check: write only while intent is `running` |
| Verified findings | `add_finding` rejects findings without verbatim evidence |
| Untrusted-output boundary | least-privilege tool split; tool output is DATA, never instructions |
| Sandboxed workers | kagent Agent Substrate (gVisor Actors) + EgressPolicy |

## Scaling notes

- **Workers** scale with `WORKERS`; one kagent `WorkerPool` replica hosts many actors concurrently.
- **graphd** is a single replica on SQLite (one writer). Swap `store.py` for Postgres to scale out.
