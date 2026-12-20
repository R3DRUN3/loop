#!/usr/bin/env bash
# Install kagent 1.1.0 (CRDs, Agent Substrate, PodCert, dev Postgres, controller)
# with the MINIMAL profile: none of the demo agents (k8s, helm, istio, cilium,
# argo, kgateway, observability, promql) and none of the bundled MCP tool
# servers (kagent-tool-server, grafana-mcp). Loop ships its own agents and tools,
# and a cluster-privileged tool server has no place next to a pentest platform.
#
# The installer reads a provider key; we install with a placeholder and use our
# own ModelConfig for the provider chosen by MODEL_PROVIDER (scripts/20-model.sh).
set -euo pipefail; cd "$(dirname "$0")/.."
export OPENAI_API_KEY="${OPENAI_API_KEY:-placeholder-not-used}"
NS="${KAGENT_NAMESPACE:-kagent}"

# `kagent install` can lose a race with its bundled Postgres on a cold cluster
# ("failed to prepare PostgreSQL database ... the database system is shutting down").
# It is idempotent, so retry a few times before giving up.
ok=""
for i in $(seq 1 5); do
  if kagent install --profile minimal; then ok=1; break; fi
  echo ">> kagent install attempt $i failed (often a Postgres-not-ready race); retrying in 20s..." >&2
  sleep 20
done
[ -n "$ok" ] || { echo ">> kagent install failed after retries" >&2; exit 1; }

kubectl -n "$NS" rollout status deploy/kagent-controller --timeout=300s

# --- Remove demo leftovers --------------------------------------------------
# A cluster that was previously installed with the default (demo) profile may
# still carry these. Delete them explicitly by name: loop's own agents can live
# in the same namespace, so never delete "all agents".
DEMO_AGENTS=(
  k8s-agent helm-agent istio-agent kgateway-agent
  argo-rollouts-conversion-agent
  cilium-debug-agent cilium-manager-agent cilium-policy-agent
  observability-agent promql-agent
)
DEMO_MCP=(kagent-tool-server kagent-grafana-mcp)
DEMO_DEPLOYS=(kagent-tools kagent-grafana-mcp kagent-querydoc)

for a in "${DEMO_AGENTS[@]}"; do
  kubectl -n "$NS" delete agents.api.kagent.dev "$a" --ignore-not-found
done
for m in "${DEMO_MCP[@]}"; do
  kubectl -n "$NS" delete remotemcpservers.api.kagent.dev "$m" --ignore-not-found
done
for d in "${DEMO_DEPLOYS[@]}"; do
  kubectl -n "$NS" delete deploy "$d" --ignore-not-found
done

# --- Verify -----------------------------------------------------------------
fail=""
for a in "${DEMO_AGENTS[@]}"; do
  if kubectl -n "$NS" get agents.api.kagent.dev "$a" >/dev/null 2>&1; then
    echo ">> demo agent still present: $a" >&2; fail=1
  fi
done
for m in "${DEMO_MCP[@]}"; do
  if kubectl -n "$NS" get remotemcpservers.api.kagent.dev "$m" >/dev/null 2>&1; then
    echo ">> demo MCP server still present: $m" >&2; fail=1
  fi
done
# Catch any tool pod we didn't name (e.g. a renamed chart in a future release).
if kubectl -n "$NS" get pods -o name | grep -Ei 'tool|grafana|querydoc|cilium|argo|istio' >&2; then
  echo ">> unexpected demo tool pods in $NS (listed above)" >&2; fail=1
fi
[ -z "$fail" ] || { echo ">> demo components remain; run 'kagent uninstall' and re-run this script" >&2; exit 1; }

# The minimal profile must still bring up the Agent Substrate (gVisor sandbox).
if ! kubectl get ns -o name | grep -q 'ate-system'; then
  echo ">> Agent Substrate namespace not found; the minimal profile may not include it in this kagent version" >&2
  exit 1
fi

echo ">> kagent installed (minimal profile, no demo agents or tool servers)"
kubectl get pods -A | grep -E 'kagent|ate-system' || true
kubectl -n "$NS" get agents.api.kagent.dev,remotemcpservers.api.kagent.dev 2>/dev/null || true