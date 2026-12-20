# Deployment

loop installs with four numbered scripts. `00`/`10` bootstrap a local cluster + kagent; `20`/`30`
are identical on every Kubernetes flavor.

## Prerequisites

- `docker`, `kubectl`, `envsubst` (from gettext).
- Local only: `k3d` and the `kagent` CLI.
- A model: an Azure AI Foundry (DeepSeek) deployment by default; set `FOUNDRY_*` in `.env`, or point
  the `deploy/providers/*.yaml` manifests at another provider.
- Kubernetes **>= 1.37** (kagent 1.0 needs `PodCertificateRequest` / `ClusterTrustBundle` GA).

## The scripts

```bash
cp .env.example .env            # fill FOUNDRY_*; keep FLAVOR=k3d for local
export FOUNDRY_API_KEY=...       # shell only; never commit

scripts/00-cluster.sh            # k3d: delete+recreate on k3s >= 1.37, tmpfs volumes for the substrate (survive stop/start)
scripts/10-kagent.sh             # install kagent + Agent Substrate (retries the install's Postgres race)
scripts/20-model.sh             # apply ModelConfig + API-key Secret (needs $FOUNDRY_API_KEY)
scripts/30-deploy.sh [flavor]    # build/ship images, deploy loop
scripts/run-task.sh "<goal>"     # start a task, poll, print a findings table + save the full report to a file
scripts/findings.sh <TID>        # tail a task's findings live as they land (structured, terminal-safe)
scripts/attach.sh <TID>          # re-follow a task run-task.sh already started; save its full report
# others
```  

`.env` is gitignored and holds your API key; never commit it.  

## The tmpfs requirement (local/nested clusters)

The Agent Substrate composes each actor's root filesystem under `/var/lib/ate`, which requires
`mknod` to create overlay **whiteout** device nodes. **k3d node roots are overlayfs, and overlay
refuses `mknod`** so without a fix the golden actor build fails with
`mknodat: operation not permitted`, and agents are stuck `Ready=False` / `GoldenActorCrashed`. No
capability grant fixes it; it's a filesystem limitation (confirmed: the node itself can't `mknod` on
overlay, but can on tmpfs).

`scripts/00-cluster.sh` backs `/var/lib/ate` with **tmpfs** on every node (size `ATE_TMPFS_SIZE`,
default `6g`) before kagent installs, so golden builds succeed on the first try. **Any other
overlay-backed local flavor (kind, minikube with the docker driver) needs the same non-overlay
backing** for `/var/lib/ate`. Real-node clusters (cloud, OpenShift, VM-based minikube) use a real
filesystem and don't have this problem.

The tmpfs is a per-node **tmpfs Docker volume** (`k3d-<cluster>-ate-<node>`) attached when the cluster
is created. That differs from a `mount` run inside the node, which is lost on `k3d cluster stop`. Docker
re-mounts the volume on every container start, before k3s runs. So `k3d cluster stop` / `k3d cluster start`
and host reboots are safe. The tmpfs starts empty on each boot, and the substrate rebuilds its golden
actors. On the first minute after a start, `kagent-controller` may restart a few times
(`no route to host` to Postgres) until the network and Postgres are up. It recovers by itself;
`kubectl -n kagent rollout restart deploy/kagent-controller` skips the backoff wait.


## Flavor matrix

Only `00-cluster.sh` is k3d-specific. `30-deploy.sh <flavor>` adapts image delivery and per-flavor
patches:

| flavor | image delivery | extra |
|---|---|---|
| `k3d` (default) | `k3d image import` | public-DNS patch for fetchd/scand/reconsd (k3d-on-Tailscale CoreDNS quirk) |
| `kind` | `kind load docker-image` | normal cluster DNS |
| `minikube` | `minikube image load` | normal cluster DNS |
| `cloud` | release images pulled from ghcr.io | EKS / AKS / GKE / upstream |
| `openshift` | release images pulled from ghcr.io | installs SCCs so `scand` may use `NET_RAW` |

What `30-deploy.sh` parameterizes via `envsubst`: `$LOOPKIT_IMAGE`, `$SCAND_IMAGE`, `$RECON_IMAGE`,
`imagePullPolicy`, and the service accounts. Overlays in `deploy/flavors/` (`k3d-dns-patch.yaml`,
`openshift-rbac.yaml`) are applied only for their flavor.

## Bring your own cluster (cloud / OpenShift / upstream)

Skip `00-cluster.sh`. On a cluster that already has kagent installed (k8s >= 1.37):

```bash
git checkout v0.7.0                  # the release to deploy, so manifests and images match
scripts/20-model.sh
scripts/30-deploy.sh cloud           # or: openshift
```

### Release images

Pushing a `v*` tag runs `.github/workflows/release.yml`: e2e suite, then build and push, then the GitHub
Release. Each release publishes (linux/amd64):

- `ghcr.io/r3drun3/loopkit:<release>` (graphd, engine, fetchd, searchd, sysreptord)
- `ghcr.io/r3drun3/scand:<release>`
- `ghcr.io/r3drun3/reconsd:<release>`

`cloud` and `openshift` deploy these and build nothing. The release is the second argument
(`scripts/30-deploy.sh cloud v0.7.0`), else `LOOP_RELEASE`, else the latest release tag in your
checkout. The script warns if the checkout is not at that tag, and stops before touching the cluster if
an image can't be read (checked only when `docker` is installed). Releases before v0.6.2 have no published
images.

