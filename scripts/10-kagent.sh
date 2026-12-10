#!/usr/bin/env bash
# Install kagent 1.0.1 (CRDs, Agent Substrate, PodCert, dev Postgres, controller).
# The installer reads a provider key; we install with a placeholder and use our own Foundry ModelConfig.
set -euo pipefail; cd "$(dirname "$0")/.."
export OPENAI_API_KEY="${OPENAI_API_KEY:-placeholder-not-used}"

# `kagent install` can lose a race with its bundled Postgres on a cold cluster
# ("failed to prepare PostgreSQL database ... the database system is shutting down").
# It is idempotent, so retry a few times before giving up.
ok=""
for i in $(seq 1 5); do
  if kagent install; then ok=1; break; fi
  echo ">> kagent install attempt $i failed (often a Postgres-not-ready race); retrying in 20s..." >&2
  sleep 20
done
[ -n "$ok" ] || { echo ">> kagent install failed after retries" >&2; exit 1; }

kubectl -n kagent rollout status deploy/kagent-controller --timeout=300s
kubectl get pods -A | grep -E 'kagent|ate-system' || true
