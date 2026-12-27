#!/usr/bin/env bash
# Single-command launch for VoxEval.
set -euo pipefail

cd "$(dirname "$0")"

if [[ ! -f .env ]]; then
  echo "VoxEval: .env not found. Copy .env.example to .env and set GOOGLE_API_KEY." >&2
  exit 1
fi

if ! grep -Eq '^GOOGLE_API_KEY=.+' .env; then
  echo "VoxEval: GOOGLE_API_KEY is empty in .env (required for rubric planning)." >&2
  exit 1
fi

if [[ ! -d .venv ]]; then
  echo "VoxEval: .venv not found. Run 'uv sync' first." >&2
  exit 1
fi

HOST="${VOXEVAL_HOST:-127.0.0.1}"
PORT="${VOXEVAL_PORT:-7860}"

echo "VoxEval: starting on http://${HOST}:${PORT}/setup"
exec env PYTHONPATH=. .venv/bin/uvicorn src.main:app --host "$HOST" --port "$PORT"
