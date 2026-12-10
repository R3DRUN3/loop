# loopkit: an ARTEX-style loop for any AI automation, on kagent 1.0 + k3d

## Mapping ARTEX to Kubernetes

| ARTEX concept | here |
|---|---|
| Asset graph + exploration graph + anchors + coverage ledger | `graphd` (SQLite) |
| Planner agent | kagent `AgentTemplate/loop-planner` (tools: graph read + `add_intent`, `judge_goal`) |
| Worker agent | kagent `AgentTemplate/loop-worker` (tools: graph write + **your domain tools**) |
| Event-driven engine, debounce, budgets, termination | `loop-engine` Deployment (talks A2A to kagent) |
| Lease-guarded worker writes | `graphd` lease check: writes only while the intent is `running` |
| Verified findings | `add_finding` rejects findings without verbatim evidence |
| Untrusted-output boundary | prompts + least-privilege tool split (planner cannot touch the world) |
| Sandboxed workers | kagent 1.0 Agent Substrate (gVisor Actors) + EgressPolicy |

## Run the offline test (no cluster, no LLM)

    python3 -m venv .venv && . .venv/bin/activate && pip install -r app/requirements.txt pyyaml
    python tests/e2e.py        # must print ALL PASS

## Deploy

    cp .env.example .env       # fill FOUNDRY_* ; export FOUNDRY_API_KEY in your shell
    scripts/00-cluster.sh      # k3d on k3s >= 1.37 (REQUIRED, see below)
    scripts/10-kagent.sh
    scripts/20-model.sh
    scripts/30-deploy.sh
    scripts/run-task.sh "Find reliability and hygiene problems in namespace loopkit-demo"

Expected on the demo target: `web` missing limits/probes, `crasher` crash-looping (db.internal:5432), `api` clean.

## Reuse for another domain

Only the worker changes: edit `deploy/30-agents.yaml` -> `loop-worker` (`systemPrompt` + the second `tools:` entry),
e.g. a `RemoteMCPServer` for Jira, a repo, a data warehouse. Planner, graphd and engine stay identical.
Asset kinds are free-form (`kind:key`).

## Caveats (read these)

1. **kagent 1.0 needs Kubernetes >= 1.37.** Your k3s v1.35.5 is too old; `00-cluster.sh` recreates the cluster. The default
   `K3S_IMAGE` tag is my best reading of search results: verify it exists on Docker Hub, adjust if not.
2. **Not verified by me:** that Agent Substrate's gVisor workers run inside k3d nodes (nested containers). If agents stay
   Pending, that is the first suspect; a real VM-based cluster is the fallback.
3. **Not verified:** tool calling on your exact Foundry DeepSeek deployment, and exact kagent 1.0 CRD field names against
   your installed CRDs. Run `kubectl explain agenttemplate.spec` and `kubectl apply --dry-run=server -f deploy/` first.
4. kagent's default A2A auth is `insecure`: keep port 8083 cluster-internal.
5. graphd is a single replica on SQLite. Swap `store.py` for Postgres to scale.
6. What was actually tested: `tests/e2e.py` (graphd + a fake A2A controller + the real engine: happy path, stall, budget,
   forged lease, duplicate intents, evidence requirement). Nothing was run against a real cluster, kagent or Foundry.
