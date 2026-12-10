#!/usr/bin/env bash
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a
: "${FOUNDRY_API_KEY:?export FOUNDRY_API_KEY in your shell first}"
kubectl -n kagent create secret generic foundry-api-key --from-literal=api-key="$FOUNDRY_API_KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
envsubst < deploy/10-model.yaml | kubectl apply -f -
kubectl -n kagent get modelconfig foundry-deepseek
