#!/usr/bin/env bash
# Install kagent 1.0.1 (CRDs, Agent Substrate, PodCert, dev Postgres, controller).
# The installer reads a provider key; we install with a placeholder and use our own Foundry ModelConfig.
set -euo pipefail; cd "$(dirname "$0")/.."
export OPENAI_API_KEY="${OPENAI_API_KEY:-placeholder-not-used}"
kagent install
kubectl -n kagent rollout status deploy/kagent-controller --timeout=300s
kubectl get pods -A | grep -E 'kagent|ate-system' || true
