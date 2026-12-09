#!/usr/bin/env bash
# Drive a full replay through the HTTP API and print the attributed results.
#
# Usage: ./scripts/demo.sh [base-url]
set -euo pipefail

base="${1:-http://127.0.0.1:8099}"

echo "== health =="
curl -sS "$base/health"
echo

echo "== sample builds =="
curl -sS "$base/samples"
echo

echo "== create replay =="
resp=$(curl -sS -X POST "$base/replays/batch" -H 'Content-Type: application/json' -d '{
  "timeline": [
    {"type": "dispatch", "batch_no": "B001"},
    {"type": "dispatch", "batch_no": "B002"},
    {"type": "complete", "batch_no": "B001"},
    {"type": "swap",     "source": "libqc_grader-v2.so"},
    {"type": "complete", "batch_no": "B002"},
    {"type": "dispatch", "batch_no": "B003"},
    {"type": "complete", "batch_no": "B003"},
    {"type": "dispatch", "batch_no": "B004"},
    {"type": "complete", "batch_no": "B004"}
  ]
}')
echo "$resp"
rid=$(printf '%s' "$resp" | python3 -c 'import json,sys; print(json.load(sys.stdin)["replay_id"])')

echo "== claim 2 at a time =="
while :; do
  out=$(curl -sS -X POST "$base/replays/$rid/claim" -H 'Content-Type: application/json' -d '{"max": 2}')
  printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for r in d["results"]:
    print("  %s: addr=%s build=%s gen=%s late=%s" % (
        r["batch_no"], r["callback_addr"], r["build_id"],
        r["plugin_generation"], r["completed_after_swap"],))
print("  [backlog=%s paused=%s done=%s]" % (d["backlog"], d["paused"], d["done"]))
if d["done"] and not d["backlog"]:
    sys.exit(42)
'
  if [ $? -eq 42 ]; then break; fi
done

echo "== final stats =="
curl -sS "$base/replays/$rid/stats"
echo
