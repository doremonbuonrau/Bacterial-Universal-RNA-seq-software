#!/usr/bin/env bash
set -Eeuo pipefail
export TERM=dumb
export NO_COLOR=1
# Conda documents quiet mode as disabling progress bars and other routine
# output. Set it both as a command option and an environment configuration so
# older Miniforge/Conda builds in the shared Linux environment behave consistently.
export CONDA_QUIET=true
export CONDA_NUMBER_CHANNEL_NOTICES=0
export CONDA_PROGRESS_BAR=off
export PYTHONUNBUFFERED=1
export PYTHONWARNINGS=ignore
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ENV_NAME="prok-rnaseq-downstream"
CORE_MINIFORGE="$HOME/.local/share/prok-rnaseq/miniforge3"
OPDETECT_MINIFORGE="$HOME/miniforge3"
if [[ -x "$CORE_MINIFORGE/bin/conda" ]]; then
  MINIFORGE_DIR="$CORE_MINIFORGE"
elif [[ -x "$OPDETECT_MINIFORGE/bin/conda" ]]; then
  MINIFORGE_DIR="$OPDETECT_MINIFORGE"
  echo "Using an existing shared Miniforge installation: $MINIFORGE_DIR"
else
  echo "ERROR: No supported Miniforge installation was found in the shared Linux environment." >&2
  echo "Run Application/Maintenance/Install or Repair.bat to prepare the shared Linux environment." >&2
  exit 2
fi
# shellcheck disable=SC1091
source "$MINIFORGE_DIR/etc/profile.d/conda.sh"
ENV_PREFIX="$MINIFORGE_DIR/envs/$ENV_NAME"

# Optional repair never passes through the core env-update/prune operation.
if [[ "${BRA_INSTALL_GO_BINARY_CUT:-0}" == "1" || "${BRA_CHECK_GO_BINARY_CUT:-0}" == "1" || -n "${BRA_RETRY_GO_BINARY_CUT_CONFIG:-}" ]]; then
  [[ -x "$ENV_PREFIX/bin/Rscript" ]] || { echo 'Optional GO renderer: prepare the shared downstream environment first.' >&2; exit 2; }
  source "$SCRIPT_DIR/go_renderer_environment.sh"
  if [[ -n "${BRA_RETRY_GO_BINARY_CUT_CONFIG:-}" ]]; then
    export PATH="$ENV_PREFIX/bin:$PATH"
    exec "$ENV_PREFIX/bin/python" "$SCRIPT_DIR/../Python/interactive_plots.py" go-binary-cut-retry "$BRA_RETRY_GO_BINARY_CUT_CONFIG"
  fi
  if [[ "${BRA_INSTALL_GO_BINARY_CUT:-0}" == "1" ]]; then
    renderer_helper="$SCRIPT_DIR/../R/install_go_renderer.R"
    renderer_core_before=$("$ENV_PREFIX/bin/Rscript" "$renderer_helper" core)
    if "$ENV_PREFIX/bin/Rscript" "$renderer_helper" ready; then
      echo 'Optional GO renderer already usable; no package transaction required.'
      "$ENV_PREFIX/bin/Rscript" "$renderer_helper" check
      exit 0
    fi
    renderer_r_version=$("$ENV_PREFIX/bin/Rscript" -e 'cat(as.character(getRversion()))')
    renderer_bioc=$("$ENV_PREFIX/bin/Rscript" "$renderer_helper" release)
    case "$renderer_bioc" in
      3.19) renderer_simplify='1.14.*'; renderer_heatmap='2.20.*' ;;
      3.20) renderer_simplify='2.0.*'; renderer_heatmap='2.22.*' ;;
      *) echo 'Optional renderer: no verified compatible release; no migration.' >&2; exit 2 ;;
    esac
    renderer_packages=("r-base=$renderer_r_version")
    read -r -a renderer_missing <<< "$("$ENV_PREFIX/bin/Rscript" "$renderer_helper" missing)"
    for renderer_package in "${renderer_missing[@]}"; do
      case "$renderer_package" in
        simplifyEnrichment) renderer_packages+=("bioconductor-simplifyenrichment=$renderer_simplify") ;;
        ComplexHeatmap) renderer_packages+=("bioconductor-complexheatmap=$renderer_heatmap") ;;
        circlize) renderer_packages+=('r-circlize=0.4.*') ;;
      esac
    done
    renderer_plan=$(mktemp)
    trap 'rm -f -- "$renderer_plan"' EXIT
    renderer_additive_install() {
      if conda install --dry-run --json --override-channels -c conda-forge -c bioconda --freeze-installed -p "$ENV_PREFIX" "$@" > "$renderer_plan" &&
        "$ENV_PREFIX/bin/python" -c 'import json,sys; p=json.load(open(sys.argv[1])); changes=p.get("actions",{}).get("UNLINK",[]); sys.exit("Optional repair refused: existing packages would change; using protected R overlay." if changes else 0)' "$renderer_plan"; then
        conda install --quiet --yes --override-channels -c conda-forge -c bioconda --freeze-installed -p "$ENV_PREFIX" "$@"
      else
        "$ENV_PREFIX/bin/python" -c 'import json,sys; p=json.load(open(sys.argv[1])); print("Conda renderer plan:", p.get("message",p.get("error","additive-only audit refused")))' "$renderer_plan"
        return 1
      fi
    }
    if [[ ! -d "$BRA_GO_RENDERER_LIBRARY/BiocManager" ]]; then
      renderer_additive_install "${renderer_packages[@]}" || echo 'Compatible additive Conda renderer unavailable; using BiocManager in the isolated same-runtime R overlay.'
    else
      echo 'Resuming the existing protected renderer overlay; no repeated renderer Conda transaction.'
    fi
    renderer_build_packages=$("$ENV_PREFIX/bin/Rscript" "$renderer_helper" build-packages)
    renderer_rc=0
    if [[ -n "$renderer_build_packages" ]]; then
      # Match the existing runtime ABI in a separate build prefix, never solve against core R.
      renderer_xml_version=$("$ENV_PREFIX/bin/python" -c 'import json,pathlib,sys; rows=[json.loads(p.read_text()) for p in pathlib.Path(sys.argv[1],"conda-meta").glob("libxml2*.json")]; row=next((r for r in rows if r.get("name")=="libxml2-16"),next((r for r in rows if r.get("name")=="libxml2"),None)); print(row["version"] if row else ""); sys.exit(0 if row else "Missing native libxml2 version; no guessed header install")' "$ENV_PREFIX") || renderer_rc=2
      renderer_build_prefix="$BRA_GO_RENDERER_LIBRARY/build-deps/${renderer_xml_version:-unavailable}"
      if [[ "$renderer_rc" -eq 0 && ( ! -x "$renderer_build_prefix/bin/pkg-config" || ! -f "$renderer_build_prefix/lib/libz.so" ) ]]; then
        if [[ -d "$renderer_build_prefix/conda-meta" ]]; then
          conda install --quiet --yes --override-channels -c conda-forge -p "$renderer_build_prefix" "libxml2-devel=$renderer_xml_version" pkg-config zlib || renderer_rc=2
        else
          conda create --quiet --yes --no-default-packages --override-channels -c conda-forge -p "$renderer_build_prefix" "libxml2-devel=$renderer_xml_version" pkg-config zlib || renderer_rc=2
        fi
      fi
      if [[ "$renderer_rc" -eq 0 ]]; then
        export PATH="$renderer_build_prefix/bin:$PATH"
        export PKG_CONFIG_PATH="$renderer_build_prefix/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
        [[ $("$renderer_build_prefix/bin/pkg-config" --modversion libxml-2.0) == "$renderer_xml_version" ]] || renderer_rc=2
      fi
      if [[ "$renderer_rc" -ne 0 ]]; then
        echo 'OPTIONAL RENDERER UNAVAILABLE: matching isolated libxml2 build headers unavailable. No further downloads; core environment unchanged.' >&2
        renderer_rc=2
      fi
    fi
    if [[ "$renderer_rc" -eq 0 ]]; then "$ENV_PREFIX/bin/Rscript" "$renderer_helper" install || renderer_rc=$?; fi
    renderer_core_after=$("$ENV_PREFIX/bin/Rscript" "$renderer_helper" core)
    [[ "$renderer_core_before" == "$renderer_core_after" ]] || { echo 'ERROR: core R/package audit changed; no further maintenance attempted.' >&2; exit 2; }
    echo 'Protected core R/package versions and base paths unchanged.'
    if [[ "$renderer_rc" -ne 0 ]]; then "$ENV_PREFIX/bin/Rscript" "$renderer_helper" check; exit "$renderer_rc"; fi
  fi
  "$ENV_PREFIX/bin/Rscript" "$SCRIPT_DIR/../R/install_go_renderer.R" check
  exit 0
