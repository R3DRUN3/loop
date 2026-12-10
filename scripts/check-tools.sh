#!/usr/bin/env bash
# kagent does not validate MCP tool names at bind time. Compare what graphd serves vs. what templates bind.
set -euo pipefail; cd "$(dirname "$0")/.."
. .venv/bin/activate 2>/dev/null || true
python tests/e2e.py 2>&1 | grep -E '^(PASS|FAIL)' | head -1
