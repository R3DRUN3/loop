#!/usr/bin/env bash
# usage: scripts/run-task.sh "goal text" ["brief"]   -> creates task, follows it, prints the report
set -euo pipefail
GOAL="${1:?goal}"; BRIEF="${2:-}"
kubectl -n kagent port-forward svc/graphd 18080:8080 >/dev/null 2>&1 & PF=$!; trap 'kill $PF' EXIT; sleep 2
TID=$(curl -s localhost:18080/api/tasks -d "$(python3 -c 'import json,sys;print(json.dumps({"goal":sys.argv[1],"brief":sys.argv[2]}))' "$GOAL" "$BRIEF")" | python3 -c 'import json,sys;print(json.load(sys.stdin)["task_id"])')
echo "task: $TID"
while :; do s=$(curl -s localhost:18080/api/tasks/$TID/state); echo "$s"; case "$s" in *'"status":"running"'*) sleep 10;; *) break;; esac; done
curl -s localhost:18080/api/tasks/$TID/report
