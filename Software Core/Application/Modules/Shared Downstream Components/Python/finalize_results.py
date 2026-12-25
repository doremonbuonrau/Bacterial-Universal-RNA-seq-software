#!/usr/bin/env python3
"""Create one Excel-first result package and compact verified intermediates."""
from __future__ import annotations

import json
import gzip
import io
import hashlib
import math
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Iterable
from xml.sax.saxutils import escape as xml_escape

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, ERROR_CODES
from openpyxl.compat.strings import safe_string
from openpyxl.styles import Alignment, Border, Font, NamedStyle, PatternFill, Side
from openpyxl.utils import get_column_letter


EXCEL_MAX_DATA_ROWS = 1_048_575
HEADER_FILL = PatternFill("solid", fgColor="417A4B")
SUBHEADER_FILL = PatternFill("solid", fgColor="E6F2E8")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
BODY_FONT = Font(name="Calibri", size=11, color="1E2A22")
TITLE_FONT = Font(name="Calibri", size=16, bold=True, color="2A5534")
FAINT_SIDE = Side(style="thin", color="DCE5DF")
FAINT_BORDER = Border(left=FAINT_SIDE, right=FAINT_SIDE, top=FAINT_SIDE, bottom=FAINT_SIDE)


TABLES: dict[str, list[tuple[str, str]]] = {
    "de": [
        ("Differential expression", "differential_expression.tsv"),
        ("Fitted DE design", "de_design_matrix.tsv"),
        ("DE contrast weights", "de_contrast_weights.tsv"),
        ("Effect threshold tests", "de_effect_threshold.tsv"),
        ("edgeR tagwise dispersion", "edger_tagwise_dispersion.tsv"),
        ("All contrasts", "differential_expression_all_contrasts.tsv"),
        ("All contrast rows", "differential_expression_long.tsv"),
        ("Contrast summary", "contrast_manifest.tsv"),
        ("Advanced analysis status", "advanced_de_analysis_status.tsv"),
        ("P-value diagnostic", "de_pvalue_histogram.tsv"),
        ("Gene ranks", "de_gene_rank.tsv"),
        ("DE overlap intersections", "de_overlap_intersections.tsv"),
        ("DE overlap members", "de_overlap_members.tsv"),
        ("Fold-change comparisons", "fold_change_comparisons.tsv"),
        ("Sample expression summary", "sample_expression_distribution.tsv"),
        ("Sample correlations", "sample_correlation_matrix.tsv"),
        ("Sample clustering", "sample_hierarchical_clustering.tsv"),
        ("PCA coordinates", "sample_pca_coordinates.tsv"),
        ("Source of variation", "source_of_variation.tsv"),
        ("Single-gene expression", "single_gene_expression.tsv"),
        ("Top variable expression", "top_variable_gene_expression.tsv"),
        ("Condition means", "expression_condition_means.tsv"),
        ("Expression trend clusters", "expression_trend_clusters.tsv"),
        ("Expression trend centroids", "expression_trend_centroids.tsv"),
        ("Batch-adjusted plot matrix", "batch_corrected_plot_expression.tsv"),
        ("Normalized counts", "normalized_counts.tsv"),
        ("Filtered raw counts", "filtered_raw_counts.tsv"),
        ("Plot expression", "plot_expression_matrix.tsv"),
        ("Sample metadata", "analysis_metadata.tsv"),
        ("IGV track audit", "differential_expression_igv_track_data.tsv"),
        ("KEGG map summary", "kegg_map_summary.tsv"),
        ("KEGG matched pathways", "kegg_matched_pathways.tsv"),
        ("KEGG mapped genes", "kegg_map_genes.tsv"),
        ("KEGG mapping audit", "kegg_map_audit.tsv"),
        ("KEGG map nodes", "kegg_map_nodes.tsv"),
        ("KEGG reconstruction audit", "kegg_reconstruction_audit.tsv"),
    ],
    "enrichment": [
        ("Enrichment results", "enrichment_results.tsv"),
        ("Selected genes", "selected_genes_used.tsv"),
        ("Gene universe", "gene_universe_used.tsv"),
        ("Annotation mapping", "annotation_mapping_used.tsv"),
        ("Tested gene mapping coverage", "tested_gene_mapping_coverage.tsv"),
        ("Tested genes without mapping", "tested_genes_without_mapping.tsv"),
        ("Direct annotation mapping", "annotation_mapping_direct.tsv"),
        ("GO propagated mapping", "go_propagated_annotations.tsv"),
        ("Database provenance", "database_provenance.tsv"),
        ("Knowledge mining status", "knowledge_mining_capabilities.tsv"),
        ("GSON snapshot provenance", "gson_snapshot_provenance.tsv"),
        ("Multi-contrast enrichment", "multi_contrast_enrichment.tsv"),
        ("KEGG statistical enrichment", "kegg_clusterprofiler_results.tsv"),
        ("Leading edge genes", "leading_edge_genes.tsv"),
        ("GSEA ranked metric", "gsea_ranked_metric.tsv"),
        ("GSEA native pathway hits", "gsea_pathway_hits.tsv"),
        ("GSEA profile validation", "gsea_profile_validation.tsv"),
        ("GSEA running scores", "gsea_running_score_profiles.tsv"),
        ("Enrichment rich factor", "enrichment_rich_factor.tsv"),
        ("Enrichment circular summary", "enrichment_circos_summary.tsv"),
        ("GO ontology nodes", "go_ontology_nodes.tsv"),
        ("GO ontology edges", "go_ontology_edges.tsv"),
        ("GO DAG focus nodes", "go_dag_focus_nodes.tsv"),
        ("GO level distribution", "go_level_distribution.tsv"),
        ("GO category summary", "go_category_summary.tsv"),
        ("GO gene length annotations", "go_gene_length_annotations.tsv"),
        ("GO semantic clusters", "go_semantic_similarity_clusters.tsv"),
        ("GO semantic matrix", "go_semantic_similarity_matrix.tsv"),
        ("GO binary-cut clusters", "go_binary_cut_clusters.tsv"),
        ("GO binary-cut keywords", "go_binary_cut_cluster_keywords.tsv"),
        ("GO binary-cut exclusions", "go_binary_cut_exclusions.tsv"),
        ("GO GOSemSim matrix", "go_gosemsim_matrix.tsv"),
        ("GO gene similarity", "go_gene_semantic_similarity.tsv"),
        ("GO gene cluster similarity", "go_gene_cluster_similarity.tsv"),
        ("GO simplified enrichment", "go_simplified_enrichment.tsv"),
        ("GO redundancy map", "go_redundancy_map.tsv"),
        ("GO cellular components", "go_cellular_component_summary.tsv"),
    ],
    "network": [
        ("Module assignments", "module_assignments.tsv"),
        ("Network edges", "network_edges.tsv"),
        ("Network nodes", "network_nodes.tsv"),
        ("Module eigengenes", "module_eigengenes.tsv"),
        ("Module trait associations", "module_trait_associations.tsv"),
        ("Expression used", "network_expression_used.tsv"),
        ("Sample metadata", "network_metadata_used.tsv"),
        ("Soft threshold diagnostics", "soft_threshold_diagnostics.tsv"),
        ("CEMiTool beta diagnostics", "CEMiTool_beta_diagnostics.tsv"),
        ("Module GO enrichment", "network_module_go_enrichment.tsv"),
        ("Module expression Z scores", "module_expression_zscores.tsv"),
        ("Module expression trends", "module_expression_trends.tsv"),
    ],
}

# The functional workflow executes enrichment and network inference in one job.
# Keep every user-facing table in one verified workbook while retaining the
# original single-module definitions for backward compatibility.
TABLES["enrichment"].extend([
    ("ORA", "enrichment_pooled.tsv"), ("ORA (upregulated genes)", "enrichment_higher.tsv"), ("ORA (downregulated genes)", "enrichment_lower.tsv"),
    ("ORA annotation coverage", "ora_annotation_coverage.tsv"), ("ORA unmapped genes", "ora_unmapped_genes.tsv"),
    ("Full tested DE genes", "de_tested_genes.tsv"), ("Full higher DE genes", "de_higher_genes.tsv"),
    ("Full lower DE genes", "de_lower_genes.tsv"), ("Analysis coverage", "analysis_coverage.tsv")])
TABLES["network"].extend([("Network interpretation", "network_interpretation.tsv"), ("Analysis coverage", "analysis_coverage.tsv")])

TABLES["combined"] = [
    *TABLES["enrichment"],
    *TABLES["network"],
    ("Regulon enrichment", "regulon_enrichment.tsv"),
    ("Regulon coverage", "regulon_coverage.tsv"),
    ("Pathway enrichment", "pathway_enrichment_results.tsv"),
    ("Pathway gene mapping", "pathway_gene_mapping.tsv"),
    ("STRING PPI edges", "string_ppi_edges.tsv"),
    ("STRING PPI nodes", "string_ppi_nodes.tsv"),
    ("STRING identifier mapping", "string_identifier_mapping.tsv"),
    ("STRING unmapped IDs", "string_unmapped_identifiers.tsv"),
    ("External database status", "integrated_database_status.tsv"),
]

TABLES["combined"] = list(dict.fromkeys(TABLES["combined"]))

SUMMARY_FILES = {
    "de": "analysis_summary.json",
    "enrichment": "enrichment_summary.json",
    "network": "network_summary.json",
    "combined": "combined_summary.json",
}

AUTOMATIC_FIGURES = {
    "de": {
        "ma_interactive.html",
        "pca_interactive.html",
        "sample_expression_distributions_interactive.html",
        "sample_correlation_interactive.html",
        "sample_dendrogram_interactive.html",
        "sample_pca_3d_interactive.html",
        "source_of_variation_interactive.html",
        "de_pvalue_histogram_interactive.html",
        "de_gene_rank_interactive.html",
        "top_variable_genes_heatmap_interactive.html",
        "single_gene_expression_interactive.html",
        "de_upset_interactive.html",
        "de_venn_interactive.html",
        "fold_change_comparison_interactive.html",
        "expression_trend_clusters_interactive.html",
        "kegg_pathway_maps_interactive.html",
    },
    "enrichment": {
        "enrichment_bar_interactive.html",
        "enrichment_dot_interactive.html",
        "enrichment_network_interactive.html",
        "gene_term_network_interactive.html",
        "gsea_term_profiles_interactive.html",
        "gsea_multi_term_running_score_interactive.html",
        "gsea_global_es_interactive.html",
        "gsea_nes_significance_interactive.html",
        "enrichment_rich_factor_interactive.html",
        "enrichment_circos_interactive.html",
        "enrichment_gene_term_chord_interactive.html",
        "go_dag_interactive.html",
        "go_annotation_landscape_interactive.html",
        "go_semantic_similarity_interactive.html",
        "go_binary_cut_clusters_interactive.html",
        "go_semantic_dendrogram_interactive.html",
        "multi_contrast_enrichment_interactive.html",
        "go_cellular_component_interactive.html",
    },
    "network": {
        "gene_network_interactive.html",
        "module_trait_interactive.html",
        "module_eigengenes_interactive.html",
        "module_expression_heatmap_interactive.html",
        "module_expression_trends_interactive.html",
    },
}
AUTOMATIC_FIGURES["combined"] = AUTOMATIC_FIGURES["enrichment"] | AUTOMATIC_FIGURES["network"]
AUTOMATIC_FIGURES["combined"].update({
    "pathway_enrichment_bar_interactive.html",
    "pathway_enrichment_dot_interactive.html",
    "pathway_enrichment_network_interactive.html",
    "pathway_gene_term_network_interactive.html",
    "string_ppi_gene_network_interactive.html",
})

