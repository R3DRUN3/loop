# Status & limitations

loop is a working **proof of concept**. This page is the honest ledger of what has been verified,
what hasn't, and the known constraints, so nothing in the README over-promises.

## Verified

- **Offline suite**: `tests/e2e.py` (graphd + a fake A2A controller + the real engine): happy path,
  stall → `stalled`, budget → `timeout`, forged-lease rejection, duplicate-intent dedup, and the
  evidence requirement, plus the planner/worker tool-binding contract. Also: lease expiry and
  reaping, tools refusing forged/completed leases, evidence grounded through a real `fetchd` in
  `strict` mode (fabricated quotes rejected), the tool-token check, and the opt-in per-task scope
  (allowlist matching, storage, and that it travels with the lease check). Prints `ALL PASS`.
- **From-scratch scripted deploy**: on a live **k3s v1.37.3 + kagent 1.1.0** cluster, `00`→`10`→`20`
  →`30` brings up a clean cluster with both agents reaching `Ready` and no manual steps (with the
  `/var/lib/ate` tmpfs fix in `00-cluster.sh`).
- **Real loop end-to-end (external-only)**: on the live **k3s v1.37.3 + kagent 1.1.0** cluster, a
  `run-task.sh` port-assessment of a scoped external host (`scanme.nmap.org`) ran the full cycle —
  auto-seeded survey, the planner dispatching intents, workers running real `scand`/nmap scans
  through the out-of-sandbox tool servers and writing facts back — and terminated on a reasoned
  `judge_goal` verdict (`done`/`proven`) with the correct result. This supersedes the earlier run,
  which used the since-removed Kubernetes-hygiene demo and k8s tools.
- **Live web-app assessment with lease-gating + `strict` grounding**: on the same live cluster, a
  `run-task.sh` web pentest of a scoped external Flask app (exposed via Tailscale Funnel on a public
  `*.ts.net` URL) ran the full cycle to a `done`/`proven` verdict and produced 10+ confirmed
  findings (path traversal, SECRET_KEY disclosure, forged-session privilege escalation, UNION SQLi,
  stored/reflected XSS, broken function-level authz, IDOR). This exercised **lease-gated tools** and
  **`strict` evidence grounding** on a live run for the first time: every worker tool call carried a
  valid lease and findings were recorded with evidence quoted verbatim from recorded tool output
  (`grounded` counts), confirming both hold live and not just offline.
- **Worker web access**: `fetchd` deploys, the worker's `RemoteMCPServer` discovers its tools, and
  `fetch_url` returns HTTP 200 for both `example.com` and a CNAME host (`juice-shop.herokuapp.com`)
  that the per-origin `EgressPolicy` could never reach. `http_request` is curl-grade (any verb,
  caller headers, full response headers, controllable + re-guarded redirects, binary as base64);
  its redirect handling and full-header return are covered in `tests/e2e.py`.
- **Air-gapped EKS deploy (`cloud` flavor)**: the Terraform stack in `infra/eks/` stands up a
  private **EKS 1.37** cluster -> private-only API endpoint, nodes egress-only through a NAT gateway,
  access over a Tailscale subnet router, **no public ingress** — and on its **AL2023 x86_64**
  managed nodes kagent 1.1.0's gVisor Agent Substrate comes up with **no node tuning** (no
  `/var/lib/ate` workaround: real xfs root). `30-deploy.sh cloud` deployed loop from ECR, both
  agents reached `Ready=True`, and a `run-task.sh` task dispatched and ran. First live non-k3d
  cluster; resolves the substrate-portability question for EKS.  
- **Security tooling**: all four `reconsd` tools run live (httpx fingerprint, katana crawl, nuclei
  targeted scan with ~14k templates baked into the image) and the worker binds them; `scand`/nmap
  present and wired.

## Not verified / out of scope

- **Non-k3d clusters**: kind/minikube/OpenShift are validated only by manifest render +
  `kubectl --dry-run`, not applied to live clusters of those types. The gVisor Agent Substrate coming
  up there is kagent's concern (see below).  
  **EKS is now verified live**: see Verified, above, and
  [`infra/eks/`](../infra/eks/).
- **CRD field names against *your* kagent**: run `kubectl explain agenttemplate.spec` and
  `kubectl apply --dry-run=server -f deploy/` on your install to confirm.
- **Tool calling on other models**: verified end-to-end on Foundry DeepSeek. Other providers are now
  wired (`MODEL_PROVIDER` in `.env`; `foundry` and `openrouter` ship). OpenRouter lets one key reach
  many models, but not every model tool-calls reliably enough to drive the loop, so pick one that
  does. Record results here as more are exercised:

  | provider | model | live run |
  |---|---|---|
  | foundry | DeepSeek | ✅ verified |
  | openrouter | _(in progress)_ | — |

## Known constraints

- **Auto-seeded recon + planner retries** (so a run no longer dies producing nothing) are tested
  offline (`seed`, `LATE_DISPATCH` recovery) and on the live cluster, but their quality depends on
  the planner model dispatching distinct, non-overlapping follow-ups.
- **External-only targets.** netguard is covered offline (private/metadata/CGNAT addresses, CIDR
  overlap, internal names, `run_nmap` option parsing). The `loop-tools-egress` NetworkPolicy depends
  on the CNI enforcing it; check with a tool pod that private addresses are unreachable.
- **Overrunning actors aren't cancelled remotely.** After the lease dies they can't write or use
  tools, but their A2A turn runs until kagent ends it.

- **Kubernetes >= 1.37** required (kagent 1.0: `PodCertificateRequest` / `ClusterTrustBundle` GA).
- **Substrate needs a non-overlay `/var/lib/ate`** on nested/local nodes (k3d/kind/minikube-docker),
  or golden actor builds fail with `mknodat: operation not permitted`. `00-cluster.sh` mounts tmpfs
  for k3d; replicate for other local flavors. Real-node clusters don't need it — confirmed on EKS
  AL2023 (real xfs root). See [deployment.md](deployment.md).
- **graphd** is one replica on SQLite (the default). Use `DB=postgres|external` for several replicas.
  The bundled Postgres (`DB=postgres`) is one pod, not HA: use an operator or a managed database
  (`DB=external`) for that. **loop-engine** is still one replica.
- **kagent A2A auth defaults to `insecure`**: keep port 8083 cluster-internal.
- **Per-task scope is opt-in**: internal targets are always refused, and a task created with
  `targets` is also restricted to that authorized allowlist. With no `targets` any public host is
  reachable, so authorized use is still on you. See [security.md](security.md).
- **Token budget**: a task stops at `TASK_BUDGET_TOKENS` (deploy sets 15M); large scopes may exhaust it
  before full coverage.

## If something's wrong, check this first

```bash
kubectl -n kagent get agents          # both Ready=True?  if not → substrate, not loop
kubectl -n kagent get pods            # graphd/engine/fetchd/scand/reconsd Running?
kubectl -n ate-system get pods        # substrate healthy?
kubectl -n kagent logs deploy/loop-engine --tail=100
```
