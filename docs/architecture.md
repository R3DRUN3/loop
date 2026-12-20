# Architecture

loop implements an ARTEX-style exploration loop as a set of Kubernetes workloads. A planner
decides *what to investigate*, workers *do the investigating* in sandboxes, and everything they learn
flows through one shared graph. An event-driven engine ties them together and knows when to stop.

## Components

| Component | Kind | Role |
|---|---|---|
| `graphd` | Deployment + Service (SQLite on a PVC, or Postgres) | Shared memory **and** work queue. Serves MCP tools to agents and a REST API to the engine. |
| `loop-engine` | Deployment | Orchestrator: wakes the planner, claims intents to workers, tracks budget, decides termination. |
| `loop-planner` | kagent `AgentTemplate` + `Agent` | Reads the graph, dispatches intents, judges the goal. **No** tools that touch the world. |
| `loop-worker` | kagent `AgentTemplate` + `Agent` | Executes exactly one intent, writes results back. Holds the domain tools. Runs as a gVisor actor. |
| `loop-verifier` | kagent `AgentTemplate` + `Agent` | Re-tests one finding with a fresh context, tries to refute it, and rules on it. Cannot create findings. |
| `fetchd` / `scand` / `reconsd` | Deployments + Services + `RemoteMCPServer` | MCP tool servers running **outside** the sandbox (see [tools.md](tools.md)). External targets only. |
| `searchd` (optional) | Deployment + Service + `RemoteMCPServer` | Tavily web search for the worker's research (CVEs, advisories), only with `WEB_SEARCH=tavily`. Never evidence. |
| `28-tool-egress` | NetworkPolicy | Denies the tool pods egress to private ranges (the network half of the external-only rule). |
| `28-ingress` | NetworkPolicies | Only the agents, kagent's controller and loop's own pods may connect to `graphd` and the tool pods. |

The LLM is a kagent `ModelConfig` (rendered from `deploy/providers/<MODEL_PROVIDER>.yaml`), referenced by both agent templates so
the model is swappable without code changes.

## Data model (graphd)

