#!/usr/bin/env bash
# Deploy loopkit to any Kubernetes flavor. Usage: scripts/30-deploy.sh [FLAVOR] [RELEASE]
#   FLAVOR = k3d (default) | kind | minikube | cloud | openshift
#   RELEASE = release tag to deploy, e.g. v0.7.0 (cloud/openshift only; default: $LOOP_RELEASE, else
#             the latest release tag in the checked-out history)
#   DB     = sqlite (default) | postgres | external   (graphd's storage; set it in .env, see below)
#
# Local flavors (k3d/kind/minikube) build the images and load them into the cluster's nodes.
# cloud/openshift build nothing: they deploy the release images CI published to ghcr.io. To run your
# own build there instead, set IMAGE_REGISTRY: the images are then built, pushed to it as $IMAGE_TAG
# and deployed. OpenShift also installs the SCCs scand needs.
# Prereq for every flavor: a cluster that already has kagent installed with the foundry-deepseek
# ModelConfig (scripts 00/10 are k3d-local bootstrap; 20-model.sh applies the model).
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a

FLAVOR="${1:-${FLAVOR:-k3d}}"
RELEASE="${2:-${LOOP_RELEASE:-}}"
TAG="${IMAGE_TAG:-dev}"   # tag of locally built images; release images use the release tag
export IMAGE_PULL_POLICY="${IMAGE_PULL_POLICY:-IfNotPresent}"
export SERVICE_ACCOUNT="${SERVICE_ACCOUNT:-default}"
export SCAND_SERVICE_ACCOUNT="${SCAND_SERVICE_ACCOUNT:-$SERVICE_ACCOUNT}"
export RECON_SERVICE_ACCOUNT="${RECON_SERVICE_ACCOUNT:-$SERVICE_ACCOUNT}"
# Per-task token ceiling (the loop wraps up and stops a task at this many tokens). envsubst has no
# default syntax, so apply the 15M default here when .env leaves TASK_BUDGET_TOKENS unset.
export TASK_BUDGET_TOKENS="${TASK_BUDGET_TOKENS:-15000000}"
# Quiet window (seconds) a burst of worker graph writes must settle for before the planner is woken.
# Higher = fewer planner wakes = fewer full graph_overview re-reads = fewer tokens. envsubst has no
# default syntax, so apply the 20s default here when .env leaves DEBOUNCE_S unset.
export DEBOUNCE_S="${DEBOUNCE_S:-20}"
# Token knobs (envsubst has no default syntax; apply shipped defaults when .env leaves them unset):
#   MAX_TOOL_CALLS_PER_INTENT  cap on expensive (fetch/scan/recon) calls per intent; 0 = unlimited.
#     Worker cost grows ~ (tool calls)^2, so this bounds the biggest token sink. (graphd)
#   FETCHD_DEFAULT_MAX_BYTES / FETCHD_HARD_MAX_BYTES  per-call body cap / absolute ceiling. (fetchd)
export MAX_TOOL_CALLS_PER_INTENT="${MAX_TOOL_CALLS_PER_INTENT:-12}"
# Independent verification: each finding above info is re-tested by loop-verifier, which tries to
# refute it. Costs about one extra agent run per finding. VERIFY_MAX_TOOL_CALLS caps that run. (graphd)
export VERIFY_FINDINGS="${VERIFY_FINDINGS:-on}" VERIFY_MAX_TOOL_CALLS="${VERIFY_MAX_TOOL_CALLS:-6}"
case "$VERIFY_FINDINGS" in on|off) ;; *) echo "unknown VERIFY_FINDINGS: $VERIFY_FINDINGS (on|off)" >&2; exit 2 ;; esac
export FETCHD_DEFAULT_MAX_BYTES="${FETCHD_DEFAULT_MAX_BYTES:-65536}"
export FETCHD_HARD_MAX_BYTES="${FETCHD_HARD_MAX_BYTES:-524288}"
# Replicas of each tool server (fetchd, scand, reconsd). They are stateless, so 2+ means a rollout or
# a pod failure never fails a worker's tool call, and parallel scans spread over pods. Mind scanner
# source IPs: replicas on different nodes may egress from different IPs (k3d: all the same host IP).
export TOOL_REPLICAS="${TOOL_REPLICAS:-2}"
case "$TOOL_REPLICAS" in ''|*[!0-9]*|0) echo "TOOL_REPLICAS must be a positive integer" >&2; exit 2 ;; esac
# Optional web search for the worker (research: CVEs, advisories, docs), via Tavily.
#   off (default)  not deployed; the agents are not told about it.
#   tavily         deploys searchd (29-searchd) and binds web_search to the worker. Needs
#                  TAVILY_API_KEY (export it in your shell, or put it in .env; stored in the loop-tavily Secret).
# Results are never evidence for a finding, and queries leave the cluster to api.tavily.com.
WEB_SEARCH="${WEB_SEARCH:-off}"
export SEARCHD_MAX_RESULTS="${SEARCHD_MAX_RESULTS:-5}" SEARCHD_MAX_CHARS="${SEARCHD_MAX_CHARS:-1200}"
case "$WEB_SEARCH" in
  off) export WEB_SEARCH_TOOL="" WEB_SEARCH_PLANNER_HINT="" WEB_SEARCH_WORKER_HINT="" ;;
  tavily)
    : "${TAVILY_API_KEY:?WEB_SEARCH=tavily needs TAVILY_API_KEY (export it, or set it in .env)}"
    export WEB_SEARCH_TOOL="- mcp: {server: {kind: RemoteMCPServer, name: searchd}, tools: [web_search]}"
    export WEB_SEARCH_PLANNER_HINT="Workers can also research the web (web_search: known CVEs and advisories for a detected product and version, vendor docs, default credentials). Fold research into the intent that tests it (e.g. \"look up known CVEs for nginx 1.18.0, then check the target for them\"); never dispatch research alone, and a finding still needs proof from the target."
    export WEB_SEARCH_WORKER_HINT="- Research: web_search finds known CVEs, advisories, default credentials and docs for a product/version you found, BEFORE you test it. Query products, versions and CVE ids only, NEVER target hostnames, IPs, URLs or credentials (queries go to a third party). Results are leads, NOT evidence: confirm on the target with fetch/scan/recon tools and quote THAT output. Each search counts toward your tool budget; search only when it changes what you test." ;;
  *) echo "unknown WEB_SEARCH: $WEB_SEARCH (off|tavily)" >&2; exit 2 ;;
