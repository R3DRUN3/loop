#!/usr/bin/env bash
# Apply the loop ModelConfig + its API-key Secret for the provider named by MODEL_PROVIDER.
# Provider manifests live in deploy/providers/<provider>.yaml and all render to a ModelConfig
# named `loop-model` backed by the `loop-model-api-key` Secret, so the agents never change.
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a

PROVIDER="${MODEL_PROVIDER:-foundry}"
MANIFEST="deploy/providers/${PROVIDER}.yaml"
[ -f "$MANIFEST" ] || { echo "unknown MODEL_PROVIDER='$PROVIDER' (no $MANIFEST)"; exit 1; }

# Each provider reads its key from a differently named env var; normalise to one Secret.
case "$PROVIDER" in
  foundry)    KEY_VAR=FOUNDRY_API_KEY ;;
  openrouter) KEY_VAR=OPENROUTER_API_KEY ;;
  openai)     KEY_VAR=OPENAI_API_KEY ;;
  anthropic)  KEY_VAR=ANTHROPIC_API_KEY ;;
  *)          KEY_VAR="${MODEL_API_KEY_VAR:?set MODEL_API_KEY_VAR for provider '$PROVIDER'}" ;;
esac
: "${!KEY_VAR:?export $KEY_VAR in your shell first (never write it into files / chat)}"

kubectl -n kagent create secret generic loop-model-api-key \
  --from-literal=api-key="${!KEY_VAR}" \
  --dry-run=client -o yaml | kubectl apply -f -

envsubst < "$MANIFEST" | kubectl apply -f -
echo "applied ModelConfig loop-model (provider=$PROVIDER)"
kubectl -n kagent get modelconfig loop-model
