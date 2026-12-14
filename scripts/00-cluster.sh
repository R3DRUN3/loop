#!/usr/bin/env bash
# Recreate the k3d cluster on k3s >= 1.37 (your current v1.35 is too old for kagent 1.0).
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a
AGENTS=1
k3d cluster delete "$CLUSTER" 2>/dev/null || true

# The kagent Agent Substrate composes actor rootfs under /var/lib/ate, which means
# creating overlay *whiteout device nodes* (mknod). k3d node roots are overlayfs, and
# overlay refuses mknod -> golden actor build fails with
#   "creating whiteout ...: mknodat: operation not permitted" (agents stay Ready=False,
#   reason GoldenActorCrashed). Back /var/lib/ate with tmpfs (which supports mknod).
#
# Use a tmpfs-typed *Docker volume* per node (not an in-container `mount`): Docker
# mounts it at every container start, BEFORE k3s runs, so the cluster survives
# `k3d cluster stop/start` and host reboots. (An in-container mount is lost on stop;
# the substrate then comes back on overlay and kagent breaks.) The tmpfs starts
# empty on each boot, exactly like a fresh cluster; the substrate rebuilds its
# golden actors. One volume per node: a shared one would mix the nodes' state.
vols=(server-0); vflags=()
for i in $(seq 0 $((AGENTS-1))); do vols+=("agent-$i"); done
for n in "${vols[@]}"; do
  v="k3d-${CLUSTER}-ate-${n}"
  docker volume rm -f "$v" >/dev/null 2>&1 || true
  docker volume create --driver local --opt type=tmpfs --opt device=tmpfs \
    --opt o=size="${ATE_TMPFS_SIZE:-6g}" "$v" >/dev/null
  vflags+=(-v "${v}:/var/lib/ate@${n/-/:}")
done

k3d cluster create "$CLUSTER" --image "$K3S_IMAGE" --agents "$AGENTS" "${vflags[@]}" --wait

for node in $(docker ps --format '{{.Names}}' | grep -E "^k3d-${CLUSTER}-(server|agent)-[0-9]+$"); do
  docker exec "$node" sh -c 'grep -q " /var/lib/ate tmpfs " /proc/mounts' \
    && echo "tmpfs at /var/lib/ate on $node" \
    || { echo "/var/lib/ate is not tmpfs on $node"; exit 1; }
done

kubectl get nodes -o wide
v=$(kubectl version -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["serverVersion"]["minor"].rstrip("+"))')
[ "$v" -ge 37 ] || { echo "server minor=$v < 37: kagent 1.0 will not work"; exit 1; }