esac

# --- report publishing (optional) ------------------------------------------------------------
#   off (default)  not deployed; the agents are not told about it.
#   cloud          deploys sysreptord (31-sysreptord) and binds publish_report to the worker. Needs
#                  SYSREPTOR_URL and SYSREPTOR_API_TOKEN (export them, or set in .env; the token is
#                  stored in the loop-sysreptor Secret). SYSREPTOR_PROJECT_ID is optional (the default
#                  target project; without it notes go to the API user's personal notes).
# Publishing sends the report (target + evidence) OUT to your SysReptor instance -- that is the point.
SYSREPTOR="${SYSREPTOR:-off}"
export SYSREPTOR_URL="${SYSREPTOR_URL:-}" SYSREPTOR_PROJECT_ID="${SYSREPTOR_PROJECT_ID:-}"
case "$SYSREPTOR" in
  off) export SYSREPTOR_TOOL="" SYSREPTOR_PLANNER_HINT="" SYSREPTOR_WORKER_HINT="" ;;
  cloud)
    : "${SYSREPTOR_URL:?SYSREPTOR=cloud needs SYSREPTOR_URL (e.g. https://demo.sysre.pt)}"
    : "${SYSREPTOR_API_TOKEN:?SYSREPTOR=cloud needs SYSREPTOR_API_TOKEN (export it, or set it in .env)}"
    export SYSREPTOR_TOOL="- mcp: {server: {kind: RemoteMCPServer, name: sysreptord}, tools: [publish_report]}"
    export SYSREPTOR_PLANNER_HINT="When the goal is proven or exhausted, you may dispatch ONE final reporting intent telling a worker to publish the consolidated report to SysReptor with publish_report. Dispatch it last, only once no finding is still unverified, only once overall, and never instead of judge_goal."
    export SYSREPTOR_WORKER_HINT="- Reporting: if your intent is to deliver/publish the report, call publish_report once. It publishes THIS task's consolidated report (findings, evidence, facts) to SysReptor as a note; you do not pass the note text. It goes to the configured SysReptor PROJECT by default: do NOT set personal unless the goal explicitly tells you to use personal notes. This sends engagement data to the operator's SysReptor instance on purpose (unlike web_search). Do not call it for ordinary testing intents." ;;
  *) echo "unknown SYSREPTOR: $SYSREPTOR (off|cloud)" >&2; exit 2 ;;
