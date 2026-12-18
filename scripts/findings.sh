#!/usr/bin/env bash
# usage: scripts/findings.sh [--interval N] [--once] <TID>
#   Tail the findings of a task as they land, live. Uses the /api/tasks/{tid}/findings endpoint,
#   which returns structured JSON (no raw evidence bytes), so it prints cleanly to a terminal --
#   unlike /report, whose embedded evidence trips curl's binary-output guard.
#
#   --interval N  seconds between polls (default 10).
#   --once        print the current findings table once and exit (no polling).
#
#   Runs its own port-forward on $LOOP_PF_PORT (default 18081) so it does not clash with
#   run-task.sh's 18080. Stops on its own when the task reaches a terminal state; Ctrl-C any time.
#
# examples:
#   scripts/findings.sh task_9b6b6e5421
#   scripts/findings.sh --once task_9b6b6e5421
#   scripts/findings.sh --interval 5 task_9b6b6e5421
set -euo pipefail

INTERVAL=10; ONCE=0; TID=""
die() { echo "findings.sh: $*" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --interval) INTERVAL="${2:?--interval needs a value}"; shift 2 ;;
    --interval=*) INTERVAL="${1#*=}"; shift ;;
    --once) ONCE=1; shift ;;
    --) shift; [ -z "$TID" ] && { TID="${1:-}"; shift || true; } ;;
    --*) die "unknown flag $1" ;;
    *) [ -z "$TID" ] || die "unexpected extra argument $1"; TID="$1"; shift ;;
  esac
done
[ -n "$TID" ] || die "task id required (the positional argument)"

PORT="${LOOP_PF_PORT:-18081}"
kubectl -n kagent port-forward svc/graphd "$PORT":8080 >/dev/null 2>&1 & PF=$!; trap 'kill $PF 2>/dev/null' EXIT
sleep 2
# control API needs HTTP Basic auth (loop-api-auth Secret); empty password => API is open
AU=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' 2>/dev/null | base64 -d || true)
AP=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true)
AUTH=(); [ -n "$AP" ] && AUTH=(-u "$AU:$AP")

BASE="localhost:$PORT/api/tasks/$TID"
# sanity: resolve the task up front so a bad id / dead forward fails loudly instead of silently
code=$(curl -s -o /dev/null -w '%{http_code}' "${AUTH[@]}" "$BASE/findings")
case "$code" in
  200) ;;
  000) die "cannot reach graphd on port $PORT (port-forward down?)";;
  401) die "unauthorized: check the loop-api-auth secret";;
  404) die "no such task: $TID";;
  *)   die "unexpected HTTP $code from $BASE/findings";;
esac

render_new() {  # stdin: findings json ; arg1: path to seen-ids file ; prints only unseen findings
  python3 -c '
import json,sys,time
seen_path=sys.argv[1]
try: seen=set(open(seen_path).read().split())
except FileNotFoundError: seen=set()
d=json.load(sys.stdin)
for f in d["findings"]:
    key=f["id"]+":"+f["status"]  # print again when the verifier rules
    if key in seen: continue
    assets=", ".join(f["assets"]) or "-"
    print("[{}] {:8} | {:12} | {}/{} grounded | {}  ({})".format(
        time.strftime("%H:%M:%S"), f["severity"].upper(), f["status"],
        f["grounded_count"], f["evidence_count"], f["title"], assets))
    seen.add(key)
open(seen_path,"w").write("\n".join(sorted(seen)))
' "$1"
}
summary() {  # stdin: findings json
  python3 -c '
import json,sys
d=json.load(sys.stdin)
order={s:i for i,s in enumerate(["critical","high","medium","low","info"])}
bs=sorted(d.get("by_severity",{}).items(), key=lambda kv: order.get(kv[0],99))
parts=", ".join("{} {}".format(v,k) for k,v in bs) or "none"
st=", ".join("{} {}".format(v,k) for k,v in sorted(d.get("by_status",{}).items())) or "none"
print("- {} finding(s): {} | {}".format(d["count"], parts, st))
'
}

SEEN=$(mktemp)
trap 'kill $PF 2>/dev/null; rm -f "$SEEN"' EXIT

if [ "$ONCE" = 1 ]; then
  json=$(curl -s "${AUTH[@]}" "$BASE/findings")
  printf '%s' "$json" | render_new "$SEEN"
  printf '%s' "$json" | summary
  exit 0
fi

echo "tailing findings for $TID (every ${INTERVAL}s; Ctrl-C to stop)"
while :; do
  json=$(curl -s "${AUTH[@]}" "$BASE/findings")
  printf '%s' "$json" | render_new "$SEEN"
  state=$(curl -s "${AUTH[@]}" "$BASE/state" || true)
  case "$state" in
    *'"status":"running"'*) sleep "$INTERVAL" ;;
    *) printf '%s' "$json" | summary
       echo "task state: $state"
       break ;;
  esac
done
