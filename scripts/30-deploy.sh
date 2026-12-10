#!/usr/bin/env bash
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a
docker build -t loopkit:dev .
k3d image import loopkit:dev -c "$CLUSTER"
kubectl apply -f deploy/20-graphd.yaml
kubectl -n kagent rollout status deploy/graphd --timeout=120s
kubectl apply -f deploy/30-agents.yaml -f deploy/50-demo-target.yaml
kubectl apply -f deploy/40-engine.yaml
kubectl -n kagent rollout status deploy/loop-engine --timeout=120s
kubectl -n kagent get agents,agenttemplates