# These small machine-readable tables are the only TSV files retained after
# workbook verification because another module may consume them directly.
# Every other recognized table is already preserved as a worksheet.
HANDOFF_TABLES = {
    "de": {"differential_expression.tsv", "normalized_counts.tsv", "analysis_metadata.tsv"},
    "enrichment": {"enrichment_results.tsv"},
    "network": {"network_edges.tsv", "network_nodes.tsv", "module_assignments.tsv"},
}
HANDOFF_TABLES["enrichment"].update({"go_binary_cut_clusters.tsv", "go_binary_cut_cluster_keywords.tsv", "go_binary_cut_exclusions.tsv"})
HANDOFF_TABLES["enrichment"].update({"gsea_ranked_metric.tsv", "gsea_pathway_hits.tsv", "gsea_profile_validation.tsv"})
HANDOFF_TABLES["enrichment"].update({"enrichment_pooled.tsv", "enrichment_higher.tsv", "enrichment_lower.tsv", "ora_annotation_coverage.tsv",
    "ora_unmapped_genes.tsv", "de_tested_genes.tsv", "de_higher_genes.tsv", "de_lower_genes.tsv", "analysis_coverage.tsv"})
HANDOFF_TABLES["network"].update({"network_interpretation.tsv", "analysis_coverage.tsv"})
HANDOFF_TABLES["enrichment"].add("tested_gene_mapping_coverage.tsv")
HANDOFF_TABLES["combined"] = HANDOFF_TABLES["enrichment"] | HANDOFF_TABLES["network"] | {"regulon_enrichment.tsv", "regulon_coverage.tsv"}


DE_HANDOFF_FOLDERS = {
    "go": "GO Enrichment and Pathways Input",
    "network": "Co-expression and Networks Input",
    "pathway": "Pathway Database Analysis Input",
    "string": "STRING Protein Associations Input",
}
DE_HANDOFF_CONTAINER = "Inputs for other modules"
COMBINED_MAIN_REPORTS = {
    "functional enrichment and co-expression interactive.html",
    "functional enrichment and co-expression analysis.html",
}


def _de_handoff_relative_path(key: str) -> Path:
    return Path(DE_HANDOFF_CONTAINER) / DE_HANDOFF_FOLDERS[key]


def _copy_handoff_file(source: Path | None, destination: Path) -> bool:
    """Copy a handoff input without moving or mutating the original analysis file."""
    if source is None or not source.is_file():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        if destination.exists() and source.resolve() == destination.resolve():
            return True
    except OSError:
        pass
    shutil.copy2(source, destination)
    print(f"HANDOFF COPY\t{source} -> {destination}")
    return True


def _write_gene_list(frame: pd.DataFrame, destination: Path, *, padj_cutoff: float, lfc_cutoff: float, significant_only: bool) -> int:
    gene_column = next((c for c in ("gene_id", "gene", "Gene", "id", "ID") if c in frame.columns), frame.columns[0] if len(frame.columns) else None)
    if gene_column is None:
        return 0
    work = frame.copy()
    if significant_only:
        padj_column = next((c for c in ("padj", "FDR", "adj.P.Val", "p.adjust") if c in work.columns), None)
        lfc_column = next((c for c in ("log2FoldChange", "logFC", "log2fc") if c in work.columns), None)
        if padj_column is None or lfc_column is None:
            work = work.iloc[0:0]
        else:
            padj = pd.to_numeric(work[padj_column], errors="coerce")
            lfc = pd.to_numeric(work[lfc_column], errors="coerce")
            work = work.loc[padj.le(padj_cutoff) & lfc.abs().ge(lfc_cutoff)].copy()
    genes = work[[gene_column]].copy()
    genes.columns = ["gene_id"]
    genes["gene_id"] = genes["gene_id"].astype("string").str.strip()
    genes = genes.loc[genes["gene_id"].notna() & genes["gene_id"].ne("")].drop_duplicates()
    destination.parent.mkdir(parents=True, exist_ok=True)
    genes.to_csv(destination, sep="\t", index=False)
    return len(genes)


