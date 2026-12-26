#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <agent> <hub-url> [join-token] [machine] [hardware]"
  echo "The join token is needed once for a new machine; the hub remembers its Tailscale address. Then leave it out or give \"\"."
  echo "Example: $0 claude http://100.64.0.10:8300 MY_TOKEN gpu-rtx4090"
  exit 1
fi

AGENT="$1"
HUB_URL="$2"
JOIN_TOKEN="${3:-}"
MACHINE="${4:-$(hostname)}"
HARDWARE="${5:-}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ ! -x ".venv/bin/python" ]; then
  echo "Creating virtual environment (.venv)..."
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi

EXTRA_ARGS=(--hub "$HUB_URL" --machine "$MACHINE")
if [ -n "$JOIN_TOKEN" ]; then
  EXTRA_ARGS+=(--join-token "$JOIN_TOKEN")
fi
if [ -n "$HARDWARE" ]; then
  EXTRA_ARGS+=(--hardware "$HARDWARE")
fi

exec .venv/bin/python wrapper.py "$AGENT" "${EXTRA_ARGS[@]}"
