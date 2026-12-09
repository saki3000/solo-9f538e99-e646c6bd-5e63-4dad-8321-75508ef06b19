#!/usr/bin/env bash
# Start the service locally (same command Docker uses) and run the demo.
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -I qcdiag.py --port 8099 --quiet "$@" &
pid=$!
trap 'kill $pid 2>/dev/null || true' EXIT

for _ in $(seq 1 20); do
  if curl -sf http://127.0.0.1:8099/health >/dev/null 2>&1; then break; fi
  sleep 0.1
done

./scripts/demo.sh http://127.0.0.1:8099
