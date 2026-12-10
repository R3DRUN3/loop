#!/usr/bin/env bash
# usage: scripts/run-task.sh "goal text" ["brief"] ["seed-asset ..."]
#   -> creates task, follows it, prints the report.
# Seed assets (optional 3rd arg, space/comma-separated 'kind:key', e.g. "host:demo.example.com
# url:https://demo.example.com/app") seed the asset graph so the inventory is anchored from the
# start. A task always begins with one recon/survey intent unless you POST {"seed": false}.
set -euo pipefail
GOAL="${1:?goal}"; BRIEF="${2:-}"; SEEDS="${3:-}"
kubectl -n kagent port-forward svc/graphd 18080:8080 >/dev/null 2>&1 & PF=$!; trap 'kill $PF' EXIT; sleep 2
# control API needs HTTP Basic auth (loop-api-auth Secret); empty password => API is open
AU=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' 2>/dev/null | base64 -d || true)
AP=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true)
AUTH=(); [ -n "$AP" ] && AUTH=(-u "$AU:$AP")
TID=$(curl -s "${AUTH[@]}" localhost:18080/api/tasks -d "$(python3 -c 'import json,sys,re
b={"goal":sys.argv[1],"brief":sys.argv[2]}
s=[x for x in re.split(r"[\s,]+", sys.argv[3]) if x]
if s: b["seed_assets"]=s
print(json.dumps(b))' "$GOAL" "$BRIEF" "$SEEDS")" | python3 -c 'import json,sys;print(json.load(sys.stdin)["task_id"])')
echo "task: $TID"
while :; do s=$(curl -s "${AUTH[@]}" localhost:18080/api/tasks/$TID/state); echo "$s"; case "$s" in *'"status":"running"'*) sleep 10;; *) break;; esac; done
curl -s "${AUTH[@]}" localhost:18080/api/tasks/$TID/report