esac
# graphd storage:
#   sqlite    one graphd replica, SQLite on a ReadWriteOnce PVC (19-graphd-pvc). Simplest; one writer.
#   postgres  bundled Postgres (15-postgres) + GRAPHD_REPLICAS graphd replicas (default 2), rolling
#             updates with no downtime. Not HA itself: one Postgres pod.
#   external  your own Postgres at DATABASE_URL (RDS, Cloud SQL, CloudNativePG, ...) + GRAPHD_REPLICAS.
# Switching sqlite -> postgres starts from an empty graph (the SQLite PVC is kept, untouched).
DB="${DB:-sqlite}"
export POSTGRES_IMAGE="${POSTGRES_IMAGE:-postgres:17-alpine}" POSTGRES_STORAGE="${POSTGRES_STORAGE:-2Gi}"
export POSTGRES_UID="${POSTGRES_UID:-70}"   # postgres user in POSTGRES_IMAGE: 70 = alpine, 999 = Debian
export GRAPHD_INIT="[]"
case "$DB" in
  sqlite)
    [ "${GRAPHD_REPLICAS:-1}" = 1 ] || echo "WARNING: DB=sqlite runs one graphd replica; GRAPHD_REPLICAS ignored." >&2
    # rollingUpdate: null clears what a previous DB=postgres deploy set (apply refuses it with Recreate).
    export GRAPHD_REPLICAS=1 GRAPHD_STRATEGY="{type: Recreate, rollingUpdate: null}"
    export GRAPHD_DATA_VOLUME="persistentVolumeClaim: {claimName: graphd-data}"
    # graphd runs as uid 10001; older versions wrote the database as root. fsGroup doesn't fix that on
    # hostPath-style volumes (k3d/kind/minikube), so chown it first.
    GRAPHD_INIT_CMD='for f in /data /data/graph.db*; do [ ! -e $f ] || chown 10001:10001 $f; done'
    GRAPHD_INIT_SEC="{runAsUser: 0, runAsNonRoot: false, allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL], add: [CHOWN]}}"
    GRAPHD_INIT_RES="{requests: {cpu: 10m, memory: 16Mi}, limits: {cpu: 500m, memory: 64Mi}}"
    DB_MANIFESTS="19-graphd-pvc" ;;
  postgres|external)
    export GRAPHD_REPLICAS="${GRAPHD_REPLICAS:-2}"
    export GRAPHD_STRATEGY="{type: RollingUpdate, rollingUpdate: {maxUnavailable: 0, maxSurge: 1}}"
    export GRAPHD_DATA_VOLUME="emptyDir: {}"   # nothing is stored there with Postgres
    DB_MANIFESTS=$([ "$DB" = postgres ] && echo 15-postgres || true) ;;
  *) echo "unknown DB: $DB (sqlite|postgres|external)" >&2; exit 2 ;;
esac

build_images() {
  docker build -t "$1" .
  docker build -t "$2" -f deploy/scand.Dockerfile .
  docker build -t "$3" -f deploy/recon.Dockerfile .
}

