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

## Reaching the web: `fetchd` (how a worker reaches ANY host)

Substrate egress is **deny-by-default and per-origin**, and the API server rejects a catch-all (`*`
and `https://*.com` are refused; a wildcard may replace only the leftmost label). Worse, "a destination
that redirects to another origin needs its own grant", so CNAME/edge-hosted apps (Heroku, CloudFront…)
can't be reached by granting their name. That wall applies to connections the **sandboxed actor opens
itself**. So loopkit does **not** rely on it for general web access.

Instead, the worker reaches the web through an MCP tool server, **`fetchd`** (`app/loopkit/fetchd.py`,
`deploy/25-fetchd.yaml`):

- `fetchd` is a **normal pod**, not a substrate actor, so its own egress is ordinary pod networking —
  it reaches **any public host**, CNAMEs and all.
- It's named in the worker's `AgentTemplate`, so the worker→fetchd call is **auto-allowed** (same as
  `graphd`); no `EgressPolicy` is involved.
- The worker calls `fetch_url(url)` / `http_request(method, url, …)`; fetchd fetches from outside the
  sandbox and returns the response as tool **DATA** — which is exactly loopkit's untrusted-output boundary.

So: arbitrary destinations, no egress grants, sandbox intact. Prefer these tools over the worker's own
shell for anything on the network.

Notes:
- **SSRF guard.** fetchd refuses private/loopback/link-local/metadata addresses (e.g. `169.254.169.254`)
  so the untrusted agent can't pivot into the cluster. Set `FETCHD_ALLOW_PRIVATE=1` to reach in-cluster hosts.
- **Cluster DNS quirk.** On k3d-over-Tailscale, pods can't reach the CoreDNS ClusterIP over UDP/53, so
  `fetchd` sets `dnsPolicy: None` with public resolvers (`1.1.1.1`, `1.0.0.1`). It only needs external names.
- **EgressPolicy still exists** (`loop-egress`, from `.env` `EGRESS_ORIGINS`) for cases where the worker's
  *own* shell must reach a stable host; it's not the path for general web access.
- **Browser rendering (future).** For JS-heavy SPAs, add a Playwright MCP pod the same way as fetchd.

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
7. **Worker web access, on a live k3s v1.37 + kagent 1.0.1 cluster:** `fetchd` deploys, the worker's
   `RemoteMCPServer` discovers its tools, and `fetch_url` returns HTTP 200 for both `example.com` and a
   CNAME host (`juice-shop.herokuapp.com`) that the per-origin `EgressPolicy` could never reach. The
   `EgressPolicy` path (admission, wildcard origin) also validates, but is not the route for general web.