fi

# A cancelled first installation can leave an incomplete prefix. Remove only
# that dedicated incomplete prefix; downloaded package archives remain cached
# and are reused on the next attempt.
if [[ -d "$ENV_PREFIX" && ! -d "$ENV_PREFIX/conda-meta" ]]; then
  echo "Removing an incomplete downstream environment prefix before resuming..."
  rm -rf -- "$ENV_PREFIX"
fi

if [[ -d "$ENV_PREFIX/conda-meta" ]]; then
  echo "Updating or resuming the shared analysis environment..."
  conda env update --quiet -p "$ENV_PREFIX" -f "$SCRIPT_DIR/environment-downstream.yml" --prune
else
  echo "Creating the shared analysis environment..."
  conda env create --quiet -p "$ENV_PREFIX" -f "$SCRIPT_DIR/environment-downstream.yml"
fi

echo "Installing the additive enrichit engine..."
source "$SCRIPT_DIR/go_renderer_environment.sh"
mkdir -p "$BRA_ENRICHMENT_LIBRARY"
conda run -p "$ENV_PREFIX" Rscript "$SCRIPT_DIR/../R/install_enrichit.R" "$BRA_ENRICHMENT_LIBRARY"
echo "Checking required R and Python packages..."
source "$SCRIPT_DIR/go_renderer_environment.sh"
conda run -p "$ENV_PREFIX" Rscript -e 'pkgs <- c("DESeq2","edgeR","limma","clusterProfiler","GOSemSim","fgsea","topGO","WGCNA","CEMiTool","GENIE3","doRNG","jsonlite","gson"); ok <- vapply(pkgs, function(p) suppressPackageStartupMessages(requireNamespace(p, quietly=TRUE)), logical(1)); miss <- pkgs[!ok]; if(length(miss)) stop(paste("Missing:", paste(miss, collapse=", "))); cat("R packages OK\n")'
conda run -p "$ENV_PREFIX" python -c 'import cairosvg, networkx, numpy, openpyxl, pandas, plotly, requests, scipy; from PIL import Image; print("Python packages OK")'
conda run -p "$ENV_PREFIX" diamond version
printf '%s\n' "ready" > "$SCRIPT_DIR/.downstream_ready"
echo "Shared analysis environment is ready."
