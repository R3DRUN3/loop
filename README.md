# loopkit: an ARTEX-style loop for any AI automation, on kagent 1.0 (any Kubernetes)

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

## Local development & testing (k3d, from scratch)

**Prerequisites:** `docker`, `k3d`, `kubectl`, the `kagent` CLI, and `envsubst` (gettext) on your
PATH. Then configure secrets:

    cp .env.example .env               # fill FOUNDRY_* and leave FLAVOR=k3d

**Bring up a clean cluster and deploy (safe to re-run; step 00 deletes and recreates):**

    scripts/00-cluster.sh              # delete+recreate k3d on k3s >= 1.37 (local only)
    scripts/10-kagent.sh               # install kagent + Agent Substrate (slow: image pulls)
    scripts/20-model.sh                # ModelConfig + API-key Secret  (needs $FOUNDRY_API_KEY)
    scripts/30-deploy.sh               # build images, load into k3d, deploy loopkit (= 30-deploy.sh k3d)

`00` and `10` are k3d-local bootstrap; `20`/`30` are the same on every flavor (see next section).
A full rebuild from zero is just those four in order. Verified end-to-end from scratch: the four
scripts bring up a clean cluster with both agents reaching `Ready` and the loop producing findings,
with no manual steps.

> **Why `00-cluster.sh` mounts tmpfs at `/var/lib/ate`.** The Agent Substrate composes each actor's
> rootfs there, which requires `mknod` (overlay *whiteout* device nodes). k3d node roots are overlayfs
> and overlay refuses `mknod`, so without this the golden actor build fails
> (`mknodat: operation not permitted`) and agents are stuck `Ready=False` / `GoldenActorCrashed`.
> `00-cluster.sh` backs `/var/lib/ate` with tmpfs (size `ATE_TMPFS_SIZE`, default 6g) on every node so
> the substrate can build actors. Any other local flavor on overlay-backed nodes (kind/minikube) needs
> the same non-overlay backing for `/var/lib/ate`.

**Test it:**

    # 1. offline unit/contract test — no cluster, no LLM:
    python3 -m venv .venv && . .venv/bin/activate && pip install -r app/requirements.txt pyyaml
    python tests/e2e.py                # must print ALL PASS

    # 2. smoke-test the out-of-sandbox tool pods (no LLM):
    kubectl -n kagent exec deploy/scand -- nmap --version      # nmap present
    kubectl -n kagent port-forward svc/fetchd 18090:8080 &     # then in another shell:
    curl -s localhost:18090/mcp -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"fetch_url","arguments":{"url":"https://example.com"}}}'

    # 3. full end-to-end through the loop (needs the model, i.e. step 20 done):
    scripts/run-task.sh "Retrieve missing security headers from example.com"

Expected on the demo target: `web` missing limits/probes, `crasher` crash-looping (db.internal:5432),
`api` clean.

**Iterating on code** (after editing `app/loopkit/*`): re-run `scripts/30-deploy.sh` — it rebuilds the
images, reloads them into k3d, and re-applies. kagent re-snapshots changed workloads automatically.

**Check health before blaming loopkit:** `kubectl -n kagent get agents` (should be `True`). If agents
stay not-ready, it's usually the Agent Substrate (see caveats), not loopkit's pods.

## Deploy on any Kubernetes flavor

Only **`scripts/00-cluster.sh` is k3d-specific** (local bootstrap). Everything loopkit ships is
flavor-neutral; `scripts/30-deploy.sh FLAVOR` adapts image delivery and per-flavor patches:

| FLAVOR | image delivery | notes |
|---|---|---|
| `k3d` (default) | `k3d image import` | + public-DNS patch for fetchd/scand (k3d-on-Tailscale CoreDNS quirk) |
| `kind` | `kind load docker-image` | normal cluster DNS |
| `minikube` | `minikube image load` | normal cluster DNS |
| `cloud` | `docker push $IMAGE_REGISTRY` | EKS / AKS / GKE / upstream; set `IMAGE_REGISTRY` in `.env` |
| `openshift` | `docker push $IMAGE_REGISTRY` | also installs SCCs so `scand` may use `NET_RAW`/`NET_ADMIN` |

On a cluster that is **not** local k3d, skip `00-cluster.sh`; bring your own cluster (k8s >= 1.37),
then:

    # install kagent on your cluster, then:
    IMAGE_REGISTRY=ghcr.io/you scripts/20-model.sh      # if not already applied
    IMAGE_REGISTRY=ghcr.io/you scripts/30-deploy.sh cloud        # or: openshift / kind / minikube

What the script parameterizes (via `envsubst`): the loopkit image (`$LOOPKIT_IMAGE`), the scand
image (`$SCAND_IMAGE`), `imagePullPolicy`, and `serviceAccountName`. The DNS patch
(`deploy/flavors/k3d-dns-patch.yaml`) and OpenShift RBAC (`deploy/flavors/openshift-rbac.yaml`)
are applied only for their flavor.

### Portability caveats (honest)