echo "== flavor: $FLAVOR =="
case "$FLAVOR" in
  k3d|kind|minikube)
    export LOOPKIT_IMAGE="loopkit:$TAG" SCAND_IMAGE="scand:$TAG" RECON_IMAGE="reconsd:$TAG"
    build_images "$LOOPKIT_IMAGE" "$SCAND_IMAGE" "$RECON_IMAGE"
    case "$FLAVOR" in
      k3d)      k3d image import "$LOOPKIT_IMAGE" "$SCAND_IMAGE" "$RECON_IMAGE" -c "${CLUSTER:-loopkit}" ;;
      kind)     kind load docker-image "$LOOPKIT_IMAGE" "$SCAND_IMAGE" "$RECON_IMAGE" --name "${CLUSTER:-kind}" ;;
      minikube) minikube image load "$LOOPKIT_IMAGE"; minikube image load "$SCAND_IMAGE"; minikube image load "$RECON_IMAGE" ;;
    esac
    ;;
  cloud|openshift)
    if [ -n "${IMAGE_REGISTRY:-}" ]; then
      [ -z "$RELEASE" ] || { echo "RELEASE ($RELEASE) and IMAGE_REGISTRY (your own build) are mutually exclusive: unset one" >&2; exit 2; }
      REGISTRY="$IMAGE_REGISTRY"
    else
      REGISTRY="${RELEASE_REGISTRY:-ghcr.io/r3drun3}"
      TAG="${RELEASE:-$(git describe --tags --abbrev=0 --match 'v*' 2>/dev/null || true)}"
      : "${TAG:?no release tag found in this checkout; pass one: scripts/30-deploy.sh $FLAVOR vX.Y.Z}"
      # The manifests and prompts come from this checkout, the code from the images: keep them in step.
      [ "$(git rev-parse -q --verify "$TAG^{commit}" 2>/dev/null)" = "$(git rev-parse HEAD 2>/dev/null)" ] || \
        echo "WARNING: deploying the $TAG images with manifests from a different commit; 'git checkout $TAG' to match them." >&2
    fi
    export LOOPKIT_IMAGE="$REGISTRY/loopkit:$TAG" SCAND_IMAGE="$REGISTRY/scand:$TAG" RECON_IMAGE="$REGISTRY/reconsd:$TAG"
    if [ -n "${IMAGE_REGISTRY:-}" ]; then
      build_images "$LOOPKIT_IMAGE" "$SCAND_IMAGE" "$RECON_IMAGE"
      docker push "$LOOPKIT_IMAGE"; docker push "$SCAND_IMAGE"; docker push "$RECON_IMAGE"
    elif command -v docker >/dev/null; then
      # Fail before touching the cluster, not minutes later with ImagePullBackOff.
      for i in "$LOOPKIT_IMAGE" "$SCAND_IMAGE" "$RECON_IMAGE"; do
        docker manifest inspect "$i" >/dev/null || { echo "cannot read $i: not published, or the package is private" >&2; exit 1; }
      done
    fi
    if [ "$FLAVOR" = openshift ]; then
      export SERVICE_ACCOUNT=loopkit RECON_SERVICE_ACCOUNT=loopkit SCAND_SERVICE_ACCOUNT=loopkit-scand
      kubectl apply -f deploy/flavors/openshift-rbac.yaml
    fi
    ;;
  *) echo "unknown FLAVOR: $FLAVOR" >&2; exit 2 ;;
esac
# Needs the resolved image, so it is rendered here.
[ "$DB" != sqlite ] || export GRAPHD_INIT="[{name: own-data, image: \"$LOOPKIT_IMAGE\", imagePullPolicy: $IMAGE_PULL_POLICY, command: [sh, -ec, '$GRAPHD_INIT_CMD'], securityContext: $GRAPHD_INIT_SEC, resources: $GRAPHD_INIT_RES, volumeMounts: [{name: data, mountPath: /data}]}]"
echo "images: $LOOPKIT_IMAGE | $SCAND_IMAGE | $RECON_IMAGE  (pull=$IMAGE_PULL_POLICY, sa=$SERVICE_ACCOUNT/$SCAND_SERVICE_ACCOUNT/$RECON_SERVICE_ACCOUNT)"
echo "storage: DB=$DB, graphd replicas=$GRAPHD_REPLICAS, tool replicas=$TOOL_REPLICAS, web search=$WEB_SEARCH"

# Shared secret between graphd and the tool servers (lease checks + output recording). Generated
# once and kept across redeploys; agents never see it.
kubectl -n kagent get secret loop-tool-token >/dev/null 2>&1 || \
  kubectl -n kagent create secret generic loop-tool-token \
    --from-literal=token="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

# HTTP Basic auth for the control API (/api/tasks, /api/intents, reports). The engine and any
# external integration authenticate with it. Pin API_USER/API_PASSWORD in .env, else a random
# password is generated once and kept across redeploys.
if ! kubectl -n kagent get secret loop-api-auth >/dev/null 2>&1; then
  api_pw="${API_PASSWORD:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')}"
  kubectl -n kagent create secret generic loop-api-auth \
    --from-literal=user="${API_USER:-loop}" --from-literal=password="$api_pw"
  echo ">> loop-api-auth created (user=${API_USER:-loop}). Read the password with:"
  echo "   kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' | base64 -d; echo"
