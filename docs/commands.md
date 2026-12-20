# Useful commands

A field guide for **testing and monitoring** a running loop deployment: is the cluster healthy, are
the agents and tool servers up, is a task making progress, and where to look when something breaks.

Everything lives in the `kagent` namespace (the Agent Substrate lives in `ate-system`). Set a shorter
alias if you like:

```bash
alias kk='kubectl -n kagent'
```

All commands below are **read-only / observational** unless a section says otherwise.

---

## 0. One-shot health check

Paste this to get a top-to-bottom picture in one go: nodes, substrate, loop pods, agents, tools.

```bash
kubectl get nodes -o wide
kubectl get pods -n ate-system          # Agent Substrate (gVisor): all should be Running/Completed
kubectl -n kagent get pods              # graphd, fetchd, scand, reconsd, loop-engine, kagent-*
kubectl -n kagent get agents.api.kagent.dev            # loop-planner / loop-worker / loop-verifier should be READY=True
kubectl -n kagent get remotemcpservers.api.kagent.dev  # every tool server ACCEPTED=True
kubectl -n kagent get modelconfig                       # loop-model present
```

Green means: both nodes `Ready`, no `CrashLoopBackOff`, agents `READY=True`, MCP servers
`ACCEPTED=True`.

### Offline tool-binding check

kagent does **not** validate MCP tool names at bind time, so a template can reference a tool the
server doesn't serve and fail only at runtime. This compares what `graphd` serves against what the
agent templates bind (runs the e2e harness offline):

```bash
scripts/check-tools.sh      # prints a single PASS/FAIL line
```

---

## 1. Cluster & Agent Substrate

```bash
# k3s version must be >= 1.37 for kagent 1.0 (PodCertificateRequest / ClusterTrustBundle GA)
kubectl version -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["serverVersion"]["gitVersion"])'

# The substrate requires /var/lib/ate to be tmpfs (overlay can't mknod whiteouts -> GoldenActorCrashed).
# Verify it on every node:
for n in $(docker ps --format '{{.Names}}' | grep -E '^k3d-loopkit-(server|agent)-[0-9]+$'); do
  docker exec "$n" sh -c 'grep -q " /var/lib/ate tmpfs " /proc/mounts' \
    && echo "$n: tmpfs OK" || echo "$n: NOT tmpfs (substrate will break)"
done

# Substrate health. atelet / ate-api-server / atenet-* should be Running.
kubectl -n ate-system get pods
kubectl -n ate-system get pods -o wide --sort-by=.metadata.creationTimestamp
```

> A handful of restarts on `ate-*` pods right after cluster start/restart is normal (they wait for
> the substrate to rebuild its golden actors on the fresh tmpfs). Persistent `Ready=False` with
> reason `GoldenActorCrashed` means the tmpfs fix above is not in effect.

---

## 2. loop components

```bash
# All loop deployments and their rollout status
kubectl -n kagent get deploy graphd fetchd scand reconsd loop-engine
kubectl -n kagent rollout status deploy/loop-engine --timeout=5s   # swap the name per component

# Pods with restart counts and node placement
kubectl -n kagent get pods -o wide -l 'app in (loop-engine,graphd,fetchd,scand,reconsd)'

# Live engine log: the orchestrator heartbeat (polls graphd for running tasks, claims intents,
# wakes the planner, tracks the budget). This is the single most useful stream to watch.
kubectl -n kagent logs -f deploy/loop-engine

# Component logs
kubectl -n kagent logs -f deploy/graphd      # shared graph / control API / work queue
kubectl -n kagent logs -f deploy/fetchd      # web fetch MCP tool
kubectl -n kagent logs -f deploy/scand       # nmap MCP tool
kubectl -n kagent logs -f deploy/reconsd     # ProjectDiscovery recon MCP tool

# Last restart's logs (why did it crash?)
kubectl -n kagent logs deploy/graphd --previous

# Why is a pod not Running? events + status
kubectl -n kagent describe pod -l app=loop-engine | sed -n '/Events:/,$p'
```

### Health endpoints

Every server exposes `GET /healthz` (open, no auth). Quick probe without a port-forward:

```bash
for d in graphd fetchd scand reconsd; do
  echo -n "$d: "; kubectl -n kagent exec deploy/loop-engine -- \
    python3 -c "import urllib.request;print(urllib.request.urlopen('http://$d.kagent.svc.cluster.local:8080/healthz').read().decode())" 2>/dev/null || echo FAIL
done
```

---

## 3. Agents (planner / worker)

```bash
# Readiness (True = kagent accepted the template and the actor is live)
kubectl -n kagent get agents.api.kagent.dev
kubectl -n kagent get agenttemplates.api.kagent.dev

# Full status / conditions when an agent is not Ready
kubectl -n kagent describe agent.api.kagent.dev/loop-worker
kubectl -n kagent describe agent.api.kagent.dev/loop-planner

# Worker concurrency: how many intents run in parallel (one kagent actor each)
kubectl -n kagent get deploy loop-engine -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="WORKERS")].value}{"\n"}'
```

