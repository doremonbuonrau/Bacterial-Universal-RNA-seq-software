#!/usr/bin/env bash
set -Eeuo pipefail
if [[ $# -ne 2 ]]; then
  echo "Usage: run_downstream.sh MODE CONFIG.json" >&2
  exit 2
fi
MODE=$1
CONFIG=$2
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ROOT_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
source "$SCRIPT_DIR/stage_logging.sh"
begin_stage "Runtime and input preparation"
# Rscript can encode spaces in its synthetic --file= argument on some builds.
# Pass the real helper directory explicitly so installations such as
# "Bacterial RNA Analysis" work without reconstructing the script path in R.
export BACTERIAL_RNA_DOWNSTREAM_R_DIR="$ROOT_DIR/R"
ENV_NAME="prok-rnaseq-downstream"
# Set limits before loading R/BLAS, including the bundled Portable branch.
COMPARISON_R_ENV=(env OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 NUMEXPR_NUM_THREADS=1)
if [[ "${BRA_BUNDLED_RUNTIME:-0}" == "1" ]]; then
  ENV_PREFIX="/home/bra/bra-build/envs/$ENV_NAME"
  if [[ ! -x "$ENV_PREFIX/bin/python" || ! -x "$ENV_PREFIX/bin/Rscript" ]]; then
    echo "ERROR: The frozen bundled downstream runtime is incomplete. Select a verified runtime image; no packages will be installed automatically." >&2
    exit 2
  fi
  CONDA=(env "PATH=$ENV_PREFIX/bin:$PATH" "CONDA_PREFIX=$ENV_PREFIX")
else
  CORE_MINIFORGE="$HOME/.local/share/prok-rnaseq/miniforge3"
  OPDETECT_MINIFORGE="$HOME/miniforge3"
  if [[ -x "$CORE_MINIFORGE/bin/conda" ]]; then
    MINIFORGE_DIR="$CORE_MINIFORGE"
  elif [[ -x "$OPDETECT_MINIFORGE/bin/conda" ]]; then
    MINIFORGE_DIR="$OPDETECT_MINIFORGE"
  else
    echo "ERROR: A supported Miniforge installation is missing from the shared Linux environment." >&2
    exit 2
  fi
  ENV_PREFIX="$MINIFORGE_DIR/envs/$ENV_NAME"
if [[ -f "$HOME/.local/share/prok-rnaseq/package-maintenance/active.json" ]]; then
  ENV_PREFIX=$("$HOME/.local/share/prok-rnaseq/miniforge3/envs/prok-rnaseq/bin/python" -I -B "$HOME/.local/share/prok-rnaseq/package-maintenance/worker.py" prefix --name prok-rnaseq-downstream)
fi
CONDA=("$MINIFORGE_DIR/bin/conda" run --no-capture-output -p "$ENV_PREFIX")
fi
if [[ -x "$ENV_PREFIX/bin/Rscript" ]]; then source "$SCRIPT_DIR/go_renderer_environment.sh"; fi

# A standalone pathway visualization uses existing DE results. It does not load
# R packages, run online GO annotation, or repeat enrichment/network analysis.
if [[ "$MODE" == "pathway_map" ]]; then
  end_stage 0
  run_stage "Standalone pathway visualization" "${CONDA[@]}" python "$ROOT_DIR/Python/kegg_pathway_maps.py" "$CONFIG" --standalone
  exit 0
fi

# GENIE3 parallel execution requires doRNG. Earlier downstream environments could
# contain GENIE3 without that transitive runtime dependency, which caused a late
# failure only after annotation had already completed. Repair this small dependency
# once, before starting an expensive Network job.
if [[ "$MODE" == "network" || "$MODE" == "combined" ]]; then
  if ! "${CONDA[@]}" Rscript -e 'quit(status=ifelse(requireNamespace("doRNG", quietly=TRUE),0,1))' >/dev/null 2>&1; then
    if [[ "${BRA_BUNDLED_RUNTIME:-0}" == "1" ]]; then
      echo "ERROR: doRNG is missing from the frozen bundled runtime. Select a verified runtime image; automatic repair is disabled." >&2
      exit 2
    fi
    echo "One-time Network environment repair: installing missing R package doRNG..."
    if ! "$MINIFORGE_DIR/bin/conda" install --quiet -y -p "$ENV_PREFIX" -c conda-forge r-dorng; then
      echo "WARNING: doRNG could not be installed automatically. GENIE3 will fall back to one CPU core for this run instead of failing."
      echo "WARNING: Use Install or update later to restore parallel GENIE3 execution."
      export BRA_GENIE3_FORCE_SINGLE_CORE=1
    fi
  fi
fi

# NetworkX's sparse spring layout needs SciPy for the larger co-expression
# graphs produced by combined runs. Repair older ready environments before
# expensive annotation/R analysis, and fail early if repair is unavailable.
if [[ "$MODE" == "network" || "$MODE" == "combined" ]]; then
  if ! "${CONDA[@]}" python -c 'import scipy' >/dev/null 2>&1; then
    if [[ "${BRA_BUNDLED_RUNTIME:-0}" == "1" ]]; then
      echo "ERROR: SciPy is missing from the frozen bundled runtime. Select a verified runtime image; automatic repair is disabled." >&2
      exit 2
    fi
    echo "One-time Network environment repair: installing missing SciPy..."
    if ! "$MINIFORGE_DIR/bin/conda" install --quiet -y -p "$ENV_PREFIX" -c conda-forge 'scipy>=1.11'; then
      echo "ERROR: SciPy is required for interactive network plots. Run Install or update to repair the downstream environment before retrying." >&2
      exit 2
    fi
  fi
fi

# The integrated KEGG/STRING coordinator imports the Scientific Expansion
# backend, which uses requests for its REST calls. Packages installed before
# this dependency was added may already be marked ready, so repair requests
# once at run time instead of allowing a long combined job to fail at the end.
if [[ "$MODE" == "combined" ]]; then
  if ! "${CONDA[@]}" python -c 'import requests' >/dev/null 2>&1; then
    if [[ "${BRA_BUNDLED_RUNTIME:-0}" == "1" ]]; then
      echo "ERROR: requests is missing from the frozen bundled runtime. Select a verified runtime image; automatic repair is disabled." >&2
      exit 2
    fi
    echo "One-time combined-analysis environment repair: installing missing Python package requests..."
    if ! "$MINIFORGE_DIR/bin/conda" install --quiet -y -p "$ENV_PREFIX" -c conda-forge 'requests>=2.32'; then
      echo "WARNING: requests could not be installed automatically. Core enrichment and co-expression results will still be finalized; KEGG/STRING status will record the unavailable dependency." >&2
    fi
  fi
fi

OUTPUT_DIR=$("${CONDA[@]}" python - "$CONFIG" <<'PYOUTPUT'
import json
import sys
from pathlib import Path
with Path(sys.argv[1]).open(encoding='utf-8-sig') as handle:
    config = json.load(handle)
print(config['output_dir'])
PYOUTPUT
)
if [[ "$MODE" == "combined" ]] && { [[ -e "$OUTPUT_DIR/Functional run status.json" || -e "$OUTPUT_DIR/enrichment_results.tsv" || -e "$OUTPUT_DIR/network_edges.tsv" || -e "$OUTPUT_DIR/Functional enrichment and co-expression interactive.html" ]] || compgen -G "$OUTPUT_DIR/*.xlsx" >/dev/null; }; then
  echo "ERROR: Choose a new combined output folder to keep prior Functional results separate." >&2
  exit 2
fi
mkdir -p "$OUTPUT_DIR"
"${CONDA[@]}" python "$ROOT_DIR/Python/comparison_execution.py" "$CONFIG"
PROGRESS_FILE="$OUTPUT_DIR/Intermediate files/${MODE} progress.json"
mkdir -p "$(dirname "$PROGRESS_FILE")"
export BRA_PROGRESS_FILE="$PROGRESS_FILE"
export BRA_PROGRESS_MODE="$MODE"
write_progress() {
  local overall=$1 phase=$2 detail=${3:-} phase_percent=${4:-0} current=${5:-0} total=${6:-0} unit=${7:-}
  "${CONDA[@]}" python "$ROOT_DIR/Python/progress_status.py" "$PROGRESS_FILE" \
    --mode "$MODE" --status running --overall "$overall" --phase "$phase" \
    --phase-percent "$phase_percent" --current "$current" --total "$total" \
    --unit "$unit" --detail "$detail" >/dev/null 2>&1 || true
}
write_progress 1 "Starting analysis" "Preparing downstream job" 0 0 0 ""
end_stage 0
# Optional online functional annotation is prepared before the R analysis so
# GO enrichment can use the generated mapping and network outputs can inherit
# gene functions. Sequence scans use a locally cached Swiss-Prot DIAMOND database.
ONLINE_ANNOTATION_ENABLED=$("${CONDA[@]}" python - "$CONFIG" <<'PYONLINEFLAG'
import json, sys
from pathlib import Path
with Path(sys.argv[1]).open(encoding="utf-8-sig") as handle:
    cfg = json.load(handle)
value = cfg.get("online_annotation_enabled", False)
print("yes" if (value is True or str(value).strip().lower() in {"1","true","yes","on"}) else "no")
PYONLINEFLAG
)
mapping_ready() {
  "${CONDA[@]}" python - "$CONFIG" <<'PYMAPPING'
import json, sys
from pathlib import Path
with Path(sys.argv[1]).open(encoding="utf-8-sig") as handle:
    mapping = json.load(handle).get("mapping_file")
sys.exit(0 if mapping and Path(mapping).is_file() else 1)
PYMAPPING
}
annotation_unavailable=0
BRA_RUN_PARTIAL=0
BRA_HTML_REPORT_FAILED=0
if [[ "$ONLINE_ANNOTATION_ENABLED" == "yes" && ( "$MODE" == "enrichment" || "$MODE" == "network" || "$MODE" == "combined" ) ]]; then
  if [[ "$MODE" == "enrichment" || "$MODE" == "combined" ]]; then
    echo "Preparing online gene-to-term mapping..."
  else
    echo "Preparing online functional annotation..."
  fi
  printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/online_annotation.py" "$MODE" "$CONFIG"; echo
  if [[ "$MODE" == "combined" ]]; then
    if mapping_ready; then
      echo "Using the supplied local gene-to-term mapping. Online mapping is unnecessary."
    elif run_stage "Online gene-to-term mapping" "${CONDA[@]}" python "$ROOT_DIR/Python/online_annotation.py" "$MODE" "$CONFIG"; then
      :
    else
      code=$?
      if (( code != 3 )); then exit "$code"; fi
      annotation_unavailable=1
    fi
  elif [[ "$MODE" == "network" ]]; then
    # Functional annotation enriches network interpretation but is not required to
    # infer the co-expression/regulatory network itself. A transient UniProt/network
    # failure should therefore not discard a valid network analysis.
    if ! run_stage "Online functional annotation" "${CONDA[@]}" python "$ROOT_DIR/Python/online_annotation.py" "$MODE" "$CONFIG"; then
      echo "WARNING: Online functional annotation could not be completed after automatic retries."
      echo "WARNING: Continuing the network analysis without online gene annotations; the core network results remain valid."
      echo "WARNING: Re-run later with online annotation enabled to add functions when the connection is stable."
    fi
  else
    # GO enrichment selected with online mapping requires a successful gene-to-term
    # map, so an unrecoverable annotation failure remains a hard stop for enrichment.
    run_stage "Online gene-to-term mapping" "${CONDA[@]}" python "$ROOT_DIR/Python/online_annotation.py" "$MODE" "$CONFIG"
  fi
fi

# The adapter is a no-op when OFF. It uses explicit local/imported evidence only,
# and does not replace the existing online annotation or enrichment mapping.
if [[ "$MODE" == "enrichment" || "$MODE" == "network" || "$MODE" == "combined" ]]; then
  annotation_args=()
  if (( annotation_unavailable )); then annotation_args+=(--allow-go-without-primary); fi
  run_stage "Additional annotation adapter" "${CONDA[@]}" python "$ROOT_DIR/Python/additional_annotation.py" "$CONFIG" "${annotation_args[@]}"
  if (( annotation_unavailable )) && mapping_ready; then annotation_unavailable=0; fi
fi

if [[ "$MODE" == "enrichment" || "$MODE" == "network" || "$MODE" == "combined" ]]; then
  write_progress 62 "Recording software provenance" "Saving package versions and source identities to diagnostics" 0 0 0 ""
fi

run_companion_gsea() {
  local gsea_dir
  gsea_dir=$("${CONDA[@]}" python - "$CONFIG" <<'PYCOMPANION'
import json
import sys
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
index = Path(config["output_dir"]) / "comparison_manifest.tsv"
if index.is_file():
    import csv
    with index.open(encoding="utf-8-sig", newline="") as stream:
        primary = next(csv.DictReader(stream, delimiter="\t"))
    config["result_file"] = str(index.parent / primary["input"])
    config["contrast"] = primary["contrast"]
    config.pop("comparison_input_tsv", None)
method = str(config.get("enrichment_method", config.get("method", ""))).strip().lower()
if config.get("gsea_alongside_ora") is True and method in {"ora", "clusterprofiler", "enricher"}:
    destination = Path(config["output_dir"]) / "Intermediate files" / "GSEA alongside ORA"
    destination.mkdir(exist_ok=True)
    (destination / "Intermediate files").mkdir(exist_ok=True)
    child = destination / "Intermediate files" / "GSEA configuration.json"
    config.update(output_dir=str(destination), method="fgsea", enrichment_method="fgsea",
                  gsea_alongside_ora=False, gsea_companion=True, rank_metric_signed=True,
                  online_annotation_enabled=False, integrated_kegg_organism="")
    with child.open("w", encoding="utf-8") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
    print(destination.as_posix())
PYCOMPANION
  ) || return
  [[ -n "$gsea_dir" ]] || return 0
  local gsea_config="$gsea_dir/Intermediate files/GSEA configuration.json"
  if [[ -f "$OUTPUT_DIR/Intermediate files/GSEA alongside ORA failed.txt" ]]; then return 1; fi
  if [[ ! -f "$gsea_dir/gsea_execution_complete.json" ]]; then
    run_stage "Ranked GSEA alongside ORA" "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/enrichment_analysis.R" "$gsea_config" || return
  fi
  run_stage "Companion GSEA figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" enrichment "$gsea_config"
}

R_SCRIPT=""
case "$MODE" in
  de) R_SCRIPT="$ROOT_DIR/R/de_analysis.R" ;;
  enrichment) R_SCRIPT="$ROOT_DIR/R/enrichment_analysis.R" ;;
  network) R_SCRIPT="$ROOT_DIR/R/network_analysis.R" ;;
  combined) ;;
  gene-range|gene_range|circular) ;;
  *) echo "ERROR: Unknown mode: $MODE" >&2; exit 2 ;;