def _copy_reference_support(config: dict[str, Any], config_path: Path, de_table: Path, targets: list[Path]) -> dict[str, Any]:
    """Collect the RNA-processing reference once and copy it into each DE handoff folder.

    The online GO/network annotation code already knows how to discover the original
    RNA-processing reference behind a downstream project. Reuse that discovery here so
    every future-module handoff is self-contained instead of depending on sibling folders.
    """
    report: dict[str, Any] = {"tables": [], "reference_fasta": "", "analysis_gene_fasta": "", "warnings": []}
    try:
        import online_annotation as oa
    except Exception as exc:
        report["warnings"].append(f"Reference discovery helper could not be loaded: {exc}")
        return report

    discovery_cfg = dict(config)
    discovery_cfg["result_file"] = os.fspath(de_table)
    discovery_cfg["expression_file"] = os.fspath(de_table.parent / "normalized_counts.tsv")
    # A selected annotation/sequence parent is context; result/config ancestors are not.
    context_roots = []
    for key in ("annotation_file", "gene_annotation_file", "gene_metadata_file", "coordinate_file", "annotation_sequence_file"):
        path = Path(str(config.get(key, "")).strip()) if str(config.get(key, "")).strip() else None
        if path is not None and path.is_absolute() and path.is_file():
            context_roots.append(path.parent.resolve())
    try:
        tables, fastas, _configs = oa.discover_identifier_context("enrichment", discovery_cfg, config_path, authorized_roots=context_roots)
    except Exception as exc:
        report["warnings"].append(f"Reference discovery failed: {exc}")
        return report

    # Prefer the exact coordinate/annotation file used by DE, then compact RNA-processing
    # metadata/GFF/SAF tables found by the shared discovery code. Avoid copying arbitrary
    # unrelated tables from sibling analyses.
    direct_annotation = Path(str(config.get("annotation_file", "")).strip()) if str(config.get("annotation_file", "")).strip() else None
    ordered_tables: list[Path] = []
    if direct_annotation is not None and direct_annotation.is_absolute() and direct_annotation.is_file() and any(direct_annotation.resolve().is_relative_to(root) for root in context_roots):
        ordered_tables.append(direct_annotation)
    ordered_tables.extend(tables)
    seen: set[str] = set()
    selected_tables: list[Path] = []
    allowed_names = {name.casefold() for name in getattr(oa, "REFERENCE_TABLE_NAMES", ())}
    for path in ordered_tables:
        if not path.is_file():
            continue
        key = os.fspath(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        # The explicitly configured DE annotation is always legitimate. Other sources
        # are limited to known compact reference-support filenames.
        if direct_annotation is not None and path.resolve() == direct_annotation.resolve():
            selected_tables.append(path)
        elif path.name.casefold() in allowed_names:
            selected_tables.append(path)

    # Build an identifier bridge/coordinate map to rank candidate FASTAs by whether they
    # can actually reconstruct the genes in this DE result.
    try:
        de_frame = read_table(de_table)
        gene_col = next((c for c in ("gene_id", "gene", "Gene", "id", "ID") if c in de_frame.columns), de_frame.columns[0])
        gene_ids = [str(v).strip() for v in de_frame[gene_col].dropna().tolist() if str(v).strip()]
        gene_ids = list(dict.fromkeys(gene_ids))
        aliases, coordinates, bridge_sources = oa.build_identifier_bridge(gene_ids, selected_tables)
        alias_index = oa._requested_alias_index(aliases)
        relevant_tables = []
        for path in selected_tables:
            try:
                parsed = oa._read_gff_groups(path) if path.name.lower().endswith((".gff", ".gff3", ".gtf", ".gff.gz", ".gff3.gz", ".gtf.gz")) else oa._read_delimited_groups(path)
                if any(len(oa._match_local_tokens(tokens, alias_index)) == 1 for tokens, _coord in parsed):
                    relevant_tables.append(path)
                else:
                    report["warnings"].append(f"Reference table has no unambiguous analysis-gene overlap and was not attached: {path}")
            except Exception as exc:
                report["warnings"].append(f"Reference table could not be verified and was not attached: {path}: {exc}")
        selected_tables = relevant_tables
        aliases, coordinates, bridge_sources = oa.build_identifier_bridge(gene_ids, selected_tables)
    except Exception as exc:
        gene_ids, aliases, coordinates, bridge_sources = [], {}, {}, []
        selected_tables = []
        report["warnings"].append(f"Identifier bridge could not be prepared for the handoff: {exc}")

    # Only explicit retained GO identifiers become a mapping; product descriptions
    # and cross-species homology labels never supply invented GO assignments.
    if gene_ids and aliases:
        _annotations, local_go, _functions = oa.extract_retained_annotation(gene_ids, aliases, selected_tables)
        if local_go:
            mapping = pd.DataFrame(local_go)[["gene_id", "term_id", "term_name", "source"]].drop_duplicates()
            for target in targets:
                mapping.to_csv(target / "gene to term mapping.tsv", sep="\t", index=False)
            report["explicit_go_mapping"] = {"name": "gene to term mapping.tsv", "links": len(mapping),
                                              "genes": int(mapping["gene_id"].nunique()), "source": "User-supplied retained annotation"}

    # Copy reference support tables using stable names. Preserve multiple useful tables
    # without allowing basename collisions to silently overwrite each other.
    canonical = {
        "gene_metadata.tsv": "gene metadata.tsv",
        "gene metadata.tsv": "gene metadata.tsv",
        "gene_coordinates.tsv": "gene coordinates.tsv",
        "gene coordinates.tsv": "gene coordinates.tsv",
        "features.saf": "features.saf",
        "annotation.normalized.gff3": "annotation normalized.gff3",
        "annotation.normalized.gff": "annotation normalized.gff",
        "annotation.original.gff3": "annotation original.gff3",
        "annotation.original.gff": "annotation original.gff",
        "annotation.original.gtf": "annotation original.gtf",
    }
    copied_names: set[str] = set()
    for source in selected_tables:
        name = canonical.get(source.name.casefold(), display_filename(source.name))
        if name.casefold() in copied_names:
            continue
        copied_names.add(name.casefold())
        for target in targets:
            _copy_handoff_file(source, target / "Reference support" / name)
        report["tables"].append({"name": name, "source": os.fspath(source)})

    if gene_ids and aliases:
        bridge_rows = []
        source_text = ";".join(bridge_sources)
        for gene in gene_ids:
            bridge_rows.append({"gene_id": gene, "aliases": ";".join(sorted(aliases.get(gene, {gene}))), "bridge_sources": source_text})
        bridge_frame = pd.DataFrame(bridge_rows)
        for target in targets:
            bridge_path = target / "Reference support" / "identifier bridge.tsv"
            bridge_path.parent.mkdir(parents=True, exist_ok=True)
            bridge_frame.to_csv(bridge_path, sep="\t", index=False)

    # Test candidate FASTAs by real coordinate reconstruction; this prevents a nearby
    # unrelated genome from being copied when several projects live under one parent.
    best_fasta: Path | None = None
    best_count = -1
    best_sequence_tmp: Path | None = None
    scratch = de_table.parent / ".handoff reference test.fasta"
    if gene_ids and coordinates:
        for fasta in fastas:
            if not fasta.is_file():
                continue
            try:
                scratch.unlink(missing_ok=True)
                _records, found = oa.extract_reference_gene_queries(fasta, gene_ids, coordinates, scratch)
                count = len(found)
            except Exception:
                count = 0
            if count > 0 and count > best_count:
                best_count = count
                best_fasta = fasta
                if scratch.is_file():
                    best_sequence_tmp = de_table.parent / ".handoff best gene sequences.fasta"
                    shutil.copy2(scratch, best_sequence_tmp)
            if count == len(gene_ids) and count > 0:
                break
        scratch.unlink(missing_ok=True)

    if best_fasta is not None and best_fasta.is_file():
        for target in targets:
            _copy_handoff_file(best_fasta, target / "Reference support" / "reference.fasta")
        report["reference_fasta"] = os.fspath(best_fasta)
        # Keep the verified coding file separate from the coordinate annotation.
        for suffix in ("gtf", "gff3", "gff"):
            original = best_fasta.with_name("coding-reference." + suffix)
            if original.is_file():
                for target in targets:
                    dest = target / "Reference support" / ("annotation original." + suffix)
                    if not dest.exists():
                        _copy_handoff_file(original, dest)
                break
    else:
        report["warnings"].append("No retained reference FASTA could be confidently attached to the DE handoff.")

    if best_sequence_tmp is not None and best_sequence_tmp.is_file() and best_count > 0:
        for target in targets:
            _copy_handoff_file(best_sequence_tmp, target / "Reference support" / "analysis gene sequences.fasta")
        report["analysis_gene_fasta"] = f"{best_count} genes reconstructed from retained reference"
        best_sequence_tmp.unlink(missing_ok=True)

    return report


def create_de_downstream_handoffs(config: dict[str, Any], output_dir: Path, config_path: Path) -> None:
    """Create self-contained, module-specific input folders after DE finishes."""
    de_table = output_dir / "differential_expression.tsv"
    normalized = output_dir / "normalized_counts.tsv"
    metadata = output_dir / "analysis_metadata.tsv"
    if not de_table.is_file():
        raise ValueError("Required DE result table is missing: " + os.fspath(de_table))

    def result_ids(frame: pd.DataFrame, path: Path) -> set[str]:
        if frame.empty or not {"gene_id", "padj", "log2FoldChange"}.issubset(frame.columns):
            raise ValueError("Required DE result table is empty or lacks result columns: " + path.name)
        ids = frame["gene_id"].astype("string")
        if ids.isna().any() or ids.str.strip().eq("").any() or ids.duplicated().any() or ids.ne(ids.str.strip()).any():
            raise ValueError("DE gene identifiers must be unique, non-empty and have no surrounding whitespace: " + path.name)
        for column in ("padj", "log2FoldChange"):
            if (frame[column].notna() & pd.to_numeric(frame[column], errors="coerce").isna()).any():
                raise ValueError("DE result contains a non-numeric " + column + ": " + path.name)
        return set(ids)

    de_frame = read_table(de_table)
    primary_ids = result_ids(de_frame, de_table)
    contrast_dir = output_dir / "contrasts"
    contrast_files = sorted(path for path in contrast_dir.iterdir() if path.is_file() and path.suffix.lower() == ".tsv") if contrast_dir.is_dir() else []
    requested = config.get("test_levels") or config.get("test_level") or []
    if isinstance(requested, str):
        requested = [requested]
    expected_count = len({str(value) for value in requested if value is not None and str(value).strip()})
    if config.get("all_pairwise"):
        expected_count = expected_count * (expected_count + 1) // 2
    manifest_path = output_dir / "contrast_manifest.tsv"
    if manifest_path.is_file():
        manifest_frame = read_table(manifest_path)
        if "file" not in manifest_frame.columns or manifest_frame.empty or manifest_frame["file"].isna().any():
            raise ValueError("DE contrast manifest is incomplete.")
        declared = []
        for value in manifest_frame["file"]:
            relative = Path(str(value))
            path = output_dir / relative
            if relative.is_absolute() or relative.parent != Path("contrasts") or not path.resolve().is_relative_to(contrast_dir.resolve()):
                raise ValueError("DE contrast manifest path escapes its contrast folder.")
            declared.append(path)
        if len({str(path).casefold() for path in declared}) != len(declared) or set(declared) != set(contrast_files):
            raise ValueError("DE contrast files are missing, duplicated or not listed in the manifest.")
    if expected_count > 1 and len(contrast_files) != expected_count:
        raise ValueError("DE contrast outputs are incomplete for the requested test levels.")
    contrast_frames = []
    names = set()
    for contrast_file in contrast_files:
        contrast_frame = read_table(contrast_file)
        if result_ids(contrast_frame, contrast_file) != primary_ids:
            raise ValueError("DE contrasts do not contain the same complete tested-gene set: " + contrast_file.name)
        safe = display_filename(contrast_file.stem) or "contrast"
        if safe.casefold() in names:
            raise ValueError("DE contrast handoff filenames would collide: " + safe)
        names.add(safe.casefold())
        contrast_frames.append((contrast_file, contrast_frame, safe))

    handoff_root = output_dir / DE_HANDOFF_CONTAINER
    handoff_root.mkdir(parents=True, exist_ok=True)
    folders = {key: output_dir / _de_handoff_relative_path(key) for key in DE_HANDOFF_FOLDERS}
    for folder in folders.values():
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)

    padj_cutoff = float(config.get("padj_cutoff", 0.05))
    lfc_cutoff = float(config.get("lfc_cutoff", 1.0))

    # GO / enrichment receives the complete DE result and explicit tested-gene universe.
    _copy_handoff_file(de_table, folders["go"] / "differential expression.tsv")
    _write_gene_list(de_frame, folders["go"] / "gene universe.tsv", padj_cutoff=padj_cutoff, lfc_cutoff=lfc_cutoff, significant_only=False)
    sig_count = _write_gene_list(de_frame, folders["go"] / "significant genes.tsv", padj_cutoff=padj_cutoff, lfc_cutoff=lfc_cutoff, significant_only=True)

    if len(contrast_frames) > 1:
        long_path = output_dir / "differential_expression_long.tsv"
        if not long_path.is_file():
            raise ValueError("The complete comparison handoff is missing.")
        _copy_handoff_file(long_path, folders["go"] / "all comparisons.tsv")

    # Co-expression uses all appropriately normalized genes, not only DEGs.
    _copy_handoff_file(normalized, folders["network"] / "normalized counts.tsv")
    _copy_handoff_file(metadata, folders["network"] / "sample metadata.tsv")
    _copy_handoff_file(de_table, folders["network"] / "differential expression reference.tsv")

    # Pathway ORA and STRING are gene-list consumers, so prebuild the DE-selected set.
    _write_gene_list(de_frame, folders["pathway"] / "selected genes.tsv", padj_cutoff=padj_cutoff, lfc_cutoff=lfc_cutoff, significant_only=True)
    _write_gene_list(de_frame, folders["pathway"] / "all tested genes.tsv", padj_cutoff=padj_cutoff, lfc_cutoff=lfc_cutoff, significant_only=False)
    _copy_handoff_file(de_table, folders["pathway"] / "differential expression reference.tsv")
    _write_gene_list(de_frame, folders["string"] / "selected genes.tsv", padj_cutoff=padj_cutoff, lfc_cutoff=lfc_cutoff, significant_only=True)
    _copy_handoff_file(de_table, folders["string"] / "differential expression reference.tsv")

    # Preserve every contrast as a ready-to-use DE table/gene list when multi-contrast
    # analysis was requested. The primary files above still correspond to the first
    # reported contrast for backward compatibility.
    for contrast_file, contrast_frame, safe in contrast_frames:
        _copy_handoff_file(contrast_file, folders["go"] / "Contrasts" / f"{safe}.tsv")
        for key in ("pathway", "string"):
            _write_gene_list(contrast_frame, folders[key] / "Contrasts" / f"{safe} selected genes.tsv", padj_cutoff=padj_cutoff, lfc_cutoff=lfc_cutoff, significant_only=True)

    # Attach the RNA-processing reference/identifier context to every folder. This is
    # especially important for local bacterial locus tags used by GO and STRING.
    reference_report = _copy_reference_support(config, config_path, de_table, [folders["go"], folders["network"]])

    manifest = {
        "schema_version": 1,
        "source_analysis": os.fspath(output_dir),
        "de_engine": config.get("engine", ""),
        "significance_rule": {"adjusted_p_value_lte": padj_cutoff, "absolute_log2_fold_change_gte": lfc_cutoff},
        "primary_significant_gene_count": sig_count,
        "reference_support": reference_report,
        "modules": {
            "GO Enrichment and Pathways": {"folder": os.fspath(_de_handoff_relative_path("go")), "primary_input": "differential expression.tsv", "universe": "gene universe.tsv"},
            "Co-expression and Networks": {"folder": os.fspath(_de_handoff_relative_path("network")), "expression": "normalized counts.tsv", "metadata": "sample metadata.tsv"},
            "Pathway Database Analysis": {"folder": os.fspath(_de_handoff_relative_path("pathway")), "selected_genes": "selected genes.tsv", "universe": "all tested genes.tsv", "reference_support_required": False},
            "STRING Protein Associations": {"folder": os.fspath(_de_handoff_relative_path("string")), "genes": "selected genes.tsv", "reference_support_required": False},
        },
    }
    for key, folder in folders.items():
        (folder / "handoff manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    readmes = {
        "go": "Use 'differential expression.tsv' as the DE result table and 'gene universe.tsv' as the optional custom universe. Reference support is bundled for online identifier/sequence annotation.\n",
        "network": "Use 'normalized counts.tsv' as the expression matrix and 'sample metadata.tsv' as metadata. Build co-expression from all normalized genes rather than only significant DEGs. Reference support is bundled for online functional annotation.\n",
        "pathway": "Use 'selected genes.tsv' as the selected list and 'all tested genes.tsv' as the required background/universe. Then choose KEGG, TERM2GENE, BioCyc, or MetaCyc inside Pathway Database Analysis. No genome/reference copy is required by this module.\n",
        "string": "Use 'selected genes.tsv' as the STRING gene/protein list. Confirm the organism/taxonomy ID in STRING Protein Associations before retrieval. If a co-expression network is produced later, its edge table can be added as the optional expression-network layer. No genome/reference copy is required by this module.\n",
    }
    for key, text in readmes.items():
        (folders[key] / "README.txt").write_text(text, encoding="utf-8")

    print(f"DE_HANDOFFS\tCreated {DE_HANDOFF_CONTAINER}: " + ", ".join(DE_HANDOFF_FOLDERS.values()))


