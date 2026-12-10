#!/usr/bin/env bash
# Recreate the k3d cluster on k3s >= 1.37 (your current v1.35 is too old for kagent 1.0).
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a
k3d cluster delete "$CLUSTER" 2>/dev/null || true
k3d cluster create "$CLUSTER" --image "$K3S_IMAGE" --agents 1 --wait

# The kagent Agent Substrate composes actor rootfs under /var/lib/ate, which means
# creating overlay *whiteout device nodes* (mknod). k3d node roots are overlayfs, and
# overlay refuses mknod -> golden actor build fails with
#   "creating whiteout ...: mknodat: operation not permitted" (agents stay Ready=False,
#   reason GoldenActorCrashed). Back /var/lib/ate with tmpfs (which supports mknod) on
# every cluster node so the substrate can build actors. Size via ATE_TMPFS_SIZE.
for node in $(docker ps --format '{{.Names}}' | grep -E "^k3d-${CLUSTER}-(server|agent)-[0-9]+$"); do
  docker exec "$node" sh -c 'mkdir -p /var/lib/ate; mountpoint -q /var/lib/ate || mount -t tmpfs -o size='"${ATE_TMPFS_SIZE:-6g}"' tmpfs /var/lib/ate' \
    && echo "tmpfs mounted at /var/lib/ate on $node" \
    || { echo "failed to mount tmpfs on $node"; exit 1; }
done

kubectl get nodes -o wide
v=$(kubectl version -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["serverVersion"]["minor"].rstrip("+"))')
[ "$v" -ge 37 ] || { echo "server minor=$v < 37: kagent 1.0 will not work"; exit 1; }