fi

# graphd's database URL (loop-db Secret, read by graphd as DATABASE_URL). No Secret = SQLite.
case "$DB" in
  sqlite) kubectl -n kagent delete secret loop-db --ignore-not-found ;;
  postgres)
    # Bundled Postgres password: generated once and kept across redeploys (it is baked into the data
    # directory on first start, so it must not change). Hex: safe inside the URL without escaping.
    kubectl -n kagent get secret loop-postgres >/dev/null 2>&1 || \
      kubectl -n kagent create secret generic loop-postgres \
        --from-literal=password="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
    pg_pw="$(kubectl -n kagent get secret loop-postgres -o jsonpath='{.data.password}' | base64 -d)"
    db_url="postgresql://loop:${pg_pw}@loop-postgres.kagent.svc.cluster.local:5432/loop" ;;
  external)
    : "${DATABASE_URL:?set DATABASE_URL in .env for DB=external (postgresql://user:pass@host:5432/db)}"
    db_url="$DATABASE_URL" ;;
esac
if [ "$DB" != sqlite ]; then
  kubectl -n kagent create secret generic loop-db --from-literal=url="$db_url" \
    --dry-run=client -o yaml | kubectl apply -f -
fi

# Web search: the Tavily key Secret (re-applied, so rotating TAVILY_API_KEY takes effect on redeploy),
# or remove everything searchd when it is off.
if [ "$WEB_SEARCH" = tavily ]; then
  kubectl -n kagent create secret generic loop-tavily --from-literal=api-key="$TAVILY_API_KEY" \
    --dry-run=client -o yaml | kubectl apply -f -
  SEARCH_MANIFESTS="29-searchd"
else
  SEARCH_MANIFESTS=""
  kubectl -n kagent delete deploy/searchd svc/searchd pdb/searchd remotemcpserver/searchd secret/loop-tavily \
    --ignore-not-found
fi

# Report publishing: the SysReptor token Secret (re-applied, so rotating SYSREPTOR_API_TOKEN takes
# effect on redeploy), or remove everything sysreptord when it is off.
if [ "$SYSREPTOR" = cloud ]; then
  kubectl -n kagent create secret generic loop-sysreptor --from-literal=api-token="$SYSREPTOR_API_TOKEN" \
    --dry-run=client -o yaml | kubectl apply -f -
  REPORT_MANIFESTS="31-sysreptord"
else
  REPORT_MANIFESTS=""
  kubectl -n kagent delete deploy/sysreptord svc/sysreptord pdb/sysreptord remotemcpserver/sysreptord secret/loop-sysreptor \
    --ignore-not-found
fi

# Parameterized manifests (image / pull policy / service account / storage) -> envsubst -> apply.
# 28-tool-egress: the NetworkPolicy that keeps the tool pods off private ranges. 28-ingress: who may
# connect to graphd and the tool pods.
for f in $DB_MANIFESTS 20-graphd 25-fetchd 26-scand 27-reconsd $SEARCH_MANIFESTS $REPORT_MANIFESTS 28-tool-egress 28-ingress 40-engine; do
  envsubst '${LOOPKIT_IMAGE} ${SCAND_IMAGE} ${RECON_IMAGE} ${IMAGE_PULL_POLICY} ${SERVICE_ACCOUNT} ${SCAND_SERVICE_ACCOUNT} ${RECON_SERVICE_ACCOUNT} ${TASK_BUDGET_TOKENS} ${DEBOUNCE_S} ${MAX_TOOL_CALLS_PER_INTENT} ${VERIFY_FINDINGS} ${VERIFY_MAX_TOOL_CALLS} ${FETCHD_DEFAULT_MAX_BYTES} ${FETCHD_HARD_MAX_BYTES} ${GRAPHD_REPLICAS} ${GRAPHD_STRATEGY} ${GRAPHD_DATA_VOLUME} ${GRAPHD_INIT} ${POSTGRES_IMAGE} ${POSTGRES_UID} ${POSTGRES_STORAGE} ${TOOL_REPLICAS} ${SEARCHD_MAX_RESULTS} ${SEARCHD_MAX_CHARS} ${SYSREPTOR_URL} ${SYSREPTOR_PROJECT_ID}' \
    < "deploy/$f.yaml" | kubectl apply -f -
