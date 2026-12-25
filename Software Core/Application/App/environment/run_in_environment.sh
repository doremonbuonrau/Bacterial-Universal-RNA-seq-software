#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
APP_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
MINIFORGE_DIR="$HOME/.local/share/prok-rnaseq/miniforge3"

if [[ $# -lt 1 ]]; then
  echo "Usage: run_in_environment.sh PROJECT_CONFIG.json [--dry-run]" >&2
  exit 2
fi
if [[ ! -x "$MINIFORGE_DIR/bin/conda" ]]; then
  echo "ERROR: analysis environment is missing. Run setup_linux.sh first." >&2
  exit 2
fi

CONFIG=$1
shift
ENV_PREFIX="$MINIFORGE_DIR/envs/prok-rnaseq"
if [[ -f "$HOME/.local/share/prok-rnaseq/package-maintenance/active.json" ]]; then
  ENV_PREFIX=$("$HOME/.local/share/prok-rnaseq/miniforge3/envs/prok-rnaseq/bin/python" -I -B "$HOME/.local/share/prok-rnaseq/package-maintenance/worker.py" prefix --name prok-rnaseq)
fi
exec "$MINIFORGE_DIR/bin/conda" run --no-capture-output -p "$ENV_PREFIX" \
  python "$APP_DIR/backend/scripts/run_pipeline.py" --config "$CONFIG" "$@"