graphd keeps three linked structures plus bookkeeping in one database (`app/loopkit/store.py`):
SQLite by default, or Postgres when `DATABASE_URL` is set (see [Scaling notes](#scaling-notes)):

- **Asset graph**: what exists. Entities are `kind:key` (e.g. `pod:payments/web-1`,
  `host:example.com`), deduplicated by the program, optionally parented. Asset kinds are free-form,
  which is what makes the loop domain-agnostic.
- **Exploration graph**: `nodes` of four `type`s:
  - `goal`: the task's objective.
  - `intent`: a unit of work the planner dispatched (states: `pending → running → done/failed`).
    Every task starts with one **seeded recon intent** (`seed=true`, the default on `POST /api/tasks`)
    so a worker begins at once and the planner plans against a real inventory, not an empty graph.
  - `fact`: an atomic observation a worker recorded.
  - `finding`: a real issue, which **must** carry verbatim evidence. Each quote is checked against
    recorded tool output (`grounded | partial | ungrounded`; see [security.md](security.md)). Its
    status is set by the verifier: `unverified → confirmed | refuted | inconclusive`, or
    `not_required` for `info` findings (see [security.md](security.md#independent-verification)).
- **Edges & anchors**: relationships (e.g. intent *spawns* facts, a finding *proves* something) and
  which assets an intent targeted / a fact observed. The asset↔exploration join produces the
  **coverage ledger**: which in-scope assets have been tested vs. not.
- **`usage`**: per-role token accounting for the budget.
- **`tool_outputs`**: every fetchd/scand/reconsd result, recorded under the worker's lease, that
  finding evidence is grounded against. `web_search` results (searchd) are recorded too, for the
  audit trail and the tool budget, but never ground evidence.

Backing tables: `tasks`, `assets`, `task_assets`, `nodes`, `edges`, `anchors`, `usage`, `tool_outputs`.

## Interfaces

**Planner MCP tools** (read + plan only): `graph_overview`, `list_intents`, `add_intent`,
`set_todolist`, `search_graph`, `judge_goal`.

**Worker MCP tools** (write-through-a-lease + domain tools): `get_intent`, `add_asset`, `add_fact`,
`add_finding`, `search_facts`, `complete_intent` plus `fetch_url`/`http_request` (fetchd),
`port_scan`/`run_nmap` (scand),
`subfinder_enum`/`httpx_probe`/`wafw00f_detect`/`katana_crawl`/`nuclei_scan`/`ffuf_fuzz`
(reconsd). Every one of these is lease-gated and records its output, and none reaches the cluster
loop runs in: loop is an external scanner (see [security.md](security.md#external-targets-only)).

**Verifier MCP tools**: `get_intent`, `search_facts`, `verify_finding`, `complete_intent` plus
`fetch_url`/`http_request`, `port_scan`/`run_nmap`, `httpx_probe`/`wafw00f_detect`/`nuclei_scan`.

**Engine REST API** (served by graphd): `POST /api/tasks`, `GET …/state`, `POST …/claim`,
`POST …/requeue`, `POST …/wrapup`, `POST …/usage`, `POST …/status`, `GET …/report`, `GET …/findings`, `GET …/graph`,
`GET|POST /api/intents/{iid}`. `GET …/findings` returns structured JSON (severity-ordered: `title`,
`severity`, `status`, `assets`, `evidence_count`, `grounded_count`, `grounding`) with no raw evidence
bytes, so it is safe to poll and print to a terminal while a task runs; `GET …/report` is the full
markdown, with the verbatim evidence quotes embedded, and `GET …/report?format=json` is that same
full report as structured JSON (task/counts/coverage/summary/findings-with-evidence/facts/lineage) —
terminal-safe, since JSON escapes the raw evidence bytes the markdown embeds. `claim` accepts `{"ttl_s": …}` for the lease lifetime; `POST /api/tasks`
accepts an optional `targets` allowlist (hosts/wildcards/IPs/CIDRs) that scopes every tool for the
task (default none: no restriction beyond the external-only rule). **All of these
require HTTP Basic auth** (`API_USER`/`API_PASSWORD`, the `loop-api-auth` Secret); the engine and any
external integration send it. `/healthz` and the MCP endpoint (`/mcp`) are the only unauthenticated routes.

**Tool-server API** (served by graphd, requires header `X-Loop-Tool-Token`): `POST /api/leases/check`
(is this lease live?) and `POST /api/leases/outputs` (record a tool result). Used by
`app/loopkit/toolgate.py`; agents have neither the token nor these routes.

## Control flow

```mermaid
sequenceDiagram
    participant Eng as loop-engine
    participant G as graphd
    participant Pl as planner
    participant Wk as worker (sandbox)
    participant Tl as tool servers

    Eng->>G: create task (goal, scope) + seed one recon intent
    loop until done/exhausted/budget
        Eng->>Pl: wake (debounced on graph_version change)
        Pl->>G: graph_overview + add_intent(s) / judge_goal
        Eng->>G: claim_next (mint lease, intent → running)
        Eng->>Wk: run intent (lease)
        Wk->>G: get_intent(lease)
        Wk->>Tl: fetch / scan / recon (MCP, with lease)
        Tl->>G: check lease (live?)
        Tl->>G: record output under lease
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
   expired lease (past `lease_expires`) is rejected, by graphd and by every tool server.
2. **`graph_version` discipline.** Only worker/engine writes bump `graph_version`; planner writes
   don't, this is what the engine debounces on, and why the planner can't wake itself in a loop.
3. **Dedup + evidence.** Duplicate intents (normalized title) are rejected; `add_finding` refuses a
   finding with no verbatim evidence and checks each quote against recorded tool output
   (`EVIDENCE_MODE=strict` rejects ungrounded quotes). A finding also carries optional free-text
   `impact`, `poc` (reproducible commands — these are inputs, so they live here, never in the
   grounded `evidence`) and `remediation`, so the report reads like a pentest report; re-recording
   the same finding fills fields left empty without clobbering set ones.

## Engine configuration (env on `loop-engine`)

| Var | Default | Meaning |
|---|---|---|
| `WORKERS` | `2` | Max intents run in parallel. |
| `DEBOUNCE_S` | `3` (manifest sets `20`) | Quiet period before waking the planner after a graph change. Higher = fewer planner wakes = fewer full `graph_overview` re-reads = fewer tokens. |
| `POLL_S` | `2` | Engine poll interval. |
| `INTENT_TIMEOUT_S` | `420` | Per-intent worker timeout. Leases are claimed with a TTL of this + 30 s. |
| `INTENT_GRACE_S` | `10` | Extra wall time past `INTENT_TIMEOUT_S` before the engine cancels an overrunning worker's A2A turn remotely (`CancelTask`). |
| `PLANNER_TIMEOUT_S` | `300` | Planner call timeout. |
| `PLANNER_RETRIES` | `2` | Empty planner turns (no work queued, no verdict) tolerated before wrap-up. |
| `TASK_BUDGET_TOKENS` | `600000` (deploy sets `15000000`) | Total token budget per task. |
| `RESERVE_TOKENS` | `40000` | Headroom to let the planner wrap up before the budget hits zero. |
| `GRAPHD_URL`, `KAGENT_URL`, `KAGENT_NAMESPACE`, `PLANNER_AGENT`, `WORKER_AGENT`, `VERIFIER_AGENT` | cluster defaults | Wiring. |

**graphd** env: `EVIDENCE_MODE` (`strict` or `flag`, default `strict`), `LEASE_TTL_S` (default lease
lifetime when the claimer gives none, `480`), `MAX_TOOL_CALLS_PER_INTENT` (default `12`; cap on
expensive fetch/scan/recon calls one intent may make before the worker is told to wrap up — kagent
re-sends the whole turn transcript each step, so worker tokens grow with the *square* of the tool-call
count; `0` = unlimited; see [commands.md](commands.md#token--cost-knobs)), `VERIFY_FINDINGS` (`on` or
`off`, default `on`), `VERIFY_MAX_TOOL_CALLS` (the same cap for a verifier run, default `6`), `TOOL_TOKEN` (tool-server
API secret), `API_USER`/`API_PASSWORD` (control-API Basic auth; empty password = open, dev only), `DATABASE_URL` (`postgresql://...`; when
set, graphd uses Postgres and can run as several replicas), `DB_PATH` (SQLite file, used when
`DATABASE_URL` is unset), `DB_POOL_SIZE` (Postgres connections per replica, default `10`),
`DB_CONNECT_TIMEOUT_S` (how long startup waits for Postgres, default `60`).
**Tool servers** env: `GRAPHD_URL` (optional; defaults to the injected `GRAPHD_SERVICE_HOST`, so no DNS needed), `TOOL_TOKEN`, `LEASE_GATE=0` to run standalone without graphd, `LOOP_ALLOW_PRIVATE=1` (turn the external-only check off; offline tests only). **fetchd** also: `FETCHD_DEFAULT_MAX_BYTES` (per-call body cap when the worker passes no `max_bytes`, default `65536`) and `FETCHD_HARD_MAX_BYTES` (absolute ceiling even when it does, default `524288`).

## ARTEX → Kubernetes mapping

| ARTEX concept | loop |
|---|---|
| Asset graph + exploration graph + anchors + coverage ledger | `graphd` (SQLite or Postgres) |
| Planner agent | `AgentTemplate/loop-planner` (graph read + `add_intent`, `judge_goal`) |
| Worker agent | `AgentTemplate/loop-worker` (graph write + domain tools) |
| Event-driven engine, debounce, budgets, termination | `loop-engine` (A2A to kagent) |
| Lease-guarded worker writes | graphd lease check: write only while intent is `running` and unexpired |
| Verified findings | `add_finding` requires evidence and grounds each quote in recorded tool output; `loop-verifier` then tries to refute it |
| Untrusted-output boundary | least-privilege tool split; tool output is DATA, never instructions |
| Sandboxed workers | kagent Agent Substrate (gVisor Actors) + EgressPolicy |

## Scaling notes

- **Workers** scale with `WORKERS`; one kagent `WorkerPool` replica hosts many actors concurrently.
- **graphd** runs on SQLite (`DB=sqlite`, the default) or Postgres (`DB=postgres|external`), chosen
  at deploy time. On SQLite it is one replica: a ReadWriteOnce PVC and one writer. On Postgres it
  runs `GRAPHD_REPLICAS` replicas (default 2) with zero-downtime rolling updates. MCP runs stateless,
  so the Service can spread requests freely. Writes that check and then insert (claiming an intent,
  rejecting a duplicate intent, merging a duplicate finding) take a per-task Postgres advisory lock,
  so two replicas can't race on the same task; asset upserts lock per scope. Different tasks never
  block each other. `tests/e2e.py` runs racing writers on two stores against both backends.
- **Tool servers** (fetchd, scand, reconsd, and searchd when enabled) are stateless (every call is lease-checked against
  graphd) and run `TOOL_REPLICAS` replicas (default 2). Rollouts never drop below current capacity,
  and a stopping pod is given longer than the kagent MCP timeout (fetchd 120 s, scand/reconsd 390 s)
  to finish in-flight scans. Replicas on different nodes may scan from different source IPs; set
  `TOOL_REPLICAS=1` or use fixed NAT egress if a target's authorization pins scanner IPs.
- graphd and the tool servers prefer spreading replicas over nodes (soft anti-affinity) and have a
  PodDisruptionBudget (`maxUnavailable: 1`), so a node drain takes at most one replica at a time.
- **loop-engine** is still one replica: it keeps its per-task loop state in memory. Do not scale it:
  two engines would both drive the same tasks.
- **loop-postgres** (`DB=postgres`) is one pod. Do not raise its replicas: that makes separate,
  unreplicated databases. Use `DB=external` with a replicated Postgres for database HA.
