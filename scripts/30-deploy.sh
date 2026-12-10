#!/usr/bin/env bash
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a

docker build -t loopkit:dev .
k3d image import loopkit:dev -c "$CLUSTER"

# scand carries the nmap binary (separate image so graphd/engine stay lean)
docker build -t scand:dev -f deploy/scand.Dockerfile .
k3d image import scand:dev -c "$CLUSTER"

kubectl apply -f deploy/20-graphd.yaml -f deploy/25-fetchd.yaml -f deploy/26-scand.yaml
kubectl -n kagent rollout status deploy/graphd --timeout=120s
kubectl -n kagent rollout status deploy/fetchd --timeout=120s
kubectl -n kagent rollout status deploy/scand --timeout=120s

# Worker-only egress (DNS + HTTP/HTTPS), generated from $EGRESS_ORIGINS. Substrate egress is
# deny-by-default: with no origins, no policy is created and the worker has no outbound DNS.
# Origins are scheme://host[:port]; a wildcard may replace one leftmost DNS label.
if [ -n "${EGRESS_ORIGINS:-}" ]; then
  {
    echo "apiVersion: api.kagent.dev/v1alpha3"
    echo "kind: EgressPolicy"
    echo "metadata: {name: loop-egress, namespace: kagent}"
    echo "spec:"
    echo "  destinations:"
    set -f                                    # keep wildcard origins (https://*.host) literal
    for o in $EGRESS_ORIGINS; do echo "    - origin: $o"; done
    set +f
  } | kubectl apply -f -
else
  echo "WARNING: EGRESS_ORIGINS is empty; worker will have no DNS/egress." >&2
  kubectl -n kagent delete egresspolicy loop-egress --ignore-not-found
fi

kubectl apply -f deploy/30-agents.yaml -f deploy/50-demo-target.yaml
kubectl apply -f deploy/40-engine.yaml
kubectl -n kagent rollout status deploy/loop-engine --timeout=120s
kubectl -n kagent get agents,agenttemplates,egresspolicies
