#!/usr/bin/env bash
# usage: scripts/run-task.sh [--brief TEXT] [--seeds "k:v ..."] [--scope "t ..."] "goal text"
#   -> creates a task, follows it, prints the report. The goal is the single positional argument;
#      everything else is an optional named flag (order-independent, --flag VALUE or --flag=VALUE).
#
#   --brief   extra context handed to the planner.
#   --seeds   space/comma-separated 'kind:key' assets (e.g. "host:demo.example.com
#             url:https://demo.example.com/app") that seed the asset graph so the inventory is
#             anchored from the start. A task always begins with one recon/survey intent regardless.
#   --scope   space/comma-separated authorized targets (hosts, '*.wildcards', IPs or CIDRs, e.g.
#             "demo.example.com *.staging.example.com 203.0.113.0/24") that restrict every tool to
#             those targets. Omit it (the default) for no restriction beyond loop's external-only rule.
#
# examples:
#   scripts/run-task.sh "assess https://demo.example.com"
#   scripts/run-task.sh --scope "demo.example.com *.demo.example.com" "assess https://demo.example.com"
set -euo pipefail

BRIEF=""; SEEDS=""; SCOPE=""; GOAL=""
die() { echo "run-task.sh: $*" >&2; exit 2; }
# accept "--flag value" and "--flag=value"; the first bare argument is the goal
while [ $# -gt 0 ]; do
  case "$1" in
    --brief) BRIEF="${2:?--brief needs a value}"; shift 2 ;;
    --brief=*) BRIEF="${1#*=}"; shift ;;
    --seeds) SEEDS="${2:?--seeds needs a value}"; shift 2 ;;
    --seeds=*) SEEDS="${1#*=}"; shift ;;
    --scope) SCOPE="${2:?--scope needs a value}"; shift 2 ;;
    --scope=*) SCOPE="${1#*=}"; shift ;;
    --) shift; [ -z "$GOAL" ] && { GOAL="${1:-}"; shift || true; } ;;
    --*) die "unknown flag $1" ;;
    *) [ -z "$GOAL" ] || die "unexpected extra argument $1 (quote the goal?)"; GOAL="$1"; shift ;;
  esac
done
[ -n "$GOAL" ] || die "goal required (the positional argument)"

kubectl -n kagent port-forward svc/graphd 18080:8080 >/dev/null 2>&1 & PF=$!; trap 'kill $PF' EXIT; sleep 2
# control API needs HTTP Basic auth (loop-api-auth Secret); empty password => API is open
AU=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.user}' 2>/dev/null | base64 -d || true)
AP=$(kubectl -n kagent get secret loop-api-auth -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true)
AUTH=(); [ -n "$AP" ] && AUTH=(-u "$AU:$AP")
TID=$(curl -s "${AUTH[@]}" localhost:18080/api/tasks -d "$(python3 -c 'import json,sys,re
b={"goal":sys.argv[1],"brief":sys.argv[2]}
s=[x for x in re.split(r"[\s,]+", sys.argv[3]) if x]
if s: b["seed_assets"]=s
t=[x for x in re.split(r"[\s,]+", sys.argv[4]) if x]
if t: b["targets"]=t
print(json.dumps(b))' "$GOAL" "$BRIEF" "$SEEDS" "$SCOPE")" | python3 -c 'import json,sys;print(json.load(sys.stdin)["task_id"])')
echo "task: $TID"
while :; do s=$(curl -s "${AUTH[@]}" localhost:18080/api/tasks/$TID/state); echo "$s"; case "$s" in *'"status":"running"'*) sleep 10;; *) break;; esac; done

# Final result. The markdown report embeds raw evidence bytes (binary-ish) and would trip curl's
# "Binary output can mess up your terminal" guard, printing nothing. So print the terminal-safe JSON
# report (?format=json) as a findings table, and save the full markdown report to a file.
REPORT="loop-report-$TID.md"
curl -s "${AUTH[@]}" "localhost:18080/api/tasks/$TID/report?format=json" | python3 -c '
import json,sys
d=json.load(sys.stdin)
t,c,cov=d["task"],d["counts"],d["coverage"]
print()
print("== {} (verdict: {}) ==".format(t["status"].upper(), t["verdict"] or "n/a"))
print("intents: {} done, {} failed | coverage: {}/{} | tokens: {}".format(
    c["intents_done"], c["intents_failed"], cov["tested"], cov["total"], c["tokens_used"]))
if d.get("summary"): print("\n"+d["summary"])
print("\n== findings ({}) ==".format(len(d["findings"])))
for f in d["findings"]:
    assets=", ".join(f["assets"]) or "-"
    print("{:8} | {:10} | {}/{} grounded | {}  ({})".format(
        f["severity"].upper(), f["status"], f["grounded_count"], f["evidence_count"], f["title"], assets))
' || echo "(could not render findings; try: curl -s ... /api/tasks/$TID/report?format=json)"
curl -s "${AUTH[@]}" "localhost:18080/api/tasks/$TID/report" -o "$REPORT"
echo
echo "full report (with evidence) saved to: $REPORT"