def load_config(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file() and path.with_suffix(path.suffix + ".gz").is_file():
        path = path.with_suffix(path.suffix + ".gz")
    with (gzip.open(path, "rt", encoding="utf-8-sig") if path.suffix == ".gz" else path.open("r", encoding="utf-8-sig")) as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError("The downstream configuration must be a JSON object.")
    return value


def workbook_name(mode: str, config: dict[str, Any]) -> str:
    if mode == "de":
        labels = {"deseq2": "DESeq2", "edger": "edgeR", "limma": "limma-voom", "limma-voom": "limma-voom", "voom": "limma-voom"}
        engine = labels.get(str(config.get("engine", "")).lower(), "Differential expression")
        return f"{engine} analysis results.xlsx"
    if mode == "enrichment":
        return "GO analysis results.xlsx"
    if mode == "combined":
        return "Functional enrichment and co-expression results.xlsx"
    return "Co-expression analysis results.xlsx"


def display_filename(value: str) -> str:
    """Return the user-facing filename without underscore separators."""
    return re.sub(r"\s+", " ", value.replace("_", " ")).strip()


def clean_cell(value: Any) -> Any:
    if value is None or type(value) in (int, bool):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else None
    if type(value) is not str:
        try:
            if pd.isna(value):
                return None
        except Exception:
            pass
        if hasattr(value, "item"):
            try:
                value = value.item()
            except Exception:
                pass
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)
        # Prevent a gene identifier or annotation beginning with '=' from being
        # interpreted as an Excel formula.
        if value.startswith("="):
            value = "'" + value
    return value


def identifier_columns(headers):
    names = {"id", "geneid", "locus_tag", "gene", "source", "target", "seqid", "protein",
             "accession", "gene id", "sample id", "locus tag", "contig", "chromosome"}
    return {name for name in headers if name.lower() in names or name.lower().endswith("_id")}


def read_result_sheet(book, *, sheet_name, nrows=None):
    cached = cached_report_sheet(book, sheet_name, nrows)
    headers = pd.Index(cached[0]) if cached is not None else book.parse(sheet_name=sheet_name, nrows=0).columns
    identifiers = identifier_columns(headers)
    name = book.sheet_names[sheet_name] if isinstance(sheet_name, int) else sheet_name
    if str(name).replace("-", "_").replace(" ", "_").casefold() == "multi_contrast_enrichment":
        identifiers.update(column for column in headers if column.casefold() in {"cluster", "contrast", "comparison"})
    identifiers = sorted(identifiers)
    # Protect literal IDs such as "NA" from the parser's missing-value rules.
    prefix = "__bra_identifier__"
    converters = {name: lambda value: prefix + ("" if value is None or
                  isinstance(value, float) and math.isnan(value) else str(value)) for name in identifiers}
    try:
        frame = (pd.io.parsers.TextParser(cached, header=0, converters=converters, skip_blank_lines=False).read(nrows=nrows)
                 if cached is not None else book.parse(sheet_name=sheet_name, nrows=nrows, converters=converters))
    except (ValueError, TypeError, KeyError, IndexError):
        if cached is None:
            raise
        book._bra_report_cache = {}
        return read_result_sheet(book, sheet_name=sheet_name, nrows=nrows)
    if identifiers:
        for name in identifiers:
            frame[name] = frame[name].str.slice(len(prefix)).replace("", pd.NA).astype("string")
    return frame


def report_cache_directory():
    value = os.environ.get("BRA_DE_TABLE_CACHE_DIR")
    path = Path(value) if value else None
    return path if path and path.is_absolute() and path.name.startswith(".bra-de-report-") and path.is_dir() and not path.is_symlink() else None


