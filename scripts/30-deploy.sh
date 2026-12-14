#!/usr/bin/env bash
# Deploy loopkit to any Kubernetes flavor. Usage: scripts/30-deploy.sh [FLAVOR]
#   FLAVOR = k3d (default) | kind | minikube | cloud | openshift
#
# Local flavors (k3d/kind/minikube) build the images and load them into the cluster's nodes.
# cloud/openshift push to $IMAGE_REGISTRY instead (set it in .env). OpenShift also installs the
# SCCs scand needs. Prereq for every flavor: a cluster that already has kagent installed with the
# foundry-deepseek ModelConfig (scripts 00/10 are k3d-local bootstrap; 20-model.sh applies the model).
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a

FLAVOR="${1:-${FLAVOR:-k3d}}"
TAG="${IMAGE_TAG:-dev}"
export IMAGE_PULL_POLICY="${IMAGE_PULL_POLICY:-IfNotPresent}"
export SERVICE_ACCOUNT="${SERVICE_ACCOUNT:-default}"
export SCAND_SERVICE_ACCOUNT="${SCAND_SERVICE_ACCOUNT:-$SERVICE_ACCOUNT}"
export RECON_SERVICE_ACCOUNT="${RECON_SERVICE_ACCOUNT:-$SERVICE_ACCOUNT}"
# Per-task token ceiling (the loop wraps up and stops a task at this many tokens). envsubst has no
# default syntax, so apply the 50M default here when .env leaves TASK_BUDGET_TOKENS unset.
export TASK_BUDGET_TOKENS="${TASK_BUDGET_TOKENS:-50000000}"
# Quiet window (seconds) a burst of worker graph writes must settle for before the planner is woken.
# Higher = fewer planner wakes = fewer full graph_overview re-reads = fewer tokens. envsubst has no
# default syntax, so apply the 20s default here when .env leaves DEBOUNCE_S unset.
export DEBOUNCE_S="${DEBOUNCE_S:-20}"
# Token knobs (envsubst has no default syntax; apply shipped defaults when .env leaves them unset):
#   MAX_TOOL_CALLS_PER_INTENT  cap on expensive (fetch/scan/recon) calls per intent; 0 = unlimited.
#     Worker cost grows ~ (tool calls)^2, so this bounds the biggest token sink. (graphd)
#   FETCHD_DEFAULT_MAX_BYTES / FETCHD_HARD_MAX_BYTES  per-call body cap / absolute ceiling. (fetchd)
export MAX_TOOL_CALLS_PER_INTENT="${MAX_TOOL_CALLS_PER_INTENT:-12}"
export FETCHD_DEFAULT_MAX_BYTES="${FETCHD_DEFAULT_MAX_BYTES:-65536}"
export FETCHD_HARD_MAX_BYTES="${FETCHD_HARD_MAX_BYTES:-524288}"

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
    : "${IMAGE_REGISTRY:?set IMAGE_REGISTRY in .env for $FLAVOR (e.g. ghcr.io/you, <acct>.dkr.ecr.<region>.amazonaws.com)}"
    export LOOPKIT_IMAGE="$IMAGE_REGISTRY/loopkit:$TAG" SCAND_IMAGE="$IMAGE_REGISTRY/scand:$TAG" RECON_IMAGE="$IMAGE_REGISTRY/reconsd:$TAG"
    build_images "$LOOPKIT_IMAGE" "$SCAND_IMAGE" "$RECON_IMAGE"
    docker push "$LOOPKIT_IMAGE"; docker push "$SCAND_IMAGE"; docker push "$RECON_IMAGE"
    if [ "$FLAVOR" = openshift ]; then
      export SERVICE_ACCOUNT=loopkit SCAND_SERVICE_ACCOUNT=loopkit-scand
      kubectl apply -f deploy/flavors/openshift-rbac.yaml
    fi
    ;;
  *) echo "unknown FLAVOR: $FLAVOR" >&2; exit 2 ;;
esac
echo "images: $LOOPKIT_IMAGE | $SCAND_IMAGE | $RECON_IMAGE  (pull=$IMAGE_PULL_POLICY, sa=$SERVICE_ACCOUNT/$SCAND_SERVICE_ACCOUNT/$RECON_SERVICE_ACCOUNT)"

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

# Parameterized manifests (image / pull policy / service account) -> envsubst -> apply.
# 28-tool-egress: the NetworkPolicy that keeps the tool pods off private ranges.
for f in 20-graphd 25-fetchd 26-scand 27-reconsd 28-tool-egress 40-engine; do
  envsubst '${LOOPKIT_IMAGE} ${SCAND_IMAGE} ${RECON_IMAGE} ${IMAGE_PULL_POLICY} ${SERVICE_ACCOUNT} ${SCAND_SERVICE_ACCOUNT} ${RECON_SERVICE_ACCOUNT} ${TASK_BUDGET_TOKENS} ${DEBOUNCE_S} ${MAX_TOOL_CALLS_PER_INTENT} ${FETCHD_DEFAULT_MAX_BYTES} ${FETCHD_HARD_MAX_BYTES}' \
    < "deploy/$f.yaml" | kubectl apply -f -
done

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

kubectl apply -f deploy/30-agents.yaml
# loop ships no demo target: it only assesses external, authorized services. Remove the old
# in-cluster Kubernetes-hygiene demo namespace left by earlier versions.
kubectl delete namespace loopkit-demo --ignore-not-found --wait=false

# k3d-on-Tailscale only: fetchd/scand can't use the CoreDNS ClusterIP over UDP; use public resolvers.
if [ "$FLAVOR" = k3d ]; then
  for d in fetchd scand reconsd; do
    kubectl -n kagent patch deploy "$d" --type merge --patch-file deploy/flavors/k3d-dns-patch.yaml
  done
  kubectl -n kagent rollout status deploy/fetchd   --timeout=120s
  kubectl -n kagent rollout status deploy/scand    --timeout=120s
  kubectl -n kagent rollout status deploy/reconsd  --timeout=180s
fi

kubectl -n kagent get agents,agenttemplates,egresspolicies
echo "deployed to $FLAVOR."
