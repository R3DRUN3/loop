# Status & limitations

loopkit is a working **proof of concept**. This page is the honest ledger of what has been verified,
what hasn't, and the known constraints — so nothing in the README over-promises.

## Verified

- **Offline suite** — `tests/e2e.py` (graphd + a fake A2A controller + the real engine): happy path,
  stall → `stalled`, budget → `timeout`, forged-lease rejection, duplicate-intent dedup, and the
  evidence requirement, plus the planner/worker tool-binding contract. Prints `ALL PASS`.
- **From-scratch scripted deploy** — on a live **k3s v1.37.3 + kagent 1.0.1** cluster, `00`→`10`→`20`
  →`30` brings up a clean cluster with both agents reaching `Ready` and no manual steps (with the
  `/var/lib/ate` tmpfs fix in `00-cluster.sh`).
- **Real loop end-to-end** — a `run-task.sh` run against `loopkit-demo` had the planner dispatch
  intents and workers return evidence-backed findings via the Foundry DeepSeek model (crasher
  CrashLoopBackOff root-caused to its `exit 1` command, missing probes/limits, BestEffort QoS,
  default-SA token automount, no NetworkPolicy/quota, …).
- **Worker web access** — `fetchd` deploys, the worker's `RemoteMCPServer` discovers its tools, and
  `fetch_url` returns HTTP 200 for both `example.com` and a CNAME host (`juice-shop.herokuapp.com`)
  that the per-origin `EgressPolicy` could never reach.
- **Security tooling** — all four `reconsd` tools run live (httpx fingerprint, katana crawl, nuclei
  targeted scan with ~14k templates baked into the image) and the worker binds them; `scand`/nmap
  present and wired.

## Not verified / out of scope

- **Non-k3d clusters** — kind/minikube/cloud/OpenShift are validated only by manifest render +
  `kubectl --dry-run`, not applied to live clusters of those types. The gVisor Agent Substrate coming
  up there is kagent's concern (see below).
- **CRD field names against *your* kagent** — run `kubectl explain agenttemplate.spec` and
  `kubectl apply --dry-run=server -f deploy/` on your install to confirm.
- **Tool calling on other models** — verified on Foundry DeepSeek; other `ModelConfig`s should work
  but aren't exercised here.

## Known constraints

- **Kubernetes >= 1.37** required (kagent 1.0: `PodCertificateRequest` / `ClusterTrustBundle` GA).
- **Substrate needs a non-overlay `/var/lib/ate`** on nested/local nodes (k3d/kind/minikube-docker),
  or golden actor builds fail with `mknodat: operation not permitted`. `00-cluster.sh` mounts tmpfs
  for k3d; replicate for other local flavors. See [deployment.md](deployment.md).
- **graphd** is a single SQLite replica (one writer); swap `store.py` for Postgres to scale.
- **kagent A2A auth defaults to `insecure`** — keep port 8083 cluster-internal.
- **Active scanners ship without an allowlist** — authorized use only; promote `SCAND_ALLOW` /
  `RECON_ALLOW` into a shared scope before real engagements. See [security.md](security.md).
- **Token budget** — a task stops at `TASK_BUDGET_TOKENS` (default 600k); large scopes may exhaust it
  before full coverage.

## If something's wrong, check this first

```bash
kubectl -n kagent get agents          # both Ready=True?  if not → substrate, not loopkit
kubectl -n kagent get pods            # graphd/engine/fetchd/scand/reconsd Running?
kubectl -n ate-system get pods        # substrate healthy?
kubectl -n kagent logs deploy/loop-engine --tail=100
```
