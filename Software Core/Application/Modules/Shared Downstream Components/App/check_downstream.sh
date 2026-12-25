#!/usr/bin/env bash
set -Eeuo pipefail
ENV_NAME="prok-rnaseq-downstream"
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ "${BRA_BUNDLED_RUNTIME:-0}" == "1" ]]; then
  ENV_PREFIX="/home/bra/bra-build/envs/$ENV_NAME"
  if [[ ! -x "$ENV_PREFIX/bin/python" || ! -x "$ENV_PREFIX/bin/Rscript" ]]; then
    echo "MISSING: frozen bundled downstream runtime; select a verified runtime image"
    exit 2
  fi
  CHECK=(env "PATH=$ENV_PREFIX/bin:$PATH" "CONDA_PREFIX=$ENV_PREFIX")
  REPAIR_HINT="Select a verified bundled runtime image; no packages will be installed automatically."
else
  CORE_MINIFORGE="$HOME/.local/share/prok-rnaseq/miniforge3"
  OPDETECT_MINIFORGE="$HOME/miniforge3"
  if [[ -x "$CORE_MINIFORGE/bin/conda" ]]; then
    MINIFORGE_DIR="$CORE_MINIFORGE"
  elif [[ -x "$OPDETECT_MINIFORGE/bin/conda" ]]; then
    MINIFORGE_DIR="$OPDETECT_MINIFORGE"
    echo "Miniforge source: existing shared installation"
  else
    echo "MISSING: supported Miniforge installation in the shared Linux environment"
    exit 2
  fi
  if ! "$MINIFORGE_DIR/bin/conda" env list | awk '{print $1}' | grep -qx "$ENV_NAME"; then
    echo "MISSING: downstream conda environment"
    exit 2
  fi
  ENV_PREFIX="$MINIFORGE_DIR/envs/$ENV_NAME"
if [[ -f "$HOME/.local/share/prok-rnaseq/package-maintenance/active.json" ]]; then
  ENV_PREFIX=$("$HOME/.local/share/prok-rnaseq/miniforge3/envs/prok-rnaseq/bin/python" -I -B "$HOME/.local/share/prok-rnaseq/package-maintenance/worker.py" prefix --name prok-rnaseq-downstream)
fi

  CHECK=("$MINIFORGE_DIR/bin/conda" run -p "$ENV_PREFIX")
  REPAIR_HINT="Click Install or update to repair the downstream environment."
fi

# One environment supports the complete functional workflow from annotation and
source "$SCRIPT_DIR/go_renderer_environment.sh"
# enrichment through module detection and regulatory-network inference.
if ! "${CHECK[@]}" Rscript -e '
core <- c("DESeq2","edgeR","limma","clusterProfiler","GOSemSim","fgsea","topGO","WGCNA","CEMiTool","GENIE3","doRNG","jsonlite","gson")
ok <- vapply(core, function(p) suppressPackageStartupMessages(requireNamespace(p, quietly=TRUE)), logical(1))
miss <- core[!ok]
if(length(miss)) { cat("MISSING_R_PACKAGES:", paste(miss, collapse=", "), "\n"); quit(status=2) }
cat("Combined enrichment/network R packages: OK\n")
for(p in c("apeglm", "ashr")) {
  available <- requireNamespace(p, quietly=TRUE)
  cat("OPTIONAL DESeq2 shrinkage", p, if(available) as.character(packageVersion(p)) else "not installed; original results remain available", "\n")
}
' ; then
  echo "MISSING: required downstream R package(s). $REPAIR_HINT"
  exit 2
fi

"$ENV_PREFIX/bin/Rscript" "$SCRIPT_DIR/../R/install_go_renderer.R" check || echo 'OPTIONAL GO renderer unavailable; core readiness unchanged.'

if ! "${CHECK[@]}" python -c 'import cairosvg,networkx,numpy,openpyxl,pandas,plotly,requests,scipy; from PIL import Image; print("Python packages: OK")'; then
  echo "MISSING: required downstream Python package(s). $REPAIR_HINT"
  exit 2
fi
if ! "${CHECK[@]}" diamond version; then
  echo "MISSING: DIAMOND. $REPAIR_HINT"
  exit 2
fi
if [[ "${BRA_BUNDLED_RUNTIME:-0}" != "1" && -x "${MINIFORGE_DIR:-}/envs/prok-rnaseq-eggnog/bin/emapper.py" ]]; then
  "$MINIFORGE_DIR/bin/conda" run -n prok-rnaseq-eggnog emapper.py --version || echo 'OPTIONAL eggNOG tool check failed; import mode remains available.'
else
  echo 'OPTIONAL eggNOG-mapper 2.1.13: not installed (ordinary DE/Functional readiness is unaffected).'
fi
if [[ -x "$ENV_PREFIX/bin/rgi" ]]; then
  "${CHECK[@]}" rgi main --version || echo 'OPTIONAL CARD RGI check failed; import remains available.'
else
  echo 'OPTIONAL CARD RGI 6.0.7: not installed (ordinary readiness unaffected; imported RGI evidence supported).'
fi
echo "READY: one combined functional enrichment and co-expression environment"
