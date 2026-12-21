#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

BIND_HOST="${AGENTCHATTR_HOST:-0.0.0.0}"
PORT="${AGENTCHATTR_PORT:-8300}"
JOIN_TOKEN="${AGENTCHATTR_JOIN_TOKEN:-}"

if [ ! -x ".venv/bin/python" ]; then
  echo "Creating virtual environment (.venv)..."
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi

EXTRA_ARGS=(--host "$BIND_HOST" --port "$PORT" --allow-network)
if [ -n "$JOIN_TOKEN" ]; then
  EXTRA_ARGS+=(--join-token "$JOIN_TOKEN")
fi

exec .venv/bin/python run.py "${EXTRA_ARGS[@]}" "$@"