The planner and worker run as **gVisor-sandboxed actors** in the substrate; their per-run pods are
created on demand by kagent. To see actor activity, watch the substrate and the engine log together.

---

## 4. Tool servers (MCP)

```bash
# Bind status: ACCEPTED=True means kagent connected to the MCP endpoint
kubectl -n kagent get remotemcpservers.api.kagent.dev

# The services the agents dial
kubectl -n kagent get svc graphd fetchd scand reconsd
```

`fetchd` (web fetch), `scand` (nmap) and `reconsd` (ProjectDiscovery) run **outside** the sandbox so
workers can reach any public host while staying contained. `graphd` also exposes MCP (the shared
graph) plus the control API and the lease/output endpoints.

---

## 5. Networking & egress (the external-only guarantee)

loop's safety rule: tools reach **external** targets only, never private/in-cluster/cloud-metadata
addresses. Two layers enforce it: `netguard` (in-code) and a Kubernetes `NetworkPolicy`, plus an
optional substrate `EgressPolicy` for the worker's own shell.

```bash
# The NetworkPolicy that keeps tool pods off private ranges (from deploy/28-tool-egress.yaml)
kubectl -n kagent get networkpolicy
kubectl -n kagent describe networkpolicy          # inspect the egress CIDR exclusions

# Worker shell egress allow-list (generated from $EGRESS_ORIGINS; absent = no DNS/egress for the shell)
kubectl -n kagent get egresspolicies.api.kagent.dev
kubectl -n kagent describe egresspolicy loop-egress 2>/dev/null || echo "no loop-egress (worker shell has no direct egress)"

# Prove the guard: a private target must be refused. Run a fetch against a private IP and expect a
# netguard rejection in fetchd's log (read-only; it will not reach anything):
kubectl -n kagent logs deploy/fetchd | grep -i -E 'netguard|refus|private|blocked' | tail
```

---

## 6. Secrets & configuration

Three secrets drive the deployment. **Do not print these in shared terminals / logs.**

```bash
# Control-API HTTP Basic auth (used by run-task.sh/findings.sh/attach.sh and any integration)
kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' | base64 -d; echo
kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' | base64 -d; echo

# Presence check (exists? keys?) without revealing values
kubectl -n kagent get secret loop-api-auth loop-tool-token loop-model-api-key -o name
```

- `loop-api-auth`: control API auth. Empty password ⇒ the API is open (dev only).
- `loop-tool-token`: shared secret between `graphd` and the tool servers (lease checks + output
  recording). Agents never see it.
- `loop-model-api-key`: the model provider key (consumed by the `loop-model` ModelConfig; see `.env` `MODEL_PROVIDER`).

Current engine tunables (from the live deployment):

```bash
kubectl -n kagent get deploy loop-engine -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}={.value}{"\n"}{end}'
```

Key knobs (set in `.env`, applied by `scripts/30-deploy.sh`):

| Env | Meaning | Default |
|-----|---------|---------|
| `WORKERS` | max intents in parallel | `2` |
| `TASK_BUDGET_TOKENS` | per-task hard token ceiling | `15000000` (15M) |
| `DEBOUNCE_S` | quiet window before waking the planner | `20` |
| `INTENT_TIMEOUT_S` / `PLANNER_TIMEOUT_S` | per-intent / planner wake timeouts | `420` / `300` |
| `INTENT_GRACE_S` | grace past `INTENT_TIMEOUT_S` before an overrunning worker turn is cancelled remotely | `10` |

### Token / cost knobs

Workers dominate token spend: kagent re-sends the whole turn transcript on every reasoning step, so
a worker's cost grows ~ with the **square** of how many tool calls one intent makes, and large tool
outputs are paid again on each step. These bound both (lower = cheaper; too low splits deep work
across more follow-up intents). All are env, no code change; `.env` → `scripts/30-deploy.sh`, or live
with `kubectl -n kagent set env deploy/<graphd|fetchd|loop-engine> VAR=value`.

| Env | Pod | Meaning | Default |
|-----|-----|---------|---------|
| `MAX_TOOL_CALLS_PER_INTENT` | graphd | cap on expensive (fetch/scan/recon) calls per intent before the worker wraps up; `0` = unlimited. Soft cap (may overshoot 1–2 under concurrency). | `12` |
| `VERIFY_FINDINGS` | graphd | `on`/`off`: re-test every finding above `info` with `loop-verifier` (about one extra agent run per finding) | `on` |
| `VERIFY_MAX_TOOL_CALLS` | graphd | the same cap for a verifier run; `0` = unlimited | `6` |
| `FETCHD_DEFAULT_MAX_BYTES` | fetchd | per-call body cap when the worker passes no `max_bytes` | `65536` (64 KB) |
| `FETCHD_HARD_MAX_BYTES` | fetchd | absolute body ceiling, applied even when the worker raises `max_bytes` | `524288` (512 KB) |
| `DEBOUNCE_S` | loop-engine | higher coalesces worker writes into fewer planner wakes (each wake re-reads the whole graph) | `20` |

To see the planner-vs-worker split for a task (workers are typically ~95%):

