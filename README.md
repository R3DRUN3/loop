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

## Worker outbound access (DNS + HTTP/HTTPS)

Substrate egress is deny-by-default, which is why a worker with no policy reports NXDOMAIN for *every* name
(including control hosts). Grant the worker — and only the worker, not the planner — the hosts it may reach via
`.env` `EGRESS_ORIGINS`: space-separated `scheme://host[:port]`, where a wildcard may replace exactly one leftmost
DNS label (e.g. `https://*.example.com`). `scripts/30-deploy.sh` turns that list into an `EgressPolicy`
(`loop-egress`) that the worker `Agent` references through `egressPolicyRefs`.

Two limits worth knowing:
- **HTTP(S) only.** The egress path is agentgateway, so raw-TCP tooling (nmap port scans, `nc` to arbitrary ports)
  will not traverse it — only HTTP/HTTPS to allowed origins.
- **Stock toolset.** The worker uses kagent's default ADK harness image (Alpine): `wget`, `nslookup`, `nc`, `whois`.

### Adding richer tools (curl / python, future)

To give the worker `curl`/`python3`/etc. you build on the ADK image (`apk add …`) and point a worker-only `Harness`
at it. The catch, learned the hard way: **the Agent Substrate pulls harness images with go-containerregistry over
HTTPS from the registry in the ref** — it ignores `k3d image import` and node containerd, and there is no
insecure-registry option. So the image must live in a **TLS registry the atelet trusts** (a public `ghcr.io` /
Docker Hub repo works out of the box, referenced by digest). A local/HTTP registry fails with
`http: server gave HTTP response to HTTPS client`. Not wired into the default deploy.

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
7. **Worker egress, on a live k3s v1.37 + kagent 1.0.1 cluster:** the `EgressPolicy` (incl. wildcard origin) and the
   worker `Agent` with `egressPolicyRefs` apply cleanly; the substrate reports the egress grants admitted and the
   worker reaches Ready. Actual DNS resolution / fetch through `loop-egress` at task time is best confirmed by running
   `scripts/run-task.sh` with a goal that resolves and fetches an allowed origin.
