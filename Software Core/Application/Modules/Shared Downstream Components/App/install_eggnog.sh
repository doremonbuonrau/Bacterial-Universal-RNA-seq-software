#!/usr/bin/env bash
set -Eeuo pipefail
# Explicit optional installation, isolated from the working DE/Functional runtime.
task_conda="$HOME/.local/share/prok-rnaseq/miniforge3/bin/conda"
if [[ ! -x "$task_conda" ]]; then
  task_conda="$HOME/miniforge3/bin/conda"
fi
if [[ ! -x "$task_conda" ]]; then
  echo 'ERROR: install the existing shared runtime first.' >&2
  exit 2
fi
echo 'Optional eggNOG-mapper 2.1.13 / DB 5.0.2. Tool installation only; NO database download.'
echo 'Import legitimate local annotation/taxonomy/DIAMOND databases through the existing Database Library.'
task_action=create
if "$task_conda" env list | awk '{print $1}' | grep -qx prok-rnaseq-eggnog; then
  task_action=install
fi
"$task_conda" "$task_action" -y -n prok-rnaseq-eggnog -c conda-forge -c bioconda --strict-channel-priority \
  'python=3.10' 'eggnog-mapper=2.1.13' diamond
"$task_conda" run -n prok-rnaseq-eggnog emapper.py --version