To run unreleased code, set `IMAGE_REGISTRY` in `.env` (and `docker login` to it): the script then
builds the images, pushes them there as `$IMAGE_TAG` and deploys those instead.

## Storage: SQLite or Postgres

`DB` in `.env` picks graphd's database (`scripts/30-deploy.sh` reads it):

| `DB` | graphd | Database | Use it for |
|---|---|---|---|
| `sqlite` (default) | 1 replica, `Recreate` | SQLite file on the `graphd-data` PVC | local dev, single node, simplest |
| `postgres` | `GRAPHD_REPLICAS` (default 2), rolling updates with no downtime | bundled `loop-postgres` StatefulSet (`deploy/15-postgres.yaml`), password generated into the `loop-postgres` Secret | several graphd replicas; one Postgres pod, so **not HA** |
| `external` | same as `postgres` | yours, at `DATABASE_URL` (RDS, Cloud SQL, CloudNativePG, Crunchy, ...) | HA, backups and point-in-time recovery |

graphd gets the URL from the `loop-db` Secret, which the script writes for `postgres`/`external` and
deletes for `sqlite`. A NetworkPolicy lets only graphd reach the bundled Postgres. It is separate from
kagent's own Postgres on purpose: reinstalling kagent can't take loop's findings with it. On OpenShift,
prefer `DB=external` with an operator-managed database; the bundled one uses the upstream `postgres`
image as-is.

**Switching an existing deployment from `sqlite` to `postgres` starts with an empty graph.** The old
PVC is kept untouched, so switching back to `sqlite` finds the old graph again.

## Portability caveats (honest)

- **The gVisor Agent Substrate is kagent's layer, not loop's.** loop's own workloads (graphd,
  fetchd, scand, reconsd, engine, agents) are portable, but whether kagent's gVisor actors come up
  depends on the node. Nested gVisor on kind/minikube/k3d isn't guaranteed; managed nodes
  (EKS/AKS/GKE) and OpenShift may need node-level settings. Verified working on **k3s v1.37.3 +
  kagent 1.1.0** (with the tmpfs fix). If agents stay `Pending`/`Ready=False`, that's the substrate
  check `kubectl -n kagent get agents` and the atelet logs, not loop's pods.
- **StorageClass:** graphd's PVC (`DB=sqlite`) and the bundled Postgres (`DB=postgres`) need a
  default StorageClass (most flavors have one; bare upstream may not).
- **OpenShift:** the shipped SCCs cover loop's pods; the substrate components may need their own.
- **Restricted egress:** fetchd/scand/reconsd reach the internet via normal pod egress. If your
  cluster blocks pod egress or DNS, grant it to those pods: they're the only web-facing ones.
- **Incoming traffic:** `28-ingress.yaml` lets only the agents (through the substrate's egress gateway),
  kagent's controller and loop's own pods connect to graphd and the tool pods. `kubectl port-forward`
  still works. To put an Ingress or gateway in front of graphd, add it to `loop-graphd-ingress`.
- **Resource limits:** every pod has CPU and memory limits in its manifest. If `reconsd` or `scand` is
  `OOMKilled` on large scans, raise them in `deploy/27-reconsd.yaml` / `deploy/26-scand.yaml`.
- **NetworkPolicy:** `28-tool-egress.yaml` limits the tool pods to graphd, cluster DNS (kube-system
  `k8s-app: kube-dns`, or `openshift-dns`) and public IPv4. If your CNI doesn't enforce
  NetworkPolicy, only the app-level guard applies. A node-local DNS cache on `169.254.x` (e.g. GKE
  NodeLocal DNSCache) is blocked by it: add an egress rule for its address.

## Operating notes

- **Health first:** `kubectl -n kagent get agents` should show `Ready=True`. If not, it's almost
  always the substrate layer (see above).
- **Scale workers:** `kubectl -n kagent set env deploy/loop-engine WORKERS=N` or edit
  `deploy/40-engine.yaml`.
- **Control-API auth:** the REST API uses HTTP Basic auth from the `loop-api-auth` Secret (created by
  `30-deploy.sh`; pin `API_USER`/`API_PASSWORD` in `.env` to integrate a known credential). Read the
  generated password and call the API:
  ```bash
  U=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' | base64 -d)
  P=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' | base64 -d)
  kubectl -n kagent port-forward svc/graphd 18080:8080 &
  curl -s -u "$U:$P" localhost:18080/api/tasks -d '{"goal":"...","seed_assets":["url:https://..."]}'
  ```
  Expose it to external tools only through a TLS-terminating Ingress/gateway (Basic auth is
  base64, not encrypted).
- **Watch findings mid-run:** findings are written to the graph as workers confirm them, so you
  don't have to wait for the task to finish. `GET /api/tasks/<TID>/findings` returns structured,
  severity-ordered JSON (no raw evidence bytes, so it prints cleanly to a terminal); `GET
  …/report` is the full markdown with embedded evidence quotes (binary-ish — pipe it to a file or
  pager, not a bare terminal), and `GET …/report?format=json` is that same full report as JSON,
  terminal-safe (the evidence bytes are escaped). `scripts/findings.sh <TID>` tails new findings as they land and
  `scripts/attach.sh <TID>` re-follows a running task and saves its report — both set up their own
  port-forward and auth.
- **Iterate on code:** after editing `app/loopkit/*`, re-run `scripts/30-deploy.sh`, it rebuilds,
  reloads and re-applies; kagent re-snapshots changed workloads automatically.
- **kagent install Postgres race:** `10-kagent.sh` retries `kagent install` (idempotent) to absorb a
  cold-cluster "database system is shutting down" race.
