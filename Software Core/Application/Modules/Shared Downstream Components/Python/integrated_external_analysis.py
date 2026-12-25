#!/usr/bin/env python3
"""Run pathway enrichment and STRING PPI inside the combined functional job.

The existing enrichment step creates the exact selected-gene and universe files
used here.  Each online analysis works in a technical subdirectory so its
generic filenames cannot overwrite the co-expression results.  Curated tables
and figures are copied back with unique names for the one workbook/report.
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import gzip
import json
import re
import shutil
import sys
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from comparison_execution import worker_count, read_comparison_manifest, resolve_comparison_config
from pathlib import Path
from typing import Any


def load_config(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file() and path.suffix.lower() == ".json":
        compressed = path.with_suffix(".json.gz")
        if compressed.is_file():
            path = compressed
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("The combined-analysis configuration must be a JSON object.")
    return value


def as_bool(value: object) -> bool:
    return value is True or str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


def advanced_options(config: dict[str, Any], key: str) -> dict[str, Any]:
    """Return validated GUI overrides for one integrated online function."""
    container = config.get("advanced_package_options")
    if not isinstance(container, dict):
        return {}
    raw = container.get(key)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def wsl_compatible_path(value: object) -> str | None:
    """Accept either a native WSL path or a Windows drive path from the GUI."""
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", text)
    if match:
        tail = match.group(2).replace("\\", "/")
        return f"/mnt/{match.group(1).lower()}/{tail}"
    return text


def load_backend():
    modules_root = Path(__file__).resolve().parents[2]
    backend_path = modules_root / "Scientific Expansion" / "Backend" / "scientific_expansion.py"
    if not backend_path.is_file():
        raise FileNotFoundError(f"Scientific expansion backend not found: {backend_path}")
    spec = importlib.util.spec_from_file_location("bra_integrated_scientific_expansion", backend_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {backend_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def copy_if_present(source: Path, destination: Path) -> bool:
    if not source.is_file():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return True


def copy_interactive_figures(source_root: Path, output_root: Path, prefix: str) -> list[str]:
    copied: list[str] = []
    seen: set[Path] = set()
    for folder in (source_root, source_root / "Figures"):
        if not folder.is_dir():
            continue
        for source in sorted(folder.glob("*_interactive.html")):
            resolved = source.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            destination = output_root / f"{prefix}_{source.name}"
            content = source.read_bytes().decode("utf-8")
            runtime_reference = re.compile(r"""(<script\b[^>]*?\bsrc\s*=\s*["'])(?:\./)?plotly\.min\.js(?=["'])""", re.I)
            if runtime_reference.search(content):
                runtime = source.parent / "plotly.min.js"
                if not runtime.is_file() or runtime.is_symlink():
                    raise ValueError(f"Interactive plot runtime is unavailable: {runtime}")
                data = runtime.read_bytes()
                target = output_root / "plotly.min.js"
                if target.is_symlink():
                    raise ValueError("Interactive plot runtime destination must not be a symlink")
                if target.exists() and target.read_bytes() != data:
                    # Keep an existing runtime used by other plots intact.
                    target = destination.with_suffix(".assets") / "plotly.min.js"
                if target.parent.is_symlink() or not target.parent.resolve().is_relative_to(output_root.resolve()):
                    raise ValueError("Interactive plot runtime directory must remain inside the output folder")
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    raise ValueError("Interactive plot runtime destination must not be a symlink")
                try:
                    with target.open("xb") as stream:
                        stream.write(data)
                except FileExistsError:
                    if target.read_bytes() != data:
                        raise ValueError("Interactive plot runtime destination conflicts; originals preserved")
                reference = target.relative_to(output_root).as_posix()
                content = runtime_reference.sub(lambda match: match[1] + reference, content)
            destination.write_bytes(content.encode("utf-8"))
            copied.append(destination.name)
    return copied


def status_row(module: str, enabled: bool, status: str, message: str, result: dict[str, object] | None = None) -> dict[str, object]:
    result = result or {}
    return {
        "module": module,
        "enabled": "yes" if enabled else "no",
        "status": status,
        "message": " ".join(str(message or "").splitlines()),
        "organism": result.get("organism", ""),
        "result_count": result.get("terms", result.get("STRING_edges", "")),
        "interactive_figures": "",
    }


def write_tsv(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = list(dict.fromkeys(key for row in rows for key in row)) or ["module", "status", "message"]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter="\t", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def enrich_string_nodes_with_local_annotations(node_path: Path, output_root: Path) -> int:
    """Add finalized local Functional product names to STRING nodes."""
    if not node_path.is_file():
        return 0
    from visualization_studio import _member_annotation_lookup

    lookup = _member_annotation_lookup(output_root)
    if not lookup:
        return 0
    with node_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    enriched = 0
    for row in rows:
        aliases = []
        for name in ("input_ids", "preferred_name", "string_id", "node"):
            aliases.extend(value.strip() for value in re.split(r"[;,|]", str(row.get(name, ""))) if value.strip())
        annotation = next((lookup.get(alias) for alias in aliases if lookup.get(alias, {}).get("function")), None)
        if annotation:
            row["function"] = str(annotation.get("function", ""))
            row["protein_name"] = str(annotation.get("function", ""))
            enriched += 1
    if rows:
        write_tsv(node_path, rows)
    return enriched


def remove_standalone_products(root: Path) -> None:
    for pattern in ("*.xlsx", "* interactive.html", "*_interactive.html", "*.graphml"):
        for path in root.glob(pattern):
            if path.is_file():
                path.unlink()


class StringTaxonSelectionError(ValueError):
    """No exact STRING taxon can be selected from this configuration."""


def combined_string_taxon(config: dict[str, Any], options: dict[str, Any], output_root: Path) -> tuple[int, int | None]:
    def positive_taxid(value: object) -> int | None:
        text = str(value or "").strip()
        return int(text) if re.fullmatch(r"[0-9]{1,10}", text) and int(text) > 0 else None

    annotation_report = output_root / "Functional annotation" / "annotation_report.json"
    source_taxid = None
    if annotation_report.is_file():
        source_taxid = positive_taxid(load_config(annotation_report).get("resolved_taxonomy_id"))
    if source_taxid is None and as_bool(config.get("online_annotation_enabled", True)):
        source_taxid = positive_taxid(config.get("annotation_organism"))
    selected = options.get("taxid", config.get("integrated_string_taxid"))
    if selected is None or selected == "":
        if source_taxid is None:
            raise StringTaxonSelectionError("STRING skipped because there is no resolved annotation taxonomy ID. Select the exact organism in the STRING setting.")
        return source_taxid, source_taxid
    requested_taxid = positive_taxid(selected)
    if requested_taxid is None:
        raise StringTaxonSelectionError("STRING skipped because the explicit taxonomy ID is invalid.")
    return requested_taxid, source_taxid


def kegg_reference_for_run(config: dict[str, Any], config_path: Path) -> Path | None:
    from online_annotation import discover_identifier_context

    staged = config.get("staged_annotation_reference")
    if staged:
        expected = config_path.resolve().parent / "inputs" / "annotation-reference"
        if Path(staged) != expected or Path(staged).resolve() != expected:
            raise ValueError("The staged KEGG reference must belong to this job.")
        roots = [expected]
    else:
        roots = None
    tables, _, _ = discover_identifier_context("combined", config, config_path, authorized_roots=roots)
    references = {path.resolve() for path in tables if path.is_file() and path.suffix.lower() in {".gff", ".gff3", ".gtf"}}
    return next(iter(references)) if len(references) == 1 else None


def _run_comparison(task):
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[name] = "1"
    return run(Path(task[0]), _job_config_path=Path(task[1]))


def run(config_path: Path, *, annotation_unavailable: bool = False, _job_config_path: Path | None = None, _comparisons_started: bool = False) -> dict[str, object]:
    config = load_config(config_path)
    output_root = Path(str(config["output_dir"])).resolve()
    comparison_tasks = None
    if not annotation_unavailable and not config.get("comparison_child") and not _comparisons_started:
        index, comparisons = read_comparison_manifest(output_root)
        if index is not None:
            comparison_tasks = []
            # Validate every saved child before primary writes or any child launch.
            for row in comparisons:
                child_path = resolve_comparison_config(output_root, row)
                child = load_config(child_path)
                expected_output = (output_root / row["directory"]).resolve()
                expected_input = (output_root / row["input"].replace("\\", "/")).resolve()
                if (not child.get("output_dir") or Path(str(child["output_dir"])).resolve() != expected_output
                        or not child.get("result_file") or Path(str(child["result_file"])).resolve() != expected_input
                        or ("contrast" in child and str(child["contrast"]) != row["contrast"])):
                    raise ValueError("Saved comparison paths do not match the current result folder: " + row["contrast"]
                                     + ". Re-run from its original result folder; stale child paths were not used.")
                if row["directory"] != ".":
                    comparison_tasks.append((str(child_path), str(_job_config_path or config_path)))
    output_root.mkdir(parents=True, exist_ok=True)
    if annotation_unavailable:
        if not (output_root / "network_edges.tsv").is_file():
            raise FileNotFoundError("Partial Functional results require the completed network table.")
        reason = "GO mapping unavailable. See the analysis log for the annotation failure."
        dependent = "Skipped because the GO-selected gene set was unavailable."
        statuses = [status_row("GO enrichment", True, "unavailable", reason),
                    status_row("Network inference", True, "complete", "Co-expression and network results were retained.")]
        for label, key in (("Pathway database enrichment", "integrated_pathway_enabled"), ("STRING PPI", "integrated_string_enabled"), ("Regulon enrichment", "integrated_regulon_enabled")):
            enabled = as_bool(config.get(key, False))
            statuses.append(status_row(label, enabled, "skipped" if enabled else "not requested", dependent if enabled else "Disabled in the run settings."))
        write_tsv(output_root / "integrated_database_status.tsv", statuses)
        summary = {"status": "partial", "message": reason, "modules": statuses}
        (output_root / "Functional run status.json").write_text(json.dumps(summary, indent=2)+"\n", encoding="utf-8")
        return summary
    if comparison_tasks is not None:
        # Warm organism-wide mappings once before workers read the shared database cache.
        primary = run(config_path, _job_config_path=_job_config_path, _comparisons_started=True)
        tasks = comparison_tasks
        workers = worker_count(config, len(tasks))
        print(f"Pathway/STRING comparisons: up to {workers} at once after shared-cache preparation.", flush=True)
        if workers == 1:
            for task in tasks:
                _run_comparison(task)
        elif tasks:
            with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
                list(pool.map(_run_comparison, tasks))
        return primary
    selected = output_root / "de_selected_genes.tsv"
    universe = output_root / "de_tested_genes.tsv"
    if not selected.is_file() or not universe.is_file():
        raise FileNotFoundError(
            "Integrated pathway/STRING analysis requires selected_genes_used.tsv and "
            "gene_universe_used.tsv from the functional-enrichment stage."
        )

    technical_root = output_root / "Intermediate files" / "Integrated database runs"
    technical_root.mkdir(parents=True, exist_ok=True)
    statuses: list[dict[str, object]] = []

    # A rerun may use a different pathway source or produce zero terms. Keep
    # only tables and interactive figures generated by this run, never a prior
    # pathway result left in the combined output directory.
    for filename in ("pathway_enrichment_results.tsv", "pathway_gene_mapping.tsv"):
        (output_root / filename).unlink(missing_ok=True)
    for old_figure in output_root.glob("pathway_*_interactive.html"):
        old_figure.unlink()

    pathway_enabled = as_bool(config.get("integrated_pathway_enabled", False))
    string_enabled = as_bool(config.get("integrated_string_enabled", False))
    backend = None
    backend_error = ""
    regulon_enabled = as_bool(config.get("integrated_regulon_enabled", False))
    if pathway_enabled or string_enabled or regulon_enabled:
        try:
            backend = load_backend()
        except Exception as exc:
            backend_error = f"Scientific Expansion backend could not be loaded: {exc}"
            print(f"WARNING: {backend_error}", file=sys.stderr, flush=True)

    pathway_root = technical_root / "Pathway"
    pathway_root.mkdir(parents=True, exist_ok=True)
    if pathway_enabled:
        options = advanced_options(config, "integrated_kegg_pathway")
        kegg_enabled = as_bool(config.get("integrated_kegg_enabled", bool(config.get("integrated_kegg_organism"))))
        query = str(options.get("organism", config.get("integrated_kegg_organism")) or "").strip() if kegg_enabled else ""
        term2gene = None if regulon_enabled else wsl_compatible_path(config.get("integrated_pathway_term2gene"))
        biocyc_mapping = wsl_compatible_path(config.get("integrated_pathway_biocyc_mapping"))
        metacyc_mapping = wsl_compatible_path(config.get("integrated_pathway_metacyc_mapping"))
        # The guided combined workflow permanently enables the acknowledgement
        # internally; there is no longer a user-facing checkbox that can block
        # the coordinated KEGG/STRING run.
        confirmed = True
        try:
            if backend is None:
                raise RuntimeError(backend_error or "Scientific Expansion backend is unavailable.")
            result = backend.pathway(argparse.Namespace(
                gene_list=str(selected), gene_column="gene_id",
                universe=str(universe), universe_column="gene_id",
                term2gene=term2gene, biocyc_mapping=biocyc_mapping, metacyc_mapping=metacyc_mapping,
                kegg_organism=query, kegg_confirmed=confirmed,
                kegg_reference=kegg_reference_for_run(config, _job_config_path or config_path) if query else None,
                output_dir=str(pathway_root), skip_standalone_report=True,
                min_gene_set_size=config.get("min_gene_set_size", 3), max_gene_set_size=config.get("max_gene_set_size", 500),
                kegg_crosswalk=config.get("kegg_map_gene_mapping"),
                directional_foregrounds={**({"pooled": str(output_root / "de_pooled_genes.tsv")}
                    if (output_root / "de_pooled_genes.tsv").is_file() else {}), **{direction: str(output_root / filename)
                    for direction, filename in (("higher", "de_higher_genes.tsv"), ("lower", "de_lower_genes.tsv"))
                    if str(config.get("direction", "all")).lower() not in ({"down"} if direction == "higher" else {"up"})}},
            ))
            figures = copy_interactive_figures(pathway_root, output_root, "pathway")
            copy_if_present(pathway_root / "enrichment_results.tsv", output_root / "pathway_enrichment_results.tsv")
            copy_if_present(pathway_root / "Intermediate files" / "Pathway annotation cache" / "TERM2GENE.tsv", output_root / "pathway_gene_mapping.tsv")
            sources = [name for name, value in (("KEGG", query), ("custom TERM2GENE", term2gene), ("BioCyc", biocyc_mapping), ("MetaCyc", metacyc_mapping)) if value]
            status = "complete" if result["terms"] else "no overlap"
            message = f"Completed with {', '.join(sources)}." if result["terms"] else (
                f"No selected genes matched pathway memberships within the tested universe for {', '.join(sources)}. "
                "Check the organism and the gene identifiers in the mapping."
            )
            row = status_row("Pathway database enrichment", True, status, message, result)
            row["interactive_figures"] = "; ".join(figures)
            statuses.append(row)
            print(f"INTEGRATED PATHWAY\t{status}\t{len(figures)} interactive figure(s)", flush=True)
        except Exception as exc:
            statuses.append(status_row("Pathway database enrichment", True, "error", str(exc)))
            print(f"WARNING: Integrated pathway analysis could not complete: {exc}", file=sys.stderr, flush=True)
    else:
        statuses.append(status_row("Pathway database enrichment", False, "not requested", "No KEGG, TERM2GENE, BioCyc, or MetaCyc source was requested."))
    remove_standalone_products(pathway_root)

    string_root = technical_root / "STRING PPI"
    string_root.mkdir(parents=True, exist_ok=True)
    if string_enabled:
        options = advanced_options(config, "integrated_string_network")
        taxid = None
        network_type = str(options.get("network_type", config.get("integrated_string_network_type")) or "physical").strip().casefold()
        required_score = int(options.get("required_score", config.get("integrated_string_required_score")) or 700)
        add_nodes = int(options.get("add_nodes", config.get("integrated_string_add_nodes")) or 0)
        alias_value = options["identifier_aliases"] if "identifier_aliases" in options else config.get("integrated_string_identifier_aliases")
        aliases = wsl_compatible_path(alias_value)
        try:
            taxid, source_taxid = combined_string_taxon(config, options, output_root)
            if backend is None:
                raise RuntimeError(backend_error or "Scientific Expansion backend is unavailable.")
            alternative = source_taxid is not None and taxid != source_taxid
            expression_edges = output_root / "network_edges.tsv"
            if alternative:
                print(f"STRING reference taxon {taxid}; sample annotation taxon {source_taxid}. Co-expression overlay omitted.", flush=True)
            result = backend.string_network(argparse.Namespace(
                gene_list=str(selected), gene_column="gene_id", identifier_aliases=aliases,
                annotation_alias_sources=[path for key in ("annotation_table_file", "annotation_file")
                    if (path := wsl_compatible_path(config.get(key)))],
                expression_edges=str(expression_edges) if not alternative and expression_edges.is_file() else None,
                alternative_reference=alternative,
                taxid=taxid,
                network_type=network_type,
                required_score=required_score,
                add_nodes=add_nodes,
                output_dir=str(string_root), skip_standalone_report=True,
            ))
            node_path = string_root / "network_nodes.tsv"
            enriched_nodes = 0 if alternative else enrich_string_nodes_with_local_annotations(node_path, output_root)
            if node_path.is_file():
                from interactive_plots import network_plots
                network_plots({
                    "output_dir": str(string_root), "edge_file": str(string_root / "network_edges.tsv"),
                    "node_file": str(node_path), "plots": ["gene_network"], "max_plot_edges": 1500,
                    "show_node_labels": False, "node_label_count": 30, "graph_layout": "spring", "method": "STRING",
                    "network_title": f"Alternative STRING reference (taxon {taxid})" if alternative else None,
                })
            figures = copy_interactive_figures(string_root, output_root, "string_ppi")
            copy_if_present(string_root / "network_edges.tsv", output_root / "string_ppi_edges.tsv")
            copy_if_present(node_path, output_root / "string_ppi_nodes.tsv")
            copy_if_present(string_root / "Intermediate files" / "STRING identifier mapping.tsv", output_root / "string_identifier_mapping.tsv")
            copy_if_present(string_root / "Intermediate files" / "STRING unmapped identifiers.tsv", output_root / "string_unmapped_identifiers.tsv")
            message = f"Completed for taxonomy ID {taxid}; local functions added to {enriched_nodes} node(s)."
            if alternative:
                message = (f"Alternative STRING reference taxon {taxid}; annotation taxon {source_taxid}. "
                           "Identifier matches are reference candidates; no orthology was inferred and no sample co-expression or annotation overlay was applied.")
            if result.get("STRING_edges") == 0:
                message += f" {result['nodes']} mapped nodes. No STRING edges met the selected settings."
            status = "no interactions" if result.get("STRING_edges") == 0 else "complete"
            row = status_row("STRING PPI", True, status, message, result)
            row["interactive_figures"] = "; ".join(figures)
            statuses.append(row)
            print(f"INTEGRATED STRING PPI\t{status}\t{len(figures)} interactive figure(s)", flush=True)
        except Exception as exc:
            # Preserve mapping diagnostics even when no STRING protein resolves.
            copy_if_present(string_root / "Intermediate files" / "STRING identifier mapping.tsv", output_root / "string_identifier_mapping.tsv")
            copy_if_present(string_root / "Intermediate files" / "STRING unmapped identifiers.tsv", output_root / "string_unmapped_identifiers.tsv")
            status, message = "error", str(exc)
            if isinstance(exc, StringTaxonSelectionError):
                status = "unavailable"
            elif backend is not None and isinstance(exc, backend.StringIdentifierUnavailable):
                status = "no overlap"
            elif backend is not None and isinstance(exc, backend.StringTaxonUnavailable):
                status = "unavailable"
                message = f"STRING skipped because exact taxon {taxid} is absent from the STRING v12 organism catalog."
            row = status_row("STRING PPI", True, status, message)
            if taxid is not None:
                row["organism"] = str(taxid)
            statuses.append(row)
            print(f"WARNING: Integrated STRING PPI could not complete: {message}", file=sys.stderr, flush=True)
    else:
        statuses.append(status_row("STRING PPI", False, "not requested", "Disabled in the combined-run settings."))
    remove_standalone_products(string_root)

    for filename in ("regulon_enrichment.tsv", "regulon_coverage.tsv"):
        (output_root / filename).unlink(missing_ok=True)
    if regulon_enabled:
        try:
            if backend is None:
                raise ValueError(backend_error or "Scientific Expansion backend is unavailable.")
            from conditional_analysis import regulon_enrichment
            rows, coverage = regulon_enrichment(
                backend, wsl_compatible_path(config.get("integrated_pathway_term2gene")),
                config.get("annotation_organism", ""), output_root,
                int(config.get("min_gene_set_size", 3)), int(config.get("max_gene_set_size", 500)),
            )
            if rows:
                write_tsv(output_root / "regulon_enrichment.tsv", rows)
            write_tsv(output_root / "regulon_coverage.tsv", coverage)
            statuses.append(status_row("Regulon enrichment", True, "complete",
                f"{len(rows)} tests across higher and lower DE foregrounds; BH applied within each direction."))
        except Exception as exc:
            statuses.append(status_row("Regulon enrichment", True, "unavailable", str(exc)))
            print(f"WARNING: Regulon enrichment unavailable: {exc}", file=sys.stderr, flush=True)
    status_path = output_root / "integrated_database_status.tsv"
    write_tsv(status_path, statuses)
    summary = {
        "status": "complete" if all(row["status"] in {"complete", "not requested"} for row in statuses) else "complete_with_warnings",
        "modules": statuses,
    }
    (output_root / "integrated_external_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run pathway and STRING inside one combined functional analysis")
    parser.add_argument("config")
    parser.add_argument("--annotation-unavailable", action="store_true")
    args = parser.parse_args()
    result = run(Path(args.config).resolve(), annotation_unavailable=args.annotation_unavailable)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