def cached_report_sheet(book, sheet_name, nrows):
    directory = report_cache_directory()
    if directory is None:
        return None
    try:
        if not hasattr(book, "_bra_report_cache"):
            manifest = json.loads((directory / "manifest.json").read_bytes())
            path = Path(book._io)
            valid = (manifest["schema"] == 1 and path.name == manifest["workbook"] and
                     hashlib.sha256(path.read_bytes()).hexdigest() == manifest["sha256"])
            book._bra_report_cache = manifest["sheets"] if valid else {}
        name = book.sheet_names[sheet_name] if isinstance(sheet_name, int) else sheet_name
        item = book._bra_report_cache.get(name)
        if item is None or not re.fullmatch(r"sheet-[0-9]+\.json", item["file"]):
            return None
        data = (directory / item["file"]).read_bytes()
        if len(data) != item["bytes"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
            return None
        rows = json.loads(data)
        if (not rows or len(rows) != item["rows"] + 1 or
                any(not isinstance(row, list) or len(row) != item["columns"] for row in rows)):
            return None
        return rows if nrows is None else rows[:nrows + 1]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def save_report_sheet(sheet, columns, rows):
    cache = getattr(sheet.parent, "_bra_report_cache", None)
    if cache is None or any(value in ERROR_CODES or len(value) > 1 and value.startswith("=") for value in columns):
        return
    try:
        def excel_value(value, header=False):
            if value is None:
                return ""
            if isinstance(value, str):
                value = value[:32767]
                return "" if value in ERROR_CODES or header and len(value) > 1 and value.startswith("=") else value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                text = safe_string(value)
                return float(text) if "." in text or "e" in text or "E" in text else int(text)
            return value
        data = [[excel_value(value) for value in row] for row in rows]
        while data and all(value == "" for value in data[-1]):
            data.pop()
        payload = json.dumps([[excel_value(value, header=True) for value in columns], *data], ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        filename = f"sheet-{len(cache['sheets'])}.json"
        (cache["directory"] / filename).write_bytes(payload)
        cache["sheets"][sheet.title] = {"file": filename, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                                      "rows": len(data), "columns": len(columns)}
    except (OSError, ValueError, TypeError):
        # Excel remains authoritative; unsupported cell types use its normal reader.
        pass


def clear_report_cache():
    directory = report_cache_directory()
    if directory is not None:
        for path in directory.iterdir():
            if path.is_file() and (path.name == "manifest.json" or re.fullmatch(r"sheet-[0-9]+\.json", path.name)):
                path.unlink()
        try:
            directory.rmdir()
        except OSError:
            pass


def read_table(path: Path, *, sep="\t", dtype=None, **kwargs) -> pd.DataFrame:
    headers = list(pd.read_csv(path, sep=sep, nrows=0).columns)
    text_names = {
        "gene_id", "sample_id", "term_id", "id", "source", "target", "module",
        "trait", "method", "description", "geneid", "leadingedge", "node_type",
        "edge_type", "seqid", "status", "condition", "batch",
    }
    text_columns = {
        name: "string"
        for name in headers
        if name.lower() in text_names or name.lower().endswith("_id")
    }
    identifiers = identifier_columns(headers)
    if Path(path).name.replace(" ", "_").casefold() == "multi_contrast_enrichment.tsv":
        identifiers.update(name for name in headers if name.casefold() in {"cluster", "contrast", "comparison"})
    if isinstance(dtype, dict):
        identifiers.update(name for name, kind in dtype.items() if kind in (str, "str", "string"))
    types = text_columns if dtype is None else dtype
    if not isinstance(types, dict):
        types = dict.fromkeys(headers, types)
    if identifiers:
        types = {name: kind for name, kind in types.items() if name not in identifiers}
    frame = pd.read_csv(path, sep=sep, dtype=types,
                        converters=dict.fromkeys(identifiers, str), low_memory=False, **kwargs)
    for name in identifiers.intersection(frame.columns):
        frame[name] = frame[name].replace("", pd.NA).astype("string")
    return frame


def read_sample_metadata(path: Path, config: dict[str, Any]) -> pd.DataFrame:
    """Read sample metadata with categorical labels kept lexical and other traits inferred."""
    headers = list(pd.read_csv(path, sep="\t", compression="infer", nrows=0).columns)
    configured = {
        str(value).casefold()
        for value in (config.get("condition_column"), config.get("batch_column"), config.get("sample_column"))
        if value is not None and str(value).strip()
    }
    categorical = configured | {"condition", ".condition", "batch", ".batch"}
    text_columns = {
        name for name in headers
        if name.casefold() in categorical or name.casefold() == "sample_id" or name.casefold().endswith("_id")
    }
    # Read once with pandas inference for numeric/logical traits, then replace
    # lexical fields from a character read so a real label "NA" remains distinct
    # from an empty cell.
    frame = pd.read_csv(path, sep="\t", compression="infer", low_memory=False)
    if text_columns:
        lexical = pd.read_csv(path, sep="\t", compression="infer",
                              usecols=list(text_columns),
                              dtype={name: "string" for name in text_columns},
                              keep_default_na=False, low_memory=False)
        for name in text_columns.intersection(frame.columns):
            frame[name] = lexical[name].replace("", pd.NA).astype("string")
    return frame


def metadata_column(frame: pd.DataFrame, configured: Any, aliases: tuple[str, ...]) -> str | None:
    """Resolve configured metadata names case-insensitively, then known aliases."""
    by_casefold = {str(name).casefold(): str(name) for name in frame.columns}
    if configured is not None and str(configured).strip():
        found = by_casefold.get(str(configured).casefold())
        if found:
            return found
    return next((by_casefold[name.casefold()] for name in aliases if name.casefold() in by_casefold), None)


def safe_sheet_name(value: str) -> str:
    value = re.sub(r"[\\/*?:\[\]]", "-", value).strip() or "Results"
    return value[:31]


def unique_sheet_name(workbook: Workbook, requested: str) -> str:
    base = safe_sheet_name(requested)
    candidate = base
    index = 2
    while candidate in workbook.sheetnames:
        suffix = f" {index}"
        candidate = base[: 31 - len(suffix)] + suffix
        index += 1
    return candidate


def style_data_sheet(sheet, widths: list[int]) -> None:
    sheet.freeze_panes = "A2"
    if sheet.max_column and sheet.max_row:
        sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    for cell in sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = FAINT_BORDER
    sheet.row_dimensions[1].height = 30
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = min(48, max(10, width + 2))
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.font = BODY_FONT
            cell.alignment = Alignment(vertical="top")
            cell.border = FAINT_BORDER
            if isinstance(cell.value, float):
                cell.number_format = "0.0000E+00" if cell.value and abs(cell.value) < 0.0001 else "0.0000"


def add_streaming_styles(workbook: Workbook) -> None:
    body = dict(font=BODY_FONT, alignment=Alignment(vertical="top"), border=FAINT_BORDER)
    for style in (
        NamedStyle(name="report header", font=HEADER_FONT, fill=HEADER_FILL, border=FAINT_BORDER,
                   alignment=Alignment(horizontal="center", vertical="center", wrap_text=True)),
        NamedStyle(name="report body", **body),
        NamedStyle(name="report decimal", number_format="0.0000", **body),
        NamedStyle(name="report scientific", number_format="0.0000E+00", **body),
    ):
        workbook.add_named_style(style)


def styled_stream_cell(sheet, value: Any, style):
    cell = WriteOnlyCell(sheet, value=value)
    if isinstance(style, str):
        cell.style = style
    else:
        # Registered styles remain immutable while these streaming cells are written.
        cell._style = style
    return cell


def _write_scalar_sheet_rows(sheet, frame, styles, cached_rows, cleaned_rows=None):
    # Let openpyxl write metadata/header/styles, then stream ordinary scalar cells.
    sheet.close()
    path = Path(sheet._writer.out)
    prefix, marker, suffix = path.read_bytes().partition(b"</sheetData>")
    if not marker:
        raise RuntimeError("Excel worksheet data boundary is missing")
    temporary = path.with_name(path.name + ".scalar")
    letters = [get_column_letter(index + 1) for index in range(len(frame.columns))]
    style_ids = {}
    try:
        with temporary.open("xb") as stream:
            stream.write(prefix)
            values_to_write = cleaned_rows if cleaned_rows is not None else frame.itertuples(index=False, name=None)
            for number, values in enumerate(values_to_write, start=2):
                cleaned = values if cleaned_rows is not None else [clean_cell(value) for value in values]
                if cached_rows is not None:
                    cached_rows.append(cleaned)
                cells = [f'<row r="{number}">']
                for letter, value in zip(letters, cleaned):
                    kind = (("report scientific" if value and abs(value) < 0.0001 else "report decimal")
                            if isinstance(value, float) else "report body")
                    if kind not in style_ids:
                        style_ids[kind] = sheet.parent._cell_styles.add(styles[kind])
                    datatype = "b" if type(value) is bool else "n"
                    body = ""
                    if isinstance(value, str):
                        value = value[:32767]
                        datatype = "e" if value in ERROR_CODES else "inlineStr"
                        if value:
                            if datatype == "e":
                                body = f"<v>{xml_escape(value)}</v>"
                            else:
                                space = ' xml:space="preserve"' if value != value.strip() else ""
                                body = f"<is><t{space}>{xml_escape(value)}</t></is>"
                    elif value is not None:
                        body = f"<v>{('%.16g' % value) if type(value) in (int, float, bool) else safe_string(value)}</v>"
                    cells.append(f'<c r="{letter}{number}" s="{style_ids[kind]}" t="{datatype}">{body}</c>')
                cells.append("</row>")
                stream.write("".join(cells).encode("utf-8"))
            stream.write(marker + suffix)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_streaming_rows(sheet, columns: list[str], frame: pd.DataFrame) -> None:
    # Excel writes views and column widths before cells, so measure the same cleaned values first.
    widths = [len(column) for column in columns]
    scalar_types = (type(None), str, int, float, bool)
    scalar_only = True
    # Bound the transient cache; only immutable built-in scalar inputs qualify.
    cleaned_rows = [] if len(frame) * len(columns) <= 1_000_000 else None
    for values in frame.itertuples(index=False, name=None):
        if cleaned_rows is not None and any(type(value) not in scalar_types for value in values):
            cleaned_rows = None
        cleaned_row = [] if cleaned_rows is not None else None
        for index, value in enumerate(values):
            value = clean_cell(value)
            if cleaned_row is not None:
                cleaned_row.append(value)
            scalar_only = scalar_only and type(value) in scalar_types
            if value is not None and widths[index] < 46:
                widths[index] = max(widths[index], min(46, len(str(value))))
        if cleaned_rows is not None:
            cleaned_rows.append(cleaned_row)
    sheet.freeze_panes = "A2"
    sheet.sheet_view.showGridLines = False
    sheet.row_dimensions[1].height = 30
    if columns:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(frame)+1}"
        # The writer uses this hook to emit dimensions before streaming row data.
        sheet.calculate_dimension = lambda: sheet.auto_filter.ref
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = min(48, max(10, width + 2))
    styles = {style.name: style.as_tuple() for style in sheet.parent._named_styles}
    sheet.append(styled_stream_cell(sheet, value, styles["report header"]) for value in columns)
    cache = getattr(sheet.parent, "_bra_report_cache", None)
    cached_rows = [] if cache is not None and ("include" not in cache or sheet.title.casefold() in cache["include"]) else None
    if scalar_only:
        _write_scalar_sheet_rows(sheet, frame, styles, cached_rows, cleaned_rows)
        if cached_rows is not None:
            save_report_sheet(sheet, columns, cached_rows)
        return
    for values in frame.itertuples(index=False, name=None):
        cleaned = [clean_cell(value) for value in values]
        if cached_rows is not None:
            cached_rows.append(cleaned)
        sheet.append(styled_stream_cell(
            sheet, value,
            styles[("report scientific" if value and abs(value) < 0.0001 else "report decimal")
                   if isinstance(value, float) else "report body"],
        ) for value in cleaned)
    sheet.close()
    if cached_rows is not None:
        save_report_sheet(sheet, columns, cached_rows)


def user_facing_frame(mode: str, frame: pd.DataFrame) -> pd.DataFrame:
    """Remove technical-only columns from the user-facing workbook.

    lfcSE is the standard error of log2 fold change. It is useful for advanced
    DESeq2/limma uncertainty inspection but is not required by the interactive
    plots or normal DEG/GO handoff. Keep it in machine-readable technical
    results when produced, but do not clutter the linked Excel workbook.
    """
    if mode != "de":
        return frame
    drop = [
        column for column in frame.columns
        if re.fullmatch(r"lfcSE(?:__.*)?", str(column), flags=re.IGNORECASE)
    ]
    return frame.drop(columns=drop, errors="ignore")


def write_frame(workbook: Workbook, title: str, frame: pd.DataFrame) -> list[str]:
    columns = [str(column) for column in frame.columns]
    chunks = max(1, math.ceil(len(frame) / EXCEL_MAX_DATA_ROWS))
    created = []
    for chunk_index in range(chunks):
        start = chunk_index * EXCEL_MAX_DATA_ROWS
        stop = min(len(frame), start + EXCEL_MAX_DATA_ROWS)
        suffix = f" {chunk_index + 1}" if chunks > 1 else ""
        sheet = workbook.create_sheet(unique_sheet_name(workbook, title + suffix))
        created.append(sheet.title)
        if workbook.write_only:
            write_streaming_rows(sheet, columns, frame.iloc[start:stop])
            continue
        sheet.append(columns)
        widths = [len(column) for column in columns]
        for values in frame.iloc[start:stop].itertuples(index=False, name=None):
            cleaned = [clean_cell(value) for value in values]
            sheet.append(cleaned)
            for index, value in enumerate(cleaned):
                if value is not None:
                    widths[index] = max(widths[index], min(46, len(str(value))))
        style_data_sheet(sheet, widths)
    print(f"WORKBOOK_TABLE\t{title}\trows={len(frame)}\tsheets={len(created)}", flush=True)
    return created


def flatten(prefix: str, value: Any) -> Iterable[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, child in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            yield from flatten(name, child)
    elif isinstance(value, list):
        yield prefix, ", ".join(str(item) for item in value)
    else:
        yield prefix, value


def report_configuration(config: dict[str, Any]) -> dict[str, Any]:
    """Keep opaque or oversized payloads out of spreadsheet summaries."""
    def display(key, value):
        if isinstance(value, dict):
            return {name: display(name, child) for name, child in value.items()}
        if isinstance(value, str) and (len(value) > 32767 or
                (len(value) > 1024 and (key.endswith(("_base64", "_tsv")) or key == "comparison_input_tsv"))):
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            return (f"{len(value):,} characters. SHA-256 {digest}. Complete value retained in "
                    "Intermediate files/Provenance/Complete run configuration.json.gz")
        return value
    return {key: display(key, value) for key, value in config.items()}


def add_summary_sheet(workbook: Workbook, mode: str, config: dict[str, Any], summary: dict[str, Any]) -> None:
    config = report_configuration(config)
    sheet = workbook.create_sheet("Run summary") if workbook.write_only else workbook.active
    sheet.title = "Run summary"
    sheet.sheet_view.showGridLines = False
    title = {
        "de": "Differential expression analysis results",
        "enrichment": "GO, enrichment and pathway analysis results",
        "network": "Co-expression and network analysis results",
        "combined": "Integrated functional, pathway and biological-network results",
    }[mode]
    if workbook.write_only:
        sheet.merged_cells.add("A1:B1")
        sheet.column_dimensions["A"].width = 42
        sheet.column_dimensions["B"].width = 90
        sheet.row_dimensions[1].height = 30
        sheet.freeze_panes = "A4"
        rows = [*flatten("result", summary), *flatten("configuration", config)]
        sheet.calculate_dimension = lambda: f"A1:B{len(rows)+3}"
        headline = WriteOnlyCell(sheet, value=title)
        headline.font = TITLE_FONT
        headline.alignment = Alignment(vertical="center")
        sheet.append([headline])
        sheet.append([])
        headers = [styled_stream_cell(sheet, value, "report header") for value in ("Setting", "Value")]
        if mode == "de":
            for cell in headers:
                cell.alignment = Alignment(horizontal="center")
        sheet.append(headers)
        key_font = Font(name="Calibri", size=11, bold=True, color="2A5534")
        wrapped = Alignment(vertical="top", wrap_text=True)
        for key, value in rows:
            key_cell = WriteOnlyCell(sheet, value=clean_cell(key))
            key_cell.font = key_font
            key_cell.fill = SUBHEADER_FILL
            value_cell = WriteOnlyCell(sheet, value=clean_cell(value))
            value_cell.font = BODY_FONT
            for cell in (key_cell, value_cell):
                cell.alignment = wrapped
                cell.border = FAINT_BORDER
            sheet.append([key_cell, value_cell])
        sheet.close()
        return
    sheet.merge_cells("A1:B1")
    sheet["A1"] = title
    sheet["A1"].font = TITLE_FONT
    sheet["A1"].alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 30
    sheet["A3"] = "Setting"
    sheet["B3"] = "Value"
    for cell in sheet[3]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
        cell.border = FAINT_BORDER
    rows = list(flatten("result", summary)) + list(flatten("configuration", config))
    for key, value in rows:
        sheet.append([clean_cell(key), clean_cell(value)])
    for row in sheet.iter_rows(min_row=4):
        row[0].font = Font(name="Calibri", size=11, bold=True, color="2A5534")
        row[0].fill = SUBHEADER_FILL
        row[1].font = BODY_FONT
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = FAINT_BORDER
    sheet.column_dimensions["A"].width = 42
    sheet.column_dimensions["B"].width = 90
    sheet.freeze_panes = "A4"


def same_file_contents(left: Path, right: Path) -> bool:
    """Compare assets using bounded buffers without metadata-only shortcuts."""
    with left.open("rb") as first, right.open("rb") as second:
        if os.fstat(first.fileno()).st_size != os.fstat(second.fileno()).st_size:
            return False
        while True:
            a, b = first.read(1024 * 1024), second.read(1024 * 1024)
            if a != b:
                return False
            if not a:
                return True


def move_replace(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.is_dir():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    print(f"CLEANUP CODE\tshutil.move({os.fspath(source)!r}, {os.fspath(destination)!r})")
    shutil.move(os.fspath(source), os.fspath(destination))


def read_optional_enrichment_status(path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read optional status without letting stale or malformed metadata abort exports."""
    try:
        if path.is_symlink():
            return None, "status must not be a symlink"
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "status file is missing"
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"status file is unreadable ({type(exc).__name__})"
    if not isinstance(value, dict):
        return None, "status must be a JSON object"
    status = value.get("status")
    if status == "disabled":
        return value, "Current KO/Pathway route was explicitly disabled"
    if not isinstance(status, str) or status.strip().lower() not in {"complete", "empty"}:
        return value, "status is missing, unknown, or not complete"
    from publication_bundle import ko_scope_artifacts
    _, problem = ko_scope_artifacts(path.parent, value)
    return value, problem


def create_workbook(mode: str, config: dict[str, Any], output_dir: Path) -> Path:
    if mode == 'de':
        from additional_annotation import join_de_annotations
        join_de_annotations(config, output_dir)
    primary_names = {
        "de": "differential_expression.tsv",
        "enrichment": "enrichment_results.tsv",
        "network": "network_edges.tsv",
        "combined": ("enrichment_results.tsv", "network_edges.tsv"),
    }[mode]
    if isinstance(primary_names, str):
        primary_names = (primary_names,)
    status_path = output_dir / "Functional run status.json"
    functional_status = json.loads(status_path.read_text(encoding="utf-8")) if mode == "combined" and status_path.is_file() else {}
    if functional_status.get("status") == "partial":
        primary_names = ("network_edges.tsv",)
    missing_primary = [name for name in primary_names if not (output_dir / name).is_file()]
    if missing_primary:
        raise FileNotFoundError(
            "Primary analysis result(s) missing: "
            + ", ".join(os.fspath(output_dir / name) for name in missing_primary)
        )
    summary: dict[str, Any] = {}
    if functional_status:
        summary["completion"] = functional_status
    if mode == "combined":
        for label, filename in (
            ("enrichment", "enrichment_summary.json"),
            ("network", "network_summary.json"),
            ("pathway_and_string", "integrated_external_summary.json"),
        ):
            path = output_dir / filename
            if not path.is_file():
                continue
            try:
                summary[label] = json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception:
                summary[label] = {}
    else:
        summary_path = output_dir / SUMMARY_FILES[mode]
        if summary_path.is_file():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8-sig"))
            except Exception:
                summary = {}

    provenance = output_dir / "Intermediate files" / "Provenance" / "Complete run configuration.json.gz"
    provenance.parent.mkdir(parents=True, exist_ok=True)
    with provenance.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8") as text:
                json.dump(config, text, ensure_ascii=False, separators=(",", ":"))
    workbook = Workbook(write_only=(mode in {"combined", "de"}))
    cache_directory = report_cache_directory() if mode in {"de", "combined"} else None
    if cache_directory is not None and cache_directory.parent.resolve() == output_dir.parent.resolve():
        cache = {"directory": cache_directory, "sheets": {}}
        if mode == "combined":
            try:
                from visualization_studio import PREFERRED_WORKBOOK_SHEETS
                cache["include"] = {name.casefold() for name in PREFERRED_WORKBOOK_SHEETS["combined"]}
            except ImportError:
                cache = None
        if cache is not None:
            workbook._bra_report_cache = cache
    if workbook.write_only:
        add_streaming_styles(workbook)
    workbook.properties.creator = "Bacterial RNA Analysis"
    workbook.properties.title = workbook_name(mode, config).removesuffix(".xlsx").replace("_", " ")
    add_summary_sheet(workbook, mode, config, summary)
    expected_sheets = {"Run summary"}

    loaded: dict[str, pd.DataFrame] = {}
    for title, filename in TABLES[mode]:
        path = output_dir / filename
        if not path.is_file():
            continue
        if filename == "network_metadata_used.tsv":
            frame = read_sample_metadata(path, config)
        else:
            frame = read_table(path)
        frame = user_facing_frame(mode, frame)
        if mode == "de" and filename == "differential_expression.tsv":
            loaded[filename] = frame
        expected_sheets.update(write_frame(workbook, title, frame))

    if mode == "de":
        manifest_path = output_dir / "contrast_manifest.tsv"
        contrasts_dir = output_dir / "contrasts"
        if manifest_path.is_file() and contrasts_dir.is_dir():
            try:
                manifest = read_table(manifest_path)
            except Exception:
                manifest = pd.DataFrame()
            if not manifest.empty and {"contrast", "file"}.issubset(manifest.columns):
                for _, row in manifest.iterrows():
                    relative = str(row.get("file", "")).strip()
                    contrast = str(row.get("contrast", "Contrast")).strip() or "Contrast"
                    if not relative:
                        continue
                    contrast_path = output_dir / relative
                    if not contrast_path.is_file():
                        continue
                    frame = user_facing_frame(mode, read_table(contrast_path))
                    expected_sheets.update(write_frame(workbook, f"DE {contrast}", frame))

    if mode in {"combined", "enrichment"}:
        from comparison_execution import read_comparison_manifest
        comparison_index, comparison_rows = read_comparison_manifest(output_dir)
    else:
        comparison_index, comparison_rows = None, []
    if comparison_index is not None:
        comparisons = pd.DataFrame(comparison_rows)
        expected_sheets.update(write_frame(workbook, "Comparison index", comparisons))
        for number, row in enumerate(comparisons.to_dict("records"), 1):
            if row["directory"] == ".":
                continue
            directory = output_dir / str(row["directory"])
            for label, filename in [("GO", "enrichment_results.tsv"), ("Pathway", "pathway_enrichment_results.tsv"), ("STRING", "string_ppi_nodes.tsv")]:
                path = directory / filename
                if path.is_file():
                    expected_sheets.update(write_frame(workbook, f"{label} comparison {number}", read_table(path)))

    optional_signature = None
    if mode in {"combined", "enrichment"}:
        from publication_bundle import optional_route_status, optional_route_fingerprint
        optional_signature = optional_route_fingerprint(output_dir)
        blocked_optional, optional_rows, status_files, optional_scopes = optional_route_status(output_dir)
        # Keep original status columns, labels and row order; resolve gating separately.
        root_status = output_dir / "Intermediate files/Optional enrichment status.tsv"
        optional = pd.DataFrame(optional_rows)
        if root_status.resolve() in status_files:
            try:
                original_status = read_table(root_status)
                if {"analysis", "contrast", "status", "directory"}.issubset(original_status.columns):
                    optional = original_status
            except (OSError, UnicodeError, pd.errors.EmptyDataError, pd.errors.ParserError):
                pass  # The fail-closed scope summaries remain available as diagnostics.
        if not optional.empty:
            expected_sheets.update(write_frame(workbook, "NSEA and MeSH status", optional))
        screen = output_dir / "Intermediate files/Optional enrichment/Donor screening"
        for title, filename in (("Donor screening coverage", "Donor screening coverage.tsv"), ("Unavailable donors", "Unavailable donors.tsv")):
            if (screen / filename).is_file():
                expected_sheets.update(write_frame(workbook, title, read_table(screen / filename)))
        seen_optional = set()
        for number, row in enumerate(optional.to_dict("records"), 1):
            path = output_dir / str(row.get("directory", "")) / "enrichment_results.tsv"
            scope = path.parent.resolve()
            if (scope in optional_scopes and scope not in blocked_optional and scope not in seen_optional
                    and path.is_file() and row.get("status") in {"completed", "empty"}):
                expected_sheets.update(write_frame(workbook, f"{row['analysis']} {number}", read_table(path)))
                seen_optional.add(scope)

    functional_annotation_dir = output_dir / ("Gene-to-term mapping (online)" if mode == "enrichment" else "Functional annotation")
    additional_annotation_dir = output_dir / 'Intermediate files' / 'Additional annotation'
    de_annotation_dir = additional_annotation_dir / 'DE annotated tables'
    if mode == 'de' and de_annotation_dir.is_dir():
        for path in sorted(de_annotation_dir.glob('*.tsv')):
            title = 'DE annotation coverage' if path.name == 'coverage.tsv' else 'Annotated '+path.stem.removeprefix('differential_expression')
            expected_sheets.update(write_frame(workbook, title.strip(), read_table(path)))
    from publication_bundle import ko_route_status, optional_route_fingerprint
    if optional_signature is None and ko_route_status(output_dir)[3]:
        optional_signature = optional_route_fingerprint(output_dir)
    for kind in ('KO', 'Pathway'):
        scope = additional_annotation_dir / f'{kind} enrichment'
        status_path = scope / 'status.json'
        status, status_problem = read_optional_enrichment_status(status_path)
        if status is not None and not status_problem:
            from publication_bundle import ko_scope_artifacts
            allowed_artifacts, _ = ko_scope_artifacts(scope, status)
            for title, filename in ((f'{kind} enrichment', 'enrichment_results.tsv'),
                                    (f'{kind} mapping', 'term2gene.tsv'),
                                    (f'{kind} background', 'tested_mappable_genes.tsv')):
                if (scope/filename) in allowed_artifacts:
                    expected_sheets.update(write_frame(workbook, title, read_table(scope/filename)))
    for title, path in (
        ('KO pathway status', additional_annotation_dir / 'ko_pathway_enrichment_status.tsv'),
        ('Unified annotation', additional_annotation_dir / 'unified_gene_annotations.tsv'),
        ('Annotation coverage', additional_annotation_dir / 'annotation_coverage.tsv'),
        ('Additional unannotated genes', additional_annotation_dir / 'unannotated_genes.tsv'),
        *[(f'{name} evidence', additional_annotation_dir / folder / f'{name}_evidence.tsv')
          for name, folder in (('eggnog','eggNOG'),('card','card'),('vfdb','vfdb'),('phi','phi'),('nr','nr'))],
    ):
        if path.is_file():
            expected_sheets.update(write_frame(workbook, title, read_table(path)))
    for title, path in (
        ("Gene annotations", functional_annotation_dir / "gene_annotations.tsv"),
        ("Online GO mapping", functional_annotation_dir / "gene_to_go.tsv"),
        ("Identifier bridge", functional_annotation_dir / "identifier_bridge.tsv"),
        ("Unmatched genes", functional_annotation_dir / "unmatched_genes.tsv"),
    ):
        if path.is_file():
            expected_sheets.update(write_frame(workbook, title, read_table(path)))

    if mode == "de" and "differential_expression.tsv" in loaded:
        result = loaded["differential_expression.tsv"].copy()
        padj_column = next((name for name in ("padj", "FDR", "adj.P.Val", "p.adjust") if name in result.columns), None)
        lfc_column = next((name for name in ("log2FoldChange", "logFC", "log2fc") if name in result.columns), None)
        if padj_column and lfc_column:
            padj = pd.to_numeric(result[padj_column], errors="coerce")
            lfc = pd.to_numeric(result[lfc_column], errors="coerce")
            cutoff = float(config.get("padj_cutoff", 0.05))
            lfc_cutoff = float(config.get("lfc_cutoff", 1.0))
            significant = result.loc[padj.le(cutoff) & lfc.abs().ge(lfc_cutoff)].copy()
            expected_sheets.update(write_frame(workbook, "Significant genes", significant))

    target = output_dir / workbook_name(mode, config)
    temporary = target.with_suffix(".xlsx.tmp")
    if optional_signature is not None and optional_route_fingerprint(output_dir) != optional_signature:
        raise ValueError("Optional route inputs changed during workbook creation; regenerate before publishing")
    if optional_signature is not None:
        workbook.properties.identifier = optional_signature
    workbook.save(temporary)
    try:
        os.replace(temporary, target)
    except PermissionError as exc:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(
            f"Close the existing Excel workbook before rerunning this analysis: {target}"
        ) from exc
    print(f"WORKBOOK_SAVE\t{target.name}", flush=True)
    verification = load_workbook(target, read_only=True, data_only=False)
    try:
        missing = sorted(expected_sheets.difference(verification.sheetnames))
        if missing:
            raise RuntimeError(
                f"Excel verification failed for {target}; missing worksheet(s): {', '.join(missing)}"
            )
    finally:
        verification.close()
    print(f"WORKBOOK_VERIFY\t{target.name}", flush=True)
    cache = getattr(workbook, "_bra_report_cache", None)
    if cache is not None:
        try:
            manifest = {"schema": 1, "workbook": target.name,
                        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "sheets": cache["sheets"]}
            (cache["directory"] / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        except OSError:
            pass
    return target


def combined_support_destination(output_dir: Path, filename: str) -> Path:
    """Return the canonical destination used for combined root support files."""
    return output_dir / "Intermediate files" / "Supporting files" / display_filename(filename)


def organize_combined_root_support_files(output_dir: Path, workbook_filename: str) -> None:
    """Keep user-facing reports and the canonical main job log at the root."""
    figures = output_dir / "Figures"
    annotation = output_dir / "Functional annotation"
    technical = output_dir / "Intermediate files"
    keep = {workbook_filename.casefold(), *COMBINED_MAIN_REPORTS, "analysis log.log", "combined run.log", "de run.log", "enrichment run.log", "network run.log", "publication bundle.zip", "analysis files map.html", "analysis files map.json", "functional run status.json"}
    for path in sorted(output_dir.iterdir(), key=lambda item: item.name.casefold()):
        if not path.is_file() or path.name.casefold() in keep:
            continue
        lower = path.name.casefold()
        if path.suffix.casefold() == ".html":
            destination = figures / display_filename(path.name)
        elif path.suffix.casefold() == ".gson" or "snapshot" in lower:
            destination = annotation / "Mapping snapshots" / display_filename(path.name)
        elif lower.startswith("go_gosemsim_matrix_"):
            destination = annotation / "GO semantic similarity" / display_filename(path.name)
        elif "provenance" in lower:
            destination = technical / "Provenance" / display_filename(path.name)
        else:
            destination = combined_support_destination(output_dir, path.name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        move_replace(path, destination)


def organize_files(mode: str, output_dir: Path, config_path: Path) -> None:
    config = load_config(config_path) if mode in {"de", "combined"} else {}
    if mode == "de":
        create_de_downstream_handoffs(config, output_dir, config_path)

    figures = output_dir / "Figures"
    bedgraph_dir = output_dir / "BedGraph"
    technical = output_dir / "Intermediate files"
    technical.mkdir(exist_ok=True)

    # Purpose-built figures are retained together because the unified report
    # embeds them in its analysis selector. Publication exports are still
    # downloaded directly by the browser.
    figures.mkdir(exist_ok=True)
    for name in sorted(AUTOMATIC_FIGURES[mode]):
        path = output_dir / name
        if not path.is_file():
            continue
        assets = output_dir / ("gsea.assets" if path.name.startswith("gsea_") else path.with_suffix(".assets").name)
        if path.suffix.lower() == ".html" and assets.is_dir():
            if assets.is_symlink():
                raise ValueError("Figure assets must remain inside the result directory")
            asset_target = figures / assets.name
            if asset_target.exists():
                if asset_target.is_symlink() or not asset_target.resolve().is_relative_to(figures.resolve()):
                    raise ValueError("Figure asset destination must remain inside Figures")
                for asset in assets.iterdir():
                    target = asset_target / asset.name
                    if not asset.is_file() or asset.is_symlink():
                        raise ValueError("Unexpected non-file figure asset")
                    if target.exists():
                        if target.is_symlink() or not same_file_contents(target, asset):
                            raise ValueError("Conflicting figure assets; preserve both versions")
                    else:
                        move_replace(asset, target)
            else:
                move_replace(assets, asset_target)
        move_replace(path, figures / display_filename(path.name))
    plotly_bundle = output_dir / "plotly.min.js"
    if plotly_bundle.is_file():
        move_replace(plotly_bundle, figures / display_filename(plotly_bundle.name))

    if mode == "de":
        bedgraphs = sorted(path for path in output_dir.iterdir() if path.is_file() and path.name.startswith("differential_expression") and path.suffix.lower() == ".bedgraph")
        if bedgraphs:
            bedgraph_dir.mkdir(exist_ok=True)
        for path in bedgraphs:
            move_replace(path, bedgraph_dir / display_filename(path.name))

        # Migrate the old Interactive subfolder layout.  The self-contained
        # DE HTML report now lives beside the Excel workbook at the analysis root.
        legacy_interactive = output_dir / "Interactive"
        legacy_report = legacy_interactive / "Differential expression interactive.html"
        root_report = output_dir / "Differential expression interactive.html"
        if legacy_report.is_file() and not root_report.exists():
            move_replace(legacy_report, root_report)
        if legacy_interactive.is_dir() and not any(legacy_interactive.iterdir()):
            legacy_interactive.rmdir()

        # New DE runs keep only scientifically generated figures; legacy empty
        # IGV and User exports folders remain unnecessary.
        for legacy_name in ("IGV", "User exports"):
            legacy = output_dir / legacy_name
            if legacy.is_dir() and not any(legacy.iterdir()):
                legacy.rmdir()

        contrasts_dir = output_dir / "contrasts"
        if contrasts_dir.is_dir():
            move_replace(contrasts_dir, technical / "Contrasts")

    for _, filename in TABLES[mode]:
        path = output_dir / filename
        if path.is_file():
            if filename in HANDOFF_TABLES[mode]:
                destination = technical / display_filename(path.name)
                move_replace(path, destination)
            else:
                print(f"CLEANUP CODE\tPath.unlink({os.fspath(path)!r})")
                path.unlink()

    technical_names = {
        SUMMARY_FILES[mode],
        "gsea_display_provenance.json",
        "gsea_method_provenance.json",
        "ora_method_provenance.json",
        "gsea rng before.rds",
        "gsea rng after.rds",
        "gsea rng provenance.json",
        "expression trend inputs.npz",
        "gsea_profile_validation.json",
        "R_session_info.txt",
        "model_diagnostics.txt",
        "CEMiTool_no_modules.txt",
    }
    if mode == "combined":
        technical_names.update({"enrichment_summary.json", "network_summary.json", "integrated_external_summary.json"})
    for name in technical_names:
        path = output_dir / name
        if path.is_file():
            move_replace(path, technical / display_filename(path.name))

    # Configurations are created in Intermediate files for new runs. Migrate a
    # legacy root-level or Technical details configuration when encountered.
    legacy_technical = output_dir / "Technical details"
    if config_path.is_file() and config_path.parent in {output_dir, legacy_technical, technical}:
        destination = technical / display_filename(config_path.name)
        if config_path != destination:
            move_replace(config_path, destination)
    if legacy_technical.is_dir() and not any(legacy_technical.iterdir()):
        legacy_technical.rmdir()
    if mode == "combined":
        organize_combined_root_support_files(output_dir, workbook_name(mode, config))


def cleanup_legacy_de_cellular_artifacts(output_dir: Path) -> list[Path]:
    """Remove only artifacts from the retired DE-owned cellular-map workflow."""
    stale_files = (
        output_dir / "Figures" / "go cellular component interactive.html",
        output_dir / "Figures" / "go_cellular_component_interactive.html",
        output_dir / "go_cellular_component_interactive.html",
        output_dir / "go_cellular_component_summary.tsv",
    )
    stale_dirs = (
        output_dir / "Intermediate files" / "Cellular component annotation",
        output_dir / "Intermediate files" / "SwissBioPics",
    )
    removed: list[Path] = []
    for path in stale_files:
        if path.is_file():
            print(f"LEGACY CLEANUP\t{path}")
            path.unlink()
            removed.append(path)
    for path in stale_dirs:
        if path.is_dir():
            print(f"LEGACY CLEANUP\t{path}")
            shutil.rmtree(path)
            removed.append(path)
    return removed


def build_analysis_coverage(mode: str, config: dict, output_dir: Path) -> None:
    """Describe available evidence without inventing missing analyses."""
    if mode not in {"enrichment", "network", "combined"}:
        return
    resolved_sources = {}
    def present(*names):
        moved_names = HANDOFF_TABLES.get(mode, set()) | {
            "gsea_method_provenance.json", "ora_method_provenance.json",
            "gsea_profile_validation.json",
        }
        table_sheets = {filename: title for title, filename in TABLES.get(mode, [])}
        for name in names:
            source = output_dir / name
            compressed = source.with_suffix(source.suffix + ".gz")
            for candidate in (source, compressed):
                if not candidate.is_file():
                    continue
                resolved_sources[name] = candidate
                if candidate == source and source.name in table_sheets and source.name not in moved_names:
                    return workbook_name(mode, config)
                if name == "network_metadata_used.tsv" and mode == "combined":
                    # The combined organizer moves root support inputs after this
                    # report is written; point at the same canonical destination.
                    return combined_support_destination(output_dir, candidate.name.replace("_", " ")).relative_to(output_dir).as_posix()
                if candidate == source and source.name in moved_names:
                    return (output_dir / "Intermediate files" / source.name.replace("_", " ")).relative_to(output_dir).as_posix()
                return candidate.relative_to(output_dir).as_posix()
            if name == "network_metadata_used.tsv" and mode == "combined":
                support = combined_support_destination(output_dir, source.name)
                support_gz = support.with_suffix(support.suffix + ".gz")
                if support.is_file():
                    resolved_sources[name] = support
                    return support.relative_to(output_dir).as_posix()
                if support_gz.is_file():
                    resolved_sources[name] = support_gz
                    return support_gz.relative_to(output_dir).as_posix()
            if source.name == "gsea_method_provenance.json":
                nested = output_dir / "Intermediate files" / "GSEA alongside ORA" / source.name
                nested_gz = nested.with_suffix(nested.suffix + ".gz")
                if nested.is_file():
                    return nested.relative_to(output_dir).as_posix()
                if nested_gz.is_file():
                    return nested_gz.relative_to(output_dir).as_posix()
            moved = output_dir / "Intermediate files" / source.name.replace("_", " ")
            if moved.is_file():
                resolved_sources[name] = moved
                return moved.relative_to(output_dir).as_posix()
            moved_gz = moved.with_suffix(moved.suffix + ".gz")
            if moved_gz.is_file():
                resolved_sources[name] = moved_gz
                return moved_gz.relative_to(output_dir).as_posix()
        return ""
    rows = []
    definitions = [
        ("Experimental design and confounding", ("network_metadata_used.tsv",), "Replicate metadata, design matrix and batch variables", "descriptive"),
        ("Read QC, contamination and rRNA", (), "Retained RNA-processing QC reports and library-specific checks", "processing"),
        ("Alignment, strandedness and counting", (), "RNA-processing tool versions, alignment/count logs and strandedness evidence", "processing"),
        ("Normalization and sample QC", (), "Normalization, PCA/correlation and filtering provenance from the upstream model", "descriptive"),
        ("Network expression matrix", ("network_expression_used.tsv",), "Sample-matched expression values and transformation settings", "descriptive"),
        ("Differential expression", (), "Complete tested-gene table, model diagnostics and contrast provenance", "inference"),
        ("GO or supplied-source directional ORA", ("ora_method_provenance.json",), "DE-tested genes, direct annotation mapping and directional thresholds", "inference"),
        ("KEGG or imported pathway directional ORA", ("pathway_enrichment_results.tsv",), "Direct source-validated crosswalk and database-specific tested universe", "inference"),
        ("Signed ranked GSEA", ("gsea_method_provenance.json", "Intermediate files/GSEA alongside ORA/gsea_method_provenance.json"), "Complete finite signed ranks, seed and pinned gene sets", "inference"),
        ("Expression-association networks", ("network_interpretation.tsv",), "Sample metadata, expression matrix, method and beta provenance", "exploratory"),
        ("Transcript or isoform usage", (), "Library, read and reference support for transcript-specific quantification", "assay_conditional"),
        ("Fusion detection", (), "Suitable reads and a dedicated validated fusion workflow", "assay_conditional"),
        ("Allele-specific expression", (), "Genotypes, allele-aware mapping and sufficient allele coverage", "assay_conditional"),
        ("Antisense and small RNA", (), "Stranded library and suitable size selection, annotation and counting", "assay_conditional"),
        ("Operons and transcript architecture", (), "Transcript boundaries, strand and suitable long-read or boundary evidence", "assay_conditional"),
    ]
    for area, filenames, needs, category in definitions:
        evidence = present(*filenames)
        if area == "Differential expression":
            raw = Path(str(config.get("result_file", "")))
            if raw.is_file():
                evidence = str(raw)
                status = "performed"
                reason = "Supplied DE result. This Functional run does not establish how upstream DE was qualified."
            else:
                status, reason = "unavailable from supplied inputs", "A complete DE result and its model provenance were not retained here."
        elif evidence and area == "Experimental design and confounding":
            metadata = read_sample_metadata(resolved_sources["network_metadata_used.tsv"], config)
            condition = metadata_column(metadata, config.get("condition_column"), ("condition", ".condition"))
            batch = metadata_column(metadata, config.get("batch_column"), ("batch", ".batch"))
            if condition is not None:
                raw_counts = metadata[condition].value_counts(dropna=False).to_dict()
                counts = {}
                for label, count in raw_counts.items():
                    if pd.isna(label):
                        key = "<missing>"
                        while key in raw_counts or key in counts:
                            key = "<" + key.strip("<>") + " value>"
                    else:
                        key = str(label)
                    counts[key] = int(count)
                reason = "Recorded sample counts by condition: " + json.dumps(counts, ensure_ascii=False)
                if batch is not None and metadata.groupby(batch, dropna=False)[condition].nunique().le(1).all():
                    reason += ". Batch is nested within condition and can be confounded with the condition effect."
            else:
                reason = "Sample metadata is present, but condition labels needed for replicate/design assessment are missing."
            status = "performed"
            reason += " This is a metadata check; upstream model estimability requires its design diagnostics."
        elif evidence:
            status = "performed"
            reason = "Recorded output is present. Review its provenance and limitations."
        elif category == "assay_conditional":
            status = "not performed"
            reason = "This Functional workflow did not execute this assay-dependent method."
        elif area == "GO or supplied-source directional ORA" and str(config.get("enrichment_method", config.get("method", ""))).lower() not in {"ora", "clusterprofiler", "enricher"}:
            status, reason = "not performed", "A different enrichment method was selected."
        elif area == "Signed ranked GSEA" and not config.get("gsea_alongside_ora") and str(config.get("enrichment_method", config.get("method", ""))).lower() not in {"fgsea", "ranked", "gsea", "clusterprofiler_gsea"}:
            status, reason = "not performed", "Ranked GSEA was not selected for this run."
        elif area == "KEGG or imported pathway directional ORA" and not config.get("integrated_pathway_enabled"):
            status, reason = "not performed", "Pathway inference was not selected for this run."
        else:
            status = "unavailable from supplied inputs"
            reason = "Required evidence is absent from this result folder."
        if config.get("library_type") in {"gene_counts", "bulk_gene_counts"} and category == "assay_conditional":
            status = "not applicable"
            reason = "The declared input is a gene-count table without the required read or transcript-level evidence."
        if evidence == workbook_name(mode, config):
            worksheet_titles = {filename: title for title, filename in TABLES.get(mode, [])}
            worksheet = next((worksheet_titles[name] for name in filenames if name in worksheet_titles), "")
            if worksheet:
                reason += f" Evidence is retained in the {worksheet!r} worksheet of this workbook."
        rows.append(dict(analysis=area, status=status, category=category, evidence=evidence,
                         required_inputs=needs, reason=reason))
    pd.DataFrame(rows).to_csv(output_dir / "analysis_coverage.tsv", sep="\t", index=False)


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: finalize_results.py MODE CONFIG.json", file=sys.stderr)
        return 2
    mode = sys.argv[1].lower()
    if mode not in TABLES:
        raise ValueError(f"Unknown downstream mode: {mode}")
    config_path = Path(sys.argv[2]).resolve()
    config = load_config(config_path)
    output_dir = Path(str(config["output_dir"])).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    if mode == "de":
        cleanup_legacy_de_cellular_artifacts(output_dir)
        from de_evidence import save_de_report_context
        try:
            save_de_report_context(output_dir, config)
        except (OSError, ValueError) as exc:
            print(f"Optional DE report context could not be saved: {exc}", file=sys.stderr)
    if mode in {"combined", "enrichment"}:
        from de_evidence import mapping_coverage
        try:
            mapping_coverage(output_dir)
        except (OSError, ValueError) as exc:
            print(f"Optional annotation coverage could not be calculated: {exc}", file=sys.stderr)
    build_analysis_coverage(mode, config, output_dir)
    workbook = create_workbook(mode, config, output_dir)
    from publication_bundle import build_publication_bundle
    build_publication_bundle(mode, config, output_dir, TABLES[mode], AUTOMATIC_FIGURES[mode], workbook)
    organize_files(mode, output_dir, config_path)
    print(f"WORKBOOK\t{workbook}")
    print(f"EXCEL_VERIFIED\t{workbook.name}\tprimary user-facing result")
    if mode == "de":
        print(f"OUTPUT_LAYOUT\tExcel workbook and unified offline interactive HTML report at the analysis root; purpose-built exploratory plots under Figures; DE bedGraph tracks under BedGraph; module-specific handoff folders grouped under {DE_HANDOFF_CONTAINER}; provenance files under Intermediate files.")
    elif mode == "combined":
        print("OUTPUT_LAYOUT\tOne combined Excel workbook and one combined offline interactive HTML report at the analysis root; GO, co-expression, pathway, and STRING figures grouped together; only essential handoff and provenance files retained in Intermediate files.")
    else:
        print("OUTPUT_LAYOUT\tExcel workbook at the analysis root; figures grouped separately; only essential handoff and provenance files retained in Intermediate files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