esac
emit_source_identity() {
  local label=$1 path=$2
  local digest size
  digest=$(sha256sum "$path" | awk '{print $1}')
  size=$(wc -c < "$path" | tr -d '[:space:]')
  printf 'SOURCE	%s	path=%s	sha256=%s	bytes=%s\n' "$label" "$path" "$digest" "$size"
}

DIAGNOSTIC_DIR="$OUTPUT_DIR/Intermediate files/Diagnostics"
mkdir -p "$DIAGNOSTIC_DIR"
PROVENANCE_LOG=$(mktemp "$DIAGNOSTIC_DIR/software-provenance-XXXXXX.log")
echo "Software provenance: Intermediate files/Diagnostics/$(basename "$PROVENANCE_LOG")"
begin_stage "Software provenance"
{
echo
echo "================================================================================================"
echo "APPLICATION SOURCE IDENTITIES"
echo "================================================================================================"
emit_source_identity "Downstream analysis runner" "$0"
emit_source_identity "Measured stage logger" "$SCRIPT_DIR/stage_logging.sh"
emit_source_identity "Downstream Windows GUI and configuration builder" "$ROOT_DIR/App/downstream_gui.ps1"
emit_source_identity "Shared R helpers" "$ROOT_DIR/R/common.R"
if [[ -n "$R_SCRIPT" ]]; then emit_source_identity "$(basename "$R_SCRIPT")" "$R_SCRIPT"; fi
if [[ "$MODE" == "combined" ]]; then
  emit_source_identity "enrichment_analysis.R" "$ROOT_DIR/R/enrichment_analysis.R"
  emit_source_identity "network_analysis.R" "$ROOT_DIR/R/network_analysis.R"
fi
emit_source_identity "Analysis-time plot writer" "$ROOT_DIR/Python/interactive_plots.py"
emit_source_identity "Advanced DE diagnostics and comparison analyses" "$ROOT_DIR/Python/advanced_de_analysis.py"
emit_source_identity "DE report statistics and confidence intervals" "$ROOT_DIR/Python/de_evidence.py"
emit_source_identity "Comparison scheduler and resource budget" "$ROOT_DIR/Python/comparison_execution.py"
emit_source_identity "NSEA and MeSH comparison coordinator" "$ROOT_DIR/Python/companion_enrichment.py"
emit_source_identity "Visualization studio" "$ROOT_DIR/Python/visualization_studio.py"
emit_source_identity "Excel result organizer" "$ROOT_DIR/Python/finalize_results.py"
emit_source_identity "Integrated pathway and STRING coordinator" "$ROOT_DIR/Python/integrated_external_analysis.py"
emit_source_identity "Online functional annotation" "$ROOT_DIR/Python/online_annotation.py"
emit_source_identity "KEGG pathway expression maps" "$ROOT_DIR/Python/kegg_pathway_maps.py"
emit_source_identity "Shared progress-state writer" "$ROOT_DIR/Python/progress_status.py"
emit_source_identity "Downstream environment specification" "$ROOT_DIR/App/environment-downstream.yml"

echo
echo "================================================================================================"
echo "THIRD-PARTY SOFTWARE AND PACKAGE PROVENANCE"
echo "================================================================================================"
echo "Compiled executables cannot expose original source lines at runtime. Exact executable hashes, package builds, channels, licenses, and upstream package URLs are recorded instead."
"${CONDA[@]}" python - <<'PYPROVENANCE'
import hashlib
import importlib.metadata
import os
import sys
from pathlib import Path

def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()

executable = Path(sys.executable).resolve()
print(f"PYTHON EXECUTABLE\tpath={executable}\tsha256={digest(executable)}\tversion={sys.version.replace(os.linesep, ' ')}")
for distribution in sorted(importlib.metadata.distributions(), key=lambda item: (item.metadata.get("Name") or "").casefold()):
    metadata = distribution.metadata
    name = metadata.get("Name") or distribution.name
    version = distribution.version
    license_text = (metadata.get("License") or "").replace("\t", " ").replace("\n", " ")
    home_page = metadata.get("Home-page") or ""
    project_urls = "; ".join(metadata.get_all("Project-URL") or [])
    print(f"PYTHON PACKAGE\t{name}\tversion={version}\tlicense={license_text}\thome={home_page}\tproject_urls={project_urls}")
PYPROVENANCE
"${CONDA[@]}" Rscript -e 'ip <- as.data.frame(installed.packages(), stringsAsFactors=FALSE); keep <- intersect(c("Package","Version","License","Built","LibPath"), colnames(ip)); write.table(ip[,keep,drop=FALSE], row.names=FALSE, sep="\t", quote=FALSE); sessionInfo()' 2>&1 || true
if [[ "${BRA_BUNDLED_RUNTIME:-0}" == "1" ]]; then
  printf 'BUNDLED FROZEN PREFIX\t%s\n' "$ENV_PREFIX"
else
  "$MINIFORGE_DIR/bin/conda" list -p "$ENV_PREFIX" --explicit 2>&1 || true
fi
if [[ -d "$ENV_PREFIX/conda-meta" ]]; then
  "${CONDA[@]}" python - "$ENV_PREFIX/conda-meta" <<'PYCONDAPROVENANCE'
import hashlib
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
fields = (
    "package", "version", "build", "build_number", "subdir", "channel",
    "license", "license_family", "package_url", "package_sha256", "package_md5",
    "requested_spec", "dependencies", "upstream_urls", "metadata_file",
    "metadata_sha256", "metadata_status",
)

def clean(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(item) for item in value)
    elif isinstance(value, dict):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return " ".join(str(value).replace("\t", " ").splitlines()).strip()

print("CONDA PACKAGE FIELDS\t" + "\t".join(fields))
count = 0
for path in sorted(root.glob("*.json")):
    raw = path.read_bytes()
    metadata_sha256 = hashlib.sha256(raw).hexdigest()
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        repodata = payload.get("repodata_record")
        if not isinstance(repodata, dict):
            repodata = {}
        channel = payload.get("channel", repodata.get("channel", ""))
        if isinstance(channel, dict):
            channel = channel.get("canonical_name") or channel.get("name") or channel.get("url") or channel
        urls = [payload.get(key) for key in ("source_url", "dev_url", "doc_url", "home", "homepage")]
        record = {
            "package": clean(payload.get("name") or repodata.get("name") or path.stem),
            "version": clean(payload.get("version") or repodata.get("version")),
            "build": clean(payload.get("build") or repodata.get("build")),
            "build_number": clean(payload.get("build_number", repodata.get("build_number", ""))),
            "subdir": clean(payload.get("subdir") or repodata.get("subdir")),
            "channel": clean(channel),
            "license": clean(payload.get("license") or repodata.get("license")),
            "license_family": clean(payload.get("license_family") or repodata.get("license_family")),
            "package_url": clean(payload.get("url") or repodata.get("url")),
            "package_sha256": clean(payload.get("sha256") or repodata.get("sha256")),
            "package_md5": clean(payload.get("md5") or repodata.get("md5")),
            "requested_spec": clean(payload.get("requested_spec")),
            "dependencies": clean(payload.get("depends") or repodata.get("depends") or []),
            "upstream_urls": "; ".join(dict.fromkeys(clean(item) for item in urls if item)),
            "metadata_file": path.name,
            "metadata_sha256": metadata_sha256,
            "metadata_status": "ok",
        }
    except Exception as exc:
        record = {field: "" for field in fields}
        record.update({
            "package": path.stem,
            "metadata_file": path.name,
            "metadata_sha256": metadata_sha256,
            "metadata_status": clean(f"unreadable: {exc}"),
        })
    print("CONDA PACKAGE\t" + "\t".join(record[field] for field in fields))
    count += 1
print(f"CONDA PACKAGE COUNT\t{count}")
print("Conda files and paths_data.paths inventories were omitted because they are installation manifests, not executable source or generated analysis code; metadata_sha256 fingerprints each complete original record.")
PYCONDAPROVENANCE
fi
echo "END THIRD-PARTY SOFTWARE AND PACKAGE PROVENANCE"
echo
echo "ACTIVE ANALYSIS CONFIGURATION"
emit_source_identity "Active analysis configuration" "$CONFIG"
echo "Exact parameters remain in the retained configuration file; credential values are not printed."
} >"$PROVENANCE_LOG" 2>&1
end_stage 0