- **The Agent Substrate (gVisor) is kagent's layer, not loopkit's.** loopkit's own workloads
  (graphd, fetchd, scand, engine, agents) are portable, but whether kagent's gVisor actors come up
  depends on the node: nested-gVisor on kind/minikube/k3d is not guaranteed, and managed nodes
  (EKS/AKS/GKE) / OpenShift may need node-level settings. If agents stay `Pending`, that's the
  substrate, not loopkit. Confirm kagent is healthy (`kubectl -n kagent get agents`) before deploying.
- **No default StorageClass?** graphd's PVC needs one (most flavors have it; bare upstream may not).
- **OpenShift:** the SCCs cover loopkit's pods; the substrate components may need their own SCC grants.
- **Restricted-egress clusters:** fetchd/scand reach the internet via normal pod egress — if your
  cluster blocks pod egress or DNS, grant them what they need (they're the only web-facing pods).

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

## Security tooling: `scand` + `reconsd` (authorized assessment)

The same out-of-sandbox MCP pattern gives the worker real pentest tooling. Each is a **normal pod**
with full pod networking (so raw sockets / any host), named in the worker's `AgentTemplate` so calls
are auto-allowed — no `EgressPolicy`, sandbox intact, output returned as untrusted **DATA** for
evidence-backed findings.

- **`scand`** (`app/loopkit/scand.py`, `deploy/26-scand.yaml`) — nmap. Tools `port_scan` (connect/syn/
  udp/ping/version) and `run_nmap`. Adds `NET_RAW`/`NET_ADMIN` for SYN/UDP/OS-detection.
- **`reconsd`** (`app/loopkit/reconsd.py`, `deploy/27-reconsd.yaml`) — ProjectDiscovery recon, four tools:
  - `subfinder_enum(domain)` — passive subdomain enumeration.
  - `httpx_probe(targets)` — fast fingerprint (status, title, tech-detect, server, TLS).
  - `katana_crawl(url)` — endpoint/URL crawling (JS + known files), bounded depth.
  - `nuclei_scan(target, …)` — **targeted** templated scanning. It **refuses to run** unless you pass a
    narrowing selector (`tags` / `severity` / `template_ids` / `templates`) — a full-template run is
    impossible by design. `dos` templates are always force-excluded; rate-limit, concurrency and a hard
    per-call timeout are bounded. Templates (~14k) are baked into the image at build time.
  - Intended chain (in the worker prompt): `subfinder → httpx → katana → nuclei` (tags = detected tech).

**Scope & authorization.** Neither tool has a target allowlist yet (intentional for testing); `scand`
has a `SCAND_ALLOW` hook and `reconsd` a `RECON_ALLOW` hook. These are active tools — use them only
against infrastructure you are authorized to assess, and promote the allowlists into a shared scope
before any real engagement. Verified live on k3s v1.37.3: all four `reconsd` tools run (httpx fingerprint,
katana crawl, nuclei targeted `-tags tech`) and the worker binds them.

## Caveats (read these)

1. **kagent 1.0 needs Kubernetes >= 1.37.** Your k3s v1.35.5 is too old; `00-cluster.sh` recreates the cluster. The default
   `K3S_IMAGE` tag is my best reading of search results: verify it exists on Docker Hub, adjust if not.
2. **Agent Substrate gVisor actors in k3d: verified working** on k3s v1.37.3 + kagent 1.0.1 — but only
   once `/var/lib/ate` is backed by a non-overlay fs (see the tmpfs note in "Local development"). On
   overlay-backed nodes the golden actor build fails with `mknodat: operation not permitted`.
   `00-cluster.sh` handles this for k3d; replicate it for other local/nested clusters.
3. **Verified:** tool calling on the Foundry DeepSeek deployment end-to-end — a full `run-task.sh` loop
   against `loopkit-demo` had the planner dispatch intents and workers return findings with verbatim
   evidence (crasher CrashLoopBackOff root-caused, missing probes/resources, etc.). Still worth running
   `kubectl explain agenttemplate.spec` / `kubectl apply --dry-run=server -f deploy/` against your own CRDs.
4. kagent's default A2A auth is `insecure`: keep port 8083 cluster-internal.
5. graphd is a single replica on SQLite. Swap `store.py` for Postgres to scale.
6. What was actually tested: `tests/e2e.py` (graphd + a fake A2A controller + the real engine: happy path, stall, budget,
   forged lease, duplicate intents, evidence requirement) — AND a full from-scratch scripted deploy on a live
   k3s v1.37.3 + kagent 1.0.1 cluster, with both agents reaching `Ready` and a real `run-task.sh` loop against
   `loopkit-demo` producing evidence-backed findings via the Foundry DeepSeek model.
7. **Worker web access, on a live k3s v1.37 + kagent 1.0.1 cluster:** `fetchd` deploys, the worker's
   `RemoteMCPServer` discovers its tools, and `fetch_url` returns HTTP 200 for both `example.com` and a
   CNAME host (`juice-shop.herokuapp.com`) that the per-origin `EgressPolicy` could never reach. The
   `EgressPolicy` path (admission, wildcard origin) also validates, but is not the route for general web.
