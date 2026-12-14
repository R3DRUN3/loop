#!/usr/bin/env bash
# Resume an existing, STOPPED k3d cluster (one 00-cluster.sh created earlier) so loop comes back
# cleanly after `k3d cluster stop` or a host reboot. Unlike 00-cluster.sh this never deletes or
# recreates the cluster or its data; it only:
#   1. starts the cluster,
#   2. re-mounts the /var/lib/ate tmpfs the Agent Substrate needs (a container restart drops it),
#   3. clears pods the restart left 'Unknown'/NodeLost so their controllers reschedule them.
# For a from-scratch build use 00-cluster.sh instead. Usage: scripts/05-resume.sh
set -euo pipefail; cd "$(dirname "$0")/.."; set -a; . ./.env; set +a

echo "== resuming k3d cluster '$CLUSTER' =="
k3d cluster start "$CLUSTER"

# tmpfs at /var/lib/ate (same as 00-cluster.sh): overlay refuses the mknod the substrate needs for
# actor rootfs whiteouts, and a container restart loses the mount, so re-apply it (idempotent).
# See docs/deployment.md.
for node in $(docker ps --format '{{.Names}}' | grep -E "^k3d-${CLUSTER}-(server|agent)-[0-9]+$"); do
  docker exec "$node" sh -c 'mkdir -p /var/lib/ate; mountpoint -q /var/lib/ate || mount -t tmpfs -o size='"${ATE_TMPFS_SIZE:-6g}"' tmpfs /var/lib/ate' \
    && echo "tmpfs mounted at /var/lib/ate on $node" \
    || { echo "failed to mount tmpfs on $node"; exit 1; }
done

echo "== waiting for nodes =="
kubectl wait --for=condition=Ready nodes --all --timeout=120s

# A node restart can leave pods stuck 'Unknown' (status.reason NodeLost) with no IP; their
# controllers won't replace them until the stale pod is removed. Force-delete those so graphd, the
# engine, the tool servers and kagent's control plane reschedule onto the live node.
stale=$(kubectl get pods -A -o json | python3 -c '
import json,sys
for p in json.load(sys.stdin)["items"]:
    st=p.get("status",{})
    if st.get("reason")=="NodeLost" or st.get("phase")=="Unknown":
        print(p["metadata"]["namespace"], p["metadata"]["name"])
')
if [ -n "$stale" ]; then
  echo "== clearing orphaned pods left by the restart =="
  printf '%s\n' "$stale" | while read -r ns name; do
    [ -n "${name:-}" ] && kubectl -n "$ns" delete pod "$name" --grace-period=0 --force 2>/dev/null || true
  done
else
  echo "no orphaned pods to clear"
fi

echo
echo "resumed. check readiness with:"
echo "  kubectl -n kagent get agents   # both Ready=True?"
echo "  kubectl -n kagent get pods"
