#!/usr/bin/env bash
# Recreate the k3d cluster on k3s >= 1.37 (your current v1.35 is too old for kagent 1.0).
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a
k3d cluster delete "$CLUSTER" 2>/dev/null || true
k3d cluster create "$CLUSTER" --image "$K3S_IMAGE" --agents 1 --wait
kubectl get nodes -o wide
v=$(kubectl version -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["serverVersion"]["minor"].rstrip("+"))')
[ "$v" -ge 37 ] || { echo "server minor=$v < 37: kagent 1.0 will not work"; exit 1; }
