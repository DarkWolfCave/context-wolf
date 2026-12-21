#!/bin/bash
# Embedding Worker Setup
#
# Installs the worker's dependencies from the project's lock file (exact,
# reviewed versions - no open version ranges) and downloads the ONNX model.
# The worker then runs as `uv run cm-embed ...` from the repository, which is
# also what cron_embed.sh uses.
set -eo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "=== Embedding Worker Setup ==="

if ! command -v uv &> /dev/null; then
    echo "❌ uv not found - run ../setup.sh first (it installs uv)."
    exit 1
fi

cd "$PROJECT_DIR"

echo "Installing dependencies (locked)..."
uv sync --locked --extra embeddings 2>&1 | tail -3

echo "Downloading the model and configuring the schedule..."
uv run --locked cm-embed setup

echo ""
echo "=== Verification ==="
uv run --locked cm-embed embed "test" > /dev/null && echo "Worker: OK" || echo "Worker: FAILED"

echo ""
echo "=== Setup Complete ==="
echo "Run manually: cd $PROJECT_DIR && uv run --locked cm-embed batch"
