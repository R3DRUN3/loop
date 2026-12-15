#!/usr/bin/env bash
# usage: scripts/stop-task.sh [--reason TEXT] <TID> [TID ...]
#        scripts/stop-task.sh [--reason TEXT] --all
#   Stop one or more running tasks. For each task it:
#     1. sets the task status to 'stopped' -> the engine's loop exits on its next poll, stops
#        claiming intents, cancels its in-flight worker calls and does not wake the planner again;
#     2. marks every pending/running intent 'failed' -> their leases die at once, so a remote
#        worker that is still mid-turn is refused by graphd and the tool servers (no more tool
#        calls, no more writes) instead of running on until its lease expires.
#   Findings and facts already recorded are kept; the report stays available.
#
#   --all         stop every task whose status is 'running'.
#   --reason T    summary stored on the task (default: "stopped by operator").
#
#   Runs its own port-forward on $LOOP_PF_PORT (default 18083).
#
# examples:
#   scripts/stop-task.sh task_9b6b6e5421
#   scripts/stop-task.sh --reason "wrong scope" task_9b6b6e5421
#   scripts/stop-task.sh --all
set -euo pipefail

REASON="stopped by operator"; ALL=0; TIDS=()
die() { echo "stop-task.sh: $*" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --reason) REASON="${2:?--reason needs a value}"; shift 2 ;;
    --reason=*) REASON="${1#*=}"; shift ;;
    --all) ALL=1; shift ;;
    --) shift; TIDS+=("$@"); break ;;
    --*) die "unknown flag $1" ;;
    *) TIDS+=("$1"); shift ;;
  esac
done
[ "$ALL" = 1 ] && [ ${#TIDS[@]} -gt 0 ] && die "give task ids or --all, not both"
[ "$ALL" = 1 ] || [ ${#TIDS[@]} -gt 0 ] || die "task id required (or --all)"

PORT="${LOOP_PF_PORT:-18083}"
kubectl -n kagent port-forward svc/graphd "$PORT":8080 >/dev/null 2>&1 & PF=$!; trap 'kill $PF 2>/dev/null' EXIT
sleep 2
# control API needs HTTP Basic auth (loop-api-auth Secret); empty password => API is open
AU=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' 2>/dev/null | base64 -d || true)
AP=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true)
AUTH=(); [ -n "$AP" ] && AUTH=(-u "$AU:$AP")
B="localhost:$PORT/api"

code=$(curl -s -o /dev/null -w '%{http_code}' "${AUTH[@]}" "$B/tasks?status=running")
case "$code" in
  200) ;;
  000) die "cannot reach graphd on port $PORT (port-forward down?)";;
  401) die "unauthorized: check the loop-api-auth secret";;
  *)   die "unexpected HTTP $code from $B/tasks";;
esac

if [ "$ALL" = 1 ]; then
  mapfile -t TIDS < <(curl -s "${AUTH[@]}" "$B/tasks?status=running" \
    | python3 -c 'import json,sys; [print(t["id"]) for t in json.load(sys.stdin)]')
  [ ${#TIDS[@]} -gt 0 ] || { echo "no running tasks"; exit 0; }
fi

json_body() { python3 -c 'import json,sys; print(json.dumps(dict(zip(sys.argv[1::2], sys.argv[2::2]))))' "$@"; }

rc=0
for TID in "${TIDS[@]}"; do
  state=$(curl -s -w '\n%{http_code}' "${AUTH[@]}" "$B/tasks/$TID/state")
  scode=${state##*$'\n'}; state=${state%$'\n'*}
  if [ "$scode" != 200 ]; then echo "$TID: no such task (HTTP $scode)" >&2; rc=1; continue; fi
  status=$(printf '%s' "$state" | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')
  if [ "$status" != running ]; then echo "$TID: already $status, nothing to stop"; continue; fi

  # 1. task first, so the engine stops claiming before we fail the open intents
  curl -sf "${AUTH[@]}" "$B/tasks/$TID/status" -d "$(json_body status stopped summary "$REASON")" >/dev/null \
    || { echo "$TID: failed to set status" >&2; rc=1; continue; }

  # 2. fail every open intent: kills its lease, so in-flight workers lose tool/write access now
  mapfile -t IIDS < <(curl -s "${AUTH[@]}" "$B/tasks/$TID/graph" | python3 -c '
import json,sys
for n in json.load(sys.stdin)["nodes"]:
    if n["type"]=="intent" and n["status"] in ("pending","running"): print(n["id"])')
  n=0
  for IID in "${IIDS[@]}"; do
    curl -sf "${AUTH[@]}" "$B/intents/$IID" -d "$(json_body status failed summary "task stopped: $REASON")" >/dev/null \
      && n=$((n+1)) || echo "$TID: could not fail intent $IID" >&2
  done
  echo "$TID: stopped ($n open intent(s) cancelled)"
done
exit $rc