echo
echo "================================================================================================"
echo "EXECUTION COMMANDS"
echo "================================================================================================"
case "$MODE" in
  de)
    write_progress 64 "Differential-expression statistics" "Running edgeR/DESeq2/limma-voom" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/de_analysis.R" "$CONFIG"; echo
    run_stage "Differential-expression statistics" "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/de_analysis.R" "$CONFIG"
    write_progress 76 "Advanced DE analyses" "Creating PCA, diagnostics and comparison analyses" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/advanced_de_analysis.py" "$CONFIG"; echo
    run_stage "Advanced DE analyses" "${CONDA[@]}" python "$ROOT_DIR/Python/advanced_de_analysis.py" "$CONFIG"
    # Explicit optional sources reuse equivalent local artifacts; OFF is a no-op.
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/additional_annotation.py" "$CONFIG" --annotations-only; echo
    run_stage "Additional DE annotations" "${CONDA[@]}" python "$ROOT_DIR/Python/additional_annotation.py" "$CONFIG" --annotations-only
    write_progress 84 "KEGG pathway expression maps" "Mapping DE genes onto KEGG pathways" 0 0 0 ""
    echo "Generating DE-owned KEGG pathway expression maps..."
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/kegg_pathway_maps.py" "$CONFIG"; echo
    if ! run_stage "KEGG pathway expression maps" "${CONDA[@]}" python "$ROOT_DIR/Python/kegg_pathway_maps.py" "$CONFIG"; then
      echo "WARNING: KEGG pathway expression maps were unavailable; continuing with the completed DE analysis." >&2
    fi
    write_progress 91 "Creating DE plots" "Generating differential-expression figures" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" de "$CONFIG"; echo
    run_stage "DE interactive figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" de "$CONFIG"
    write_progress 95 "Organizing DE results" "Writing Excel and final result files" 0 0 0 ""
    # Keep a job-private, verified copy of the exact Excel cell values for the report.
    export BRA_DE_TABLE_CACHE_DIR
    BRA_DE_TABLE_CACHE_DIR=$(mktemp -d "$OUTPUT_DIR/../.bra-de-report-XXXXXXXX") || unset BRA_DE_TABLE_CACHE_DIR
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" de "$CONFIG"; echo
    run_stage "DE result organization" "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" de "$CONFIG"
    write_progress 98 "Building interactive DE report" "Creating offline differential-expression HTML" 0 0 0 ""
    echo "Building offline interactive HTML report..."
    if ! run_stage "DE offline report" "${CONDA[@]}" python "$ROOT_DIR/Python/visualization_studio.py" --module de --output "$OUTPUT_DIR" --build-static "$OUTPUT_DIR/Differential expression interactive.html"; then
      BRA_RUN_PARTIAL=1
      BRA_HTML_REPORT_FAILED=1
      echo "WARNING: Differential-expression analysis completed, but its offline interactive HTML report could not be generated; scientific results were preserved." >&2
    fi
    rmdir "$OUTPUT_DIR/Interactive" 2>/dev/null || true
    if (( BRA_RUN_PARTIAL )); then
      write_progress 100 "Partial results" "Differential-expression statistics completed; the offline HTML report is unavailable" 100 1 1 "stage"
    else
      write_progress 100 "Completed" "Differential-expression analysis finished" 100 1 1 "stage"
    fi
    ;;
  enrichment)
    write_progress 64 "GO enrichment statistics" "Running selected enrichment method" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/enrichment_analysis.R" "$CONFIG"; echo
    run_stage "GO enrichment statistics" "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/enrichment_analysis.R" "$CONFIG"
    write_progress 80 "GO enrichment statistics" "Statistical enrichment complete" 100 1 1 "stage"
    write_progress 82 "Creating analysis plots" "Generating enrichment figures" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" enrichment "$CONFIG"; echo
    run_stage "Enrichment interactive figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" enrichment "$CONFIG"
    write_progress 88 "Creating analysis plots" "Enrichment figures complete" 100 1 1 "stage"
    write_progress 90 "Organizing results" "Writing Excel and final result files" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" enrichment "$CONFIG"; echo
    run_stage "Enrichment result organization" "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" enrichment "$CONFIG"
    write_progress 95 "Organizing results" "Result files complete" 100 1 1 "stage"
    write_progress 96 "Building interactive report" "Creating offline GO enrichment HTML" 0 0 0 ""
    echo "Building offline interactive HTML report..."
    if ! run_stage "Enrichment offline report" "${CONDA[@]}" python "$ROOT_DIR/Python/visualization_studio.py" --module enrichment --output "$OUTPUT_DIR" --build-static "$OUTPUT_DIR/GO enrichment interactive.html"; then
      BRA_RUN_PARTIAL=1
      BRA_HTML_REPORT_FAILED=1
      echo "WARNING: Enrichment analysis completed, but its offline interactive HTML report could not be generated; scientific results were preserved." >&2
    fi
    if (( BRA_RUN_PARTIAL )); then
      write_progress 100 "Partial results" "GO enrichment statistics completed; the offline HTML report is unavailable" 100 1 1 "stage"
    else
      write_progress 100 "Completed" "GO enrichment analysis finished" 100 1 1 "stage"
    fi
    ;;
  network)
    write_progress 64 "Network inference" "Running selected co-expression/network method" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" Rscript "$ROOT_DIR/R/network_analysis.R" "$CONFIG"; echo
    run_stage "Network inference" "${CONDA[@]}" Rscript "$ROOT_DIR/R/network_analysis.R" "$CONFIG"
    write_progress 80 "Network inference" "Network inference complete" 100 1 1 "stage"
    write_progress 82 "Creating network plots" "Generating network figures" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" network "$CONFIG"; echo
    run_stage "Network interactive figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" network "$CONFIG"
    write_progress 88 "Creating network plots" "Network figures complete" 100 1 1 "stage"
    write_progress 90 "Organizing results" "Writing Excel and final result files" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" network "$CONFIG"; echo
    run_stage "Network result organization" "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" network "$CONFIG"
    write_progress 95 "Organizing results" "Result files complete" 100 1 1 "stage"
    write_progress 96 "Building interactive report" "Creating offline network HTML" 0 0 0 ""
    echo "Building offline interactive HTML report..."
    if ! run_stage "Network offline report" "${CONDA[@]}" python "$ROOT_DIR/Python/visualization_studio.py" --module network --output "$OUTPUT_DIR" --build-static "$OUTPUT_DIR/Network analysis interactive.html"; then
      BRA_RUN_PARTIAL=1
      BRA_HTML_REPORT_FAILED=1
      echo "WARNING: Network analysis completed, but its offline interactive HTML report could not be generated; scientific results were preserved." >&2
    fi
    if (( BRA_RUN_PARTIAL )); then
      write_progress 100 "Partial results" "Network inference completed; the offline HTML report is unavailable" 100 1 1 "stage"
    else
      write_progress 100 "Completed" "Network analysis finished" 100 1 1 "stage"
    fi
    ;;
  combined)
    if (( ! annotation_unavailable )); then
      write_progress 63 "Functional enrichment" "Running the selected enrichment method" 0 0 0 ""
      printf '$'; printf ' %q' "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/enrichment_analysis.R" "$CONFIG"; echo
      run_stage "Combined functional enrichment" "${CONDA[@]}" "${COMPARISON_R_ENV[@]}" Rscript "$ROOT_DIR/R/enrichment_analysis.R" "$CONFIG"
      write_progress 73 "Functional enrichment" "Enrichment statistics complete" 100 1 1 "stage"
    else
      echo "WARNING: GO mapping is unavailable. Continuing with independent co-expression and network inference."
    fi

    write_progress 74 "Co-expression and network inference" "Running the selected network method" 0 0 0 ""
    printf '$'; printf ' %q' "${CONDA[@]}" Rscript "$ROOT_DIR/R/network_analysis.R" "$CONFIG"; echo
    run_stage "Combined network inference" "${CONDA[@]}" Rscript "$ROOT_DIR/R/network_analysis.R" "$CONFIG"
    write_progress 84 "Co-expression and network inference" "Network inference complete" 100 1 1 "stage"

    if (( ! annotation_unavailable )); then
      write_progress 85 "Creating all plots" "Generating enrichment figures" 0 0 0 ""
      printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" enrichment "$CONFIG"; echo
      run_stage "Combined enrichment figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" enrichment "$CONFIG"
    fi
    write_progress 89 "Creating all plots" "Generating co-expression and network figures" 50 1 2 "modules"
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" network "$CONFIG"; echo
    run_stage "Combined network figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" network "$CONFIG"
    if (( annotation_unavailable )); then
      run_stage "Record partial Functional results" "${CONDA[@]}" python "$ROOT_DIR/Python/integrated_external_analysis.py" "$CONFIG" --annotation-unavailable
    else
      write_progress 89 "Pathway and protein-association analysis" "Running online KEGG and STRING from the same selected genes" 50 2 4 "modules"
      printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/integrated_external_analysis.py" "$CONFIG"; echo
      run_stage "Integrated KEGG and STRING" "${CONDA[@]}" python "$ROOT_DIR/Python/integrated_external_analysis.py" "$CONFIG"
      write_progress 93 "Pathway and protein-association analysis" "Integrated database analyses finished; any unavailable service is recorded in the result workbook" 100 4 4 "modules"
    fi

    if (( ! annotation_unavailable )); then
      if run_companion_gsea; then
        :
      else
        code=$?
        if (( code == 130 || code == 143 )); then exit "$code"; fi
        echo "WARNING: Optional GSEA did not finish. The primary ORA and network results will still be finalized. See Analysis log.log for the failed stage." >&2
        printf '%s\n' "$code" > "$OUTPUT_DIR/Intermediate files/GSEA alongside ORA failed.txt"
      fi
    fi

    run_stage "Optional NSEA and MeSH enrichment" "${CONDA[@]}" python "$ROOT_DIR/Python/companion_enrichment.py" "$CONFIG"

    write_progress 94 "Organizing combined results" "Writing one Excel workbook for enrichment, co-expression, pathway, and STRING results" 0 0 0 ""
    # Share only the displayed workbook sheets with the following offline report.
    export BRA_DE_TABLE_CACHE_DIR
    BRA_DE_TABLE_CACHE_DIR=$(mktemp -d "$OUTPUT_DIR/../.bra-de-report-XXXXXXXX") || unset BRA_DE_TABLE_CACHE_DIR
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" combined "$CONFIG"; echo
    run_stage "Combined result organization" "${CONDA[@]}" python "$ROOT_DIR/Python/finalize_results.py" combined "$CONFIG"
    write_progress 97 "Building combined interactive report" "Embedding all functional and network workspaces into one HTML file" 0 0 0 ""
    echo "Building one offline interactive HTML report for enrichment, co-expression, pathway, and STRING PPI..."
    if ! run_stage "Combined offline report" "${CONDA[@]}" python "$ROOT_DIR/Python/visualization_studio.py" --module combined --output "$OUTPUT_DIR" --build-static "$OUTPUT_DIR/Functional enrichment and co-expression interactive.html"; then
      BRA_RUN_PARTIAL=1
      BRA_HTML_REPORT_FAILED=1
      echo "WARNING: The analyses completed, but the combined offline interactive HTML report could not be generated; scientific results were preserved." >&2
    fi
    if (( annotation_unavailable || BRA_RUN_PARTIAL )); then
      BRA_RUN_PARTIAL=1
      partial_detail="Combined core analyses completed"
      if (( annotation_unavailable )); then partial_detail+="; GO mapping unavailable and dependent database steps skipped"; fi
      if (( BRA_HTML_REPORT_FAILED )); then partial_detail+="; offline HTML report unavailable"; fi
      write_progress 100 "Partial results" "$partial_detail" 100 0 0 ""
    else
      write_progress 100 "Completed" "Unified enrichment, co-expression, pathway, and STRING analysis finished" 100 4 4 "modules"
    fi
    ;;
  gene-range|gene_range|circular)
    printf '$'; printf ' %q' "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" "$MODE" "$CONFIG"; echo
    run_stage "Exploratory interactive figures" "${CONDA[@]}" python "$ROOT_DIR/Python/interactive_plots.py" "$MODE" "$CONFIG"
    ;;
esac
if [[ "$MODE" == "de" || "$MODE" == "enrichment" || "$MODE" == "network" || "$MODE" == "combined" ]]; then
  if ! run_stage "Analysis files map" "${CONDA[@]}" python "$ROOT_DIR/Python/analysis_files_map.py" --output "$OUTPUT_DIR" --mode "$MODE" --config "$CONFIG" --compact-retained-outputs; then
    echo "WARNING: Scientific results remain complete, but the optional analysis-file map could not be generated." >&2
  fi
fi
