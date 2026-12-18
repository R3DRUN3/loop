#!/usr/bin/env bash
# usage: scripts/attach.sh [--report FILE] <TID>
#   Re-follow a task that run-task.sh already started (that command only follows the task it
#   created; this one attaches to any task id). Polls the task state until it reaches a terminal
#   state, then prints the structured findings table and saves the full markdown report to a file.
#
#   --report FILE  where to save the full report (default: ./loop-report-<TID>.md). The report
#                  embeds raw evidence bytes, so it is written to a file rather than the terminal,
#                  where curl's binary-output guard would otherwise refuse to print it.
#
#   Runs its own port-forward on $LOOP_PF_PORT (default 18082). Ctrl-C any time.
#
# examples:
#   scripts/attach.sh task_9b6b6e5421
#   scripts/attach.sh --report /tmp/report.md task_9b6b6e5421
set -euo pipefail

REPORT=""; TID=""
die() { echo "attach.sh: $*" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --report) REPORT="${2:?--report needs a value}"; shift 2 ;;
    --report=*) REPORT="${1#*=}"; shift ;;
    --) shift; [ -z "$TID" ] && { TID="${1:-}"; shift || true; } ;;
    --*) die "unknown flag $1" ;;
    *) [ -z "$TID" ] || die "unexpected extra argument $1"; TID="$1"; shift ;;
  esac
done
[ -n "$TID" ] || die "task id required (the positional argument)"
[ -n "$REPORT" ] || REPORT="loop-report-$TID.md"

PORT="${LOOP_PF_PORT:-18082}"
kubectl -n kagent port-forward svc/graphd "$PORT":8080 >/dev/null 2>&1 & PF=$!; trap 'kill $PF 2>/dev/null' EXIT
sleep 2
# control API needs HTTP Basic auth (loop-api-auth Secret); empty password => API is open
AU=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' 2>/dev/null | base64 -d || true)
AP=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true)
AUTH=(); [ -n "$AP" ] && AUTH=(-u "$AU:$AP")

BASE="localhost:$PORT/api/tasks/$TID"
# sanity: resolve the task up front so a bad id / dead forward fails loudly instead of silently
code=$(curl -s -o /dev/null -w '%{http_code}' "${AUTH[@]}" "$BASE/state")
case "$code" in
  200) ;;
  000) die "cannot reach graphd on port $PORT (port-forward down?)";;
  401) die "unauthorized: check the loop-api-auth secret";;
  404) die "no such task: $TID";;
  *)   die "unexpected HTTP $code from $BASE/state";;
esac

echo "attached to $TID (Ctrl-C to detach)"
while :; do
  s=$(curl -s "${AUTH[@]}" "$BASE/state"); echo "$s"
  case "$s" in *'"status":"running"'*) sleep 10 ;; *) break ;; esac
done

echo
echo "== findings =="
curl -s "${AUTH[@]}" "$BASE/findings" | python3 -c '
import json,sys
d=json.load(sys.stdin)
for f in d["findings"]:
    assets=", ".join(f["assets"]) or "-"
    print("{:8} | {:12} | {}/{} grounded | {}  ({})".format(
        f["severity"].upper(), f["status"], f["grounded_count"],
        f["evidence_count"], f["title"], assets))
order={s:i for i,s in enumerate(["critical","high","medium","low","info"])}
bs=sorted(d.get("by_severity",{}).items(), key=lambda kv: order.get(kv[0],99))
parts=", ".join("{} {}".format(v,k) for k,v in bs) or "none"
st=", ".join("{} {}".format(v,k) for k,v in sorted(d.get("by_status",{}).items())) or "none"
print("- {} finding(s): {} | {}".format(d["count"], parts, st))
'
curl -s "${AUTH[@]}" "$BASE/report" -o "$REPORT"
echo
echo "full report (with evidence) saved to: $REPORT"