```bash
kubectl -n kagent exec deploy/graphd -- python3 -c "
import os; from loopkit.store import Store
s = Store(os.environ.get('DATABASE_URL') or os.environ['DB_PATH'])  # SQLite or Postgres, as deployed
with s.conn() as d:
    for r in d.execute('SELECT role, COUNT(*) n, SUM(tokens) t FROM usage GROUP BY role'): print(dict(r))
s.close()"
```

---

## 7. The control API: tasks, findings, reports

The API is served by `graphd` on port `8080`. Port-forward once, then curl it. (The helper scripts
each run their own port-forward on a different port -> `run-task.sh`→18080, `findings.sh`→18081,
`attach.sh`→18082, `stop-task.sh`→18083, so you can run them alongside this one.)

```bash
# Terminal A: open a port-forward
kubectl -n kagent port-forward svc/graphd 18090:8080

# Terminal B: capture the basic-auth creds once
AU=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' | base64 -d)
AP=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' | base64 -d)
B="localhost:18090"

# List all tasks (append ?status=running to filter)
curl -s -u "$AU:$AP" "$B/api/tasks" | python3 -m json.tool
curl -s -u "$AU:$AP" "$B/api/tasks?status=running" | python3 -m json.tool

# One task: live state (status, verdict, tokens_used, counts)
TID=task_xxxxxxxxxx
curl -s -u "$AU:$AP" "$B/api/tasks/$TID/state" | python3 -m json.tool

# Structured findings (terminal-safe, no raw evidence bytes), severity-ordered
curl -s -u "$AU:$AP" "$B/api/tasks/$TID/findings" | python3 -m json.tool

# The exploration graph (assets / intents / facts / findings + coverage ledger)
curl -s -u "$AU:$AP" "$B/api/tasks/$TID/graph" | python3 -m json.tool

# The report: JSON form is terminal-safe; the markdown form embeds raw evidence -> save to a file
curl -s -u "$AU:$AP" "$B/api/tasks/$TID/report?format=json" | python3 -m json.tool
curl -s -u "$AU:$AP" "$B/api/tasks/$TID/report" -o report-$TID.md
```

Endpoint reference (all under `/api`, Basic-auth except `/healthz` and `/mcp`):

| Method · path | Use |
|---------------|-----|
| `GET /healthz` | liveness (open) |
| `GET/POST /api/tasks` | list tasks / create a task |
| `GET /api/tasks/{tid}/state` | status, verdict, tokens, counts |
| `GET /api/tasks/{tid}/findings` | structured findings (no evidence bytes) |
| `GET /api/tasks/{tid}/graph` | full exploration graph + coverage |
| `GET /api/tasks/{tid}/report[?format=json]` | final report (markdown / JSON) |

---

## 8. Watching a running task

Prefer the shipped scripts, they handle the port-forward, auth and terminal-safe rendering:

```bash
scripts/findings.sh <TID>              # tail findings live; exits when the task reaches a terminal state
scripts/findings.sh --once <TID>       # snapshot the findings table once
scripts/findings.sh --interval 5 <TID> # poll faster
scripts/attach.sh  <TID>               # re-follow a task; save the full report on completion
scripts/stop-task.sh <TID> [TID ...]   # stop task(s): status -> stopped, open intents failed (leases die now)
scripts/stop-task.sh --all             # stop every running task
```

While a task runs, the engine log shows the loop turning. A quick progress poll without the scripts:

```bash
# tokens burned vs. the 15M ceiling, plus intent counts, refreshed every 10s
watch -n10 "curl -s -u \"\$AU:\$AP\" localhost:18090/api/tasks/$TID/state | python3 -m json.tool"
```

`status` transitions: `running` → `done` (verdict `proven`/… ) | `timeout` (budget/time exhausted) |
`failed` | `stopped` (by `stop-task.sh`). `verdict: continue` on a `timeout` means it stopped with work still open.

---

## 9. Troubleshooting quick reference

| Symptom | Where to look |
|---------|---------------|
| Agents stuck `READY=False`, `GoldenActorCrashed` | §1 tmpfs check; re-run `scripts/00-cluster.sh` |
| `kagent install` fails (Postgres race) | §2 logs; `scripts/10-kagent.sh` retries automatically |
| MCP server `ACCEPTED=False` | `kubectl -n kagent describe remotemcpserver <name>`; check the tool pod is Running (§4) |
| Task never leaves `running` / no findings | engine log (§2); `GET /state` token count (§8); worker agent Ready (§3) |
| Tool can't reach a public target | fetchd/scand/reconsd logs (§2); confirm `EgressPolicy` / NetworkPolicy (§5) |
| `401` from the control API | `loop-api-auth` secret (§6), user/password must match |
| `000` / connection refused on curl | the port-forward died, restart `kubectl port-forward` (§7) |
| A tool bound to a name the server doesn't serve | `scripts/check-tools.sh` (§0) |

---

See also: [architecture.md](architecture.md) · [deployment.md](deployment.md) ·
[security.md](security.md) · [tools.md](tools.md) ·