done
# graphd blocks on the database at startup: let the bundled Postgres come up first.
[ "$DB" = postgres ] && kubectl -n kagent rollout status statefulset/loop-postgres --timeout=180s

# Force new pods even when only the app code changed: the image tag is stable ($IMAGE_TAG, default
# 'dev') and manifests may be byte-identical, so `kubectl apply` is a no-op and the old pods keep the
# old code. A rollout restart makes fresh pods pull the just-(re)built image. Engine last, so it only
# talks to already-restarted graphd/tool servers.
kubectl -n kagent rollout restart deploy/graphd deploy/fetchd deploy/scand deploy/reconsd deploy/loop-engine
kubectl -n kagent rollout status deploy/graphd      --timeout=120s
kubectl -n kagent rollout status deploy/fetchd      --timeout=120s
kubectl -n kagent rollout status deploy/scand       --timeout=120s
kubectl -n kagent rollout status deploy/reconsd     --timeout=180s
kubectl -n kagent rollout status deploy/loop-engine --timeout=120s
if [ "$WEB_SEARCH" = tavily ]; then
  kubectl -n kagent rollout restart deploy/searchd
  kubectl -n kagent rollout status deploy/searchd   --timeout=120s
fi
if [ "$SYSREPTOR" = cloud ]; then
  kubectl -n kagent rollout restart deploy/sysreptord
  kubectl -n kagent rollout status deploy/sysreptord --timeout=120s
fi

# Worker-only egress (DNS + HTTP/HTTPS), generated from $EGRESS_ORIGINS (deny-by-default: empty = none).
if [ -n "${EGRESS_ORIGINS:-}" ]; then
  {
    echo "apiVersion: api.kagent.dev/v1alpha3"; echo "kind: EgressPolicy"
    echo "metadata: {name: loop-egress, namespace: kagent}"; echo "spec:"; echo "  destinations:"
    set -f; for o in $EGRESS_ORIGINS; do echo "    - origin: $o"; done; set +f
  } | kubectl apply -f -
else
  echo "WARNING: EGRESS_ORIGINS is empty; worker's own shell has no DNS/egress." >&2
  kubectl -n kagent delete egresspolicy loop-egress --ignore-not-found
fi

envsubst '${WEB_SEARCH_TOOL} ${WEB_SEARCH_PLANNER_HINT} ${WEB_SEARCH_WORKER_HINT} ${SYSREPTOR_TOOL} ${SYSREPTOR_PLANNER_HINT} ${SYSREPTOR_WORKER_HINT}' < deploy/30-agents.yaml | kubectl apply -f -
# loop ships no demo target: it only assesses external, authorized services. Remove the old
# in-cluster Kubernetes-hygiene demo namespace left by earlier versions.
kubectl delete namespace loopkit-demo --ignore-not-found --wait=false

# k3d-on-Tailscale only: fetchd/scand can't use the CoreDNS ClusterIP over UDP; use public resolvers.
if [ "$FLAVOR" = k3d ]; then
  for d in fetchd scand reconsd $SEARCH_MANIFESTS $REPORT_MANIFESTS; do
    d="${d#29-}"; d="${d#31-}"   # 29-searchd -> searchd, 31-sysreptord -> sysreptord
    kubectl -n kagent patch deploy "$d" --type merge --patch-file deploy/flavors/k3d-dns-patch.yaml
  done
  kubectl -n kagent rollout status deploy/fetchd   --timeout=120s
  kubectl -n kagent rollout status deploy/scand    --timeout=120s
  kubectl -n kagent rollout status deploy/reconsd  --timeout=180s
  if [ "$WEB_SEARCH" = tavily ]; then kubectl -n kagent rollout status deploy/searchd --timeout=120s; fi
  if [ "$SYSREPTOR" = cloud ]; then kubectl -n kagent rollout status deploy/sysreptord --timeout=120s; fi
fi

kubectl -n kagent get agents,agenttemplates,egresspolicies
echo "deployed to $FLAVOR."
