#!/usr/bin/env python3
"""Interactive visualization for bacterial RNA-seq result tables.

Normal downstream runs build one self-contained offline HTML report with embedded
result data and Plotly.js, so users can double-click the report without starting
a local server. The legacy localhost server remains available for compatibility.
"""
from __future__ import annotations

import argparse
import base64
import csv
import html
import io
import json
import math
import mimetypes
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from contextlib import ExitStack
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from finalize_results import read_result_sheet, read_table as read_result_table

import numpy as np
import pandas as pd
import plotly.offline as py_offline
import plotly.io as pio
try:
    from PIL import Image
except Exception as exc:  # pragma: no cover - checked during environment validation
    Image = None
    PIL_IMPORT_ERROR = str(exc)
else:
    PIL_IMPORT_ERROR = ""

try:
    import cairosvg
except Exception as exc:  # pragma: no cover - checked during environment validation
    cairosvg = None
    CAIROSVG_IMPORT_ERROR = str(exc)
else:
    CAIROSVG_IMPORT_ERROR = ""

APP_VERSION = "1.9.77"
MAX_JSON_BYTES = 120 * 1024 * 1024
MAX_ROWS_DEFAULT = 50_000
MAX_ROWS_HARD = 200_000
MAX_EXPORT_PIXELS = 160_000_000
MAX_EXPORT_DIMENSION = 32_000
MAX_DPI = 2400

PAPER_MM: dict[str, tuple[float, float]] = {
    "A0": (841.0, 1189.0),
    "A1": (594.0, 841.0),
    "A2": (420.0, 594.0),
    "A3": (297.0, 420.0),
    "A4": (210.0, 297.0),
    "A5": (148.0, 210.0),
    "Letter": (215.9, 279.4),
    "Legal": (215.9, 355.6),
    "Square": (210.0, 210.0),
}

MODULE_TITLES = {
    "de": "Differential Expression Visualization Studio",
    "enrichment": "GO, Enrichment and Pathways Visualization Studio",
    "network": "Co-expression and Network Visualization Studio",
    "combined": "Functional Enrichment and Co-expression Network Studio",
}

PREFERRED_FILES = {
    "de": [
        "differential_expression.tsv",
        "normalized_counts.tsv",
        "filtered_raw_counts.tsv",
        "plot_expression_matrix.tsv",
        "analysis_metadata.tsv",
        "filtered_counts.tsv",
        "sample_metadata.tsv",
        "metadata.tsv",
        "gene_coordinates.tsv",
    ],
    "enrichment": [
        "enrichment_results.tsv",
        "leading_edge_genes.tsv",
        "gsea_ranked_metric.tsv",
        "gsea_running_score_profiles.tsv",
        "term_gene_membership.tsv",
        "differential_expression.tsv",
    ],
    "network": [
        "network_edges.tsv",
        "network_nodes.tsv",
        "module_trait_associations.tsv",
        "module_eigengenes.tsv",
        "module_expression_zscores.tsv",
        "module_expression_trends.tsv",
        "module_membership.tsv",
        "normalized_expression.tsv",
    ],
    "combined": [
        "enrichment_results.tsv",
        "network_edges.tsv",
        "module_trait_associations.tsv",
        "module_expression_zscores.tsv",
        "module_expression_trends.tsv",
        "pathway_enrichment_results.tsv",
        "pathway_gene_mapping.tsv",
        "string_ppi_edges.tsv",
        "string_ppi_nodes.tsv",
        "integrated_database_status.tsv",
    ],
}

CONFIG_INPUT_KEYS = {
    "de": ["count_file", "metadata_file", "coordinate_file"],
    "enrichment": ["result_file", "mapping_file", "universe_file"],
    "network": ["expression_file", "metadata_file", "regulator_file"],
    "combined": ["result_file", "mapping_file", "universe_file", "expression_file", "metadata_file", "regulator_file"],
}

PREFERRED_WORKBOOK_SHEETS = {
    "de": ["Differential expression", "All contrasts", "All contrast rows", "Contrast summary", "Significant genes", "Advanced analysis status", "P-value diagnostic", "Gene ranks", "DE overlap intersections", "DE overlap members", "Fold-change comparisons", "Sample expression summary", "Sample correlations", "Sample clustering", "PCA coordinates", "Source of variation", "Single-gene expression", "Top variable expression", "Condition means", "Expression trend clusters", "Expression trend centroids", "Normalized counts", "Sample metadata", "Run summary"],
    "enrichment": ["Enrichment results", "Multi-contrast enrichment", "KEGG statistical enrichment", "GO simplified enrichment", "Enrichment rich factor", "Enrichment circular summary", "GO DAG focus nodes", "GO level distribution", "GO category summary", "GO gene length annotations", "GO semantic clusters", "GO semantic matrix", "GO GOSemSim matrix", "GO gene similarity", "GO gene cluster similarity", "GO redundancy map", "GO cellular components", "Selected genes", "Leading edge genes", "GSEA ranked metric", "GSEA running scores", "Gene universe", "Direct annotation mapping", "GO propagated mapping", "GSON snapshot provenance", "Database provenance", "Knowledge mining status", "Run summary"],
    "network": ["Network edges", "Network nodes", "Module assignments", "Module trait associations", "Module expression Z scores", "Module expression trends", "Run summary"],
    "combined": ["Enrichment results", "Multi-contrast enrichment", "Network edges", "Module trait associations", "Module expression Z scores", "Module expression trends", "Pathway enrichment", "Pathway gene mapping", "STRING PPI edges", "STRING PPI nodes", "STRING identifier mapping", "STRING unmapped IDs", "External database status", "Gene annotations", "GO cellular components"],
}

# Native KEGG expression maps are DE-owned.  Their tables remain embedded as
# reproducibility/audit support, while the detailed viewer links to the normal
# full DE result sheet rather than using ``KEGG mapped genes`` as a UI table.
PREFERRED_FILES["de"].extend(["kegg_map_summary.tsv", "kegg_matched_pathways.tsv", "kegg_map_genes.tsv", "kegg_map_audit.tsv", "kegg_map_nodes.tsv", "kegg_reconstruction_audit.tsv"])
PREFERRED_WORKBOOK_SHEETS["de"].extend(["KEGG map summary", "KEGG matched pathways", "KEGG mapped genes", "KEGG mapping audit", "KEGG map nodes", "KEGG reconstruction audit"])


def natural_key(value: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value)]


def _first_named_column(frame: pd.DataFrame, names: tuple[str, ...]) -> str | None:
    lookup = {re.sub(r"[^a-z0-9]+", "", str(column).casefold()): str(column) for column in frame.columns}
    for name in names:
        hit = lookup.get(re.sub(r"[^a-z0-9]+", "", name.casefold()))
        if hit is not None:
            return hit
    return None


def _normalize_strand_series(values: pd.Series) -> pd.Series:
    """Normalize common strand encodings without inventing a direction."""

    def normalize(value: object) -> str:
        text = str(value or "").strip().casefold().replace("−", "-").replace("–", "-")
        if text in {"+", "plus", "forward", "fwd", "1", "1.0"}:
            return "+"
        if text in {"-", "minus", "reverse", "rev", "-1", "-1.0"}:
            return "-"
        return "."

    return values.map(normalize)


def _coordinate_frame_from_table(frame: pd.DataFrame) -> pd.DataFrame | None:
    if frame.empty:
        return None
    gene = _first_named_column(frame, ("gene_id", "GeneID", "Geneid", "locus_tag", "gene", "ID", "name"))
    seq = _first_named_column(frame, ("seqid", "contig", "Chr", "chrom", "chromosome", "replicon"))
    start = _first_named_column(frame, ("start", "Start", "start_1based", "gene_start"))
    end = _first_named_column(frame, ("end", "End", "end_1based", "gene_end"))
    chrom_start = _first_named_column(frame, ("chromStart", "chrom_start", "bed_start"))
    chrom_end = _first_named_column(frame, ("chromEnd", "chrom_end", "bed_end"))
    strand = _first_named_column(frame, ("strand", "Strand", "orientation"))
    if gene is None or seq is None or (start is None and chrom_start is None) or (end is None and chrom_end is None):
        return None
    out = pd.DataFrame({"__gene_key": frame[gene].astype(str).str.strip(), "seqid": frame[seq].astype(str).str.strip()})
    if start is not None:
        out["start"] = pd.to_numeric(frame[start], errors="coerce")
    else:
        out["start"] = pd.to_numeric(frame[chrom_start], errors="coerce") + 1
    if end is not None:
        out["end"] = pd.to_numeric(frame[end], errors="coerce")
    else:
        out["end"] = pd.to_numeric(frame[chrom_end], errors="coerce")
    out["strand"] = _normalize_strand_series(frame[strand]) if strand is not None else "."
    out = out.dropna(subset=["start", "end"])
    out = out[(out["__gene_key"] != "") & (out["seqid"] != "") & (out["end"] >= out["start"])]
    if out.empty:
        return None
    out["start"] = out["start"].astype(int)
    out["end"] = out["end"].astype(int)
    out = out.sort_values(["seqid", "start", "end", "__gene_key"], kind="stable").drop_duplicates("__gene_key", keep="first")
    out["chromStart"] = out["start"] - 1
    out["chromEnd"] = out["end"]
    return out


_COORDINATE_SOURCE_CACHE: dict[str, list[tuple[int, pd.DataFrame]]] = {}
_REFERENCE_ANNOTATION_SOURCE_CACHE: dict[str, list[pd.DataFrame]] = {}


def _coordinate_candidates_for_source(source_path: Path) -> list[tuple[int, pd.DataFrame]]:
    """Load plausible coordinate tables once without recursively scanning a drive.

    Earlier builds searched several ancestors with ``rglob`` every time a worksheet
    was read.  A DE workbook with many sheets could therefore rescan an entire
    Windows drive dozens of times while the GUI appeared stuck at
    "Building offline interactive HTML report...".  Coordinate discovery is now
    bounded to the workbook, its DE configuration, and explicit/sibling reference
    files, and the result is cached for the lifetime of the builder process.
    """
    try:
        resolved_source = source_path.resolve()
    except OSError:
        resolved_source = source_path
    cache_key = str(resolved_source)
    cached = _COORDINATE_SOURCE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    loaded: list[tuple[int, pd.DataFrame]] = []
    seen_paths: set[Path] = set()

    def add_frame(frame: pd.DataFrame | None, priority: int) -> None:
        coords = _coordinate_frame_from_table(frame) if frame is not None else None
        if coords is not None and not coords.empty:
            loaded.append((priority, coords))

    def add_path(path: Path, priority: int) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        if resolved == resolved_source or resolved in seen_paths or not resolved.is_file():
            return
        seen_paths.add(resolved)
        try:
            suffix = resolved.suffix.lower()
            if suffix in {'.xlsx', '.xlsm'}:
                with pd.ExcelFile(resolved, engine='openpyxl') as book:
                    for sheet in book.sheet_names:
                        if not re.search(r'igv|coordinate|annotation', str(sheet), re.I):
                            continue
                        try:
                            add_frame(read_result_sheet(book, sheet_name=sheet), priority)
                        except Exception:
                            continue
            else:
                sep = ',' if suffix == '.csv' else '\t'
                try:
                    frame = read_result_table(resolved, sep=sep)
                except Exception:
                    frame = pd.read_csv(resolved, sep=None, engine='python', low_memory=False)
                add_frame(frame, priority)
        except Exception:
            return

    # The user-facing workbook may contain an IGV/coordinate/annotation worksheet.
    # Read only those biologically relevant sheets, never every worksheet.
    if resolved_source.suffix.lower() in {'.xlsx', '.xlsm'}:
        try:
            with pd.ExcelFile(resolved_source, engine='openpyxl') as book:
                for sheet in book.sheet_names:
                    name = str(sheet)
                    if not re.search(r'igv|coordinate|annotation', name, re.I):
                        continue
                    try:
                        frame = book.parse(sheet_name=sheet)
                    except Exception:
                        continue
                    priority = 75 if re.search(r'coordinate|annotation', name, re.I) else 70
                    add_frame(frame, priority)
        except Exception:
            pass

    # Search only the result directory itself and its own Intermediate/Reference
    # locations.  This is intentionally non-recursive.
    known_names = (
        ('gene_coordinates.tsv', 100), ('gene coordinates.tsv', 100),
        ('features.saf', 95),
        ('gene_metadata.tsv', 85), ('gene metadata.tsv', 85),
        ('differential_expression_igv_track_data.tsv', 70),
        ('differential expression igv track data.tsv', 70),
    )
    base_dirs = [resolved_source.parent]
    if resolved_source.parent.name.casefold() == 'intermediate files':
        base_dirs.append(resolved_source.parent.parent)
    else:
        base_dirs.append(resolved_source.parent / 'Intermediate files')
    for base in list(base_dirs):
        base_dirs.extend([
            base / 'Browser files' / 'Reference',
            base / 'Reference',
            base / 'Reference support',
        ])
    unique_dirs = list(dict.fromkeys(base_dirs))
    for base in unique_dirs:
        if not base.is_dir():
            continue
        for name, priority in known_names:
            add_path(base / name, priority)

    # The DE configuration already records the exact RNA-processing annotation.
    # Follow that explicit path and its siblings instead of walking parent drives.
    result_dir = resolved_source.parent
    if result_dir.name.casefold() == 'intermediate files':
        result_dir = result_dir.parent
    config_candidates = [
        result_dir / 'Intermediate files' / 'de configuration.json',
        result_dir / 'Intermediate files' / 'de_config.json',
        result_dir / 'de configuration.json',
        result_dir / 'de_config.json',
    ]
    for config_path in config_candidates:
        try:
            config = json.loads(config_path.read_text(encoding='utf-8-sig'))
        except Exception:
            continue
        for key in ('coordinate_file', 'annotation_file'):
            raw = str(config.get(key, '') or '').strip()
            if not raw:
                continue
            candidate = resolve_config_path(raw, result_dir)
            if candidate is None:
                continue
            priority = 110 if key == 'coordinate_file' else 90
            add_path(candidate, priority)
            sibling = candidate.parent
            for name, sibling_priority in known_names:
                add_path(sibling / name, max(priority, sibling_priority))
        break

    _COORDINATE_SOURCE_CACHE[cache_key] = loaded
    return loaded


def _reference_annotation_frames_for_source(
    source_path: Path, bridge_path: Path | None = None, max_rows: int = 1_000_000,
) -> list[pd.DataFrame]:
    """Load bounded canonical annotation/reference tables for fill-only enrichment.

    KEGG result generation may start from a DE table outside the finalized
    Functional result directory.  The identifier bridge records the exact
    canonical reference-support inputs used by the analysis, so follow those
    paths instead of recursively searching a project drive.  Coordinate frames
    discovered by the existing bounded helper are included using the same gene
    keys, allowing ``_merge_de_annotations`` to repair zero coordinates while
    preserving valid values already present in the DE input.
    """
    try:
        resolved_source = source_path.resolve()
    except OSError:
        resolved_source = source_path
    try:
        resolved_bridge = bridge_path.resolve() if bridge_path and bridge_path.is_file() else None
    except OSError:
        resolved_bridge = None
    cache_key = f"{resolved_source}|{resolved_bridge or ''}|{int(max_rows)}"
    cached = _REFERENCE_ANNOTATION_SOURCE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    known_names = {
        "gene metadata.tsv", "gene_metadata.tsv", "gene coordinates.tsv",
        "gene_coordinates.tsv", "features.saf",
    }
    candidate_paths: list[Path] = []
    seen_paths: set[Path] = set()

    def add_path(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        if resolved in seen_paths or not resolved.is_file() or resolved.name.casefold() not in known_names:
            return
        seen_paths.add(resolved)
        candidate_paths.append(resolved)

    base_dirs = [resolved_source.parent]
    if resolved_source.parent.name.casefold() == "intermediate files":
        base_dirs.append(resolved_source.parent.parent)
    else:
        base_dirs.append(resolved_source.parent / "Intermediate files")
    for base in list(base_dirs):
        base_dirs.extend([
            base / "Browser files" / "Reference",
            base / "Reference",
            base / "Reference support",
        ])
    # Finalized DE handoffs retain the exact reference after guest input paths expire.
    for base in list(base_dirs):
        for handoff in ("GO Enrichment and Pathways Input", "Co-expression and Networks Input"):
            base_dirs.append(base / "Inputs for other modules" / handoff / "Reference support")
    for base in dict.fromkeys(base_dirs):
        for name in known_names:
            add_path(base / name)

    if resolved_bridge is not None:
        try:
            bridge = pd.read_csv(
                resolved_bridge, sep="\t", usecols=["bridge_sources"],
                dtype=str, keep_default_na=False, nrows=max_rows,
            )
            for value in bridge["bridge_sources"].drop_duplicates():
                for raw in str(value or "").split(";"):
                    raw = raw.strip()
                    if not raw:
                        continue
                    candidate = resolve_config_path(raw, resolved_bridge.parent)
                    if candidate is not None:
                        add_path(candidate)
        except Exception:
            pass

    frames: list[pd.DataFrame] = []
    for path in candidate_paths:
        try:
            frame = read_delimited(path, max_rows + 1, merge_coordinates=False)
        except Exception:
            continue
        if _gene_key_column(frame):
            frames.append(frame)
    for _priority, coords in _coordinate_candidates_for_source(resolved_source):
        if coords is None or coords.empty:
            continue
        frames.append(coords.rename(columns={"__gene_key": "gene_id"}).copy())

    _REFERENCE_ANNOTATION_SOURCE_CACHE[cache_key] = frames
    return frames


def _find_coordinate_frame(source_path: Path, gene_keys: set[str] | None = None) -> pd.DataFrame | None:
    target_keys = {str(value).strip() for value in (gene_keys or set()) if str(value).strip()}
    scored: list[tuple[tuple[float, float, float, int, int], pd.DataFrame]] = []
    for source_priority, coords in _coordinate_candidates_for_source(source_path):
        strand = coords.get('strand')
        strand_fraction = float(strand.astype(str).isin(['+', '-']).mean()) if strand is not None and len(coords) else 0.0
        has_real_strand = 1.0 if strand_fraction > 0 else 0.0
        if target_keys and '__gene_key' in coords.columns:
            candidate_keys = set(coords['__gene_key'].astype(str).str.strip())
            overlap_fraction = len(target_keys & candidate_keys) / max(1, len(target_keys))
        else:
            overlap_fraction = 0.0
        scored.append(((overlap_fraction, has_real_strand, strand_fraction, source_priority, len(coords)), coords))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    base = scored[0][1].copy()

    # Coordinates and strand can legitimately come from different sources (for
    # example, an IGV audit plus features.saf).  Fill missing strand from the
    # highest-overlap source carrying real +/- annotations.
    strand_candidates = [item for item in scored if item[0][1] > 0 and item[0][2] > 0]
    if strand_candidates and '__gene_key' in base.columns:
        strand_candidates.sort(key=lambda item: (item[0][0], item[0][2], item[0][3], item[0][4]), reverse=True)
        strand_source = strand_candidates[0][1][['__gene_key', 'strand']].copy()
        strand_source = strand_source.drop_duplicates('__gene_key', keep='first').rename(columns={'strand': '__recovered_strand'})
        base = base.merge(strand_source, on='__gene_key', how='left', validate='many_to_one')
        current = _normalize_strand_series(base['strand']) if 'strand' in base.columns else pd.Series('.', index=base.index)
        recovered = _normalize_strand_series(base['__recovered_strand'])
        base['strand'] = current.where(current.isin(['+', '-']), recovered)
        base = base.drop(columns=['__recovered_strand'])
    return base


def _merge_genome_coordinates(frame: pd.DataFrame, source_path: Path) -> pd.DataFrame:
    # Keep an existing valid coordinate table untouched. Otherwise recover coordinates
    # from the IGV audit, canonical RNA-processing coordinate table, SAF, or another
    # worksheet in the same Excel workbook. This prevents table-row-order Circos fallbacks.
    if frame.empty:
        return frame
    existing = _coordinate_frame_from_table(frame)
    has_explicit_coordinates = existing is not None and {"start", "end"}.issubset({str(c) for c in frame.columns})
    existing_strand_fraction = 0.0
    if existing is not None and "strand" in existing.columns and len(existing):
        existing_strand_fraction = float(existing["strand"].astype(str).isin(["+", "-"]).mean())
    # A DE/IGV worksheet may already contain start/end but carry no strand at all.
    # In that case do not freeze the incomplete coordinates: prefer the canonical
    # RNA-processing coordinate/SAF/GFF-derived source so genes are not all drawn
    # on the forward lane.
    if has_explicit_coordinates and existing_strand_fraction >= 0.50:
        return frame
    gene = _first_named_column(frame, ("gene_id", "GeneID", "Geneid", "locus_tag", "gene", "ID", "name"))
    if gene is None:
        return frame
    gene_keys = {str(value).strip() for value in frame[gene].tolist() if str(value).strip()}
    coords = _find_coordinate_frame(source_path, gene_keys)
    if coords is None or coords.empty:
        return frame
    working = frame.copy()
    working["__gene_key"] = working[gene].astype(str).str.strip()
    # Drop coordinate aliases before merge so one canonical set of columns is exposed to Plotly.
    for column in ("seqid", "start", "end", "strand", "chromStart", "chromEnd"):
        if column in working.columns:
            working = working.drop(columns=[column])
    working = working.merge(coords, on="__gene_key", how="left", validate="many_to_one")
    return working.drop(columns=["__gene_key"])


def read_delimited(path: Path, limit: int, sheet_name: str | None = None, *, merge_coordinates: bool = True, excel_book=None) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        if excel_book is not None:
            frame = read_result_sheet(excel_book, sheet_name=sheet_name or 0, nrows=limit)
        else:
            with pd.ExcelFile(path, engine="openpyxl") as book:
                frame = read_result_sheet(book, sheet_name=sheet_name or 0, nrows=limit)
    else:
        sep = "," if suffix == ".csv" else "\t"
        try:
            frame = read_result_table(path, sep=sep, nrows=limit)
        except Exception:
            frame = pd.read_csv(path, sep=None, engine="python", nrows=limit, low_memory=False)
    return _merge_genome_coordinates(frame, path) if merge_coordinates else frame


def clean_json_value(value: Any) -> Any:
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    if isinstance(value, (int, float, str, bool)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value
    return str(value)


def safe_name(value: str, fallback: str = "plot") -> str:
    value = re.sub(r"[^A-Za-z0-9. -]+", " ", value.replace("_", " ").strip())
    value = re.sub(r"\s+", " ", value).strip(" .-")
    return value or fallback


def resolve_config_path(raw: str, output_dir: Path) -> Path | None:
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.exists():
        return candidate.resolve()
    # Configuration produced in WSL is normally already a Linux path. If an old
    # Windows path appears, translate common drive-letter paths locally.
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", raw)
    if match:
        drive = match.group(1).lower()
        tail = match.group(2).replace("\\", "/")
        candidate = Path(f"/mnt/{drive}/{tail}")
        if candidate.exists():
            return candidate.resolve()
    candidate = output_dir / raw
    if candidate.exists():
        return candidate.resolve()
    return None



def _member_annotation_lookup(output_dir: Path) -> dict[str, dict[str, str]]:
    """Build member-sheet records from already-finalized Functional/DE files."""

    fields = (
        "function", "protein", "log2FoldChange", "pvalue", "padj", "contig",
        "start", "end", "strand", "bp_annotations", "mf_annotations",
        "cc_annotations", "significant_terms",
    )
    def row_mappings(frame):
        # iterrows uses frame.values as well; retain its common row dtype.
        if not frame.columns.is_unique or isinstance(frame.columns, pd.MultiIndex):
            for _, row in frame.iterrows():
                yield row
            return
        columns = list(frame.columns)
        scalar_types = (str, int, float, bool, type(None), np.str_, np.int64, np.float64, np.bool_)
        for index, values in zip(frame.index, frame.values):
            if all(type(value) in scalar_types for value in values):
                yield dict(zip(columns, values))
            else:
                # Keep pandas conversion for dates, extension values and unusual scalars.
                yield pd.Series(values, index=frame.columns, name=index)

    lookup: dict[str, dict[str, str]] = {}
    significant_by_gene: dict[str, list[tuple[float, str]]] = {}
    alias_names = (
        "gene_id", "GeneID", "Geneid", "locus_tag", "gene", "ID", "name",
        "original_id", "query_id", "input_id", "matched_accession", "accession",
        "uniprot_accession", "entry_name", "protein_id", "refseq_protein",
    )

    def text(value: object) -> str:
        if value is None:
            return ""
        try:
            if pd.isna(value):
                return ""
        except (TypeError, ValueError):
            pass
        value = str(value).strip()
        return "" if value.casefold() in {"", "nan", "none", "na"} else value

    alias_column_cache = {}

    def aliases(row: pd.Series, frame: pd.DataFrame) -> list[str]:
        cached = alias_column_cache.get(id(frame))
        if cached is None or cached[0] is not frame.columns:
            columns = tuple(dict.fromkeys(c for c in (_first_named_column(frame, (name,)) for name in alias_names) if c))
            cached = alias_column_cache[id(frame)] = (frame.columns, columns)
        columns = cached[1]
        values: list[str] = []
        for column in columns:
            for value in re.split(r"[;,|]", text(row.get(column, ""))):
                value = value.strip()
                if value:
                    values.append(value)
        return list(dict.fromkeys(values))

    def record(gene: str) -> dict[str, str]:
        return lookup.setdefault(gene, {field: "" for field in fields})

    def merge(gene_aliases: list[str], values: dict[str, str], *, overwrite: bool = False) -> None:
        for gene in gene_aliases:
            target = record(gene)
            for key, value in values.items():
                value = text(value)
                if value and (overwrite or not target.get(key)):
                    target[key] = value

    config: dict[str, Any] = {}
    config_names = (
        "combined configuration.json", "combined_config.json",
        "enrichment configuration.json", "enrichment_config.json",
    )
    for root in (output_dir, output_dir / "Intermediate files", output_dir / "Technical details"):
        for name in config_names:
            try:
                config = json.loads((root / name).read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if isinstance(config, dict):
                break
        if config:
            break

    result_file = resolve_config_path(str(config.get("result_file", "") or ""), output_dir)
    result_root = result_file.parent if result_file else None
    search_roots = [
        output_dir,
        output_dir / "Gene-to-term mapping (online)",
        output_dir / "Gene-to-term mapping (offline)",
        output_dir / "Functional annotation",
        output_dir / "Intermediate files",
        output_dir / "Technical details" / "Data tables",
    ]
    if result_root:
        search_roots.extend((result_root, result_root / "Reference support", result_root / "Reference"))
    search_roots = list(dict.fromkeys(root for root in search_roots if root.is_dir()))

    def candidate_files(names: tuple[str, ...]) -> list[Path]:
        found: list[Path] = []
        for root in search_roots:
            for name in names:
                path = root / name
                if path.is_file() and path not in found:
                    found.append(path)
        return found

    annotation_paths = candidate_files((
        "gene_metadata.tsv", "gene metadata.tsv", "gene_annotations.tsv",
        "gene annotation.tsv", "identifier_bridge.tsv", "identifier bridge.tsv",
    ))
    annotation_paths.sort(key=lambda path: (0 if path.name.casefold().replace(" ", "_") == "gene_metadata.tsv" else 1, natural_key(str(path))))
    annotation_sources: list[tuple[Path, str | None]] = [(path, None) for path in annotation_paths]
    for workbook in sorted(output_dir.glob("*.xlsx"), key=lambda item: natural_key(item.name)):
        try:
            sheets = pd.ExcelFile(workbook, engine="openpyxl").sheet_names
        except Exception:
            continue
        annotation_sources.extend(
            (workbook, str(sheet)) for sheet in sheets
            if str(sheet).casefold() in {"gene annotations", "gene annotation", "gene metadata", "protein annotations"}
        )
    function_names = ("gene_function", "product", "protein_name", "protein names", "function", "description", "annotation", "name", "gene_name")
    accession_names = ("matched_accession", "uniprot_accession", "accession", "protein_id", "refseq_protein", "entry_name")
    for path, sheet in annotation_sources:
        try:
            frame = read_delimited(path, MAX_ROWS_HARD, sheet, merge_coordinates=False)
        except Exception:
            continue
        function_cols = list(dict.fromkeys(c for c in (_first_named_column(frame, (name,)) for name in function_names) if c))
        accession_cols = list(dict.fromkeys(c for c in (_first_named_column(frame, (name,)) for name in accession_names) if c))
        bp_col = _first_named_column(frame, ("go_bp", "BP annotations"))
        mf_col = _first_named_column(frame, ("go_mf", "MF annotations"))
        cc_col = _first_named_column(frame, ("go_cc", "CC annotations"))
        contig_col = _first_named_column(frame, ("contig", "Chr", "seqid", "chromosome", "replicon"))
        start_col = _first_named_column(frame, ("start", "Start", "start_1based", "gene_start"))
        end_col = _first_named_column(frame, ("end", "End", "end_1based", "gene_end"))
        strand_col = _first_named_column(frame, ("strand", "Strand", "orientation"))
        for row in row_mappings(frame):
            gene_aliases = aliases(row, frame)
            if not gene_aliases:
                continue
            function = next((text(row.get(column)) for column in function_cols if text(row.get(column))), "")
            protein = next((text(row.get(column)) for column in accession_cols if text(row.get(column))), "")
            merge(gene_aliases, {
                "function": function,
                "protein": protein,
                "bp_annotations": text(row.get(bp_col)) if bp_col else "",
                "mf_annotations": text(row.get(mf_col)) if mf_col else "",
                "cc_annotations": text(row.get(cc_col)) if cc_col else "",
                "contig": text(row.get(contig_col)) if contig_col else "",
                "start": text(row.get(start_col)) if start_col else "",
                "end": text(row.get(end_col)) if end_col else "",
                "strand": text(row.get(strand_col)) if strand_col else "",
            })

    if result_file and result_file.is_file():
        try:
            de_frame = read_delimited(result_file, MAX_ROWS_HARD, merge_coordinates=False)
        except Exception:
            de_frame = pd.DataFrame()
        if not de_frame.empty:
            lfc_col = _first_named_column(de_frame, ("log2FoldChange", "logFC", "log2_fc", "log2fc"))
            pvalue_col = _first_named_column(de_frame, ("pvalue", "PValue", "P.Value", "p_value"))
            padj_col = _first_named_column(de_frame, ("padj", "FDR", "adj.P.Val", "p.adjust"))
            for row in row_mappings(de_frame):
                gene_aliases = aliases(row, de_frame)
                if gene_aliases:
                    merge(gene_aliases, {
                        "log2FoldChange": text(row.get(lfc_col)) if lfc_col else "",
                        "pvalue": text(row.get(pvalue_col)) if pvalue_col else "",
                        "padj": text(row.get(padj_col)) if padj_col else "",
                    })

    for path in candidate_files(("features.saf", "gene_coordinates.tsv", "gene coordinates.tsv")):
        try:
            frame = read_delimited(path, MAX_ROWS_HARD, merge_coordinates=False)
        except Exception:
            continue
        contig_col = _first_named_column(frame, ("Chr", "contig", "seqid", "chromosome", "replicon"))
        start_col = _first_named_column(frame, ("Start", "start", "start_1based", "gene_start"))
        end_col = _first_named_column(frame, ("End", "end", "end_1based", "gene_end"))
        strand_col = _first_named_column(frame, ("Strand", "strand", "orientation"))
        for row in row_mappings(frame):
            gene_aliases = aliases(row, frame)
            if gene_aliases:
                merge(gene_aliases, {
                    "contig": text(row.get(contig_col)) if contig_col else "",
                    "start": text(row.get(start_col)) if start_col else "",
                    "end": text(row.get(end_col)) if end_col else "",
                    "strand": text(row.get(strand_col)) if strand_col else "",
                }, overwrite=True)

    go_paths = candidate_files(("gene_to_go.tsv", "gene to go.tsv"))
    for path in go_paths:
        try:
            frame = read_delimited(path, MAX_ROWS_HARD, merge_coordinates=False)
        except Exception:
            continue
        term_col = _first_named_column(frame, ("term_id", "GO_ID", "go_id", "ID"))
        name_col = _first_named_column(frame, ("term_name", "Description", "description", "name"))
        aspect_col = _first_named_column(frame, ("aspect", "ontology", "category"))
        if not term_col:
            continue
        collected: dict[tuple[str, str], list[str]] = {}
        for row in row_mappings(frame):
            term_id, term_name = text(row.get(term_col)), text(row.get(name_col)) if name_col else ""
            aspect = text(row.get(aspect_col)).upper() if aspect_col else ""
            aspect = {"BIOLOGICAL PROCESS": "BP", "MOLECULAR FUNCTION": "MF", "CELLULAR COMPONENT": "CC"}.get(aspect, aspect)
            if not term_id or aspect not in {"BP", "MF", "CC"}:
                continue
            label = f"{term_id} · {term_name}" if term_name else term_id
            for gene in aliases(row, frame):
                collected.setdefault((gene, aspect), []).append(label)
        for (gene, aspect), labels in collected.items():
            merge([gene], {f"{aspect.lower()}_annotations": "; ".join(dict.fromkeys(labels))})

    enrichment_frames: list[pd.DataFrame] = []
    for path in candidate_files(("enrichment_results.tsv", "enrichment results.tsv")):
        try:
            enrichment_frames.append(read_delimited(path, MAX_ROWS_HARD, merge_coordinates=False))
        except Exception:
            pass
    for workbook in sorted(output_dir.glob("*.xlsx"), key=lambda item: natural_key(item.name)):
        try:
            if "Enrichment results" in pd.ExcelFile(workbook, engine="openpyxl").sheet_names:
                enrichment_frames.append(read_delimited(workbook, MAX_ROWS_HARD, "Enrichment results", merge_coordinates=False))
        except Exception:
            pass
    cutoff = float(config.get("term_padj_cutoff", .05) or .05)
    for frame in enrichment_frames:
        if frame.empty:
            continue
        term_col = _first_named_column(frame, ("ID", "term_id", "GO_ID"))
        name_col = _first_named_column(frame, ("Description", "term_name", "description"))
        padj_col = _first_named_column(frame, ("p.adjust", "padj", "FDR", "qvalue"))
        genes_col = _first_named_column(frame, ("geneID", "gene_id", "genes", "core_enrichment", "leadingEdge"))
        aspect_col = _first_named_column(frame, ("ontology", "aspect", "Category"))
        if not term_col or not padj_col or not genes_col:
            continue
        for _, row in frame.iterrows():
            try:
                adjusted = float(row.get(padj_col))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(adjusted) or adjusted > cutoff:
                continue
            term_id, term_name = text(row.get(term_col)), text(row.get(name_col)) if name_col else ""
            aspect = text(row.get(aspect_col)).upper() if aspect_col else ""
            aspect = {"BIOLOGICAL PROCESS": "BP", "MOLECULAR FUNCTION": "MF", "CELLULAR COMPONENT": "CC"}.get(aspect, aspect)
            prefix = f"{aspect}: " if aspect else ""
            label = f"{prefix}{term_id}{' · ' + term_name if term_name else ''} (adj p={adjusted:.3g})"
            for gene in re.split(r"[/;,|]", text(row.get(genes_col))):
                gene = gene.strip()
                if gene:
                    significant_by_gene.setdefault(gene, []).append((adjusted, label))
    for gene, values in significant_by_gene.items():
        merge([gene], {"significant_terms": "; ".join(label for _, label in sorted(set(values), key=lambda item: (item[0], item[1])))})
    return lookup


def report_comparisons(output_dir: Path) -> list[dict]:
    index = output_dir / "Intermediate files" / "Comparisons" / "index.json"
    if index.is_file():
        rows = json.loads(index.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not rows:
            raise ValueError("Invalid comparison index")
        labels = set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("contrast"), str) or not row["contrast"].strip() or row["contrast"] in labels:
                raise ValueError("Missing or duplicated comparison label")
            labels.add(row["contrast"])
            for field in ("directory", "input", "config"):
                relative = Path(row[field])
                if relative.is_absolute() or not (output_dir / relative).resolve().is_relative_to(output_dir.resolve()):
                    raise ValueError("Comparison path leaves the result directory")
        return rows
    for relative in ("ora_method_provenance.json", "Intermediate files/ora method provenance.json"):
        path = output_dir / relative
        if path.is_file():
            label = json.loads(path.read_text(encoding="utf-8-sig")).get("contrast")
            if isinstance(label, str) and label.strip():
                return [{"contrast": label, "directory": "."}]
    return []


@dataclass(frozen=True)
class TableSource:
    key: str
    label: str
    path: Path
    origin: str
    sheet_name: str | None = None
    comparison: str = ""


def functional_coverage_html(output_dir: Path) -> str:
    sections = []
    regulon_file = output_dir / "Intermediate files" / "regulon coverage.tsv"
    if regulon_file.is_file():
        def inline_table(frame, columns):
            heads = "".join("<th>" + html.escape(column.replace("_", " ")) + "</th>" for column in columns)
            rows = "".join("<tr>" + "".join("<td>" + html.escape(str(row.get(column, ""))) + "</td>"
                           for column in columns) + "</tr>" for row in frame.to_dict("records"))
            return "<table><thead><tr>" + heads + "</tr></thead><tbody>" + rows + "</tbody></table>"
        coverage = pd.read_csv(regulon_file, sep="\t", keep_default_na=False)
        content = inline_table(coverage, ("direction", "taxonomy_id", "source", "dataset_release",
                                         "tested_genes", "background_genes", "selected_mapped_genes", "tested_regulons"))
        result = output_dir / "Intermediate files" / "regulon enrichment.tsv"
        if result.is_file():
            tests = pd.read_csv(result, sep="\t", keep_default_na=False, dtype={"term_id":str})
            display = tests.sort_values(["direction","p_adjust_BH"]).groupby("direction",sort=False).head(100)
            content += inline_table(display, ("direction", "term_id", "term_name", "Count", "fold_enrichment", "p_adjust_BH"))
        sections.append("<details><summary>Organism-specific regulon enrichment</summary>"
                        "<p>Directional overrepresentation uses the tested-and-mapped background. BH correction is applied per direction. "
                        "See the workbook for the complete results and source fingerprint.</p>"
                        "<div style='max-height:36vh;overflow:auto'>" + content + "</div></details>")
    return "".join(sections)


def companion_gsea_directory(output_dir: Path) -> Path | None:
    intermediate = output_dir / "Intermediate files"
    directory = intermediate / "GSEA alongside ORA"
    if (directory / "enrichment_results.tsv").is_file() and not (intermediate / "GSEA alongside ORA failed.txt").is_file():
        return directory
    return None


class StudioState:
    def __init__(self, module: str, output_dir: Path, idle_seconds: int) -> None:
        self.module = module
        self.output_dir = output_dir.resolve()
        # Differential-expression publication exports are browser downloads, not
        # persistent analysis-result folders.  The localhost compatibility server
        # therefore stages DE exports in a temporary directory and serves them to
        # the browser.  This keeps the DE result layout limited to Intermediate
        # files, BedGraph, the root-level interactive HTML report, and the Excel workbook.
        self._export_temp = tempfile.TemporaryDirectory(prefix=".bra_de_export_", dir=self.output_dir) if self.module == "de" else None
        self.export_dir = Path(self._export_temp.name) if self._export_temp is not None else (self.output_dir / "Figures" / "User exports")
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.idle_seconds = max(300, idle_seconds)
        self.started_at = time.time()
        self.last_activity = time.time()
        self.tables = self._discover_tables()
        self.member_annotations = _member_annotation_lookup(self.output_dir) if self.module in {"enrichment", "combined"} else {}
        self.exports: dict[str, Path] = {}
        self.server: ThreadingHTTPServer | None = None

    def touch(self) -> None:
        self.last_activity = time.time()

    def _discover_tables(self) -> list[TableSource]:
        discovered: dict[tuple[Path, str | None], TableSource] = {}
        from publication_bundle import optional_route_status, verified_optional_workbook
        blocked_optional, optional_rows, _, optional_scopes = optional_route_status(self.output_dir) if self.module in {"combined", "enrichment"} else ({}, [], [], set())

        def add(path: Path, origin: str, label: str | None = None, comparison: str = "") -> None:
            try:
                resolved = path.resolve()
            except Exception:
                return
            if not resolved.is_file() or resolved.suffix.lower() not in {".tsv", ".txt", ".csv", ".xlsx", ".xlsm"}:
                return
            if any(resolved.is_relative_to(scope) for scope in blocked_optional):
                return
            sheets: list[str | None] = [None]
            if resolved.suffix.lower() in {".xlsx", ".xlsm"}:
                try:
                    with pd.ExcelFile(resolved, engine="openpyxl") as workbook:
                        workbook_sheets = [str(name) for name in workbook.sheet_names]
                    if optional_scopes and not verified_optional_workbook(resolved, self.output_dir, True):
                        workbook_sheets = [name for name in workbook_sheets if name == "NSEA and MeSH status" or not re.match(r"^(?:NSEA|MeSH ORA|MeSH GSEA)(?: |$)", name)]
                    preferred_sheets = {name.casefold(): index for index, name in enumerate(PREFERRED_WORKBOOK_SHEETS.get(self.module, []))}
                    original_order = {name: index for index, name in enumerate(workbook_sheets)}
                    sheets = sorted(workbook_sheets, key=lambda name: (preferred_sheets.get(name.casefold(), len(preferred_sheets) + original_order[name]), original_order[name]))
                except Exception:
                    return
            for sheet_name in sheets:
                identity = (resolved, sheet_name)
                if identity in discovered:
                    if origin.startswith("optional_"):
                        previous = discovered[identity]
                        discovered[identity] = TableSource(previous.key, label or previous.label, previous.path, origin, previous.sheet_name, comparison)
                    continue
                display = label or resolved.name
                if sheet_name is not None:
                    display = f"{resolved.stem} · {sheet_name} · Excel"
                key = f"table_{len(discovered) + 1}"
                discovered[identity] = TableSource(key=key, label=display, path=resolved, origin=origin, sheet_name=sheet_name, comparison=comparison)

        # Prefer the user-facing Excel workbook when it exists, while retaining
        # technical TSV/CSV inputs as selectable fallbacks for older runs.
        for path in sorted(self.output_dir.glob("*.xlsx"), key=lambda p: natural_key(p.name)):
            add(path, "result")
        for path in sorted(self.output_dir.glob("*.xlsm"), key=lambda p: natural_key(p.name)):
            add(path, "result")

        preferred = PREFERRED_FILES.get(self.module, [])
        for filename in preferred:
            for candidate_name in {filename, filename.replace("_", " ")}:
                add(self.output_dir / candidate_name, "result")
                add(self.output_dir / "Intermediate files" / candidate_name, "result")
                add(self.output_dir / "Technical details" / "Data tables" / candidate_name, "result")

        for path in sorted(self.output_dir.glob("*"), key=lambda p: natural_key(p.name)):
            add(path, "result")
        technical_tables = self.output_dir / "Technical details" / "Data tables"
        if technical_tables.is_dir():
            for path in sorted(technical_tables.glob("*"), key=lambda p: natural_key(p.name)):
                add(path, "result")
        intermediate_tables = self.output_dir / "Intermediate files"
        if intermediate_tables.is_dir():
            for path in sorted(intermediate_tables.glob("*"), key=lambda p: natural_key(p.name)):
                add(path, "result")

        for database, directory in (("GO", self.output_dir), ("Pathway", self.output_dir / "Intermediate files" / "Integrated database runs" / "Pathway")):
            for direction in ("pooled", "higher", "lower"):
                add(directory / "Intermediate files" / "Directional ORA" / direction / "enrichment_results.tsv",
                    "ora_directional", f"{database} {ORA_VIEW_LABELS[direction]}")
        if self.module in {"combined", "enrichment"}:
            for item in report_comparisons(self.output_dir):
                if item["directory"] == ".":
                    continue
                directory = self.output_dir / item["directory"]
                linked_tables = ("enrichment_results.tsv", "leading_edge_genes.tsv", "gsea_ranked_metric.tsv",
                    "gsea_running_score_profiles.tsv", "term_gene_membership.tsv", "pathway_enrichment_results.tsv",
                    "pathway_gene_mapping.tsv", "string_ppi_nodes.tsv", "string_ppi_edges.tsv",
                    "go_category_summary.tsv", "go_gene_length_annotations.tsv", "go_cellular_component_summary.tsv",
                    "go_dag_focus_nodes.tsv", "go_level_distribution.tsv", "gene_annotations.tsv", "de_selected_genes.tsv")
                for path in (directory / name for name in linked_tables):
                    add(path, "comparison", path.stem.replace("_", " "), item["contrast"])
                for database, support in (("GO", directory), ("Pathway", directory / "Intermediate files" / "Integrated database runs" / "Pathway")):
                    for direction in ("pooled", "higher", "lower"):
                        add(support / "Intermediate files" / "Directional ORA" / direction / "enrichment_results.tsv", "ora_directional", f"{database} {ORA_VIEW_LABELS[direction]}", item["contrast"])
                add(directory / "Intermediate files" / "GSEA alongside ORA" / "enrichment_results.tsv", "gsea", "GSEA results", item["contrast"])
        if self.module == "combined":
            gsea_dir = companion_gsea_directory(self.output_dir)
            if gsea_dir is not None:
                add(gsea_dir / "enrichment_results.tsv", "gsea", "GSEA results")

        optional_status = self.output_dir / "Intermediate files" / "Optional enrichment status.tsv"
        if self.module in {"combined", "enrichment"} and optional_status.is_file():
            add(optional_status, "optional_status", "NSEA and MeSH status")
            add(self.output_dir / "Intermediate files/Optional enrichment/Donor screening/Donor screening coverage.tsv", "optional_screening", "Donor screening coverage")
            for row in optional_rows:
                directory = self.output_dir / row["directory"]
                if directory.resolve() not in blocked_optional and row["status"] in {"completed", "empty"}:
                    add(directory / "enrichment_results.tsv", "optional_" + row["analysis"], row["analysis"] + " results", row["contrast"])

        config_names = {f"{self.module}_config.json", f"{self.module} configuration.json"}
        config_candidates = [self.output_dir / name for name in config_names]
        config_candidates += [self.output_dir / "Intermediate files" / name for name in config_names]
        config_candidates += [self.output_dir / "Technical details" / name for name in config_names]
        if self.module == "enrichment":
            config_candidates += [self.output_dir / "enrichment configuration.json"]
            config_candidates += [self.output_dir / "Intermediate files" / "enrichment configuration.json"]
            config_candidates += [self.output_dir / "Technical details" / "enrichment configuration.json"]
        elif self.module == "combined":
            for config_name in ("combined configuration.json", "enrichment configuration.json", "network configuration.json"):
                config_candidates += [self.output_dir / config_name]
                config_candidates += [self.output_dir / "Intermediate files" / config_name]
                config_candidates += [self.output_dir / "Technical details" / config_name]
        for config_path in config_candidates:
            try:
                config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            for key in CONFIG_INPUT_KEYS.get(self.module, []):
                resolved = resolve_config_path(str(config.get(key, "")), self.output_dir)
                if resolved:
                    add(resolved, "analysis input", f"{resolved.name} · input")

        # For GO/Enrichment, the generic plot builder intentionally uses only the
        # user-facing Enrichment results worksheet. Other workbook sheets support
        # specialized analyses but are not valid generic X/Y plot tables.
        values = list(discovered.values())
        if self.module in {"combined", "enrichment"}:
            values = [TableSource(item.key, "Multi-contrast enrichment", item.path, "comparison", item.sheet_name, item.comparison)
                      if (str(item.sheet_name or "").casefold() == "multi-contrast enrichment" or item.path.name.replace(" ", "_").casefold() == "multi_contrast_enrichment.tsv") else item for item in values]
        if self.module == "enrichment":
            preferred = [s for s in values if str(s.sheet_name or "").casefold() == "enrichment results"]
            if not preferred:
                preferred = [s for s in values if s.path.name.casefold().replace(" ", "_") == "enrichment_results.tsv"]
            if preferred:
                values = [*preferred[:1], *(item for item in values if item.origin in {"ora_directional", "comparison", "gsea"} or item.origin.startswith("optional_"))]
        # Stable keys after all files are discovered.
        tables = []
        for index, source in enumerate(values, start=1):
            tables.append(TableSource(key=f"table_{index}", label=source.label, path=source.path, origin=source.origin, sheet_name=source.sheet_name, comparison=source.comparison))
        return tables

    def source(self, key: str) -> TableSource | None:
        return next((item for item in self.tables if item.key == key), None)

    def table_metadata(self, source: TableSource) -> dict[str, Any]:
        frame = read_delimited(source.path, 200, source.sheet_name)
        columns = []
        for column in frame.columns:
            series = frame[column]
            numeric = pd.to_numeric(series, errors="coerce")
            numeric_fraction = float(numeric.notna().mean()) if len(series) else 0.0
            columns.append(
                {
                    "name": str(column),
                    "kind": "numeric" if numeric_fraction >= 0.75 else "categorical",
                    "unique": int(series.nunique(dropna=True)),
                }
            )
        return {
            "key": source.key,
            "label": source.label,
            "origin": source.origin,
            "comparison": source.comparison,
            "filename": source.path.name,
            "sheet_name": source.sheet_name,
            "columns": columns,
        }


HTML_TEMPLATE = r'''<div id="studio-app" data-module="__MODULE__">
  <div class="topbar compact-topbar">
    <p class="topbar-hint">Choose a visualization and refine its appearance. Plot titles are optional.</p>
    <div class="status-pill" id="serverStatus">Local and private</div>
  </div>

  __COMPANION_ANALYSES_TOP__

  <div class="workspace">
    <aside class="sidebar">
      <details class="control-section" open>
        <summary>__SECTION_ONE_TITLE__</summary>
        <div class="control-section-body">
        __SECTION_ONE_EXTRA__
        __DE_EVIDENCE_PANEL__
        <div id="genericDataControls" hidden>
          <select id="tableSelect" hidden aria-hidden="true" tabindex="-1"></select>
          <select id="rowLimit" hidden aria-hidden="true" tabindex="-1"><option value="200000" selected>200,000</option></select>
          <input id="variableSearch" type="search" placeholder="Search variables" aria-label="Search variables">
          <div id="variableList" class="variable-list" aria-label="Available variables"></div>
          <p class="hint">Drag a variable to a role below. You can also click a variable, then click a role.</p>
          <div id="genericPlotSection">
            <select id="plotType" hidden aria-hidden="true" tabindex="-1"></select>
            <div class="roles" id="roles">
              <button type="button" class="role" data-role="x"><span>X</span><strong>Drop variable</strong></button>
              <button type="button" class="role" data-role="y"><span>Y</span><strong>Drop variable</strong></button>
              <button type="button" class="role" data-role="value"><span>Value / weight</span><strong>Optional</strong></button>
              <button type="button" class="role" data-role="color"><span>Color / group</span><strong>Optional</strong></button>
              <button type="button" class="role" data-role="size"><span>Size</span><strong>Optional</strong></button>
              <button type="button" class="role" data-role="label"><span>Label</span><strong>Optional</strong></button>
            </div>
            <div class="button-row">
              <button type="button" id="autoAssign">Auto-assign</button>
              <button type="button" id="clearRoles">Clear</button>
            </div>
          </div>
        </div>
        </div>
      </details>

      <details class="control-section" id="cellularFilterSection" hidden open>
        <summary>2. Cellular map filter</summary>
        <label>Display genes<select id="cellularFilterMode">
          <option value="all">All genes with Cellular Component annotations</option><option value="de">Significant differentially expressed genes</option>
          <option value="bp">Genes in significant Biological Process terms</option><option value="mf">Genes in significant Molecular Function terms</option>
          <option value="cc">Genes in significant Cellular Component terms</option><option value="go">Genes in any significant Gene Ontology term</option>
        </select></label><p class="hint" id="cellularFilterStatus">Display filter using existing results only.</p>
      </details>
      <details class="control-section" id="enrichmentTermSection" hidden open>
        <summary>2. Displayed enrichment terms</summary>
        <div class="control-section-body enrichment-term-body">
          <div class="enrichment-term-modes" role="radiogroup" aria-label="Enrichment term selection mode">
            <label class="check"><input type="radio" name="enrichmentTermMode" value="auto" checked> Automatic</label>
            <label class="check"><input type="radio" name="enrichmentTermMode" value="manual"> Manual</label>
          </div>
          <label for="enrichmentTermSearch">Search</label><input id="enrichmentTermSearch" type="search" placeholder="Term ID or description">
          <div class="two-col enrichment-term-filters">
            <label for="enrichmentTermSignificance">Significance<select id="enrichmentTermSignificance"><option value="all">All</option><option value="Significant">Significant</option><option value="Not significant">Not significant</option><option value="Not available">Not available</option></select></label>
            <label for="enrichmentTermOntology">Ontology<select id="enrichmentTermOntology"><option value="all">All</option></select></label>
          </div>
          <label for="enrichmentTermSort">Sort<select id="enrichmentTermSort"><option value="padj">Adjusted p ascending</option><option value="name">Description A–Z</option><option value="id">Term ID</option></select></label>
          <div class="button-row"><button type="button" id="enrichmentTermAutomaticSet">Select automatic set</button><button type="button" id="enrichmentTermClear">Clear</button></div>
          <div id="enrichmentTermList" class="enrichment-term-list" role="list"></div>
          <div class="enrichment-term-pages"><button type="button" id="enrichmentTermPrevious">Previous</button><span id="enrichmentTermPage"></span><button type="button" id="enrichmentTermNext">Next</button></div>
          <p class="hint" id="enrichmentTermStatus" role="status"></p>
        </div>
      </details>

      <details class="control-section" id="keggSidebarSection" hidden open>
        <summary>2. KEGG pathway map</summary>
        <div class="control-section-body kegg-sidebar-body">
          <p class="hint kegg-status" id="keggSidebarStatus" role="status"></p>
          <label for="keggSidebarPathway">Pathway</label><select id="keggSidebarPathway"></select>
          <label for="keggSidebarRegulation">Mapped genes</label><select id="keggSidebarRegulation"><option value="all">All</option><option value="significant">Significant</option><option value="up">Up</option><option value="down">Down</option></select>
          <label for="keggSidebarColour">DE colour mode</label><select id="keggSidebarColour"><option value="all">All measured genes</option><option value="significant">Significant genes only</option></select>
          <label for="keggSidebarScale">log₂ FC limit ±</label><input id="keggSidebarScale" type="number" min="0.01" step="0.5" value="2">
          <div class="kegg-color-row">
            <label for="keggSidebarDownColor">Down-regulation color<input id="keggSidebarDownColor" type="color" value="#287ab5"></label>
            <label for="keggSidebarUpColor">Up-regulation color<input id="keggSidebarUpColor" type="color" value="#d1495b"></label>
          </div>
          <div id="keggSidebarLegend" class="kegg-sidebar-legend" aria-label="KEGG expression-map legend">
            <div class="kegg-sidebar-scale"><span>Down</span><span id="keggSidebarLow">−2</span><span id="keggSidebarGradient"></span><span id="keggSidebarHigh">+2</span><span>Up</span></div>
            <span>One dot = one mapped gene.</span>
            <span>Dot size increases with |log₂ FC|.</span>
            <span><i class="kegg-hatched-dot"></i>Missing fold change uses a fixed small hatched dot.</span>
          </div>
          <label for="keggSidebarGene">Find gene</label><input id="keggSidebarGene" type="search" placeholder="Exact gene ID">
          <div class="button-row"><button type="button" id="keggSidebarFindGene">Find</button></div>
          <p class="hint" id="keggSidebarNotice" role="status"></p>
        </div>
      </details>

      <details class="control-section" id="specializedViewSection" hidden open>
        <summary>2. View</summary>
        <div class="control-section-body">
          <label id="specializedViewChecklistLabel">Available views</label>
          <select id="specializedViewSelect" hidden aria-hidden="true" tabindex="-1"></select>
          <div id="specializedViewChecklist" class="analysis-check-list compact-analysis-check-list" role="group" aria-labelledby="specializedViewChecklistLabel"></div>
          <p class="hint" id="specializedViewHint"></p>
        </div>
      </details>

      <details class="control-section" id="appearanceSection" open>
        <summary id="appearanceSectionSummary">3. Appearance</summary>
        <div class="control-section-body">
        <div id="pcaModeControl" class="special-options" hidden>
          <h3>Sample PCA</h3>
          <label>PCA mode
            <select id="pcaMode">
              <option value="2d" selected>2D</option>
              <option value="3d">Interactive 3D</option>
            </select>
          </label>
        </div>
        <div id="functionalPrimaryControls" class="two-col" hidden></div>
        <div id="goSemanticMethodControl" class="semantic-method-control" hidden>
          <div class="semantic-method-row"><label for="goSemanticMethod">Similarity method<select id="goSemanticMethod"><option value="Lin" selected>Lin</option><option value="Wang">Wang</option><option value="Resnik">Resnik</option><option value="Rel">Rel</option><option value="Jiang">Jiang</option></select></label><button type="button" id="goSemanticMethodHelp" class="semantic-help-button" aria-label="About GO semantic-similarity methods" aria-expanded="false">?</button></div>
          <p id="goSemanticMethodHint" hidden></p>
          <div id="goSemanticMethodHelpPanel" class="semantic-help-panel" hidden><p><strong>Lin</strong> — Balanced normalized information-content similarity; corpus dependent.</p><p><strong>Wang</strong> — Directly uses GO graph topology; depends on relationship weighting.</p><p><strong>Resnik</strong> — Uses the most informative common ancestor; less directly reflects term-to-ancestor distance and is corpus dependent.</p><p><strong>Rel</strong> — Reduces the influence of overly general ancestors; can strongly down-weight broad terms.</p><p><strong>Jiang</strong> — Sensitive information-content distance; less intuitive and corpus dependent.</p></div>
        </div>
        __DE_EVIDENCE_OPTIONS__
        <div id="plotTitleControls">
          <label for="plotTitle">Plot title (optional)</label>
          <input id="plotTitle" type="text" value="" placeholder="Leave blank for no plot title">
        </div>
        <div id="moduleRenameControls" class="module-rename-controls" hidden>
          <h3>Detected module names</h3>
          <p class="hint">Modules are detected automatically. Rename them here; plots and the linked spreadsheet update without changing the original result files.</p>
          <div id="moduleRenameList" class="module-rename-list"></div>
        </div>
        <div class="axis-title-grid" id="axisTitleInputs">
          <label id="xTitleControl">X-axis title<input id="xTitle" type="text"></label>
          <label id="yTitleControl">Y-axis title<input id="yTitle" type="text"></label>
          <label id="y2TitleControl" hidden>Secondary Y-axis title<input id="y2Title" type="text"></label>
          <label id="zTitleControl" hidden>Z-axis title<input id="zTitle" type="text"></label>
        </div>
        <label id="axisTitleToggle" class="check appearance-check"><input id="showAxisTitles" type="checkbox" checked> Show axis titles</label>
        <div class="axis-spacing-controls" id="axisSpacingControls">
          <h3>Plot margins</h3>
          <label for="yAxisSpace">Left (Y axis)</label>
          <div class="margin-input-row"><input id="yAxisSpace" type="range" min="0" max="1200" step="1" value="0" aria-label="Left (Y axis) slider">
          <input id="yAxisSpaceNumber" type="number" min="0" max="1200" step="1" value="0" aria-label="Left (Y axis) pixels"><span>px</span></div>
          <label for="rightAxisSpace">Right (Y axis)</label>
          <div class="margin-input-row"><input id="rightAxisSpace" type="range" min="0" max="1200" step="1" value="0" aria-label="Right (Y axis) slider">
          <input id="rightAxisSpaceNumber" type="number" min="0" max="1200" step="1" value="0" aria-label="Right (Y axis) pixels"><span>px</span></div>
          <label for="xAxisSpace">Bottom (X axis)</label>
          <div class="margin-input-row"><input id="xAxisSpace" type="range" min="0" max="1200" step="1" value="0" aria-label="Bottom (X axis) slider">
          <input id="xAxisSpaceNumber" type="number" min="0" max="1200" step="1" value="0" aria-label="Bottom (X axis) pixels"><span>px</span></div>
          <label for="topAxisSpace">Top (X axis)</label>
          <div class="margin-input-row"><input id="topAxisSpace" type="range" min="0" max="1200" step="1" value="0" aria-label="Top (X axis) slider">
          <input id="topAxisSpaceNumber" type="number" min="0" max="1200" step="1" value="0" aria-label="Top (X axis) pixels"><span>px</span></div>
          <p class="hint">Adjust any edge or enter an exact pixel value. 0 uses automatic spacing. Move the color bar before reducing its margin.</p>
        </div>
        __DE_EVIDENCE_APPEARANCE__
        <div class="appearance-basics">
          <label id="themeControl"><span>Theme</span><select id="theme"><option value="white">White</option><option value="simple">Simple</option><option value="dark">Dark</option></select></label>
          <label id="plotBackgroundControl"><span>Plot background</span><input id="plotBackgroundColor" type="color" value="#ffffff" aria-label="Plot background color"></label>
        </div>
        <div id="selectionInfoControls">
          <label class="check"><input id="autoSelectionInfo" type="checkbox" checked> Automatically show the information panel after selecting a gene, term, or plot element</label>
        </div>
        <div class="two-col">
          <label id="barOrientationControl">Orientation<select id="barOrientation"><option value="v">Vertical</option><option value="h">Horizontal</option></select></label>
          <label id="showGridControl" class="check appearance-check"><input id="showGrid" type="checkbox"> Show gridlines</label>
        </div>
        <div id="deLfcDisplayControl" hidden>
          <label>LFC displayed<select id="deLfcDisplay"><option value="original">Original (native)</option><option value="shrunken">Shrunken (descriptive)</option></select></label>
          <p class="hint">Native p/FDR, DE status and gene sets are unchanged. Both LFC columns remain in the linked data and exports.</p>
        </div>
        <div id="foldChangeScaleControl">
          <label>Fold-change display scale
            <select id="foldChangeScale">
              <option value="log2" selected>log₂ fold change</option>
              <option value="raw">Raw fold change (ratio)</option>
              <option value="log10">log₁₀ fold change</option>
              <option value="ln">Natural log fold change (ln)</option>
            </select>
          </label>
        </div>
        <div id="violinOptions" class="special-options">
          <h3>Violin + box options</h3>
          <label class="violin-box-color-control"><span>Box, median and whisker color</span><input id="boxOverlayColor" type="color" value="#25332b" aria-label="Box plot overlay color"></label>
          <label class="check"><input id="showBoxStatistics" type="checkbox" checked> Show box-plot statistics</label>
          <div id="violinContigPicker" class="contig-picker" hidden>
            <div class="contig-picker-head"><strong>Contigs / replicons to display</strong><span><button type="button" id="violinContigAll">All</button><button type="button" id="violinContigNone">None</button></span></div>
            <div id="violinContigList" class="contig-check-list"></div>
            <p id="violinContigSummary" class="hint"></p>
          </div>
        </div>
        <div id="dataColorControls" class="data-color-controls">
          <h3>Plot data colors</h3>
          <div id="histogramComparisonColors" hidden><h4>Comparison colors</h4><div id="histogramComparisonColorList" class="data-color-grid"></div></div>
          <div class="two-col data-color-grid">
            <label id="generalDataColorControl"><span id="generalDataColorLabel">General point / bar color</span><input id="generalDataColor" type="color" value="#377497" aria-label="General plot data color"></label>
            <label id="selectedDataColorControl"><span id="selectedDataColorLabel">Selected data color</span><input id="selectedDataColor" type="color" value="#7b2cbf" aria-label="Selected point or bar highlight color"></label>
          </div>
          <div id="deSemanticColorControls" class="data-color-de">
            <div class="three-col data-color-grid data-color-status-grid">
              <label><span>Upregulated</span><input id="upDataColor" type="color" value="#ef5350" aria-label="Upregulated data color"></label>
              <label><span>Downregulated</span><input id="downDataColor" type="color" value="#43a047" aria-label="Downregulated data color"></label>
              <label><span>Not significant</span><input id="nsDataColor" type="color" value="#c9d0cc" aria-label="Not significant data color"></label>
            </div>
          </div>
          <div id="genericNetworkColorControls" class="data-color-de" hidden>
            <div class="two-col data-color-grid">
              <label><span>Network dots / nodes</span><input id="networkNodeColor" type="color" value="#377497" aria-label="Network node color"></label>
              <label><span>Connecting lines / edges</span><input id="networkEdgeColor" type="color" value="#7b8d83" aria-label="Network edge color"></label>
            </div>
          </div>
          <div id="genericLineColorControls" class="data-color-de" hidden>
            <div id="genericLineColorList" class="specialized-node-color-list"></div>
          </div>
          <label id="colorScaleControl">Gradient palette<select id="colorScale"><option>Viridis</option><option>Plasma</option><option>Cividis</option><option>Blues</option><option>Greens</option><option>RdBu</option></select></label>
        </div>
        <div class="two-col">
          <label id="aggregationControl">Aggregation<select id="aggregation"><option value="mean" selected>Mean</option><option value="sum">Sum</option><option value="median">Median</option><option value="count">Count</option><option value="none">No aggregation</option></select></label>
        </div>
        <div class="two-col">
          <label id="networkLayoutControl">Network layout<select id="networkLayout"><option value="force" selected>Force-directed</option><option value="circular">Circular</option><option value="concentric">Concentric</option><option value="grid">Grid</option></select></label>
          <label id="networkEdgesControl">Maximum network edges<input id="networkEdges" type="number" min="10" max="5000" step="10" value="500"></label>
        </div>
        <div class="two-col">
          <label id="pointSizeControl">Point size<input id="pointSize" type="number" min="2" max="30" step="1" value="7"></label>
          <label id="opacityControl">Opacity<input id="opacity" type="number" min="0.05" max="1" step="0.05" value="0.8"></label>
        </div>
        <div id="volcanoOptions" class="special-options">
          <h3>Volcano plot options</h3>
          <div class="two-col" id="volcanoCutoffs">
            <label>Absolute log₂ FC cutoff<input id="volcanoLfcCutoff" type="number" min="0" max="50" step="0.1" value="1"></label>
            <label>P-value cutoff<input id="volcanoPCutoff" type="number" min="0.000000000001" max="1" step="0.01" value="0.05"></label>
          </div>
          <div class="two-col">
            <label>Minimum point size<input id="volcanoMinSize" type="number" min="2" max="30" step="1" value="5"></label>
            <label>Maximum point size<input id="volcanoMaxSize" type="number" min="4" max="60" step="1" value="20"></label>
          </div>
          <label>Labels per direction<input id="volcanoLabelCount" type="number" min="0" max="30" step="1" value="8"></label>
          <label class="check"><input id="volcanoCounts" type="checkbox" checked> Show up/down counts and arrows</label>
          <label class="check"><input id="volcanoConnectors" type="checkbox" checked> Show most regulated genes with connector lines</label>
        </div>
        <div id="histogramOptions" class="special-options">
          <h3>Histogram options</h3>
          <label id="functionalHistogramMetricControl" hidden>Histogram data
            <select id="functionalHistogramMetric">
              <option value="go">GO terms by selected-gene count</option>
              <option value="p">P-value</option>
            </select>
          </label>
          <label id="histogramBinsControl">Number of bins<input id="histogramBins" type="number" min="5" max="200" step="1" value="40"></label>
          <div id="histogramContigPicker" class="contig-picker">
            <div class="contig-picker-head"><strong>Contigs / replicons to include</strong><span><button type="button" id="histogramContigAll">All</button><button type="button" id="histogramContigNone">None</button></span></div>
            <div id="histogramContigList" class="contig-check-list"></div>
            <p id="histogramContigSummary" class="hint"></p>
          </div>
          <div id="histogramDistributionControls" class="histogram-distribution-controls" hidden>
            <h4>Distribution statistics</h4>
            <label id="histogramStatisticsControl" class="check"><input id="showHistogramStatisticsOnPlot" type="checkbox" checked> Show statistics on plot</label>
            <label class="histogram-color-control"><span>Statistics guide color</span><input id="histogramStatisticColor" type="color" value="#7b5d8e"></label>
            <label class="check"><input id="showHistogramFit" type="checkbox" checked> Show fitted distribution</label>
            <label class="histogram-color-control"><span>Fitted curve color</span><input id="histogramFitColor" type="color" value="#3b454d"></label>
            <label>Distribution<select id="histogramFitFamily"><option value="Normal">Normal</option><option value="Laplace">Laplace</option><option value="Log-normal">Log-normal</option><option value="Automatic">Automatic best fit</option></select></label>
            <p id="histogramFitStatus" class="hint" hidden></p>
          </div>
        </div>
        <div id="circosOptions" class="special-options">
          <h3>Circos differential-expression options</h3>
          <label>Adjusted-p cutoff<input id="circosPCutoff" type="number" min="0.000000000001" max="1" step="0.01" value="0.05"></label>
          <label class="check"><input id="circosSigOnly" type="checkbox"> Hide non-significant genes</label>
          <label class="check"><input id="circosFreeCamera" type="checkbox" checked> Interactive pan / zoom Circos</label>
          <div id="circosContigPicker" class="contig-picker">
            <div class="contig-picker-head"><strong>Contigs / replicons to display</strong><span><button type="button" id="circosContigAll">All</button><button type="button" id="circosContigNone">None</button></span></div>
            <div id="circosContigList" class="contig-check-list"></div>
            <p id="circosContigSummary" class="hint"></p>
          </div>
        </div>
        <div id="genomeRegionOptions" class="special-options">
          <h3>Genome-region gene track options</h3>
          <label>Genes in initial detailed window<input id="genomeRegionGeneCount" type="number" min="15" max="200" step="5" value="55"></label>
          <label class="check"><input id="genomeRegionWheelZoom" type="checkbox" checked> Mouse wheel zooms genomic position</label>
          <label class="check"><input id="genomeRegionAutoScale" type="checkbox" checked> Auto-scale expression Y axis while moving between regions</label>
          <label class="check"><input id="genomeRegionGuideLines" type="checkbox"> Show dashed bar-to-gene guide lines</label>
          <div id="genomeRegionContigPicker" class="contig-picker">
            <div class="contig-picker-head"><strong>Contigs / replicons to display</strong><span><button type="button" id="genomeRegionContigAll">All</button><button type="button" id="genomeRegionContigNone">None</button></span></div>
            <div id="genomeRegionContigList" class="contig-check-list"></div>
            <p id="genomeRegionContigSummary" class="hint"></p>
          </div>
        </div>
        <label id="showLegendControl" class="check"><input id="showLegend" type="checkbox" checked> Show legend</label>
        <label id="legendLayoutControl">Legend layout<select id="legendLayout"><option value="auto">Default</option><option value="h">Horizontal</option><option value="v">Vertical</option></select></label>
        <label id="showLabelsControl" class="check"><input id="showLabels" type="checkbox"> Show plot labels</label>
        <label id="specializedLabelControl" class="check" hidden><input id="showSpecializedLabels" type="checkbox"><span id="specializedLabelCaption">Show data labels</span></label>
        <label id="specializedGridControl" class="check" hidden><input id="showSpecializedGrid" type="checkbox"> Show gridlines</label>
        <div id="binaryCutControls" hidden><label>Ontology<select id="binaryCutOntology" aria-label="Binary-cut ontology"></select></label><label class="check" id="binaryCutKeywordControl"><input type="checkbox" id="binaryCutKeywords" checked> Show native word clouds</label></div>
        <div id="foldComparisonColorControls" class="data-color-controls" hidden><h3>Plot data colors</h3><div class="two-col data-color-grid"><label>Concordant significant<input id="foldConcordantColor" type="color" value="#2f8f83" aria-label="Concordant significant color"></label><label>Discordant significant<input id="foldDiscordantColor" type="color" value="#d1544a" aria-label="Discordant significant color"></label><label>One contrast significant<input id="foldOneContrastColor" type="color" value="#c4962c" aria-label="One contrast significant color"></label><label>Not significant<input id="foldNotSignificantColor" type="color" value="#b8c2bc" aria-label="Not significant color"></label></div></div>
        <div id="specializedPlotColorControls" class="data-color-controls" hidden>
          <h3>Specialized plot colors</h3>
          <div class="two-col data-color-grid">
            <label id="specializedPrimaryColorControl"><span id="specializedPrimaryColorLabel">Primary data color</span><input id="specializedPrimaryColor" type="color" value="#2f8f83" aria-label="Primary specialized plot color"></label>
            <label id="specializedSecondaryColorControl"><span id="specializedSecondaryColorLabel">Secondary data color</span><input id="specializedSecondaryColor" type="color" value="#d1775b" aria-label="Secondary specialized plot color"></label>
            <label id="specializedTertiaryColorControl" hidden><span id="specializedTertiaryColorLabel">Third data color</span><input id="specializedTertiaryColor" type="color" value="#6a8cc7" aria-label="Third specialized plot color"></label>
          </div>
          <label id="specializedColorScaleControl">Gradient palette<select id="specializedColorScale"><option value="Viridis" selected>Viridis</option><option value="Plasma">Plasma</option><option value="Cividis">Cividis</option><option value="Blues">Blues</option><option value="Greens">Greens</option><option value="RdBu">Red–blue</option></select></label>
          <div id="enrichmentCircosColorControls" hidden>
            <h3>Circos component colors</h3>
            <div class="two-col data-color-grid">
              <label><span>Rich factor</span><input id="enrichmentCircosRichFactorColor" type="color" value="#6f4b8b"></label>
              <label><span>Down-regulated</span><input id="enrichmentCircosDownColor" type="color" value="#2f86d3"></label>
              <label><span>Up-regulated</span><input id="enrichmentCircosUpColor" type="color" value="#d95f52"></label>
              <label><span>Gene count</span><input id="enrichmentCircosGeneCountColor" type="color" value="#d6a33d"></label>
              <label><span>Biological Process</span><input id="enrichmentCircosBPColor" type="color" value="#f8766d"></label>
              <label><span>Molecular Function</span><input id="enrichmentCircosMFColor" type="color" value="#619cff"></label>
              <label><span>Cellular Component</span><input id="enrichmentCircosCCColor" type="color" value="#00ba38"></label>
            </div>
          </div>
          <div id="geneTermChordColorControls" hidden>
            <h3>Gene–term chord colors</h3>
            <div class="two-col data-color-grid">
              <label><span>Term sector color</span><input id="geneTermChordTermColor" type="color" value="#34483c"></label>
              <label><span>Selection highlight</span><input id="geneTermChordSelectionColor" type="color" value="#7b2cbf"></label>
            </div>
            <label>Gene / chord palette<select id="geneTermChordPalette"><option value="Plotly" selected>Plotly</option><option value="D3">D3</option><option value="Set3">Set3</option><option value="Dark24">Dark24</option><option value="Alphabet">Alphabet</option></select></label>
          </div>
        </div>
        <div id="specializedPcaColorControls" class="data-color-controls specialized-network-colors" hidden>
          <h3>Sample group colors</h3>
          <div id="specializedPcaColorList" class="specialized-node-color-list"></div>
        </div>
        <div id="specializedNetworkColorControls" class="data-color-controls specialized-network-colors" hidden>
          <h3>Network colors</h3>
          <div id="specializedNodeColorList" class="specialized-node-color-list"></div>
          <label class="specialized-edge-color"><span>Connection lines</span><input id="specializedEdgeColor" type="color" value="#52665b" aria-label="Network connection line color"></label>
          <p class="hint">Each node group and every connection line can be recolored independently. The legend updates with the node colors.</p>
        </div>
        <div class="button-row">
          <button type="button" id="resetAppearance">Reset appearance to defaults</button>
        </div>
        <div class="button-row typography-launch">
          <button type="button" id="openTypography">Typography…</button>
          <span id="typographySummary" class="setting-summary">Segoe UI · 13 px · theme color · Regular</span>
        </div>
        </div>
      </details>
    </aside>
    <div id="sidebarSplitter" class="pane-splitter sidebar-splitter" title="Drag to resize controls" aria-label="Resize controls panel"></div>

    <main class="main-panel">
      <div class="preview-head" id="genericPreviewHead">
        <div class="preview-copy">
          <div id="plotGuide" class="plot-guide">Choose a plot type to see what it reveals about your RNA-seq results.</div>
          <div class="plot-toolbar-row">
            <span id="plotMessage" class="visually-hidden" aria-live="polite">Preparing visualization.</span>
            <div class="plot-toolbar" aria-label="Plot controls">
              <label class="toolbar-drag-control" for="dragMode"><span>Mouse drag</span><select id="dragMode"><option value="pan" selected>Pan / move plot</option><option value="zoom">Box zoom</option><option value="select">Box select</option><option value="lasso">Lasso select</option></select></label>
              <button type="button" id="toolbarZoomIn" title="Zoom in">＋</button>
              <button type="button" id="toolbarZoomOut" title="Zoom out">−</button>
              <button type="button" id="resetView" title="Reset plot view">Reset</button>
              <button type="button" id="toolbarDownload" title="Open publication-quality export options">Export</button>
              <button type="button" id="viewPlotCode" title="View plotting code">Code</button>
            </div>
          </div>
          <p id="dataSummary" class="table-load-status" aria-live="polite">Loading data…</p>
        </div>
      </div>
      <div id="plot" class="plot" aria-label="Interactive plot preview"></div>
      <div id="plotEmptyState" class="plot-empty-state">
        <strong>No plot is shown yet.</strong>
        <span>Click 1. Analysis / visualization and choose the plot or analysis you want to inspect.</span>
      </div>
      <div id="specializedPlotStack" class="specialized-plot-stack" aria-label="Selected specialized GO analyses" hidden></div>
      <div id="plotSheetSplitter" class="pane-splitter plot-sheet-splitter" title="Drag to resize plot and spreadsheet" aria-label="Resize plot and spreadsheet"></div>

      <section class="linked-sheet" aria-labelledby="linkedSheetTitle">
        <div class="sheet-head">
          <div>
            <h2 id="linkedSheetTitle">Linked Excel spreadsheet</h2>
            <p id="sheetSource">The selected result table is shown below.</p>
            <button type="button" id="sheetBackToResults" hidden>Back to result table</button>
          </div>
        </div>
        <div class="sheet-controls">
          <label>Search all columns<input id="sheetSearch" type="search" placeholder="Gene, term, module, value…"></label>
          <label>Rows per page<select id="sheetPageSize"><option value="50">50</option><option value="100" selected>100</option><option value="250">250</option><option value="500">500</option><option value="custom">Custom…</option><option value="all">All genes (1,000 per page)</option></select></label>
          <label id="sheetCustomPageSizeLabel" hidden>Custom rows<input id="sheetCustomPageSize" type="number" min="1" max="100000" step="1" value="1000"></label>
        </div>
        <p class="hint sheet-hint" title="Click any spreadsheet row to highlight its corresponding graph element. Click a graph point, bar, term, or network node to reveal its source row. Rows per page accepts presets, a Custom value, or All genes. Drag headers to rearrange columns; click a header to cycle ascending, descending, and original order.">Click a row or plot element to link them. Hover cells for full values; drag headers to reorder and click headers to sort.</p>
        <div class="linked-table-wrap" id="linkedTableWrap"><table id="linkedTable"></table></div>
        <div class="sheet-footer">
          <span id="sheetPageSummary">No rows loaded</span>
          <div class="sheet-navigation">
            <div class="sheet-jump">
              <div class="jump-card">
                <span class="jump-title">Jump to row</span>
                <div class="jump-input-row"><input id="sheetJumpRow" type="number" min="1" step="1" placeholder="Row"><button type="button" id="sheetJumpRowGo">Go</button></div>
              </div>
              <div class="jump-card">
                <span class="jump-title">Jump to page</span>
                <div class="jump-input-row"><input id="sheetJumpPage" type="number" min="1" step="1" placeholder="Page"><button type="button" id="sheetJumpPageGo">Go</button></div>
              </div>
            </div>
            <div class="sheet-page-actions">
              <button type="button" id="sheetExportExcel" title="Export all currently filtered linked rows as an Excel-compatible workbook">Export Excel</button>
              <div class="button-row sheet-pages">
                <button type="button" id="sheetPrevious">Previous</button>
                <button type="button" id="sheetNext">Next</button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section class="export-panel export-hidden" id="publicationExportPanel">
        <div class="export-title">
          <div>
            <h2>Publication-quality export</h2>
            <p>SVG and PDF are vector formats for unlimited enlargement. Raster formats are exported at the highest selected resolution; maximum mode uses the largest safe pixel dimensions.</p>
          </div>
          <div class="export-dialog-actions"><span id="pixelEstimate" class="status-pill">Calculating size…</span><button type="button" id="closePublicationExport" title="Close export options">×</button></div>
        </div>
        <div class="export-grid">
          <label>Format
            <select id="exportFormat">
              <option value="svg">SVG · vector / unlimited zoom</option>
              <option value="pdf">PDF · publication page</option>
              <option value="tiff" selected>TIFF · lossless</option>
              <option value="png">PNG · lossless</option>
              <option value="jpeg">JPEG · quality 100</option>
              <option value="webp">WebP · quality 100</option>
              <option value="html">Interactive HTML</option>
            </select>
          </label>
          <label>Paper size
            <select id="paperSize">
              <option>A0</option><option>A1</option><option>A2</option><option>A3</option><option selected>A4</option><option>A5</option>
              <option>Letter</option><option>Legal</option><option>Square</option><option>Custom</option>
            </select>
          </label>
          <label>Orientation
            <select id="paperOrientation"><option value="landscape" selected>Landscape</option><option value="portrait">Portrait</option></select>
          </label>
          <label>Resolution
            <select id="dpiMode">
              <option value="maximum" selected>Maximum safe resolution</option>
              <option value="2400">2400 DPI</option><option value="1200">1200 DPI</option><option value="600">600 DPI</option><option value="300">300 DPI</option><option value="150">150 DPI</option><option value="custom">Custom DPI</option>
            </select>
          </label>
          <label>Custom DPI<input id="customDpi" type="number" min="72" max="2400" step="1" value="1200" disabled></label>
          <label>Width (mm)<input id="widthMm" type="number" min="20" max="2000" step="1" value="297" disabled></label>
          <label>Height (mm)<input id="heightMm" type="number" min="20" max="2000" step="1" value="210" disabled></label>
          <label>File name<input id="exportName" type="text" value="Publication plot"></label>
        </div>
        <div class="button-row export-actions">
          <button type="button" id="exportButton" class="primary">Export current plot</button>
          <button type="button" id="stopServer">Close visualization studio server</button>
        </div>
        <div id="exportStatus" class="message" aria-live="polite"></div>
      </section>
    </main>
  </div>

  <dialog id="plotCodeDialog" class="code-dialog">
    <div class="dialog-head"><h2>Plot and analysis code</h2><button type="button" id="closePlotCode">Close</button></div>
    <p class="dialog-copy" id="plotCodeIntro">For scientific transparency, the first view shows the actual Plotly.js logic used by this interactive report. A reproducible Python equivalent is also provided. The statistical-analysis tab shows the R source used to generate the DE/GO/Network result tables.</p>
    <div class="code-toolbar">
      <label>Code view<select id="plotCodeMode"><option value="actual" selected>Actual Plotly.js code</option><option value="python">Reproducible Python equivalent</option><option value="analysis">Statistical analysis R source</option></select></label>
      <button type="button" id="copyPlotCode">Copy code</button>
    </div>
    <pre id="plotCodeText" class="code-view"></pre>
    <div id="plotCodeStatus" class="message"></div>
  </dialog>

  <dialog id="dataDialog">
    <div class="dialog-head"><h2>Data sample</h2><button type="button" id="closeData">Close</button></div>
    <div class="table-wrap"><table id="dataTable"></table></div>
  </dialog>

  <dialog id="typographyDialog" class="typography-dialog">
    <div class="dialog-head"><h2>Graph typography</h2><button type="button" id="closeTypography">Close</button></div>
    <p class="dialog-copy">Choose the font used for graph titles, axes, tick labels, legends, annotations, and data labels.</p>
    <div class="typography-grid">
      <label>Font
        <select id="fontFamily">
          <option>Arial</option>
          <option>Times New Roman</option>
          <option>Calibri</option>
          <option selected>Segoe UI</option>
          <option>Helvetica</option>
          <option>Georgia</option>
          <option>Verdana</option>
          <option>Tahoma</option>
          <option>Courier New</option>
          <option>Garamond</option>
        </select>
      </label>
      <label>Text size (px)<input id="fontSize" type="number" min="6" max="72" step="1" value="13"></label>
    </div>
    <label>Text color</label>
    <div class="color-row">
      <input id="fontColor" type="color" value="#1e2a22" aria-label="Graph text color" title="Choose any graph text color">
      <input id="fontColorHex" type="text" value="#1e2a22" maxlength="7" aria-label="Graph text color hexadecimal value" placeholder="#1e2a22">
    </div>
    <label class="check"><input id="useThemeFontColor" type="checkbox" checked> Automatically use a readable color for the selected graph theme</label>
    <p class="hint">You can choose any text color above. Picking or typing a color automatically turns off the theme-controlled text color.</p>
    <fieldset class="style-options">
      <legend>Text style</legend>
      <label class="check"><input id="fontBold" type="checkbox"> Bold</label>
      <label class="check"><input id="fontItalic" type="checkbox"> Italic</label>
      <label class="check"><input id="fontUnderline" type="checkbox"> Underline</label>
    </fieldset>
    <div class="typography-sample-wrap">
      <span>Preview</span>
      <div id="typographySample">Gene expression · log₂ fold change</div>
    </div>
    <div id="typographyMessage" class="message" aria-live="polite"></div>
    <div class="button-row dialog-actions">
      <button type="button" id="resetTypography">Reset defaults</button>
      <button type="button" id="cancelTypography">Cancel</button>
      <button type="button" id="applyTypography" class="primary">Apply to graph</button>
    </div>
  </dialog>
</div>

<style>
  :root { color-scheme: light; --green:#417a4b; --green-dark:#2a5534; --green-soft:#e6f2e8; --border:#ccd9cf; --ink:#1e2a22; --muted:#58655d; --bg:#f5f8f6; --surface:#fff; --blue:#377497; }
  * { box-sizing:border-box; }
  html, body { width:100%; height:100%; overflow:hidden; }
  body { margin:0; font-family:"Segoe UI",Arial,sans-serif; color:var(--ink); background:var(--bg); }
  #studio-app { width:100%; height:100vh; min-height:0; display:flex; flex-direction:column; overflow:hidden; }
  .topbar { display:flex; justify-content:space-between; gap:14px; align-items:center; padding:5px 14px; min-height:34px; background:var(--surface); border-bottom:1px solid var(--border); }
  .compact-topbar { position:sticky; top:0; z-index:10; }
  .topbar-hint { color:var(--muted); font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  h1 { display:none; }
  h2 { margin:0 0 10px; font-size:17px; color:var(--green-dark); }
  h3 { margin:0 0 7px; font-size:14px; color:var(--green-dark); }
  p { margin:0; line-height:1.45; }
  .status-pill { display:inline-flex; align-items:center; border:1px solid var(--border); background:var(--green-soft); color:var(--green-dark); border-radius:999px; padding:7px 11px; font-size:13px; white-space:nowrap; }
  .companion-analyses{margin:8px 12px 0;padding:10px 12px;border:1px solid #d5e1d8;border-radius:10px;background:#fbfdfb;font:13px/1.35 "Segoe UI",Arial,sans-serif}

  .sidebar .companion-analyses{margin:0 0 12px;padding:9px 9px;background:#f8fbf8}.sidebar .companion-note{display:block;margin:4px 0 0}.sidebar .companion-links{gap:6px}.sidebar .companion-links a{padding:6px 8px;font-size:12px}
  #sheetBackToResults{align-self:flex-start;margin-top:3px;border:1px solid #b9cdbf;border-radius:7px;background:#fff;color:#245a39;padding:5px 8px;cursor:pointer}
  .companion-analyses strong{color:#2a5534}.companion-links{display:flex;flex-wrap:wrap;gap:7px;margin-top:7px}.companion-links a{display:inline-block;padding:6px 9px;border:1px solid #b9cdbf;border-radius:8px;background:white;color:#245a39;text-decoration:none}.companion-links a:hover{background:#eef7f0}.companion-note{color:#5a6a5e;margin-left:8px}
  .workspace { --sidebar-width:330px; flex:1 1 auto; min-height:0; display:grid; grid-template-columns:minmax(260px,var(--sidebar-width)) 8px minmax(0,1fr); grid-template-rows:minmax(0,1fr); gap:6px; padding:10px 12px 12px; overflow:hidden; }
  /* Use normal block flow for the collapsible controls. A flex column can shrink
     opened <details> elements to fit the sticky viewport, which makes the next
     section visually slide over the previous one and clips the last input row. */
  .sidebar { display:block; align-self:stretch; position:static; top:auto; height:100%; max-height:none; min-height:0; overflow-y:auto; overflow-x:hidden; padding-bottom:8px; scrollbar-gutter:stable; }
  #studio-app[data-module="enrichment"] > .topbar,
  #studio-app[data-module="combined"] > .topbar,
  #studio-app[data-module="de"] > .topbar { display:none; }
  #studio-app[data-module="enrichment"] > .workspace,
  #studio-app[data-module="network"] > .workspace,
  #studio-app[data-module="combined"] > .workspace,
  #studio-app[data-module="de"] > .workspace { padding-top:4px; }
  #studio-app[data-module="enrichment"] .sidebar,
  #studio-app[data-module="combined"] .sidebar,
  #studio-app[data-module="de"] .sidebar { top:auto; max-height:none; }
  section, .control-section { background:var(--surface); border:1px solid var(--border); border-radius:10px; padding:12px; }
  .control-section { padding:0; overflow:hidden; margin:0 0 8px; height:auto; min-height:0; }
  .control-section:last-child { margin-bottom:0; }
  .control-section[open] { overflow:visible; }
  .control-section summary { list-style:none; cursor:pointer; padding:10px 12px; font-size:15px; font-weight:700; color:var(--green-dark); background:#fbfdfb; user-select:none; }
  .control-section summary::-webkit-details-marker { display:none; }
  .control-section summary::after { content:'▾'; float:right; color:var(--green); font-size:13px; margin-top:2px; }
  .control-section:not([open]) summary::after { content:'▸'; }
  .control-section-body { padding:0 12px 12px; border-top:1px solid #edf2ee; }
  #keggSidebarSection[hidden] { display:none!important; }
  .kegg-sidebar-body { max-height:none; overflow-y:visible; overflow-x:hidden; }
  .kegg-sidebar-body .button-row { flex-wrap:wrap; align-items:center; }
  .kegg-sidebar-body .hint { overflow-wrap:anywhere; }
  .kegg-sidebar-body .kegg-status { margin:0 0 10px; padding:8px 9px; border:1px solid var(--border); border-radius:7px; background:#f7faf8; color:var(--ink); line-height:1.35; white-space:pre-line; }
  .kegg-color-row { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  .kegg-color-row label { min-width:0; font-size:12px; }
  .kegg-color-row input[type=color] { display:block; width:100%; margin-top:5px; }
  .kegg-sidebar-legend { display:grid; gap:3px; margin:8px 0 4px; padding:7px 8px; border:1px solid var(--border); border-radius:7px; background:#f7faf8; color:#405449; font-size:10.5px; line-height:1.28; }
  .kegg-sidebar-scale { display:flex; align-items:center; gap:5px; white-space:nowrap; }
  #keggSidebarGradient { flex:1 1 auto; min-width:48px; height:12px; border:1px solid #99a89f; }
  .kegg-hatched-dot { display:inline-block; width:11px; height:11px; margin-right:5px; border:1px solid #33483d; border-radius:50%; background:repeating-linear-gradient(45deg,#ddd,#ddd 2px,#fafafa 2px,#fafafa 4px); vertical-align:-2px; }
  .enrichment-term-body { display:grid; gap:7px; }
  .enrichment-term-modes { display:flex; gap:15px; flex-wrap:wrap; }
  .enrichment-term-modes label { margin:0; }
  .enrichment-term-filters { gap:8px; }
  .enrichment-term-filters label { margin:0; min-width:0; }
  .enrichment-term-list { max-height:310px; overflow:auto; border:1px solid var(--border); border-radius:8px; background:#fbfdfb; }
  .enrichment-term-item { display:grid; grid-template-columns:18px minmax(0,1fr); gap:7px; align-items:start; margin:0; padding:7px 8px; border-bottom:1px solid #e3ebe5; font-size:11.5px; font-weight:500; line-height:1.25; }
  .enrichment-term-item:last-child { border-bottom:0; }
  .enrichment-term-item input { width:auto; margin:2px 0 0; }
  .enrichment-term-item strong,.enrichment-term-item span { display:block; overflow-wrap:anywhere; }
  .enrichment-term-item small { display:block; margin-top:2px; color:var(--muted); }
  .enrichment-term-pages { display:flex; justify-content:space-between; align-items:center; gap:6px; font-size:11px; }
  .enrichment-term-pages button { padding:4px 7px; }
  #enrichmentTermStatus.enrichment-term-error { color:#9b2c2c; font-weight:700; }
  label { display:block; font-size:13px; font-weight:600; margin:8px 0 4px; }
  input, select, button { font:inherit; }
  input[type=text], input[type=number], input[type=search], select { width:100%; border:1px solid #aebbb1; border-radius:6px; padding:8px 9px; background:#fff; color:var(--ink); }
  input[type=color] { width:54px; min-height:38px; border:1px solid #aebbb1; border-radius:6px; padding:3px; background:#fff; cursor:pointer; }
  button { border:1px solid var(--border); border-radius:6px; padding:8px 11px; background:#fff; color:var(--ink); cursor:pointer; }
  button:hover { border-color:var(--green); }
  button.primary { background:var(--green); color:#fff; border-color:var(--green); font-weight:600; }
  button:disabled { opacity:.55; cursor:not-allowed; }
  .row.compact { display:grid; grid-template-columns:1fr 120px; gap:10px; align-items:end; }
  .variable-list { max-height:240px; overflow:auto; border:1px solid var(--border); border-radius:7px; padding:7px; margin-top:8px; background:#fbfdfb; }
  .variable { display:flex; justify-content:space-between; gap:8px; align-items:center; padding:7px 8px; margin:4px 0; border:1px solid transparent; border-radius:6px; background:#fff; cursor:grab; }
  .variable:hover, .variable.selected { border-color:var(--green); background:var(--green-soft); }
  .variable small { color:var(--muted); }
  .hint { margin-top:8px; color:var(--muted); font-size:12px; }
  .roles { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .role { min-height:58px; text-align:left; background:#fbfdfb; border:1px dashed #93a798; }
  .role span { display:block; color:var(--green-dark); font-size:12px; font-weight:700; text-transform:uppercase; }
  .role strong { display:block; margin-top:4px; font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .role.assigned { border-style:solid; background:var(--green-soft); }
  .two-col { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:12px; }
  .two-col > label:not(.check), .three-col > label:not(.check), .axis-title-grid > label { display:flex; flex-direction:column; justify-content:flex-end; min-width:0; }
  .two-col > label > :is(input,select), .three-col > label > :is(input,select), .axis-title-grid > label > input { flex:0 0 auto; }
  :is(.two-col,.three-col,.axis-title-grid) > label > :is(input[type=text],input[type=number],input[type=search],select) { height:37px; box-sizing:border-box; }
  #functionalPrimaryControls > #histogramOptions { grid-column:1 / -1; margin:0; padding:10px; }
  .three-col { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; }
  .axis-title-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
  .axis-title-grid.has-z-axis { grid-template-columns:repeat(3,minmax(0,1fr)); }
  .appearance-basics { display:grid; grid-template-columns:1fr; gap:7px; margin-top:8px; }
  .appearance-basics > label { display:grid; grid-template-columns:126px minmax(0,1fr); gap:10px; align-items:center; margin:0; }
  .appearance-basics > label > span { white-space:nowrap; }
  .appearance-basics select { min-width:0; }
  .appearance-basics input[type="color"] { justify-self:start; }
  .data-color-controls { margin-top:12px; padding:10px 11px; border:1px solid var(--border); border-radius:8px; background:#fbfdfb; }
  .data-color-controls h3 { margin-bottom:8px; }
  .data-color-controls input[type="color"] { width:72px; max-width:100%; min-height:38px; padding:3px; cursor:pointer; }
  .histogram-color-control { display:inline-flex; align-items:center; gap:6px; width:max-content; max-width:100%; }
  .histogram-color-control input[type="color"] { flex:0 0 auto; width:54px; margin:0; }
  .data-color-grid { grid-template-columns:repeat(auto-fit,minmax(138px,1fr)); align-items:start; }
  .data-color-status-grid { grid-template-columns:repeat(auto-fit,minmax(104px,1fr)); }
  .data-color-controls .data-color-grid > label { display:flex; flex-direction:column; align-items:flex-start; gap:6px; min-width:0; line-height:1.25; overflow-wrap:anywhere; }
  .data-color-controls .data-color-grid > label > span { display:block; min-width:0; }
  .axis-spacing-controls { margin-top:10px; padding:10px 11px; border:1px solid var(--border); border-radius:8px; background:#fbfdfb; }
  .margin-input-row { display:grid; grid-template-columns:minmax(60px,1fr) 76px 18px; gap:6px; align-items:center; }
  .margin-input-row input[type=number] { padding:5px; }
  .axis-spacing-controls h3 { margin-bottom:4px; }
  .axis-spacing-controls label { position:relative; }
  .axis-spacing-controls input[type="range"] { width:100%; margin-top:5px; accent-color:var(--green); }
  #plotBackgroundColor { min-height:38px; padding:3px; cursor:pointer; }
  .data-color-de { margin-top:10px; padding-top:9px; border-top:1px solid #e0e8e2; }
  .specialized-network-colors { display:grid; gap:9px; }
  .specialized-node-color-list { display:grid; grid-template-columns:repeat(auto-fit,minmax(138px,1fr)); gap:9px; }
  .specialized-node-color-list label, .specialized-edge-color { display:flex; flex-direction:column; align-items:flex-start; gap:5px; min-width:0; line-height:1.25; }
  .specialized-node-color-list span, .specialized-edge-color span { overflow-wrap:anywhere; }
  .specialized-network-colors input[type="color"] { width:72px; min-height:38px; padding:3px; cursor:pointer; }
  .check { display:flex; gap:8px; align-items:center; font-weight:500; }
  .check input { width:auto; }
  .appearance-check { margin-top:26px; align-self:start; }
  .button-row { display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }
  .typography-launch { align-items:center; }
  .setting-summary { color:var(--muted); font-size:12px; line-height:1.35; }
  .special-options { display:none; margin-top:12px; padding:11px; border:1px solid var(--border); border-radius:8px; background:#f8faf8; }
  .violin-box-color-control { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
  .violin-box-color-control input[type="color"] { flex:0 0 auto; }
  .module-rename-controls { margin-top:12px; padding:10px; border:1px solid var(--border); border-radius:8px; background:#f8faf8; }
  .module-rename-list { display:grid; gap:7px; max-height:220px; overflow:auto; margin-top:8px; }
  .module-rename-row { display:grid; grid-template-columns:minmax(90px,.8fr) minmax(130px,1.2fr); gap:8px; align-items:center; }
  .module-rename-row span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; font-weight:700; }
  .module-rename-row input { margin:0; padding:6px 8px; }

  /* Publication export is a toolbar-open dialog, not permanent layout content. */
  .export-panel.export-hidden { display:none !important; }
  .export-panel.export-modal-open { position:fixed; z-index:9999; left:50%; top:50%; transform:translate(-50%,-50%); width:min(980px,92vw); max-height:90vh; overflow:auto; background:#fff; box-shadow:0 20px 60px rgba(0,0,0,.25); border:1px solid var(--border); border-radius:14px; padding:18px; } .export-dialog-actions { display:flex; align-items:center; gap:10px; position:absolute; top:14px; right:14px; } .export-dialog-actions button { font-size:22px; line-height:1; padding:2px 9px; border-radius:8px; } .export-panel h2 { margin-right:80px; }
  .main-panel { --plot-width:760px; --panel-height:100%; min-width:0; display:grid; grid-template-columns:minmax(620px,var(--plot-width)) 8px minmax(340px,1fr); grid-template-rows:auto minmax(0,1fr); gap:8px 6px; height:var(--panel-height); min-height:0; align-items:stretch; overflow:auto hidden; padding-bottom:0; }
  .preview-head, .export-title { display:flex; justify-content:space-between; gap:16px; align-items:center; margin-bottom:0; }
  .preview-head { grid-column:1; grid-row:1; min-width:0; }
  .preview-copy { min-width:0; width:100%; }
  .plot-toolbar-row { display:flex; justify-content:flex-end; align-items:center; margin-top:8px; }
  .plot-toolbar { display:flex; align-items:center; gap:5px; flex-wrap:nowrap; }
  .plot-toolbar button { padding:5px 8px; min-width:34px; font-size:12px; line-height:1.15; white-space:nowrap; }
  .toolbar-drag-control { display:flex; flex-direction:row; align-items:center; gap:7px; margin:0; font-size:12px; font-weight:700; white-space:nowrap; }
  .toolbar-drag-control select { width:154px; min-width:154px; margin:0; padding:5px 24px 5px 8px; font-size:12px; line-height:1.15; }
  .plot-guide { margin:0; color:var(--muted); font-size:12px; line-height:1.30; }
  .plot-guide p { display:grid; grid-template-columns:104px minmax(0,1fr); gap:5px; align-items:start; margin:0 0 2px; }
  .plot-guide p:last-child { margin-bottom:0; }
  .plot-guide strong { color:var(--green-dark); font-size:13px; font-weight:700; }
  .plot-guide p > strong, .plot-guide p > span { display:block; min-width:0; }
  .visually-hidden { display:none !important; }
  [hidden] { display:none !important; }
  .message { color:var(--muted); min-height:22px; padding:4px 0; }
  .message:empty { display:none; }
  .plot { grid-column:1; grid-row:2; width:100%; height:100%; min-height:0; background:#fff; border:1px solid var(--border); border-radius:10px; overflow:hidden; position:relative; }
  #plot.bra-fit-heatmap-labels .yaxislayer-above .ytick text { font-size:var(--bra-heatmap-y-size)!important; }
  #plot.bra-fit-heatmap-labels .xaxislayer-above .xtick text { font-size:var(--bra-heatmap-x-size)!important; }
  #plot.bra-fit-heatmap-labels .colorbar text { font-size:min(var(--bra-plot-font-size,13px),13px)!important; }
  #plot.bra-fit-category-labels .xaxislayer-above .xtick text, #plot.bra-fit-category-labels .yaxislayer-above .ytick text { font-size:var(--bra-fit-category-font-size)!important; }
  #plot .bra-selection-info-annotation text { font-size:12px !important; }
  #plot .bra-selection-info-annotation { cursor:move; }
  #plot .bra-selection-info-annotation.bra-selection-info-dragging { cursor:grabbing; }
  .plot-empty-state { grid-column:1; grid-row:2; width:100%; height:100%; min-height:260px; display:flex; flex-direction:column; justify-content:center; align-items:center; gap:8px; padding:30px; text-align:center; color:var(--muted); background:#fff; border:1px dashed #9db1a2; border-radius:10px; }
  .plot-empty-state strong { color:var(--green-dark); font-size:18px; }
  #de-evidence { margin-top:10px; overflow-wrap:anywhere; }
  #de-evidence-note:empty { display:none; }
  #de-evidence-controls .special-options:not([hidden]), #de-evidence-qc-controls:not([hidden]) { display:grid; gap:9px; }
  #de-evidence-colors label { display:grid; justify-items:start; gap:5px; }
  #de-evidence-colors input[type="color"] { width:80px; height:42px; padding:4px; }
  #de-evidence-colors:not([hidden]), #de-evidence-color-controls:not([hidden]) { display:grid; gap:9px; }
  #de-evidence-controls [hidden], #appearanceSection[data-de-evidence] :is(#circosOptions,#histogramOptions,#violinOptions,#genomeRegionOptions) { display:none!important; }
  #linkedTable tbody tr.de-downstream-row { background:#e8f2ff; }
  #linkedTable tbody tr.de-downstream-row.selected-row { background:#d5e7d9; }
  #appearanceSection[data-de-evidence] .control-section-body > :not(#plotTitleControls,#axisTitleInputs,#axisTitleToggle,#axisSpacingControls,.appearance-basics,.two-col:has(>#showGridControl),#showLegendControl,#de-evidence-controls,#de-evidence-colors,#de-evidence-qc-controls,#volcanoOptions,#dataColorControls,.button-row) { display:none; }
  #appearanceSection[data-de-evidence]:not([data-threshold-volcano]) :is(#volcanoOptions,#dataColorControls) { display:none!important; }
  #appearanceSection[data-threshold-volcano] :is(#volcanoCutoffs,#generalDataColorControl) { display:none!important; }
  #de-evidence-region-comparisons:not([hidden]) { display:grid; gap:9px; }
  #appearanceSection[data-de-evidence] :is(#barOrientationControl,#zTitleControl,#y2TitleControl) { display:none; }
  .specialized-plot-stack { grid-column:1; grid-row:2; width:100%; height:100%; min-height:0; display:grid; gap:8px; overflow:hidden; background:transparent; }
  .specialized-frame-card { min-width:0; min-height:0; display:flex; flex-direction:column; border:1px solid var(--border); border-radius:10px; overflow:hidden; background:#fff; }
  .specialized-plot-stack:has(.bra-gsea-frame) { overflow:auto; }
  .specialized-plot-frame[data-ma-pending] { opacity:0; pointer-events:none; }
  .specialized-frame-card.bra-gsea-frame { min-height:760px; }
  .specialized-frame-card.bra-gsea-unavailable { min-height:280px; max-height:340px; align-self:start; }
  .specialized-frame-title { flex:0 0 auto; padding:7px 11px; border-bottom:1px solid var(--border); background:#f5f8f5; color:var(--green-dark); font-size:12px; font-weight:700; }
  .kegg-frame-actions { flex:0 0 auto; padding:5px 11px; border-bottom:1px solid var(--border); background:#fbfdfb; }
  .kegg-frame-actions button { padding:4px 9px; font-size:12px; }
  .specialized-plot-frame { flex:1 1 auto; width:100%; min-height:0; border:0; background:#fff; }
  #analysisSelect { display:block; width:100%; }
  .analysis-check-list { display:grid; gap:6px; max-height:310px; overflow:auto; margin:4px 0 9px; padding:7px; border:1px solid var(--border); border-radius:9px; background:#fbfdfb; }
  .analysis-check-item { display:grid; grid-template-columns:18px minmax(0,1fr); gap:8px; align-items:start; padding:7px 8px; margin:0; border-radius:7px; font-weight:600; line-height:1.3; cursor:pointer; }
  .analysis-check-item:hover { background:#eaf4ec; }
  .analysis-check-item input { width:auto; margin-top:2px; }
  .compact-analysis-check-list { max-height:230px; }
  .compact-analysis-check-list .analysis-check-item { font-size:12px; font-weight:500; }
  .semantic-method-control { margin:0 0 10px; padding:9px 10px; border:1px solid var(--border); border-radius:8px; background:#fbfdfb; }
  .semantic-method-control[hidden], .semantic-help-panel[hidden] { display:none!important; }
  .semantic-method-row { display:grid; grid-template-columns:minmax(0,1fr) 30px; gap:7px; align-items:end; }
  .semantic-method-row label { margin:0; }
  .semantic-help-button { width:30px; height:30px; min-width:30px; padding:0; border-radius:50%; font-weight:700; line-height:1; }
  .semantic-help-panel { margin-top:8px; padding:7px 9px; border:1px solid #d5dfd8; border-radius:6px; background:#fff; font-size:11px; line-height:1.35; color:var(--muted); }
  .semantic-help-panel p { margin:0 0 6px; }
  .semantic-help-panel p:last-child { margin-bottom:0; }
  #genericDataControls[hidden], #genericPlotSection[hidden], #genericPreviewHead[hidden], #plot[hidden], #plotEmptyState[hidden], #specializedPlotStack[hidden] { display:none!important; }
  #plot > .plot-container { transform-origin:50% 50%; will-change:transform; }
  #plot g.colorbar { cursor:grab; }
  #plot.bra-colorbar-dragging g.colorbar { cursor:grabbing; }
  #plot.circos-free-camera { cursor:grab; touch-action:none; }
  #plot.circos-free-camera.circos-camera-dragging { cursor:grabbing; }
  #sheetCustomPageSizeLabel { min-width:118px; }
  #sheetCustomPageSizeLabel input { width:112px; }
  .main-panel.plot-large, .main-panel.plot-circos, .main-panel.plot-volcano, .main-panel.plot-genome { min-width:0; grid-template-columns:minmax(620px,var(--plot-width)) 8px minmax(340px,1fr); grid-template-rows:auto minmax(0,1fr); height:var(--panel-height); min-height:0; align-items:stretch; overflow-x:auto; }
  .main-panel .plot, .main-panel.plot-large .plot, .main-panel.plot-circos .plot, .main-panel.plot-volcano .plot, .main-panel.plot-genome .plot { width:100%; height:100%; min-height:0; }
  .roles { margin-top:2px; }
  .pane-splitter { position:relative; min-width:8px; cursor:col-resize; user-select:none; touch-action:none; border-radius:999px; }
  .pane-splitter::after { content:''; position:absolute; top:7%; bottom:7%; left:3px; width:2px; border-radius:999px; background:#c1cec4; transition:background .15s; }
  .pane-splitter:hover::after, .pane-splitter.dragging::after { background:var(--green); }
  .sidebar-splitter { grid-column:2; grid-row:1; align-self:stretch; }
  .plot-sheet-splitter { display:block; grid-column:2; grid-row:1 / 3; align-self:stretch; }
  .linked-sheet { grid-column:3; grid-row:1 / 3; margin-top:0; padding:13px 10px 7px; display:flex; flex-direction:column; min-height:0; height:100%; max-height:100%; overflow:hidden; align-self:start; position:sticky; top:0; }
  .sheet-head, .sheet-footer { display:flex; justify-content:space-between; gap:14px; align-items:center; }
  .sheet-head { flex:0 0 auto; min-height:0; overflow:visible; align-items:flex-start; }
  .sheet-head > div { display:flex; flex-direction:column; gap:1px; min-width:0; width:100%; }
  .sheet-head h2 { margin:0; line-height:1.3; }
  .sheet-head p { margin:0; color:var(--muted); font-size:12px; line-height:1.25; }
  #sheetSource { display:none; }
  .sheet-controls { flex:0 0 auto; display:grid; grid-template-columns:minmax(190px,1fr) minmax(135px,175px); column-gap:18px; align-items:end; margin-top:3px; }
  .sheet-controls label { margin:3px 0 2px; }
  .sheet-controls label:nth-child(2) { justify-self:end; width:175px; }
  .linked-sheet > .hint { margin:1px 0 2px; line-height:1.25; }
  .sheet-hint { white-space:normal; }
  .linked-table-wrap { flex:1 1 auto; height:auto; min-height:150px; max-height:none; overflow:auto; border:1px solid var(--border); border-radius:8px; margin-top:2px; background:#fff; }
  #linkedTable { min-width:100%; width:max-content; }
  #linkedTable tbody tr { cursor:pointer; }
  #linkedTable tbody tr:nth-child(even) { background:#f7faf8; }
  #linkedTable tbody tr:hover { background:#eaf4ec; }
  #linkedTable tbody tr.selected-row { background:#bfe2c6; box-shadow:inset 5px 0 #2f7d43, inset 0 0 0 2px #7b2cbf; }
  .contrast-controls { display:grid; gap:8px; margin-bottom:12px; padding:10px; border:1px solid var(--border); border-radius:9px; background:#f8fbf8; }
  .contrast-controls[hidden] { display:none !important; }
  .preview-actions { justify-content:flex-end; margin-left:auto; }
  .code-dialog { width:min(1120px,92vw); height:min(760px,88vh); }
  .code-toolbar { display:flex; gap:12px; align-items:end; margin:8px 0 12px; }
  .code-toolbar label { flex:1; }
  .code-view { height:calc(100% - 160px); min-height:420px; overflow:auto; white-space:pre; background:#17201a; color:#eaf4ec; border-radius:9px; padding:14px; font:12.5px/1.5 Consolas,"Courier New",monospace; tab-size:2; }
  #linkedTable tbody tr.related-row { background:#e8f2ff; }
  #linkedTable th { cursor:pointer; user-select:none; z-index:2; }
  #linkedTable th[draggable="true"] { cursor:grab; }
  #linkedTable th.dragging { opacity:.45; background:#dfece2; }
  #linkedTable th.drag-over { box-shadow:inset 3px 0 var(--green); }
  #linkedTable th.sorted { background:#cfe8d4; }
  #linkedTable thead th:nth-child(3) { text-align:left; }
  #linkedTable td.identity-cell { color:var(--green-dark); font-weight:700; }
  .sheet-footer { flex:0 0 auto; margin-top:7px; color:var(--muted); font-size:12px; align-items:flex-end; flex-wrap:wrap; }
  .sheet-navigation { display:flex; align-items:flex-end; justify-content:flex-end; gap:7px; flex-wrap:nowrap; }
  .sheet-jump { display:flex; align-items:stretch; gap:8px; flex-wrap:nowrap; margin-right:4px; }
  .jump-card { min-width:132px; padding:6px 8px; border:1px solid var(--border); border-radius:8px; background:#f8faf8; }
  .jump-title { display:block; color:var(--green-dark); font-size:11px; font-weight:700; margin-bottom:4px; }
  .jump-input-row { display:flex; align-items:center; gap:8px; }
  .jump-input-row input { width:72px; padding:5px 6px; margin:0; }
  .jump-input-row button, .sheet-pages button { padding:6px 9px; }
  .sheet-pages { margin-left:6px; }
  .sheet-pages { margin-top:0; }
  .sheet-page-actions { display:flex; flex-direction:column; align-items:stretch; gap:5px; }
  #sheetExportExcel { padding:6px 9px; color:var(--green-dark); font-weight:700; background:#eef7f0; }
  .contig-picker { margin:10px 0 8px; padding:9px 10px; border:1px solid var(--border); border-radius:8px; background:#fbfdfb; }
  .contig-picker-head { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:7px; color:var(--green-dark); font-size:12px; }
  .contig-picker-head span { display:flex; gap:5px; }
  .contig-picker-head button { padding:3px 8px; min-height:27px; font-size:11px; }
  .contig-check-list { display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:5px 8px; max-height:132px; overflow:auto; padding:2px 1px; }
  .contig-check-item { display:flex; align-items:center; gap:6px; min-width:0; font-size:12px; color:var(--ink); }
  .contig-check-item input { margin:0; flex:none; }
  .contig-check-item span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .contig-check-item .contig-color-input { width:30px; height:24px; min-width:30px; padding:1px; border:1px solid var(--border); border-radius:5px; background:#fff; cursor:pointer; }
  .export-panel { width:100%; margin-top:14px; scroll-margin-top:16px; align-self:start; }
  .export-grid { display:grid; grid-template-columns:repeat(3, minmax(140px, 1fr)); gap:8px 12px; }
  .export-actions { justify-content:flex-start; }
  .export-panel.export-focus { box-shadow:0 0 0 3px rgba(63,133,79,.20); transition:box-shadow .2s; }
  dialog { width:min(1200px, 92vw); max-height:85vh; border:1px solid var(--border); border-radius:10px; padding:14px; }
  dialog::backdrop { background:rgba(0,0,0,.28); }
  .dialog-head { display:flex; justify-content:space-between; align-items:center; }
  .typography-dialog { width:min(620px, 92vw); }
  .dialog-copy { color:var(--muted); margin:4px 0 12px; }
  .typography-grid { display:grid; grid-template-columns:2fr 1fr; gap:12px; }
  .color-row { display:grid; grid-template-columns:54px minmax(120px, 180px); gap:8px; align-items:center; }
  .style-options { display:flex; gap:18px; flex-wrap:wrap; margin:14px 0 10px; padding:10px 12px; border:1px solid var(--border); border-radius:7px; }
  .style-options legend { color:var(--green-dark); font-size:13px; font-weight:700; padding:0 5px; }
  .style-options label { margin:0; }
  .typography-sample-wrap { border:1px solid var(--border); border-radius:8px; background:#f8faf8; padding:10px 12px; }
  .typography-sample-wrap > span { display:block; color:var(--muted); font-size:11px; font-weight:700; text-transform:uppercase; margin-bottom:7px; }
  #typographySample { min-height:34px; overflow-wrap:anywhere; }
  .dialog-actions { justify-content:flex-end; }
  .table-wrap { max-height:70vh; overflow:auto; }
  table { border-collapse:collapse; width:100%; font-size:12px; }
  th, td { border:1px solid #dbe4dd; padding:5px 7px; white-space:nowrap; }
  th { position:sticky; top:0; background:var(--green-soft); color:var(--green-dark); }

  @media (max-width:1000px) {
    .main-panel,.main-panel.plot-large,.main-panel.plot-circos,.main-panel.plot-volcano,.main-panel.plot-genome {
      grid-template-columns:minmax(0,1fr);grid-template-rows:auto minmax(360px,60vh) auto;
      width:100%;height:auto;overflow:visible;min-width:0;
    }
    .main-panel .plot,.main-panel .specialized-plot-stack { min-height:360px; }
    .main-panel .linked-sheet { grid-column:1;grid-row:3;position:static;height:420px;max-height:none;min-width:0; }
    #plotSheetSplitter { display:none; }
    .plot-toolbar-row,.plot-toolbar { flex-wrap:wrap;justify-content:flex-start; }
    .preview-head,.plot-guide { overflow-wrap:anywhere; }
  }
  @media (max-width:1250px) { .main-panel,.main-panel.plot-large,.main-panel.plot-circos,.main-panel.plot-volcano,.main-panel.plot-genome { min-width:0; } .preview-status-actions { flex-wrap:wrap; } }
  @media (max-width:1000px) { html,body,#studio-app { overflow:auto; height:auto; } .workspace { grid-template-columns:1fr; overflow:visible; } .sidebar-splitter { display:none; } .sidebar { position:static; max-height:none; height:auto; overflow:visible; } .variable-list { max-height:180px; } .export-grid { grid-template-columns:repeat(2,1fr); } }
  @media (max-width:600px) { .topbar { align-items:flex-start; flex-direction:column; } .roles,.two-col,.three-col,.axis-title-grid,.axis-title-grid.has-z-axis,.export-grid,.typography-grid { grid-template-columns:1fr; } .sheet-head { align-items:flex-start; flex-direction:column; } .sheet-navigation { justify-content:flex-start; } }
#sheetSource { display: none !important; }
  .function-cell { white-space:normal; min-width:210px; max-width:360px; line-height:1.25; overflow-wrap:anywhere; }
  .member-protein-cell { white-space:normal; max-width:180px; overflow-wrap:anywhere; }
</style>
<script src="/plotly.min.js"></script>
<script>
(() => {
  const moduleName = document.getElementById('studio-app').dataset.module;
  const fontFamilies = {
    'Arial': 'Arial, Helvetica, sans-serif',
    'Times New Roman': '"Times New Roman", Times, serif',
    'Calibri': 'Calibri, Candara, "Segoe UI", sans-serif',
    'Segoe UI': '"Segoe UI", Arial, sans-serif',
    'Helvetica': 'Helvetica, Arial, sans-serif',
    'Georgia': 'Georgia, "Times New Roman", serif',
    'Verdana': 'Verdana, Geneva, sans-serif',
    'Tahoma': 'Tahoma, Verdana, sans-serif',
    'Courier New': '"Courier New", Courier, monospace',
    'Garamond': 'Garamond, Georgia, serif'
  };
  const defaultTypography = () => ({font:'Segoe UI',size:13,color:'#1e2a22',useThemeColor:true,bold:false,italic:false,underline:false});
  const repliconPalette=['#2f86d3','#5e9b68','#b58c3c','#8b69a4','#4c9a94','#b76a67','#6f7fb8','#8a9b45','#ba7fa3','#4f8e7b','#a8784e','#657b83'];
const state = { tables: [], table: null, rows: [], columns: [], sheetColumnOrder:[], sheetDraggingColumn:null, roles: {x:null,y:null,value:null,color:null,size:null,label:null}, selectedVariable: null, figure: null, typography: defaultTypography(), moduleNames:new Map(), genericSeriesColors:new Map(), rowIndex:new WeakMap(), tracePointRows:[], rowPointMap:new Map(), selectedRows:new Set(), activeRow:null, sheetSelectionAnchor:null, memberSelection:null, memberReturnTerm:'', rowSubset:null, cellularBaseSubset:null, specializedVisibleTerms:null, enrichmentTermDisplay:{mode:'auto',termIds:[]}, enrichmentTermCatalog:[], enrichmentAutoTermIds:[], enrichmentTermCutoff:.05, enrichmentTermLimit:24, enrichmentTermPage:0, memberAnnotations:{}, sheetPage:0, sheetSort:null, sheetSortDirection:1, plotEventsBound:false,plotBlankWindowBound:false,plotBlankPress:null,lastPlotDataClickAt:0,plotDeselectSuppressedUntil:0,plotSelectionTransaction:0,plotHoverTimer:null,plotSelectionInfo:null,studioSelectionInfoPosition:null,circosHoverRow:null, contrastTables:[], contrastTableKey:null, allContrastsKey:null, allContrastRowsKey:null, analysisSource:'', specializedCodeRequest:0, specializedAxisTitles:new Map(), pcaGroupColors:new Map(), pcaGroupDefaults:new Map(), selectedDataColors:new Map(), volcanoCountPositions:{down:{x:.12,y:1.018},up:{x:.88,y:1.018}}, contigSelections:{Violin:new Set(),Histogram:new Set(),Circos:new Set(),'Genome region':new Set()}, contigSelectionInitialized:{Violin:false,Histogram:false,Circos:false,'Genome region':false}, histogramContigColors:new Map(), genomeRegionViewRange:null, genomeRegionRenderedRange:null, genomeRegionViewKey:'', genomeRegionPanTimer:null, genomeRegionGuideTimer:null, genomeRegionGuidePendingRange:null, genomeRegionApplyingRange:false, genomeRegionLockedSpan:null, genomeRegionYRange:null, pendingBakedSelectionView:null, circosAngularView:null, circosCamera:{x:0,y:0,scale:1}, circosCameraDrag:null };
  const $ = id => document.getElementById(id);
  function studioPlotIsDisplayed(graph=$('plot')){return Boolean(graph&&graph.isConnected&&!graph.hidden&&graph?._fullLayout&&graph.getClientRects?.().length&&getComputedStyle(graph).display!=='none');}
function fitPlotLabelRows(labels,width,heights,font={},keepBreaks=false){
  const canvas=document.createElement('canvas'),context=canvas.getContext('2d'),decoder=document.createElement('textarea'),escape=value=>String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;'),plain=value=>{decoder.innerHTML=String(value).replace(/<br\s*\/?>/gi,' ').replace(/<[^>]*>/g,'');return decoder.value.trim();},requested=Math.max(6,Number(font.size)||13),family=font.family||'Segoe UI';
  let result=[];
  for(let size=requested;size>=6;size=Math.max(6,size-.5)){
    context.font=`${font.italic?'italic ':''}${font.bold?'700 ':''}${size}px ${family}`;
    const wrap=value=>{const words=[];for(const token of plain(value).split(/\s+/)){let part='';for(const letter of token){if(part&&context.measureText(part+letter).width>width){words.push(part);part=letter;}else part+=letter;}if(part)words.push(part);}const lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(line&&context.measureText(next).width>width){lines.push(line);line=word;}else line=next;}if(line)lines.push(line);return lines.length?lines:[''];};
    result=labels.map(value=>(keepBreaks?String(value).split(/<br\s*\/?>/i):[value]).flatMap(wrap));
    if(result.every((lines,index)=>lines.length*size*1.25<=Math.max(1,(Array.isArray(heights)?heights[index]:heights)-5))||size===6)return {size,text:result.map(lines=>lines.map(escape).join('<br>'))};
  }
}

function fitHeatmapLabelLayout(spec){
  const font={size:13,family:'Segoe UI',...(spec.font||{})},size=Math.max(6,Number(font.size)||13),width=Math.max(1,spec.width),height=Math.max(1,spec.height),manual=spec.manual||{},base=spec.margin||{},canvas=document.createElement('canvas'),ctx=canvas.getContext('2d'),decoder=document.createElement('textarea');
  const plain=value=>{decoder.innerHTML=String(value??'').replace(/<br\s*\/?>/gi,' ').replace(/<[^>]*>/g,'');return decoder.value;},setFont=value=>ctx.font=`${font.italic?'italic ':''}${font.bold?'700 ':''}${value}px ${font.family}`,measure=value=>ctx.measureText(plain(value)).width;
  setFont(size);
  const xValues=spec.xValues||[],yValues=spec.yValues||[],xLabels=spec.xLabels||xValues,yLabels=spec.yLabels||yValues,right=Number(manual.r)||Math.max(105,Math.min(130,Number(base.r)||115)),top=Number(manual.t)||Number(base.t)||24,hasYTitle=Boolean(spec.yTitle),maxY=Math.max(0,...yLabels.map(measure)),minimumMatrix=Math.max(180,Math.min(360,xValues.length*80)),maxLeft=Math.max(60,Math.min(440,width*.46,width-right-minimumMatrix)),left=Number(manual.l)||Math.min(maxLeft,Math.max(hasYTitle?94:72,maxY+(hasYTitle?54:24))),paperWidth=Math.max(1,width-left-right),capBottom=Math.max(64,Math.min(150,height*.19)),shortX=xLabels.every(value=>plain(value).length<=3),angle=xValues.length>6&&!shortX?-90:0;
  const xStep=xValues.length>18&&!shortX?Math.max(1,Math.ceil(xValues.length/Math.max(1,Math.floor(paperWidth/22)))):1,xIndices=xValues.map((_v,i)=>i).filter(i=>i%xStep===0),columnWidth=paperWidth/Math.max(1,xValues.length)*xStep,xFont={...font,size:angle?Math.min(size,14):size},labelWidth=angle?capBottom-(spec.xTitle?26:12):Math.max(20,columnWidth-14);
  if(!angle){for(;xFont.size>6;xFont.size-=.5){setFont(xFont.size);if(xLabels.every(value=>plain(value).split(/\s+/).every(word=>measure(word)<=labelWidth)))break;}}
  const xFit=fitPlotLabelRows(xIndices.map(i=>xLabels[i]),labelWidth,angle?columnWidth:capBottom-(spec.xTitle?26:12),xFont,!angle);setFont(xFit.size);
  const xExtent=angle?Math.max(0,...xFit.text.flatMap(value=>String(value).split('<br>').map(measure))):Math.max(1,...xFit.text.map(value=>String(value).split('<br>').length))*xFit.size*1.35,bottom=Number(manual.b)||Math.ceil(xExtent+20+(spec.xTitle?28:0)),paperHeight=Math.max(1,height-top-bottom),maxYTicks=Math.max(1,Math.floor(paperHeight/(Math.min(size,13)*1.5+5))),yStep=yValues.length>45?Math.max(1,Math.ceil(yValues.length/maxYTicks)):1,yIndices=yValues.map((_v,i)=>i).filter(i=>i%yStep===0),yFit=fitPlotLabelRows(yIndices.map(i=>yLabels[i]),Math.max(30,left-(hasYTitle?48:20)),paperHeight/Math.max(1,yValues.length)*yStep,font);
  const emphasis=(texts,labels,indices)=>texts.map((text,i)=>/<b(?:\s|>)/i.test(String(labels[indices[i]]))?'<b>'+text+'</b>':text);
  return {margin:{l:left,r:right,t:top,b:bottom},x:{tickmode:'array',tickvals:xIndices.map(i=>xValues[i]),ticktext:emphasis(xFit.text,xLabels,xIndices),tickangle:angle,tickfont:{family:font.family,size:xFit.size},automargin:false,ticks:'',ticklabelstandoff:10},y:{tickmode:'array',tickvals:yIndices.map(i=>yValues[i]),ticktext:emphasis(yFit.text,yLabels,yIndices),tickfont:{family:font.family,size:yFit.size},automargin:false,ticks:'',ticklabelstandoff:6},xSize:xFit.size,ySize:yFit.size};
}

function compactGradientGeometry(graph,targetX){
  const width=Math.max(1,graph.clientWidth),rect=graph.getBoundingClientRect();let target=Number.isFinite(Number(targetX))?Number(targetX):width-96;
  try{if(!Number.isFinite(Number(targetX))){const embedded=window.parent!==window,doc=embedded?window.parent.document:document,button=doc.getElementById('toolbarDownload'),host=embedded?window.frameElement?.getBoundingClientRect():rect;if(button&&host){const box=button.getBoundingClientRect();if(box.width)target=box.left+box.width/2-host.left;}}}catch(_error){}
  target=Math.max(width*.55,Math.min(width-66,target));
  return {right:Math.max(92,width-target+32),bar:{xref:'container',x:(target-7)/width,xanchor:'left',xpad:0,y:.5,yanchor:'middle',len:.8,thickness:14,outlinewidth:.5}};
}

function titleCaseAxisText(value){
  return String(value??'').split(/(<[^>]*>|&(?:#\d+|#x[0-9a-f]+|[a-z][a-z0-9]*);)/gi).map(part=>part.startsWith('<')||part.startsWith('&')&&part.endsWith(';')?part:part.replace(/[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*(?:[₀-₉²³⁰¹⁴-⁹]+)?(?:-[A-Za-z]+)*/g,word=>{
    if(/^log(?:[0-9₀-₉].*|CPM|FC)?$/i.test(word))return word.replace(/^log/i,'log');
    if(/^ln$/i.test(word))return 'ln';
    if(/^(?:p|q|padj|p-value|q-value|pH|z|z-score|t|t-test|r|r²|rho|tau|limma|bp|kb|mb|nt|aa|s|ms|min|h|mg|g|kg|ml|nm|mm|cm|km|m|l|mol|mmol)$/i.test(word)||/[A-Z]/.test(word.slice(1))||/[0-9_.]/.test(word))return word;
    return word.split('-').map(piece=>piece.charAt(0).toUpperCase()+piece.slice(1)).join('-');
  })).join('');
}
function titleCasePlotLabels(layout,data=[]){
  if(data.some(trace=>trace.type==='heatmap'))for(const key of ['xaxis','yaxis'])if(layout[key])layout[key].title={text:''};
  const title=object=>{if(!object?.title)return;if(typeof object.title==='string')object.title=titleCaseAxisText(object.title);else if(object.title.text!=null)object.title={...object.title,text:titleCaseAxisText(object.title.text)};};
  for(const [key,value] of Object.entries(layout||{})){if(/^[xyz]axis\d*$/.test(key))title(value);else if(/^scene\d*$/.test(key))for(const axis of ['xaxis','yaxis','zaxis'])title(value?.[axis]);else if(/^coloraxis\d*$/.test(key))title(value?.colorbar);}
  for(const trace of data){title(trace?.colorbar);title(trace?.marker?.colorbar);}
}

  function fitStudioHeatmapLayout(layout,width,height){
    const spec=layout.meta.bra_heatmap_labels,fit=fitHeatmapLabelLayout({...spec,width,height,font:{...(layout.font||{}),bold:state.typography.bold,italic:state.typography.italic},margin:layout.margin,xTitle:layout.xaxis?.title?.text,yTitle:layout.yaxis?.title?.text,manual:{l:Number($('yAxisSpace')?.value),r:Number($('rightAxisSpace')?.value)||($('plot').__braGradientMoved?layout.margin?.r:compactGradientGeometry($('plot')).right),t:Number($('topAxisSpace')?.value),b:Number($('xAxisSpace')?.value)}});
    $('plot').classList.add('bra-fit-heatmap-labels');$('plot').style.setProperty('--bra-heatmap-x-size',fit.xSize+'px');$('plot').style.setProperty('--bra-heatmap-y-size',fit.ySize+'px');return {width,height,autosize:false,margin:{...layout.margin,...fit.margin},xaxis:{...layout.xaxis,...fit.x},yaxis:{...layout.yaxis,...fit.y}};
  }
  function prepareStudioHeatmapLayout(layout,data){
    const heat=data.find(trace=>trace.type==='heatmap');if(!heat)return;layout.xaxis.title={text:''};layout.yaxis.title={text:''};const xValues=layout.xaxis.tickvals||heat.x||[],yValues=layout.yaxis.tickvals||heat.y||[];layout.meta={...(layout.meta||{}),bra_heatmap_labels:{xValues:[...xValues],yValues:[...yValues],xLabels:[...(layout.xaxis.ticktext||xValues)],yLabels:[...(layout.yaxis.ticktext||yValues)]}};Object.assign(layout,fitStudioHeatmapLayout(layout,$('plot').clientWidth,$('plot').clientHeight));heat.colorbar={...(heat.colorbar||{}),...compactGradientGeometry($('plot')).bar,title:{...(heat.colorbar?.title||{}),side:'right'}};
  }
  function fitStudioCategoryLayout(layout,width,height){
    const axis=layout.yaxis||{},margin=layout.margin||{},right=Number(margin.r)||35,left=Number($('yAxisSpace')?.value)||Math.min(360,Math.max(190,width*.36),Math.max(80,width-right-180)),domain=axis.domain||[0,1],labels=layout.meta?.bra_category_labels||axis.ticktext||[],rows=fitPlotLabelRows(labels,Math.max(60,left-(axis.title?.text?55:24)),Math.max(1,height-(Number(margin.t)||24)-(Number(margin.b)||76))*Math.max(.1,domain[1]-domain[0])/Math.max(1,labels.length),layout.font||{});
    $('plot').classList.add('bra-fit-category-labels');$('plot').style.setProperty('--bra-fit-category-font-size',rows.size+'px');return {left,axis:{ticktext:rows.text,tickfont:{...(axis.tickfont||{}),size:rows.size},automargin:false}};
  }
  function fitStudioVerticalBar(layout,width,height){
    const values=layout.xaxis.tickvals||[],font=layout.font||{},left=Number($('yAxisSpace')?.value)||68,right=Number($('rightAxisSpace')?.value)||24,top=Number($('topAxisSpace')?.value)||24,cap=Math.min(230,height*.28),slot=Math.max(1,(width-left-right)/Math.max(1,values.length)),fit=fitPlotLabelRows(values,cap-35,slot,{...font,size:Math.min(13,Number(font.size)||13)}),canvas=document.createElement('canvas'),ctx=canvas.getContext('2d');ctx.font=`${fit.size}px ${font.family||'Segoe UI'}`;const extent=Math.max(0,...fit.text.flatMap(value=>value.split('<br>').map(part=>ctx.measureText(part).width))),bottom=Number($('xAxisSpace')?.value)||Math.ceil(extent+40);$('plot').classList.add('bra-fit-category-labels');$('plot').style.setProperty('--bra-fit-category-font-size',fit.size+'px');return {width,height,autosize:false,margin:{...layout.margin,l:left,r:right,t:top,b:bottom},xaxis:{...layout.xaxis,ticktext:fit.text,tickangle:-90,tickfont:{...font,size:fit.size},automargin:false,ticklabelstandoff:8}};
  }
  function safeStudioResize(graph=$('plot')){if(!studioPlotIsDisplayed(graph))return Promise.resolve();if(functionalExploreActive()&&graph.layout?.meta?.bra_functional_exploration)return feResize(graph);if(deEvidenceKey()==='region'&&state.deEvidenceFigure&&graph.__braRegionLayoutWidth!==graph.clientWidth){renderDEEvidenceFigure();return Promise.resolve();}if(graph.layout?.meta?.bra_vertical_bar_labels)return Promise.resolve(Plotly.relayout(graph,fitStudioVerticalBar(graph.layout,graph.clientWidth,graph.clientHeight))).catch(()=>{});if(graph.layout?.meta?.bra_heatmap_labels)return Promise.resolve(Plotly.relayout(graph,fitStudioHeatmapLayout(graph.layout,graph.clientWidth,graph.clientHeight))).then(()=>{if(graph.__braGradientMoved)return;const bar=compactGradientGeometry(graph).bar;return Promise.all(graph.data.flatMap((t,i)=>t.type==='heatmap'?[Plotly.restyle(graph,Object.fromEntries(Object.entries(bar).map(([key,value])=>['colorbar.'+key,value])),[i])]:[]));}).catch(()=>{});if(graph.layout?.meta?.bra_category_labels){const width=graph.clientWidth,height=graph.clientHeight,fit=fitStudioCategoryLayout(graph.layout,width,height);return Promise.resolve(Plotly.relayout(graph,{width,height,autosize:false,yaxis:{...graph.layout.yaxis,...fit.axis},'margin.l':fit.left})).catch(()=>{});}try{return Promise.resolve(Plotly.Plots.resize(graph)).catch(()=>{});}catch(_err){return Promise.resolve();}}
  function webglAvailable(){
    try{const canvas=document.createElement('canvas');return Boolean(window.WebGL2RenderingContext&&canvas.getContext('webgl2'))||Boolean(window.WebGLRenderingContext&&(canvas.getContext('webgl')||canvas.getContext('experimental-webgl')));}catch(_err){return false;}
  }
  const PERFORMANCE_RENDERING=webglAvailable();
  // One shared studio shell is used for DE, GO/enrichment, and network reports.
  // Module identity changes only the biologically relevant plot-type catalogue and data auto-assignment.
  const plotTypesByModule = {
    // MA is supplied by the finalized DE analysis below. Keeping a second
    // generic MA implementation made the two views disagree about linked rows.
    de: ['Volcano','MA plot','Circos','Genome region','Scatter','Violin + box','Histogram'],
    enrichment: ['Dot plot','Bar','Scatter','Heatmap','Network','Histogram'],
    network: ['Network','Scatter','Bar','Violin + box','Heatmap','Line','Histogram'],
    combined: ['Network','Dot plot','Bar','Scatter','Heatmap','Line','Histogram']
  };
  const paper = {A0:[841,1189],A1:[594,841],A2:[420,594],A3:[297,420],A4:[210,297],A5:[148,210],Letter:[215.9,279.4],Legal:[215.9,355.6],Square:[210,210]};

  function esc(value) { return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  function boldPopupFields(value) { return String(value??'').replace(/(^|<br>)(?!<b>)([^:]*?):\s*/g,(_match,prefix,label)=>`${prefix}<b>${label}:</b> `); }
  function popupField(label,value) { return `<b>${esc(label)}:</b> ${String(value??'')}`; }
  function numeric(value) { if(value===null||value===undefined||(typeof value==='string'&&!value.trim()))return null;const n=Number(value);return Number.isFinite(n)?n:null; }
  function compactPlotNumber(value,digits=6) { const number=numeric(value);if(number===null)return 'NA';const absolute=Math.abs(number);if(absolute!==0&&(absolute<.001||absolute>=100000))return number.toExponential(Math.max(1,digits-2)).replace(/\.0+(?=e)/,'');return Number(number.toPrecision(digits)).toString(); }
  function wrapPlotHtml(value,width=38,maxLines=5) { const text=String(value??'').replace(/\s+/g,' ').trim();if(!text)return '';const words=[];for(const token of text.split(' ')){if(token.length<=width)words.push(token);else for(let offset=0;offset<token.length;offset+=width)words.push(token.slice(offset,offset+width));}const lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(!line||next.length<=width)line=next;else{lines.push(line);line=word;if(lines.length>=maxLines-1)break;}}if(line&&lines.length<maxLines)lines.push(line);const used=lines.join(' ');if(used.length<text.length&&lines.length)lines[lines.length-1]=lines[lines.length-1].replace(/[.…]*$/,'')+'…';return lines.map(esc).join('<br>'); }
  function isEffectColumn(name) { return /log2.*fold/i.test(String(name||'')) || /logfc/i.test(String(name||'')) || /^effect([ _.-]|$)/i.test(String(name||'')); }
  function nativeEffectColumn(name) {
    const original=String(name||'').replace(/^shrunkenLog2FoldChange/i,'log2FoldChange').replace(/^log2FoldChange_shrunken/i,'log2FoldChange');
    return state.columns.some(c=>c.name===original)?original:state.columns.find(c=>isEffectColumn(c.name)&&!/shrunken/i.test(c.name))?.name||name;
  }
  function shrunkenEffectColumn(name) {
    const suffix=String(nativeEffectColumn(name)||'').replace(/^log2FoldChange/i,'');
    return ['log2FoldChange_shrunken'+suffix,'shrunkenLog2FoldChange'+suffix].find(candidate=>state.columns.some(c=>c.name===candidate)&&state.rows.some(row=>numeric(row[candidate])!==null))||null;
  }
  function applyDELFCRoles(type) {
    if(moduleName!=='de'||!['Volcano','MA plot','Histogram'].includes(type))return;
    const role=type==='MA plot'?'y':'x',current=state.roles[role];if(!isEffectColumn(current))return;
    const original=nativeEffectColumn(current),shrunken=shrunkenEffectColumn(original);
    state.roles[role]=$('deLfcDisplay')?.value==='shrunken'&&shrunken?shrunken:original;
  }
  function updateDELFCDIsplayControl() {
    const control=$('deLfcDisplayControl');if(!control)return;const type=$('plotType').value,special=specializedActive(),filename=specializedFilename();
    const relevant=moduleName==='de'&&(special?['ma_interactive.html','de_gene_rank_interactive.html'].includes(filename):['Volcano','MA plot','Histogram'].includes(type));
    const effect=special?state.columns.find(c=>isEffectColumn(c.name)&&!/shrunken/i.test(c.name))?.name:state.roles[type==='MA plot'?'y':'x'];
    control.hidden=!(relevant&&isEffectColumn(effect)&&shrunkenEffectColumn(effect));
  }
  function foldScale() { return moduleName==='de' && $('foldChangeScale') ? $('foldChangeScale').value : 'log2'; }
  function foldScaleLabel(scale=foldScale()) { return scale==='raw'?'Fold change (ratio)':scale==='log10'?'log₁₀ fold change':scale==='ln'?'ln fold change':'log₂ fold change'; }
  function foldNeutral() { return foldScale()==='raw'?1:0; }
  function transformLog2Effect(value,scale=foldScale()) {
    const v=numeric(value);if(v===null)return null;
    if(scale==='raw'){const out=Math.pow(2,Math.max(-1022,Math.min(1023,v)));return Number.isFinite(out)?out:null;}
    if(scale==='log10')return v*Math.log10(2);
    if(scale==='ln')return v*Math.LN2;
    return v;
  }
  function displayedNumeric(row,name) { const v=numeric(row?.[name]);if(v===null)return null;return moduleName==='de'&&isEffectColumn(name)?transformLog2Effect(v):v; }
  function isModuleColumnName(name){return /^module([ _]?id|[ _]?name)?$/i.test(String(name||''));}
  function moduleColumnName(){return (state.columns||[]).find(c=>isModuleColumnName(c.name))?.name||null;}
  function renamedModule(value){const raw=String(value??'');return state.moduleNames?.get(raw)||raw;}
  function displayedValue(row,name) { if(!name)return null;if(['network','combined'].includes(moduleName)&&isModuleColumnName(name))return renamedModule(row?.[name]);const v=displayedNumeric(row,name);return v===null?row?.[name]:v; }
  function column(name) { return state.rows.map(row => row[name]); }
  function numericColumn(name) { return column(name).map(numeric); }
  function columnKind(name) { const col=state.columns.find(c=>c.name===name); return col ? col.kind : null; }
  function unique(values) { return [...new Set(values.filter(v => v !== null && v !== undefined && v !== ''))]; }
  function studioRowIndex(row) { const value=state.rowIndex.get(row); return Number.isInteger(value)?value:null; }
  function pointLink(rows) { return {rows:unique((rows||[]).filter(Number.isInteger))}; }
  function linkedTrace(trace, links) { trace.__studioRowLinks=links; return trace; }
  function walkPointLinks(node, path, visit) {
    if(node&&Array.isArray(node.rows)){visit(node,path);return;}
    if(Array.isArray(node))node.forEach((child,index)=>walkPointLinks(child,path.concat(index),visit));
  }
  function collectPlotLinks(data) {
    state.tracePointRows=data.map(trace=>{const links=trace.__studioRowLinks||[];delete trace.__studioRowLinks;return links;});
    state.rowPointMap=new Map();
    state.tracePointRows.forEach((links,curve)=>walkPointLinks(links,[],(link,path)=>link.rows.forEach(rowIndex=>{if(!state.rowPointMap.has(rowIndex))state.rowPointMap.set(rowIndex,[]);const pointNumber=path.length===1?path[0]:(data[curve]?.type==='heatmap'?[path[1],path[0]]:path);state.rowPointMap.get(rowIndex).push({curve,pointNumber});})));
  }
  function pointLinks(curve, pointNumber) {
    let node=state.tracePointRows[curve];
    const path=Array.isArray(pointNumber)?pointNumber:[pointNumber];
    for(const index of path){if(!Array.isArray(node))break;node=node[index];}
    if(node&&Array.isArray(node.rows))return node.rows;
    if(path.length===2){node=state.tracePointRows[curve];for(const index of [path[1],path[0]]){if(!Array.isArray(node))break;node=node[index];}if(node&&Array.isArray(node.rows))return node.rows;}
    return [];
  }
  function embeddedStudioRows(customdata) {
    if(!Array.isArray(customdata)||customdata[0]!=='__studio_rows__')return [];
    const tail=customdata.slice(1);
    if(tail.length&&tail.every(Number.isInteger))return unique(tail);
    return Number.isInteger(tail[0])?[tail[0]]:[];
  }
  function clickedPlotRows(point) {
    const embedded=embeddedStudioRows(point?.customdata);if(embedded.length)return embedded;
    const curve=Number(point?.curveNumber),direct=point?.pointNumber??point?.pointIndex;
    if(Number.isInteger(curve)&&direct!==undefined){const linked=pointLinks(curve,direct);if(linked.length)return unique(linked);}
    return Number.isInteger(curve)?unique((Array.isArray(point?.pointNumbers)?point.pointNumbers:[]).flatMap(number=>pointLinks(curve,number))):[];
  }
  function identityColumn() { return (state.columns.find(c=>/^(gene([ _]?id)?|symbol|locus([ _]?tag)?|term([ _]?(id|name))?|description|module|node)$/i.test(c.name))||state.columns[0]||{}).name||null; }
  function enrichmentTermPlotActive(){return /^(?:enrichment_bar|enrichment_dot|enrichment_rich_factor|enrichment_circos)_interactive\.html$/i.test(specializedFilename());}
  function enrichmentTermIdColumn(){return (state.columns.find(c=>/^(id|term[_ ]?id|pathway[_ ]?id|pathway)$/i.test(c.name))||{}).name||null;}
  function enrichmentAdjustedPColumn(){return (state.columns.find(c=>/^(p\.adjust|p_adjust_bh|padj|fdr|qvalue|adjusted[ _-]?p(?:[ _-]?value)?)$/i.test(String(c.name)))||state.columns.find(c=>/(?:adjust|fdr|qvalue)/i.test(String(c.name))))?.name||null;}
  function enrichmentSignificanceForRow(row){
    const idColumn=enrichmentTermIdColumn(),termId=idColumn?String(row?.[idColumn]??''):'',catalog=state.enrichmentTermCatalog.find(item=>String(item?.id||'')===termId);if(catalog?.significance)return String(catalog.significance);
    const padjColumn=enrichmentAdjustedPColumn(),value=padjColumn?numeric(row?.[padjColumn]):null;return value===null?'Not available':value<=Number(state.enrichmentTermCutoff||.05)?'Significant':'Not significant';
  }
  function rowMatchesSearch(row, query) { if(!query)return true;return state.columns.some(c=>String(row[c.name]??'').toLowerCase().includes(query))||(enrichmentTermPlotActive()&&enrichmentSignificanceForRow(row).toLowerCase().includes(query)); }
  function sheetColumns() {
    const names=state.columns.map(c=>c.name),known=new Set(names);
    let ordered=(state.sheetColumnOrder||[]).filter(name=>known.has(name));
    names.forEach(name=>{if(!ordered.includes(name))ordered.push(name);});
    if(moduleName==='de'){
      const normalize=value=>String(value).toLowerCase().replace(/[^a-z0-9]/g,''),aliases=[['gene_id'],['product','gene_function','function_product','protein_name','function'],['gene','gene_name','symbol'],['start','gene_start'],['end','gene_end','stop'],['strand'],['baseMean','base_mean'],['log2FoldChange','log2fc','logFC'],['stat','statistic'],['pvalue','p.value','P.Value'],['padj','p.adjust','FDR','adj.P.Val'],['logCPM'],['wald_log2fc'],['wald_95_low'],['wald_95_high']];
      const preferred=aliases.map(group=>group.map(alias=>names.find(name=>normalize(name)===normalize(alias))).find(Boolean)).filter(Boolean);
      ordered=[...new Set(preferred),...ordered.filter(name=>!preferred.includes(name))];
    }
    if(/^(?:enrichment_rich_factor|enrichment_dot)_interactive\.html$/i.test(specializedFilename())){
      const normalized=value=>String(value||'').toLowerCase().replace(/[^a-z0-9]+/g,''),preferred=['preferredname','function'].map(wanted=>names.find(name=>normalized(name)===wanted)).filter(Boolean);
      ordered=[...preferred,...ordered.filter(name=>!preferred.includes(name))];
    }
    state.sheetColumnOrder=ordered;
    return ordered.map(name=>state.columns.find(c=>c.name===name)).filter(Boolean);
  }
  function moveSheetColumn(source,target) {
    if(!source||!target||source===target)return;
    const order=sheetColumns().map(c=>c.name),from=order.indexOf(source),to=order.indexOf(target);
    if(from<0||to<0)return;
    order.splice(from,1);order.splice(to,0,source);state.sheetColumnOrder=order;renderLinkedSpreadsheet();
  }

  let sheetOrderCache=null;
  function orderedSheetIndices() {
    const query=$('sheetSearch').value.trim().toLowerCase(),subset=state.rowSubset?.indices;
    const key=[state.rows,state.columns,subset,query,state.sheetSort,state.sheetSortDirection,specializedFilename(),state.enrichmentTermCatalog,state.enrichmentTermCutoff];
    const cacheable=['enrichment','network','combined'].includes(moduleName)&&(!state.sheetSort||(!isModuleColumnName(state.sheetSort)&&state.columns.some(column=>column.name===state.sheetSort))||state.sheetSort==='Significance');
    if(cacheable&&sheetOrderCache&&key.every((value,index)=>value===sheetOrderCache.key[index]))return sheetOrderCache.indices;
    const compareText=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'}).compare;
    const base=Array.isArray(subset)?subset:state.rows.map((_,index)=>index);
    const indices=base.filter(index=>Number.isInteger(index)&&state.rows[index]&&rowMatchesSearch(state.rows[index],query));
    if(state.sheetSort){const name=state.sheetSort,direction=state.sheetSortDirection,sortColumn=linkedSheetColumns().find(column=>column.name===name)||{name};indices.sort((a,b)=>{const av=linkedSheetValue(state.rows[a],sortColumn),bv=linkedSheetValue(state.rows[b],sortColumn),an=numeric(av),bn=numeric(bv);if(an!==null&&bn!==null)return direction*(an-bn);return direction*compareText(String(av??''),String(bv??''));});}
    else {const genomic=defaultDEGenomicSortColumns();if(genomic)indices.sort((a,b)=>{const left=state.rows[a],right=state.rows[b],text=(name)=>compareText(String(left?.[name]??''),String(right?.[name]??'')),number=(name)=>{if(!name)return 0;const av=numeric(left?.[name]),bv=numeric(right?.[name]);if(av===null&&bv===null)return 0;if(av===null)return 1;if(bv===null)return -1;return av-bv;};return text(genomic.sequence)||number(genomic.start)||number(genomic.end)||text(genomic.gene)||a-b;});}
    sheetOrderCache=cacheable?{key,indices}:null;
    return indices;
  }
  function defaultDEGenomicSortColumns(){
    if(moduleName!=='de')return null;const normalized=value=>String(value||'').toLowerCase().replace(/[^a-z0-9]+/g,''),names=state.columns.map(column=>column.name),find=candidates=>{for(const wanted of candidates){const match=names.find(name=>normalized(name)===wanted);if(match)return match;}return null;},sequence=find(['contig','seqid','chromosome','replicon']),start=find(['start','start1based','genestart']),end=find(['end','end1based','geneend']),gene=find(['geneid','genename','gene','locustag','transcriptid']);return sequence&&start&&gene?{sequence,start,end,gene}:null;
  }
  function updateSelectionChip() {
    // Selection is communicated by the highlighted spreadsheet row and plot marker.
    // The former status badge was removed to give the table more vertical room.
  }
  function fitLinkedSheetToViewport() {
    const sheet=document.querySelector('.linked-sheet'),panel=document.querySelector('.main-panel'),workspace=panel?.closest('.workspace');if(!sheet||!panel)return;
    const rect=panel.getBoundingClientRect(),top=Math.max(0,rect.top),workspaceRect=workspace?.getBoundingClientRect?.(),available=Math.max(360,Math.floor(workspaceRect?workspaceRect.bottom-rect.top-12:window.innerHeight-top-8));
    panel.style.setProperty('--panel-height',available+'px');
    // --panel-height is the shared bottom boundary for both columns. The plot
    // occupies the grid space left below its guide/toolbar, while the linked
    // spreadsheet spans both rows, so their lower borders stay exactly level.
    sheet.style.height='';sheet.style.maxHeight='';
    const frame=currentSpecializedFrame();if(frame)frame.style.height='';
    requestAnimationFrame(()=>{if(state.figure)safeStudioResize();});
  }
  function sheetPageSizeFor(totalRows) {
    const mode=$('sheetPageSize')?.value||'100';
    if(mode==='all')return Math.max(1,Math.min(1000,totalRows||1));
    if(mode==='custom')return Math.max(1,Math.min(100000,Math.trunc(Number($('sheetCustomPageSize')?.value)||1000)));
    return Math.max(1,Math.trunc(Number(mode)||100));
  }
  function updateSheetPageSizeControls() {
    const custom=$('sheetPageSize')?.value==='custom',label=$('sheetCustomPageSizeLabel');if(label)label.hidden=!custom;
  }
  function memberAnnotation(gene){
    const raw=state.memberAnnotations?.[String(gene||'')]||{};
    return {function:String(raw.function||''),protein:String(raw.protein||''),log2FoldChange:String(raw.log2FoldChange||''),pvalue:String(raw.pvalue||''),padj:String(raw.padj||''),contig:String(raw.contig||''),start:String(raw.start||''),end:String(raw.end||''),strand:String(raw.strand||''),bp_annotations:String(raw.bp_annotations||''),mf_annotations:String(raw.mf_annotations||''),cc_annotations:String(raw.cc_annotations||''),significant_terms:String(raw.significant_terms||'')};
  }
  function readableFunction(value){const text=String(value??'').trim();return text&&!['nan','none','na','null'].includes(text.toLowerCase())?text:'';}
  function networkFunctionForGene(gene,row={},prefix=''){
    const directNames=prefix?[`${prefix}_function`,`${prefix}_product`,`${prefix}_protein_name`]:['gene_function','protein_name','product','function'];
    for(const name of directNames){const value=readableFunction(row?.[name]);if(value)return value;}
    const rowGene=String(row?.gene_id??row?.node??row?.id??'').trim();
    if(!prefix&&rowGene&&rowGene===String(gene??'').trim())for(const name of ['gene_function','protein_name','product','function']){const value=readableFunction(row?.[name]);if(value)return value;}
    return readableFunction(memberAnnotation(gene).function);
  }
  function genericFunctionalNetworkActive(){return ['enrichment','network','combined'].includes(moduleName)&&$('plotType')?.value==='Network'&&!specializedActive();}
  function networkVirtualColumns(){
    if(!['enrichment','network','combined'].includes(moduleName)||$('plotType')?.value!=='Network')return [];
    const names=new Set((state.columns||[]).map(column=>String(column.name).toLowerCase())),source=(state.columns||[]).find(column=>/^(source|regulator|from)$/i.test(column.name))?.name,target=(state.columns||[]).find(column=>/^(target|to)$/i.test(column.name))?.name,node=(state.columns||[]).find(column=>/^(gene[_ ]?id|node|id)$/i.test(column.name))?.name,columns=[];
    if(source&&!names.has('source_function'))columns.push({name:'source_function',virtual:true,value:row=>networkFunctionForGene(row?.[source],row,'source')});
    if(target&&!names.has('target_function'))columns.push({name:'target_function',virtual:true,value:row=>networkFunctionForGene(row?.[target],row,'target')});
    if(!source&&!target&&node&&!names.has('function'))columns.push({name:'function',virtual:true,value:row=>networkFunctionForGene(row?.[node],row)});
    return columns;
  }
  function linkedSheetColumns(){
    let columns=sheetColumns();
    const virtual=networkVirtualColumns();
    if(enrichmentTermPlotActive()){
      const significance={name:'Significance',virtual:true,value:enrichmentSignificanceForRow},padjIndex=columns.findIndex(column=>column.name===enrichmentAdjustedPColumn());
      if(padjIndex>=0)columns=[...columns.slice(0,padjIndex+1),significance,...columns.slice(padjIndex+1)];else columns=[...columns,significance];
    }
    return [...columns,...virtual];
  }
  function linkedSheetValue(row,column){return column?.virtual&&typeof column.value==='function'?column.value(row):displayedValue(row,column?.name);}
  function rowGeneAnnotations(rowIndices){
    const identity=identityColumn(),names=(state.columns||[]).map(column=>String(column.name||''));if(!identity)return {};
    // The workbook's literal `product` field is authoritative. Only use the
    // broader aliases when that exact column is absent from the selected sheet.
    const productColumn=names.find(name=>name==='gene_function')||names.find(name=>name==='product')||names.find(name=>name.toLowerCase()==='product')||names.find(name=>/^(protein[ _]?name|function|description|annotation)$/i.test(name));
    const proteinColumn=names.find(name=>/^(protein[ _]?(accession|id)|accession)$/i.test(name));
    const annotations={};
    unique(rowIndices||[]).forEach(index=>{const row=state.rows[index],gene=String(row?.[identity]??'').trim();if(!gene)return;const product=productColumn?String(row?.[productColumn]??'').trim():'',protein=proteinColumn?String(row?.[proteinColumn]??'').trim():'';annotations[gene]={product,function:product,protein};});
    return annotations;
  }
  function postDEAnnotationsToSpecialized(frame=currentSpecializedFrame()){
    if(!['de','combined','enrichment','network'].includes(moduleName)||!frame||frame.hidden||!frame.contentWindow)return false;
    const annotations=moduleName==='de'?{...state.memberAnnotations,...rowGeneAnnotations(state.rows.map((_row,index)=>index))}:{...state.memberAnnotations};
    frame.contentWindow.postMessage({type:'bra-gene-annotations',annotations,replace:true,tableKey:String(state.table?.key||state.table?.sheet_name||'')},'*');
    return true;
  }
  function memberGenesForSearch(selection,genes,query){
    if(!query||String(selection.label||'').toLowerCase().includes(query)||String(selection.term_id||'').toLowerCase().includes(query))return genes;
    return genes.filter((gene,index)=>[gene,index,...Object.values(memberAnnotation(gene))].some(value=>String(value??'').toLowerCase().includes(query)));
  }
  function binaryCutColumns(sel){return sel.kind==='diagnostics'?['Stage','Status','Details','Evidence']:sel.kind==='gsea'?['term_id','Description','ES','NES','pvalue','p.adjust','membership']:['term_id','Description','ontology','cluster','p.adjust','metric','membership'];}
  function binaryCutRows(sel){const columns=binaryCutColumns(sel),query=$('sheetSearch').value.trim().toLowerCase();return {columns,rows:(sel.termRows||[]).filter(row=>!query||columns.some(key=>String(row[key]??'').toLowerCase().includes(query)))};}
  function renderMemberSpreadsheet() {
    const sel=state.memberSelection;if(!sel)return false;
    if(sel.termRows)return renderBinaryCutSpreadsheet(sel);
    const query=$('sheetSearch').value.trim().toLowerCase(),genes=sel.genes||[];
    const matching=memberGenesForSearch(sel,genes,query);
    const pageSize=sheetPageSizeFor(matching.length),pages=Math.max(1,Math.ceil(matching.length/pageSize));if(sel.focusGene){const index=matching.indexOf(sel.focusGene);if(index>=0)state.sheetPage=Math.floor(index/pageSize);}state.sheetPage=Math.max(0,Math.min(state.sheetPage,pages-1));const start=state.sheetPage*pageSize,page=matching.slice(start,start+pageSize).map(gene=>({gene,...memberAnnotation(gene)}));
    const statisticalContext=sel.significance?` · Adjusted p: ${sel.padj===null||sel.padj===undefined?'NA':compactPlotNumber(sel.padj)} · ${sel.significance}`:'';$('linkedSheetTitle').textContent=`Member genes / proteins · ${sel.term_id?sel.term_id+' · ':''}${sel.label||sel.term_id||'selection'}${statisticalContext}`;$('sheetBackToResults').hidden=false;
    const cellular=specializedFilename()==='go_cellular_component_interactive.html',cell=(value,klass='')=>`<td${klass?` class="${klass}"`:''} title="${esc(value||'')}">${esc(value||'')}</td>`;
    if(cellular){
      $('linkedTable').innerHTML=`<thead><tr><th>#</th><th>Gene ID</th><th>Gene function</th><th>log₂ fold change</th><th>p-value</th><th>Adjusted p-value</th><th>Chromosome / contig</th><th>Start</th><th>End</th><th>Strand</th><th>Protein accession</th><th>BP annotations</th><th>MF annotations</th><th>CC annotations</th><th>Significant enriched terms</th><th>Selected cellular component</th></tr></thead><tbody>${page.map((d,i)=>`<tr data-member-gene="${esc(d.gene)}"><td>${start+i+1}</td>${cell(d.gene,'identity-cell')}${cell(d.function,'function-cell')}${cell(d.log2FoldChange)}${cell(d.pvalue)}${cell(d.padj)}${cell(d.contig)}${cell(d.start)}${cell(d.end)}${cell(d.strand)}${cell(d.protein,'member-protein-cell')}${cell(d.bp_annotations)}${cell(d.mf_annotations)}${cell(d.cc_annotations)}${cell(d.significant_terms,'function-cell')}${cell(sel.label||sel.term_id||'')}</tr>`).join('')}</tbody>`;
    }else{
      $('linkedTable').innerHTML=`<thead><tr><th>#</th><th>Gene / protein ID</th><th>Gene function</th><th>Protein accession</th><th>Selected term / component</th><th>Term / component ID</th></tr></thead><tbody>${page.map((d,i)=>`<tr data-member-gene="${esc(d.gene)}"><td>${start+i+1}</td>${cell(d.gene,'identity-cell')}${cell(d.function,'function-cell')}${cell(d.protein,'member-protein-cell')}${cell(sel.label||'')}${cell(sel.term_id||'')}</tr>`).join('')}</tbody>`;
    }
    $('linkedTable').querySelectorAll('tbody tr[data-member-gene]').forEach(row=>row.addEventListener('click',()=>{const gene=row.dataset.memberGene||'',alreadySelected=row.classList.contains('selected-row');$('linkedTable').querySelectorAll('tbody tr').forEach(x=>x.classList.remove('selected-row'));if(alreadySelected){sendSpecializedCommand('clearSelection');$('plotMessage').textContent='Cleared the selected gene; the member list remains open.';return;}row.classList.add('selected-row');const frame=currentSpecializedFrame();if(frame&&!frame.hidden&&frame.contentWindow)frame.contentWindow.postMessage({type:'bra-highlight-gene',gene},'*');}));
    if(sel.focusGene){const focused=$('linkedTable').querySelector('tr[data-member-gene="'+CSS.escape(sel.focusGene)+'"]');focused?.classList.add('selected-row');focused?.scrollIntoView({block:'nearest'});delete sel.focusGene;}
    $('sheetPageSummary').textContent=matching.length?`Genes/proteins ${start+1}–${Math.min(start+pageSize,matching.length)} of ${matching.length.toLocaleString()} · Page ${state.sheetPage+1} of ${pages}`:'No member genes/proteins were available for this item.';
    $('sheetJumpRow').max=Math.max(1,matching.length);$('sheetJumpPage').max=Math.max(1,pages);$('sheetPrevious').disabled=state.sheetPage<=0;$('sheetNext').disabled=state.sheetPage>=pages-1;requestAnimationFrame(fitLinkedSheetToViewport);return true;
  }
  function renderBinaryCutSpreadsheet(sel){
    const {columns,rows}=binaryCutRows(sel),size=sheetPageSizeFor(rows.length),pages=Math.max(1,Math.ceil(rows.length/size));state.sheetPage=Math.max(0,Math.min(state.sheetPage,pages-1));const start=state.sheetPage*size;
    $('linkedSheetTitle').textContent=(sel.kind==='diagnostics'?'Run Evidence':sel.kind==='gsea'?'GSEA gene sets':'GO binary-cut terms')+' · '+sel.label;$('sheetBackToResults').hidden=false;
    $('linkedTable').innerHTML='<thead><tr>'+columns.map(key=>'<th>'+esc(key)+'</th>').join('')+'</tr></thead><tbody>'+rows.slice(start,start+size).map((row,index)=>'<tr data-term-row-index="'+(start+index)+'" data-term-id="'+esc(row.term_id)+'">'+columns.map(key=>'<td title="'+esc(row[key]??'')+'">'+esc(row[key]??'')+'</td>').join('')+'</tr>').join('')+'</tbody>';
    $('linkedTable').querySelectorAll('[data-term-id]').forEach(row=>row.addEventListener('click',()=>{$('linkedTable').querySelectorAll('tr.selected-row').forEach(item=>item.classList.remove('selected-row'));row.classList.add('selected-row');currentSpecializedFrame()?.contentWindow?.postMessage({type:'bra-highlight-term',term:row.dataset.termId},'*');const term=rows.find(item=>item.term_id===row.dataset.termId);if(sel.kind==='gsea'&&term?.genes?.length)showSpecializedMembers({term_id:term.term_id,label:term.Description,genes:term.genes});}));
    $('sheetPageSummary').textContent=rows.length?`${sel.kind==='diagnostics'?'Records':'Terms'} ${start+1}–${Math.min(start+size,rows.length)} of ${rows.length} · Page ${state.sheetPage+1} of ${pages}`:'No clustered terms for this ontology; inspect its status.';$('sheetJumpRow').max=Math.max(1,rows.length);$('sheetJumpPage').max=pages;$('sheetPrevious').disabled=state.sheetPage<=0;$('sheetNext').disabled=state.sheetPage>=pages-1;requestAnimationFrame(fitLinkedSheetToViewport);if(Number.isInteger(sel.focusRowOffset)){const target=$('linkedTable').querySelector('tr[data-term-row-index="'+sel.focusRowOffset+'"]');if(target){target.classList.add('selected-row');target.scrollIntoView({block:'nearest'});}delete sel.focusRowOffset;}return true;
  }
  function postDEGenesToSpecialized(rowIndices) {
    if(!specializedActive()||(moduleName!=='de'&&!/kegg[_ ]pathway[_ ]maps/i.test(currentSpecializedFrame()?.src||'')))return false;
    const identity=identityColumn(),genes=identity?unique((rowIndices||[]).map(index=>String(state.rows[index]?.[identity]??'').trim()).filter(Boolean)):[];
    const frame=currentSpecializedFrame();if(!genes.length||!frame||frame.hidden||!frame.contentWindow)return false;
    frame.contentWindow.postMessage({type:'bra-highlight-genes',genes,annotations:rowGeneAnnotations(rowIndices)},'*');
    return true;
  }
  function postRowsToSpecialized(rowIndices){
    if(!specializedActive())return false;
    if(deDiagnosticSheetName())return false;
    if(moduleName==='de'||/kegg[_ ]pathway[_ ]maps/i.test(currentSpecializedFrame()?.src||''))return postDEGenesToSpecialized(rowIndices);
    const frame=currentSpecializedFrame();if(!frame||frame.hidden||!frame.contentWindow)return false;
    const names=(state.columns||[]).map(column=>String(column.name||'')),find=pattern=>names.find(name=>pattern.test(name)),geneColumn=find(/^(gene([ _]?id)?|node|id)$/i),sourceColumn=find(/^(source|regulator|from)$/i),targetColumn=find(/^(target|to)$/i),termColumn=find(/^(category[_ ]?id|term[_ ]?id|go[_ ]?id|pathway[_ ]?id|ID)$/i),genes=unique((rowIndices||[]).flatMap(index=>{const row=state.rows[index]||{};return [geneColumn?row[geneColumn]:'',sourceColumn?row[sourceColumn]:'',targetColumn?row[targetColumn]:''];}).map(value=>String(value??'').trim()).filter(Boolean)),terms=unique((rowIndices||[]).map(index=>termColumn?String(state.rows[index]?.[termColumn]??'').trim():'').filter(Boolean));
    if(specializedFilename()==='gsea_term_profiles_interactive.html'&&terms.length){frame.contentWindow.postMessage({type:'bra-highlight-term',term:terms[0],terms},'*');return true;}
    let sent=false;if(genes.length){frame.contentWindow.postMessage({type:'bra-highlight-genes',genes,annotations:rowGeneAnnotations(rowIndices)},'*');sent=true;}if(terms.length){frame.contentWindow.postMessage({type:'bra-highlight-term',term:terms[0],terms},'*');sent=true;}return sent;
  }
  function showSpecializedMembers(payload,sourceWindow=null){
    if(Array.isArray(payload?.term_rows)){state.memberSelection={label:String(payload.label||'Selected GSEA gene sets'),termRows:payload.term_rows.filter(row=>row&&typeof row==='object'),kind:payload.kind==='diagnostics'?'diagnostics':'gsea'};state.sheetPage=0;$('sheetSearch').value='';renderLinkedSpreadsheet();return;}
    if(payload?.annotations&&typeof payload.annotations==='object'){state.memberAnnotations=state.memberAnnotations||{};for(const[gene,annotation]of Object.entries(payload.annotations)){if(!annotation||typeof annotation!=='object')continue;state.memberAnnotations[gene]={...state.memberAnnotations[gene],...Object.fromEntries(Object.entries(annotation).filter(([,value])=>typeof value==='string'&&value.trim()))};}}
    const termId=String(payload?.term_id||''),splitGenes=value=>String(value??'').split(/[\/;,|]+/).map(x=>x.trim()).filter(Boolean);let genes=unique((Array.isArray(payload?.genes)?payload.genes:[]).map(x=>String(x||'').trim()).filter(Boolean));
    // DE figures and the spreadsheet are two views of the same annotated gene
    // table. Never replace that table with the enrichment-style member sheet,
    // because doing so drops product/function columns.
    if(moduleName==='de'){
      const identity=identityColumn(),wanted=new Set((genes.length?genes:[termId]).map(value=>String(value||'').trim()).filter(Boolean));
      const hits=identity?state.rows.map((row,index)=>wanted.has(String(row?.[identity]??'').trim())?index:null).filter(Number.isInteger):[];
      if(payload?.region_selection===true||hits.length>1){showRowSubset(hits,String(payload?.label||termId||'Selected plot group'));$('plotMessage').textContent=`Showing only the ${hits.length} annotated DE genes selected by this plot element.`;}
      else if(hits.length){state.rowSubset=null;selectSpreadsheetRows(hits,{reveal:true,focusPlot:false,syncSpecialized:false});$('plotMessage').textContent='Selected the annotated DE gene row from the analysis plot.';}
      else{$('sheetPageSummary').textContent='The selected gene is not present in the currently chosen DE result sheet. Choose its contrast table and try again.';}
      if(hits.length&&sourceWindow){const annotations=rowGeneAnnotations(hits);try{sourceWindow.postMessage({type:'bra-gene-annotations',annotations},'*');}catch(_err){}}
      return;
    }
    /* Older/sparse result tables may omit point customdata. Recover members from
       the linked enrichment row so clicking a biological mark still opens its
       genes instead of silently doing nothing. */
    const idColumn=(state.columns.find(c=>/^(id|category[_ ]?id|term[_ ]?id|go[_ ]?id|pathway(?:[_ ]?id)?)$/i.test(c.name))||{}).name,directCategoryRow=specializedFilename()==='go_annotation_landscape_interactive.html';
    const matchingRows=termId&&idColumn?state.rows.map((item,index)=>String(item?.[idColumn]??'')===termId?index:null).filter(Number.isInteger):[];
    if(!genes.length&&termId){const geneColumn=(state.columns.find(c=>/^(geneid|gene[_ ]?id|genes|leadingedge|leading[_ ]edge|core[_ ]enrichment)$/i.test(String(c.name).replace(/[ .-]+/g,'')))||state.columns.find(c=>/gene|leading|core/i.test(c.name)))?.name;if(geneColumn&&matchingRows.length)genes=unique(matchingRows.flatMap(index=>splitGenes(state.rows[index]?.[geneColumn])));}
    if(!genes.length&&directCategoryRow&&matchingRows.length){selectSpreadsheetRows(matchingRows,{reveal:true,focusPlot:false,syncSpecialized:false});$('plotMessage').textContent='Selected the matching functional category row from the analysis plot.';return;}
    const catalog=state.enrichmentTermCatalog.find(item=>String(item?.id||'')===termId)||{},sourceRow=matchingRows.length?state.rows[matchingRows[0]]:null,padjColumn=enrichmentAdjustedPColumn(),padj=catalog.padj??(sourceRow&&padjColumn?numeric(sourceRow[padjColumn]):null),significance=catalog.significance||(padj===null?'Not available':padj<=Number(state.enrichmentTermCutoff||.05)?'Significant':'Not significant');
    state.memberSelection={label:String(payload?.label||termId||'Selected item'),term_id:termId,genes,padj,significance,focusGene:genes.includes(payload?.focus_gene)?payload.focus_gene:''};state.memberReturnTerm=state.memberSelection.term_id;state.sheetPage=0;$('sheetSearch').value='';renderLinkedSpreadsheet();
  }
  function showRowSubset(rowIndices,label='Selected plot group'){
    const indices=unique((rowIndices||[]).filter(index=>Number.isInteger(index)&&index>=0&&index<state.rows.length));
    state.memberSelection=null;state.memberReturnTerm='';state.rowSubset={indices,label:String(label||'Selected plot group')};state.selectedRows=new Set(indices);state.activeRow=indices[0];state.sheetSelectionAnchor=indices[0];state.sheetPage=0;$('sheetSearch').value='';renderLinkedSpreadsheet();
  }
  function keggTableBySheet(sheetName){
    const wanted=String(sheetName||'').trim().toLowerCase(),normalized=value=>String(value||'').trim().toLowerCase().replace(/\s+/g,' ');
    return state.tables.find(table=>normalized(table.sheet_name)===wanted)||state.tables.find(table=>normalized(table.label).includes(wanted));
  }
  function keggMatchedTable(){return keggTableBySheet('KEGG matched pathways');}
  function keggSheetActive(source){
    const frame=currentSpecializedFrame();
    return specializedActive()&&specializedFilename()==='kegg_pathway_maps_interactive.html'&&frame?.isConnected&&frame.dataset.src===selectedAnalysisValues()[0]&&frame.contentWindow===source;
  }
  function leaveKeggContext(){
    const matchedKey=keggMatchedTable()?.key,wasKegg=Boolean(state.keggContext||matchedKey&&(state.loadedTableKey===matchedKey||$('tableSelect').value===matchedKey));
    state.keggContext=null;state.keggRevision=0;state.keggSheetEpoch=(state.keggSheetEpoch||0)+1;state.tableLoadEpoch=(state.tableLoadEpoch||0)+1;
    state.deDownstreamGenes=null;state.deRegionalOrder=null;state.genomeRegionAnchor=null;
    state.rowSubset=null;state.memberSelection=null;state.memberReturnTerm='';state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;
    if(wasKegg){state.sheetPage=0;state.sheetSort=null;state.sheetSortDirection=1;$('sheetSearch').value='';}
  }
  function dePrimaryTable(contrast=''){
    const normalized=value=>String(value||'').trim().toLowerCase().replace(/^de\s+/,'').replace(/\s+/g,' '),wanted=normalized(contrast);
    const matched=wanted?state.contrastTables.find(table=>normalized(table.contrast||table.sheet_name||table.label)===wanted):null;
    if(matched)return matched;
    const active=state.contrastTables.find(table=>table.key===(state.contrastTableKey||$('contrastSelect')?.value));
    if(active)return active;
    return keggTableBySheet('Differential expression')||state.contrastTables[0]||null;
  }
  function keggRowGene(row){for(const key of ['gene_id','GeneID','gene','locus_tag']){const value=String(row?.[key]??'').trim();if(value)return value;}const identity=identityColumn();return identity?String(row?.[identity]??'').trim():'';}
  function keggMetaSignificant(meta){return meta?.significant===true||['true','1','yes'].includes(String(meta?.significant??'').toLowerCase());}
  function keggMetaRegulation(meta){const value=String(meta?.regulation||'').trim().toLowerCase();return value.startsWith('up')?'up':value.startsWith('down')?'down':'';}
  function applyKeggSheetSelection(geneIds=[],nodeIds=[],subset=false){
    const context=state.keggContext;if(!context||!keggSheetActive(currentSpecializedFrame()?.contentWindow))return;
    const wantedGenes=new Set((geneIds||[]).map(String)),filter=$('keggSidebarRegulation')?.value||'all';
    const indices=state.rows.map((row,index)=>{
      if(context.overview)return !context.contrast||String(row.contrast||'')===context.contrast?index:null;
      const gene=keggRowGene(row),meta=context.geneMeta.get(gene);if(!gene||!context.pathwayGenes.has(gene))return null;
      if(filter==='significant'&&!keggMetaSignificant(meta))return null;
      if(filter==='up'&&keggMetaRegulation(meta)!=='up'||filter==='down'&&keggMetaRegulation(meta)!=='down')return null;
      if(subset&&wantedGenes.size&&!wantedGenes.has(gene))return null;
      return index;
    }).filter(Number.isInteger);
    context.nodeSubset=Boolean(subset)&&!context.overview;state.memberSelection=null;state.memberReturnTerm='';state.rowSubset={indices,label:context.overview?`Matched pathways · ${context.contrast}`:`${context.currentName||context.pathwayId} · ${context.contrast}${subset?' · selected node':''}`};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;$('sheetSearch').value='';renderLinkedSpreadsheet();
  }
  async function syncKeggSheet(payload,source){
    if(!keggSheetActive(source))return;
    if(payload.type==='bra-kegg-ready'){state.keggRevision=0;state.keggContext=null;}
    const revision=Number(payload.revision)||0;if(revision&&revision<Number(state.keggRevision||0))return;if(revision)state.keggRevision=revision;
    const overview=Boolean(payload.overview),pathwayId=String(payload.pathwayId||''),currentName=String(payload.currentName||pathwayId),contrast=String(payload.contrast||''),geneRows=Array.isArray(payload.gene_rows)?payload.gene_rows:[],table=overview?keggMatchedTable():dePrimaryTable(contrast);if(!table||!pathwayId)return;
    const pathwayGenes=new Set(geneRows.map(row=>String(row?.gene_id||'').trim()).filter(Boolean)),geneMeta=new Map(geneRows.map(row=>[String(row?.gene_id||'').trim(),{regulation:row?.regulation||'',significant:row?.significant}])),membershipKey=[...pathwayGenes].sort().join('\u0000');
    const previous=state.keggContext,contextChanged=previous?.pathwayId!==pathwayId||previous?.currentName!==currentName||previous?.contrast!==contrast||previous?.overview!==overview||previous?.membershipKey!==membershipKey,tableChanged=$('tableSelect').value!==table.key||state.loadedTableKey!==table.key;
    if(!contextChanged&&!tableChanged)return;
    const epoch=(state.keggSheetEpoch||0)+1;state.keggSheetEpoch=epoch;state.keggContext={pathwayId,currentName,contrast,overview,nodeSubset:false};
    Object.assign(state.keggContext,{pathwayGenes,geneMeta,membershipKey});
    const isCurrent=()=>epoch===state.keggSheetEpoch&&keggSheetActive(source);
    if($('tableSelect').value!==table.key||state.loadedTableKey!==table.key){$('tableSelect').value=table.key;await loadTable({isCurrent});if(!isCurrent())return;}
    if(overview&&Array.isArray(payload.matched_rows)){state.rows=payload.matched_rows;state.table={...state.table,rows:state.rows};state.rowIndex=new WeakMap();state.rows.forEach((row,index)=>state.rowIndex.set(row,index));}
    if(contextChanged)$('keggSidebarRegulation').value='all';
    applyKeggSheetSelection();
  }
  function rerenderClearedBakedSelection(type){
    if(specializedActive()||!['Genome region','Circos'].includes(type))return false;
    const graph=$('plot'),updates={};for(const axis of ['xaxis','yaxis']){const range=graph?._fullLayout?.[axis]?.range;if(Array.isArray(range)&&range.length===2&&range.every(value=>numeric(value)!==null))updates[axis+'.range']=range.map(Number);}
    if(type==='Genome region'&&Array.isArray(updates['xaxis.range'])){state.genomeRegionViewRange=[...updates['xaxis.range']];state.genomeRegionLockedSpan=Math.max(Number.EPSILON,Math.abs(updates['xaxis.range'][1]-updates['xaxis.range'][0]));}
    state.pendingBakedSelectionView={type,updates};renderPlot();return true;
  }
  function restorePendingBakedSelectionView(type){
    const pending=state.pendingBakedSelectionView;if(!pending)return;state.pendingBakedSelectionView=null;if(pending.type!==type)return;if(Object.keys(pending.updates||{}).length)try{Plotly.relayout('plot',pending.updates);}catch(_err){}
  }
  function restoreOverallResults(){
    if(/^(gene|region(?:-heat|-coverage|-expression)?)$/.test(deEvidenceKey())&&state.activeRow!==null){
      selectSpreadsheetRows([],{focusPlot:true});return;
    }
    const type=$('plotType')?.value||'',hadSelection=Boolean(state.memberSelection||state.rowSubset||state.selectedRows.size);state.memberSelection=null;state.memberReturnTerm='';state.rowSubset=null;state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;$('sheetSearch').value='';if(state.keggContext&&specializedFilename()==='kegg_pathway_maps_interactive.html')applyKeggSheetSelection();else if(!restoreVisibleEnrichmentTerms()&&!restoreCellularBaseSubset()){$('linkedSheetTitle').textContent='Linked Excel spreadsheet';$('sheetBackToResults').hidden=true;renderLinkedSpreadsheet();}if(!hadSelection||!rerenderClearedBakedSelection(type))clearPlotSelection();sendSpecializedCommand('clearSelection');
  }
  function restoreEnrichmentResults(){
    restoreOverallResults();
  }
  function renderLinkedSpreadsheet(revealIndex=null) {
    if(state.memberSelection)return renderMemberSpreadsheet();
    $('linkedSheetTitle').textContent=feGeneMode()&&functionalExploreActive()?'DE Genes · '+comparisonCaption(feContext().contrast):state.keggContext?.overview?'KEGG matched pathways':state.keggContext&&state.rowSubset?`DE genes · ${state.rowSubset.label}`:state.rowSubset?.specializedVisibleTerms?state.rowSubset.label:state.rowSubset?.cellularBaseSubset?state.rowSubset.label:state.rowSubset?`Selected rows · ${state.rowSubset.label}`:'Linked Excel spreadsheet';$('sheetBackToResults').hidden=!state.rowSubset||Boolean(state.rowSubset?.specializedVisibleTerms)||Boolean(state.rowSubset?.cellularBaseSubset)||Boolean(state.keggContext&&!state.keggContext.nodeSubset);
    const indices=orderedSheetIndices(),pageSize=sheetPageSizeFor(indices.length);
    if(Number.isInteger(revealIndex)&&!indices.includes(revealIndex)){$('sheetSearch').value='';return renderLinkedSpreadsheet(revealIndex);}
    if(Number.isInteger(revealIndex)){const position=indices.indexOf(revealIndex);if(position>=0)state.sheetPage=Math.floor(position/pageSize);}
    const pages=Math.max(1,Math.ceil(indices.length/pageSize));state.sheetPage=Math.max(0,Math.min(state.sheetPage,pages-1));
    const baseStart=state.sheetPage*pageSize,baseEnd=Math.min(indices.length,baseStart+pageSize),related=index=>state.selectedRows.has(index)||state.deDownstreamGenes?.has(String(state.rows[index]?.gene_id));
    const before=indices.slice(baseStart,Math.min(baseEnd,baseStart+10)).some(related),after=indices.slice(Math.max(baseStart,baseEnd-10),baseEnd).some(related);
    const start=before?Math.max(0,baseStart-10):baseStart,end=after?Math.min(indices.length,baseEnd+10):baseEnd,page=indices.slice(start,end),identity=identityColumn(),displayColumns=linkedSheetColumns();
    $('linkedTable').innerHTML=`<thead><tr><th>#</th>${displayColumns.map(c=>`<th ${c.virtual?`data-column="${esc(c.name)}"`:`draggable="true" data-column="${esc(c.name)}"`} class="${state.sheetSort===c.name?'sorted':''}" title="${c.virtual?'Click: ascending → descending → original order.':'Click: ascending → descending → original order. Drag to rearrange columns.'}">${esc(c.name)}${state.sheetSort===c.name?(state.sheetSortDirection>0?' ▲':' ▼'):''}</th>`).join('')}</tr></thead><tbody>${page.map((index,pagePosition)=>{const row=state.rows[index],classes=(state.selectedRows.has(index)?(index===state.activeRow||$('plotType').value==='Circos'?'selected-row':'related-row'):'')+(state.deDownstreamGenes?.has(String(row.gene_id))?' de-downstream-row':'');return `<tr data-row-index="${index}" class="${classes}"><td>${start+pagePosition+1}</td>${displayColumns.map(c=>{const value=linkedSheetValue(row,c);return `<td class="${c.name===identity?'identity-cell':''}" title="${esc(value)}">${esc(value)}</td>`;}).join('')}</tr>`;}).join('')}</tbody>`;
    $('linkedTable').querySelectorAll('tbody tr').forEach(row=>row.addEventListener('click',event=>{
      const index=Number(row.dataset.rowIndex);let selected=[index];
      if(state.keggContext?.overview&&String(state.rows[index]?.pathway_id||'')){sendKeggControl('open',String(state.rows[index].pathway_id));return;}
      if(event.shiftKey){const displayed=orderedSheetIndices(),anchor=displayed.indexOf(state.sheetSelectionAnchor),clicked=displayed.indexOf(index);if(anchor>=0&&clicked>=0){const start=Math.min(anchor,clicked),end=Math.max(anchor,clicked);selected=displayed.slice(start,end+1);}else state.sheetSelectionAnchor=index;}
      else if(event.ctrlKey||event.metaKey){selected=[...state.selectedRows];const position=selected.indexOf(index);if(position>=0)selected.splice(position,1);else selected.push(index);}
      else if(state.selectedRows.size===1&&state.selectedRows.has(index))selected=[];
      if(!event.shiftKey)state.sheetSelectionAnchor=index;
      selectSpreadsheetRows(selected,{reveal:true,focusPlot:true,preserveAnchor:Boolean(event.shiftKey||event.ctrlKey||event.metaKey)});
    }));
    $('linkedTable').querySelectorAll('th[data-column]').forEach(th=>{
      th.addEventListener('dragstart',event=>{state.sheetDraggingColumn=th.dataset.column;th.classList.add('dragging');event.dataTransfer.effectAllowed='move';event.dataTransfer.setData('text/plain',th.dataset.column);});
      th.addEventListener('dragover',event=>{event.preventDefault();event.dataTransfer.dropEffect='move';th.classList.add('drag-over');});
      th.addEventListener('dragleave',()=>th.classList.remove('drag-over'));
      th.addEventListener('drop',event=>{event.preventDefault();const source=event.dataTransfer.getData('text/plain')||state.sheetDraggingColumn;th.classList.remove('drag-over');moveSheetColumn(source,th.dataset.column);});
      th.addEventListener('dragend',()=>{state.sheetDraggingColumn=null;document.querySelectorAll('#linkedTable th').forEach(x=>x.classList.remove('dragging','drag-over'));});
      th.addEventListener('click',()=>{if(state.sheetDraggingColumn)return;const name=th.dataset.column;if(state.sheetSort!==name){state.sheetSort=name;state.sheetSortDirection=1;}else if(state.sheetSortDirection===1){state.sheetSortDirection=-1;}else{state.sheetSort=null;state.sheetSortDirection=1;}state.sheetPage=0;renderLinkedSpreadsheet();});
    });
    const pageMode=$('sheetPageSize')?.value;$('sheetPageSummary').textContent=indices.length?(pageMode==='all'&&pages===1?`All ${indices.length.toLocaleString()} filtered row${indices.length===1?'':'s'}`:`Rows ${start+1}–${end} of ${indices.length.toLocaleString()} · Page ${state.sheetPage+1} of ${pages}${start!==baseStart||end!==baseEnd?' · includes adjacent rows':''}`):'No matching rows';
    $('sheetJumpRow').max=Math.max(1,indices.length);$('sheetJumpPage').max=Math.max(1,pages);
    $('sheetPrevious').disabled=state.sheetPage<=0;$('sheetNext').disabled=state.sheetPage>=pages-1;updateSelectionChip();
    requestAnimationFrame(fitLinkedSheetToViewport);
    if(Number.isInteger(revealIndex)){const selected=$(`linkedTable`).querySelector(`tr[data-row-index="${revealIndex}"]`),wrap=$('linkedTableWrap');if(selected&&wrap){requestAnimationFrame(()=>{const target=Math.max(0,selected.offsetTop-(wrap.clientHeight/2)+(selected.offsetHeight/2));wrap.scrollTo({top:target,behavior:'auto'});});}}
  }
  function xmlEscape(value){return String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&apos;'}[char]));}
  function excelXmlCell(value){const number=typeof value==='number'?value:Number.NaN,type=Number.isFinite(number)?'Number':'String',content=type==='Number'?String(number):xmlEscape(value);return `<Cell><Data ss:Type="${type}">${content}</Data></Cell>`;}
  function excelSafeName(value){return String(value||'Linked results').replace(/[\\/:*?\[\]]+/g,' ').replace(/\s+/g,' ').trim().slice(0,31)||'Linked results';}
  function exportLinkedSheetExcel(){
    let columns=[],rows=[],sheetName='Linked results';
    if(state.memberSelection){
      const sel=state.memberSelection,query=$('sheetSearch').value.trim().toLowerCase(),cellular=specializedFilename()==='go_cellular_component_interactive.html',genes=memberGenesForSearch(sel,sel.genes||[],query);
      if(sel.termRows){columns=sel.kind==='diagnostics'?['Stage','Status','Details','Evidence']:sel.kind==='gsea'?['term_id','Description','ES','NES','pvalue','p.adjust','membership']:['term_id','Description','ontology','cluster','p.adjust','metric','membership'];rows=sel.termRows.map(row=>columns.map(key=>row[key]??''));}
      else if(cellular){columns=['Gene ID','Gene function','log₂ fold change','p-value','Adjusted p-value','Chromosome / contig','Start','End','Strand','Protein accession','BP annotations','MF annotations','CC annotations','Significant enriched terms','Selected cellular component'];rows=genes.map(gene=>{const a=memberAnnotation(gene);return [gene,a.function,a.log2FoldChange,a.pvalue,a.padj,a.contig,a.start,a.end,a.strand,a.protein,a.bp_annotations,a.mf_annotations,a.cc_annotations,a.significant_terms,sel.label||sel.term_id||''];});}
      else{columns=['Gene / protein ID','Gene function','Protein accession','Selected term / component','Term / component ID'];rows=genes.map(gene=>{const annotation=memberAnnotation(gene);return [gene,annotation.function,annotation.protein,sel.label||'',sel.term_id||''];});}
      if(sel.termRows)rows=rows.filter(row=>!query||row.some(value=>String(value??'').toLowerCase().includes(query)));sheetName=sel.label||sel.term_id||'Member genes';
    }else{
      const displayColumns=linkedSheetColumns();columns=displayColumns.map(column=>column.name);rows=orderedSheetIndices().map(index=>displayColumns.map(column=>linkedSheetValue(state.rows[index],column)));sheetName=state.table?.label||$('tableSelect')?.selectedOptions?.[0]?.textContent||'Linked results';
    }
    const header=`<Row>${columns.map(excelXmlCell).join('')}</Row>`,body=rows.map(row=>`<Row>${row.map(excelXmlCell).join('')}</Row>`).join(''),name=excelSafeName(sheetName),xml=`<?xml version="1.0" encoding="UTF-8"?><?mso-application progid="Excel.Sheet"?><Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:x="urn:schemas-microsoft-com:office:excel" xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"><Worksheet ss:Name="${xmlEscape(name)}"><Table>${header}${body}</Table></Worksheet></Workbook>`;
    downloadBlob(new Blob([xml],{type:'application/vnd.ms-excel;charset=utf-8'}),name.replace(/\s+/g,'_')+'.xls');
  }
  function removeSelectionOverlay() {
    const graph=$('plot');if(!graph||!Array.isArray(graph.data))return Promise.resolve();
    const indices=[];graph.data.forEach((trace,index)=>{if(trace&&trace.meta==='__studio_selection_overlay__')indices.push(index);});
    if(indices.length)try{return Promise.resolve(Plotly.deleteTraces('plot',indices)).catch(()=>{});}catch(_err){}
    return Promise.resolve();
  }
  function clampStudioSelectionInfoToPlot() {
    if(!['enrichment','network','combined'].includes(moduleName)||$('plotType')?.value!=='Scatter')return Promise.resolve();
    const graph=$('plot'),annotations=Array.isArray(graph?.layout?.annotations)?graph.layout.annotations:[],annotationIndex=annotations.findIndex(item=>String(item?.name||'')==='BRA_STUDIO_SELECTION_INFO'),size=graph?._fullLayout?._size,graphRect=graph?.getBoundingClientRect?.();if(annotationIndex<0||!size||!graphRect||!(Number(size.w)>0)||!(Number(size.h)>0))return Promise.resolve();
    const groups=[...(graph.querySelectorAll?.('.infolayer .annotation')||[])],group=groups[annotationIndex]||graph.querySelector?.('.bra-selection-info-annotation'),box=group?.getBoundingClientRect?.();if(!box||!(box.width>0)||!(box.height>0))return Promise.resolve();
    const padding=5,plotRect={left:graphRect.left+Number(size.l||0)+padding,right:graphRect.left+Number(size.l||0)+Number(size.w)-padding,top:graphRect.top+Number(size.t||0)+padding,bottom:graphRect.top+Number(size.t||0)+Number(size.h)-padding};let dx=0,dy=0;
    if(box.width<=plotRect.right-plotRect.left){if(box.left<plotRect.left)dx=plotRect.left-box.left;else if(box.right>plotRect.right)dx=plotRect.right-box.right;}
    if(box.height<=plotRect.bottom-plotRect.top){if(box.top<plotRect.top)dy=plotRect.top-box.top;else if(box.bottom>plotRect.bottom)dy=plotRect.bottom-box.bottom;}
    if(Math.abs(dx)<.5&&Math.abs(dy)<.5)return Promise.resolve();const annotation=annotations[annotationIndex],x=Math.max(0,Math.min(1,Number(annotation.x)+dx/Number(size.w))),y=Math.max(0,Math.min(1,Number(annotation.y)-dy/Number(size.h))),update={};state.studioSelectionInfoPosition={x,y};update[`annotations[${annotationIndex}].x`]=x;update[`annotations[${annotationIndex}].y`]=y;try{return Promise.resolve(Plotly.relayout('plot',update)).catch(()=>{});}catch(_err){return Promise.resolve();}
  }
  function queueStudioSelectionInfoClamp(){const graph=$('plot');if(!graph)return;if(graph.__braSelectionInfoClampFrame)cancelAnimationFrame(graph.__braSelectionInfoClampFrame);graph.__braSelectionInfoClampFrame=requestAnimationFrame(()=>{graph.__braSelectionInfoClampFrame=0;clampStudioSelectionInfoToPlot();});}
  function markStudioSelectionInfo() {
    const graph=$('plot'),groups=[...(graph?.querySelectorAll?.('.infolayer .annotation')||[])],annotations=Array.isArray(graph?.layout?.annotations)?graph.layout.annotations:[];
    groups.forEach((group,index)=>{
      const annotation=annotations[Number(group.getAttribute('data-index')??index)];if((enhancedHistogramSupported()&&$('plotType').value==='Histogram'&&String(annotation?.name||'').startsWith('BRA_HISTOGRAM_'))||String(annotation?.name||'').startsWith('BRA_MEAN_'))group.querySelectorAll('text').forEach(text=>{text.style.setProperty('font-size',annotation.font.size+'px','important');text.style.setProperty('fill',annotation.font.color,'important');});
      const draggable=String(annotations[index]?.name||'')==='BRA_STUDIO_SELECTION_INFO';group.classList.toggle('bra-selection-info-annotation',draggable);
      if(!draggable||group.dataset.braSelectionDragBound==='yes')return;group.dataset.braSelectionDragBound='yes';
      group.addEventListener('pointerdown',event=>{
        if(event.button!==0)return;event.preventDefault();event.stopPropagation();suppressPlotDeselect();
        const annotation=(graph.layout.annotations||[]).find(item=>String(item?.name||'')==='BRA_STUDIO_SELECTION_INFO'),size=graph?._fullLayout?._size;if(!annotation||!size)return;group.classList.add('bra-selection-info-dragging');
        const startX=event.clientX,startY=event.clientY,originX=Number(annotation.x),originY=Number(annotation.y),width=Math.max(1,Number(size.w)||1),height=Math.max(1,Number(size.h)||1);
        const move=moveEvent=>{const x=Math.max(0,Math.min(1,originX+(moveEvent.clientX-startX)/width)),y=Math.max(0,Math.min(1,originY-(moveEvent.clientY-startY)/height)),annotationIndex=(graph.layout.annotations||[]).findIndex(item=>String(item?.name||'')==='BRA_STUDIO_SELECTION_INFO');if(annotationIndex<0)return;state.studioSelectionInfoPosition={x,y};const update={};update[`annotations[${annotationIndex}].x`]=x;update[`annotations[${annotationIndex}].y`]=y;try{Promise.resolve(Plotly.relayout('plot',update)).then(queueStudioSelectionInfoClamp);}catch(_err){}};
        const stop=()=>{group.classList.remove('bra-selection-info-dragging');window.removeEventListener('pointermove',move);window.removeEventListener('pointerup',stop);window.removeEventListener('pointercancel',stop);queueStudioSelectionInfoClamp();};window.addEventListener('pointermove',move);window.addEventListener('pointerup',stop);window.addEventListener('pointercancel',stop);
      });
    });
  }
  function removeStudioSelectionInfo({includeLabel=true}={}) {
    const graph=$('plot');if(!graph?.layout)return Promise.resolve();const annotations=(Array.isArray(graph.layout.annotations)?graph.layout.annotations:[]).filter(annotation=>String(annotation?.name||'')!=='BRA_STUDIO_SELECTION_INFO'&&(!includeLabel||String(annotation?.name||'')!=='BRA_STUDIO_SELECTION_LABEL')),shapes=(Array.isArray(graph.layout.shapes)?graph.layout.shapes:[]).filter(shape=>String(shape?.name||'')!=='BRA_STUDIO_SELECTION_INFO_POINTER');
    try{return Promise.resolve(Plotly.relayout('plot',{annotations,shapes})).then(()=>markStudioSelectionInfo()).catch(()=>{});}catch(_err){return Promise.resolve();}
  }
  function deStatusForRow(row) {
    const statusColumn=(state.columns||[]).find(column=>/^(status|direction|regulation)$/i.test(String(column.name||'')))?.name;if(statusColumn&&String(row?.[statusColumn]??'').trim())return String(row[statusColumn]);
    const foldColumn=(state.columns||[]).find(column=>isEffectColumn(column.name))?.name,pColumn=(state.columns||[]).find(column=>/^(padj|fdr|adj[._ ]?p([._ ]?val(ue)?)?|p\.adjust)$/i.test(String(column.name||'')))?.name,fold=numeric(row?.[foldColumn]),p=numeric(row?.[pColumn]),foldCutoff=Math.max(0,Number($('volcanoLfcCutoff')?.value)||1),pCutoff=Math.max(Number.MIN_VALUE,Number($('volcanoPCutoff')?.value)||.05);if(fold===null||p===null||p>pCutoff||Math.abs(fold)<foldCutoff)return 'Not significant';return fold>0?'Upregulated':'Downregulated';
  }
  function studioSelectionInfoAnnotation(reference,rowIndex) {
    if(deEvidenceKey()==='dispersion'){
      const graph=$('plot'),trace=graph?.data?.[reference?.curve],point=reference?.pointNumber;if(!trace||!Number.isInteger(point)||!$('autoSelectionInfo')?.checked)return null;
      const x=trace.x?.[point],y=trace.y?.[point],position=plotPointPaperPosition(graph,trace,x,y),size=graph._fullLayout._size,right=position.x<.55,above=position.y<.88,saved=state.studioSelectionInfoPosition;
      const panelX=saved?.x??position.x+(right?34:-34)/size.w,panelY=saved?.y??position.y+(above?34:-34)/size.h,gene=String(trace.text?.[point]||state.rows[rowIndex]?.gene_id||'');
      return {name:'BRA_STUDIO_SELECTION_INFO',x:panelX,y:panelY,xref:'paper',yref:'paper',text:'<b>'+esc(gene)+'</b><br>'+popupField('Mean expression',compactPlotNumber(x,5))+'<br>'+popupField('Tagwise dispersion',compactPlotNumber(y,5)),showarrow:false,xanchor:right?'left':'right',yanchor:above?'bottom':'top',align:'left',bgcolor:'rgba(255,255,255,.97)',bordercolor:'#6a8f7d',borderwidth:1.1,borderpad:6,font:{color:graphFont().color,size:12},captureevents:true};
    }

    const type=$('plotType')?.value;if(!['Volcano','Scatter','Dot plot','Line','Network'].includes(type)||!Number.isInteger(rowIndex)||!$('autoSelectionInfo')?.checked)return null;const graph=$('plot'),trace=graph?.data?.[reference?.curve],point=reference?.pointNumber;if(!trace||!Number.isInteger(point))return null;const x=trace.x?.[point],y=trace.y?.[point];if(x===undefined||y===undefined)return null;const row=state.rows[rowIndex],identity=identityColumn(),custom=Array.isArray(trace.customdata?.[point])?trace.customdata[point]:[],gene=type==='Network'?String(custom[0]??row?.[identity]??`Row ${rowIndex+1}`):String(row?.[identity]??`Row ${rowIndex+1}`),lines=[`<b>${wrapPlotHtml(gene,34,2)}</b>`];
    if(type==='Volcano'){
      const effectColumn=nativeEffectColumn(state.roles.x),pColumn=state.roles.y,analysisEffect=numeric(row?.[effectColumn]),rawP=numeric(row?.[pColumn]),status=String(custom[2]||deStatusForRow(row));
      lines.push(popupField(foldScaleLabel(),compactPlotNumber(x,5)),popupField('analysis log₂ FC',compactPlotNumber(analysisEffect,5)),popupField(`−log₁₀(${prettyAxisName(pColumn)})`,compactPlotNumber(y,5)),popupField(prettyAxisName(pColumn),compactPlotNumber(rawP,5)),popupField('status',esc(status)));
    }else if(type==='Network'){
      lines.push(popupField('Gene function',wrapPlotHtml(custom[1]||networkFunctionForGene(gene,row),42,4)),popupField('Module',wrapPlotHtml(custom[2]||row?.module||row?.module_id||'',28,2)),popupField('Degree',compactPlotNumber(custom[3],5)));
    }else if(moduleName==='de'){
      const xColumn=state.roles.x,yColumn=state.roles.y,pColumn=(state.columns||[]).find(column=>/^(padj|fdr|adj[._ ]?p([._ ]?val(ue)?)?|p\.adjust)$/i.test(String(column.name||'')))?.name;
      lines.push(popupField(prettyAxisName(xColumn),compactPlotNumber(x,5)),popupField(prettyAxisName(yColumn),compactPlotNumber(y,5)));if(pColumn&&!([xColumn,yColumn].includes(pColumn)))lines.push(popupField(prettyAxisName(pColumn),compactPlotNumber(row?.[pColumn],5)));lines.push(popupField('Status',esc(deStatusForRow(row))));
    }else if(['enrichment','network','combined'].includes(moduleName)){
      const names=(state.columns||[]).map(column=>String(column.name||'')),find=patterns=>names.find(name=>patterns.some(pattern=>pattern.test(name))),shown=new Set([state.roles.x,state.roles.y].filter(Boolean)),display=value=>numeric(value)===null?esc(String(value??'NA')):compactPlotNumber(value,5),add=(label,column,{wrap=false}={})=>{if(!column||shown.has(column))return;const value=String(row?.[column]??'').trim();if(!value)return;shown.add(column);lines.push(popupField(label,wrap?wrapPlotHtml(value,46,5):display(row?.[column])));};
      lines.push(popupField(prettyAxisName(state.roles.x),display(x)),popupField(prettyAxisName(state.roles.y),display(y)));
      add('Term / pathway',find([/^description$/i,/term[ _]?name/i,/pathway[ _]?name/i,/^term$/i]),{wrap:true});
      add('Term / pathway ID',find([/^(id|term[ _]?id|go[ _]?id|pathway[ _]?id)$/i]),{wrap:true});
      add('Genes',find([/^geneid$/i,/^gene[ _]?list$/i,/^genes$/i,/leading[ _]?edge/i,/core[ _]?enrichment/i]),{wrap:true});
      add('Number of genes',find([/^(count|significant[ _]?genes|mapped[ _]?genes|setsize|size)$/i]));
      add('Rich factor',find([/rich[ _]?factor/i,/gene[ _]?ratio[ _]?numeric/i]));
      add('Gene ratio',find([/^gene[ _]?ratio$/i]),{wrap:true});
      add('Adjusted p',find([/^p\.adjust$/i,/^padj$/i,/^fdr$/i,/^qvalue$/i,/adjusted[ _]?p/i]));
      add('p-value',find([/^pvalue$/i,/^p\.value$/i,/^p_value$/i]));
    }else{
      const display=value=>numeric(value)===null?esc(String(value??'NA')):compactPlotNumber(value,5);
      lines.push(popupField(prettyAxisName(state.roles.x),display(x)),popupField(prettyAxisName(state.roles.y),display(y)));
    }
    const pointPaper=plotPointPaperPosition(graph,trace,x,y),saved=state.studioSelectionInfoPosition,panelX=Number.isFinite(Number(saved?.x))?Number(saved.x):(pointPaper.x>.5?.38:.62),panelY=Number.isFinite(Number(saved?.y))?Number(saved.y):(pointPaper.y>.58?.08:.92);
    return {name:'BRA_STUDIO_SELECTION_INFO',x:panelX,y:panelY,xref:'paper',yref:'paper',text:lines.join('<br>'),showarrow:false,xanchor:panelX>pointPaper.x?'left':'right',yanchor:panelY>pointPaper.y?'top':'bottom',align:'left',bgcolor:'rgba(255,255,255,.97)',bordercolor:'#6a8f7d',borderwidth:1.1,borderpad:6,font:{color:graphFont().color,size:12},captureevents:true};
  }
  function plotPointPaperPosition(graph,trace,x,y) {
    const xAxis=graph?._fullLayout?.[trace?.xaxis==='x2'?'xaxis2':'xaxis'],yAxis=graph?._fullLayout?.[trace?.yaxis==='y2'?'yaxis2':'yaxis'],pixel=(axis,value)=>{try{return Number(axis?.d2p?.(value));}catch(_err){return NaN;}},paper=(axis,value,invert)=>{const domain=Array.isArray(axis?.domain)?axis.domain:[0,1],length=Math.max(1,Number(axis?._length)||1),position=pixel(axis,value),fraction=Number.isFinite(position)?Math.max(0,Math.min(1,position/length)):.5;return invert?domain[1]-fraction*(domain[1]-domain[0]):domain[0]+fraction*(domain[1]-domain[0]);};return {x:paper(xAxis,x,false),y:paper(yAxis,y,true)};
  }
  function localSelectionLabelPlacement(graph,trace,point) {
    const x=trace?.x?.[point],y=trace?.y?.[point],xAxis=graph?._fullLayout?.xaxis,yAxis=graph?._fullLayout?.yaxis,toPixel=(axis,value)=>{try{return Number(axis?.d2p?.(value));}catch(_err){return NaN;}},px=toPixel(xAxis,x),py=toPixel(yAxis,y),width=Math.max(1,Number(xAxis?._length)||1),height=Math.max(1,Number(yAxis?._length)||1);
    const candidates=[
      {xshift:28,yshift:28,xanchor:'left',yanchor:'bottom',box:[18,178,-64,-10]},
      {xshift:-28,yshift:28,xanchor:'right',yanchor:'bottom',box:[-178,-18,-64,-10]},
      {xshift:28,yshift:-28,xanchor:'left',yanchor:'top',box:[18,178,10,64]},
      {xshift:-28,yshift:-28,xanchor:'right',yanchor:'top',box:[-178,-18,10,64]},
    ];
    if(!Number.isFinite(px)||!Number.isFinite(py)){const {box:_box,...fallback}=candidates[0];return fallback;}
    const nearby=[];(graph?.data||[]).forEach(candidate=>{if(candidate?.meta==='__studio_selection_overlay__'||!Array.isArray(candidate?.x)||!Array.isArray(candidate?.y)||(candidate.xaxis||'x')!==(trace.xaxis||'x')||(candidate.yaxis||'y')!==(trace.yaxis||'y'))return;const stride=Math.max(1,Math.ceil(candidate.x.length/5000));for(let index=0;index<candidate.x.length;index+=stride){const qx=toPixel(xAxis,candidate.x[index]),qy=toPixel(yAxis,candidate.y[index]);if(Number.isFinite(qx)&&Number.isFinite(qy)&&Math.abs(qx-px)<190&&Math.abs(qy-py)<76)nearby.push([qx-px,qy-py]);}});
    const chosen=candidates.map(candidate=>{const [x0,x1,y0,y1]=candidate.box;let score=nearby.reduce((sum,[dx,dy])=>sum+(dx>=x0&&dx<=x1&&dy>=y0&&dy<=y1?1:0),0);const left=px+Math.min(x0,x1),right=px+Math.max(x0,x1),top=py+Math.min(y0,y1),bottom=py+Math.max(y0,y1);if(left<4)score+=(4-left)/8;if(right>width-4)score+=(right-width+4)/8;if(top<4)score+=(4-top)/8;if(bottom>height-4)score+=(bottom-height+4)/8;return {candidate,score};}).sort((a,b)=>a.score-b.score)[0].candidate,{box:_box,...placement}=chosen;return placement;
  }
  function studioSelectionLabelAnnotation(reference,rowIndex) {
    const type=$('plotType')?.value,graph=$('plot'),trace=graph?.data?.[reference?.curve],point=reference?.pointNumber,identity=identityColumn();if(!['Volcano','Scatter'].includes(type)||!Number.isInteger(rowIndex)||!trace||!Number.isInteger(point)||!identity)return null;const x=trace.x?.[point],y=trace.y?.[point],gene=String(state.rows[rowIndex]?.[identity]??'').trim();if(x===undefined||y===undefined||!gene)return null;const placement=localSelectionLabelPlacement(graph,trace,point);return {name:'BRA_STUDIO_SELECTION_LABEL',x,y,xref:trace.xaxis||'x',yref:trace.yaxis||'y',text:`<b>${esc(gene)}</b>`,showarrow:false,...placement,align:placement.xanchor==='right'?'right':'left',bgcolor:'rgba(255,255,255,.94)',bordercolor:'rgba(0,0,0,0)',borderwidth:0,borderpad:3,font:{color:'#1e2a22',size:13},captureevents:false};
  }
  function refreshStudioSelectionInfo() {
    const graph=$('plot'),selection=state.plotSelectionInfo;if(!graph?.layout)return Promise.resolve();const annotations=(Array.isArray(graph.layout.annotations)?graph.layout.annotations:[]).filter(annotation=>!['BRA_STUDIO_SELECTION_INFO','BRA_STUDIO_SELECTION_LABEL'].includes(String(annotation?.name||''))),shapes=(Array.isArray(graph.layout.shapes)?graph.layout.shapes:[]).filter(shape=>String(shape?.name||'')!=='BRA_STUDIO_SELECTION_INFO_POINTER'),label=selection?.showLocalLabel?studioSelectionLabelAnnotation(selection.reference,selection.rowIndex):null,annotation=selection?studioSelectionInfoAnnotation(selection.reference,selection.rowIndex):null;if(label)annotations.push(label);if(annotation)annotations.push(annotation);try{return Promise.resolve(Plotly.relayout('plot',{annotations,shapes})).then(()=>{markStudioSelectionInfo();queueStudioSelectionInfoClamp();}).catch(()=>{});}catch(_err){return Promise.resolve();}
  }
  function suppressPlotDeselect(delay=1200){state.plotDeselectSuppressedUntil=Math.max(Number(state.plotDeselectSuppressedUntil||0),Date.now()+delay);}
  function clearPlotSelection({preserveTransaction=false}={}) {
    if(!preserveTransaction)state.plotSelectionTransaction+=1;
    clearTimeout(state.plotHoverTimer);state.plotHoverTimer=null;
    suppressPlotDeselect();state.plotSelectionInfo=null;state.studioSelectionInfoPosition=null;const graph=$('plot'),jobs=[removeSelectionOverlay(),removeStudioSelectionInfo()],fastCircos=!deEvidenceKey()&&$('plotType')?.value==='Circos';
    // Circos can contain many SVG/WebGL traces. Its visible selection is the
    // final overlay ring, so clearing every trace's selectedpoints is wasted work.
    if(!fastCircos)(graph?.data||[]).forEach((trace,curve)=>{if(trace?.meta==='__studio_selection_overlay__'||!['scatter','scattergl','scatterpolar','bar','barpolar','violin'].includes(trace?.type))return;try{jobs.push(Promise.resolve(Plotly.restyle('plot',{selectedpoints:null},[curve])));}catch(_err){}});
    if($('plotType')?.value==='Bar')applyBarTickHighlight([]);
    try{Plotly.Fx.unhover('plot');}catch(_err){}
    return Promise.allSettled(jobs);
  }
  function resetSelectionForPlotChange({renderTable=true}={}){
    state.memberSelection=null;state.memberReturnTerm='';state.rowSubset=null;state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.plotSelectionInfo=null;state.studioSelectionInfoPosition=null;state.pendingBakedSelectionView=null;state.circosHoverRow=null;state.lastPlotDataClickAt=0;
    const cleanup=clearPlotSelection();sendSpecializedCommand('clearSelection');if(renderTable&&state.rows.length)renderLinkedSpreadsheet();return cleanup;
  }
  function applyBarTickHighlight(rowIndices){
    if(!state.figure||$('plotType')?.value!=='Bar')return;const orientation=$('barOrientation')?.value||'v',axis=orientation==='h'?'yaxis':'xaxis',values=[],selectedValues=new Set(),wanted=new Set(rowIndices||[]);
    (state.figure.data||[]).forEach((trace,curve)=>{if(trace?.type!=='bar')return;const categories=orientation==='h'?trace.y:trace.x;(categories||[]).forEach((value,point)=>{const text=String(value??'');if(!values.includes(text))values.push(text);const rows=pointLinks(curve,point);if(rows.some(row=>wanted.has(row)))selectedValues.add(text);});});
    if(!values.length)return;try{Plotly.relayout('plot',{[axis+'.tickmode']:'array',[axis+'.tickvals']:values,[axis+'.ticktext']:values.map(value=>selectedValues.has(value)?'<b>'+esc(value)+'</b>':value)});}catch(_err){}
  }
  function circosSelectionGeometry(graph){
    const tracks=graph.layout?.meta?.circos_tracks||[];if(!tracks.length)return null;
    const maximum=Math.max(...tracks.map(track=>track.outer)),outer=maximum+Math.max(.08,maximum*.025),inner=Math.max(.1,Math.min(...tracks.map(track=>track.inner))-.04),span=Math.abs(Number(graph._fullLayout?.xaxis?.range?.[1])-Number(graph._fullLayout?.xaxis?.range?.[0]))||2*outer;
    return {inner,outer,half:Math.max(.001,3*span/Math.max(1,graph._fullLayout?._size?.w||600)/outer)};
  }
  function circosSelectionRows(point){
    const graph=$('plot'),geometry=circosSelectionGeometry(graph);if(!geometry)return clickedPlotRows(point);
    const x=Number(point.x??point.data?.x?.[point.pointNumber]),y=Number(point.y??point.data?.y?.[point.pointNumber]),angle=Math.atan2(x,y);if(!Number.isFinite(angle))return clickedPlotRows(point);
    if(graph.__braCircosGenes?.source!==state.figure){
      const genes=new Map();
      for(const trace of graph.data)if(trace.name==='Circos gene hit targets')for(const custom of trace.customdata||[])if(custom?.[0]==='__studio_rows__'&&Number.isInteger(custom[1]))genes.set(custom[1],circosDisplayAngle(custom[12])*Math.PI/180);
      graph.__braCircosGenes={source:state.figure,genes};
    }
    const covered=[...graph.__braCircosGenes.genes].filter(([_row,a])=>Math.abs(Math.atan2(Math.sin(a-angle),Math.cos(a-angle)))<=geometry.half+1e-12).map(([row])=>row),rows=unique([...clickedPlotRows(point),...covered]);
    state.circosSelectionBand={source:state.figure,angle,...geometry};return rows.length?rows:clickedPlotRows(point);
  }
  function addSelectionOverlay(references,rowIndices=[]) {
    const graph=$('plot');if(!graph||!Array.isArray(graph.data)||!references.length)return Promise.resolve();
    if(!deEvidenceKey()&&$('plotType')?.value==='Circos'){
      const geometry=circosSelectionGeometry(graph);if(!geometry)return Promise.resolve();
      const band=state.circosSelectionBand?.source===state.figure?state.circosSelectionBand:null,seen=new Set(),angles=band?[band.angle]:references.slice(0,25).flatMap(ref=>{const trace=graph.data[ref.curve],angle=Math.atan2(Number(trace?.x?.[ref.pointNumber]),Number(trace?.y?.[ref.pointNumber])),key=angle.toFixed(8);if(!Number.isFinite(angle)||seen.has(key))return [];seen.add(key);return [angle];});
      const overlays=angles.map(angle=>{const {inner,outer,half}=band||geometry,points=[[inner,angle-half],[outer,angle-half],[outer,angle+half],[inner,angle+half],[inner,angle-half]];return {type:'scatter',mode:'lines',x:points.map(([r,a])=>r*Math.sin(a)),y:points.map(([r,a])=>r*Math.cos(a)),fill:'toself',fillcolor:colorWithAlpha(selectedDataColor(),.23),line:{width:1,color:colorWithAlpha(selectedDataColor(),.65)},meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip'};});
      return overlays.length?Promise.resolve(Plotly.addTraces(graph,overlays)):Promise.resolve();
    }
    if(!deEvidenceKey()&&$('plotType')?.value==='Genome region'){
      const wanted=new Set(rowIndices),points=[],seen=new Set(),trackX=[],trackY=[];
      for(const ref of references){const trace=graph.data[ref.curve];if(trace?.type!=='bar'||(trace.yaxis||'y')!=='y')continue;const row=trace.customdata?.[ref.pointNumber]?.[1];if(seen.has(row))continue;seen.add(row);points.push({x:trace.x[ref.pointNumber],y:trace.y[ref.pointNumber],gene:String(state.rows[row]?.gene_id||'')});}
      for(const trace of graph.data){if(trace.name!=='Gene track'||trace.meta==='__studio_selection_overlay__')continue;let last=null;for(let i=0;i<(trace.x?.length||0);i++){const row=trace.customdata?.[i]?.[1];if(!wanted.has(row)||trace.x[i]==null){if(last!==null){trackX.push(null);trackY.push(null);last=null;}continue;}if(last!==null&&last!==row){trackX.push(null);trackY.push(null);}trackX.push(trace.x[i]);trackY.push(trace.y[i]);last=row;}trackX.push(null);trackY.push(null);}
      if(!points.length)return Promise.resolve();
      const range=graph._fullLayout.yaxis.range,span=range[1]-range[0],delta=span*.035,color=selectedDataColor(),meta='__studio_selection_overlay__',top=Math.max(...points.map(p=>p.y))+delta*3;
      const overlays=[{type:'scatter',mode:'markers',x:points.map(p=>p.x),y:points.map(p=>p.y),meta,showlegend:false,hoverinfo:'skip',marker:{symbol:'circle-open',size:25,color,line:{width:3,color}}},{type:'scatter',mode:'markers+text',x:points.map(p=>p.x),y:points.map(p=>p.y+delta),text:points.map(p=>p.gene),textposition:'top center',textfont:{size:12,color},meta,showlegend:false,hoverinfo:'skip',marker:{symbol:'triangle-down',size:14,color}}];
      if(trackX.length)overlays.push({type:'scatter',mode:'lines',x:trackX,y:trackY,yaxis:'y2',fill:'toself',fillcolor:colorWithAlpha(color,.18),line:{color,width:3},meta,showlegend:false,hoverinfo:'skip'});
      return Promise.resolve(top>range[1]?Plotly.relayout(graph,{'yaxis.range':[range[0],top]}):undefined).then(()=>Plotly.addTraces(graph,overlays));
    }
    const identity=identityColumn(),cartesian=[],polar=[],heatmap=[];
    references.slice(0,25).forEach((ref,index)=>{const trace=graph.data[ref.curve];if(!trace)return;const pn=ref.pointNumber,rowIndex=rowIndices[Math.min(index,rowIndices.length-1)],label=(Number.isInteger(rowIndex)&&identity)?String(state.rows[rowIndex]?.[identity]??''):'';
      if(trace.type==='heatmap'&&Array.isArray(pn)&&pn.length===2){const column=Number(pn[0]),row=Number(pn[1]),x=trace.x?.[column],y=trace.y?.[row];if(x!==undefined&&y!==undefined)heatmap.push({x,y,label});return;}
      if(!Number.isInteger(pn))return;
      if(trace.type==='scatterpolar'){const theta=trace.theta?.[pn],r=trace.r?.[pn];if(theta!==undefined&&r!==undefined)polar.push({kind:'point',theta,r,label});}
      else if(trace.type==='barpolar'){const theta=trace.theta?.[pn],rv=numeric(trace.r?.[pn]),base=Array.isArray(trace.base)?numeric(trace.base[pn]):numeric(trace.base),width=Array.isArray(trace.width)?numeric(trace.width[pn]):numeric(trace.width),log2=numeric(trace.customdata?.[pn]?.[4]);if(theta!==undefined&&rv!==null&&base!==null)polar.push({kind:'bar',theta,r:rv,base,width:width||1,label,direction:log2!==null&&log2<0?-1:1});}
      else if(['scatter','scattergl','bar','violin'].includes(trace.type)){const x=trace.x?.[pn]??trace.name,y=trace.y?.[pn],valueAt=value=>(Array.isArray(value)||ArrayBuffer.isView(value))?value[pn]:value,rawColor=valueAt(trace.marker?.color),rawSize=Number(valueAt(trace.marker?.size)),rawSymbol=valueAt(trace.marker?.symbol),pointColor=validHexColor(rawColor)||(/^rgba?\(/i.test(String(rawColor||''))?String(rawColor):selectedDataColor()),renderer=trace.type==='scattergl'?'scattergl':'scatter';if(x!==undefined&&y!==undefined)cartesian.push({x,y,label,color:pointColor,size:Math.max(7,Math.min(14,Number.isFinite(rawSize)?rawSize:9)),symbol:typeof rawSymbol==='string'&&rawSymbol?rawSymbol:'circle',renderer});}
    });
    const overlays=[];
    if(heatmap.length)overlays.push({type:'scatter',mode:'markers'+(heatmap.length===1&&heatmap[0].label?'+text':''),x:heatmap.map(item=>item.x),y:heatmap.map(item=>item.y),text:heatmap.map(item=>item.label),textposition:'top center',meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{symbol:'square-open',size:32,color:selectedDataColor(),line:{width:4,color:selectedDataColor()}}});
    if(cartesian.length){
        for(const renderer of ['scatter','scattergl']){const points=cartesian.filter(item=>item.renderer===renderer);if(!points.length)continue;
          overlays.push({type:renderer,mode:'markers',x:points.map(d=>d.x),y:points.map(d=>d.y),meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{size:36,symbol:'circle-open',color:'#f0a202',line:{width:4,color:'#f0a202'}}});
          overlays.push({type:renderer,mode:'markers',x:points.map(d=>d.x),y:points.map(d=>d.y),meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{size:24,symbol:'circle-open',color:selectedDataColor(),line:{width:5,color:selectedDataColor()}}});
          // Redraw the actual selected datum last in the source trace's renderer
          // so coincident SVG/WebGL points cannot bury it inside the rings.
          overlays.push({type:renderer,mode:'markers',x:points.map(d=>d.x),y:points.map(d=>d.y),meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{size:points.map(d=>d.size),symbol:points.map(d=>d.symbol),color:points.map(d=>d.color),opacity:1,line:{width:1.4,color:'#ffffff'}}});
        }
    }
    if(polar.length){
      const bars=polar.filter(d=>d.kind==='bar'),points=polar.filter(d=>d.kind!=='bar');
      if(bars.length){
        overlays.push({type:'barpolar',theta:bars.map(d=>d.theta),r:bars.map(d=>d.r),base:bars.map(d=>d.base),width:bars.map(d=>d.width),meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{color:colorWithAlpha(selectedDataColor(),.10),line:{width:3,color:selectedDataColor()}},opacity:1});
        const selectedTips=bars.map(d=>Number(d.direction)<0?Number(d.base):Number(d.base)+Number(d.r));
        overlays.push({type:'scatterpolar',mode:'markers',theta:bars.map(d=>d.theta),r:selectedTips,meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{size:24,symbol:'circle-open',color:selectedDataColor(),line:{width:4,color:selectedDataColor()}}});
      }
      if(points.length){overlays.push({type:'scatterpolar',mode:'markers',theta:points.map(d=>d.theta),r:points.map(d=>d.r),meta:'__studio_selection_overlay__',showlegend:false,hoverinfo:'skip',marker:{size:26,symbol:'circle-open',color:selectedDataColor(),line:{width:4,color:selectedDataColor()}}});}
    }
    if(overlays.length)try{return Promise.resolve(Plotly.addTraces('plot',overlays)).catch(()=>{});}catch(_err){}
    return Promise.resolve();
  }
  function ensurePointVisible(reference) {
    const graph=$('plot'),trace=graph?.data?.[reference.curve]||state.figure?.data?.[reference.curve];if(!trace)return;
    const update={};
    for(const [coordinate,position] of [['x',0],['y',1]]){
      const index=Array.isArray(reference.pointNumber)?reference.pointNumber[position]:reference.pointNumber,raw=numeric(trace[coordinate]?.[index]),name=String(trace[coordinate+'axis']||coordinate),key=name===coordinate?coordinate+'axis':coordinate+'axis'+name.slice(1),axis=graph._fullLayout?.[key];
      if(raw===null||!Array.isArray(axis?.range))continue;
      const value=axis.type==='log'?(raw>0?Math.log10(raw):NaN):raw,range=axis.range.map(Number);if(!Number.isFinite(value)||!range.every(Number.isFinite))continue;
      if(value<Math.min(...range)||value>Math.max(...range)){const half=Math.abs(range[1]-range[0])/2||1;update[key+'.range']=range[0]>range[1]?[value+half,value-half]:[value-half,value+half];}
    }
    if(Object.keys(update).length)Plotly.relayout(graph,update);
  }
  async function materializeOffPlotRows(rowIndices){
    if($('plotType')?.value!=='Dot plot'||!state.roles.x||!state.roles.y)return [];
    const identity=identityColumn(),points=unique(rowIndices).map(index=>({index,row:state.rows[index]})).filter(item=>item.row).map(item=>({index:item.index,x:displayedValue(item.row,state.roles.x),y:displayedValue(item.row,state.roles.y),label:identity?String(item.row?.[identity]??`Row ${item.index+1}`):`Row ${item.index+1}`})).filter(item=>item.x!==null&&item.x!==undefined&&item.y!==null&&item.y!==undefined);if(!points.length)return [];
    const trace={type:'scatter',mode:'markers+text',x:points.map(item=>item.x),y:points.map(item=>item.y),text:points.map(item=>item.label),textposition:'top center',customdata:points.map(item=>['__studio_rows__',item.index]),hovertemplate:`<b>%{text}</b><br>${esc(prettyAxisName(state.roles.x))}: %{x}<br>${esc(prettyAxisName(state.roles.y))}: %{y}<extra></extra>`,meta:'__studio_selection_overlay__',showlegend:false,marker:{size:18,color:selectedDataColor(),symbol:'diamond',line:{width:3,color:'#f0a202'}},cliponaxis:false};
    try{await Promise.resolve(Plotly.addTraces('plot',[trace]));const curve=Math.max(0,($('plot')?.data?.length||1)-1);return points.map((_item,pointNumber)=>({curve,pointNumber}));}catch(_err){return [];}
  }
  function focusPlotRows(rowIndices,{scroll=true,hover=true}={}) {
    if(!state.figure)return;const type=deEvidenceKey()?'':$('plotType')?.value,fastCircos=type==='Circos',transaction=++state.plotSelectionTransaction,cleanup=clearPlotSelection({preserveTransaction:true});
    let references=[];rowIndices.forEach(index=>(state.rowPointMap.get(index)||[]).forEach(ref=>references.push(ref)));
    Promise.resolve(cleanup).then(async()=>{
      if(transaction!==state.plotSelectionTransaction)return;
      if(!references.length&&type==='Dot plot')references=await materializeOffPlotRows(rowIndices);
      suppressPlotDeselect();
      const byCurve=new Map();references.forEach(ref=>{if(!byCurve.has(ref.curve))byCurve.set(ref.curve,[]);if(Number.isInteger(ref.pointNumber))byCurve.get(ref.curve).push(ref.pointNumber);});
      const selectionJobs=[];if(!fastCircos)(state.figure?.data||[]).forEach((trace,curve)=>{if(!['scatter','scattergl','scatterpolar','bar','barpolar','violin'].includes(trace?.type)||trace?.meta==='__studio_selection_overlay__')return;const points=unique(byCurve.get(curve)||[]);try{selectionJobs.push(Promise.resolve(Plotly.restyle('plot',{selectedpoints:[points]},[curve])));}catch(_err){}});await Promise.allSettled(selectionJobs);
      if(references.length){const primary=references[0],aggregate=['Bar','Histogram'].includes(type);if(type==='Bar')applyBarTickHighlight(rowIndices);if(!aggregate)await addSelectionOverlay(references,rowIndices);if(deEvidenceKey()==='dispersion'||['Volcano','Scatter','Dot plot','Line','Network'].includes(type)){state.plotSelectionInfo={reference:primary,rowIndex:rowIndices[0],showLocalLabel:!deEvidenceKey()&&references.length===1&&rowIndices.length===1&&type!=='Network'};await refreshStudioSelectionInfo();if(deEvidenceKey()==='dispersion')Plotly.Fx.unhover($('plot'));}if(!['MA plot','Circos'].includes(type))ensurePointVisible(primary);if(scroll)$('plot').scrollIntoView({behavior:'smooth',block:'center'});if(hover&&deEvidenceKey()!=='dispersion'&&!['Bar','Circos','Volcano','Scatter','Dot plot','Line','Histogram','Network'].includes(type)){state.plotHoverTimer=setTimeout(()=>{if(transaction!==state.plotSelectionTransaction)return;try{Plotly.Fx.hover('plot',[{curveNumber:primary.curve,pointNumber:primary.pointNumber}]);}catch(_err){}},80);}$('plotMessage').textContent=fastCircos?`The shaded band selects ${rowIndices.length} gene${rowIndices.length===1?'':'s'}; the same rows are selected in the sheet.`:`Focused graph element linked to spreadsheet row ${rowIndices[0]+1}.`;}
      else $('plotMessage').textContent='This spreadsheet row is not represented by the current graph roles or filters.';
    });
  }
  function focusDirectAggregateMark(point,rowIndices){
    if(!state.figure)return;const curve=Number(point?.curveNumber),pointNumber=Number(point?.pointNumber??point?.pointIndex);if(!Number.isInteger(curve)||!Number.isInteger(pointNumber))return;
    const transaction=++state.plotSelectionTransaction,cleanup=clearPlotSelection({preserveTransaction:true});Promise.resolve(cleanup).then(()=>{if(transaction!==state.plotSelectionTransaction)return;suppressPlotDeselect();try{Plotly.restyle('plot',{selectedpoints:[[pointNumber]]},[curve]);}catch(_err){}if($('plotType')?.value==='Bar')applyBarTickHighlight(rowIndices);});
  }
  function selectSpreadsheetRows(rowIndices,{reveal=false,focusPlot=false,syncSpecialized=true,preserveAnchor=false}={}) {
    if(functionalExploreActive()&&feGeneMode()&&focusPlot){const index=rowIndices[0];if(Number.isInteger(index))feSelectGene(state.rows[index]?.gene_id);return;}
    if(focusPlot||!rowIndices.length)state.circosSelectionBand=null;
    const valid=unique(rowIndices.filter(index=>Number.isInteger(index)&&index>=0&&index<state.rows.length));state.selectedRows=new Set(valid);state.activeRow=valid.length?valid[0]:null;if(!preserveAnchor)state.sheetSelectionAnchor=valid.length?valid[0]:null;renderLinkedSpreadsheet(reveal?state.activeRow:null);if($('plotType').value==='Genome region'&&focusPlot&&!specializedActive()&&!deEvidenceKey()){state.genomeRegionAnchor=valid.length===1?valid[0]:null;includeActiveRowContig('Genome region',state.genomeRegionAnchor);state.genomeRegionViewRange=null;state.genomeRegionRenderedRange=null;state.genomeRegionLockedSpan=null;renderPlot();return;}if(syncSpecialized&&valid.length&&postRowsToSpecialized(valid)){$('plotMessage').textContent=valid.length===1?'Focused the selected spreadsheet item in the active analysis plot.':`Focused ${valid.length} selected spreadsheet items in the active analysis plot.`;return;}if(focusPlot&&/^(gene|region(?:-heat|-coverage|-expression)?)$/.test(deEvidenceKey())){
      const genes=valid.map(index=>String(state.rows[index]?.gene_id||'')).filter(Boolean);
      $('de-evidence').dispatchEvent(new CustomEvent('genechange',{detail:{gene:genes[0]||'',genes}}));
      return;
    }
    if(focusPlot&&valid.length)focusPlotRows(valid);else if(!valid.length){clearPlotSelection();sendSpecializedCommand('clearSelection');$('plotMessage').textContent='Selection cleared.';}
  }
  function eventHitsStudioPlotDatum(event){
    const target=event?.target;if(!target||typeof target.closest!=='function')return false;
    return Boolean(target.closest('.point,.slice,.choroplethlocation,.box,.violin,.hm,.heatmap'));
  }
  function bindHeatmapGeneLabels(graph){
    if(!graph?.data?.some(trace=>trace.type==='heatmap'))return;
    graph.querySelectorAll('.ytick text,.y2tick text').forEach(text=>{text.style.pointerEvents='all';text.style.cursor='pointer';text.setAttribute('role','button');text.setAttribute('tabindex','0');});
    if(graph.__braHeatmapLabelsBound)return;graph.__braHeatmapLabelsBound=true;
    const select=event=>{
      if(event.type==='keydown'&&!['Enter',' '].includes(event.key))return;
      const text=event.target?.closest?.('.ytick text,.y2tick text');if(!text)return;
      const axis=text.closest('.y2tick')?'y2':'y',value=text.parentNode.__data__?.x,label=text.textContent.replace(/\s+/g,'');
      for(let curve=0;curve<graph.data.length;curve++){
        const trace=graph.data[curve];if(trace.type!=='heatmap'||(trace.yaxis||'y')!==axis)continue;
        const ys=graph._fullData?.[curve]?.y||trace.y||[],row=Array.from(ys).findIndex(y=>String(y)===String(value)||String(y).replace(/<[^>]*>|\s+/g,'')===label);
        if(row<0)continue;const rows=pointLinks(curve,[0,row]);if(!rows.length)continue;
        state.lastPlotDataClickAt=Date.now();selectSpreadsheetRows(rows,{reveal:true,focusPlot:false,syncSpecialized:false});
        event.preventDefault();event.stopPropagation();return;
      }
    };
    graph.addEventListener('click',select);graph.addEventListener('keydown',select);
  }
  function bindPlotSelectionEvents() {
    bindHeatmapGeneLabels($('plot'));if(state.plotEventsBound||!$('plot').on)return;state.plotEventsBound=true;
    $('plot').on('plotly_afterplot',()=>{bindHeatmapGeneLabels($('plot'));markStudioSelectionInfo();queueStudioSelectionInfoClamp();renderDistributionStatisticOverlay();});
    $('plot').on('plotly_hover',event=>{if(deEvidenceKey()==='dispersion'&&state.plotSelectionInfo){const point=event.points?.[0],selected=state.plotSelectionInfo.reference;if(point?.curveNumber===selected.curve&&point?.pointNumber===selected.pointNumber){Plotly.Fx.unhover($('plot'));return;}}const type=$('plotType').value;if(type!=='Circos')return;const point=event.points&&event.points[0],embedded=point?embeddedStudioRows(point.customdata):[];state.circosHoverRow=embedded.length?embedded[0]:null;$('plot').style.cursor=Number.isInteger(state.circosHoverRow)?'pointer':'';});
    $('plot').on('plotly_unhover',()=>{const type=$('plotType').value;if(type==='Circos'){$('plot').style.cursor='';setTimeout(()=>{state.circosHoverRow=null;},120);}});
    $('plot').on('plotly_click',event=>{state.lastPlotDataClickAt=Date.now();const point=event.points&&event.points[0];if(!point)return;const type=deEvidenceKey()?'':$('plotType').value,rows=type==='Circos'?circosSelectionRows(point):clickedPlotRows(point);if(rows.length){const directAggregate=['Histogram','Bar'].includes(type);if(type==='Histogram')showRowSubset(rows,String(point.customdata||'Histogram bin'));else selectSpreadsheetRows(rows,{reveal:true,focusPlot:false});if(directAggregate)focusDirectAggregateMark(point,rows);else focusPlotRows(rows,{scroll:false,hover:!['Violin + box','Genome region'].includes(type)});$('plotMessage').textContent=type==='Histogram'?`Showing the ${rows.length} genes / rows in this histogram bin.`:`Selected ${rows.length} linked spreadsheet row${rows.length===1?'':'s'} from the graph.`;}});
    $('plot').on('plotly_selected',event=>{if(!event||!Array.isArray(event.points))return;const rows=unique(event.points.flatMap(point=>{const embedded=embeddedStudioRows(point.customdata);return embedded.length?embedded:pointLinks(point.curveNumber,point.pointNumber??point.pointIndex);}));if(rows.length)selectSpreadsheetRows(rows,{reveal:true,focusPlot:false});});
    $('plot').on('plotly_deselect',()=>{const now=Date.now();if(now<Number(state.plotDeselectSuppressedUntil||0)||now-Number(state.lastPlotDataClickAt||0)<550)return;if(state.rowSubset||state.memberSelection||state.selectedRows.size)restoreOverallResults();});
    $('plot').on('plotly_relayout',event=>{
      if(!event)return;const type=$('plotType').value;
      if(type==='Histogram'&&enhancedHistogramSupported()&&Object.keys(event).some(key=>key.startsWith('xaxis.range')||key==='xaxis.autorange')){
        const range=$('plot')?._fullLayout?.xaxis?.range;if(Array.isArray(range)&&range.length===2&&range.every(value=>Number.isFinite(Number(value)))){const data=state.figure?.data||[],annotations=histogramStatisticAnnotations(data.__histogramStatistics||[],...range.map(Number),data),indices=[],x=[],y=[];data.forEach((trace,index)=>{if(['histogram_statistic','histogram_sd_band'].includes(trace.meta?.bra_role)){indices.push(index);x.push(trace.x);y.push(trace.y);}});if(state.figure)state.figure.layout.annotations=annotations;if(indices.length)Plotly.update($('plot'),{x,y},{annotations},indices);else Plotly.relayout($('plot'),{annotations});}return;
      }
      if(type==='Violin + box'){renderDistributionStatisticOverlay();return;}
      if(type==='Volcano'){[['down',0],['up',1]].forEach(([key,index])=>{const x=event[`annotations[${index}].x`],y=event[`annotations[${index}].y`];if(Number.isFinite(Number(x)))state.volcanoCountPositions[key].x=Number(x);if(Number.isFinite(Number(y)))state.volcanoCountPositions[key].y=Number(y);});return;}
      if(type!=='Genome region')return;
      if(state.genomeRegionApplyingRange)return;
      let a=numeric(event['xaxis.range[0]']),b=numeric(event['xaxis.range[1]']);
      if((a===null||b===null)&&Array.isArray(event['xaxis.range'])){a=numeric(event['xaxis.range'][0]);b=numeric(event['xaxis.range'][1]);}
      if(a===null||b===null||a===b)return;if(a>b)[a,b]=[b,a];
      // Pan must be translation-only. Preserve the raw relayout span before normalizing it, because Plotly commonly reports the range as one array rather than range[0]/range[1].
      const incomingA=a,incomingB=b,incomingSpan=Math.abs(incomingB-incomingA);
      const meta=state.figure?.data?.__genomeRegion,full=Array.isArray(meta?.fullRange)?meta.fullRange.map(Number):null,locked=Math.max(Number.EPSILON,Number(state.genomeRegionLockedSpan)||incomingSpan);
      let mid=(incomingA+incomingB)/2;a=mid-locked/2;b=mid+locked/2;if(full&&full.length===2&&full.every(Number.isFinite)){if(a<full[0]){b+=full[0]-a;a=full[0];}if(b>full[1]){a-=b-full[1];b=full[1];}a=Math.max(full[0],a);b=Math.min(full[1],b);}

      state.genomeRegionViewRange=[a,b];
      if(Math.abs(incomingSpan-locked)>Math.max(1e-7,locked*1e-8)){state.genomeRegionApplyingRange=true;Promise.resolve(Plotly.relayout('plot',{'xaxis.range':[a,b]})).finally(()=>{state.genomeRegionApplyingRange=false;});}
      state.genomeRegionGuidePendingRange=[a,b];clearTimeout(state.genomeRegionGuideTimer);state.genomeRegionGuideTimer=setTimeout(()=>{const pending=state.genomeRegionGuidePendingRange;if(Array.isArray(pending)&&pending.length===2)updateGenomeGuidePath(pending[0],pending[1]);},PERFORMANCE_RENDERING?78:38);
      const rendered=state.genomeRegionRenderedRange;
      if(!Array.isArray(rendered)||rendered.length!==2)return;
      const span=Math.max(Number.EPSILON,b-a),guard=span*.35;
      if(a>=rendered[0]+guard&&b<=rendered[1]-guard)return;
      clearTimeout(state.genomeRegionPanTimer);state.genomeRegionPanTimer=setTimeout(()=>{if($('plotType').value==='Genome region')renderPlot();},PERFORMANCE_RENDERING?360:140);
    });
    if($('plot').dataset.studioPointerBound)return;
    $('plot').dataset.studioPointerBound='true';
    $('plot').addEventListener('wheel',event=>{const type=$('plotType').value;if(type==='Genome region'&&$('genomeRegionWheelZoom')&&$('genomeRegionWheelZoom').checked){event.preventDefault();zoomCurrentPlot(event.deltaY<0?.88:1.14);}},{passive:false});
    $('plot').addEventListener('pointerdown',event=>{if(event.button!==0||event.target?.closest?.('.modebar')||event.target?.closest?.('g.colorbar'))return;const time=Date.now();if(eventHitsStudioPlotDatum(event)){state.lastPlotDataClickAt=time;state.plotBlankPress=null;return;}state.plotBlankPress={time,x:event.clientX,y:event.clientY,moved:false};},true);
    // Plotly's drag cover receives releases outside the plot node. Window-level
    // completion makes blank clicks reliable for Genome region and Circos too.
    if(!state.plotBlankWindowBound){state.plotBlankWindowBound=true;
      window.addEventListener('pointermove',event=>{const press=state.plotBlankPress;if(press&&Math.hypot(event.clientX-press.x,event.clientY-press.y)>5)press.moved=true;},true);
      window.addEventListener('pointerup',event=>{const press=state.plotBlankPress;state.plotBlankPress=null;if(!press||press.moved||eventHitsStudioPlotDatum(event))return;setTimeout(()=>{if(Number(state.lastPlotDataClickAt||0)>=press.time)return;if(state.rowSubset||state.memberSelection||state.selectedRows.size)restoreOverallResults();},450);},true);
      window.addEventListener('pointercancel',()=>{state.plotBlankPress=null;},true);
    }
  }
  function themeTextColor() { return $('theme').value === 'dark' ? '#f3f5f3' : '#1e2a22'; }
  function graphFont() {
    const t=state.typography;
    return {family:fontFamilies[t.font]||fontFamilies['Segoe UI'],size:t.size,color:t.useThemeColor?themeTextColor():t.color};
  }
  function applyGenericTypographyCss(){
    const t=state.typography,family=fontFamilies[t.font]||fontFamilies['Segoe UI'],color=t.useThemeColor?themeTextColor():t.color;let style=$('genericTypographyCss');if(!style){style=document.createElement('style');style.id='genericTypographyCss';document.head.appendChild(style);}style.textContent=`#plot text,#plot .hoverlayer text{font-family:${family}!important;font-size:${t.size}px!important;font-weight:${t.bold?700:400}!important;font-style:${t.italic?'italic':'normal'}!important;text-decoration:${t.underline?'underline':'none'}!important;fill:${color}!important;}#plot .bra-selection-info-annotation text{font-size:${Math.min(Number(t.size)||13,12)}px!important;}`;
  }
  function typographyStyleNames(t=state.typography) {
    const styles=[]; if(t.bold)styles.push('Bold');if(t.italic)styles.push('Italic');if(t.underline)styles.push('Underlined');return styles.length?styles.join(', '):'Regular';
  }
  function updateTypographySummary() {
    const t=state.typography;
    $('typographySummary').textContent=`${t.font} · ${t.size} px · ${t.useThemeColor?'theme color':t.color.toUpperCase()} · ${typographyStyleNames(t)}`;
  }
  function validHexColor(value) {
    const text=String(value||'').trim();
    if(/^#[0-9a-f]{6}$/i.test(text))return text.toLowerCase();
    if(/^#[0-9a-f]{3}$/i.test(text))return '#'+text.slice(1).split('').map(c=>c+c).join('').toLowerCase();
    return null;
  }
  function colorToHex(value,fallback='#75bed1') {
    const direct=validHexColor(value);if(direct)return direct;
    const match=String(value||'').match(/rgba?\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)/i);
    if(!match)return validHexColor(fallback)||'#75bed1';
    return '#'+match.slice(1,4).map(part=>Math.max(0,Math.min(255,Math.round(Number(part)||0))).toString(16).padStart(2,'0')).join('');
  }
  function plotColor(id,fallback) { const el=$(id); return validHexColor(el&&el.value)||fallback; }
  function generalDataColor(){return plotColor('generalDataColor','#377497');}
  function defaultSelectedDataColor(type=$('plotType')?.value){return type==='Genome region'?'#38bdf8':'#7b2cbf';}
  function syncSelectedDataColorControl(type=$('plotType')?.value){const input=$('selectedDataColor');if(!input)return;input.value=state.selectedDataColors.get(type)||defaultSelectedDataColor(type);}
  function selectedDataColor(){const type=$('plotType')?.value;return validHexColor(state.selectedDataColors.get(type))||plotColor('selectedDataColor',defaultSelectedDataColor(type));}
  function upDataColor(){return plotColor('upDataColor','#ef5350');}
  function downDataColor(){return plotColor('downDataColor','#43a047');}
  function nsDataColor(){return plotColor('nsDataColor','#c9d0cc');}
  function statusDataColor(status){return status==='Upregulated'?upDataColor():status==='Downregulated'?downDataColor():nsDataColor();}
  function colorWithAlpha(color,alpha=.16){const hex=validHexColor(color);if(!hex)return color;const r=parseInt(hex.slice(1,3),16),g=parseInt(hex.slice(3,5),16),b=parseInt(hex.slice(5,7),16);return `rgba(${r},${g},${b},${Math.max(0,Math.min(1,alpha))})`;}
  function significanceTint(color,strength=.75){const hex=validHexColor(color);if(!hex)return color;const t=Math.max(0,Math.min(1,Number(strength)||0)),r=parseInt(hex.slice(1,3),16),g=parseInt(hex.slice(3,5),16),b=parseInt(hex.slice(5,7),16),mix=c=>Math.round(255-(255-c)*t);return `rgb(${mix(r)},${mix(g)},${mix(b)})`;}
  function typographyDraft() {
    return {font:$('fontFamily').value,size:Math.max(6,Math.min(72,Number($('fontSize').value)||13)),color:validHexColor($('fontColorHex').value)||$('fontColor').value,useThemeColor:$('useThemeFontColor').checked,bold:$('fontBold').checked,italic:$('fontItalic').checked,underline:$('fontUnderline').checked};
  }
  function updateTypographyColorState() {
    // Keep the manual controls usable even while automatic theme color is active.
    // If the user edits either color control we switch to manual color immediately.
    $('fontColor').disabled=false;$('fontColorHex').disabled=false;
    const automatic=$('useThemeFontColor').checked;
    $('fontColor').title=automatic?'Choose a color to switch from automatic theme text color to manual color':'Graph text color';
    $('fontColorHex').title=$('fontColor').title;
  }
  function updateTypographySample() {
    updateTypographyColorState();
    const t=typographyDraft(), sample=$('typographySample'), color=t.useThemeColor?themeTextColor():t.color;
    sample.style.fontFamily=fontFamilies[t.font]||fontFamilies['Segoe UI'];sample.style.fontSize=t.size+'px';sample.style.color=color;sample.style.fontWeight=t.bold?'700':'400';sample.style.fontStyle=t.italic?'italic':'normal';sample.style.textDecoration=t.underline?'underline':'none';
    $('typographyMessage').textContent='';
  }
  function setTypographyDraft(t) {
    // Preserve the user's manual fallback color even when automatic theme text
    // color is enabled; otherwise opening this dialog overwrote it with black/white.
    const color=validHexColor(t.color)||'#1e2a22';
    $('fontFamily').value=t.font;$('fontSize').value=t.size;$('fontColor').value=color;$('fontColorHex').value=color;$('useThemeFontColor').checked=t.useThemeColor;$('fontBold').checked=t.bold;$('fontItalic').checked=t.italic;$('fontUnderline').checked=t.underline;updateTypographySample();
  }
  function loadTypographyDialog() { setTypographyDraft(state.typography); }
  function openTypographyDialog() { loadTypographyDialog();$('typographyDialog').showModal(); }
  function applyTypography() {
    if(!$('useThemeFontColor').checked){const color=validHexColor($('fontColorHex').value);if(!color){$('typographyMessage').textContent='Enter a hexadecimal color such as #1e2a22.';$('fontColorHex').focus();return;}$('fontColorHex').value=color;$('fontColor').value=color;}
    state.typography=typographyDraft();$('fontSize').value=state.typography.size;updateTypographySummary();if(specializedActive())sendSpecializedAppearance();else renderPlot();$('typographyDialog').close();
  }
  function updateAxisSpacingLabels() {
    const describe=(input,output)=>{if(!input)return;const value=Math.max(0,Number(input.value)||0);if(output){output.value=value?value+' px':'Auto';output.textContent=output.value;}};
    for(const id of ['yAxisSpace','xAxisSpace','rightAxisSpace','topAxisSpace']){describe($(id),$(id+'Value'));if($(id+'Number'))$(id+'Number').value=$(id)?.value||'0';}
  }
  function syncPlotLabelDefaults(force=false){
    const kind=functionalExploreKind(),specialized=specializedActive(),type=$('plotType')?.value||'',filename=specialized?specializedFilename():'';
    const key=kind?'functional:'+kind:specialized?'specialized:'+filename:'generic:'+type;
    if(!force&&state.plotLabelDefaultKey===key)return;
    state.plotLabelDefaultKey=key;
    const shown=['combined','enrichment','network'].includes(moduleName)&&(kind==='map'||(!kind&&(specialized?/(?:network|ppi|go_dag|enrichment_circos|enrichment_gene_term_chord)/i.test(filename):type==='Network')));
    for(const id of ['showLabels','showSpecializedLabels'])if($(id))$(id).checked=shown;
  }
  function resetAppearanceDefaults() {
    const setValue=(id,value)=>{const el=$(id);if(el)el.value=String(value);};
    const setChecked=(id,value)=>{const el=$(id);if(el)el.checked=Boolean(value);};
    setValue('plotTitle','');
    setValue('theme','white');
    setValue('plotBackgroundColor','#ffffff');
    setValue('dragMode','pan');
    setValue('barOrientation','v');
    setChecked('showGrid',false);
    setChecked('showAxisTitles',true);
    setValue('yAxisSpace','0');
    setValue('xAxisSpace','0');
    setValue('rightAxisSpace','0');
    setValue('topAxisSpace','0');
    
    setValue('foldChangeScale','log2');setValue('deLfcDisplay','original');
    setValue('generalDataColor','#377497');
    state.selectedDataColors=new Map();
    setValue('selectedDataColor',defaultSelectedDataColor($('plotType')?.value));
    setValue('upDataColor','#ef5350');
    setValue('downDataColor','#43a047');
    setValue('nsDataColor','#c9d0cc');
    setValue('networkNodeColor','#377497');
    setValue('networkEdgeColor','#7b8d83');
    setChecked('autoSelectionInfo',true);
    setValue('aggregation','mean');
    setValue('colorScale','Viridis');
    setValue('networkLayout','force');
    setValue('networkEdges','500');
    setValue('pointSize','7');
    setValue('opacity','0.8');
    setValue('volcanoLfcCutoff','1');
    setValue('volcanoPCutoff','0.05');
    setValue('volcanoMinSize','5');
    setValue('volcanoMaxSize','20');
    setValue('volcanoLabelCount','8');
    setChecked('volcanoCounts',true);
    setChecked('volcanoConnectors',true);
    setValue('histogramBins','40');
    setValue('histogramStatisticColor','#7b5d8e');
    setValue('histogramFitColor','#3b454d');
    setChecked('showHistogramStatisticsOnPlot',true);
    setChecked('showHistogramFit',true);
    setValue('histogramFitFamily','Normal');
    setValue('boxOverlayColor','#25332b');
    setChecked('showBoxStatistics',true);
    setValue('pcaMode','2d');
    state.histogramContigColors=new Map();
    setValue('circosPCutoff','0.05');
    setChecked('circosSigOnly',false);
    setChecked('circosFreeCamera',true);
    resetCircosCamera({apply:false});
    setValue('genomeRegionGeneCount','55');
    setChecked('genomeRegionWheelZoom',true);
    setChecked('genomeRegionAutoScale',true);
    setChecked('genomeRegionGuideLines',false);
    setChecked('showLegend',true);setValue('legendLayout','auto');
    syncPlotLabelDefaults(true);
    setChecked('showSpecializedGrid',false);
    setValue('specializedPrimaryColor','#2f8f83');
    setValue('specializedSecondaryColor','#d1775b');
    setValue('specializedTertiaryColor','#6a8cc7');
    setValue('specializedColorScale','Viridis');
    setValue('enrichmentCircosRichFactorColor','#6f4b8b');
    setValue('enrichmentCircosDownColor','#2f86d3');
    setValue('enrichmentCircosUpColor','#d95f52');
    setValue('enrichmentCircosGeneCountColor','#d6a33d');
    setValue('enrichmentCircosBPColor','#f8766d');
    setValue('enrichmentCircosMFColor','#619cff');
    setValue('enrichmentCircosCCColor','#00ba38');
    setValue('geneTermChordTermColor','#34483c');
    setValue('geneTermChordPalette','Plotly');
    setValue('geneTermChordSelectionColor','#7b2cbf');
    for(const id of ['foldConcordantColor', 'foldDiscordantColor', 'foldOneContrastColor', 'foldNotSignificantColor']){const input=$(id);if(input)input.value=input.defaultValue;}
    state.specializedColorsEdited=false;state.pcaGroupColors=new Map(state.pcaGroupDefaults);if(specializedFilename()==='de_venn_interactive.html'){state.vennSetColors=new Map();configureVennColors();}
    document.querySelectorAll('#specializedPcaColorList input[type="color"]').forEach(input=>{const group=String(input.dataset.group||''),color=colorToHex(state.pcaGroupDefaults.get(group)||input.dataset.defaultColor,input.value);input.value=color;if(group)state.pcaGroupColors.set(group,color);});
    document.querySelectorAll('#specializedNodeColorList input[type="color"]').forEach(input=>{input.value=colorToHex(input.dataset.defaultColor,input.value);});
    const specializedEdgeColor=$('specializedEdgeColor');if(specializedEdgeColor)specializedEdgeColor.value=colorToHex(specializedEdgeColor.dataset.defaultColor,'#52665b');
    state.typography=defaultTypography();
    updateTypographySummary();
    updateAxisSpacingLabels();
    state.specializedAxisTitles.clear();
    if(specializedActive()){setValue('xTitle','');setValue('yTitle','');setValue('y2Title','');state.specializedLegendPositions?.delete(currentSpecializedFrame()?.dataset?.src||'');sendSpecializedCommand('reset');if($('axisTitleInputs'))$('axisTitleInputs').dataset.specializedSource='';}
    else applyDefaultAxisTitles($('plotType').value);
    state.volcanoCountPositions={down:{x:.12,y:1.018},up:{x:.88,y:1.018}};
    state.genomeRegionViewRange=null;
    state.genomeRegionRenderedRange=null;
    state.genomeRegionLockedSpan=null;
    state.genomeRegionYRange=null;
    updateSpecialOptions();
    if(pcaAnalysisSelected()||deEvidenceKey()==='effect')updateEnrichmentAnalysisMode();
    if(specializedActive())loadSpecializedAxisTitles({reset:true});
    if(specializedActive())sendSpecializedAppearance();else renderPlot();
    $('plotMessage').textContent='Appearance reset to the default settings for this plot.';
  }
  function aggregate(values, mode) {
    const nums=values.map(numeric).filter(v=>v!==null);
    if(mode==='count') return values.length;
    if(!nums.length) return null;
    if(mode==='none') return nums[0];
    if(mode==='sum') return nums.reduce((a,b)=>a+b,0);
    if(mode==='median'){const x=[...nums].sort((a,b)=>a-b),m=Math.floor(x.length/2);return x.length%2?x[m]:(x[m-1]+x[m])/2;}
    return nums.reduce((a,b)=>a+b,0)/nums.length;
  }
  function aggregationApplicable(type=$('plotType')?.value) {
    if(type==='Bar'){
      const x=state.roles.x;if(!x)return false;
      const group=state.roles.color&&columnKind(state.roles.color)!=='numeric'?usableGroup(state.roles.color):null,counts=new Map();
      for(const row of enrichmentPlotRows('Bar',false)){const key=String(displayedValue(row,x)??'Missing')+'\u0000'+(group?String(displayedValue(row,group)??'Missing'):'');const count=(counts.get(key)||0)+1;if(count>1)return true;counts.set(key,count);}
      return false;
    }
    if(type==='Heatmap'){
      const x=state.roles.x,y=state.roles.y,z=state.roles.value;if(!x||!y||!z)return false;const counts=new Map();
      for(const row of state.rows){if(displayedNumeric(row,z)===null)continue;const key=String(displayedValue(row,x)??'Missing')+'\u0000'+String(displayedValue(row,y)??'Missing'),count=(counts.get(key)||0)+1;if(count>1)return true;counts.set(key,count);}
    }
    return false;
  }
  function scaleSizes(values, minimum=6, maximum=28) {
    const nums=values.map(numeric); const valid=nums.filter(v=>v!==null);
    if(!valid.length) return values.map(()=>Number($('pointSize').value));
    let lo=Infinity,hi=-Infinity;for(const value of valid){lo=Math.min(lo,value);hi=Math.max(hi,value);} if(lo===hi)return nums.map(v=>v===null?minimum:(minimum+maximum)/2);
    return nums.map(v=>v===null?minimum:minimum+(maximum-minimum)*(v-lo)/(hi-lo));
  }
  function groupRows(name, sourceRows=state.rows) {
    if (!name) return new Map([['All data', sourceRows]]);
    const groups = new Map();
    sourceRows.forEach(row => { const key = String((['network','combined'].includes(moduleName)&&name===moduleColumnName())?renamedModule(row[name]):(row[name] ?? 'Missing')); if (!groups.has(key)) groups.set(key, []); groups.get(key).push(row); });
    return groups;
  }
  function firstColumn(patterns, kind=null, fallback=true) {
    for (const pattern of patterns) {
      const found = state.columns.find(c => pattern.test(c.name) && (!kind || c.kind === kind));
      if (found) return found.name;
    }
    if (!fallback) return null;
    const found = state.columns.find(c => !kind || c.kind === kind);
    return found ? found.name : null;
  }
  function genomeSeqColumn() {
    const role=state.roles.color;
    if(role&&/(^seqid$|^contig$|replicon|chromosome|^chr$)/i.test(String(role)))return role;
    return firstColumn([/^seqid$/i,/^contig$/i,/replicon/i,/chromosome/i,/^chr$/i],null,false)||null;
  }
  function availableGenomeContigs() {
    const seqCol=genomeSeqColumn();if(!seqCol)return ['Genome'];
    const values=unique(state.rows.map(r=>String(r?.[seqCol]??'').trim()).filter(Boolean));return moduleName==='de'?values:values.sort((a,b)=>String(a).localeCompare(String(b),undefined,{numeric:true}));
  }
  function contigUi(type) {
    if(type==='Violin')return {picker:'violinContigPicker',list:'violinContigList',summary:'violinContigSummary'};
    if(type==='Histogram')return {picker:'histogramContigPicker',list:'histogramContigList',summary:'histogramContigSummary'};
    if(type==='Circos')return {picker:'circosContigPicker',list:'circosContigList',summary:'circosContigSummary'};
    return {picker:'genomeRegionContigPicker',list:'genomeRegionContigList',summary:'genomeRegionContigSummary'};
  }
  function ensureContigSelection(type,available=null) {
    available=available||availableGenomeContigs();
    if(!state.contigSelectionInitialized[type]){state.contigSelections[type]=new Set(moduleName==='de'&&type!=='Violin'?available.slice(0,1):available);state.contigSelectionInitialized[type]=true;}
    else {const keep=new Set([...state.contigSelections[type]].filter(x=>available.includes(x)));state.contigSelections[type]=keep;}
    return state.contigSelections[type];
  }
  function histogramContigColor(contig,available=null) {
    available=available||availableGenomeContigs();if(state.histogramContigColors.has(contig))return state.histogramContigColors.get(contig);const index=Math.max(0,available.indexOf(contig)),color=repliconPalette[index%repliconPalette.length];state.histogramContigColors.set(contig,color);return color;
  }
  function updateContigSelector(type) {
    const ui=contigUi(type),picker=$(ui.picker),list=$(ui.list),summary=$(ui.summary);if(!picker||!list||!summary)return;
    const available=availableGenomeContigs(),selected=ensureContigSelection(type,available);picker.hidden=type==='Violin'?(moduleName!=='de'||!genomeSeqColumn()):available.length<=1;
    list.innerHTML=available.map(contig=>{const colorControl=type==='Histogram'?`<input class="contig-color-input" type="color" data-hist-contig="${esc(contig)}" value="${histogramContigColor(contig,available)}" title="Histogram color for ${esc(contig)}">`:'';return `<label class="contig-check-item" title="${esc(contig)}"><input type="checkbox" data-contig-type="${esc(type)}" data-contig="${esc(contig)}" ${selected.has(contig)?'checked':''}>${colorControl}<span>${esc(contig)}</span></label>`;}).join('');
    summary.textContent=available.length<=1?(available.length?`Single contig: ${available[0]}`:'No contig column detected.'):`${selected.size} of ${available.length} contigs selected.`;
    list.querySelectorAll('input[type="checkbox"]').forEach(box=>box.addEventListener('change',()=>{const set=state.contigSelections[type];if(box.checked)set.add(box.dataset.contig);else set.delete(box.dataset.contig);if(type==='Genome region'){state.genomeRegionViewRange=null;state.genomeRegionRenderedRange=null;state.genomeRegionViewKey='';state.genomeRegionLockedSpan=null;}if(type==='Circos'){state.circosAngularView=null;resetCircosCamera({apply:false});}summary.textContent=`${set.size} of ${available.length} contigs selected.`;renderPlot();}));
    if(type==='Histogram')list.querySelectorAll('input[data-hist-contig]').forEach(picker=>picker.addEventListener('input',()=>{state.histogramContigColors.set(picker.dataset.histContig,picker.value);renderPlot();}));
  }
  function updateContigSelectors() { updateContigSelector('Histogram');updateContigSelector('Circos');updateContigSelector('Genome region');if(moduleName==='de')updateContigSelector('Violin'); }
  function selectedGenomeContigs(type) { const available=availableGenomeContigs(),selected=ensureContigSelection(type,available);return new Set([...selected].filter(x=>available.includes(x))); }
  function setAllContigs(type,checked) { const available=availableGenomeContigs();state.contigSelectionInitialized[type]=true;state.contigSelections[type]=checked?new Set(available):new Set();if(type==='Genome region'){state.genomeRegionViewRange=null;state.genomeRegionRenderedRange=null;state.genomeRegionViewKey='';state.genomeRegionLockedSpan=null;}if(type==='Circos'){state.circosAngularView=null;resetCircosCamera({apply:false});}updateContigSelector(type);renderPlot(); }
  function includeActiveRowContig(type,rowIndex) {
    if(!Number.isInteger(rowIndex)||!state.rows[rowIndex])return false;const seqCol=genomeSeqColumn();if(!seqCol)return false;const seq=String(state.rows[rowIndex][seqCol]??'').trim();if(!seq)return false;
    ensureContigSelection(type);if(state.contigSelections[type].has(seq))return false;state.contigSelections[type].add(seq);updateContigSelector(type);return true;
  }
  function usableGroup(name, maximum=24) {
    if (!name || columnKind(name)==='numeric') return name;
    return unique(column(name)).length <= maximum ? name : null;
  }
  function setRole(role, variable) {
    state.roles[role] = variable;
    const el = document.querySelector(`.role[data-role="${role}"]`);
    el.classList.toggle('assigned', !!variable);
    el.querySelector('strong').textContent = variable || (['x','y'].includes(role) ? 'Drop variable' : 'Optional');
    updateRelevantControls();
    renderPlot();
  }
  function clearRoles({render=true}={}) {state.suppressPlotRender=true;try{Object.keys(state.roles).forEach(role=>setRole(role,null));}finally{state.suppressPlotRender=false;}if(render)renderPlot();}

  function populatePlotTypes() {
    $('plotType').innerHTML = (plotTypesByModule[moduleName] || plotTypesByModule.de).map(x => `<option>${x}</option>`).join('');
    updateSpecialOptions();
  }

  function setupDEContrastControls() {
    state.contrastTables=state.tables.filter(t=>{
      const columns=(t.columns||[]).map(column=>String(column.name||'').toLowerCase().replace(/[^a-z0-9]+/g,''));
      return /^DE\s+/i.test(String(t.sheet_name||'')) && !/^DE\s*summary/i.test(String(t.sheet_name||'')) &&
        columns.some(name=>['geneid','gene','id','locustag','transcriptid'].includes(name)) &&
        columns.some(name=>['log2foldchange','logfc','log2fc'].includes(name)) &&
        columns.some(name=>['padj','fdr','adjustedpvalue','adjpval','adjpvalue','pvalue'].includes(name));
    });
    const store=window.__OFFLINE_STUDIO_DATA__,retained=(store?.de_evidence?.summary?.contrasts||state.liveDEEvidence?.summary?.contrasts||[]),allRows=Object.values(store?.tables||{}).find(table=>String(table.sheet_name).toLowerCase()==='all contrast rows')?.rows||[];
    const summaries=retained.length?retained:[...new Set(allRows.map(row=>row.contrast).filter(Boolean))].map(contrast=>({contrast}));
    state.contrastTables.forEach((table,index)=>{table.contrast=summaries[index]?.contrast||String(table.sheet_name||table.label).replace(/^DE\s+/i,'');table.contrastMeta=summaries[index]||{};});
    if(!state.contrastTables.length&&moduleName==='de'){
      const primary=dePrimaryTable();if(primary){primary.contrast=summaries[0]?.contrast||window.__OFFLINE_STUDIO_DATA__?.de_evidence?.summary?.contrast||'Primary comparison';state.contrastTables=[primary];}
    }
    state.allContrastsKey=(state.tables.find(t=>String(t.sheet_name||'').toLowerCase()==='all contrasts')||{}).key||null;
    state.allContrastRowsKey=(state.tables.find(t=>String(t.sheet_name||'').toLowerCase()==='all contrast rows')||{}).key||null;
    state.contrastTableKey=state.contrastTables[0]?.key||'';
    state.functionalComparisons=window.__OFFLINE_STUDIO_DATA__?.comparisons||[];
    state.comparisonLabel=state.functionalComparisons[0]?.contrast||'';
    updateDEContrastControlVisibility();
  }
  function comparisonViews(){return JSON.parse($('analysisSelect')?.selectedOptions[0]?.dataset.comparisonViews||'[]');}
  function currentComparisonView(){return comparisonViews().find(view=>view.contrast===state.comparisonLabel)||comparisonViews()[0];}
  function comparisonScope(value){return ['__all__','__control__','__treatments__'].includes(value);}
  function comparisonReference(){
    const summary=window.__OFFLINE_STUDIO_DATA__?.de_evidence?.summary||{};
    return summary.reference_level||summary.contrasts?.[0]?.reference_level||'';
  }
  function comparisonHasReference(meta){const reference=comparisonReference();return Boolean(reference&&(meta.test_level===reference||meta.reference_level===reference));}
  function updateDEContrastControlVisibility() {
    const picker=$('contrastSelect'),control=$('contrastControls'),selection=$('analysisSelect')?.value||'',type=genericAnalysisPlotType(selection);
    let choices=[],all=false,allOnly=false;
    if(moduleName==='de'){
      const evidence=deEvidenceKey(),filename=specializedFilename();
      const independent=['qc','dispersion','top-heat','correlation-heat'].includes(evidence)||pcaAnalysisSelected()||/^(sample_|source_of_variation|top_variable_genes|expression_trend_clusters)/.test(filename)||!selection;
      allOnly=false;
      if(!independent&&!allOnly)choices=state.contrastTables.map(table=>[table.key,table.contrast]);
      if(filename==='fold_change_comparison_interactive.html')choices=foldComparisonButtons().map((item,index)=>['__fc_pair__:'+index,item.button.label]);
      if(filename==='de_venn_interactive.html')choices=vennComparisonSubsets().map((tables,index)=>['__venn_subset__:'+index,tables.map(table=>comparisonCaption(table.contrast)).join(' × ')]);
      all=filename==='de_upset_interactive.html'||((type==='Circos'||filename==='single_gene_expression_interactive.html'||filename==='de_upset_interactive.html'||['region-expression','gene'].includes(evidence))&&Boolean(state.allContrastsKey))||(type==='Histogram'&&Boolean(state.allContrastRowsKey));
    }else if(['combined','enrichment'].includes(moduleName)){
      const variants=comparisonViews();
      if(variants.length)choices=variants.map(view=>[view.contrast,view.contrast]);
      else if(genericAnalysisPlotType(selection)&&type!=='Network')choices=state.functionalComparisons.map(row=>[row.contrast,row.contrast]);
      allOnly=specializedFilename()==='multi_contrast_enrichment_interactive.html';all=allOnly;
    }
    control.hidden=specializedFilename()==='multi_contrast_enrichment_interactive.html'||!choices.length&&!all;
    const isFold=moduleName==='de'&&specializedFilename()==='fold_change_comparison_interactive.html',isVenn=moduleName==='de'&&specializedFilename()==='de_venn_interactive.html';
    const previous=specializedFilename()==='de_upset_interactive.html'?(state.upsetComparisonChoice||'__all__'):isFold?state.foldPairChoice:isVenn?state.vennSubsetChoice:moduleName==='de'?(state.comparisonScope||state.contrastTableKey||picker.value):state.comparisonLabel;
    if(all)choices.unshift(['__all__','All comparisons']);
    if(moduleName==='de'&&(['Circos','Histogram'].includes(type)||['single_gene_expression_interactive.html','de_upset_interactive.html'].includes(specializedFilename())||['region-expression','gene'].includes(deEvidenceKey()))&&all){
      const known=state.contrastTables.filter(table=>table.contrastMeta?.test_level&&table.contrastMeta?.reference_level);
      if(known.some(table=>comparisonHasReference(table.contrastMeta)))choices.splice(1,0,['__control__','All comparisons with control/reference']);
      if(known.some(table=>!comparisonHasReference(table.contrastMeta)))choices.splice(choices.findIndex(([value])=>!comparisonScope(value)),0,['__treatments__','All treatment-to-treatment comparisons']);
    }
    const signature=JSON.stringify(choices);if(picker.dataset.choiceSignature!==signature){picker.replaceChildren(...choices.map(([value,label])=>new Option(comparisonCaption(label),value)));picker.dataset.choiceSignature=signature;}
    picker.value=choices.some(([value])=>value===previous)?previous:(allOnly?'__all__':choices.find(([value])=>!comparisonScope(value))?.[0]||choices[0]?.[0]||'');
    if(isFold)state.foldPairChoice=picker.value;
    else if(isVenn){state.vennSubsetChoice=picker.value;configureVennColors();}
    else if(moduleName==='de'){
      state.comparisonScope=comparisonScope(picker.value)?picker.value:'';
      if(!state.comparisonScope)state.contrastTableKey=picker.value||state.contrastTableKey;
    }else if(picker.value!=='__all__')state.comparisonLabel=picker.value||state.comparisonLabel;
    picker.disabled=choices.length<2;picker.title=picker.selectedOptions[0]?.textContent||'';
    $('comparisonAvailability')?.remove();
  }
  async function syncDEContrastTableForPlot() {
    if(moduleName!=='de')return false;
    updateDEContrastControlVisibility();
    if($('contrastControls').hidden)return false;
    const type=$('plotType').value,all=comparisonScope($('contrastSelect').value);
    const target=all?(type==='Histogram'?state.allContrastRowsKey:state.allContrastsKey):state.contrastTableKey;
    if(target&&($('tableSelect').value!==target||state.loadedTableKey!==target)){$('tableSelect').value=target;await loadTable();return true;}
    return false;
  }
  function comparisonCaption(value){return String(value??'').replace(/\bversus\b/gi,'vs').replace(/\s[×\uFFFD]\s/g,' × ');}
  function comparisonLayout(value){if(Array.isArray(value))return value.map(comparisonLayout);if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).map(([key,item])=>[key,key==='title'&&typeof item==='string'?{text:comparisonCaption(item)}:comparisonLayout(item)]));return typeof value==='string'?comparisonCaption(value):value;}
  function vennComparisonSubsets(){
    const tables=state.contrastTables.slice(0,12),subsets=[];
    for(let a=0;a<tables.length;a++)for(let b=a+1;b<tables.length;b++)for(let c=b+1;c<tables.length;c++)subsets.push([tables[a],tables[b],tables[c]]);
    for(let a=0;a<tables.length;a++)for(let b=a+1;b<tables.length;b++)subsets.push([tables[a],tables[b]]);
    return subsets;
  }
  function selectedVennTables(){return vennComparisonSubsets()[Number(String($('contrastSelect')?.value||'').replace('__venn_subset__:',''))]||[];}
  function configureVennColors(){
    if(specializedFilename()!=='de_venn_interactive.html')return;
    const palette=['#2f8f83','#d1775b','#5f83bd','#b48a36','#8d6bad','#4e9e96'];state.vennSetColors??=new Map();
    selectedVennTables().forEach((table,index)=>{const key=table.contrast,color=state.vennSetColors.get(key)||palette[state.contrastTables.indexOf(table)%palette.length];state.vennSetColors.set(key,color);const position=['Primary','Secondary','Tertiary'][index],input=$('specialized'+position+'Color');input.value=color;$('specialized'+position+'ColorLabel').textContent=comparisonCaption(key);});
  }

  function foldComparisonButtons(){
    return state.contrastTables.flatMap((left,index)=>state.contrastTables.slice(index+1).map(right=>({left,right,button:{label:left.contrast+' × '+right.contrast}})));
  }
  function foldComparisonColors(){return {'Concordant significant':colorToHex($('foldConcordantColor')?.value,'#2f8f83'),'Discordant significant':colorToHex($('foldDiscordantColor')?.value,'#d1544a'),'One contrast significant':colorToHex($('foldOneContrastColor')?.value,'#c4962c'),'Not significant':colorToHex($('foldNotSignificantColor')?.value,'#b8c2bc')};}
  function foldComparisonFigure(index){
    const pair=foldComparisonButtons()[index];if(!pair)return null;
    const store=window.__OFFLINE_STUDIO_DATA__,right=new Map((store.tables[pair.right.key]?.rows||[]).map(row=>[String(row.gene_id),row])),summary=store.de_evidence?.summary||{},data=[],x=[],y=[],customdata=[],colors=[],palette=foldComparisonColors();
    for(const row of store.tables[pair.left.key]?.rows||[]){
      const other=right.get(String(row.gene_id)),a=numeric(row.log2FoldChange),b=numeric(other?.log2FoldChange);if(!other||a===null||b===null)continue;
      const sig=value=>numeric(value.padj)!==null&&Number(value.padj)<=Number(summary.padj_cutoff)&&Math.abs(Number(value.log2FoldChange))>=Number(summary.lfc_cutoff),sa=sig(row),sb=sig(other),category=sa&&sb?(Math.sign(a)===Math.sign(b)?'Concordant significant':'Discordant significant'):sa||sb?'One contrast significant':'Not significant',gene=String(row.gene_id);
      x.push(a);y.push(b);customdata.push(['BRA_SELECTION',gene,gene,gene,pair.left.contrast,pair.right.contrast,category,row.padj,other.padj]);colors.push(palette[category]);
    }
    let extent=1;for(const value of x)extent=Math.max(extent,Math.abs(value));for(const value of y)extent=Math.max(extent,Math.abs(value));extent*=1.08;
    const caption=comparisonCaption(pair.button.label);data.push({type:'scattergl',mode:'markers',x,y,customdata,name:caption,showlegend:false,marker:{size:7,color:colors,opacity:.75},hovertemplate:'<b>%{customdata[1]}</b><br>'+esc(comparisonCaption(pair.left.contrast))+': %{x:.4g}<br>'+esc(comparisonCaption(pair.right.contrast))+': %{y:.4g}<br>%{customdata[6]}<extra></extra>'});
    for(const [name,color] of Object.entries(palette))data.push({type:'scatter',x:[null],y:[null],mode:'markers',name,marker:{size:9,color},showlegend:true,hoverinfo:'skip'});
    return {data,layout:{title:{text:''},annotations:[],updatemenus:[],xaxis:{showline:true,linecolor:'#000000',linewidth:2,ticks:'outside',tickcolor:'#000000',title:{text:'log₂ Fold Change of '+comparisonCaption(pair.left.contrast)},autorange:false,range:[-extent,extent]},yaxis:{showline:true,linecolor:'#000000',linewidth:2,ticks:'outside',tickcolor:'#000000',title:{text:'log₂ Fold Change of '+comparisonCaption(pair.right.contrast)},autorange:false,range:[-extent,extent]},showlegend:true,legend:{orientation:'h',x:0,y:-.12},margin:{l:85,r:30,t:25,b:90},shapes:[{type:'line',xref:'paper',x0:0,x1:1,y0:0,y1:0,line:{color:'#65736b',width:1}},{type:'line',yref:'paper',y0:0,y1:1,x0:0,x1:0,line:{color:'#65736b',width:1}},{type:'line',x0:-extent,x1:extent,y0:-extent,y1:extent,line:{color:'#8b958f',dash:'dot'}}]}};
  }
  function overlapComparisonFigure(){
    const value=$('contrastSelect').value,summary=window.__OFFLINE_STUDIO_DATA__?.de_evidence?.summary||{};
    const selected=state.contrastTables.filter(table=>value==='__all__'||(value==='__control__'?comparisonHasReference(table.contrastMeta):value==='__treatments__'?!comparisonHasReference(table.contrastMeta):table.key===value));
    const labels=selected.map(table=>table.contrast),store=window.__OFFLINE_STUDIO_DATA__,sets=selected.map(table=>new Set((store.tables[table.key]?.rows||[]).filter(row=>row.padj!==null&&row.padj!==''&&row.log2FoldChange!==null&&row.log2FoldChange!==''&&Number.isFinite(Number(row.padj))&&Number(row.padj)<=Number(summary.padj_cutoff)&&Number.isFinite(Number(row.log2FoldChange))&&Math.abs(Number(row.log2FoldChange))>=Number(summary.lfc_cutoff)).map(row=>String(row.gene_id))));
    const genes=new Set(sets.flatMap(set=>[...set])),intersections=new Map();
    for(const gene of genes){const membership=sets.map(set=>set.has(gene)),key=JSON.stringify(membership);if(!intersections.has(key))intersections.set(key,{membership,genes:[]});intersections.get(key).genes.push(gene);}
    const rows=[...intersections.values()].sort((a,b)=>b.genes.length-a.genes.length||JSON.stringify(a.membership).localeCompare(JSON.stringify(b.membership))).slice(0,30);
    const x=rows.map((_row,index)=>index+1),custom=rows.map(row=>['BRA_SELECTION',row.membership.map((yes,index)=>yes?labels[index]:'').filter(Boolean).join(' ∩ '),'Exclusive intersection',row.genes.join('/')]);
    const data=[{type:'bar',width:rows.length===1?.5:undefined,x,y:rows.map(row=>row.genes.length),marker:{color:'#2f8f83'},customdata:custom,showlegend:false,hovertemplate:'%{y} genes<extra>Exclusive intersection</extra>'}];
    const lineX=[],lineY=[];
    rows.forEach((row,index)=>{const positions=row.membership.flatMap((yes,i)=>yes?[i]:[]);if(positions.length>1){lineX.push(index+1,index+1,null);lineY.push(Math.min(...positions),Math.max(...positions),null);}});
    data.push({type:'scatter',mode:'lines',x:lineX,y:lineY,xaxis:'x2',yaxis:'y2',line:{color:'#173426',width:2},showlegend:false,hoverinfo:'skip'});
    for(let group=0;group<labels.length;group++)for(const included of [false,true]){
      const indices=rows.flatMap((row,index)=>row.membership[group]===included?[index]:[]);
      data.push({type:'scatter',mode:'markers',x:indices.map(index=>index+1),y:indices.map(()=>group),xaxis:'x2',yaxis:'y2',customdata:indices.map(index=>custom[index]),marker:{size:included?11:8,color:included?'#173426':'#dfe7e1'},showlegend:false,hovertemplate:comparisonCaption(labels[group])+'<extra></extra>'});
    }
    data.push({type:'scatter',x:[null],y:[null],mode:'markers',name:'Included · larger circle',marker:{size:11,color:'#173426'},showlegend:true,hoverinfo:'skip',meta:{bra_role:'legend_only'}},{type:'scatter',x:[null],y:[null],mode:'markers',name:'Excluded · smaller circle',marker:{size:8,color:'#dfe7e1'},showlegend:true,hoverinfo:'skip',meta:{bra_role:'legend_only'}},{type:'bar',x:[null],y:[null],name:'Genes per intersection',marker:{color:'#2f8f83'},showlegend:true,hoverinfo:'skip',meta:{bra_role:'legend_only'}});
    const matrixHeight=Math.min(.32,Math.max(.10,labels.length*.035+.06));
    return {data,layout:{title:{text:''},annotations:[],shapes:[],showlegend:true,barmode:'group',xaxis:{showline:true,linecolor:'#000000',linewidth:2,ticks:'outside',tickcolor:'#000000',domain:[0,1],anchor:'y',showticklabels:false,range:[.4,x.length+.6]},yaxis:{showline:true,linecolor:'#000000',linewidth:2,ticks:'outside',tickcolor:'#000000',domain:[matrixHeight+.08,1],title:{text:'Genes in intersection'},rangemode:'tozero'},xaxis2:{showline:true,linecolor:'#000000',linewidth:2,ticks:'outside',tickcolor:'#000000',domain:[0,1],anchor:'y2',range:[.4,x.length+.6],showticklabels:false},yaxis2:{showline:true,linecolor:'#000000',linewidth:2,ticks:'outside',tickcolor:'#000000',domain:[0,matrixHeight],anchor:'x2',range:[labels.length-.5,-.5],tickmode:'array',tickvals:labels.map((_label,index)=>index),ticktext:labels.map(comparisonCaption),automargin:true},legend:{x:0,y:1.03,xanchor:'left',yanchor:'bottom',orientation:'h',entrywidth:.5,entrywidthmode:'fraction',font:{size:11}},margin:{l:200,r:30,t:90,b:30},updatemenus:[]}};
  }
  function expressionComparisonConditions(){
    const value=$('contrastSelect').value,meta=state.contrastTables.find(table=>table.key===value)?.contrastMeta;
    if(meta?.test_level&&meta?.reference_level)return [meta.test_level,meta.reference_level];
    if(value==='__treatments__')return [...new Set(state.contrastTables.flatMap(table=>[table.contrastMeta?.test_level,table.contrastMeta?.reference_level]).filter(value=>value&&value!==comparisonReference()))];
    return null;
  }
  function sendSpecializedContrast(frame=currentSpecializedFrame()){
    if(!frame)return Promise.resolve();const selection=$('contrastSelect')?.value,run=()=>frame===currentSpecializedFrame()&&selection===$('contrastSelect')?.value?applySpecializedContrast(frame,selection):undefined;
    frame.__braContrastWork=Promise.resolve(frame.__braContrastWork).then(run,run);return frame.__braContrastWork;
  }
  function requestSpecializedContrast(frame,payload){
    const requestId=frame.__braContrastRequest=(frame.__braContrastRequest||0)+1;
    return new Promise((resolve,reject)=>{
      const finish=error=>{clearTimeout(timer);window.removeEventListener('message',receive);error?reject(new Error(error)):resolve();};
      const receive=event=>{const reply=event.data;if(event.source!==frame.contentWindow||reply?.type!=='bra-de-contrast-applied'||reply.requestId!==requestId)return;finish(reply.error);};
      const timer=setTimeout(()=>finish('The embedded plot did not acknowledge the selected comparison.'),30000);
      window.addEventListener('message',receive);
      frame.contentWindow.postMessage({type:'bra-de-contrast',requestId,...payload},'*');
    });
  }
  async function ensureComparisonData(){
    if(window.__OFFLINE_STUDIO_DATA__)return;
    if(!state.comparisonDataPromise)state.comparisonDataPromise=(async()=>{
      const tables={};
      for(const table of state.contrastTables){
        const response=await fetch('/api/table?key='+encodeURIComponent(table.key)+'&limit=200000');
        const data=await response.json();if(!response.ok)throw new Error(data.error||'Comparison table unavailable');
        if(data.truncated)throw new Error('Comparison exceeds the live row limit. Use the complete saved workbook.');
        tables[table.key]=data;
      }
      const summary=state.liveDEEvidence?.summary;
      if(!summary)throw new Error('Saved DE thresholds are unavailable.');
      window.__OFFLINE_STUDIO_DATA__={tables,de_evidence:state.liveDEEvidence,__liveComparisonCache:true};
    })().catch(error=>{state.comparisonDataPromise=null;throw error;});
    await state.comparisonDataPromise;
  }
  async function applySpecializedContrast(frame,selection=$('contrastSelect')?.value){
    if(moduleName!=='de'||!frame?.contentWindow)return;
    try{
      const win=frame.contentWindow,filename=specializedFilename(),label=state.contrastTables.find(table=>table.key===selection)?.contrast||'';
      if(filename==='kegg_pathway_maps_interactive.html'){win.postMessage({type:'bra-kegg-control',action:'contrast',value:label},'*');frame.dataset.appliedContrast=selection;return;}
      if(filename==='single_gene_expression_interactive.html'){win.postMessage({type:'bra-single-gene-comparison',conditions:expressionComparisonConditions()},'*');return;}
      if(filename==='de_venn_interactive.html'){await requestSpecializedContrast(frame,{view:filename,subset:Number(String(selection).replace('__venn_subset__:',''))});frame.dataset.appliedContrast=selection;frame.__braAppearanceSignature='';return;}
      if(['de_gene_rank_interactive.html','de_pvalue_histogram_interactive.html','de_upset_interactive.html','fold_change_comparison_interactive.html'].includes(filename)){
        await ensureComparisonData();const pair=filename==='fold_change_comparison_interactive.html'?Number(String(selection).replace('__fc_pair__:', '')):null;
        const figure=filename==='de_upset_interactive.html'?overlapComparisonFigure():pair!==null?foldComparisonFigure(pair):null;
        if(pair!==null&&!figure)throw new Error('No retained data for the selected comparison pair.');
        await requestSpecializedContrast(frame,{view:filename,contrast:label,figure});
        frame.dataset.appliedContrast=selection;frame.__braAppearanceSignature='';
        const heading=frame.parentElement?.querySelector('.specialized-frame-title'),base=$('analysisSelect')?.selectedOptions[0]?.textContent||'';
        if(heading)heading.textContent=base+' · '+(pair!==null?comparisonCaption(foldComparisonButtons()[pair].button.label):label?comparisonCaption(label):$('contrastSelect').selectedOptions[0]?.textContent||'');
        return;
      }
      const doc=frame.contentDocument,plot=doc?.querySelector('.js-plotly-plot');
      if(!plot||!win.Plotly||$('contrastControls').hidden)return;
      const picker=doc.getElementById('contrast');
      if(picker){const option=[...picker.options].find(item=>comparisonCaption(item.textContent)===comparisonCaption(label)||item.value===label);if(option){picker.value=option.value;picker.dispatchEvent(new win.Event('change',{bubbles:true}));picker.closest('label')?.setAttribute('hidden','');}}
      for(const [index,menu] of (plot.layout.updatemenus||[]).entries()){
        const chosen=(menu.buttons||[]).find(button=>comparisonCaption(button.label)===comparisonCaption(label));if(!chosen)continue;
        if(chosen.method==='update')await win.Plotly.update(plot,chosen.args[0]||{},comparisonLayout(chosen.args[1]||{}),chosen.args[2]);
        else if(chosen.method==='restyle')await win.Plotly.restyle(plot,...chosen.args);
        await win.Plotly.relayout(plot,{[`updatemenus[${index}].visible`]:false});
      }
      frame.dataset.appliedContrast=selection;
    }catch(error){$('plotMessage').textContent='Could not display the selected comparison: '+String(error.message||error);console.warn('Comparison synchronization failed',error);throw error;}
  }
  const plotGuides={
    de:{
      'Volcano':'What it shows: effect size versus statistical significance. What to learn: genes far left/right with high significance are the strongest down/up-regulated candidates.',
      'MA plot':'What it shows: fold change across mean normalized expression using the selected display scale. What to learn: whether effect sizes depend on abundance and whether low-count genes are especially variable.',
      'Circos':'What it shows: each gene is placed at its genomic coordinate on the contigs or replicons you select, and differential expression is shown only as radial bars, without endpoint bubbles. Red bars indicate up-regulation and green bars indicate down-regulation, with one ring per contrast. What to learn: genomic hot regions where neighboring genes or operons respond together and whether different treatments perturb the same or different genomic neighborhoods.',
      'Genome region':'What it shows: a two-panel genomic neighborhood view for the contigs or replicons you select. The upper panel uses gene-width bars for differential-expression values, while the lower panel shows directional gene arrows spanning each gene’s real start-to-end interval on verified + and − strand lanes. Multiple checked contigs are arranged as separate genomic windows in the same plot. What to learn: expression changes and local gene architecture together, including operon-like neighborhoods, strand orientation, gene length, and coordinated regulation of neighboring genes.',
      'Scatter':'What it shows: the relationship between two numeric variables for every gene, with optional color and point-size encoding when an additional variable is useful. What to learn: correlations, outliers, and genes that deviate from the overall trend without needing a separate bubble-plot mode.',
      'Violin + box':'What it shows: the full distribution density together with the embedded box plot, median, quartiles, mean line, and outliers. What to learn: group differences, skew, multimodality, spread, and unusual observations in one view.',
      'Histogram':'What it shows: the frequency distribution of one numeric statistic for the contigs / replicons you choose, using an adjustable number of bins. What to learn: the global spread, skew, and tails of fold changes, scores, or expression, and whether that distribution differs when specific replicons are included or excluded.'
    },
    enrichment:{
      'Dot plot':'What it shows: enriched terms with effect/enrichment strength, significance, and gene-set size. What to learn: which biological processes are most strongly supported.',
      'Bar':'What it shows: enrichment scores or counts by term. What to learn: the highest-ranking pathways or GO terms.',
      'Scatter':'What it shows: relationships among enrichment statistics, with optional color and point-size encoding for extra dimensions. What to learn: terms that combine strong effect, significance, or coverage.',
      'Heatmap':'What it shows: enrichment values encoded by color. What to learn: patterns shared among terms, sources, contrasts, or groups.',
      'Network':'What it shows: terms/genes as connected nodes when edge relationships are available. What to learn: clusters of related functional themes.',
      'Histogram':'What it shows: the distribution of an enrichment statistic. What to learn: whether the result set is concentrated, skewed, or dominated by extremes.'
    },
    network:{
      'Network':'What it shows: genes/modules as nodes and inferred relationships as edges. What to learn: hubs, modules, and highly connected regulatory or co-expression structure.',
      'Scatter':'What it shows: the relationship between two network statistics, with optional color and point-size encoding for extra dimensions. What to learn: hubs or edges that depart from the overall relationship.',
      'Bar':'What it shows: a network score for selected genes, modules, or edges. What to learn: the strongest hubs, modules, or interactions.',
      'Violin + box':'What it shows: distribution density with an embedded box plot, median, quartiles, mean line, and outliers. What to learn: spread, skew, multimodality, and differences among network groups.',
      'Heatmap':'What it shows: network or expression values encoded by color. What to learn: blocks of coordinated relationships.',
      'Line':'What it shows: an ordered trend in a network statistic. What to learn: changes across ranked or ordered nodes/edges.',
      'Histogram':'What it shows: the frequency distribution of a network statistic. What to learn: whether most relationships are weak with a small strong tail or broadly distributed.'
    },
    combined:{
      'Network':'What it shows: genes, proteins, terms, or modules as connected nodes using the edge columns in the selected combined-analysis table. What to learn: hubs, communities, and shared biological structure across the integrated result.',
      'Dot plot':'What it shows: integrated terms or pathways as points that can combine magnitude, significance, and mapped-gene count. What to learn: results supported by both a strong statistic and broad gene coverage.',
      'Bar':'What it shows: one integrated-analysis value compared across genes, terms, pathways, or modules. What to learn: the highest-ranking categories in the selected result table.',
      'Scatter':'What it shows: the relationship between two numeric values in the integrated result, with optional colour and size encodings. What to learn: concordance, trade-offs, clusters, and outliers across evidence types.',
      'Heatmap':'What it shows: an integrated numeric value encoded by colour across the chosen row and column categories. What to learn: blocks of shared pathway, module, or condition behavior.',
      'Line':'What it shows: an integrated statistic across an ordered variable. What to learn: trends, transitions, and abrupt changes along the selected ordering.',
      'Histogram':'What it shows: the frequency distribution of one integrated-analysis statistic. What to learn: its centre, spread, skew, and extreme tail.'
    }
  };
  function updatePlotGuide(){
    if(functionalExploreActive()){feUpdateGuide();return;}
    if(specializedActive()){specializedGuide();return;}
    const type=$('plotType').value,guide=type==='Heatmap'&&['enrichment','combined'].includes(moduleName)?'What it shows: Term enrichment significance (−log₁₀ adjusted p). Upregulated and downregulated refer to expression in the first group versus the second group of the selected contrast; both directions pools these gene sets. What to learn: A stronger color indicates stronger enrichment evidence, not higher gene expression or pathway activation.':plotGuides[moduleName]?.[type]||'';
    const match=guide.match(/^What it shows:\s*(.*?)\s*What to learn:\s*(.*)$/i);
    if(match){$('plotGuide').innerHTML=`<p><strong>What it shows</strong><span>${esc(match[1])}</span></p><p><strong>What to learn</strong><span>${esc(match[2])}</span></p>`;}
    else {$('plotGuide').textContent=guide||'Choose variables to explore this result table interactively.';}
  }

  function plotFunctionForType(type) {
    const mapping={'Volcano':traceVolcano,'MA plot':tracesScatter,'Circos':traceCircos,'Genome region':traceGenomeRegion,'Scatter':tracesScatter,'Line':tracesScatter,'Bar':tracesBar,'Violin + box':tracesDistribution,'Histogram':traceHistogram,'Heatmap':traceHeatmap,'Dot plot':traceDot,'Network':traceNetwork};
    return mapping[type]||renderPlot;
  }
  function actualPlotCode() {
    const type=$('plotType').value,fn=plotFunctionForType(type),settings={module:moduleName,plot_type:type,table:state.table?.sheet_name||state.table?.label||'',roles:state.roles,fold_change_display:foldScaleLabel(),theme:$('theme').value,drag_mode:$('dragMode').value,show_grid:$('showGrid').checked,show_legend:$('showLegend').checked,show_labels:$('showLabels').checked};
    let helpers='';if(enhancedHistogramSupported()&&type==='Histogram'){Object.assign(settings,{show_statistics_on_plot:!!$('showHistogramStatisticsOnPlot')?.checked,statistics_guide_color:plotColor('histogramStatisticColor','#7b5d8e'),show_fitted_distribution:!!$('showHistogramFit')?.checked,histogram_fit_color:plotColor('histogramFitColor','#3b454d'),fit_family:$('histogramFitFamily')?.value||'Normal'});helpers='\n\n// Histogram statistics and analytical distribution-fit helpers\n'+`const HISTOGRAM_DATA_DOMAIN_TOP=${HISTOGRAM_DATA_DOMAIN_TOP};\n`+[enhancedHistogramSupported,validHexColor,plotColor,colorWithAlpha,wrapPlotHtml,plotlyLinearQuantile,distributionProperties,updateHistogramFitApplicability,renderHistogramStatistics,histogramStatisticTraces,histogramSDBandTraces,fitHistogramDistribution,histogramFitDensity,histogramFitTraces,histogramGuideLayout,histogramStatisticAnnotations].map(helper=>helper.toString()).join('\n\n');}
    return `// Actual browser plotting engine: Plotly.js\n// Current effective settings\nconst currentSettings = ${JSON.stringify(settings,null,2)};\n\n// Plot-specific trace constructor used by this report\n${fn.toString()}${helpers}\n\n// Shared renderer/layout used by every plot\n${renderPlot.toString()}`;
  }
  function pythonEquivalentCode() {
    const type=$('plotType').value,x=state.roles.x||'',y=state.roles.y||'',value=state.roles.value||'',color=state.roles.color||'',size=state.roles.size||'',label=state.roles.label||'',sheet=state.table?.sheet_name||0,file=state.table?.filename||'analysis results.xlsx';
    const q=v=>JSON.stringify(String(v||''));
    if(enhancedHistogramSupported()&&type==='Histogram'&&state.figure)return `import plotly.io as pio\n\n# Recreate the current Histogram, including selected data, fitted curves and statistics.\nfig = pio.from_json(${q(JSON.stringify(state.figure))})\nfig.show()\n`;
    const header=`import pandas as pd\nimport plotly.express as px\nimport plotly.graph_objects as go\n\n# Reproducible Python equivalent of the current interactive view.\n# The actual application uses Plotly.js in the browser; this code reproduces the same scientific mapping.\ndf = pd.read_excel(${q(file)}, sheet_name=${typeof sheet==='number'?sheet:q(sheet)})\n`;
    if(type==='Volcano')return header+`\nimport numpy as np\nx_col=${q(x)}\np_col=${q(y)}\nlabel_col=${q(label)}\ndf = df.dropna(subset=[x_col,p_col]).copy()\ndf['minus_log10_p'] = -np.log10(df[p_col].clip(lower=np.finfo(float).tiny))\nfig = px.scatter(df, x=x_col, y='minus_log10_p', hover_name=label_col or None, color=x_col, color_continuous_scale='RdYlBu_r')\nfig.add_vline(x=-1, line_dash='dash'); fig.add_vline(x=1, line_dash='dash')\nfig.add_hline(y=-np.log10(0.05), line_dash='dashdot')\nfig.update_layout(xaxis_title=${q(foldScaleLabel())}, yaxis_title='')\nfig.show()\n`;
    if(type==='MA plot')return header+`\nfig = px.scatter(df, x=${q(x)}, y=${q(y)}, hover_name=${q(label)} or None, log_x=True)\nfig.update_layout(xaxis_title='Mean normalized expression', yaxis_title=${q(foldScaleLabel())})\nfig.show()\n`;
    if(type==='Circos')return header+`\n# Genome-coordinate Circos differential-expression view.\n# The live report places each gene at its genomic angle and draws a radial segment\n# as radial bars from each track baseline: outward for positive effect, inward for negative effect.\nstart_col=${q(x)}\nlabel_col=${q(label)}\nseq_col=next((c for c in df.columns if c.lower() in ('seqid','contig','replicon','chromosome')), None)\neffect_cols=[c for c in df.columns if ('log2fold' in c.lower() or 'logfc' in c.lower())]\nif not start_col or start_col not in df.columns:\n    df=df.reset_index(drop=True).copy(); df['_position']=df.index+1; start_col='_position'\n# Calculate one cumulative genome angle per gene, adding a small gap between replicons.\n# genome_theta(...) is the cumulative coordinate-to-angle mapping used by the browser.\nfig=go.Figure()\nfor track_i,col in enumerate(effect_cols):\n    base=1+track_i*0.40\n    cap=max(0.5,float(df[col].abs().quantile(0.99)))\n    for _,row in df.dropna(subset=[col]).iterrows():\n        angle=genome_theta(row[start_col], row[seq_col] if seq_col else 'Genome')\n        delta=min(abs(float(row[col]))/cap,1.0)*0.17\n        end_radius=base + delta if row[col]>0 else base-delta\n        color='#e34a42' if row[col]>0 else '#3f78c5'\n        fig.add_trace(go.Barpolar(theta=[angle], r=[abs(end_radius-base)], base=[min(base,end_radius)], marker_color=color, showlegend=False))\n# Add chromosome/plasmid arcs and coordinate tick labels outside the DE tracks.\nfig.update_layout(polar=dict(radialaxis=dict(showticklabels=False,showgrid=False),angularaxis=dict(showticklabels=False,showgrid=False)))\nfig.show()\n`;
    if(type==='Genome region')return header+`\n# Detailed linear genome-region gene track.\n# Each gene is a filled directional polygon spanning its true genomic start/end.\n# Forward and reverse genes occupy separate lanes; there is no redundant DE bar panel.\n# In the live report, arrow color can encode DE status while selection is outlined.\nstart_col=next((c for c in df.columns if c.lower() in ('start','gene_start','position')), None)\nend_col=next((c for c in df.columns if c.lower() in ('end','gene_end','stop')), None)\nstrand_col=next((c for c in df.columns if c.lower()=='strand'), None)\nlabel_col=${q(label)} or next((c for c in df.columns if 'gene' in c.lower()), df.columns[0])\n# Sort a replicon by true coordinates and draw each gene as a strand-aware polygon.\n# The complete replicon remains loaded so pan/zoom never reveals an artificial blank region.\nfig=go.Figure()\n# See the Actual Plotly.js code tab for the exact polygon and linked-selection logic.\nfig.show()\n`;
    if(type==='Histogram'){const bins=Math.max(5,Math.min(200,Math.round(Number($('histogramBins').value)||40))),seq=genomeSeqColumn(),selected=seq?[...selectedGenomeContigs('Histogram')]:[];const filter=seq&&selected.length?`\ndf = df[df[${q(seq)}].astype(str).isin(${JSON.stringify(selected)})]`:'';return header+filter+`\nfig = px.histogram(df, x=${q(x||y)}, color=${q(color)} or None, nbins=${bins}, barmode='overlay', opacity=0.65)\nfig.show()\n`;}
    if(type==='Violin + box')return header+`\nfig = px.violin(df, x=${q(x)} or None, y=${q(y)}, box=True, points='all', hover_name=${q(label)} or None)\nfig.show()\n`;
    if(type==='Bar')return header+`\nfig = px.bar(df, x=${q(x)}, y=${q(y)}, color=${q(color)} or None, hover_name=${q(label)} or None)\nfig.show()\n`;
    if(type==='Heatmap')return header+`\n# For a simple gene/value heatmap:\nplot_df=df[[${q(x)},${q(value||y)}]].dropna().head(300).set_index(${q(x)})\nfig = px.imshow(plot_df.T, aspect='auto', color_continuous_scale=${q($('colorScale').value)})\nfig.show()\n`;
    if(type==='Network')return header+`\n# Network rendering requires source/target columns and a layout algorithm.\n# The application builds node positions interactively; NetworkX can reproduce this in Python.\nimport networkx as nx\nG=nx.from_pandas_edgelist(df, source=${q(x)}, target=${q(y)}, edge_attr=True)\npos=nx.spring_layout(G, seed=1)\nedge_x=[]; edge_y=[]\nfor a,b in G.edges():\n    edge_x += [pos[a][0],pos[b][0],None]; edge_y += [pos[a][1],pos[b][1],None]\nfig=go.Figure([go.Scatter(x=edge_x,y=edge_y,mode='lines',hoverinfo='skip'),go.Scatter(x=[pos[n][0] for n in G],y=[pos[n][1] for n in G],mode='markers+text',text=list(G))])\nfig.show()\n`;
    const ctor=type==='Line'?'px.line':'px.scatter';
    return header+`\nfig = ${ctor}(df, x=${q(x)}, y=${q(y)}, color=${q(color)} or None, hover_name=${q(label)} or None${type==='Scatter'&&size?`, size=${q(size)}`:''})\nfig.show()\n`;
  }
  function specializedFigureJson(){
    const frame=currentSpecializedFrame();if(typeof frame?.__braFigureJson==='string'&&frame.__braFigureJson)return frame.__braFigureJson;try{const graph=frame?.contentDocument?.querySelector('.js-plotly-plot');if(!graph?.data||!graph?.layout)return '';return JSON.stringify({data:graph.data,layout:graph.layout},(key,value)=>key.startsWith('_')||typeof value==='function'?undefined:value,2);}catch(_err){return '';}
  }
  function requestSpecializedFigureCode(){
    const frame=currentSpecializedFrame();if(!frame?.contentWindow)return 0;const requestId=++state.specializedCodeRequest;frame.__braCodeRequest=requestId;frame.contentWindow.postMessage({type:'bra-specialized-code-request',requestId},'*');return requestId;
  }
  function isKeggSpecialized(){return specializedFilename()==='kegg_pathway_maps_interactive.html';}
  function keggSpecializedCode(mode){
    if(mode==='python')return `from pathlib import Path
import subprocess
import sys

# The KEGG expression-map generator reads the existing DE result and cached/native
# KEGG PNG + KGML resources, then writes the self-contained SVG/JavaScript viewer.
config = Path('configuration.json')
generator = Path('Application/Modules/Shared Downstream Components/Python/kegg_pathway_maps.py')
subprocess.run([sys.executable, str(generator), str(config)], check=True)

# kegg_pathway_maps.py prepares pathway/node/gene records and embeds the native
# KEGG diagram. kegg_pathway_viewer.html renders SVG overlays, DE colours, marker
# sizes, pan/zoom/selection, and linked gene/pathway interactions in the browser.
`;
    const frame=currentSpecializedFrame(),doc=frame?.contentDocument;if(!doc)return 'The KEGG SVG / JavaScript renderer is not available in this report frame.';
    const control=id=>doc.getElementById(id),settings={pathway:control('currentPath')?.textContent||control('pathwayId')?.value||'',contrast:control('contrast')?.value||'',colour_mode:control('colourMode')?.value||'',log2_fc_limit:control('scale')?.value||'',drag_mode:control('dragMode')?.value||''};
    const scripts=[...doc.querySelectorAll('script:not([type="application/json"])')].map(node=>String(node.textContent||'').trim()).filter(code=>code.length>200);
    return `// Actual browser engine: native KEGG diagram with SVG / JavaScript overlays
// Current effective settings
const currentSettings = ${JSON.stringify(settings,null,2)};

// Renderer source embedded in the current KEGG report (mapData JSON intentionally omitted)
${scripts.join('\n\n')||'// Renderer source is unavailable in this legacy report.'}`;
  }
  function specializedPlotCode(mode){
    if(isKeggSpecialized())return keggSpecializedCode(mode);
    const frame=currentSpecializedFrame();if(frame?.__braCapabilities?.nativeRCode)return frame.__braNativeCode?.[mode==='python'?'recipe':'rendererSource']||'Native R code is unavailable from this report frame. The renderer is R/go_binary_cut_plot.R; no Plotly figure is used.';
    const figure=specializedFigureJson(),filename=specializedFilename()||'specialized analysis';if(!figure)return `Preparing the current ${filename} code session…`;
    if(mode==='python'){const encodedFigure=JSON.stringify(figure);return `import plotly.io as pio\n\n# Recreate the current ${filename} Plotly session, including appearance settings.\nfigure = pio.from_json(${encodedFigure})\nfigure.show()\n`;}
    return `// Recreate the current ${filename} Plotly session.\nconst figure = ${figure};\nPlotly.newPlot('plot', figure.data, figure.layout, {responsive: true, displaylogo: false});\n`;
  }
  function updatePlotCodeView({refresh=true}={}) {
    if(functionalExploreActive()){fePlotCode();return;}
    const mode=$('plotCodeMode').value,kegg=isKeggSpecialized(),actualOption=$('plotCodeMode')?.querySelector('option[value="actual"]');if(actualOption)actualOption.textContent=kegg?'Actual KEGG SVG / JavaScript code':'Actual Plotly.js code';if($('plotCodeIntro'))$('plotCodeIntro').textContent=kegg?'For scientific transparency, the first view shows the actual SVG / JavaScript renderer used by the KEGG map. A reproducible Python reconstruction recipe is also provided. The statistical-analysis tab remains the R source used to generate the DE result table.':'For scientific transparency, the first view shows the actual Plotly.js logic used by this interactive report. A reproducible Python equivalent is also provided. The statistical-analysis tab shows the R source used to generate the DE/GO/Network result tables.';
    const native=Boolean(currentSpecializedFrame()?.__braCapabilities?.nativeRCode),recipeOption=$('plotCodeMode')?.querySelector('option[value="python"]');if(recipeOption)recipeOption.textContent=native?'Reproduce from cached GO matrix':'Reproducible Python';if(native){if(actualOption)actualOption.textContent='Actual R renderer';$('plotCodeIntro').textContent='These companions use native simplifyEnrichment / ComplexHeatmap, not Plotly. Inspect the actual R renderer or reproduce the current view from cached similarities and certified cluster assignments without recalculating analysis.';}
    if(deEvidenceKey()&&mode!=='analysis'){
      if(actualOption)actualOption.textContent='Plotly.js figure recipe';
      $('plotCodeIntro').textContent='Recreate the current DE plot with the displayed data and appearance.';
      $('plotCodeText').textContent=deEvidenceCode(mode);
      $('plotCodeStatus').textContent='This recipe uses the data already embedded in the report.';
      return;
    }
    const specialized=specializedActive();$('plotCodeText').textContent=mode==='analysis'?(state.analysisSource||'The statistical-analysis R source was not embedded in this legacy report. Re-run the analysis with the current software version.'):specialized?specializedPlotCode(mode):(mode==='python'?pythonEquivalentCode():actualPlotCode());if(specialized&&!kegg&&mode!=='analysis'&&refresh)requestSpecializedFigureCode();
    $('plotCodeStatus').textContent=mode==='analysis'?'This is the R analysis source embedded when the result report was created.':kegg?(mode==='python'?'This recipe rebuilds the KEGG data/viewer from an existing DE configuration without claiming the custom map is Plotly.':'This is the SVG / JavaScript renderer from the current KEGG iframe; the embedded map-data JSON is intentionally omitted.'):specialized?(mode==='python'?'This Python session recreates the current specialized Plotly figure and its applied appearance settings.':'This is a complete Plotly.js session for the current specialized figure and applied appearance settings.'):(mode==='actual'?'This is the actual Plotly.js plotting function used by the report, plus the current variable/settings mapping.':'This Python code is a reproducible equivalent for learning/verification; the live interactive report itself is rendered by Plotly.js.');
    if(native&&mode!=='analysis')$('plotCodeStatus').textContent=mode==='python'?'Runnable R drawing recipe for the current ontology/view. Uses cached matrices and assignments only; adjust the relative renderer path to your application folder.':'Actual application R renderer source. The cached-view recipe tab invokes only its drawing function; no analyses are rerun.';
  }
  function openPlotCodeDialog(){$('plotCodeDialog').showModal();updatePlotCodeView();}
  function renderGenericLineColorControls(){
    const section=$('genericLineColorControls'),list=$('genericLineColorList');if(!section||!list)return;
    const active=['enrichment','network','combined'].includes(moduleName)&&$('plotType')?.value==='Line';if(!active){section.hidden=true;list.replaceChildren();return;}
    const group=usableGroup(state.roles.color),groups=[...groupRows(group,state.rows).keys()].map(String),names=groups.length?groups:['Line'];
    list.replaceChildren();names.forEach((name,index)=>{const key=`${state.table?.key||''}\u0000${name}`,fallback=repliconPalette[index%repliconPalette.length];if(!state.genericSeriesColors.has(key))state.genericSeriesColors.set(key,fallback);const label=document.createElement('label'),span=document.createElement('span'),input=document.createElement('input');span.textContent=group?renamedModule(name):'Line color';input.type='color';input.value=colorToHex(state.genericSeriesColors.get(key),fallback);input.dataset.series=name;input.setAttribute('aria-label',(group?renamedModule(name):'Line')+' color');input.addEventListener('input',()=>{state.genericSeriesColors.set(key,colorToHex(input.value,fallback));scheduleRender();});label.append(span,input);list.append(label);});section.hidden=false;
  }
  function genericSeriesColor(name,index=0){const key=`${state.table?.key||''}\u0000${String(name)}`;return colorToHex(state.genericSeriesColors.get(key),repliconPalette[index%repliconPalette.length]);}
  const functionalPrimaryHomes=new Map();
  const functionalPrimaryControlIds=['aggregationControl','barOrientationControl','networkLayoutControl','networkEdgesControl','histogramOptions'];
  let functionalHistogramScaleHome=null;
  function restoreFunctionalPrimaryControls(){
    const top=$('functionalPrimaryControls');functionalPrimaryControlIds.forEach(id=>{const control=$(id);if(control&&!functionalPrimaryHomes.has(id))functionalPrimaryHomes.set(id,{parent:control.parentNode,next:control.nextSibling});});functionalPrimaryControlIds.forEach(id=>{const control=$(id),home=functionalPrimaryHomes.get(id);if(control&&home?.parent&&control.parentNode!==home.parent)home.parent.insertBefore(control,home.next?.parentNode===home.parent?home.next:null);});if(top)top.hidden=true;
    const scale=$('foldChangeScaleControl'),home=functionalHistogramScaleHome;if(scale&&home?.parent)home.parent.insertBefore(scale,home.next?.parentNode===home.parent?home.next:null);functionalHistogramScaleHome=null;
  }
  function placeFunctionalPrimaryControls(type){
    const top=$('functionalPrimaryControls'),functional=['enrichment','network','combined'].includes(moduleName);if(!top)return;
    restoreFunctionalPrimaryControls();
    if(specializedActive()){top.hidden=true;return;}
    const active=!functional?[]:type==='Network'?['networkLayoutControl','networkEdgesControl']:type==='Bar'?(aggregationApplicable(type)?['aggregationControl','barOrientationControl']:['barOrientationControl']):type==='Heatmap'?(aggregationApplicable(type)?['aggregationControl']:[]):type==='Histogram'?['histogramOptions']:[];
    active.forEach(id=>{const control=$(id);if(control)top.appendChild(control);});top.hidden=!active.length;
    const scale=$('foldChangeScaleControl'),options=$('histogramOptions');if(functional&&type==='Histogram'&&scale&&options&&isEffectColumn(state.roles.x)){functionalHistogramScaleHome={parent:scale.parentNode,next:scale.nextSibling};scale.hidden=false;options.insertBefore(scale,$('histogramBinsControl'));}
  }
  function suppressGenericAppearanceControlsForSpecialized(){
    if(!specializedActive())return;restoreFunctionalPrimaryControls();
    ['functionalPrimaryControls','dataColorControls','aggregationControl','barOrientationControl','networkLayoutControl','networkEdgesControl','histogramBinsControl','pointSizeControl','opacityControl','showLabelsControl','showLegendControl','showGridControl','themeControl','colorScaleControl','foldChangeScaleControl','genericNetworkColorControls','genericLineColorControls'].forEach(id=>{const control=$(id);if(control)control.hidden=true;});
    if($('showLegendControl'))$('showLegendControl').hidden=!currentSpecializedFrames().some(frame=>frame.__braCapabilities?.legend===true);
  }
  function placeDEFoldChangeScale(type,isDE){
    const scale=$('foldChangeScaleControl'),title=$('plotTitleControls');if(!scale||!title)return;
    const supported=['Volcano','Circos','Genome region','Histogram','Scatter','Violin + box'],optionId={Volcano:'volcanoOptions',Circos:'circosOptions','Genome region':'genomeRegionOptions',Histogram:'histogramOptions'}[type],visible=isDE&&supported.includes(type);
    scale.hidden=!visible;
    $('foldChangeScale').closest('label').hidden=!visible;
    if(!visible){title.parentNode.insertBefore(scale,title);return;}
    const options=optionId?$(optionId):null;
    if(options){title.parentNode.insertBefore(options,title);const heading=options.querySelector('h3');options.insertBefore(scale,heading?.nextSibling||options.firstChild);}
    else title.parentNode.insertBefore(scale,title);
  }
  function updateRelevantControls() {
    if(specializedActive()){updateSpecializedCapabilityControls();return;}
    const type=$('plotType').value,colorRole=state.roles.color,sizeRoleName=state.roles.size,isDE=moduleName==='de';
    $('functionalHistogramMetricControl').hidden=!functionalOraHistogram();
    if(enhancedHistogramSupported()&&$('histogramBinsControl'))$('histogramBinsControl').hidden=type!=='Histogram'||specializedActive();
    if($('histogramDistributionControls'))$('histogramDistributionControls').hidden=!enhancedHistogramSupported()||type!=='Histogram'||specializedActive();
    syncSelectedDataColorControl(type);
    const functional=['enrichment','network','combined'].includes(moduleName),genericNetwork=functional&&type==='Network',axisTitlesApplicable=type!=='Circos'&&!genericNetwork,selectionInfoApplicable=(isDE&&['Volcano','Scatter'].includes(type))||(functional&&['Scatter','Dot plot','Line'].includes(type)),plotLabelsApplicable=['Scatter','Dot plot','Line','Network','Genome region'].includes(type)&&(['Network','Genome region'].includes(type)||Boolean(state.roles.label));
    if($('axisTitleInputs'))$('axisTitleInputs').hidden=!axisTitlesApplicable;
    if($('zTitleControl'))$('zTitleControl').hidden=true;if($('axisTitleInputs'))$('axisTitleInputs').classList.remove('has-z-axis');
    if($('axisTitleToggle'))$('axisTitleToggle').hidden=!axisTitlesApplicable;
    if($('axisSpacingControls'))$('axisSpacingControls').hidden=genericNetwork;
    if($('selectionInfoControls'))$('selectionInfoControls').hidden=!selectionInfoApplicable;
    if($('showLabelsControl'))$('showLabelsControl').hidden=!plotLabelsApplicable;
    const functionalNoLegend=functional&&['Bar','Scatter'].includes(type);
    if(genericNetwork||functionalNoLegend)$('showLegend').checked=false;if(genericNetwork)$('showGrid').checked=false;
    if(type==='Heatmap'&&functional)$('showGrid').checked=false;
    if($('showGridControl'))$('showGridControl').hidden=type==='Circos'||genericNetwork||(functional&&type==='Heatmap');
    if($('showLegendControl'))$('showLegendControl').hidden=genericNetwork||functionalNoLegend;
    if($('themeControl'))$('themeControl').hidden=genericNetwork;
    placeDEFoldChangeScale(deEvidenceKey()==='effect'?'Volcano':type,isDE);if(type==='Violin + box')$('foldChangeScaleControl').after($('violinOptions'));updateDELFCDIsplayControl();
    const statusPlot=isDE&&['Volcano','Circos','Genome region'].includes(type),generalControl=$('generalDataColorControl'),selectedControl=$('selectedDataColorControl'),generalLabel=$('generalDataColorLabel'),selectedLabel=$('selectedDataColorLabel'),semantic=$('deSemanticColorControls');
    if(semantic)semantic.hidden=!statusPlot;
    const hideGeneral=functional&&['Network','Heatmap','Line'].includes(type);
    if(generalControl)generalControl.hidden=statusPlot||hideGeneral||(type==='Histogram'&&histogramComparisonNames().length>1);
    if(selectedControl)selectedControl.hidden=(isDE&&['Histogram','Violin + box'].includes(type))||(functional&&['Network','Heatmap','Line','Histogram'].includes(type));
    if(generalLabel){generalLabel.textContent=type==='Bar'?'Bar color':type==='Dot plot'?'Dot color':type==='Histogram'?'Histogram bar color':type==='Violin + box'?'Violin / outlier color':(['MA plot','Scatter'].includes(type)?'Point color':'General point / bar color');}
    if(selectedLabel){selectedLabel.textContent=type==='Bar'?'Selected bar color':type==='Dot plot'?'Selected dot color':type==='Circos'?'Selected Circos gene':type==='Genome region'?'Selected genome gene':(['MA plot','Scatter'].includes(type)?'Selected point color':'Selected data color');}
    // The DE studio intentionally keeps only controls that have a clear,
    // plot-specific biological use.  Bar orientation/aggregation, heatmap
    // colour scales, and network layout/edge limits belong to other modules.
    $('barOrientationControl').hidden=isDE||type!=='Bar';
    $('aggregationControl').hidden=isDE||!['Bar','Heatmap'].includes(type)||!aggregationApplicable(type);
    $('colorScaleControl').hidden=isDE||!(type==='Heatmap'||(['Scatter','Dot plot'].includes(type)&&colorRole&&columnKind(colorRole)==='numeric'));
    $('networkLayoutControl').hidden=isDE||type!=='Network';
    $('networkEdgesControl').hidden=isDE||type!=='Network';
    placeFunctionalPrimaryControls(type);
    if($('genericNetworkColorControls'))$('genericNetworkColorControls').hidden=type!=='Network';
    $('pointSizeControl').hidden=isDE||!['Scatter','Dot plot'].includes(type)||Boolean(sizeRoleName);
    if($('opacityControl'))$('opacityControl').hidden=isDE;
    renderGenericLineColorControls();
    const labelRole=document.querySelector('.role[data-role="label"]');if(labelRole)labelRole.hidden=type==='Histogram';
    const sizeRole=document.querySelector('.role[data-role="size"]');if(sizeRole)sizeRole.hidden=!['Scatter','Dot plot'].includes(type);
  }
function updateSpecialOptions() { const type=$('plotType').value;if($('histogramComparisonColors'))$('histogramComparisonColors').hidden=type!=='Histogram'||histogramComparisonNames().length<2; $('volcanoOptions').style.display=type==='Volcano'?'block':'none'; $('histogramOptions').style.display=type==='Histogram'?'block':'none'; $('violinOptions').style.display=type==='Violin + box'?'block':'none'; $('circosOptions').style.display=type==='Circos'?'block':'none'; $('genomeRegionOptions').style.display=type==='Genome region'?'block':'none'; $('dragMode').value='pan'; if(['Histogram','Circos','Genome region'].includes(type))updateContigSelector(type); if(type==='Violin + box'&&moduleName==='de')updateContigSelector('Violin'); updateRelevantControls(); updatePlotGuide(); }
  function prettyAxisName(name){if(!name)return '';if(moduleName==='de'&&isEffectColumn(name))return foldScaleLabel()+(/shrunken/i.test(name)?' (shrunken)':' (original)');const known={baseMean:'Mean normalized expression',FDR:'Adjusted p-value',padj:'Adjusted p-value',pvalue:'P-value',PValue:'P-value'};return known[name]||String(name).replace(/_/g,' ').replace(/([a-z])([A-Z])/g,'$1 $2').replace(/\s+/g,' ').trim();}
  function defaultAxisTitles(type) {
    if(type==='Volcano') return [prettyAxisName(state.roles.x),'−log₁₀('+prettyAxisName(state.roles.y)+')'];
    if(type==='MA plot') return ['Mean normalized expression',prettyAxisName(state.roles.y)];
    if(type==='Dot plot'&&['enrichment','combined'].includes(moduleName)) return [prettyAxisName(state.roles.x)||'Enrichment score',prettyAxisName(state.roles.y)||'Term'];
    if(type==='Bar'&&['enrichment','combined'].includes(moduleName)&&$('barOrientation').value==='v')return ['',prettyAxisName(state.roles.y)];
    if(type==='Bar'&&$('barOrientation').value==='h') return [prettyAxisName(state.roles.y),['enrichment','combined'].includes(moduleName)?'':prettyAxisName(state.roles.x)];
    if(type==='Histogram'&&functionalOraHistogram())return [functionalHistogramTitle(),$('functionalHistogramMetric').value==='go'?'Number of GO terms':'Number of terms'];
    if(type==='Histogram') return [prettyAxisName(state.roles.x||state.roles.y),'Frequency'];
    if(type==='Violin + box') return [prettyAxisName(state.roles.x)||'Group',prettyAxisName(state.roles.y)||'Value'];
    if(type==='Heatmap') return [prettyAxisName(state.roles.x),prettyAxisName(state.roles.y)||prettyAxisName(state.roles.value)];
    if(type==='Genome region') return ['Genomic position',foldScaleLabel()];
    if(type==='Network'||type==='Circos') return ['',''];
    return [prettyAxisName(state.roles.x),prettyAxisName(state.roles.y)];
  }
  function applyDefaultAxisTitles(type) {
    if(deEvidenceKey())return;
    const titles=defaultAxisTitles(type);$('xTitle').value=titles[0];$('yTitle').value=titles[1];
  }
  function lowCardinalityCategorical(patterns=[], maximum=18) {
    for (const pattern of patterns) {
      const found=state.columns.find(c=>c.kind==='categorical'&&pattern.test(c.name)&&c.unique>0&&c.unique<=maximum);
      if(found)return found.name;
    }
    const found=state.columns.find(c=>c.kind==='categorical'&&c.unique>0&&c.unique<=maximum&&!/^(gene([ _]?id)?|locus([ _]?tag)?|symbol|term([ _]?(id|name))?|description|node)$/i.test(c.name));
    return found?found.name:null;
  }
  function columnNumericFraction(name){if(!name||!state.rows.length)return 0;let seen=0,ok=0;for(const row of state.rows.slice(0,Math.min(2000,state.rows.length))){const v=row[name];if(v===null||v===undefined||v==='')continue;seen++;if(numeric(v)!==null)ok++;}return seen?ok/seen:0;}
  function numericByPattern(patterns,fallback=false){for(const pattern of patterns){const found=state.columns.find(c=>pattern.test(c.name)&&columnNumericFraction(c.name)>=.35);if(found)return found.name;}if(fallback){const found=state.columns.find(c=>columnNumericFraction(c.name)>=.75);return found?found.name:null;}return null;}
  function numericByPatternExcluding(exclude,patterns=[],fallback=true){for(const pattern of patterns){const found=state.columns.find(c=>c.name!==exclude&&pattern.test(c.name)&&columnNumericFraction(c.name)>=.35);if(found)return found.name;}if(fallback){const found=state.columns.find(c=>c.name!==exclude&&columnNumericFraction(c.name)>=.75);return found?found.name:null;}return null;}
  function preferredNumeric(patterns=[]) {
    const named=firstColumn(patterns,'numeric',false);
    return named||firstColumn([],'numeric',false);
  }
  function secondNumeric(exclude, patterns=[]) {
    for(const pattern of patterns){const found=state.columns.find(c=>c.kind==='numeric'&&c.name!==exclude&&pattern.test(c.name));if(found)return found.name;}
    const found=state.columns.find(c=>c.kind==='numeric'&&c.name!==exclude);return found?found.name:null;
  }

  function autoAssign() {
    const type = $('plotType').value;
    updateSpecialOptions();
    state.roles = {x:null,y:null,value:null,color:null,size:null,label:null};
    if (type === 'Volcano') {
      state.roles.x = firstColumn([/log2.*fold/i,/logfc/i,/effect/i], 'numeric');
      state.roles.y = firstColumn([/^padj$/i,/fdr/i,/adj.*p/i,/pvalue/i,/p\.value/i], 'numeric');
      state.roles.label = firstColumn([/gene.*id/i,/locus/i,/symbol/i,/^id$/i],null,false);
    } else if (type === 'MA plot') {
      state.roles.x = firstColumn([/basemean/i,/logcpm/i,/aveexpr/i,/mean.*expression/i], 'numeric');
      state.roles.y = firstColumn([/log2.*fold/i,/logfc/i], 'numeric');
      state.roles.label = firstColumn([/gene.*id/i,/locus/i,/symbol/i,/^id$/i],null,false);
    } else if (type === 'Circos') {
      state.roles.x = numericByPattern([/^start$/i,/gene.*start/i,/position/i], false);
      state.roles.y = numericByPattern([/log2.*fold/i,/logfc/i,/effect/i], false);
      state.roles.value = numericByPattern([/^padj$/i,/fdr/i,/adj.*p/i,/pvalue/i,/p\.value/i], false);
      state.roles.color = firstColumn([/^seqid$/i,/^contig$/i,/replicon/i,/chromosome/i], null, false);
      state.roles.label = firstColumn([/gene.*id/i,/locus/i,/symbol/i,/^id$/i],null,false);
    } else if (type === 'Genome region') {
      state.roles.x = numericByPattern([/^start$/i,/gene.*start/i,/position/i], false);
      state.roles.y = numericByPattern([/log2.*fold/i,/logfc/i,/effect/i], false);
      state.roles.value = numericByPattern([/^padj$/i,/fdr/i,/adj.*p/i,/pvalue/i,/p\.value/i], false);
      state.roles.color = firstColumn([/^seqid$/i,/^contig$/i,/replicon/i,/chromosome/i], null, false);
      state.roles.label = firstColumn([/gene.*id/i,/locus/i,/symbol/i,/^id$/i],null,false);
    } else if (type === 'Dot plot' && ['enrichment','combined'].includes(moduleName)) {
      state.roles.y = firstColumn([/term.*name/i,/description/i,/pathway/i,/term.*id/i],null,false);
      state.roles.x = numericByPattern([/rich.*factor/i,/fold.*enrichment/i,/^z.*score$/i,/gene.*ratio.*numeric/i,/^count$/i],true);
      state.roles.size = numericByPattern([/^count$/i,/significant.*genes/i,/gene.*set.*size/i,/set.*size/i],false);
      state.roles.color = numericByPattern([/^p\.adjust$/i,/^padj$/i,/fdr/i,/qvalue/i,/pvalue/i],false);
      state.roles.label = firstColumn([/^id$/i,/term.*id/i,/pathway.*id/i,/description/i],null,false);
    } else if (type === 'Network') {
      state.roles.x = firstColumn([/^source$/i,/from/i,/regulator/i,/gene1/i],null,false);
      state.roles.y = firstColumn([/^target$/i,/to/i,/gene2/i],null,false);
      state.roles.value = firstColumn([/weight/i,/score/i,/correlation/i,/importance/i], 'numeric',false);
      state.roles.color = firstColumn([/module/i,/type/i,/sign/i],null,false);
    } else if (type === 'Heatmap') {
      state.roles.x = identityColumn() || firstColumn([/gene/i,/term/i,/module/i,/sample/i]);
      state.roles.y = lowCardinalityCategorical([/condition/i,/group/i,/module/i,/source/i,/direction/i],24);
      state.roles.value = preferredNumeric([/log2.*fold/i,/logfc/i,/expression/i,/value/i,/score/i,/correlation/i,/eigengene/i,/count/i]);
      if(['enrichment','combined'].includes(moduleName)){
        state.roles.x=firstColumn([/^Cluster$/i,/^contrast$/i,/^comparison$/i,/^direction$/i,/^source$/i],null,false);
        state.roles.y=firstColumn([/^Description$/i,/^term_name$/i,/^ID$/i,/^term_id$/i],null,false);
        state.roles.value=numericByPattern([/^p\.adjust$/i,/^p_adjust_BH$/i,/^padj$/i,/^FDR$/i,/^pvalue$/i,/^Count$/i,/^overlap_count$/i],false)||state.roles.value;
      }
      state.roles.label = identityColumn();
    } else if (type === 'Line' && ['enrichment','network','combined'].includes(moduleName) && /module.*(?:trend|expression)/i.test(String(state.table?.sheet_name||state.table?.label||''))) {
      state.roles.x=firstColumn([/^sample_id$/i,/^sample$/i,/^condition$/i],null,false);
      state.roles.y=numericByPattern([/^mean_zscore$/i,/^median_zscore$/i,/expression/i,/^value$/i],false);
      state.roles.color=firstColumn([/^module$/i],null,false);
      state.roles.label=state.roles.x;
    } else if (type === 'Scatter' || type === 'Line') {
      if(['enrichment','combined'].includes(moduleName)){
        state.roles.x = numericByPattern([/rich.*factor/i,/fold.*enrichment/i,/^z.*score$/i,/^count$/i,/gene.*set.*size/i,/^p\.adjust$/i],true);
        state.roles.y = numericByPatternExcluding(state.roles.x,[/^z.*score$/i,/fold.*enrichment/i,/rich.*factor/i,/^count$/i,/gene.*set.*size/i,/^p\.adjust$/i,/pvalue/i],true);
      }else{
        state.roles.x = preferredNumeric([/basemean/i,/mean.*expression/i,/logcpm/i,/aveexpr/i,/stat/i,/score/i,/count/i]);
        state.roles.y = secondNumeric(state.roles.x,[/log2.*fold/i,/logfc/i,/effect/i,/stat/i,/score/i,/value/i,/expression/i]);
      }
      state.roles.color = moduleName==='de'?null:lowCardinalityCategorical([/condition/i,/direction/i,/module/i,/source/i],18);
      state.roles.label = ['enrichment','combined'].includes(moduleName)?firstColumn([/description/i,/term.*name/i,/^id$/i,/pathway/i],null,false):identityColumn();
    } else if (type === 'Bar') {
      if(['enrichment','combined'].includes(moduleName))$('barOrientation').value='h';
      state.roles.x = identityColumn() || firstColumn([/gene/i,/term/i,/module/i],null,false);
      state.roles.y = preferredNumeric([/log2.*fold/i,/logfc/i,/effect/i,/score/i,/count/i,/value/i,/expression/i]);
      state.roles.color = moduleName==='de'?null:lowCardinalityCategorical([/condition/i,/direction/i,/module/i,/source/i],18);
      state.roles.label = identityColumn();
    } else if (type === 'Violin + box') {
      state.roles.x = lowCardinalityCategorical([/condition/i,/direction/i,/group/i,/module/i,/source/i],18);
      state.roles.y = preferredNumeric([/log2.*fold/i,/logfc/i,/effect/i,/score/i,/value/i,/expression/i,/count/i]);
      state.roles.color = null;
      state.roles.label = identityColumn();
    } else if (type === 'Histogram') {
      state.roles.x = preferredNumeric([/log2.*fold/i,/logfc/i,/effect/i,/stat/i,/score/i,/value/i,/expression/i,/count/i,/basemean/i]);
      state.roles.y = null;
      state.roles.color = (moduleName==='de' && $('contrastSelect')?.value==='__all__' && state.columns.some(c=>/^contrast$/i.test(c.name))) ? firstColumn([/^contrast$/i],null,false) : (moduleName==='de'?null:lowCardinalityCategorical([/condition/i,/direction/i,/module/i,/source/i],12));
      state.roles.label = null;
    } else {
      state.roles.x = firstColumn([/gene/i,/term/i,/module/i,/sample/i,/condition/i]) || firstColumn([], null);
      state.roles.y = firstColumn([/log2.*fold/i,/score/i,/value/i,/expression/i,/count/i,/correlation/i], 'numeric');
      state.roles.color = lowCardinalityCategorical([/condition/i,/module/i,/direction/i,/source/i],18);
      state.roles.label = identityColumn();
    }
    applyDELFCRoles(type);
    document.querySelectorAll('.role').forEach(el => {
      const role = el.dataset.role, variable = state.roles[role];
      el.classList.toggle('assigned', !!variable);
      el.querySelector('strong').textContent = variable || (['x','y'].includes(role) ? 'Drop variable' : 'Optional');
    });
    applyDefaultAxisTitles(type);
    renderPlot();
  }

  function enrichmentPlotRows(type,announce=true) {
    if(!['enrichment','combined'].includes(moduleName)||!['Scatter','Dot plot','Bar'].includes(type))return state.rows;
    const category=[state.roles.y,state.roles.x].find(role=>role&&columnKind(role)==='categorical'&&unique(state.rows.map(r=>r[role])).length>24);
    if(!category)return state.rows;
    const pcol=firstColumn([/^p\.adjust$/i,/^padj$/i,/fdr/i,/qvalue/i,/pvalue/i,/p\.value/i],'numeric',false);
    const score=firstColumn([/fold.*enrichment/i,/rich.*factor/i,/gene.*ratio/i,/minus.*log/i,/count/i],'numeric',false);
    const sorted=[...state.rows].sort((a,b)=>{if(pcol){const av=numeric(a[pcol]),bv=numeric(b[pcol]);if(av!==null||bv!==null)return (av??Infinity)-(bv??Infinity);}if(score){const av=numeric(a[score]),bv=numeric(b[score]);if(av!==null||bv!==null)return (bv??-Infinity)-(av??-Infinity);}return studioRowIndex(a)-studioRowIndex(b);});
    const kept=[],seen=new Set();for(const row of sorted){const key=String(row[category]??'');if(!key||seen.has(key))continue;seen.add(key);kept.push(row);if(kept.length>=24)break;}
    if(announce)state.categoryPlotNotice=`Showing the 24 strongest unique ${prettyAxisName(category).toLowerCase()} categories to keep labels readable. The linked spreadsheet retains all ${state.rows.length.toLocaleString()} loaded rows.`;
    return kept;
  }

  function tracesScatter(mode='markers') {
    const x=state.roles.x, y=state.roles.y, size=state.roles.size, label=state.roles.label; let group=state.roles.color;
    if (!x || !y) return [];
    const plotType=$('plotType').value,functional=['enrichment','network','combined'].includes(moduleName),xNumeric=columnNumericFraction(x)>=.35,yNumeric=columnNumericFraction(y)>=.35,plotRows=enrichmentPlotRows(plotType).filter(row=>(!xNumeric||displayedNumeric(row,x)!==null)&&(!yNumeric||displayedNumeric(row,y)!==null)),perf=PERFORMANCE_RENDERING,traceType=(plotRows.length>(perf?600:1500))?'scattergl':'scatter',scatterHover=plotType==='Scatter',pColumn=scatterHover&&moduleName==='de'?(state.columns||[]).find(column=>/^(padj|fdr|adj[._ ]?p([._ ]?val(ue)?)?|p\.adjust)$/i.test(String(column.name||'')))?.name:null,dotLabelRows=plotType==='Dot plot'?new Set(enrichmentPlotRows('Bar',false).map(row=>studioRowIndex(row))):null;
    if(!plotRows.length)return [];
    const rowLabels=rows=>label?rows.map(row=>dotLabelRows&&!dotLabelRows.has(studioRowIndex(row))?'':row[label]):undefined;
    const scatterCustom=rows=>functional?rows.map(row=>['__studio_rows__',studioRowIndex(row),String(row?.[identityColumn()]??`Row ${studioRowIndex(row)+1}`)]):scatterHover?rows.map(row=>[label?String(row?.[label]??''):`Row ${studioRowIndex(row)+1}`,pColumn?row?.[pColumn]:'',moduleName==='de'?deStatusForRow(row):'']):undefined;
    const scatterTemplate=functional?`<b>%{customdata[2]}</b><br>${esc(prettyAxisName(x))}: %{x}<br>${esc(prettyAxisName(y))}: %{y}<extra></extra>`:scatterHover?`<b>%{customdata[0]}</b><br>${esc(prettyAxisName(x))}: %{x}<br>${esc(prettyAxisName(y))}: %{y}${pColumn?`<br>${esc(prettyAxisName(pColumn))}: %{customdata[1]}`:''}${moduleName==='de'?'<br>Status: %{customdata[2]}':''}<extra></extra>`:undefined;
    if(group && columnKind(group)==='numeric') {
      const rows=plotRows;
      return [linkedTrace({type:traceType,mode:mode+($('showLabels').checked&&label?'+text':''),name:'Data',x:rows.map(r=>displayedValue(r,x)),y:rows.map(r=>displayedValue(r,y)),text:rowLabels(rows),textposition:'top center',hovertext:label?rows.map(r=>r[label]):undefined,customdata:scatterCustom(rows),hovertemplate:scatterTemplate,marker:{size:size?scaleSizes(rows.map(r=>displayedValue(r,size))):Number($('pointSize').value),color:rows.map(r=>displayedNumeric(r,group)),colorscale:$('colorScale').value,showscale:true,colorbar:{title:prettyAxisName(group)},opacity:Number($('opacity').value)},selected:{marker:{opacity:1,line:{width:3,color:selectedDataColor()}}},unselected:{marker:{opacity:.22}}},rows.map(r=>pointLink([studioRowIndex(r)])))];
    }
    group=usableGroup(group);
    const groups=groupRows(group,plotRows), traces=[];
    for (const [groupIndex,[name, rows]] of [...groups.entries()].entries()) {
      const sizes=size ? scaleSizes(rows.map(r=>displayedValue(r,size))) : Number($('pointSize').value);
      const seriesColor=plotType==='Line'?genericSeriesColor(name,groupIndex):(functional?generalDataColor():(group?undefined:generalDataColor()));
      traces.push(linkedTrace({type:traceType, mode: mode + ($('showLabels').checked && label ? '+text' : ''), name, x:rows.map(r=>displayedValue(r,x)), y:rows.map(r=>displayedValue(r,y)), text:rowLabels(rows), textposition:'top center', hovertext: label ? rows.map(r=>r[label]) : undefined, customdata:scatterCustom(rows), hovertemplate:scatterTemplate, line:plotType==='Line'?{color:seriesColor}:undefined, marker:{size:sizes,opacity:Number($('opacity').value),color:seriesColor},selected:{marker:{opacity:1,line:{width:3,color:selectedDataColor()}}},unselected:{marker:{opacity:.22}}},rows.map(r=>pointLink([studioRowIndex(r)]))));
    }
    return traces;
  }
  function tracesBar() {
    const x=state.roles.x, y=state.roles.y, group=state.roles.color, orientation=$('barOrientation').value, mode=$('aggregation').value;
    if (!x || !y) return [];
    const traces=[],plotRows=enrichmentPlotRows('Bar');
    for (const [name, rows] of groupRows(usableGroup(group && columnKind(group)!=='numeric' ? group : null),plotRows)) {
      let xv=[],yv=[],links=[];
      if(mode==='none'){xv=rows.map(r=>displayedValue(r,x));yv=rows.map(r=>displayedValue(r,y));links=rows.map(r=>pointLink([studioRowIndex(r)]));}
      else {const by=new Map();rows.forEach(r=>{const key=String(displayedValue(r,x)??'Missing');if(!by.has(key))by.set(key,{values:[],rows:[]});by.get(key).values.push(displayedValue(r,y));by.get(key).rows.push(studioRowIndex(r));});xv=[...by.keys()];yv=xv.map(key=>aggregate(by.get(key).values,mode));links=xv.map(key=>pointLink(by.get(key).rows));}
      const trace={type:'bar',name,x:orientation==='v'?xv:yv,y:orientation==='v'?yv:xv,orientation,opacity:Number($('opacity').value),marker:{color:['enrichment','network','combined'].includes(moduleName)?generalDataColor():(group?undefined:generalDataColor())},selected:{marker:{opacity:1,line:{width:3,color:selectedDataColor()}}},unselected:{marker:{opacity:.3}}};
      if(group&&columnKind(group)==='numeric'){trace.marker={color:rows.slice(0,xv.length).map(r=>displayedNumeric(r,group)),colorscale:$('colorScale').value,showscale:true,colorbar:{title:prettyAxisName(group)}};}
      traces.push(linkedTrace(trace,links));
    }
    return traces;
  }
  function plotlyLinearQuantile(sorted,probability){if(!sorted.length)return null;const position=Math.max(0,Math.min(sorted.length-1,probability*sorted.length-.5)),lower=Math.floor(position),upper=Math.ceil(position),fraction=position-lower;return (1-fraction)*sorted[lower]+fraction*sorted[upper];}
  function distributionSummary(values) {
    const sorted=values.map(numeric).filter(value=>value!==null).sort((a,b)=>a-b);if(!sorted.length)return null;
    const quantile=probability=>plotlyLinearQuantile(sorted,probability);
    const q1=quantile(.25),median=quantile(.5),q3=quantile(.75),iqr=q3-q1,lowerLimit=q1-1.5*iqr,upperLimit=q3+1.5*iqr,lowerFence=sorted.find(value=>value>=lowerLimit)??sorted[0],upperFence=[...sorted].reverse().find(value=>value<=upperLimit)??sorted[sorted.length-1];
    return {max:sorted[sorted.length-1],upperFence,q3,mean:sorted.reduce((sum,value)=>sum+value,0)/sorted.length,median,q1,lowerFence,min:sorted[0]};
  }
  function distributionProperties(values){
    const sorted=values.map(numeric).filter(value=>value!==null).sort((a,b)=>a-b),n=sorted.length,mean=n?sorted.reduce((sum,value)=>sum+value/n,0):null;
    const q1=plotlyLinearQuantile(sorted,.25),median=plotlyLinearQuantile(sorted,.5),q3=plotlyLinearQuantile(sorted,.75),min=n?sorted[0]:null,max=n?sorted[n-1]:null;
    const sampleVariance=n>=2?sorted.reduce((sum,value)=>sum+(value-mean)**2,0)/(n-1):null,sampleSD=sampleVariance===null?null:Math.sqrt(sampleVariance),standardized=sampleSD>0&&Number.isFinite(sampleSD)?sorted.map(value=>(value-mean)/sampleSD):[];
    const skewness=n>=3&&standardized.length?n/((n-1)*(n-2))*standardized.reduce((sum,value)=>sum+value**3,0):null;
    const excessKurtosis=n>=4&&standardized.length?n*(n+1)/((n-1)*(n-2)*(n-3))*standardized.reduce((sum,value)=>sum+value**4,0)-3*(n-1)**2/((n-2)*(n-3)):null;
    return Object.fromEntries(Object.entries({n,mean,median,sampleSD,sampleVariance,q1,q3,iqr:n?q3-q1:null,min,max,range:n?max-min:null,skewness,excessKurtosis}).map(([key,value])=>[key,Number.isFinite(value)?value:null]));
  }
  const HISTOGRAM_DATA_DOMAIN_TOP=.86;
  function enhancedHistogramSupported(){return ['de','enrichment','network','combined'].includes(moduleName);}
  function updateHistogramFitApplicability(series){
    const select=$('histogramFitFamily'),option=select?.querySelector('option[value="Log-normal"]');
    const skipped=series.filter(item=>!item.values.every(Number.isFinite)||!fitHistogramDistribution(item.values,'Log-normal',item.summary).fit),eligible=series.length-skipped.length;
    if(option){option.disabled=!eligible;option.textContent=!eligible?'Log-normal (not applicable to current data)':skipped.length?'Log-normal (partially applicable)':'Log-normal';}
    const switched=!eligible&&select?.value==='Log-normal';if(switched)select.value='Normal';
    return series.__logNormalApplicability={eligible,skipped,switched};
  }
  function renderHistogramStatistics(series){
    const target=$('histogramFitStatus');if(!target)return;
    const active=enhancedHistogramSupported()&&$('plotType').value==='Histogram',enabled=active&&$('showHistogramFit')?.checked,applicability=active?(series.__logNormalApplicability||updateHistogramFitApplicability(series)):null,logNormal=enabled&&$('histogramFitFamily')?.value==='Log-normal';
    const errors=enabled?(series.length?series.filter(item=>!item.fitResult?.fit&&!(logNormal&&applicability.skipped.includes(item))).map(item=>`${item.name}: ${item.fitResult?.message||'No valid fit.'}`):['No finite observations are displayed.']):[];
    if(applicability?.switched)errors.unshift('Log-normal is not applicable to the current displayed data; switched to Normal.');
    if(logNormal&&applicability.skipped.length){const reason=applicability.skipped.every(item=>item.values.some(value=>value<=0))?'displayed values must be strictly positive.':'at least two strictly positive displayed values with nonzero logarithmic spread are required.';errors.unshift(`Log-normal fit skipped for ${applicability.skipped.map(item=>item.name).join(', ')}: ${reason}`);}
    target.hidden=!errors.length;target.textContent=errors.join('\n');target.style.whiteSpace='pre-line';
  }
  function histogramStatisticTraces(series,minimum,maximum){return histogramGuideLayout(series,minimum,maximum).guides;}
  function histogramSDBandTraces(series,minimum=Math.min(...series.map(item=>item.summary.min??Infinity)),maximum=Math.max(...series.map(item=>item.summary.max??-Infinity))){
    if(!enhancedHistogramSupported()||!$('showHistogramStatisticsOnPlot')?.checked)return [];
    const color=plotColor('histogramStatisticColor','#7b5d8e'),traces=[];
    for(const multiplier of [2,1])series.forEach((item,index)=>{
      const s=item.summary;if(!s.n||!Number.isFinite(s.sampleSD)||s.sampleSD<=0)return;
      const lower=s.mean-multiplier*s.sampleSD,upper=s.mean+multiplier*s.sampleSD,left=Math.max(minimum,lower),right=Math.min(maximum,upper),visible=left<right;
      const text=(series.length>1?`Series: ${esc(item.name)}<br>`:'')+`Mean ± ${multiplier} SD<br>Lower: ${compactPlotNumber(lower)}<br>Upper: ${compactPlotNumber(upper)}`;
      traces.push({type:'scatter',mode:'lines',yaxis:'y2',zorder:-multiplier,name:item.name+` · Mean ± ${multiplier} SD`,x:visible?[left,left,right,right,left]:[],y:visible?[0,1,1,0,0]:[],fill:'toself',fillcolor:colorWithAlpha(color,multiplier===1?.16:.08),line:{width:0,color},showlegend:false,hoveron:'fills',hoverinfo:'text',text,hovertemplate:text+'<extra></extra>',meta:{bra_role:'histogram_sd_band',bra_helper:true,bra_sd_multiplier:multiplier,bra_series:index,bra_lower:lower,bra_upper:upper}});
    });return traces;
  }
  function fitHistogramDistribution(values,family='Normal',summary=distributionProperties(values)){
    const finite=values.map(numeric).filter(value=>value!==null),n=finite.length,candidates=[];
    if(family==='Log-normal'&&finite.some(value=>value<=0))return {fit:null,candidates,message:'Log-normal fit requires strictly positive displayed values.'};
    if(n<2)return {fit:null,candidates,message:'A distribution fit requires at least two finite observations.'};
    const add=(name,location,scale,data=finite)=>{
      if(!Number.isFinite(location)||!Number.isFinite(scale)||scale<=0)return;
      const logLikelihood=name==='Laplace'?-n*Math.log(2*scale)-data.reduce((sum,value)=>sum+Math.abs(value-location)/scale,0):-n*(Math.log(scale)+.5*Math.log(2*Math.PI))-.5*data.reduce((sum,value)=>sum+((value-location)/scale)**2,0)-(name==='Log-normal'?data.reduce((sum,value)=>sum+value,0):0),aic=4-2*logLikelihood;
      if(Number.isFinite(aic))candidates.push({family:name,location,scale,aic});
    };
    add('Normal',summary.mean,summary.sampleSD===null?null:summary.sampleSD*Math.sqrt((n-1)/n));
    add('Laplace',summary.median,finite.reduce((sum,value)=>sum+Math.abs(value-summary.median)/n,0));
    if(finite.every(value=>value>0)){const logs=finite.map(Math.log),mean=logs.reduce((sum,value)=>sum+value/n,0),sigma=Math.sqrt(logs.reduce((sum,value)=>sum+(value-mean)**2/n,0));add('Log-normal',mean,sigma,logs);}
    const fit=family==='Automatic'?candidates.reduce((best,item)=>!best||item.aic<best.aic?item:best,null):candidates.find(item=>item.family===family)||null;
    return {fit,candidates,message:fit?'':'No valid fit: displayed values need finite, nonzero spread.'};
  }
  function histogramFitDensity(fit,x){
    if(fit.family==='Log-normal'&&x<=0)return 0;
    if(fit.family==='Laplace')return Math.exp(-Math.abs(x-fit.location)/fit.scale-Math.log(2*fit.scale));
    const value=fit.family==='Log-normal'?Math.log(x):x,z=(value-fit.location)/fit.scale;
    return Math.exp(-.5*z*z-Math.log(fit.scale)-.5*Math.log(2*Math.PI)-(fit.family==='Log-normal'?value:0));
  }
  function histogramFitTraces(series,minimum,maximum,step){
    if(!enhancedHistogramSupported()||!$('showHistogramFit')?.checked)return [];
    const family=$('histogramFitFamily')?.value||'Normal',color=plotColor('histogramFitColor','#3b454d'),grid=Array.from({length:200},(_value,index)=>minimum+(maximum-minimum)*index/199),traces=[];
    for(const [index,item] of series.entries()){
      item.fitResult=fitHistogramDistribution(item.values,family,item.summary);const fit=item.fitResult.fit;if(!fit)continue;
      const y=grid.map(x=>histogramFitDensity(fit,x)*item.summary.n*step);if(!y.every(Number.isFinite)){item.fitResult.fit=null;item.fitResult.message='Fit is outside the finite plotting range.';continue;}
      const parameters=fit.family==='Normal'?`μ: ${compactPlotNumber(fit.location)} · σ fit: ${compactPlotNumber(fit.scale)}`:fit.family==='Laplace'?`Location: ${compactPlotNumber(fit.location)} · Scale: ${compactPlotNumber(fit.scale)}`:`μ(log): ${compactPlotNumber(fit.location)} · σ(log): ${compactPlotNumber(fit.scale)}`;
      traces.push({type:'scatter',mode:'lines',zorder:1,name:item.name+' · '+fit.family+' fit',x:grid,y,line:{color,width:1.8,dash:['solid','dash','dot','dashdot'][index%4]},opacity:.72,showlegend:false,meta:{bra_role:'histogram_distribution_fit'},hovertemplate:esc(item.name)+`<br>${family==='Automatic'?'Automatic best fit':'Fit'}: ${fit.family}<br>${parameters}<br>AIC: ${compactPlotNumber(fit.aic)}<br>Expected count: %{y:.4g}<extra></extra>`});
    }return traces;
  }
  function histogramGuideLayout(series,minimum=Math.min(...series.map(item=>item.summary.min??Infinity)),maximum=Math.max(...series.map(item=>item.summary.max??-Infinity))){
    const statistics=!!$('showHistogramStatisticsOnPlot')?.checked,fitted=!!$('showHistogramFit')?.checked;
    const annotations=[],guides=[];if(!enhancedHistogramSupported()||!series.length||(!statistics&&!fitted))return {annotations,guides};
    const size=$('plot')?._fullLayout?._size,width=Number(size?.w)||600,height=Number(size?.h)||500,span=maximum-minimum||1,dataTop=statistics?HISTOGRAM_DATA_DOMAIN_TOP:1;
    const values=series.flatMap(item=>item.values||[]),leftCount=values.filter(value=>value<minimum+span*.3).length,rightCount=values.filter(value=>value>maximum-span*.3).length,side=leftCount<rightCount?'left':'right',visible=series.slice(0,4),fontSize=Math.min(Number(state.typography.size)||13,visible.length>2||height<450?10:12),columnWidth=visible.length>1?(width-18)/2:width-12;
    const blocks=visible.map((item,index)=>{
      const s=item.summary,fit=fitted?item.fitResult?.fit:null;if(!statistics&&!fit)return null;
      const lines=[`<b>${wrapPlotHtml(item.name,Math.max(12,Math.floor((columnWidth-8)/(fontSize*.56))),4)}</b>`];
      if(statistics)for(const [field,label] of [['n','N'],['mean','Mean'],['median','Median'],['sampleSD','Standard deviation'],['sampleVariance','Variance'],['q1','Q1'],['q3','Q3'],['iqr','IQR'],['min','Minimum'],['max','Maximum'],['range','Range'],['skewness','Skewness'],['excessKurtosis','Excess kurtosis']])lines.push(`<b>${label}</b>: ${compactPlotNumber(s[field])}`);
      if(fit)lines.push(`<b>${$('histogramFitFamily')?.value==='Automatic'?'Best fit':'Fit'}</b>: ${fit.family}`,`<b>AIC</b>: ${compactPlotNumber(fit.aic)}`);
      const text=lines.join('<br>'),plainLines=text.split('<br>').map(line=>line.replace(/<[^>]+>/g,''));
      return {item,index,text,height:plainLines.length*fontSize*1.5+14,width:Math.min(columnWidth,Math.max(...plainLines.map(line=>line.length*fontSize*.56))+8)};
    }).filter(Boolean);
    const rowHeight=Math.max(0,...blocks.map(block=>block.height));let blockBottom=6;
    blocks.forEach((block,position)=>{
      const {item,index,text}=block,anchor=blocks.length===1?side:position%2?'right':'left',blockTop=6+Math.floor(position/2)*(rowHeight+6);blockBottom=Math.max(blockBottom,blockTop+block.height);
      annotations.push({name:(statistics?'BRA_HISTOGRAM_STATISTICS_':'BRA_HISTOGRAM_FIT_')+index,xref:'paper',yref:'paper',x:anchor==='left'?6/width:1-6/width,y:dataTop-blockTop/height,xanchor:anchor,yanchor:'top',align:'left',showarrow:false,text,bgcolor:'rgba(255,255,255,0.78)',bordercolor:item.color||'#789083',borderwidth:1,borderpad:3,font:{size:fontSize,color:item.color||'#173426'}});
    });
    if(series.length>4)annotations.push({name:'BRA_HISTOGRAM_MORE',xref:'paper',yref:'paper',x:side==='left'?6/width:1-6/width,y:Math.max(.04,dataTop-(blockBottom+6)/height),xanchor:side,yanchor:'top',showarrow:false,text:`+ ${series.length-4} more series`,font:{size:10,color:'#173426'}});
    if(statistics)series.forEach((item,index)=>{
      const s=item.summary;if(!s.n)return;const color=plotColor('histogramStatisticColor','#7b5d8e'),specs=[['mean','Mean',s.mean,'solid',1.6,.65,0],['median','Median',s.median,'dashdot',1.3,.55,1]];
      for(const [field,label,value,dash,lineWidth,opacity,tier] of specs)if(Number.isFinite(value)&&value>=minimum&&value<=maximum)guides.push({type:'scatter',mode:'lines',yaxis:'y2',zorder:2,showlegend:false,name:item.name+' '+label,x:[value,value],y:[0,0],line:{color,width:lineWidth,dash},opacity,meta:{bra_role:'histogram_statistic',bra_statistic:field,bra_statistic_label:label,bra_statistic_value:value,bra_series:index,bra_label_tier:tier},hovertemplate:esc(item.name)+`<br>${label}: %{x:.6g}<extra></extra>`});
    });
    const upperLanes=Array.from({length:4},()=>[]);
    for(const guide of [...guides].sort((a,b)=>a.x[0]-b.x[0])){const x=guide.meta.bra_statistic_value,label=`${guide.meta.bra_statistic_label} (${compactPlotNumber(x)})`,pixel=(x-minimum)/span*width,labelWidth=label.length*5+8,anchor=pixel<labelWidth/2?'left':pixel>width-labelWidth/2?'right':'center',left=anchor==='left'?pixel:anchor==='right'?pixel-labelWidth:pixel-labelWidth/2;
      let tier=upperLanes.findIndex(lane=>!lane.some(([low,high])=>left<high+3&&left+labelWidth>low-3));
      // shortcut: crowded guide captions stay in hover; add label paging if every caption must be static.
      if(tier<0){guide.y=[0,1];continue;}
      upperLanes[tier].push([left,left+labelWidth]);const labelY=dataTop+(1-dataTop)*(tier+.5)/upperLanes.length;
      guide.y=[0,1];
      annotations.push({name:`BRA_HISTOGRAM_GUIDE_${guide.meta.bra_series}_${guide.meta.bra_statistic}`,xref:'x',yref:'paper',x,y:labelY,xanchor:anchor,yanchor:'middle',showarrow:false,text:label,font:{size:9,color:guide.line.color},bgcolor:'rgba(255,255,255,0.65)'});
    }
    return {annotations,guides};
  }
  function histogramStatisticAnnotations(series,minimum,maximum,traces=[]){
    const layout=histogramGuideLayout(series,minimum,maximum),ends=new Map(layout.guides.map(guide=>[`${guide.meta.bra_series}:${guide.meta.bra_statistic}`,guide.y])),bands=new Map(histogramSDBandTraces(series,minimum,maximum).map(band=>[`${band.meta.bra_series}:${band.meta.bra_sd_multiplier}`,band]));traces.forEach(trace=>{if(trace.meta?.bra_role==='histogram_statistic')trace.y=ends.get(`${trace.meta.bra_series}:${trace.meta.bra_statistic}`)||[0,0];if(trace.meta?.bra_role==='histogram_sd_band'){const band=bands.get(`${trace.meta.bra_series}:${trace.meta.bra_sd_multiplier}`);trace.x=band?.x||[];trace.y=band?.y||[];}});return layout.annotations;
  }
  const STATISTIC_VIOLIN_EDGE_OFFSET=.30;
  const DISTRIBUTION_STATISTIC_SPECS=[['upperFence','Upper fence'],['max','Max'],['q3','Q3'],['median','Median'],['mean','Mean'],['q1','Q1'],['min','Min'],['lowerFence','Lower fence']];
  function distributionStatisticGroups(groups,x,y,categoryOrder){
    const buckets=new Map();
    for(const [name,rows] of groups){const useX=Boolean(x)&&unique(rows.map(row=>row[x])).length<=40;for(const row of rows){const category=useX?(row[x]??'Missing'):(name||''),key=String(category),value=numeric(displayedValue(row,y));if(value===null)continue;if(!buckets.has(key))buckets.set(key,{category,key,values:[],rows:[]});const bucket=buckets.get(key);bucket.values.push(value);bucket.rows.push(studioRowIndex(row));}}
    const indices=new Map(categoryOrder.map((category,index)=>[String(category),index]));return [...buckets.values()].map(bucket=>({...bucket,index:indices.get(bucket.key),summary:distributionSummary(bucket.values)})).filter(bucket=>bucket.summary&&Number.isInteger(bucket.index));
  }
  function removeDistributionStatisticOverlay(){document.getElementById('distribution-stat-overlay')?.remove();}
  function compactStatisticCardLayout(items,height,cardHeight=20,fixedQuartiles=false,maxLanes=2){
    if(moduleName==='de'){
      const sorted=[...items].filter(item=>Number.isFinite(item.pixelY)).sort((a,b)=>a.pixelY-b.pixelY),low=cardHeight/2+2,high=height-low,step=cardHeight+2;
      const rail=maxLanes===0||sorted.some((item,index)=>item.pixelY<low||item.pixelY>high||(index&&item.pixelY-sorted[index-1].pixelY<step));
      const cards=sorted.map(item=>({...item,lane:0,mode:rail?'rail':'direct',center:item.pixelY}));
      if(!rail)return cards;
      cards.forEach((item,index)=>{item.center=Math.max(low,item.center,index?cards[index-1].center+step:low);});
      for(let i=cards.length-1;i>=0;i--)cards[i].center=Math.min(cards[i].center,i===cards.length-1?high:cards[i+1].center-step);
      cards.forEach((item,index)=>{item.center=Math.max(item.center,index?cards[index-1].center+step:low);});
      return cards;
    }
    const gap=2,half=cardHeight/2,occupied=Array.from({length:maxLanes},()=>[]),output=[],low=half+2,high=height-half-2;
    const free=(lane,center)=>occupied[lane].every(other=>Math.abs(center-other)>=cardHeight+gap-.001);
    const occupy=(item,lane,center)=>{occupied[lane].push(center);output.push({...item,lane,center});};
    const fixed=fixedQuartiles?items.filter(item=>['q3','q1'].includes(item.field)):[],movable=items.filter(item=>!fixed.includes(item));
    fixed.forEach(item=>{const lane=occupied.findIndex((_values,index)=>free(index,item.pixelY));occupy(item,Math.max(0,lane),item.pixelY);});
    const rank={max:0,upperFence:1,q3:2,median:3,mean:4,q1:5,lowerFence:6,min:7};
    movable.sort((a,b)=>a.pixelY-b.pixelY||(rank[a.field]??0)-(rank[b.field]??0));
    if(!fixedQuartiles){
      const laneCount=maxLanes===1&&movable.length*cardHeight+(movable.length-1)*gap+4>height?2:maxLanes,lanes=Array.from({length:laneCount},()=>[]);
      movable.forEach(item=>{
        const candidates=lanes.map((values,lane)=>{const center=Math.max(low,item.pixelY,values.length?values.at(-1).center+cardHeight+gap:low);return {lane,center,score:center-item.pixelY+lane*cardHeight*.7};});
        candidates.sort((a,b)=>a.score-b.score||a.lane-b.lane);const best=candidates[0];lanes[best.lane].push({...item,...best});
      });
      lanes.forEach(values=>{
        if(!values.length)return;const shifts=values.map(item=>item.pixelY-item.center).sort((a,b)=>a-b),desired=shifts[Math.floor(shifts.length/2)],shift=Math.max(low-values[0].center,Math.min(high-values.at(-1).center,desired));
        values.forEach(item=>output.push({...item,center:item.center+shift}));
      });
      return output;
    }
    movable.forEach(item=>{
      const preferred=item.field==='max'?-1:item.field==='min'?1:0,candidates=[];
      occupied.forEach((values,lane)=>{
        const positions=[Math.max(low,Math.min(high,item.pixelY)),low,high,...values.flatMap(center=>[center-cardHeight-gap,center+cardHeight+gap])];
        positions.forEach(center=>{if(center<low||center>high||!free(lane,center))return;
          const displacement=center-item.pixelY,penalty=lane*(cardHeight*.7)+(preferred&&displacement*preferred<0?cardHeight*2:0)+(item.field==='mean'&&fixedQuartiles&&lane===0?cardHeight:0);
          candidates.push({lane,center,score:Math.abs(displacement)+penalty});
        });
      });
      candidates.sort((a,b)=>a.score-b.score||a.lane-b.lane||a.center-b.center);
      let best=candidates[0];if(!best&&occupied.length===1){occupied.push([]);best={lane:1,center:Math.max(low,Math.min(high,item.pixelY))};}if(best)occupy(item,best.lane,best.center);
    });
    return output;
  }
  function distributionStatisticCardPositions(items,height,cardHeight=20,maxLanes=2){return compactStatisticCardLayout(items,height,cardHeight,false,maxLanes);}
  function renderDistributionStatisticOverlay(){
    removeDistributionStatisticOverlay();
    const plot=$('plot'),layout=plot?._fullLayout;
    if($('plotType').value!=='Violin + box'||!$('showBoxStatistics')?.checked||!layout?._size)return;
    const size=layout._size,xaxis=layout.xaxis,yaxis=layout.yaxis,groups=state.figure?.data?.__distributionStatistics||[];
    if(!xaxis||!yaxis||size.h<176)return;
    const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg');
    svg.id='distribution-stat-overlay';svg.setAttribute('width',layout.width);svg.setAttribute('height',layout.height);
    Object.assign(svg.style,{position:'absolute',left:'0',top:'0',pointerEvents:'none',overflow:'visible',zIndex:'5'});
    plot.style.position='relative';plot.appendChild(svg);
    const element=(tag,attributes)=>{const node=document.createElementNS(ns,tag);Object.entries(attributes).forEach(([key,value])=>node.setAttribute(key,value));return node;};
    groups.forEach(group=>{
      // Category-axis l2p consumes numeric category indices; d2p consumes names.
      const anchor=size.l+xaxis.l2p(group.index+STATISTIC_VIOLIN_EDGE_OFFSET);
      if(!Number.isFinite(anchor)||anchor<size.l||anchor>size.l+size.w)return;
      const items=DISTRIBUTION_STATISTIC_SPECS.map(([field,label])=>({field,label,value:Number(group.summary[field]),pixelY:yaxis.d2p(Number(group.summary[field]))}));
      const lane=element('g',{'data-category':group.key});svg.appendChild(lane);
      const textsByField=new Map(items.map(item=>{
        const text=element('text',{fill:'#173426','font-size':11,'font-family':graphFont().family});
        text.style.setProperty('font-size','11px','important');const metric=element('tspan',{'font-weight':'bold'});metric.textContent=item.label+': ';text.appendChild(metric);
        text.appendChild(document.createTextNode(compactPlotNumber(item.value)));lane.appendChild(text);return [item.field,text];
      }));
      if(moduleName==='de'){
        const ordered=[...groups].sort((a,b)=>a.index-b.index),position=ordered.indexOf(group),previous=ordered[position-1],next=ordered[position+1],center=size.l+xaxis.l2p(group.index),leftSource=size.l+xaxis.l2p(group.index-STATISTIC_VIOLIN_EDGE_OFFSET);
        const leftBoundary=previous?size.l+xaxis.l2p(previous.index+STATISTIC_VIOLIN_EDGE_OFFSET):size.l,rightBoundary=next?size.l+xaxis.l2p(next.index-STATISTIC_VIOLIN_EDGE_OFFSET):layout.width-8;
        const rightRoom=rightBoundary-anchor,leftRoom=leftSource-leftBoundary,available=Math.max(rightRoom,leftRoom);
        let fontSize=11,width,padding=8;
        for(const font of [11,10,9]){fontSize=font;textsByField.forEach(text=>{text.setAttribute('font-size',font);text.style.setProperty('font-size',font+'px','important');});width=Math.max(...[...textsByField.values()].map(text=>text.getComputedTextLength()+padding));if(width+14<=available)break;}
        if(width+14>available){padding=2;width=Math.max(...[...textsByField.values()].map(text=>text.getComputedTextLength()+padding));}
        const side=rightRoom>=width+14?1:leftRoom>=width+14?-1:rightRoom>=leftRoom?1:-1,sourceX=side>0?anchor:leftSource;
        const midpoint=side>0&&next?(center+size.l+xaxis.l2p(next.index))/2:side<0&&previous?(center+size.l+xaxis.l2p(previous.index))/2:side>0?rightBoundary:leftBoundary;
        const cards=distributionStatisticCardPositions(items,size.h,20,side*(midpoint-sourceX)<width+6?0:1);
        cards.forEach(item=>{
          const sourceY=size.t+item.pixelY,cardY=size.t+item.center,displaced=item.mode==='rail',tipX=sourceX+(displaced?side*8:0),near=tipX+side*6,far=near+side*width,text=textsByField.get(item.field);
          if(displaced)lane.insertBefore(element('path',{d:`M${sourceX},${sourceY} L${near},${cardY-6} M${sourceX},${sourceY} L${near},${cardY+6}`,fill:'none',stroke:'#789083','stroke-width':1,'data-statistic':item.field,'data-source-y':sourceY}),lane.firstChild);
          const path=element('path',{d:displaced?`M${near},${cardY+6} V${cardY+10} H${far} V${cardY-10} H${near} V${cardY-6}`:`M${tipX},${cardY} L${near},${cardY+6} V${cardY+10} H${far} V${cardY-10} H${near} V${cardY-6} Z`,fill:'#ffffff',stroke:'#789083','stroke-width':1,'data-statistic':item.field,'data-x-lane':0,'data-mode':item.mode,'data-side':side,'data-source-x':sourceX,'data-source-y':sourceY,'data-card-center-y':cardY,'data-card-x':Math.min(near,far),'data-card-width':width,'data-card-height':20});
          lane.insertBefore(path,[...textsByField.values()][0]);text.setAttribute('x',Math.min(near,far)+padding/2);text.setAttribute('y',cardY+4);
        });
        return;
      }
      const nextEdges=groups.filter(other=>other.index>group.index).map(other=>size.l+xaxis.l2p(other.index-STATISTIC_VIOLIN_EDGE_OFFSET)).filter(edge=>Number.isFinite(edge)&&edge>anchor);
      const boundary=Math.min(layout.width-8,...nextEdges),available=Math.max(1,boundary-anchor-2),laneGap=6,notchWidth=6,textPadding=4;
      let fontSize=11,width=Math.max(...[...textsByField.values()].map(text=>text.getComputedTextLength()+8));
      if(2*(width+notchWidth+laneGap)>available&&2*(width*10/11+notchWidth+laneGap)<=available){fontSize=10;textsByField.forEach(text=>{text.setAttribute('font-size',fontSize);text.style.setProperty('font-size','10px','important');});width=Math.max(...[...textsByField.values()].map(text=>text.getComputedTextLength()+8));}
      if(width+notchWidth>available){fontSize=9;textsByField.forEach(text=>{text.setAttribute('font-size',fontSize);text.style.setProperty('font-size','9px','important');});width=Math.max(...[...textsByField.values()].map(text=>text.getComputedTextLength()+8));}
      const maxLanes=2*(width+notchWidth+laneGap)<=available?2:1,cards=distributionStatisticCardPositions(items,size.h,20,maxLanes);
      const laneStart=anchor;
      cards.forEach((item,index)=>{
        const sourceY=size.t+item.pixelY,cardCenterY=size.t+item.center,tipX=laneStart+item.lane*(width+notchWidth+laneGap),top=cardCenterY-10,text=textsByField.get(item.field);
        text.setAttribute('y',cardCenterY+4);text.setAttribute('x',tipX+notchWidth+textPadding);text.setAttribute('font-size',fontSize);text.style.setProperty('font-size',fontSize+'px','important');

        // DE cards keep their exact statistic Y; only later lanes need a leader.
        if(item.lane||Math.abs(sourceY-cardCenterY)>.01){const connector=element('path',{d:moduleName==='de'?`M${anchor},${sourceY} H${tipX}`:`M${anchor},${sourceY} H${anchor+3} V${cardCenterY} H${tipX}`,fill:'none',stroke:'#789083','stroke-width':1,'data-statistic':item.field,'data-source-y':sourceY});lane.insertBefore(connector,moduleName==='de'?lane.firstChild:text);}
        const path=element('path',{d:`M${tipX},${cardCenterY} L${tipX+notchWidth},${top+16} V${top+20} H${tipX+notchWidth+width} V${top} H${tipX+notchWidth} V${top+4} Z`,fill:'#ffffff',stroke:'#789083','stroke-width':1,'data-statistic':item.field,'data-x-lane':item.lane,'data-source-y':sourceY,'data-card-center-y':cardCenterY});
        lane.insertBefore(path,text);
      });
    });
  }
  function tracesDistribution(kind) {
    const x=state.roles.x, y=state.roles.y, group=usableGroup(state.roles.color);if(!y)return [];
    let sourceRows=state.rows;
    if(moduleName==='de'&&kind==='Violin + box'&&genomeSeqColumn()){
      const seqCol=genomeSeqColumn(),selected=selectedGenomeContigs('Violin');
      if(!selected.size){$('plotMessage').textContent='Select at least one contig / replicon for Violin + box.';return [];}
      sourceRows=sourceRows.filter(row=>selected.has(String(row[seqCol]??'').trim()));
    }
    const traces=[],boxColor=plotColor('boxOverlayColor','#25332b'),groups=[...groupRows(group,sourceRows)],categoryOrder=[];
    groups.forEach(([name,rows])=>{if(x&&unique(rows.map(r=>r[x])).length<=40)rows.forEach(row=>{const key=String(row[x]??'Missing');if(!categoryOrder.includes(key))categoryOrder.push(key);});else{const key=String(group?name:'');if(!categoryOrder.includes(key))categoryOrder.push(key);}});
    for (const [name,rows] of groups) {
      const values=rows.map(r=>displayedValue(r,y)),traceName=group?name:'',trace={type:'violin',name:traceName,y:values,box:{visible:false},meanline:{visible:true},points:'all',jitter:.12,pointpos:0,opacity:Number($('opacity').value),fillcolor:group?undefined:generalDataColor(),line:group?undefined:{color:generalDataColor()},marker:group?undefined:{color:generalDataColor(),line:{width:.8,color:generalDataColor()}},selected:{marker:{color:selectedDataColor(),opacity:1,line:{width:2.5,color:selectedDataColor()}}},unselected:{marker:{opacity:.45}},hoverinfo:'none'},box={type:'box',quartilemethod:'linear',name:'',y:values,boxpoints:false,width:.22,whiskerwidth:.8,fillcolor:'rgba(255,255,255,0)',line:{color:boxColor,width:2.2},marker:{color:boxColor},showlegend:false,hoverinfo:'none',opacity:1,meta:'__studio_box_overlay__'};
      if(x&&unique(rows.map(r=>r[x])).length<=40){const categories=rows.map(r=>r[x]);trace.x=categories;box.x=categories;}
      traces.push(linkedTrace(trace,rows.map(r=>pointLink([studioRowIndex(r)]))));
      traces.push(box);
    }
    traces.__distributionCategoryCount=Math.max(1,categoryOrder.length);
    traces.__distributionStatistics=distributionStatisticGroups(groups,x,y,categoryOrder);
    return traces;
  }
  function functionalOraHistogram(){return $('analysisSelect')?.value==='__ora_histogram__';}
  function functionalHistogramColumn(){
    const names=$('functionalHistogramMetric').value==='go'?['overlap_count','Count']:['pvalue','p.value','p_value','PValue'];
    return names.map(name=>state.columns.find(column=>column.name.toLowerCase()===name.toLowerCase())?.name).find(Boolean);
  }
  function functionalHistogramTitle(){
    return $('functionalHistogramMetric').value==='go'?'Selected genes per GO term':'P-value';
  }
  function histogramComparisonNames(){
    if(moduleName!=='de'||!comparisonScope($('contrastSelect')?.value))return [];
    const scope=$('contrastSelect').value;return state.contrastTables.filter(table=>scope==='__all__'||(scope==='__control__'?comparisonHasReference(table.contrastMeta):!comparisonHasReference(table.contrastMeta))).map(table=>table.contrast);
  }
  function histogramComparisonColor(name,index){return colorToHex(state.genericSeriesColors.get(`${state.table?.key||''}\u0000${name}`),['#287ab8','#408b51','#c17d20','#af4654','#269eaa','#78512b'][index%6]);}
  function renderHistogramComparisonColors(names){
    const control=$('histogramComparisonColors'),list=$('histogramComparisonColorList');if(!control||!list)return;control.hidden=names.length<2;if(control.hidden)return;
    const signature=JSON.stringify([state.table?.key,names]);if(list.dataset.signature!==signature){
      list.dataset.signature=signature;list.replaceChildren(...names.map((name,index)=>{const label=document.createElement('label'),span=document.createElement('span'),input=document.createElement('input');span.textContent=comparisonCaption(name);input.type='color';input.dataset.contrast=name;input.value=histogramComparisonColor(name,index);input.setAttribute('aria-label',comparisonCaption(name)+' histogram color');input.addEventListener('input',()=>{state.genericSeriesColors.set(`${state.table?.key||''}\u0000${name}`,input.value);scheduleRender();});label.append(span,input);return label;}));
    }
  }
  function traceHistogram() {
    const functional=functionalOraHistogram();
    const x=functional?functionalHistogramColumn():(state.roles.x || state.roles.y);
    if(!x)return [];
    const bins=Math.max(5,Math.min(200,Math.round(Number($('histogramBins').value)||40))),seqCol=genomeSeqColumn();
    const comparisons=histogramComparisonNames();renderHistogramComparisonColors(comparisons);
    if($('histogramComparisonColors'))$('histogramComparisonColors').hidden=comparisons.length<2;
    let sourceRows=comparisons.length?state.rows.filter(row=>comparisons.includes(row.contrast)):state.rows,selectedContigs=null;
    if(seqCol){selectedContigs=selectedGenomeContigs('Histogram');if(!selectedContigs.size){$('plotMessage').textContent='Select at least one contig / replicon for Histogram.';return [];}sourceRows=sourceRows.filter(r=>selectedContigs.has(String(r?.[seqCol]??'').trim()));}
    if(!sourceRows.length){$('plotMessage').textContent='No rows from the selected contigs are available for Histogram.';return [];}
    const groups=new Map(),colors=new Map(),available=availableGenomeContigs();
    if(comparisons.length>1){comparisons.forEach((name,index)=>{groups.set(name,sourceRows.filter(row=>row.contrast===name));colors.set(name,histogramComparisonColor(name,index));});}
    else if(seqCol&&selectedContigs&&selectedContigs.size>1){sourceRows.forEach(row=>{const key=String(row?.[seqCol]??'').trim()||'Missing contig';if(!groups.has(key))groups.set(key,[]);groups.get(key).push(row);colors.set(key,histogramContigColor(key,available));});}
    else {const histogramGroup=usableGroup(state.roles.color);if(!histogramGroup)groups.set(seqCol&&selectedContigs&&selectedContigs.size===1?[...selectedContigs][0]:'All data',sourceRows);else sourceRows.forEach(row=>{const key=String(row[histogramGroup]??'Missing');if(!groups.has(key))groups.set(key,[]);groups.get(key).push(row);});}
    if(functional){
      const go=$('functionalHistogramMetric').value==='go';
      const termColumn=state.columns.find(column=>/^(ID|term_id)$/i.test(column.name))?.name;
      if(go)sourceRows=sourceRows.filter(row=>/^GO:[0-9]+$/.test(String(row[termColumn])));
      groups.clear();
      colors.clear();
      groups.set(go?'GO terms':'Tested terms',sourceRows);
    }
    const all=sourceRows.map(row=>({row,value:displayedNumeric(row,x)})).filter(item=>item.value!==null);if(!all.length)return [];
    let minimum=Infinity,maximum=-Infinity;for(const item of all){minimum=Math.min(minimum,item.value);maximum=Math.max(maximum,item.value);}if(minimum===maximum){minimum-=.5;maximum+=.5;}const step=(maximum-minimum)/bins,centers=Array.from({length:bins},(_v,index)=>minimum+(index+.5)*step);
    const traces=[...groups].map(([name,rows])=>{const buckets=Array.from({length:bins},()=>[]);rows.forEach(row=>{const value=displayedNumeric(row,x);if(value===null)return;const index=Math.max(0,Math.min(bins-1,Math.floor((value-minimum)/step)));buckets[index].push(studioRowIndex(row));});const labels=buckets.map((_bucket,index)=>`${esc(functional?functionalHistogramTitle():prettyAxisName(x)||x)}: ${compactPlotNumber(minimum+index*step,6)}–${compactPlotNumber(minimum+(index+1)*step,6)}`);return linkedTrace({type:'bar',name:comparisons.includes(name)?comparisonCaption(name):name,x:centers,y:buckets.map(bucket=>bucket.length),width:step*.92,customdata:labels,opacity:groups.size>1?Math.min(.72,Number($('opacity').value)):Number($('opacity').value),marker:{color:colors.get(name)||(groups.size===1?generalDataColor():undefined),line:{width:.55,color:'#48534c'}},selected:{marker:{opacity:1,line:{width:3,color:selectedDataColor()}}},unselected:{marker:{opacity:.32}},hovertemplate:`%{customdata}<br>${functional?'Terms':'Genes / rows'}: %{y}<extra></extra>`},buckets.map(bucket=>pointLink(bucket)));});
    if(enhancedHistogramSupported()){
      const colorway=$('plot')?._fullLayout?.colorway||[];
      traces.__histogramStatistics=[...groups].map(([name,rows],index)=>{const values=rows.map(row=>displayedNumeric(row,x)).filter(value=>value!==null);return {name:comparisons.includes(name)?comparisonCaption(name):name,color:colors.get(name)||(groups.size===1?generalDataColor():colorway[index%colorway.length]),values,summary:distributionProperties(values)};});
      traces.__histogramRange=[minimum,maximum];
      updateHistogramFitApplicability(traces.__histogramStatistics);
      const fitted=histogramFitTraces(traces.__histogramStatistics,minimum,maximum,step);
      traces.unshift(...histogramSDBandTraces(traces.__histogramStatistics,minimum,maximum));
      traces.push(...fitted,...histogramStatisticTraces(traces.__histogramStatistics,minimum,maximum));
    }
    return traces;
  }
  let volcanoDecorations={};
  function buildVolcano(points, lfcCutoff, pCutoff, pLabel) {
    const minSize=Math.max(2,Number($('volcanoMinSize').value)||5);
    const maxSize=Math.max(minSize,Number($('volcanoMaxSize').value)||20);
    const scores=points.map(point=>point.y).sort((a,b)=>a-b);
    const cap=Math.max(.01,scores[Math.min(scores.length-1,Math.floor(scores.length*.99))]||0);
    const low=scores[0]||0, span=Math.max(Number.EPSILON,cap-low);
    const color=[downDataColor(),nsDataColor(),upDataColor()];
    const traces=[{type:'scattergl',mode:'markers',name:'Genes',showlegend:false,
      x:points.map(point=>point.display),y:points.map(point=>point.y),
      customdata:points.map(point=>[esc(point.label),point.q,point.status,point.log2]),
      marker:{
        size:points.map(point=>minSize+(maxSize-minSize)*Math.max(0,Math.min(1,(point.y-low)/span))),
        color:points.map(point=>point.status==='Upregulated'?Math.min(cap,point.y):
          point.status==='Downregulated'?-Math.min(cap,point.y):0),
        cmin:-cap,cmax:cap,cmid:0,showscale:$('showLegend').checked,
        colorscale:[[0,color[0]],[.46,significanceTint(color[0],.32)],[.5,color[1]],[.54,significanceTint(color[2],.32)],[1,color[2]]],
        colorbar:{x:1,xanchor:'left',xpad:0,y:.5,yanchor:'middle',len:.72,thickness:14,outlinewidth:.8,
          outlinecolor:'#87938b',ticks:'outside',tickfont:{size:10},tickvals:[-cap,-cap/2,0,cap/2,cap],
          ticktext:[`Down ${cap.toFixed(1)}`,`Down ${(cap/2).toFixed(1)}`,'Not sig.',`Up ${(cap/2).toFixed(1)}`,`Up ${cap.toFixed(1)}`]},
        opacity:Number($('opacity').value),line:{width:.45,color:'rgba(45,55,48,.52)'}
      },
      selected:{marker:{opacity:1,line:{width:3,color:selectedDataColor()}}},unselected:{marker:{opacity:.2}},
      hovertemplate:'<b>%{customdata[0]}</b><br>'+foldScaleLabel()+': %{x:.4g}<br>analysis log₂ FC: %{customdata[3]:.4g}'+
        '<br>−log₁₀('+pLabel+'): %{y:.4g}<br>'+pLabel+': %{customdata[1]:.4g}<br>status: %{customdata[2]}<extra></extra>'}];
    const leftCut=lfcCutoff===null?null:transformLog2Effect(-lfcCutoff), rightCut=transformLog2Effect(lfcCutoff);
    const pLine=Number.isFinite(pCutoff)&&pCutoff>0?-Math.log10(pCutoff):null;
    const xmin=points.reduce((value,point)=>Math.min(value,point.display),leftCut??Infinity);
    const xmax=points.reduce((value,point)=>Math.max(value,point.display),rightCut??-Infinity);
    const ymax=points.reduce((value,point)=>Math.max(value,point.y),Math.max(pLine??0,1));
    const guide={type:'scattergl',mode:'lines',meta:'__studio_threshold_guide__',showlegend:false,hoverinfo:'skip'};
    for(const cutoff of new Set([leftCut,rightCut])){
      if(cutoff!==null)traces.push({...guide,x:[cutoff,cutoff],y:[0,ymax*1.04],line:{dash:'dash',color:'#3f4942',width:1.5}});
    }
    if(pLine!==null)traces.push({...guide,x:[xmin,xmax],y:[pLine,pLine],line:{dash:'dashdot',color:'#3f4942',width:1.5}});
    const annotations=[];
    if($('volcanoCounts').checked){
      const {down,up}=state.volcanoCountPositions;
      for(const [position,status,direction,shade] of [[down,'Downregulated','Down',color[0]],[up,'Upregulated','Up',color[2]]]){
        const count=points.filter(point=>point.status===status).length;
        annotations.push({x:position.x,y:position.y,xref:'paper',yref:'paper',
          text:direction==='Down'?'← Down '+count:'Up '+count+' →',showarrow:false,font:{color:shade,size:14},borderpad:0});
      }
    }
    const layout={annotations,xaxis:{title:{text:foldScaleLabel()}},yaxis:{title:{text:'−log₁₀('+pLabel+')'}}};
    const n=Math.max(0,Math.min(20,Math.trunc(Number($('volcanoLabelCount').value)||0)));
    if(!$('volcanoConnectors').checked||!n||!points.length)return {traces,layout};
    const xspan=Math.max(.02,xmax-xmin);
    const font=graphFont();
    const background=colorToHex($('plotBackgroundColor').value,$('theme').value==='dark'?'#202522':'#ffffff');
    const labels=points.filter(point=>point.label&&point.status!=='Not significant')
      .sort((a,b)=>b.y-a.y||Math.abs(b.log2)-Math.abs(a.log2));
    const neutral=foldNeutral();
    for(const left of [true,false]){
      const side=labels.filter(point=>point.display===neutral?(point.log2<0)===left:(point.display<neutral)===left).slice(0,n);
      const x=left?xmin-xspan*.12:xmax+xspan*.12;
      const step=side.length>1?ymax*.78/(side.length-1):0;
      for(let i=0;side.length;i++){
        const y=ymax*1.02-step*i;
        // The steepest upward ray leaves every remaining point below its connector.
        let best=0;
        for(let j=1;j<side.length;j++){
          const candidate=side[j], current=side[best];
          const distance=Math.abs(candidate.display-x), currentDistance=Math.abs(current.display-x);
          const angle=(candidate.y-y)*currentDistance-(current.y-y)*distance;
          if(angle>0||(angle===0&&distance<currentDistance))best=j;
        }
        const point=side.splice(best,1)[0], full=String(point.label);
        const name=Array.from(full), shortened=name.length>19;
        annotations.push({name:'BRA_VOLCANO_GENE_LABEL',x:point.display,y:point.y,ax:x,ay:y,
          xref:'x',yref:'y',axref:'x',ayref:'y',xanchor:left?'right':'left',yanchor:'middle',text:esc(shortened?name.slice(0,18).join('')+'…':full),
          ...(shortened?{hovertext:esc(full)}:{}),showarrow:true,arrowhead:2,arrowsize:.85,arrowwidth:1.2,
          arrowcolor:'#68756d',standoff:traces[0].marker.size[points.indexOf(point)]/2+2,startstandoff:0,font:{size:11,color:font.color},bgcolor:background,borderwidth:0,borderpad:10});
      }
    }
    if(labels.length){
      layout.xaxis.range=[xmin-xspan*.62,xmax+xspan*.62];
      layout.yaxis.range=[0,ymax*1.10];
    }
    return {traces,layout};
  }

  function volcanoRightMargin(){
    if(!$('showLegend').checked)return 42;
    const button=$('toolbarDownload').getBoundingClientRect(),plot=$('plot').getBoundingClientRect();
    return Math.max(78,Math.round(plot.right-(button.left+button.width/2)+7));
  }

  function traceVolcano() {
    const x=state.roles.x, p=state.roles.y, label=state.roles.label;
    if(!x||!p)return [];
    const lfcCutoff=Math.max(0,Number($('volcanoLfcCutoff').value)||0);
    const pCutoff=Math.min(1,Math.max(Number.MIN_VALUE,Number($('volcanoPCutoff').value)||.05));
    const nativeX=nativeEffectColumn(x);
    const points=[];
    state.rows.forEach((row,i)=>{
      const log2=numeric(row[nativeX]), display=transformLog2Effect(row[x]), q=numeric(row[p]);
      if(log2===null||display===null||q===null||q<0||q>1)return;
      const status=q<=pCutoff&&log2>=lfcCutoff?'Upregulated':
        q<=pCutoff&&log2<=-lfcCutoff?'Downregulated':'Not significant';
      points.push({i,log2,display,q,status,y:-Math.log10(Math.max(q,Number.MIN_VALUE)),label:label?row[label]:null});
    });
    const {traces,layout}=buildVolcano(points,lfcCutoff,pCutoff,esc(p));
    linkedTrace(traces[0],points.map(point=>pointLink([point.i])));
    volcanoDecorations=layout;
    return traces;
  }

  function thresholdVolcano(rows, lfcCutoff, pCutoff) {
    const points=rows.map(row=>{
      const log2=Number(row.log2FoldChange), q=Number(row.padj);
      const passed=Number.isFinite(pCutoff)?q<=pCutoff:/^(true|1)$/i.test(String(row.passes_fdr));
      return {label:row.gene_id,log2,q,display:transformLog2Effect(log2),y:-Math.log10(Math.max(q,Number.MIN_VALUE)),
        status:!passed||log2===0?'Not significant':log2>0?'Upregulated':'Downregulated'};
    });
    const figure=buildVolcano(points,Number.isFinite(lfcCutoff)?lfcCutoff:null,
      Number.isFinite(pCutoff)?pCutoff:null,'threshold-test adjusted p');
    figure.traces[0].__deEvidenceIds=points.map(point=>point.label);
    figure.layout.margin={t:$('volcanoCounts').checked?60:34};
    return figure;
  }
  // v40: Circos pan/zoom is performed in real Plotly coordinates, never by CSS-transforming the rendered canvas.
  // Keep these compatibility helpers because older control paths call them when resetting/changing contigs.
  function resetCircosCamera({apply=true}={}) { state.circosCamera={x:0,y:0,scale:1}; }
  function applyCircosCamera() { const graph=$('plot');if(graph)graph.classList.toggle('circos-free-camera',$('plotType')?.value==='Circos'&&$('dragMode')?.value==='pan'); }
  function zoomCircosCamera(_multiplier,_clientX=null,_clientY=null) { return false; }
  function normalizeCircleAngle(value) { const n=Number(value);return Number.isFinite(n)?((n%360)+360)%360:null; }
  function circosAngleVisible(angle) { const a=normalizeCircleAngle(angle),view=state.circosAngularView;if(a===null)return false;if(!view)return true;let u=a;while(u<view.start)u+=360;return u<=view.start+view.span+1e-9; }
  function circosDisplayAngle(angle) { const a=normalizeCircleAngle(angle),view=state.circosAngularView;if(a===null)return 0;if(!view)return a;let u=a;while(u<view.start)u+=360;/* Keep the selected interval as a true partial arc. Radial magnification is applied separately by the polar camera so a 1/5-genome selection stays a 1/5-circle arc but is visibly enlarged rather than merely cut from the original circle. */return (u-view.start)-view.span/2; }
  function circosVisibleInterval(a,b) { const view=state.circosAngularView;if(!view)return [a,b];const lo=view.start,hi=view.start+view.span,candidates=[[a,b],[a+360,b+360],[a-360,b-360]];let best=null;for(const [ca,cb] of candidates){const x0=Math.max(lo,ca),x1=Math.min(hi,cb);if(x1>x0&&(!best||x1-x0>best[1]-best[0]))best=[x0,x1];}return best?[best[0]-lo-view.span/2,best[1]-lo-view.span/2]:null; }
  function circosVisibleArcAngles(stepDegrees=1) { const view=state.circosAngularView;if(!view)return Array.from({length:361},(_,i)=>i);const span=Math.max(.5,Math.min(360,view.span)),steps=Math.max(8,Math.ceil(span/Math.max(.25,stepDegrees)));return Array.from({length:steps+1},(_,i)=>-span/2+span*i/steps); }
  function circosRadialMinimum(radialMax) { const view=state.circosAngularView;if(!view||view.span>=359.5)return 0;const focus=Math.max(0,Math.min(1,1-view.span/360)),targetBaseFraction=Math.min(.86,.58+.30*Math.pow(focus,.72)),den=Math.max(.08,1-targetBaseFraction),raw=(1-targetBaseFraction*radialMax)/den;return Math.max(-radialMax*1.65,Math.min(0,raw)); }
  function minimalCircularWindow(angles) { const values=angles.map(normalizeCircleAngle).filter(v=>v!==null).sort((a,b)=>a-b);if(!values.length)return null;const current=state.circosAngularView;const currentSpan=current?current.span:360;if(values.length===1){const span=Math.max(2,Math.min(40,currentSpan*.18));return {start:normalizeCircleAngle(values[0]-span/2),span};}let largest=-1,gapIndex=0;for(let i=0;i<values.length;i++){const a=values[i],b=i===values.length-1?values[0]+360:values[i+1],gap=b-a;if(gap>largest){largest=gap;gapIndex=i;}}let start=values[(gapIndex+1)%values.length],end=values[gapIndex];if(end<start)end+=360;let span=Math.max(.5,end-start),pad=Math.max(.8,span*.12);span=Math.min(currentSpan,span+2*pad);start=normalizeCircleAngle(start-pad);return {start,span}; }
  function zoomCircosToSelectedPoints(points) { const angles=[];for(const point of points||[]){const custom=point?.customdata;if(Array.isArray(custom)&&custom[0]==='__studio_rows__'){const a=numeric(custom[12]);if(a!==null)angles.push(a);}}const view=minimalCircularWindow(angles);if(!view){$('plotMessage').textContent='The Circos zoom box did not contain a gene bar. Drag a box over the genomic bars you want to enlarge.';return;}if(view.span>=359.5){state.circosAngularView=null;}else{state.circosAngularView=view;}resetCircosCamera({apply:false});const fraction=Math.max(1,Math.round(360/Math.max(.1,view.span)));$('plotMessage').textContent=state.circosAngularView?`Circos partial-arc zoom: ${Math.max(.1,view.span).toFixed(1)}° shown (about 1/${fraction} of a circle). The interval keeps its true angular fraction and its radius is magnified to use the canvas more effectively; Reset restores all contigs.`:'Circos returned to the complete circle.';renderPlot(); }

  function circosComparison(effect){
    const slug=value=>String(value||'').trim().replace(/[^A-Za-z0-9._-]+/g,'_').replace(/_+/g,'_').replace(/^_+|_+$/g,'').slice(0,80)||'contrast';
    const suffix=String(effect).split('__').slice(1).join('__');
    const summary=window.__OFFLINE_STUDIO_DATA__?.de_evidence?.summary;
    const meta=(summary?.contrasts||[]).find(row=>slug(row.test_level)+'_vs_'+slug(row.reference_level)===suffix);
    if(meta)return {...meta,label:meta.contrast};
    if(!suffix){const table=state.contrastTables.find(table=>table.key===state.contrastTableKey);if(table)return {...table.contrastMeta,label:table.contrast};}
    return {label:suffix?suffix.replace(/_vs_/g,' versus ').replace(/_/g,' '):effect};
  }
  function circosEffectColumns() {
    let matches=state.columns.filter(c=>isEffectColumn(c.name)&&columnNumericFraction(c.name)>=.35).map(c=>c.name);
    const native=matches.filter(name=>/^log2FoldChange(?:__|$)/i.test(name)||/^logFC(?:__|$)/i.test(name));
    if(moduleName==='de'&&native.length)matches=native;
    if(!(moduleName==='de'&&native.length)&&state.roles.y&&isEffectColumn(state.roles.y)&&!matches.includes(state.roles.y))matches.unshift(state.roles.y);
    const scope=$('contrastSelect')?.value;
    return unique(matches).filter(effect=>{
      if(moduleName!=='de'||!['__control__','__treatments__'].includes(scope))return true;
      const meta=circosComparison(effect);if(!meta.test_level||!meta.reference_level)return false;
      return comparisonHasReference(meta)===(scope==='__control__');
    });
  }
  function matchingProbabilityColumn(effectName) {
    const suffix=String(effectName||'').replace(/^(log2.*fold(change)?|logfc|effect)[ _.-]*/i,'');
    const candidates=state.columns.filter(c=>(/padj/i.test(c.name)||/fdr/i.test(c.name)||/adj.*p/i.test(c.name)||/pvalue/i.test(c.name))&&columnNumericFraction(c.name)>=.35);
    if(suffix){const match=candidates.find(c=>c.name.toLowerCase().includes(suffix.toLowerCase()));if(match)return match.name;}
    return state.roles.value||candidates[0]?.name||null;
  }
  function traceCircos() {
    let startCol=(state.roles.x&&columnNumericFraction(state.roles.x)>=.25)?state.roles.x:numericByPattern([/^start$/i,/gene.*start/i,/position/i],false),endCol=numericByPattern([/^end$/i,/gene.*end/i,/stop/i],false),seqCol=genomeSeqColumn(),label=state.roles.label||identityColumn();
    const effects=circosEffectColumns();if(!effects.length||!startCol)return [];
    const selectedContigs=selectedGenomeContigs('Circos');if(!selectedContigs.size){$('plotMessage').textContent='Select at least one contig / replicon for Circos.';return [];}
    const usable=state.rows.map((r,i)=>({r,i,start:numeric(r[startCol]),end:endCol?numeric(r[endCol]):null,seq:String(seqCol?r[seqCol]||'Genome':'Genome')})).filter(d=>d.start!==null&&selectedContigs.has(d.seq)).map(d=>({...d,end:d.end===null?d.start:d.end}));
    if(!usable.length)return [];
    // Prefer vector SVG strokes whenever the visible Circos complexity is reasonable.
    // This keeps radial bars razor-sharp during native coordinate zoom instead of enlarging rasterized WebGL strokes.
    const vectorCircos=Boolean(state.circosAngularView&&state.circosAngularView.span<359.5)||(usable.length*Math.max(1,effects.length)<=18000),visualLineType=vectorCircos?'scatter':'scattergl';
    const ranges=new Map();usable.forEach(d=>{if(!ranges.has(d.seq))ranges.set(d.seq,{min:d.start,max:d.end});const g=ranges.get(d.seq);g.min=Math.min(g.min,d.start);g.max=Math.max(g.max,d.end);});
    const seqs=[...ranges.keys()].sort((a,b)=>String(a).localeCompare(String(b),undefined,{numeric:true}));
    const rawTotal=seqs.reduce((sum,k)=>sum+Math.max(1,ranges.get(k).max-ranges.get(k).min+1),0),gap=Math.max(1,rawTotal*.014),offsets=new Map();let cursor=0;
    seqs.forEach(k=>{offsets.set(k,cursor);cursor+=Math.max(1,ranges.get(k).max-ranges.get(k).min+1)+gap;});const total=cursor;
    function thetaAt(seq,pos){const g=ranges.get(seq);return 360*(offsets.get(seq)+(pos-g.min))/total;}
    function theta(d){return (thetaAt(d.seq,d.start)+thetaAt(d.seq,d.end))/2;}
    function niceStep(length){const target=Math.max(1,length/6),pow=Math.pow(10,Math.floor(Math.log10(target))),frac=target/pow;return (frac<=1?1:frac<=2?2:frac<=5?5:10)*pow;}
    function polarXY(angle,r){const rad=Number(angle)*Math.PI/180;return [Number(r)*Math.sin(rad),Number(r)*Math.cos(rad)];}
    const pCutoff=Math.min(1,Math.max(Number.MIN_VALUE,Number($('circosPCutoff').value)||.05)),sigOnly=$('circosSigOnly').checked,traces=[],amplitude=.36,trackGap=2*amplitude+.12,neutral=foldNeutral(),trackInfo=[];
    effects.forEach((effect,trackIndex)=>{
      const pcol=matchingProbabilityColumn(effect),base=1+trackIndex*trackGap,comparison=circosComparison(effect);
      trackInfo.push({index:trackIndex+1,effect,label:comparison.label,base,inner:base-amplitude,outer:base+amplitude});
      const rows=usable.map(d=>{const log2=numeric(d.r[effect]),display=transformLog2Effect(log2),p=pcol?numeric(d.r[pcol]):null,sig=!pcol||p===null||p<=pCutoff,nativeAngle=theta(d);return {...d,log2,display,p,sig,nativeAngle};}).filter(d=>d.log2!==null&&d.display!==null).filter(d=>!sigOnly||d.sig).filter(d=>circosAngleVisible(d.nativeAngle)).map(d=>({...d,angle:circosDisplayAngle(d.nativeAngle)}));
      const deviations=rows.map(d=>Math.abs(d.display-neutral)).filter(Number.isFinite).sort((a,b)=>a-b),robustCap=deviations.length?Math.max(Number.EPSILON,deviations[Math.min(deviations.length-1,Math.floor(deviations.length*.98))]):1;
      function addBars(kind,color,opacity){
        const subset=rows.filter(d=>kind==='up'?(d.sig&&d.log2>0):kind==='down'?(d.sig&&d.log2<0):!d.sig);if(!subset.length)return;
        const lineX=[],lineY=[],lineLinks=[],hitX=[],hitY=[],hitLinks=[],hitCustom=[];
        // Keep Circos hover/click reliable at extreme native-coordinate zoom. A single
        // invisible marker at the radial-bar midpoint can move completely outside the
        // viewport while a portion of the same bar is still visible. Place a small set
        // of hit markers along the full radial segment instead, including both tips.
        // Marker size is screen-space, so the target remains comfortable at every zoom.
        const hitFractions=[0,.25,.5,.75,1];
        subset.forEach(d=>{const mag=Math.min(1,Math.abs(d.display-neutral)/robustCap)*amplitude,r0=d.log2<0?base-mag:base,r1=d.log2<0?base:base+mag,a=polarXY(d.angle,r0),b=polarXY(d.angle,r1),tip=d.log2<0?a:b,tipFraction=d.log2<0?0:1,link=pointLink([d.i]),custom=['__studio_rows__',d.i,label?d.r[label]:`Row ${d.i+1}`,d.display,d.log2,d.p,d.seq,d.start,d.end,d.r.gene_function||d.r.product||d.r.protein_name||d.r.description||'',comparison.label,d.sig?'Significant':'Not significant',d.nativeAngle];lineX.push(a[0],b[0],null);lineY.push(a[1],b[1],null);lineLinks.push(pointLink([]),pointLink([]),pointLink([]));hitFractions.forEach(f=>{const q=polarXY(d.angle,r0+(r1-r0)*f);hitX.push(q[0]);hitY.push(q[1]);/* Keep every point hover/clickable through customdata, but expose only one focus anchor per gene (the free radial tip, on the first track) to spreadsheet-driven selection. This prevents five selection rings from appearing along one radial bar. */hitLinks.push(trackIndex===0&&f===tipFraction?link:pointLink([]));hitCustom.push(custom);});});
        traces.push(linkedTrace({type:visualLineType,mode:'lines',name:trackIndex===0?(kind==='up'?'Upregulated':kind==='down'?'Downregulated':'Not significant'):effect+' '+kind,showlegend:trackIndex===0,x:lineX,y:lineY,line:{width:2.2,color,simplify:false},opacity,hoverinfo:'skip',connectgaps:false},lineLinks));
        const hovertemplate='<b>%{customdata[2]}</b><br>comparison: %{customdata[10]}<br>'+foldScaleLabel()+': %{customdata[3]:.4g}<br>analysis log₂ FC: %{customdata[4]:.4g}<br>'+(pcol?pcol+': %{customdata[5]:.4g}<br>':'')+'status: %{customdata[11]}<br>replicon: %{customdata[6]}<br>position: %{customdata[7]}–%{customdata[8]}<br>%{customdata[9]}<extra></extra>';
        /* Fully transparent WebGL markers still participate in Plotly's picking buffer, so hover/click stays active without thousands of tiny alpha-blended black markers accumulating into an ugly dark ring. */
        traces.push(linkedTrace({type:'scattergl',mode:'markers',name:'Circos gene hit targets',showlegend:false,x:hitX,y:hitY,customdata:hitCustom,marker:{size:18,color:'rgba(0,0,0,0)',line:{width:0,color:'rgba(0,0,0,0)'}},hovertemplate,selected:{marker:{size:18,color:'rgba(0,0,0,0)',line:{width:0,color:'rgba(0,0,0,0)'}}},unselected:{marker:{opacity:1}}},hitLinks));
      }
      addBars('up',upDataColor(),.96);addBars('down',downDataColor(),.96);if(!sigOnly)addBars('ns',nsDataColor(),.58);
      const baselineTheta=circosVisibleArcAngles(1),bx=[],by=[];baselineTheta.forEach(a=>{const q=polarXY(a,base);bx.push(q[0]);by.push(q[1]);});traces.push(linkedTrace({type:visualLineType,mode:'lines',name:effect,showlegend:false,hoverinfo:'skip',x:bx,y:by,line:{width:.8,color:'#c2cbc5',simplify:false},opacity:.44},[]));
    });
    if($('showLegend').checked&&effects.length>1&&!state.circosAngularView){const angle=360*(cursor-gap*.5)/total;trackInfo.forEach(track=>{const q=polarXY(angle,track.base);traces.push(linkedTrace({type:'scatter',mode:'text',showlegend:false,hoverinfo:'skip',x:[q[0]],y:[q[1]],text:['<b>'+track.index+'</b>'],textfont:{size:12,color:'#253b2d'}},[]));});}
    const outer=1+Math.max(0,effects.length-1)*trackGap+amplitude+.24;
    seqs.forEach((seq,idx)=>{const g=ranges.get(seq),nativeA=360*offsets.get(seq)/total,nativeB=360*(offsets.get(seq)+(g.max-g.min+1))/total,color=repliconPalette[idx%repliconPalette.length],visible=circosVisibleInterval(nativeA,nativeB);if(!visible)return;const [a,b]=visible,steps=Math.max(8,Math.ceil(Math.max(1,b-a)/1.5)),arcX=[],arcY=[];for(let i=0;i<=steps;i++){const q=polarXY(a+(b-a)*i/steps,outer);arcX.push(q[0]);arcY.push(q[1]);}traces.push(linkedTrace({type:visualLineType,mode:'lines',name:seq,showlegend:false,hovertemplate:`<b>${seq}</b><extra></extra>`,x:arcX,y:arcY,line:{width:6,color,simplify:false}},[]));
      const mid=(a+b)/2,shift=seqs.length===2?(idx===0?-13:13):((idx%2===0?-1:1)*Math.min(10,Math.max(3,34/Math.max(1,seqs.length)))),rawLabelTheta=mid+shift,labelTheta=state.circosAngularView?rawLabelTheta:Math.max(2,Math.min(358,rawLabelTheta)),elbowR=outer+Math.max(.055,outer*.015),labelR=outer+Math.max(.27,outer*.10)+(idx%2)*.025,leaderEndR=labelR-Math.max(.085,outer*.02),p0=polarXY(mid,outer),p1=polarXY(mid,elbowR),p2=polarXY(labelTheta,leaderEndR),pt=polarXY(labelTheta,labelR);
      traces.push(linkedTrace({type:visualLineType,mode:'lines',showlegend:false,hoverinfo:'skip',x:[p0[0],p1[0],p2[0]],y:[p0[1],p1[1],p2[1]],line:{width:1.25,color,simplify:false}},[]));
      traces.push(linkedTrace({type:'scatter',mode:'text',name:seq,showlegend:false,hovertemplate:`<b>${seq}</b><extra></extra>`,x:[pt[0]],y:[pt[1]],text:[seq],textfont:{size:10,color},textposition:'middle center'},[]));
      const length=Math.max(1,g.max-g.min+1),step=niceStep(length),tx=[],ty=[];let tick=Math.ceil(g.min/step)*step;for(;tick<=g.max;tick+=step){const nativeAng=thetaAt(seq,tick);if(!circosAngleVisible(nativeAng))continue;const ang=circosDisplayAngle(nativeAng),q0=polarXY(ang,outer-.020),q1=polarXY(ang,outer+.010);tx.push(q0[0],q1[0],null);ty.push(q0[1],q1[1],null);}if(tx.length)traces.push(linkedTrace({type:visualLineType,mode:'lines',showlegend:false,hoverinfo:'skip',x:tx,y:ty,line:{width:.75,color:'#7d8981',simplify:false}},[]));
    });
    const boundR=outer+Math.max(.42,outer*.17);let bounds=[-boundR,boundR,-boundR,boundR];if(state.circosAngularView&&state.circosAngularView.span<359.5){const angles=circosVisibleArcAngles(.5),xs=[],ys=[],inner=Math.max(.48,1-amplitude-.10);for(const a of angles){for(const r of [inner,boundR]){const q=polarXY(a,r);xs.push(q[0]);ys.push(q[1]);}}const xmin=Math.min(...xs),xmax=Math.max(...xs),ymin=Math.min(...ys),ymax=Math.max(...ys),dx=Math.max(.18,xmax-xmin),dy=Math.max(.18,ymax-ymin),padX=dx*.14,padY=dy*.14;bounds=[xmin-padX,xmax+padX,ymin-padY,ymax+padY];}
    traces.__circosTracks=trackInfo;traces.__circosOuter=boundR;traces.__circosTrackCount=effects.length;traces.__circosContigCount=seqs.length;traces.__circosAngularView=state.circosAngularView;traces.__circosBounds=bounds;return traces;
  }
  function genomeGeneArrow(left,right,strand,y,head,h=.165,tipH=.265){
    if(strand==='.')return {x:[left,right,right,left,left],y:[y-h,y-h,y+h,y+h,y-h]};
    const [tail,tip]=strand==='-'?[right,left]:[left,right],neck=tip+(strand==='-'?head:-head);
    return {x:[tail,neck,neck,tip,neck,neck,tail,tail],y:[y-h,y-h,y-tipH,y,y+tipH,y+h,y+h,y-h]};
  }
  function traceGenomeRegion() {
    let startCol=(state.roles.x&&columnNumericFraction(state.roles.x)>=.25)?state.roles.x:numericByPattern([/^start$/i,/gene.*start/i,/position/i],false),endCol=numericByPattern([/^end$/i,/gene.*end/i,/stop/i],false),seqCol=genomeSeqColumn(),strandCol=firstColumn([/^strand$/i,/orientation/i],null,false),label=state.roles.label||identityColumn();
    if(!startCol)return [];
    const effects=circosEffectColumns(),preferredEffect=(state.roles.y&&isEffectColumn(state.roles.y))?state.roles.y:null,pCutoff=Math.min(1,Math.max(Number.MIN_VALUE,Number($('circosPCutoff').value)||.05)),windowGenes=Math.max(15,Math.min(200,Number($('genomeRegionGeneCount').value)||55));
    const usable=state.rows.map((r,i)=>({r,i,start:numeric(r[startCol]),end:endCol?numeric(r[endCol]):null,seq:String(seqCol?r[seqCol]||'Genome':'Genome')})).filter(d=>d.start!==null).map(d=>({...d,end:d.end===null?d.start:d.end,mid:(d.start+(d.end===null?d.start:d.end))/2}));if(!usable.length)return [];
    const bySeq=new Map();usable.forEach(d=>{if(!bySeq.has(d.seq))bySeq.set(d.seq,[]);bySeq.get(d.seq).push(d);});for(const rows of bySeq.values())rows.sort((a,b)=>a.start-b.start||a.end-b.end);
    if(!usable.some(d=>d.i===state.genomeRegionAnchor))return [];
    const selectedContigs=selectedGenomeContigs('Genome region');
    const selectedSeqs=[...bySeq.keys()].filter(seq=>selectedContigs.has(seq)).sort((a,b)=>String(a).localeCompare(String(b),undefined,{numeric:true}));if(!selectedSeqs.length){$('plotMessage').textContent='Select at least one contig / replicon for Genome region.';return [];}
    const viewKey=selectedSeqs.join('\u0001')+'\u0002'+String(windowGenes);if(state.genomeRegionViewKey!==viewKey){state.genomeRegionViewKey=viewKey;state.genomeRegionViewRange=null;state.genomeRegionRenderedRange=null;state.genomeRegionLockedSpan=null;}
    function burden(d){if(!effects.length)return 0;let score=0;effects.forEach(effect=>{const v=Math.abs(numeric(d.r[effect])||0),pcol=matchingProbabilityColumn(effect),pv=pcol?numeric(d.r[pcol]):null;if(pv===null||pv<=pCutoff)score=Math.max(score,v);});return score;}
    const perSeqGenes=Math.max(8,Math.floor(windowGenes/Math.max(1,selectedSeqs.length))),segments=[];
    selectedSeqs.forEach(seq=>{
      const rows=bySeq.get(seq)||[];if(!rows.length)return;let centerIndex=-1;centerIndex=rows.findIndex(d=>d.i===state.genomeRegionAnchor);
      if(centerIndex<0){const span=Math.min(perSeqGenes,rows.length);let sum=rows.slice(0,span).reduce((a,d)=>a+burden(d),0),localBest=sum,localIndex=Math.floor(span/2);for(let i=span;i<rows.length;i++){sum+=burden(rows[i])-burden(rows[i-span]);if(sum>localBest){localBest=sum;localIndex=i-Math.floor(span/2);}}centerIndex=localIndex;}
      const half=Math.floor(perSeqGenes/2),lo=Math.max(0,Math.min(Math.max(0,rows.length-perSeqGenes),centerIndex-half)),windowRows=rows.slice(lo,Math.min(rows.length,lo+perSeqGenes));
      const fullNativeMin=Math.min(...rows.map(d=>Math.min(d.start,d.end))),fullNativeMax=Math.max(...rows.map(d=>Math.max(d.start,d.end)));
      if(selectedSeqs.length===1){segments.push({seq,rows,windowRows,bufferRows:rows,nativeMin:fullNativeMin,nativeMax:fullNativeMax,span:Math.max(1,fullNativeMax-fullNativeMin+1)});return;}
      const flank=Math.min(45,Math.max(10,Math.ceil(perSeqGenes*.55))),bufferRows=rows.slice(Math.max(0,lo-flank),Math.min(rows.length,lo+perSeqGenes+flank));if(!bufferRows.length)return;
      const nativeMin=Math.min(...bufferRows.map(d=>Math.min(d.start,d.end))),nativeMax=Math.max(...bufferRows.map(d=>Math.max(d.start,d.end)));segments.push({seq,rows,windowRows,bufferRows,nativeMin,nativeMax,span:Math.max(1,nativeMax-nativeMin+1)});
    });
    if(!segments.length)return [];
    const spanValues=segments.map(s=>s.span).sort((a,b)=>a-b),medianSpan=spanValues[Math.floor(spanValues.length/2)]||1,gap=Math.max(1,medianSpan*.12);let cursor=0;
    segments.forEach(seg=>{if(selectedSeqs.length===1){seg.offset=seg.nativeMin;seg.plotStart=seg.nativeMin;seg.plotEnd=seg.nativeMax;seg.center=(seg.plotStart+seg.plotEnd)/2;}else{seg.offset=cursor;seg.plotStart=cursor;seg.plotEnd=cursor+seg.span;seg.center=(seg.plotStart+seg.plotEnd)/2;cursor=seg.plotEnd+gap;}seg.rows.forEach(d=>{d.plotStart=seg.offset+(Math.min(d.start,d.end)-seg.nativeMin);d.plotEnd=seg.offset+(Math.max(d.start,d.end)-seg.nativeMin);d.plotMid=(d.plotStart+d.plotEnd)/2;});});
    const allNativeWidths=segments.flatMap(seg=>seg.rows.map(d=>Math.max(1,Math.abs(d.end-d.start)+1))).sort((a,b)=>a-b),globalMedianWidth=allNativeWidths[Math.floor(allNativeWidths.length/2)]||1;
    const fullMin=Math.min(...segments.map(s=>s.plotStart)),fullMax=Math.max(...segments.map(s=>s.plotEnd)),fullPad=Math.max(globalMedianWidth*1.5,(fullMax-fullMin)*.002,1),fullRange=[fullMin-fullPad,fullMax+fullPad];
    let focusRows=segments.flatMap(seg=>seg.windowRows),focusMin=Math.min(...focusRows.map(d=>d.plotStart)),focusMax=Math.max(...focusRows.map(d=>d.plotEnd)),focusSpan=Math.max(globalMedianWidth*8,focusMax-focusMin),focusPad=Math.max(globalMedianWidth*2,focusSpan*.06,1),xRange=[focusMin-focusPad,focusMax+focusPad];
    if(selectedSeqs.length===1&&Array.isArray(state.genomeRegionViewRange)&&state.genomeRegionViewRange.length===2){let a=numeric(state.genomeRegionViewRange[0]),b=numeric(state.genomeRegionViewRange[1]);if(a!==null&&b!==null&&a!==b){if(a>b)[a,b]=[b,a];const requestedSpan=Math.max(Number.EPSILON,Number(state.genomeRegionLockedSpan)||Math.abs(b-a)),mid=(a+b)/2;a=mid-requestedSpan/2;b=mid+requestedSpan/2;if(a<fullRange[0]){b+=fullRange[0]-a;a=fullRange[0];}if(b>fullRange[1]){a-=b-fullRange[1];b=fullRange[1];}xRange=[Math.max(fullRange[0],a),Math.min(fullRange[1],b)];}}
    if(selectedSeqs.length===1&&!Number.isFinite(Number(state.genomeRegionLockedSpan)))state.genomeRegionLockedSpan=Math.max(Number.EPSILON,xRange[1]-xRange[0]);
    if(selectedSeqs.length===1){const perf=PERFORMANCE_RENDERING,viewSpan=Math.max(globalMedianWidth*8,xRange[1]-xRange[0]),renderPad=perf?Math.max(globalMedianWidth*12,viewSpan*.55):Math.max(globalMedianWidth*25,viewSpan*1.2),renderLo=Math.max(fullRange[0],xRange[0]-renderPad),renderHi=Math.min(fullRange[1],xRange[1]+renderPad);segments[0].bufferRows=segments[0].rows.filter(d=>d.plotEnd>=renderLo&&d.plotStart<=renderHi);state.genomeRegionRenderedRange=[renderLo,renderHi];}else state.genomeRegionRenderedRange=[fullMin,fullMax];
    const allBuffer=segments.flatMap(seg=>seg.bufferRows),widths=allBuffer.map(d=>Math.max(1,Math.abs(d.end-d.start)+1)).sort((a,b)=>a-b),medianWidth=widths[Math.floor(widths.length/2)]||globalMedianWidth,showLabels=$('showLabels').checked,traces=[],guideEntries=[],allBarValues=[];
    function normalizedStrand(d){const st=String(strandCol?d.r[strandCol]||'':'').trim().toLowerCase().replace(/−|–/g,'-');if(st==='+'||st==='plus'||st==='forward'||st==='fwd'||st==='1'||st==='1.0')return '+';if(st==='-'||st==='minus'||st==='reverse'||st==='rev'||st==='-1'||st==='-1.0')return '-';return '.';}
    const strandCenterMinus=-.52,strandCenterPlus=.52,trackArrowHalfHeight=.165,trackArrowTipHalfHeight=.265;
    function arrowPolygon(d){const left=Math.min(d.plotStart,d.plotEnd),right=Math.max(d.plotStart,d.plotEnd),length=Math.max(1,right-left),targetHead=Math.max(1,medianWidth*.25),head=Math.min(length*.45,Math.max(length*.25,targetHead)),strand=normalizedStrand(d),y=strand==='-'?strandCenterMinus:strand==='+'?strandCenterPlus:0;return genomeGeneArrow(left,right,strand,y,head,trackArrowHalfHeight,trackArrowTipHalfHeight);}
    const topEffects=effects.length?effects.slice(0,6):(preferredEffect?[preferredEffect]:[]);
    topEffects.forEach((effect,effectIndex)=>{
      const pcol=matchingProbabilityColumn(effect),rows=allBuffer.map(d=>{const log2=numeric(d.r[effect]),display=transformLog2Effect(log2),p=pcol?numeric(d.r[pcol]):null,sig=!pcol||p===null||p<=pCutoff;return {...d,log2,display,p,sig};}).filter(d=>d.display!==null);
      if(!rows.length)return;
      const nEffects=Math.max(1,topEffects.length),barWidths=rows.map(d=>Math.max(1,(Math.max(1,Math.abs(d.end-d.start)+1)*.84)/nEffects)),barX=rows.map(d=>d.plotStart+(Math.max(1,Math.abs(d.end-d.start)+1)*(effectIndex+.5)/nEffects)),barColors=rows.map(d=>!d.sig?nsDataColor():d.log2>0?upDataColor():d.log2<0?downDataColor():nsDataColor());rows.forEach((d,j)=>{allBarValues.push(d.display);guideEntries.push({x:barX[j],value:d.display,strand:normalizedStrand(d),row:d.i});});
      traces.push(linkedTrace({type:'bar',name:effect,showlegend:false,x:barX,y:rows.map(d=>d.display),width:barWidths,yaxis:'y',customdata:rows.map(d=>['__studio_rows__',d.i,label?d.r[label]:`Row ${d.i+1}`,d.log2,d.p,d.seq,d.start,d.end,Math.max(1,Math.abs(d.end-d.start)+1),d.r.gene_function||d.r.product||d.r.protein_name||d.r.description||'',effect,d.sig?'Significant':'Not significant']),marker:{color:barColors,line:{width:1.15,color:'#111111'}},opacity:.94,hovertemplate:'<b>%{customdata[2]}</b><br>comparison: %{customdata[10]}<br>'+foldScaleLabel()+': %{y:.4g}<br>analysis log₂ FC: %{customdata[3]:.4g}'+(pcol?'<br>'+pcol+': %{customdata[4]:.4g}':'')+'<br>position: %{customdata[5]}:%{customdata[6]}–%{customdata[7]}<br>gene length: %{customdata[8]} bp<br>%{customdata[9]}<extra></extra>'},rows.map(d=>pointLink([d.i]))));
    });
    // Semantic color legend: the bars themselves use per-gene colors, so explicit
    // legend swatches are clearer than one legend entry per contrast.
    const geneEffect=preferredEffect||topEffects[0]||null,genePcol=geneEffect?matchingProbabilityColumn(geneEffect):null;
    function geneStyle(d){const log2=geneEffect?numeric(d.r[geneEffect]):null,p=genePcol?numeric(d.r[genePcol]):null,sig=!genePcol||p===null||p<=pCutoff;if(log2===null)return {fill:nsDataColor(),opacity:.72,log2:null,display:null,p,sig:false};return {fill:!sig?nsDataColor():log2>0?upDataColor():log2<0?downDataColor():nsDataColor(),opacity:sig?.92:.62,log2,display:transformLog2Effect(log2),p,sig};}
    // Draw many genes in a handful of grouped polygon traces instead of one Plotly trace per gene.
    // This preserves linked-row interaction while avoiding hundreds of SVG trace objects.
    const geneGroups=new Map();
    allBuffer.forEach(d=>{const poly=arrowPolygon(d),st=geneStyle(d),name=label?String(d.r[label]??`Row ${d.i+1}`):`Row ${d.i+1}`,selected=false,length=Math.max(1,Math.abs(d.end-d.start)+1),custom=[name,st.display,st.log2,st.p,d.seq,d.start,d.end,normalizedStrand(d),length,d.r.gene_function||d.r.product||d.r.protein_name||d.r.description||'',geneEffect||'',st.sig?'Significant':'Not significant'],key=[st.fill,st.opacity,selected?'selected':'normal'].join('|');if(!geneGroups.has(key))geneGroups.set(key,{fill:st.fill,opacity:st.opacity,selected,x:[],y:[],customdata:[],links:[]});const g=geneGroups.get(key);for(let k=0;k<poly.x.length;k++){g.x.push(poly.x[k]);g.y.push(poly.y[k]);g.customdata.push(['__studio_rows__',d.i,...custom]);g.links.push(pointLink([d.i]));}g.x.push(null);g.y.push(null);g.customdata.push(null);g.links.push(pointLink([]));});
    geneGroups.forEach(g=>{traces.push(linkedTrace({type:'scatter',mode:'lines',name:'Gene track',showlegend:false,x:g.x,y:g.y,yaxis:'y2',fill:'toself',fillcolor:g.fill,opacity:g.opacity,line:{width:g.selected?2.0:1.0,color:g.selected?selectedDataColor():'#344239'},customdata:g.customdata,connectgaps:false,hoveron:'points+fills',hovertemplate:'<b>%{customdata[2]}</b><br>position: %{customdata[6]}:%{customdata[7]}–%{customdata[8]}<br>gene length: %{customdata[10]} bp<br>direction: %{customdata[9]}'+(geneEffect?'<br>'+foldScaleLabel()+': %{customdata[3]:.4g}<br>analysis log₂ FC: %{customdata[4]:.4g}'+(genePcol?'<br>'+genePcol+': %{customdata[5]:.4g}':''):'')+'<br>%{customdata[11]}<extra></extra>'},g.links));});
    if(showLabels){segments.forEach(seg=>{const candidates=seg.bufferRows.filter(d=>d.plotMid>=xRange[0]&&d.plotMid<=xRange[1]),span=Math.max(1,xRange[1]-xRange[0]),labelled=candidates.filter(d=>Math.max(1,Math.abs(d.end-d.start)+1)>=span/45).slice(0,16);if(labelled.length)traces.push(linkedTrace({type:'scatter',mode:'text',showlegend:false,hoverinfo:'skip',x:labelled.map(d=>d.plotMid),y:labelled.map(d=>normalizedStrand(d)==='-'?-.78:normalizedStrand(d)==='+'?.78:0),yaxis:'y2',text:labelled.map(d=>label?String(d.r[label]??''):''),textfont:{size:10,color:'#354239'}},labelled.map(d=>pointLink([d.i]))));});}
    const strandKinds=new Set(allBuffer.map(normalizedStrand)),strandTickVals=[],strandTickText=[];if(strandKinds.has('-')){strandTickVals.push(strandCenterMinus);strandTickText.push('− strand');}if(strandKinds.has('.')){strandTickVals.push(0);strandTickText.push('Strand unavailable');}if(strandKinds.has('+')){strandTickVals.push(strandCenterPlus);strandTickText.push('+ strand');}
    const finiteBarValues=allBarValues.filter(v=>Number.isFinite(Number(v))).map(Number),barMin=Math.min(0,...finiteBarValues),barMax=Math.max(0,...finiteBarValues),barSpan=Math.max(1e-9,barMax-barMin||Math.max(1,Math.abs(barMax),Math.abs(barMin))),computedBarYRange=[barMin-barSpan*.055,barMax+barSpan*.055],autoScaleY=$('genomeRegionAutoScale')?.checked!==false;let barYRange=computedBarYRange;if(autoScaleY||!Array.isArray(state.genomeRegionYRange)||state.genomeRegionYRange.length!==2){state.genomeRegionYRange=[...computedBarYRange];}else{const lockedY=state.genomeRegionYRange.map(numeric);if(lockedY.every(v=>v!==null)&&lockedY[0]!==lockedY[1])barYRange=lockedY;else state.genomeRegionYRange=[...computedBarYRange];}
    const contigBlocks=segments.map(s=>({seq:s.seq,start:s.plotStart,end:s.plotEnd,center:s.center,nativeMin:s.nativeMin,nativeMax:s.nativeMax}));traces.__genomeRegion={seq:selectedSeqs.length===1?selectedSeqs[0]:`${selectedSeqs.length} selected contigs`,xRange,fullRange,effects:topEffects,geneEffect,strandTickVals,strandTickText,contigBlocks,multiContig:selectedSeqs.length>1,renderedRange:state.genomeRegionRenderedRange,guideEntries,barYRange,strandCenterMinus,strandCenterPlus,trackArrowHalfHeight,trackArrowTipHalfHeight};return traces;
  }

  function traceHeatmap() {
    const x=state.roles.x,y=state.roles.y,z=state.roles.value; if(!x||!z)return [];
    const significance=['enrichment','combined'].includes(moduleName)&&/^(p\.adjust|p_adjust_BH|padj|FDR|pvalue)$/i.test(z),valueFor=row=>{const value=displayedNumeric(row,z);return significance?(value!==null&&value>=0&&value<=1?-Math.log10(Math.max(value,1e-300)):null):value;},valueTitle=significance?(/^pvalue$/i.test(z)?'−log₁₀ p-value':'−log₁₀ adjusted p'):prettyAxisName(z);
    if(!y){
      const usable=state.rows.map((r,i)=>({r,i,v:valueFor(r)})).filter(d=>d.v!==null).sort((a,b)=>Math.abs(b.v)-Math.abs(a.v)).slice(0,28);if(!usable.length)return [];
      const links=[usable.map(d=>pointLink([d.i]))],customdata=[links[0].map(link=>['__studio_rows__',...link.rows])];
      return [linkedTrace({type:'heatmap',x:usable.map(d=>d.r[x]),y:[z],z:[usable.map(d=>d.v)],customdata,colorscale:$('colorScale').value,colorbar:{title:{text:valueTitle||'Heatmap value',side:'right'}},hovertemplate:'<b>%{x}</b><br>%{y}: %{z:.4g}<extra></extra>',meta:{bra_compact_heatmap:true}},links)];
    }
    const values=new Map(),sourceRows=new Map(),xScores=new Map(),yScores=new Map();
    state.rows.forEach(r=>{ const xv=r[x],yv=r[y],zv=valueFor(r); if(zv===null)return; const xk=String(xv),yk=String(yv),k=xk+'\u0000'+yk,score=Math.abs(Number(zv)||0);if(!values.has(k))values.set(k,[]);values.get(k).push(zv);if(!sourceRows.has(k))sourceRows.set(k,[]);sourceRows.get(k).push(studioRowIndex(r));xScores.set(xk,(xScores.get(xk)||0)+score+1e-9);yScores.set(yk,(yScores.get(yk)||0)+score+1e-9); });
    const ranked=(scores,limit)=>[...scores.entries()].sort((a,b)=>b[1]-a[1]||a[0].localeCompare(b[0])).slice(0,limit).map(item=>item[0]);
    const directionOrder=['pooled','higher','lower'],xs=/^direction$/i.test(x)?directionOrder.filter(value=>xScores.has(value)).concat(ranked(xScores,24).filter(value=>!directionOrder.includes(value))):ranked(xScores,24),ys=ranked(yScores,18);if(!xs.length||!ys.length)return [];
    const matrix=ys.map(yv=>xs.map(xv=>{const k=String(xv)+'\u0000'+String(yv);return values.has(k)?aggregate(values.get(k),$('aggregation').value):null;}));
    const links=ys.map(yv=>xs.map(xv=>pointLink(sourceRows.get(String(xv)+'\u0000'+String(yv))||[])));
    const customdata=links.map(row=>row.map(link=>['__studio_rows__',...link.rows]));
    return [linkedTrace({type:'heatmap',x:xs,y:ys,z:matrix,customdata,colorscale:$('colorScale').value,colorbar:{title:{text:valueTitle||'Heatmap value',side:'right'}},hovertemplate:'<b>%{x}</b><br>%{y}<br>'+valueTitle+': %{z:.4g}<extra></extra>',meta:{bra_compact_heatmap:true}},links)];
  }
  function traceDot() {
    const traces=tracesScatter('markers'); traces.forEach(t=>{t.marker.sizemode='area'; t.marker.sizeref=1;}); return traces;
  }
  function traceNetwork() {
    const source=state.roles.x,target=state.roles.y; if(!source||!target)return [];
    const maxEdges=Math.max(10,Math.min(5000,Number($('networkEdges').value)||500));
    const edges=state.rows.slice(0,maxEdges).filter(r=>r[source]!==null&&r[target]!==null); const nodes=unique(edges.flatMap(r=>[String(r[source]),String(r[target])])).slice(0,700); const n=nodes.length; if(!n)return [];
    const degree=new Map(nodes.map(x=>[x,0])),nodeRows=new Map(nodes.map(x=>[x,[]])),nodeFunctions=new Map(),nodeModules=new Map();edges.forEach(r=>{const a=String(r[source]),b=String(r[target]),index=studioRowIndex(r),moduleValue=String(r.module??r.module_id??'').trim();if(degree.has(a)){degree.set(a,degree.get(a)+1);nodeRows.get(a).push(index);if(!nodeFunctions.get(a))nodeFunctions.set(a,networkFunctionForGene(a,r,'source'));if(moduleValue&&!nodeModules.get(a))nodeModules.set(a,renamedModule(moduleValue));}if(degree.has(b)){degree.set(b,degree.get(b)+1);nodeRows.get(b).push(index);if(!nodeFunctions.get(b))nodeFunctions.set(b,networkFunctionForGene(b,r,'target'));if(moduleValue&&!nodeModules.get(b))nodeModules.set(b,renamedModule(moduleValue));}});nodes.forEach(node=>{if(!nodeFunctions.get(node))nodeFunctions.set(node,networkFunctionForGene(node));});
    const pos=new Map(); const layout=$('networkLayout').value;
    if(layout==='grid'){const cols=Math.ceil(Math.sqrt(n));nodes.forEach((node,i)=>pos.set(node,[i%cols,-Math.floor(i/cols)]));}
    else if(layout==='concentric'){const sorted=[...nodes].sort((a,b)=>(degree.get(b)||0)-(degree.get(a)||0));sorted.forEach((node,i)=>{const ring=Math.floor(Math.sqrt(i)),start=ring*ring,count=Math.max(1,(ring+1)*(ring+1)-start),angle=2*Math.PI*(i-start)/count,r=ring+1;pos.set(node,[r*Math.cos(angle),r*Math.sin(angle)]);});}
    else {nodes.forEach((node,i)=>pos.set(node,[Math.cos(2*Math.PI*i/n),Math.sin(2*Math.PI*i/n)]));if(layout==='force'&&n<=250){const nodeIndex=new Map(nodes.map((x,i)=>[x,i]));const coords=nodes.map(x=>pos.get(x).slice());const area=16,k=Math.sqrt(area/n);for(let iter=0;iter<45;iter++){const disp=coords.map(()=>[0,0]);for(let i=0;i<n;i++)for(let j=i+1;j<n;j++){let dx=coords[i][0]-coords[j][0],dy=coords[i][1]-coords[j][1],d=Math.sqrt(dx*dx+dy*dy)+.01,f=k*k/d;disp[i][0]+=dx/d*f;disp[i][1]+=dy/d*f;disp[j][0]-=dx/d*f;disp[j][1]-=dy/d*f;}edges.forEach(e=>{const i=nodeIndex.get(String(e[source])),j=nodeIndex.get(String(e[target]));if(i===undefined||j===undefined)return;let dx=coords[i][0]-coords[j][0],dy=coords[i][1]-coords[j][1],d=Math.sqrt(dx*dx+dy*dy)+.01,f=d*d/k;disp[i][0]-=dx/d*f;disp[i][1]-=dy/d*f;disp[j][0]+=dx/d*f;disp[j][1]+=dy/d*f;});const temp=.12*(1-iter/45);for(let i=0;i<n;i++){const d=Math.sqrt(disp[i][0]**2+disp[i][1]**2)||1;coords[i][0]+=disp[i][0]/d*Math.min(d,temp);coords[i][1]+=disp[i][1]/d*Math.min(d,temp);}}nodes.forEach((node,i)=>pos.set(node,coords[i]));}}
    const ex=[],ey=[];edges.forEach(r=>{const a=pos.get(String(r[source])),b=pos.get(String(r[target]));if(!a||!b)return;ex.push(a[0],b[0],null);ey.push(a[1],b[1],null);});
    const customdata=nodes.map(node=>[node,nodeFunctions.get(node)||'Function not available',nodeModules.get(node)||'',degree.get(node)||0]);
    return [linkedTrace({type:'scatter',mode:'lines',x:ex,y:ey,hoverinfo:'skip',line:{width:1,color:colorToHex($('networkEdgeColor')?.value,'#7b8d83')},name:'',showlegend:false},[]),linkedTrace({type:'scatter',mode:'markers'+($('showLabels').checked?'+text':''),x:nodes.map(x=>pos.get(x)[0]),y:nodes.map(x=>pos.get(x)[1]),text:nodes,textposition:'top center',customdata,hovertemplate:'<b>%{customdata[0]}</b><br>Gene function: %{customdata[1]}<br>Module: %{customdata[2]}<br>Degree: %{customdata[3]}<extra></extra>',marker:{size:nodes.map(x=>6+Math.sqrt(degree.get(x)||0)*2),opacity:Number($('opacity').value),color:colorToHex($('networkNodeColor')?.value,'#377497')},selected:{marker:{opacity:1,line:{width:3,color:selectedDataColor()}}},unselected:{marker:{opacity:.2}},name:'',showlegend:false},nodes.map(node=>pointLink(nodeRows.get(node))))];
  }
  function genomeGuidePath(meta,range) {
    if(!meta||!Array.isArray(meta.guideEntries)||!Array.isArray(range)||range.length!==2)return '';let lo=numeric(range[0]),hi=numeric(range[1]);if(lo===null||hi===null||lo===hi)return '';if(lo>hi)[lo,hi]=[hi,lo];
    const visible=meta.guideEntries.filter(g=>Number.isFinite(Number(g.x))&&g.x>=lo&&g.x<=hi),guideCap=PERFORMANCE_RENDERING?110:160,stride=Math.max(1,Math.ceil(visible.length/guideCap)),entries=visible.filter((_g,i)=>i%stride===0),barRange=Array.isArray(meta.barYRange)?meta.barYRange:[-1,1],barDomain=[.158,1],trackRange=[-1.12,1.12],trackDomain=[.050,.142],map=(v,r,d)=>d[0]+((v-r[0])/Math.max(Number.EPSILON,r[1]-r[0]))*(d[1]-d[0]),parts=[];
    for(const g of entries){const value=Number(g.value),startValue=value<0?value:0,startPaper=Math.max(barDomain[0],Math.min(barDomain[1],map(startValue,barRange,barDomain))),strand=String(g.strand||'.'),center=strand==='-'?Number(meta.strandCenterMinus??-.52):strand==='+'?Number(meta.strandCenterPlus??.52):0,half=strand==='.'?Number(meta.trackArrowHalfHeight??.165):Number(meta.trackArrowTipHalfHeight??.265),arrowTop=Math.min(trackRange[1],center+half),endPaper=Math.max(trackDomain[0],Math.min(trackDomain[1],map(arrowTop,trackRange,trackDomain))),x=Number(g.x);if(!Number.isFinite(x))continue;parts.push(`M ${x},${startPaper.toFixed(6)} L ${x},${endPaper.toFixed(6)}`);}
    return parts.join(' ');
  }
  function updateGenomeGuidePath(lo,hi) {
    if($('plotType').value!=='Genome region'||!$('genomeRegionGuideLines')?.checked)return;const meta=state.figure?.data?.__genomeRegion,index=meta?.guideShapeIndex;if(!meta||!Number.isInteger(index))return;const path=genomeGuidePath(meta,[lo,hi]);try{Plotly.relayout('plot',{[`shapes[${index}].path`]:path});if(state.figure?.layout?.shapes?.[index])state.figure.layout.shapes[index].path=path;}catch(_err){}
  }
  function studioColorbarCandidates(graph){
    const candidates=[],seen=new Set(),add=item=>{if(item&&!seen.has(item.key)){seen.add(item.key);candidates.push(item);}};
    for(const key of Object.keys(graph?._fullLayout||{})){if(/^coloraxis\d*$/.test(key)&&graph._fullLayout[key]?.showscale!==false)add({kind:'layout',layoutKey:key,key:'layout:'+key});}
    (graph?._fullData||[]).forEach((trace,index)=>{const input=graph?.data?.[index]||trace,uid=String(trace?.uid||input?.uid||'');if(trace?.marker?.showscale===true&&!trace?.marker?.coloraxis)add({kind:'trace',traceIndex:index,path:'marker.colorbar',uid,key:'trace:'+index+':marker.colorbar'});if(trace?.showscale===true&&!trace?.coloraxis)add({kind:'trace',traceIndex:index,path:'colorbar',uid,key:'trace:'+index+':colorbar'});});return candidates;
  }
  function studioColorbarPosition(graph,descriptor){let source,full;if(descriptor.kind==='layout'){source=graph?.layout?.[descriptor.layoutKey]?.colorbar;full=graph?._fullLayout?.[descriptor.layoutKey]?.colorbar;}else{const input=graph?.data?.[descriptor.traceIndex],computed=graph?._fullData?.[descriptor.traceIndex];source=descriptor.path==='marker.colorbar'?input?.marker?.colorbar:input?.colorbar;full=descriptor.path==='marker.colorbar'?computed?.marker?.colorbar:computed?.colorbar;}const x=Number(source?.x),y=Number(source?.y),fullX=Number(full?.x),fullY=Number(full?.y);return {x:Number.isFinite(x)?x:(Number.isFinite(fullX)?fullX:1.02),y:Number.isFinite(y)?y:(Number.isFinite(fullY)?fullY:.5)};}
  function studioMoveColorbar(graph,descriptor,x,y){try{return descriptor.kind==='layout'?Promise.resolve(Plotly.relayout(graph,{[descriptor.layoutKey+'.colorbar.x']:x,[descriptor.layoutKey+'.colorbar.y']:y})):Promise.resolve(Plotly.restyle(graph,{[descriptor.path+'.x']:x,[descriptor.path+'.y']:y},[descriptor.traceIndex]));}catch(_err){return Promise.resolve();}}
  function studioColorbarEdit(update){return Boolean(update&&typeof update==='object'&&Object.keys(update).some(key=>/(?:^|\.)colorbar\.(?:x|y|xanchor|yanchor)$/.test(String(key))));}
  function studioCartesianDomains(graph){const domains={};for(const key of Object.keys(graph?._fullLayout||{})){if(!/^xaxis\d*$/.test(key))continue;const input=graph?.layout?.[key],full=graph?._fullLayout?.[key];if(input?.visible===false||full?.visible===false)continue;const domain=Array.isArray(input?.domain)?input.domain:full?.domain;if(Array.isArray(domain)&&domain.length===2&&domain.every(value=>Number.isFinite(Number(value))))domains[key]=domain.map(Number);}return domains;}
  function studioColorbarOccupiesRight(graph,positions){const anchoredRight=positions.some(item=>Number.isFinite(item.x)&&item.x>=.97),size=graph?._fullLayout?._size,rect=graph?.getBoundingClientRect?.(),bars=[...(graph?.querySelectorAll?.('g.colorbar')||[])];if(size&&rect&&bars.length){const paperRight=rect.left+Number(size.l||0)+Number(size.w||0);return anchoredRight||bars.some(bar=>{const box=bar.getBoundingClientRect();return box.width>0&&box.right>=paperRight+12;});}return anchoredRight;}
  function studioDomainUpdates(dragState,expand){const entries=Object.entries(dragState?.domains||{});if(!entries.length)return {};const minimum=Math.min(...entries.map(([,domain])=>domain[0])),maximum=Math.max(...entries.map(([,domain])=>domain[1])),updates={};if(!expand||maximum>=.995||maximum<=minimum){for(const [key,domain] of entries)updates[key+'.domain']=[...domain];return updates;}const scale=(1-minimum)/(maximum-minimum);for(const [key,domain] of entries)updates[key+'.domain']=[minimum+(domain[0]-minimum)*scale,minimum+(domain[1]-minimum)*scale];return updates;}
  function studioColorbarPixelGeometry(graph,descriptors){const size=graph?._fullLayout?._size,rect=graph?.getBoundingClientRect?.();if(!size||!rect||!Number.isFinite(Number(size.w))||Number(size.w)<=0)return null;const groups=[...(graph?.querySelectorAll?.('g.colorbar')||[])],paperLeft=rect.left+Number(size.l||0),paperRight=paperLeft+Number(size.w||0),items=descriptors.map((descriptor,index)=>{const classMatch=group=>{const name=String(group?.getAttribute?.('class')||'');return (descriptor.uid&&name.includes(descriptor.uid))||(descriptor.kind==='layout'&&name.includes(descriptor.layoutKey));},group=groups.find(classMatch)||groups[index],box=group?.getBoundingClientRect?.(),position=studioColorbarPosition(graph,descriptor);return {descriptor,position,anchorX:paperLeft+position.x*Number(size.w),box};});return {size,rect,paperLeft,paperRight,items};}
  function studioReflowForColorbars(graph){
    const dragState=graph?.__braStudioColorbarState;if(!dragState||dragState.applying||!studioPlotIsDisplayed(graph)||graph.layout?.meta?.bra_heatmap_labels&&!graph.__braGradientMoved)return;const descriptors=studioColorbarCandidates(graph),positions=descriptors.map(item=>studioColorbarPosition(graph,item)),rightOccupied=studioColorbarOccupiesRight(graph,positions),geometry=studioColorbarPixelGeometry(graph,descriptors),requested=Number($('rightAxisSpace')?.value)||0;let target=requested||(rightOccupied?dragState.marginRight:28);
    if(!requested&&rightOccupied&&geometry){const rightBars=geometry.items.filter(item=>item.box?.width>0&&item.box.left>=geometry.paperRight-10);if(rightBars.length){const left=Math.min(...rightBars.map(item=>item.box.left));target=Math.max(36,Math.min(dragState.marginRight,Math.ceil(geometry.rect.right-left+10)));}}
    const anchors=geometry?.items.map(item=>({descriptor:item.descriptor,x:item.anchorX,y:item.position.y}))||[],update={'margin.r':target,...studioDomainUpdates(dragState,target<dragState.marginRight-1)};dragState.applying=true;
    Promise.resolve(Plotly.relayout(graph,update)).then(()=>{const size=graph?._fullLayout?._size,rect=graph?.getBoundingClientRect?.();if(!size||!rect||!Number.isFinite(Number(size.w))||Number(size.w)<=0)return;const paperLeft=rect.left+Number(size.l||0),width=Number(size.w);return Promise.all(anchors.map(item=>studioMoveColorbar(graph,item.descriptor,Math.max(-2,Math.min(3,(item.x-paperLeft)/width)),item.y)));}).then(()=>safeStudioResize(graph)).catch(()=>{}).finally(()=>{dragState.applying=false;});
  }
  function queueStudioColorbarReflow(graph){const dragState=graph?.__braStudioColorbarState;if(!dragState)return;if(dragState.frame)cancelAnimationFrame(dragState.frame);dragState.frame=requestAnimationFrame(()=>{dragState.frame=requestAnimationFrame(()=>{dragState.frame=0;studioReflowForColorbars(graph);});});}
  function bindStudioColorbarPointerDrag(graph){
    if(!graph||graph.__braStudioColorbarPointerBound)return;graph.__braStudioColorbarPointerBound=true;
    graph.addEventListener('pointerdown',event=>{
      if(event.button!==0||event.target?.closest?.('.modebar'))return;const group=event.target?.closest?.('g.colorbar');if(!group)return;
      const groups=[...(graph.querySelectorAll?.('g.colorbar')||[])],index=groups.indexOf(group),candidates=studioColorbarCandidates(graph),className=String(group.getAttribute?.('class')||''),descriptor=candidates.find(item=>item.uid&&className.includes(item.uid))||candidates.find(item=>item.kind==='layout'&&className.includes(item.layoutKey))||candidates[index];if(index<0||!descriptor)return;
      const start=studioColorbarPosition(graph,descriptor),size=graph?._fullLayout?._size,graphRect=graph.getBoundingClientRect(),barRect=group.getBoundingClientRect(),paperWidth=Math.max(1,Number(size?.w)||graph.clientWidth||1),paperHeight=Math.max(1,Number(size?.h)||graph.clientHeight||1),paperLeft=graphRect.left+Number(size?.l||0),anchorX=paperLeft+start.x*paperWidth,leftOffset=barRect.left-anchorX,rightOffset=barRect.right-anchorX,minX=Math.max(-2,(graphRect.left+4-paperLeft-leftOffset)/paperWidth),maxX=Math.min(3,(graphRect.right-4-paperLeft-rightOffset)/paperWidth),drag={id:event.pointerId,descriptor,startX:event.clientX,startY:event.clientY,valueX:start.x,valueY:start.y,paperWidth,paperHeight,minX:Math.min(minX,maxX),maxX:Math.max(minX,maxX),moved:false};
      graph.__braStudioColorbarDrag=drag;const state=graph.__braStudioColorbarState;if(state)state.dragging=true;graph.classList.add('bra-colorbar-dragging');
      const move=moveEvent=>{const current=graph.__braStudioColorbarDrag;if(!current||moveEvent.pointerId!==current.id)return;const dx=moveEvent.clientX-current.startX,dy=moveEvent.clientY-current.startY;if(Math.hypot(dx,dy)>3)current.moved=true;const x=Math.max(current.minX,Math.min(current.maxX,current.valueX+dx/current.paperWidth)),y=Math.max(.08,Math.min(.92,current.valueY-dy/current.paperHeight));studioMoveColorbar(graph,current.descriptor,x,y);moveEvent.preventDefault();moveEvent.stopPropagation();};
      const stop=upEvent=>{const current=graph.__braStudioColorbarDrag;if(!current||upEvent.pointerId!==current.id)return;window.removeEventListener('pointermove',move,true);window.removeEventListener('pointerup',stop,true);window.removeEventListener('pointercancel',stop,true);graph.__braStudioColorbarDrag=null;graph.classList.remove('bra-colorbar-dragging');const currentState=graph.__braStudioColorbarState;if(currentState)currentState.dragging=false;if(current.moved){graph.__braGradientMoved=true;queueStudioColorbarReflow(graph);}upEvent.preventDefault();upEvent.stopPropagation();};
      window.addEventListener('pointermove',move,true);window.addEventListener('pointerup',stop,true);window.addEventListener('pointercancel',stop,true);event.preventDefault();event.stopPropagation();
    },true);
  }
  function prepareDraggableColorbars(graph){
    if(!graph)return;const full=graph._fullLayout||{},explicitRight=Number(graph.layout?.margin?.r),computedRight=Number(full?.margin?.r),dragState={marginRight:Number.isFinite(explicitRight)?explicitRight:(Number.isFinite(computedRight)?computedRight:170),bars:{},domains:studioCartesianDomains(graph),applying:false,frame:0};for(const item of studioColorbarCandidates(graph))dragState.bars[item.key]={descriptor:item,...studioColorbarPosition(graph,item)};graph.__braStudioColorbarState=dragState;if(graph.__braStudioColorbarDragBound||typeof graph.on!=='function')return;graph.__braStudioColorbarDragBound=true;
    // Plotly does not consistently expose native colour-bar dragging for every
    // trace type (notably scattergl). The pointer controller covers the whole
    // rendered bar, then reclaims its former right gutter after the move.
    bindStudioColorbarPointerDrag(graph);
    graph.on('plotly_relayout',update=>{const current=graph.__braStudioColorbarState;if(!current?.applying&&!current?.dragging&&studioColorbarEdit(update))queueStudioColorbarReflow(graph);});
    graph.on('plotly_restyle',update=>{const current=graph.__braStudioColorbarState,payload=Array.isArray(update)?update[0]:update;if(!current?.dragging&&studioColorbarEdit(payload))queueStudioColorbarReflow(graph);});
  }
  function resetStudioColorbars(graph){if(graph)graph.__braGradientMoved=false;const dragState=graph?.__braStudioColorbarState;if(!dragState||!studioPlotIsDisplayed(graph))return;dragState.applying=true;Promise.resolve(Plotly.relayout(graph,{'margin.r':dragState.marginRight,...studioDomainUpdates(dragState,false)})).then(()=>{for(const saved of Object.values(dragState.bars))studioMoveColorbar(graph,saved.descriptor,saved.x,saved.y);return safeStudioResize(graph);}).catch(()=>{}).finally(()=>{dragState.applying=false;});}
  function studioHasVisibleColorbar(data,layout){for(const key of Object.keys(layout||{})){if(/^coloraxis\d*$/.test(key)&&layout[key]?.showscale!==false)return true;}const colourTypes=new Set(['heatmap','contour','histogram2d','histogram2dcontour','surface','mesh3d','cone','streamtube','isosurface','volume','choropleth','choroplethmap','choroplethmapbox']);return (data||[]).some(trace=>trace?.marker?.showscale===true||trace?.showscale===true||(colourTypes.has(String(trace?.type||'').toLowerCase())&&trace?.showscale!==false));}
  function applyFunctionalCategoricalXAxisLayout(layout,data,type){
    if(!['enrichment','network','combined'].includes(moduleName)||!layout?.xaxis||type==='Network')return;
    const horizontalBar=type==='Bar'&&$('barOrientation')?.value==='h',role=horizontalBar?state.roles.y:state.roles.x,applicable=['Dot plot','Bar','Scatter','Line','Heatmap','Histogram'].includes(type),categorical=role&&columnKind(role)==='categorical',heat=data?.find?.(trace=>trace?.type==='heatmap');if(!applicable||!categorical||(type==='Heatmap'&&Array.isArray(heat?.x)&&heat.x.length>12))return;
    if(type==='Bar'&&!horizontalBar){layout.meta={...(layout.meta||{}),bra_vertical_bar_labels:true};return;}
    layout.xaxis.tickangle=-45;layout.xaxis.automargin=true;layout.margin=layout.margin||{};layout.margin.b=Math.max(112,Number(layout.margin.b)||0);
  }
  function renderDEEvidenceFigure(figure=state.deEvidenceFigure) {
    if(!figure||(figure.key&&figure.key!==deEvidenceKey()))return;
    const {data, layout:base, revision}=figure;
    const dark=$('theme').value==='dark',ink=dark?'#f3f5f3':'#1e2a22';
    const background=colorToHex($('plotBackgroundColor').value,dark?'#202522':'#ffffff');
    const margin={l:base.margin?.l??(base.yaxis2?44:85),r:base.margin?.r??(figure.key==='effect'?volcanoRightMargin():data.some(trace=>trace.type==='heatmap')?105:35),
      t:Math.max($('plotTitle').value?64:30,base.margin?.t||0),b:base.margin?.b??85,pad:0};
    for(const [edge,control] of Object.entries({l:'yAxisSpace',r:'rightAxisSpace',t:'topAxisSpace',b:'xAxisSpace'})){
      margin[edge]=Number($(control).value)||margin[edge];
    }
    const axis=(defaults,input,side)=>({
      showline:true,linewidth:2,linecolor:dark?'#f3f5f3':'#000000',ticks:'outside',tickcolor:ink,zeroline:false,
      ...defaults,showgrid:defaults?.showgrid??$('showGrid').checked,automargin:!Number($(side).value),
      title:{...defaults?.title,text:$('showAxisTitles').checked?esc($(input).value)||defaults?.title?.text||'':''}
    });
    const hasLegend=$('showLegend').checked&&data.filter(trace=>trace.name&&trace.showlegend!==false).length>1;
    const legend={x:1,y:1.02,xanchor:'right',yanchor:'bottom',...base.legend,...state.deEvidenceLegend?.get(figure.key),font:graphFont(),visible:hasLegend};
    const layout={
      ...base,autosize:true,margin,uirevision:revision,dragmode:$('dragMode').value,legend,...(base.legend2?{legend2:{...base.legend2,...state.deEvidenceLegend?.get(figure.key+':legend2'),font:graphFont(),visible:hasLegend}}:{}),
      title:{text:esc($('plotTitle').value),x:0,xref:'paper',xanchor:'left',y:.995,yanchor:'top'},font:graphFont(),paper_bgcolor:background,plot_bgcolor:background,
      hovermode:'closest',hoverlabel:{bgcolor:'#ffffff',bordercolor:'#789083',font:{...graphFont(),color:'#173426'},align:'left',namelength:-1},
      showlegend:hasLegend,
      xaxis:axis(base.xaxis,'xTitle','xAxisSpace'),yaxis:axis(base.yaxis,'yTitle','yAxisSpace'),
      ...(base.yaxis2?{yaxis2:{showline:true,linewidth:2,linecolor:dark?'#f3f5f3':'#000000',zeroline:false,
        ...base.yaxis2,title:$('showAxisTitles').checked?base.yaxis2.title:undefined}}:{})
    };
    applyGenericTypographyCss();
    const graph=$('plot');if(figure.key==='qc'&&base.barmode==='stack'){const header=$('plotTitle').value?38:8;margin.t=Number($('topAxisSpace').value)||Math.max(header+35,graphFont().size*2.5+15);if(!state.deEvidenceLegend?.has(figure.key))Object.assign(layout.legend,{yref:'container',y:1-header/Math.max(1,graph.clientHeight),yanchor:'top'});}if(figure.key==='region'){graph.__braRegionLayoutWidth=graph.clientWidth;const size=graphFont().size,header=$('plotTitle').value?36:8,canvas=document.createElement('canvas'),ctx=canvas.getContext('2d');ctx.font=size+'px '+graphFont().family;const anchor=(layout.annotations||[]).find(a=>a.name==='BRA_SELECTED_GENE'),selectedWidth=ctx.measureText(String(anchor?.text||'').replace(/<[^>]*>/g,'')).width,legendWidth=Math.max(0,...data.filter(t=>t.showlegend!==false).map(t=>ctx.measureText(String(t.name||'')).width))+50,legendTop=header+(graph.clientWidth<selectedWidth+legendWidth+margin.l+margin.r+24?size*1.5+10:0);margin.t=Number($('topAxisSpace').value)||Math.ceil(size*1.4*5+legendTop+12);layout.annotations=(layout.annotations||[]).map(a=>a.name==='BRA_SELECTED_GENE'?{...a,y:1,yshift:margin.t-header,yanchor:'top'}:a);if(!state.deEvidenceLegend?.has(figure.key))Object.assign(layout.legend,{yref:'container',y:1-legendTop/Math.max(1,graph.clientHeight),yanchor:'top'});}graph.classList.remove('bra-fit-heatmap-labels');prepareStudioHeatmapLayout(layout,data);
    titleCasePlotLabels(layout,data);state.figure={data,layout};
    const current=state.figure;
    Plotly.react(graph,data,layout,{responsive:true,displaylogo:false,displayModeBar:false,scrollZoom:true,
      edits:{legendPosition:hasLegend}})
      .then(()=>{
        if(state.figure!==current)return;
        if(figure.key==='region'){const index=(graph.layout.annotations||[]).findIndex(a=>a.name==='BRA_SELECTED_GENE'),shift=graph._fullLayout._size.t-($('plotTitle').value?36:8);if(index>=0&&Math.abs(graph.layout.annotations[index].yshift-shift)>.5)Plotly.relayout(graph,{['annotations['+index+'].yshift']:shift});}
        bindPlotSelectionEvents();markStudioSelectionInfo();
        if(graph.__deLegendPositionHandler!==graph._ev){
          graph.__deLegendPositionHandler=graph._ev;
          graph.on('plotly_relayout',change=>{
            const key=deEvidenceKey();
            if(!key)return;
            for(const name of ['legend','legend2'])if([name+'.x',name+'.y'].some(property=>Number.isFinite(change[property]))){
              state.deEvidenceLegend??=new Map();const {x,y,xanchor,yanchor}=graph.layout[name];
              state.deEvidenceLegend.set(key+(name==='legend2'?':legend2':''),{x,y,xanchor,yanchor});
              if(state.figure?.layout)state.figure.layout[name]={...graph.layout[name]};
            }
          });
        }
        prepareDraggableColorbars(graph);
        safeStudioResize();
      })
      .catch(error=>{if(state.figure===current)$('plotMessage').textContent='Could not draw this view. '+error.message;});
  }

  function showDEEvidenceFigure({traces,layout,message='',placeholder=false}) {
    const key=deEvidenceKey();
    if(!key)return;
    $('de-evidence-note').textContent=placeholder?'':message;
    $('plot').hidden=!traces;
    $('plotEmptyState').hidden=Boolean(traces);
    for(const control of document.querySelectorAll('.plot-toolbar button, #dragMode'))control.disabled=!traces;
    if(!traces){
      Plotly.purge('plot');state.figure=null;state.plotEventsBound=false;state.deEvidenceFigure=null;
      state.tracePointRows=[];state.rowPointMap=new Map();
      return;
    }
    const byId=new Map();
    if(traces.some(trace=>trace.__deEvidenceIds))for(const [index,row] of state.rows.entries()){
      if(row.gene_id==null)continue;
      const id=String(row.gene_id);
      if(!byId.has(id))byId.set(id,[]);
      byId.get(id).push(index);
    }
    const data=traces.map(({__deEvidenceIds:ids,...trace})=>{
      const link=id=>pointLink(byId.get(String(id))||[]);
      if(!ids)return trace;
      const links=trace.type==='heatmap'?ids.map(id=>trace.x.map(()=>link(id))):ids.map(link);
      return linkedTrace(trace,links);
    });
    collectPlotLinks(data);
    state.deEvidenceRevision=(state.deEvidenceRevision||0)+1;
    state.deEvidenceFigure={key,data,layout,revision:'de-evidence-'+state.deEvidenceRevision};
    renderDEEvidenceFigure();
  }

  function deEvidenceCode(mode){
    const figure=state.figure;
    if(!figure)return 'Choose a DE view with available plot data.';
    const snapshot=JSON.stringify(figure,null,2);
    if(mode==='python')return `import plotly.io as pio\n\nfigure = pio.from_json(${JSON.stringify(snapshot)})\nfigure.show()\n`;
    return `const figure = ${snapshot};\nPlotly.newPlot('plot', figure.data, figure.layout, {responsive: true});\n`;
  }

  function clearGenericPlot(message){
    try{Plotly.purge('plot');}catch(_err){}
    state.figure=null;state.plotEventsBound=false;state.tracePointRows=[];state.rowPointMap=new Map();
    $('plotMessage').textContent=message;
  }
  function renderPlot() {
    syncPlotLabelDefaults();
    if(functionalExploreActive()){void renderFunctionalExploration();return;}
    if(specializedActive()||state.suppressPlotRender)return;
    if(deEvidenceKey()==='effect'){$('de-evidence').dispatchEvent(new Event('refresh'));return;}
    if(deEvidenceKey()){renderDEEvidenceFigure();return;}
    removeDistributionStatisticOverlay();if (!state.rows.length){clearGenericPlot(`No rows are available in ${state.table?.sheet_name||state.table?.label||'the selected result table'}. Choose another available analysis or result source.`);return;}
    if(hasSpecializedWorkspace()&&$('analysisSelect')&&!$('analysisSelect').value){try{Plotly.purge('plot');}catch(_err){}state.figure=null;state.plotEventsBound=false;$('plotMessage').textContent='Choose a plot or analysis in section 1.';return;}
    const type=$('plotType').value,restoreSelectionRow=Number.isInteger(state.activeRow)&&state.selectedRows.has(state.activeRow)?state.activeRow:null; state.plotSelectionInfo=null; state.studioSelectionInfoPosition=null; state.categoryPlotNotice=''; applyGenericTypographyCss(); updateRelevantControls(); let data=[];
    try {
      if(type==='Scatter') data=tracesScatter('markers');
      else if(type==='Line') data=tracesScatter('lines+markers');
      else if(type==='Bar') data=tracesBar();
      else if(type==='Violin + box') data=tracesDistribution(type);
      else if(type==='Histogram') data=traceHistogram();
      else if(type==='Heatmap') data=traceHeatmap();
      else if(type==='Volcano') data=traceVolcano();
      else if(type==='MA plot') data=tracesScatter('markers');
      else if(type==='Circos') data=traceCircos();
      else if(type==='Genome region') data=traceGenomeRegion();
      else if(type==='Dot plot') data=traceDot();
      else if(type==='Network') data=traceNetwork();
    } catch (err) { clearGenericPlot('Could not construct the plot: '+err.message); return; }
    if(type==='Genome region'&&!data.length){
      const prompt=Number.isInteger(state.genomeRegionAnchor)?'Choose a contig and a gene with usable genomic coordinates.':'Click a gene in the linked spreadsheet to display its genomic neighborhood.';
      renderDEEvidenceFigure({data:[],layout:{xaxis:{title:{text:'Genomic position'}},yaxis:{title:{text:foldScaleLabel()}},annotations:[{xref:'paper',yref:'paper',x:.5,y:.5,text:prompt,showarrow:false}]},revision:'genome-prompt'});
      return;
    }
    if(enhancedHistogramSupported())renderHistogramStatistics(type==='Histogram'?data.__histogramStatistics||[]:[]);
    if(type==='Network'&&!data.length){clearGenericPlot(`No usable network edges are available in ${state.table?.sheet_name||state.table?.label||'the selected result table'}. A network requires populated source and target identifiers.`);return;}
    if(!data.length){
      const tableName=String(state.table?.sheet_name||state.table?.label||'the selected result sheet'),missing=['x','y'].filter(role=>!state.roles[role]).map(role=>role.toUpperCase()).join(' and '),detail=missing?`no usable ${missing} variable was found`:'the assigned X/Y variables contain no plottable numeric values';
      const emptyContigs=moduleName==='de'&&genomeSeqColumn()&&(['Histogram','Violin + box'].includes(type))&&!selectedGenomeContigs(type==='Histogram'?'Histogram':'Violin').size;
      $('plotMessage').textContent=emptyContigs?`Select at least one contig / replicon for ${type}.`:`Cannot render ${type} from ${tableName}: ${detail}. Choose a result sheet containing numeric enrichment statistics such as RichFactor, FoldEnrichment, zScore, Count, adjusted p-value, or p-value.`;Plotly.purge('plot');state.figure=null;state.plotEventsBound=false;return;
    }
    data.forEach(trace=>{if(typeof trace?.hovertemplate==='string')trace.hovertemplate=boldPopupFields(trace.hovertemplate);});
    const dark=$('theme').value==='dark', simple=$('theme').value==='simple',plotBackground=colorToHex($('plotBackgroundColor')?.value,dark?'#202522':'#ffffff');
    const showGrid=$('showGrid').checked,mainPanel=document.querySelector('.main-panel');
    if(mainPanel){mainPanel.classList.toggle('plot-large',['Circos','Volcano','Genome region'].includes(type));mainPanel.classList.toggle('plot-circos',type==='Circos');mainPanel.classList.toggle('plot-volcano',type==='Volcano');mainPanel.classList.toggle('plot-genome',type==='Genome region');}
    const plotNode=$('plot');if(plotNode){plotNode.classList.remove('bra-fit-category-labels','bra-fit-heatmap-labels');plotNode.style.aspectRatio='auto';plotNode.style.width='100%';plotNode.style.height='100%';const existingContainer=plotNode.querySelector('.plot-container');if(existingContainer)existingContainer.style.transform='';}
    const [defaultXTitle,defaultYTitle]=defaultAxisTitles(type),legendTraceCount=data.filter(trace=>trace&&trace.showlegend!==false&&trace.name&&!/ baseline$/i.test(String(trace.name))).length;
    const showAxisTitles=type==='Network'&&['enrichment','network','combined'].includes(moduleName)?false:(!$('showAxisTitles')||$('showAxisTitles').checked),functionalLegendAllowed=!(['enrichment','network','combined'].includes(moduleName)&&['Bar','Scatter'].includes(type));
    const titleTop=$('plotTitle').value?64:24,needBottomLegend=functionalLegendAllowed&&$('showLegend').checked&&legendTraceCount>1;
    const layout={title:{text:$('plotTitle').value||''},xaxis:{title:{text:$('xTitle').value||defaultXTitle||'',standoff:6},showgrid:showGrid,automargin:true},yaxis:{title:{text:$('yTitle').value||defaultYTitle||''},showgrid:showGrid,automargin:true},showlegend:functionalLegendAllowed&&$('showLegend').checked&&legendTraceCount>1,hovermode:'closest',hoverdistance:35,hoverlabel:{bgcolor:'#ffffff',bordercolor:'#789083',font:{family:graphFont().family,color:'#173426',size:Math.max(12,Number(graphFont().size)||12)},align:'left',namelength:-1},dragmode:$('dragMode').value,barmode:'group',uirevision:type==='Genome region'?('genome-region-'+String(state.activeRow??'default')):('studio-'+type),autosize:true,margin:{l:60,r:28,t:titleTop,b:needBottomLegend?104:76},paper_bgcolor:plotBackground,plot_bgcolor:plotBackground,font:graphFont(),legend:{orientation:'h',y:-0.14}};
    if(type==='Volcano'){layout.xaxis.title.text=$('xTitle').value||foldScaleLabel();layout.yaxis.title.text=$('yTitle').value||defaultYTitle||('−log₁₀('+prettyAxisName(state.roles.y)+')');layout.annotations=volcanoDecorations.annotations;if(volcanoDecorations.xaxis?.range)layout.xaxis.range=volcanoDecorations.xaxis.range;if(volcanoDecorations.yaxis?.range)layout.yaxis.range=volcanoDecorations.yaxis.range;layout.showlegend=false;layout.margin={l:42,r:volcanoRightMargin(),t:($('volcanoCounts').checked?($('volcanoConnectors').checked?34:58):titleTop),b:76};}
    if(type==='MA plot'&&state.roles.x){layout.xaxis.type='log';layout.xaxis.title.text=$('xTitle').value||'Mean normalized expression';layout.yaxis.title.text=$('yTitle').value||foldScaleLabel();}
    if(type==='Network'){layout.xaxis={visible:false,showticklabels:false,showgrid:false,zeroline:false,title:{text:''}};layout.yaxis={visible:false,showticklabels:false,showgrid:false,zeroline:false,title:{text:''},scaleanchor:'x',scaleratio:1};layout.showlegend=false;layout.margin={l:20,r:20,t:titleTop,b:20};}
    if(type==='Histogram'&&genomeSeqColumn()&&selectedGenomeContigs('Histogram').size>1){layout.barmode='overlay';}
    if(type==='Histogram'){
      layout.xaxis.tickformat='.4~g';layout.xaxis.exponentformat='power';layout.xaxis.showexponent='all';layout.xaxis.automargin=true;
      if(enhancedHistogramSupported()){
        const dataTop=$('showHistogramStatisticsOnPlot')?.checked?HISTOGRAM_DATA_DOMAIN_TOP:1;
        Object.assign(layout.yaxis,{domain:[0,dataTop],rangemode:'tozero',showline:true,linecolor:'#000000',linewidth:1});
        layout.annotations=histogramStatisticAnnotations(data.__histogramStatistics||[],...(data.__histogramRange||[undefined,undefined]),data);
        layout.shapes=(layout.shapes||[]).filter(shape=>shape.name!=='BRA_HISTOGRAM_Y_AXIS_SPINE');
        layout.shapes.push({name:'BRA_HISTOGRAM_Y_AXIS_SPINE',type:'line',xref:'paper',yref:'paper',x0:0,x1:0,y0:0,y1:dataTop,line:{color:'#000000',width:1.3},layer:'above'});
      }
      if(data.some(trace=>['histogram_statistic','histogram_sd_band'].includes(trace.meta?.bra_role)))layout.yaxis2={overlaying:'y',anchor:'x',domain:layout.yaxis.domain||[0,1],range:[0,1],visible:false,fixedrange:true,showgrid:false,zeroline:false};
    }
    if(type==='Violin + box'){layout.violinmode='overlay';layout.boxmode='overlay';layout.hovermode='closest';if($('showBoxStatistics')?.checked){layout.margin.r=Math.max(Number(layout.margin.r)||0,moduleName==='de'?150:186);}}
    if(type==='Heatmap'){
      const heat=data.find(trace=>trace&&trace.type==='heatmap'),xValues=Array.isArray(heat?.x)?heat.x:[],yValues=Array.isArray(heat?.y)?heat.y:[];
      layout.margin.r=Math.max(Number(layout.margin.r)||0,175);
      if(xValues.length>12){layout.xaxis.tickmode='array';layout.xaxis.tickvals=xValues;layout.xaxis.ticktext=xValues.map((_value,index)=>String(index+1));layout.xaxis.tickangle=0;layout.xaxis.title.text='';layout.margin.b=Math.max(layout.margin.b,76);}
      if(yValues.length>12){layout.yaxis.tickmode='array';layout.yaxis.tickvals=yValues;layout.yaxis.ticktext=yValues.map((_value,index)=>String(index+1));layout.yaxis.title.text='';layout.margin.l=Math.max(layout.margin.l,92);}
    }
    if(type==='Heatmap'&&['enrichment','combined'].includes(moduleName)){const heat=data.find(trace=>trace.type==='heatmap');if(heat){layout.yaxis={...layout.yaxis,tickmode:'array',tickvals:heat.y,ticktext:heat.y.map(value=>wrapPlotHtml(value,36,1000)),autorange:'reversed',title:{text:''}};layout.xaxis={...layout.xaxis,tickmode:'array',tickvals:heat.x,ticktext:heat.x.map(value=>{const groups=String(state.comparisonLabel||'').split(/\s+(?:versus|vs)\s+/i),direction=String(value),caption=direction==='higher'?'Upregulated genes':direction==='lower'?'Downregulated genes':direction==='pooled'?'Both directions':direction,comparison=groups.length===2&&direction!=='pooled'?`<br>${esc(groups[0])} ${direction==='higher'?'&gt;':'&lt;'} ${esc(groups[1])}`:'';return wrapPlotHtml(caption,20,1000)+comparison;}),title:{text:''}};layout.margin.l=270;}}
    if(type==='Circos'){const bounds=Array.isArray(data.__circosBounds)?data.__circosBounds:[-1.6,1.6,-1.6,1.6],angular=data.__circosAngularView;layout.xaxis={visible:false,range:[bounds[0],bounds[1]],showgrid:false,zeroline:false,fixedrange:false};layout.yaxis={visible:false,range:[bounds[2],bounds[3]],showgrid:false,zeroline:false,fixedrange:false,scaleanchor:'x',scaleratio:1};layout.dragmode=$('dragMode').value;layout.hovermode='closest';layout.hoverdistance=24;layout.uirevision='circos-'+(angular?`${Number(angular.start).toFixed(3)}-${Number(angular.span).toFixed(3)}`:'full');layout.showlegend=$('showLegend').checked&&legendTraceCount>1;layout.legend={orientation:'h',x:0,y:-.08,xanchor:'left',yanchor:'top'};layout.margin={l:28,r:28,t:$('plotTitle').value?58:28,b:layout.showlegend?72:28};
      const tracks=data.__circosTracks||[];
      if(tracks.length>1&&$('showLegend').checked){
        const columns=2,rows=Math.ceil(tracks.length/columns),keyOffset=layout.showlegend?44:14;
        layout.legend.y=-.01;layout.margin.b=keyOffset+38+rows*18;
        layout.annotations=(layout.annotations||[]).concat(Array.from({length:columns},(_,column)=>({xref:'paper',yref:'paper',x:column/columns,y:0,yshift:-keyOffset-(column?18:0),xanchor:'left',yanchor:'top',align:'left',showarrow:false,text:(column?'':'<b>Rings · inner → outer</b><br>')+tracks.slice(column*rows,(column+1)*rows).map(track=>'<b>'+track.index+'.</b> '+esc(comparisonCaption(track.label))).join('<br>'),font:{size:12,color:graphFont().color}})));
      }
      layout.meta={...(layout.meta||{}),circos_tracks:tracks};
    }
      if(type==='Genome region'){const meta=data.__genomeRegion;if(meta){const multi=Boolean(meta.multiContig),blocks=meta.contigBlocks||[];layout.dragmode=$('dragMode').value;layout.xaxis={title:{text:$('xTitle').value||(multi?'Selected contig windows · hover for native genomic position':'Genomic position'),standoff:2},range:meta.xRange,minallowed:meta.fullRange[0],maxallowed:meta.fullRange[1],showgrid:showGrid,automargin:true,zeroline:false,ticks:'outside',side:'top'};if(multi){layout.xaxis.tickmode='array';layout.xaxis.tickvals=blocks.map(b=>b.center);layout.xaxis.ticktext=blocks.map(b=>b.seq);layout.xaxis.tickangle=0;layout.shapes=(layout.shapes||[]).concat(blocks.slice(0,-1).map((b,i)=>({type:'line',xref:'x',yref:'paper',x0:(b.end+blocks[i+1].start)/2,x1:(b.end+blocks[i+1].start)/2,y0:0,y1:1,line:{color:'#c8d2cb',width:1,dash:'dot'}})));}else layout.xaxis.tickformat='~s';layout.yaxis={title:{text:$('yTitle').value||foldScaleLabel(),standoff:5},domain:[.158,1],range:meta.barYRange,showgrid:showGrid,automargin:true,zeroline:true,zerolinewidth:1.2,zerolinecolor:'#87958b'};layout.yaxis2={title:{text:''},domain:[.050,.142],range:[-1.12,1.12],tickmode:'array',tickvals:meta.strandTickVals||[-.52,.52],ticktext:meta.strandTickText||['− strand','+ strand'],showgrid:false,automargin:false,zeroline:true,zerolinewidth:1,zerolinecolor:'#d9e1dc',anchor:'x',ticklabelstandoff:6};layout.barmode='overlay';layout.showlegend=false;if($('genomeRegionGuideLines')&&$('genomeRegionGuideLines').checked){layout.shapes=(layout.shapes||[]);meta.guideShapeIndex=layout.shapes.length;layout.shapes.push({type:'path',xref:'x',yref:'paper',path:genomeGuidePath(meta,meta.xRange),line:{color:'rgba(83,102,91,0.25)',width:1,dash:'dot'},layer:'below'});}else meta.guideShapeIndex=null;layout.hovermode='closest';const statusLegend=[['Upregulated',upDataColor()],['Downregulated',downDataColor()],['Not significant',nsDataColor()]],legendXs=[.12,.44,.76],arrowW=.085,arrowH=.012,head=arrowW*.25,legendY=.017;layout.shapes=(layout.shapes||[]);layout.annotations=(layout.annotations||[]);statusLegend.forEach((item,i)=>{const x0=legendXs[i]-arrowW/2,x1=legendXs[i]+arrowW/2,neck=x1-head,y0=legendY-arrowH,y1=legendY+arrowH;layout.shapes.push({type:'path',xref:'paper',yref:'paper',path:`M ${x0},${y0} L ${neck},${y0} L ${neck},${legendY-arrowH*1.75} L ${x1},${legendY} L ${neck},${legendY+arrowH*1.75} L ${neck},${y1} L ${x0},${y1} Z`,fillcolor:item[1],line:{color:'#344239',width:.8},layer:'above'});layout.annotations.push({xref:'paper',yref:'paper',x:legendXs[i],y:.001,text:item[0],showarrow:false,xanchor:'center',yanchor:'top',font:{size:11,color:graphFont().color}});});layout.title={text:$('plotTitle').value||'',x:.5,xanchor:'center',y:.992,yanchor:'top',pad:{b:0}};layout.margin={l:showAxisTitles?108:76,r:28,t:$('plotTitle').value?86:52,b:18};}}
    if(type==='Genome region'&&data.__genomeRegion){
      const meta=data.__genomeRegion,trackDomain=Array.isArray(layout.yaxis2?.domain)?layout.yaxis2.domain:[.050,.142],trackRange=Array.isArray(layout.yaxis2?.range)?layout.yaxis2.range:[-1.12,1.12],tickValues=Array.isArray(meta.strandTickVals)?meta.strandTickVals:[],tickLabels=Array.isArray(meta.strandTickText)?meta.strandTickText:[];
      // Put all vertical-track descriptors in the far-left gutter and reclaim
      // the former title/tick reserve for genomic data.  Paper-coordinate
      // annotations remain visible while panning and cannot be buried by genes.
      layout.yaxis.title={text:''};layout.yaxis2.title={text:''};layout.yaxis2.showticklabels=false;layout.annotations=layout.annotations||[];
      if(showAxisTitles)layout.annotations.push({name:'BRA_GENOME_FOLD_AXIS',xref:'paper',yref:'paper',x:-.074,y:(Number(layout.yaxis.domain?.[0]||.158)+Number(layout.yaxis.domain?.[1]||1))/2,text:$('yTitle').value||foldScaleLabel(),textangle:-90,showarrow:false,xanchor:'center',yanchor:'middle',font:{size:12,color:graphFont().color}});
      tickValues.forEach((value,index)=>{const numericValue=Number(value),fraction=(numericValue-trackRange[0])/Math.max(Number.EPSILON,trackRange[1]-trackRange[0]),paperY=trackDomain[0]+Math.max(0,Math.min(1,fraction))*(trackDomain[1]-trackDomain[0]);layout.annotations.push({name:'BRA_GENOME_STRAND_AXIS',xref:'paper',yref:'paper',x:-.014,y:paperY,text:String(tickLabels[index]??value),showarrow:false,xanchor:'right',yanchor:'middle',font:{size:11,color:graphFont().color}});});
      layout.margin.l=showAxisTitles?94:66;
    }
    if(!showAxisTitles){if(layout.xaxis&&layout.xaxis.title)layout.xaxis.title.text='';if(layout.yaxis&&layout.yaxis.title)layout.yaxis.title.text='';if(layout.yaxis2&&layout.yaxis2.title)layout.yaxis2.title.text='';}
    if(type!=='Network'&&type!=='Circos'){const styleMajorAxis=axis=>{if(!axis||axis.visible===false)return;axis.showline=true;axis.linecolor='#000000';axis.linewidth=1.15;axis.ticks='outside';axis.tickcolor='#000000';axis.tickwidth=1.15;axis.ticklen=6;axis.mirror=false;};styleMajorAxis(layout.xaxis);styleMajorAxis(layout.yaxis);if(type==='Genome region')styleMajorAxis(layout.yaxis2);}
    function wrapCategoryTick(value,width=32,maxLines=3){
      const text=String(value??'').trim();if(text.length<=width)return text;
      const words=text.split(/\s+/),lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(next.length<=width||!line)line=next;else{lines.push(line);line=word;if(lines.length>=maxLines-1)break;}}if(line&&lines.length<maxLines)lines.push(line);const used=lines.join(' ');if(used.length<text.length&&lines.length)lines[lines.length-1]=lines[lines.length-1].replace(/[.…]*$/,'')+'…';return lines.join('<br>');
    }
    if(['enrichment','combined'].includes(moduleName)&&type!=='Heatmap'){
      const visibleCategoryRows=enrichmentPlotRows(type,false);
      for(const axisName of ['xaxis','yaxis']){const axis=layout[axisName];if(!axis||axis.type==='log')continue;const horizontalBar=type==='Bar'&&$('barOrientation').value==='h',role=horizontalBar?(axisName==='xaxis'?state.roles.y:state.roles.x):(axisName==='xaxis'?state.roles.x:state.roles.y);if(!role||columnKind(role)!=='categorical')continue;const values=unique(visibleCategoryRows.map(r=>r[role])).slice(0,24),controlledSpace=axisName==='yaxis'?(Number($('yAxisSpace')?.value)||0):(Number($('xAxisSpace')?.value)||0),wrapWidth=controlledSpace>0?Math.max(14,Math.min(76,Math.round(controlledSpace/7.5))):38,maxLines=1000;if(values.length){axis.tickmode='array';axis.tickvals=values;axis.ticktext=values.map(v=>wrapPlotHtml(v,wrapWidth,maxLines));axis.automargin=true;if(axisName==='yaxis'&&['Bar','Dot plot'].includes(type)){layout.meta={...(layout.meta||{}),bra_category_labels:[...axis.ticktext]};}}}
    }
    for(const [name,axis] of Object.entries(layout))if(/^[xy]axis\d*$/.test(name)&&axis?.type==='log')Object.assign(axis,{dtick:1,exponentformat:'power',showexponent:'all',minexponent:0});
    applyFunctionalCategoricalXAxisLayout(layout,data,type);
    if(type==='Heatmap'&&['enrichment','network','combined'].includes(moduleName)){if(layout.xaxis)layout.xaxis.showgrid=false;if(layout.yaxis)layout.yaxis.showgrid=false;}
    if(type!=='Volcano'&&studioHasVisibleColorbar(data,layout)){layout.margin=layout.margin||{};layout.margin.r=Math.max(175,Number(layout.margin.r)||0);}
    layout.margin=layout.margin||{};const requestedLeftSpace=Number($('yAxisSpace')?.value)||0,requestedBottomSpace=Number($('xAxisSpace')?.value)||0;if(requestedLeftSpace>0)layout.margin.l=requestedLeftSpace;if(requestedBottomSpace>0)layout.margin.b=requestedBottomSpace;const requestedRightSpace=Number($('rightAxisSpace')?.value)||0,requestedTopSpace=Number($('topAxisSpace')?.value)||0;if(requestedRightSpace>0)layout.margin.r=requestedRightSpace;if(requestedTopSpace>0)layout.margin.t=requestedTopSpace;if(requestedLeftSpace>0&&layout.yaxis)layout.yaxis.automargin=false;if(requestedBottomSpace>0&&layout.xaxis)layout.xaxis.automargin=false;
    if(type==='Heatmap')prepareStudioHeatmapLayout(layout,data);if(layout.meta?.bra_vertical_bar_labels)Object.assign(layout,fitStudioVerticalBar(layout,$('plot').clientWidth,$('plot').clientHeight));
    if(layout.meta?.bra_category_labels){const width=$('plot').clientWidth,height=$('plot').clientHeight,fit=fitStudioCategoryLayout(layout,width,height);layout.yaxis={...layout.yaxis,...fit.axis};layout.margin.l=fit.left;Object.assign(layout,{width,height,autosize:false});}
    collectPlotLinks(data);
    $('legendLayoutControl').hidden=!layout.showlegend;
    const orientation=$('legendLayout')?.value;if(['h','v'].includes(orientation)){layout.legend={...layout.legend,orientation,x:orientation==='h'?0:1,y:1.03,xanchor:orientation==='h'?'left':'right',yanchor:'bottom'};layout.margin.t=Math.max(80,Number(layout.margin.t)||0);}
    const plotConfig={responsive:true,displaylogo:false,displayModeBar:false,scrollZoom:type==='Circos'||!['Genome region'].includes(type),doubleClick:type==='Genome region'?false:'reset+autosize',plotGlPixelRatio:type==='Circos'?2:(PERFORMANCE_RENDERING?1:2),toImageButtonOptions:{format:'png',scale:2},editable:true,edits:{annotationPosition:type==='Volcano',annotationTail:false,annotationText:false,axisTitleText:false,colorbarPosition:true,colorbarTitleText:false,legendPosition:true,legendText:false,shapePosition:false,titleText:false}};
    Plotly.react('plot',data,layout,plotConfig).then(()=>{const finish=()=>{bindPlotSelectionEvents();if(type==='Histogram')markStudioSelectionInfo();prepareDraggableColorbars($('plot'));safeStudioResize().then(renderDistributionStatisticOverlay);if(type==='Genome region'&&data.__genomeRegion&&Array.isArray(data.__genomeRegion.xRange)){const desired=data.__genomeRegion.xRange.map(Number),actual=$('plot')._fullLayout?.xaxis?.range;if(Array.isArray(actual)&&desired.every(Number.isFinite)&&Math.max(Math.abs(Number(actual[0])-desired[0]),Math.abs(Number(actual[1])-desired[1]))>1e-7){state.genomeRegionApplyingRange=true;Promise.resolve(Plotly.relayout('plot',{'xaxis.range':desired})).finally(()=>{state.genomeRegionApplyingRange=false;});}}restorePendingBakedSelectionView(type);requestAnimationFrame(applyCircosCamera);if(Number.isInteger(restoreSelectionRow)&&['Volcano','Scatter','Dot plot','Line','Heatmap','Network','Genome region'].includes(type))focusPlotRows([restoreSelectionRow],{scroll:false,hover:false});};finish();}).catch(err=>{$('plotMessage').textContent=`Could not render ${type}: ${err?.message||err}`;state.figure=null;state.plotEventsBound=false;});
    titleCasePlotLabels(layout,data);state.figure={data,layout};
    $('plotMessage').textContent=type==='Network'&&['combined','network'].includes(moduleName)?'Co-expression network: all samples; shared across differential-expression contrasts.':state.categoryPlotNotice||''; if($('paperSize')) updateExportEstimate();
  }

  function setDragMode(mode){$('dragMode').value=mode;const type=$('plotType').value;try{Plotly.relayout('plot',{dragmode:mode});}catch(_err){}if(type==='Circos'&&mode==='pan'&&$('circosFreeCamera')?.checked!==false)$('plotMessage').textContent='Circos free camera: drag anywhere to move the circle/partial arc. Use the mouse wheel or +/− to zoom.';else if(type==='Circos')$('plotMessage').textContent=mode==='zoom'?'Drag a box to zoom the Circos plotting region.':mode==='select'?'Drag a box to select genes.':'Draw a lasso to select genes.';}
  function zoomCurrentPlot(factor){
    const graph=$('plot'),type=$('plotType').value;if(!graph||!graph._fullLayout)return;
    const updates={};['xaxis','yaxis'].forEach(axis=>{if(type==='Genome region'&&axis==='yaxis')return;const range=graph._fullLayout[axis]?.range;if(!Array.isArray(range)||range.length!==2)return;const a=numeric(range[0]),b=numeric(range[1]);if(a===null||b===null)return;const c=(a+b)/2,h=Math.max(Number.EPSILON,Math.abs(b-a)*factor/2);updates[axis+'.range']=[c-h,c+h];});if(type==='Genome region'&&Array.isArray(updates['xaxis.range'])){state.genomeRegionLockedSpan=Math.max(Number.EPSILON,Math.abs(updates['xaxis.range'][1]-updates['xaxis.range'][0]));state.genomeRegionViewRange=[...updates['xaxis.range']];}if(Object.keys(updates).length)Plotly.relayout('plot',updates);
  }
  function resetPlotView(){
    if(deEvidenceKey()){
      const figure=state.deEvidenceFigure;
      if(figure){figure.revision='de-evidence-'+(++state.deEvidenceRevision);renderDEEvidenceFigure();}
      return;
    }
    const type=$('plotType').value,graph=$('plot');resetStudioColorbars(graph);if(type==='Circos'){state.circosAngularView=null;resetCircosCamera({apply:false});renderPlot();return;}if(type==='Genome region'){state.genomeRegionViewRange=null;state.genomeRegionRenderedRange=null;state.genomeRegionLockedSpan=null;state.genomeRegionYRange=null;renderPlot();return;}try{Plotly.relayout('plot',{'xaxis.autorange':true,'yaxis.autorange':true});}catch(_err){}}

  const CLIENT_MAX_RASTER_PIXELS=100000000;
  const CLIENT_MAX_RASTER_DIMENSION=12000;
  function safeExportStem(value){return String(value||'Bacterial RNA plot').trim().replace(/[<>:"/\\|?*\x00-\x1F]+/g,'_').replace(/[. ]+$/g,'').slice(0,140)||'Bacterial RNA plot';}
  function downloadBlob(blob,filename){const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=filename;document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);}
  function dataUriBlob(uri,forcedType){const comma=uri.indexOf(',');if(comma<0)throw new Error('Invalid image data returned by Plotly.');const meta=uri.slice(5,comma),payload=uri.slice(comma+1),base64=/;base64/i.test(meta),mime=forcedType||meta.split(';')[0]||'application/octet-stream';let bytes;if(base64){const raw=atob(payload);bytes=new Uint8Array(raw.length);for(let i=0;i<raw.length;i++)bytes[i]=raw.charCodeAt(i);}else{const raw=decodeURIComponent(payload);bytes=new TextEncoder().encode(raw);}return new Blob([bytes],{type:mime});}
  function byteJoin(parts){const total=parts.reduce((sum,part)=>sum+part.length,0),out=new Uint8Array(total);let offset=0;for(const part of parts){out.set(part,offset);offset+=part.length;}return out;}
  function textBytes(value){return new TextEncoder().encode(String(value));}
  async function pdfBlobFromJpegUri(uri,pixelWidth,pixelHeight,pageWidthMm=297,pageHeightMm=210){const jpeg=new Uint8Array(await dataUriBlob(uri,'image/jpeg').arrayBuffer()),pageWidth=Math.max(72,(Number(pageWidthMm)||297)*72/25.4),pageHeight=Math.max(72,(Number(pageHeightMm)||210)*72/25.4),scale=Math.min(pageWidth/pixelWidth,pageHeight/pixelHeight),drawWidth=pixelWidth*scale,drawHeight=pixelHeight*scale,x=(pageWidth-drawWidth)/2,y=(pageHeight-drawHeight)/2,content=`q\n${drawWidth.toFixed(3)} 0 0 ${drawHeight.toFixed(3)} ${x.toFixed(3)} ${y.toFixed(3)} cm\n/Im0 Do\nQ\n`,objects=[textBytes('<< /Type /Catalog /Pages 2 0 R >>'),textBytes('<< /Type /Pages /Kids [3 0 R] /Count 1 >>'),textBytes(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${pageWidth.toFixed(3)} ${pageHeight.toFixed(3)}] /Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>`),byteJoin([textBytes(`<< /Type /XObject /Subtype /Image /Width ${pixelWidth} /Height ${pixelHeight} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${jpeg.length} >>\nstream\n`),jpeg,textBytes('\nendstream')]),textBytes(`<< /Length ${textBytes(content).length} >>\nstream\n${content}endstream`)];const header=textBytes('%PDF-1.4\n'),parts=[header],offsets=[0];let cursor=header.length;objects.forEach((body,index)=>{offsets.push(cursor);const object=byteJoin([textBytes(`${index+1} 0 obj\n`),body,textBytes('\nendobj\n')]);parts.push(object);cursor+=object.length;});const xref=cursor,rows=offsets.slice(1).map(offset=>String(offset).padStart(10,'0')+' 00000 n \n').join(''),tail=textBytes(`xref\n0 ${objects.length+1}\n0000000000 65535 f \n${rows}trailer\n<< /Size ${objects.length+1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);parts.push(tail);return new Blob(parts,{type:'application/pdf'});}
  function plotAspect(){const graph=$('plot'),rect=graph?.getBoundingClientRect();const w=Math.max(320,Number(rect?.width)||Number(graph?._fullLayout?.width)||1200),h=Math.max(260,Number(rect?.height)||Number(graph?._fullLayout?.height)||800);return {w,h,ratio:w/h};}
  function maximumRasterSize(ratio){ratio=Math.max(.05,Math.min(20,Number(ratio)||1));let width=Math.sqrt(CLIENT_MAX_RASTER_PIXELS*ratio),height=width/ratio;const factor=Math.min(1,CLIENT_MAX_RASTER_DIMENSION/Math.max(width,height));width=Math.max(100,Math.floor(width*factor));height=Math.max(100,Math.floor(height*factor));return {width,height};}
  function rasterRenderPlan(widthPx,heightPx){const width=Math.max(100,Math.round(widthPx)),height=Math.max(100,Math.round(heightPx)),ratio=width/height;let baseWidth=Math.min(1800,width),baseHeight=Math.round(baseWidth/ratio);if(baseHeight>1600){baseHeight=Math.min(1600,height);baseWidth=Math.round(baseHeight*ratio);}const scale=Math.max(1,Math.min(width/baseWidth,height/baseHeight));return {baseWidth,baseHeight,scale,width:Math.round(baseWidth*scale),height:Math.round(baseHeight*scale)};}
  function requestedClientPixels(widthMm,heightMm,dpi){const width=Math.round(widthMm/25.4*dpi),height=Math.round(heightMm/25.4*dpi);if(width>CLIENT_MAX_RASTER_DIMENSION||height>CLIENT_MAX_RASTER_DIMENSION||width*height>CLIENT_MAX_RASTER_PIXELS){const max=maximumRasterSize(widthMm/heightMm);throw new Error(`Requested raster size ${width.toLocaleString()} × ${height.toLocaleString()} px exceeds the browser-safe maximum. Use Maximum safe resolution (${max.width.toLocaleString()} × ${max.height.toLocaleString()} px) or export SVG for unlimited enlargement.`);}return {width,height};}
  async function imageFromUri(uri){return await new Promise((resolve,reject)=>{const image=new Image();image.onload=()=>resolve(image);image.onerror=()=>reject(new Error('Could not decode the high-resolution plot image.'));image.src=uri;});}
  async function canvasBlobFromPngUri(uri,format){const image=await imageFromUri(uri),canvas=document.createElement('canvas');canvas.width=image.naturalWidth;canvas.height=image.naturalHeight;const ctx=canvas.getContext('2d',{alpha:format!=='jpeg'});if(!ctx)throw new Error('Browser could not allocate the high-resolution export canvas. Use SVG for unlimited enlargement.');if(format==='jpeg'){ctx.fillStyle='#ffffff';ctx.fillRect(0,0,canvas.width,canvas.height);}ctx.drawImage(image,0,0);const mime=format==='jpeg'?'image/jpeg':'image/webp';return await new Promise((resolve,reject)=>canvas.toBlob(blob=>blob?resolve(blob):reject(new Error(`${format.toUpperCase()} export is not supported by this browser.`)),mime,1.0));}
  function tiffBlobFromImageData(imageData,width,height,dpi){const pixelBytes=width*height*3,entryCount=13,ifdOffset=8,ifdBytes=2+entryCount*12+4;let cursor=ifdOffset+ifdBytes;const bitsOffset=cursor;cursor+=6;if(cursor%2)cursor++;const xResOffset=cursor;cursor+=8;const yResOffset=cursor;cursor+=8;const pixelsOffset=cursor;const buffer=new ArrayBuffer(pixelsOffset+pixelBytes),view=new DataView(buffer);view.setUint8(0,0x49);view.setUint8(1,0x49);view.setUint16(2,42,true);view.setUint32(4,ifdOffset,true);view.setUint16(ifdOffset,entryCount,true);let pos=ifdOffset+2;const entry=(tag,type,count,value)=>{view.setUint16(pos,tag,true);view.setUint16(pos+2,type,true);view.setUint32(pos+4,count,true);if(type===3&&count===1){view.setUint16(pos+8,value,true);view.setUint16(pos+10,0,true);}else view.setUint32(pos+8,value,true);pos+=12;};entry(256,4,1,width);entry(257,4,1,height);entry(258,3,3,bitsOffset);entry(259,3,1,1);entry(262,3,1,2);entry(273,4,1,pixelsOffset);entry(277,3,1,3);entry(278,4,1,height);entry(279,4,1,pixelBytes);entry(282,5,1,xResOffset);entry(283,5,1,yResOffset);entry(284,3,1,1);entry(296,3,1,2);view.setUint32(pos,0,true);view.setUint16(bitsOffset,8,true);view.setUint16(bitsOffset+2,8,true);view.setUint16(bitsOffset+4,8,true);const resolution=Math.max(72,Math.min(2400,Math.round(Number(dpi)||600)));view.setUint32(xResOffset,resolution,true);view.setUint32(xResOffset+4,1,true);view.setUint32(yResOffset,resolution,true);view.setUint32(yResOffset+4,1,true);const source=imageData.data,target=new Uint8Array(buffer,pixelsOffset,pixelBytes);for(let src=0,dst=0;src<source.length;src+=4){target[dst++]=source[src];target[dst++]=source[src+1];target[dst++]=source[src+2];}return new Blob([buffer],{type:'image/tiff'});}
  async function tiffBlobFromPngUri(uri,dpi){const image=await imageFromUri(uri),canvas=document.createElement('canvas');canvas.width=image.naturalWidth;canvas.height=image.naturalHeight;const ctx=canvas.getContext('2d',{alpha:false,willReadFrequently:true});if(!ctx)throw new Error('Browser could not allocate the high-resolution TIFF canvas. Use SVG for unlimited enlargement.');ctx.fillStyle='#ffffff';ctx.fillRect(0,0,canvas.width,canvas.height);ctx.drawImage(image,0,0);const imageData=ctx.getImageData(0,0,canvas.width,canvas.height);return tiffBlobFromImageData(imageData,canvas.width,canvas.height,dpi);}
  async function vectorSafePlotImage(format,width,height){
    const data=Array.isArray(state.figure?.data)?state.figure.data:[],hasWebGL=data.some(trace=>String(trace?.type||'').toLowerCase()==='scattergl');
    if(!hasWebGL)return await Plotly.toImage('plot',{format,width,height,scale:1});
    // WebGL is ideal for interaction but Plotly may rasterize scattergl layers in
    // SVG/PDF.  Publication vector export therefore rerenders the same data once
    // as SVG scatter off-screen without changing the interactive canvas.
    const holder=document.createElement('div');holder.style.cssText=`position:fixed;left:-20000px;top:0;width:${width}px;height:${height}px;background:#fff;`;document.body.appendChild(holder);
    try{const exportData=data.map(trace=>String(trace?.type||'').toLowerCase()==='scattergl'?{...trace,type:'scatter'}:{...trace});const exportLayout={...(state.figure?.layout||{}),width,height,autosize:false};await Plotly.newPlot(holder,exportData,exportLayout,{staticPlot:true,displayModeBar:false,responsive:false});return await Plotly.toImage(holder,{format,width,height,scale:1});}finally{try{Plotly.purge(holder);}catch(_err){}holder.remove();}
  }
  async function clientExportCurrentPlot(format,filename,{widthPx=null,heightPx=null,dpi=600,pageWidthMm=297,pageHeightMm=210}={}){if(!state.figure)throw new Error('Create a plot before exporting.');format=String(format||'png').toLowerCase();if(format==='jpg')format='jpeg';const stem=safeExportStem(filename||`${$('plotType').value} plot`);if(format==='svg'){const aspect=plotAspect(),baseWidth=2400,baseHeight=Math.max(500,Math.round(baseWidth/aspect.ratio)),uri=await vectorSafePlotImage('svg',baseWidth,baseHeight);downloadBlob(dataUriBlob(uri,'image/svg+xml'),stem+'.svg');return `SVG vector export completed. It can be enlarged without pixelation.`;}if(format==='html'){const blob=new Blob(['<!doctype html>\n'+document.documentElement.outerHTML],{type:'text/html;charset=utf-8'});downloadBlob(blob,stem+'.html');return 'Interactive HTML snapshot downloaded.';}const aspect=plotAspect(),max=maximumRasterSize(aspect.ratio),requested=(widthPx&&heightPx)?{width:Math.round(widthPx),height:Math.round(heightPx)}:max;if(requested.width>CLIENT_MAX_RASTER_DIMENSION||requested.height>CLIENT_MAX_RASTER_DIMENSION||requested.width*requested.height>CLIENT_MAX_RASTER_PIXELS)throw new Error('Requested raster export exceeds the browser-safe maximum. Use SVG for unlimited enlargement.');const plan=rasterRenderPlan(requested.width,requested.height);if(format==='pdf'){const jpegUri=await Plotly.toImage('plot',{format:'jpeg',width:plan.baseWidth,height:plan.baseHeight,scale:plan.scale}),blob=await pdfBlobFromJpegUri(jpegUri,plan.width,plan.height,pageWidthMm,pageHeightMm);downloadBlob(blob,stem+'.pdf');return `PDF export completed on a ${Number(pageWidthMm).toFixed(1)} × ${Number(pageHeightMm).toFixed(1)} mm page.`;}const pngUri=await Plotly.toImage('plot',{format:'png',width:plan.baseWidth,height:plan.baseHeight,scale:plan.scale});let blob,ext=format;if(format==='png')blob=dataUriBlob(pngUri,'image/png');else if(format==='jpeg'||format==='webp')blob=await canvasBlobFromPngUri(pngUri,format);else if(format==='tiff'){blob=await tiffBlobFromPngUri(pngUri,dpi);ext='tif';}else throw new Error('Unsupported export format.');downloadBlob(blob,stem+'.'+(format==='jpeg'?'jpg':ext));return `${format.toUpperCase()} export completed at approximately ${plan.width.toLocaleString()} × ${plan.height.toLocaleString()} pixels${format==='tiff'?` with ${Math.round(dpi)} DPI metadata`:''}.`;}
  function downloadCurrentPlot(){const panel=$('publicationExportPanel');if(!panel)return;if(panel.classList.contains('export-modal-open')){closePublicationExport();return;}panel.classList.remove('export-hidden');panel.classList.add('export-modal-open');panel.setAttribute('role','dialog');const name=$('exportName');if(name&&!name.dataset.userEdited)name.value=deEvidenceKey()?$('analysisSelect').selectedOptions[0].textContent:specializedActive()?'Bacterial RNA specialized analyses':`Bacterial RNA ${$('plotType').value}`;}
  function closePublicationExport(){const panel=$('publicationExportPanel');if(!panel)return;panel.classList.add('export-hidden');panel.classList.remove('export-modal-open');}
  document.addEventListener('keydown',e=>{if(e.key==='Escape')closePublicationExport();});

  function renderVariables(filter='') {
    const q=filter.trim().toLowerCase();
    $('variableList').innerHTML=state.columns.filter(c=>!q||c.name.toLowerCase().includes(q)).map(c=>`<div class="variable" draggable="true" data-name="${esc(c.name)}"><span>${esc(c.name)}</span><small>${esc(c.kind)}</small></div>`).join('');
    document.querySelectorAll('.variable').forEach(el=>{
      el.addEventListener('dragstart',e=>{e.dataTransfer.setData('text/plain',el.dataset.name);});
      el.addEventListener('click',()=>{document.querySelectorAll('.variable').forEach(x=>x.classList.remove('selected'));el.classList.add('selected');state.selectedVariable=el.dataset.name;});
    });
  }
  function renderModuleRenameControls(){
    const panel=$('moduleRenameControls'),list=$('moduleRenameList');if(!panel||!list)return;
    if(!['network','combined'].includes(moduleName)){panel.hidden=true;list.replaceChildren();return;}
    const isCoexpressionModuleTable=table=>/(?:module assignments?|module trait associations?|module expression (?:z scores?|trends?)|network nodes?)/i.test(String(table?.sheet_name||table?.label||table?.filename||''));
    const filename=specializedFilename(),genericAllowed=!specializedActive()&&['Network','Line'].includes($('plotType')?.value||'')&&isCoexpressionModuleTable(state.table),specializedAllowed=specializedActive()&&/^(?:gene_network|module_trait|module_expression_(?:heatmap|trends))_interactive\.html$/i.test(filename);
    if(!genericAllowed&&!specializedAllowed){panel.hidden=true;list.replaceChildren();return;}
    const values=[];const addRows=(table)=>{if(!isCoexpressionModuleTable(table))return;const moduleColumns=(table?.columns||[]).map(column=>typeof column==='string'?column:column?.name).filter(isModuleColumnName);for(const row of (table?.rows||[])){for(const column of moduleColumns){const value=row?.[column];if(value!==null&&value!==undefined&&String(value).trim()&&!values.some(existing=>String(existing)===String(value)))values.push(value);if(values.length>=60)return;}}};
    addRows({...state.table,rows:state.rows,columns:state.columns});const store=window.__OFFLINE_STUDIO_DATA__;if(store?.tables){for(const table of Object.values(store.tables)){addRows(table);if(values.length>=60)break;}}
    panel.hidden=!values.length;
    list.innerHTML=values.map(value=>{const raw=String(value),name=state.moduleNames.get(raw)||raw;return `<label class="module-rename-row"><span title="${esc(raw)}">${esc(raw)}</span><input type="text" data-module-original="${esc(raw)}" value="${esc(name)}" aria-label="Display name for ${esc(raw)}"></label>`;}).join('');
    list.querySelectorAll('input[data-module-original]').forEach(input=>input.addEventListener('input',()=>{const raw=input.dataset.moduleOriginal||'',name=input.value.trim();if(name&&name!==raw)state.moduleNames.set(raw,name);else state.moduleNames.delete(raw);if(specializedActive())sendSpecializedAppearance();else renderPlot();renderLinkedSpreadsheet();}));
  }
  async function loadTable({isCurrent=()=>true}={}) {
    const key=$('tableSelect').value, limit=$('rowLimit').value; $('dataSummary').textContent='Loading data…';
    const epoch=(state.tableLoadEpoch||0)+1;state.tableLoadEpoch=epoch;
    const current=()=>epoch===state.tableLoadEpoch&&key===$('tableSelect').value&&isCurrent();
    let data=null;
    const offlineStore=window.__OFFLINE_STUDIO_DATA__;
    if(offlineStore&&!offlineStore.__liveComparisonCache&&offlineStore.tables&&offlineStore.tables[key]){
      const source=offlineStore.tables[key], requested=Math.max(1,Number(limit||10000));
      const rows=source.rows.slice(0,requested);
      data={...source,rows,truncated:Boolean(source.truncated||rows.length<source.rows.length)};
    } else {
      const res=await fetch(`/api/table?key=${encodeURIComponent(key)}&limit=${encodeURIComponent(limit)}`);if(!current())return false;data=await res.json();if(!current())return false;
      if(!res.ok)throw new Error(data.error||'Could not load table');
    }
    if(!current())return false;
    state.loadedTableKey=key;
    const sourceColumns=data.columns.map(c=>c.name),initialColumnOrder=sourceColumns;
    state.table=data;state.rows=data.rows;state.columns=data.columns;state.memberSelection=null;state.memberReturnTerm='';state.rowSubset=null;state.cellularBaseSubset=null;state.sheetColumnOrder=initialColumnOrder;state.rowIndex=new WeakMap();state.rows.forEach((row,index)=>state.rowIndex.set(row,index));state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;state.sheetSort=null;state.sheetSortDirection=1;state.contigSelections={Violin:new Set(),Histogram:new Set(),Circos:new Set(),'Genome region':new Set()};state.contigSelectionInitialized={Violin:false,Histogram:false,Circos:false,'Genome region':false};state.histogramContigColors=new Map();state.genomeRegionViewRange=null;state.genomeRegionRenderedRange=null;state.genomeRegionViewKey='';state.genomeRegionLockedSpan=null;state.genomeRegionYRange=null;state.circosAngularView=null;resetCircosCamera({apply:false});$('sheetSearch').value='';
    if(specializedFilename()==='go_cellular_component_interactive.html')establishCellularBaseSubset();
    renderVariables();renderModuleRenameControls();clearRoles({render:false});autoAssign();updateContigSelectors();$('dataSummary').textContent=`${data.rows.length.toLocaleString()} rows loaded${data.truncated?' (limited for browser performance)':''}.`;$('sheetSource').textContent='';renderLinkedSpreadsheet();renderDataSample();if(specializedActive())postDEAnnotationsToSpecialized();
    return true;
  }
  function renderDataSample(){const rows=state.rows.slice(0,100),cols=state.columns.map(c=>c.name);$('dataTable').innerHTML=`<thead><tr>${cols.map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${cols.map(c=>`<td>${esc(r[c])}</td>`).join('')}</tr>`).join('')}</tbody>`;}

  function paperDimensions(){let size=$('paperSize').value, dims=size==='Custom'?[Number($('widthMm').value),Number($('heightMm').value)]:paper[size];if($('paperOrientation').value==='landscape'&&dims[0]<dims[1])dims=[dims[1],dims[0]];if($('paperOrientation').value==='portrait'&&dims[0]>dims[1])dims=[dims[1],dims[0]];return dims;}
  function chosenDpi(){const mode=$('dpiMode').value;if(mode==='custom')return Number($('customDpi').value);if(mode==='maximum')return null;return Number(mode);}
  function maxSafeDpi(wmm,hmm){const win=wmm/25.4,hin=hmm/25.4;return Math.max(72,Math.min(2400,Math.floor(MAXDIM()/Math.max(win,hin)),Math.floor(Math.sqrt(160000000/(win*hin)))));}
  function MAXDIM(){return 32000;}
  function updatePaperInputs(){const custom=$('paperSize').value==='Custom';$('widthMm').disabled=!custom;$('heightMm').disabled=!custom;if(!custom){let d=paper[$('paperSize').value];$('widthMm').value=d[0];$('heightMm').value=d[1];}updateExportEstimate();}
  function updateExportEstimate(){const format=$('exportFormat')?.value||'tiff';if(format==='svg'){$('pixelEstimate').textContent='Vector · resolution-independent · unlimited enlargement';return;}if(format==='html'){$('pixelEstimate').textContent='Interactive HTML · resolution-independent';return;}const [w,h]=paperDimensions();let dpi=chosenDpi()||maxSafeDpi(w,h),pxw=Math.round(w/25.4*dpi),pxh=Math.round(h/25.4*dpi);if(window.__OFFLINE_STUDIO_DATA__&&$('dpiMode').value==='maximum'){const max=maximumRasterSize(w/h);pxw=max.width;pxh=max.height;dpi=Math.floor(Math.min(pxw/(w/25.4),pxh/(h/25.4)));}$('pixelEstimate').textContent=format==='pdf'?`${w.toFixed(1)} × ${h.toFixed(1)} mm PDF · embedded ${pxw.toLocaleString()} × ${pxh.toLocaleString()} px plot`:`${w.toFixed(1)} × ${h.toFixed(1)} mm · ${dpi} DPI equivalent · ${pxw.toLocaleString()} × ${pxh.toLocaleString()} px`;}

  async function exportPlot(){const btn=$('exportButton'),format=$('exportFormat').value;if(specializedActive()){if(format==='html'){$('exportStatus').textContent='Interactive HTML is the report currently open; choose PDF, SVG, TIFF, PNG, JPEG, or WebP for an exported plot.';return;}btn.disabled=true;try{const [w,h]=paperDimensions();sendSpecializedCommand('export',{format,pageWidthMm:w,pageHeightMm:h,dpi:chosenDpi()||maxSafeDpi(w,h)});$('exportStatus').textContent=`Started ${format.toUpperCase()} export for ${currentSpecializedFrames().length} selected analysis plot${currentSpecializedFrames().length===1?'':'s'}.`;}finally{btn.disabled=false;}return;}if(!state.figure){$('exportStatus').textContent='Create a plot before exporting.';return;}btn.disabled=true;try{const [w,h]=paperDimensions(),offline=Boolean(window.__OFFLINE_STUDIO_DATA__),requestedDpi=chosenDpi(),dpi=requestedDpi||maxSafeDpi(w,h);if(offline){$('exportStatus').textContent=format==='svg'?'Preparing vector SVG…':format==='pdf'?'Rendering PDF…':'Rendering maximum-quality image…';let widthPx=null,heightPx=null;if(!['svg','html'].includes(format)){if($('dpiMode').value==='maximum'){const max=maximumRasterSize(w/h);widthPx=max.width;heightPx=max.height;}else{const requested=requestedClientPixels(w,h,dpi);widthPx=requested.width;heightPx=requested.height;}}const summary=await clientExportCurrentPlot(format,$('exportName').value,{widthPx,heightPx,dpi,pageWidthMm:w,pageHeightMm:h});$('exportStatus').textContent=summary;return;}$('exportStatus').textContent='Preparing vector snapshot…';const ratio=w/h,svgWidth=2400,svgHeight=Math.max(500,Math.round(svgWidth/ratio)),uri=await vectorSafePlotImage('svg',svgWidth,svgHeight);const comma=uri.indexOf(','),svg=/;base64/i.test(uri.slice(0,comma))?atob(uri.slice(comma+1)):decodeURIComponent(uri.slice(comma+1));const payload={figure:state.figure,svg,format,paper_size:$('paperSize').value,orientation:$('paperOrientation').value,width_mm:w,height_mm:h,dpi_mode:$('dpiMode').value,dpi:requestedDpi,filename:$('exportName').value};$('exportStatus').textContent='Rendering publication-quality file…';const res=await fetch('/api/export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});const out=await res.json();if(!res.ok)throw new Error(out.error||'Export failed');$('exportStatus').innerHTML=`Saved: <strong>${esc(out.path)}</strong><br>${esc(out.summary)}`;const a=document.createElement('a');a.href=out.download_url;a.download=out.filename;document.body.appendChild(a);a.click();a.remove();}catch(err){$('exportStatus').textContent='Export failed: '+err.message;}finally{btn.disabled=false;}}

  const GENERIC_ANALYSIS_PREFIX='__generic__:';
  function genericAnalysisPlotType(value){const raw=String(value||'');if(raw==='__generic__')return $('plotType')?.value||'';if(!raw.startsWith(GENERIC_ANALYSIS_PREFIX))return '';try{return decodeURIComponent(raw.slice(GENERIC_ANALYSIS_PREFIX.length));}catch(_err){return raw.slice(GENERIC_ANALYSIS_PREFIX.length);}}
  function genericAnalysisValue(value){return Boolean(genericAnalysisPlotType(value));}
  function pcaAnalysisSelected(){return $('analysisSelect')?.value==='__pca__';}
  function pcaModeHref(option,mode){return option?.getAttribute?.(`data-pca-${mode}`)||option?.dataset?.[`pca${mode}`]||'';}
  function pcaAnalysisHref(){const option=$('analysisSelect')?.selectedOptions?.[0],mode=$('pcaMode')?.value==='3d'?'3d':'2d',preferred=pcaModeHref(option,mode),fallback=pcaModeHref(option,mode==='3d'?'2d':'3d');return preferred||fallback||'';}
  function selectedAnalysisValues(){if(functionalOraHistogram())return ['__generic__:Histogram'];const ora=$('oraSetSelect');if(ora&&!$('oraSetControl').hidden&&ora.value)return [ora.value];const select=$('analysisSelect');if(select){if(pcaAnalysisSelected()){const href=pcaAnalysisHref();return href?[href]:[];}return select.value?[currentComparisonView()?.href||select.value]:[];}const fallback=GENERIC_ANALYSIS_PREFIX+encodeURIComponent($('plotType')?.value||'Scatter');return [fallback];}
  function currentSpecializedFrames(){const stack=$('specializedPlotStack');return stack?[...stack.querySelectorAll('iframe.specialized-plot-frame')]:[];}
  function currentSpecializedFrame(){const wanted=selectedAnalysisValues()[0]||'';return currentSpecializedFrames().find(frame=>frame.dataset.src===wanted)||currentSpecializedFrames()[0]||null;}
  function specializedAxisDefaults(frame=currentSpecializedFrame()){const capabilities=frame?.__braCapabilities||{};return {x:String(capabilities.xTitle||''),y:String(capabilities.yTitle||''),z:String(capabilities.zTitle||''),y2:String(capabilities.y2Title||'')};}
  function loadSpecializedAxisTitles({reset=false}={}){const frame=currentSpecializedFrame(),inputs=$('axisTitleInputs'),source=frame?.dataset?.src||'';if(!frame?.__braCapabilities||!inputs||!source)return;if(reset)state.specializedAxisTitles.delete(source);const saved=state.specializedAxisTitles.get(source),defaults=specializedAxisDefaults(frame),sourceChanged=inputs.dataset.specializedSource!==source,missingInitial=!saved&&!String($('xTitle')?.value||'').trim()&&!String($('yTitle')?.value||'').trim()&&!String($('zTitle')?.value||'').trim();if(reset||sourceChanged||missingInitial){$('xTitle').value=String(saved?.x??defaults.x);$('yTitle').value=String(saved?.y??defaults.y);$('zTitle').value=String(saved?.z??defaults.z);$('y2Title').value=String(saved?.y2??defaults.y2);inputs.dataset.specializedSource=source;}}
  function rememberSpecializedAxisTitles(){if(!specializedActive())return;const frame=currentSpecializedFrame(),source=frame?.dataset?.src||'';if(source)state.specializedAxisTitles.set(source,{x:String($('xTitle')?.value||''),y:String($('yTitle')?.value||''),z:String($('zTitle')?.value||''),y2:String($('y2Title')?.value||'')});}
  function hasSpecializedWorkspace(){return ['de','enrichment','network','combined'].includes(moduleName);}
  function deEvidenceKey(){
    const key=$('analysisSelect')?.value.match(/^__de_evidence__:(.+)$/)?.[1]||'';
    return key==='heatmap'?$('de-evidence-heatmap').value:key;
  }
  function specializedActive(){return !functionalExploreActive()&&hasSpecializedWorkspace()&&!deEvidenceKey()&&selectedAnalysisValues().some(value=>Boolean(value)&&!genericAnalysisValue(value));}
  function fallbackSpecializedCapabilities(filename=specializedFilename()){
    if(/(?:companion_status|donor_screening)_interactive\.html$/.test(String(filename||'')))return {selectionInfo:false,labels:false,gridlines:false,axisTitles:false,axisSpacing:false,gradientPalette:false,primaryColorVisible:false,secondaryColorVisible:false,tertiaryColorVisible:false,networkColorsVisible:false};
    const value=String(filename||'').toLowerCase(),structural=/(?:circos|go_dag|cellular_component|network|ppi|venn)/.test(value),enrichmentBar=/enrichment_bar/.test(value),gradientBlocked=/(?:ma_interactive|pca_interactive|sample_pca_3d|sample_expression_distributions|sample_dendrogram|source_of_variation|de_pvalue_histogram|single_gene_expression)/.test(value),gridlinesBlocked=/(?:sample[ _-]+correlation|top[ _-]+variable[ _-]+genes[ _-]+heatmap)[ _-]+interactive/.test(value);
    return {selectionInfo:/(?:single_gene_expression|de_gene_rank|ma_interactive)/.test(value),labels:/de_gene_rank/.test(value)||!/(?:histogram|single_gene_expression|sample_expression_distributions)/.test(value),gridlines:!structural&&!gridlinesBlocked,axisTitles:!structural,axisSpacing:!structural,xTitle:'',yTitle:'',zTitle:'',gradientPalette:!gradientBlocked,primaryColorVisible:true,primaryColorLabel:enrichmentBar?'Molecular Function (MF) color':'Primary data color',secondaryColorVisible:true,secondaryColorLabel:enrichmentBar?'Biological Process (BP) color':'Secondary data color',tertiaryColorVisible:enrichmentBar,tertiaryColorLabel:'Cellular Component (CC) color',networkColorsVisible:/(?:network|ppi)/.test(value)};
  }
  function updateSpecializedCapabilityControls(){
    if(!specializedActive())return;
    suppressGenericAppearanceControlsForSpecialized();
    const frames=currentSpecializedFrames(),reported=frames.map(frame=>frame.__braCapabilities).filter(value=>value&&typeof value==='object'),fallback=fallbackSpecializedCapabilities(),active=currentSpecializedFrame(),activeCapabilities=active?.__braCapabilities||fallback,source=active?.dataset?.src||specializedFilename(),structuralFigure=/(?:go_dag|cellular_component|network|ppi)/i.test(String(source)),gridlinesBlocked=/(?:sample[ _-]+correlation|top[ _-]+variable[ _-]+genes[ _-]+heatmap)[ _-]+interactive/i.test(decodeURIComponent(String(source))),enrichmentCircos=/enrichment_circos_interactive/i.test(String(source)),geneTermChord=/enrichment_gene_term_chord_interactive/i.test(String(source)),semanticCircos=enrichmentCircos||geneTermChord,capability=key=>reported.length?reported.some(value=>(value[key]===undefined?fallback[key]:value[key])===true):fallback[key]===true;
    const unavailableGsea=frames.length===1&&activeCapabilities.gseaUnavailable===true;
    const binaryCut=activeCapabilities.binaryCut===true;$('binaryCutControls').hidden=!binaryCut;$('binaryCutKeywordControl').hidden=activeCapabilities.keywordControl===false;if(binaryCut&&$('binaryCutOntology').dataset.source!==source){$('binaryCutOntology').replaceChildren();for(const branch of activeCapabilities.ontologyChoices||[]){const option=document.createElement('option');option.value=branch;option.textContent=branch;$('binaryCutOntology').append(option);}$('binaryCutOntology').value=activeCapabilities.ontology||'BP';$('binaryCutOntology').dataset.source=source;}
    ['toolbarZoomIn','toolbarZoomOut','resetView','viewPlotCode','dragMode'].forEach(id=>{if($(id))$(id).disabled=unavailableGsea;});
    if($('selectionInfoControls'))$('selectionInfoControls').hidden=!capability('selectionInfo');
    if($('specializedLabelControl'))$('specializedLabelControl').hidden=geneTermChord?false:!capability('labels');
    if($('specializedLabelCaption'))$('specializedLabelCaption').textContent=/enrichment[ _]circos[ _]interactive/i.test(decodeURIComponent(String(source)))?'Show annotation on plot':'Show data labels';
    if($('specializedGridControl'))$('specializedGridControl').hidden=structuralFigure||gridlinesBlocked||!capability('gridlines');
    if($('showGridControl')&&(structuralFigure||gridlinesBlocked))$('showGridControl').hidden=true;
    if($('axisTitleInputs'))$('axisTitleInputs').hidden=structuralFigure||!capability('axisTitles');
    if($('axisTitleToggle'))$('axisTitleToggle').hidden=structuralFigure||!capability('axisTitles');
    if($('y2TitleControl'))$('y2TitleControl').hidden=!capability('secondaryYAxis');
    if($('showLegendControl'))$('showLegendControl').hidden=!capability('legend');if($('legendLayoutControl'))$('legendLayoutControl').hidden=!capability('legend');
    if($('zTitleControl'))$('zTitleControl').hidden=structuralFigure||!capability('axisTitles')||!String(activeCapabilities.zTitle||'').trim();if($('axisTitleInputs'))$('axisTitleInputs').classList.toggle('has-z-axis',!$('zTitleControl')?.hidden);
    if($('axisSpacingControls'))$('axisSpacingControls').hidden=!capability('axisSpacing');
    const foldColors=specializedActive()&&specializedFilename()==='fold_change_comparison_interactive.html';$('foldComparisonColorControls').hidden=!foldColors;
    const namedColors=foldColors||!$('specializedPcaColorControls')?.hidden,primaryVisible=!namedColors&&!semanticCircos&&capability('primaryColorVisible'),secondaryVisible=!namedColors&&!semanticCircos&&capability('secondaryColorVisible'),tertiaryVisible=!namedColors&&!semanticCircos&&capability('tertiaryColorVisible'),gradientVisible=!foldColors&&!semanticCircos&&capability('gradientPalette');
    if($('specializedColorScaleControl'))$('specializedColorScaleControl').hidden=!gradientVisible;
    if($('specializedPrimaryColorControl'))$('specializedPrimaryColorControl').hidden=!primaryVisible;if($('specializedSecondaryColorControl'))$('specializedSecondaryColorControl').hidden=!secondaryVisible;if($('specializedTertiaryColorControl'))$('specializedTertiaryColorControl').hidden=!tertiaryVisible;if($('specializedPrimaryColorLabel'))$('specializedPrimaryColorLabel').textContent=String(activeCapabilities.primaryColorLabel||fallback.primaryColorLabel);if($('specializedSecondaryColorLabel'))$('specializedSecondaryColorLabel').textContent=String(activeCapabilities.secondaryColorLabel||fallback.secondaryColorLabel);if($('specializedTertiaryColorLabel'))$('specializedTertiaryColorLabel').textContent=String(activeCapabilities.tertiaryColorLabel||fallback.tertiaryColorLabel);if($('enrichmentCircosColorControls'))$('enrichmentCircosColorControls').hidden=true;if($('geneTermChordColorControls'))$('geneTermChordColorControls').hidden=true;if($('specializedPlotColorControls'))$('specializedPlotColorControls').hidden=semanticCircos||!(primaryVisible||secondaryVisible||tertiaryVisible||gradientVisible);
    if($('specializedNetworkColorControls')&&!capability('networkColorsVisible'))$('specializedNetworkColorControls').hidden=true;
    if(specializedFilename()==='de_venn_interactive.html')configureVennColors();
    if(capability('axisTitles')&&activeCapabilities)loadSpecializedAxisTitles();
    const formats=activeCapabilities?.exportFormats,exportSelect=$('exportFormat');if(exportSelect){for(const option of exportSelect.options){option.disabled=Array.isArray(formats)&&!formats.includes(option.value)&&option.value!=='html';option.hidden=option.disabled;}if(exportSelect.selectedOptions[0]?.disabled)exportSelect.value=Array.isArray(formats)&&formats.length?formats[0]:'svg';}
    const nativeMap=/kegg[_ ]pathway[_ ]maps/.test(source);['plotTitleControls','plotBackgroundControl'].forEach(id=>{const control=$(id);if(control)control.hidden=nativeMap||binaryCut;});if(nativeMap&&$('axisSpacingControls'))$('axisSpacingControls').hidden=true;if(nativeMap&&$('moduleRenameControls'))$('moduleRenameControls').hidden=true;
    const exportNote=$('publicationExportPanel')?.querySelector('.export-title p');if(exportNote){if(!exportNote.dataset.original)exportNote.dataset.original=exportNote.textContent;exportNote.textContent=nativeMap?'SVG retains vector overlays and labels over the original KEGG raster image. PNG, JPEG and WebP export the full map at the selected DPI, up to four times its native size.':exportNote.dataset.original;}
  }
  function optionalAvailabilityDocument(href){
    const path=decodeURIComponent(String(href)).replace(/\\/g,'/');
    if(path.endsWith('/donor_screening_interactive.html')){
      const meta=state.tables.find(item=>item.origin==='optional_screening'),store=window.__OFFLINE_STUDIO_DATA__,all=store?.tables?.[meta?.key]?.rows||[],rows=all.filter(row=>!state.comparisonLabel||row.contrast===state.comparisonLabel),escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
      return '<!doctype html><meta charset="utf-8"><style>body{background:white;color:#253b2d;font:14px/1.4 "Segoe UI",sans-serif;padding:12px}table{border-collapse:collapse;width:100%;font-size:12px}th,td{text-align:left;border-bottom:1px solid #d8e4dd;padding:5px}th{background:#f1f6f3}p{max-width:85ch}</style><h2>Donor Screening Coverage</h2><p><b>What it shows</b><br>Sequence-validated donor coverage in the tested background. Selected donors are used for this comparison.</p><p><b>What to learn</b><br>Compare usable gene and term coverage. Selection uses coverage and configured set-size limits, never enrichment significance. Transfers are inferred; the full ranking and failure audits are saved with the results.</p><table><thead><tr><th>Analysis</th><th>Organism / TaxID</th><th>Selected</th><th>Mapped Genes</th><th>Eligible Genes</th><th>Eligible Terms</th></tr></thead><tbody>'+rows.map(row=>'<tr><td>'+escape(row.analysis)+'</td><td>'+escape(row.species)+' ['+escape(row.taxid)+']</td><td>'+escape(row.selected)+'</td><td>'+escape(row.mapped_genes)+'</td><td>'+escape(row.eligible_genes)+'</td><td>'+escape(row.eligible_terms)+'</td></tr>').join('')+'</tbody></table>'+(rows.length?'':'<p>No donor passed screening. Inspect the optional-analysis availability reason and Unavailable donors.tsv.</p>');
    }

    if(!path.endsWith('/companion_status_interactive.html'))return null;
    const table=state.tables.find(item=>item.origin==='optional_status'),store=window.__OFFLINE_STUDIO_DATA__,rows=store?.tables?.[table?.key]?.rows||(state.table?.origin==='optional_status'?state.rows:[]),directory=path.slice(0,path.lastIndexOf('/'));
    const row=rows.find(item=>String(item.directory||'').replace(/\\/g,'/')===directory)||null;
    const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const title=row?.analysis||'Optional enrichment',status=row?.status||'unavailable',reason=row?.message||'Availability information could not be loaded. Inspect the optional enrichment status table in the result folder.';
    return '<!doctype html><html><head><meta charset="utf-8"><style>body{margin:0;padding:24px;background:white;color:#253b2d;font:15px/1.5 "Segoe UI",Arial,sans-serif}h2{margin:0 0 14px}p{max-width:75ch;margin:12px 0}.state{font-weight:700}</style></head><body><h2>'+escape(title)+'</h2><p><b>What it shows</b><br>The saved outcome of the requested optional analysis.</p><p><b>What to learn</b><br>Check mapping coverage and the stated availability reason before interpreting or looking for plots.</p><p class="state">'+escape(row?.contrast||'')+' · '+escape(status)+'</p><p>'+escape(reason)+'</p>'+(status==='completed'?'<p>Select the corresponding result plot in the analysis menu to inspect the calculated results.</p>':'<p>No statistical plot was generated for this analysis. Other completed analyses remain available.</p>')+'</body></html>';
  }
  function rebuildSpecializedFrames(){
    const stack=$('specializedPlotStack');if(!stack)return;
    const selected=deEvidenceKey()?[]:selectedAnalysisValues().filter(value=>!genericAnalysisValue(value)),signature=selected.join('|');if(stack.dataset.selection===signature)return;
    for(const oldFrame of currentSpecializedFrames()){try{const oldPlot=oldFrame.contentDocument?.querySelector('.js-plotly-plot'),oldPlotly=oldFrame.contentWindow?.Plotly;if(oldPlot&&oldPlotly)oldPlotly.purge(oldPlot);}catch(_err){}}
    stack.replaceChildren();stack.dataset.selection=signature;
    for(const href of selected){const option=pcaAnalysisSelected()?$('analysisSelect')?.selectedOptions?.[0]:[...($('analysisSelect')?.options||[])].find(item=>item.value===href),label=pcaAnalysisSelected()?`Sample PCA · ${$('pcaMode')?.value==='3d'?'interactive 3D':'2D'}`:(option?.textContent||'Specialized analysis'),card=document.createElement('section'),heading=document.createElement('div'),frame=document.createElement('iframe'),filename=decodeURIComponent(String(href).split('/').pop()||'').replace(/ /g,'_');card.className='specialized-frame-card'+(/^gsea_(?:term_profiles|multi_term_running_score)_interactive\.html$/.test(filename)?' bra-gsea-frame':'');heading.className='specialized-frame-title';heading.textContent=label;frame.className='specialized-plot-frame';frame.title=label;frame.dataset.src=href;
      if(filename!=='kegg_pathway_maps_interactive.html'&&filename!=='companion_status_interactive.html'&&filename!=='donor_screening_interactive.html')frame.setAttribute('data-ma-pending','');
      if(typeof ResizeObserver==='function')new ResizeObserver(()=>{if(frame.__braCapabilities)sendSpecializedAppearance();}).observe(frame);frame.addEventListener('load',()=>{setTimeout(()=>{if(!frame.__braCapabilities){frame.removeAttribute('data-ma-pending');sendSpecializedAppearance();}},3500);});const availability=optionalAvailabilityDocument(href);if(availability!==null)frame.srcdoc=availability;else frame.src=href;if(filename==='kegg_pathway_maps_interactive.html')card.append(heading);if(filename==='kegg_pathway_maps_interactive.html'){const actions=document.createElement('div'),globalButton=document.createElement('button');actions.className='kegg-frame-actions';globalButton.type='button';globalButton.className='kegg-global-map-button';globalButton.textContent='Global map';globalButton.addEventListener('click',()=>sendKeggControl('global'));actions.append(globalButton);card.append(actions);}card.append(frame);stack.append(card);}
    stack.style.gridTemplateColumns='minmax(0,1fr)';
    stack.style.gridTemplateRows='minmax(0,1fr)';
    updateSpecializedCapabilityControls();
  }
  const SPECIALIZED_VIEWS={
    'go_dag_interactive.html':[
      ['dag_BP','GO focus DAG · Biological Process'],['dag_MF','GO focus DAG · Molecular Function'],['dag_CC','GO focus DAG · Cellular Component'],['context','Ontology context by level']
    ],
    'go_annotation_landscape_interactive.html':[
      ['gene_length','GO annotations by bacterial gene length'],['categories','GO category composition · BP / MF / CC']
    ]
  };
  const SPECIALIZED_GUIDES={
    'multi_contrast_enrichment_interactive.html':{shows:'Enriched GO terms or pathways compared across all available contrasts, with point size showing mapped-gene count and colour showing statistical support.',learn:'Look for functions shared across contrasts, contrast-specific responses, and terms whose apparent strength is supported by several mapped genes.'},
    'kegg_pathway_maps_interactive.html':{shows:'Your DE log2 fold changes at their original positions on the KEGG pathway diagram. Each compact dot is one mapped gene; contrasts can be switched within the map.',learn:'Select a node to inspect its genes and functions in the linked spreadsheet. Check the mapping audit for unmatched IDs. Dot colour reflects expression change, not pathway flux or an enrichment p-value.'},
    'go_dag_interactive.html':{shows:'GO ontology relationships around enriched terms, or the distribution of mapped annotations across ontology levels.',learn:'Use the focus DAG to see how enriched terms share ancestors. Use ontology context to judge whether the reported signal is concentrated at broad or specific GO levels.'},
    'go_annotation_landscape_interactive.html':{shows:'How GO annotations relate to bacterial gene length and how annotations are distributed among broad BP, MF and CC categories.',learn:'Use gene length to check annotation bias and category composition to see which broad functional classes dominate the mapped genes.'},
    'go_semantic_similarity_interactive.html':{shows:'Pairwise GO semantic similarity using a locally selectable Lin, Wang, Resnik, Rel or Jiang metric, ordered by method-specific semantic clusters.',learn:'Compare methods rather than treating one metric as universally best. Large high-similarity blocks indicate related or redundant terms; separate blocks indicate distinct functional themes.'},
    'go_binary_cut_clusters_interactive.html':{shows:'Native simplifyEnrichment binary-cut heatmap with integrated word clouds from cached, normalized GO similarities.',learn:'Inspect real cluster assignments and actual term/member details in the linked sheet. The figure is static; its heatmap rows are selectable. No new enrichment or semantic similarity calculation.'},
    'go_semantic_dendrogram_interactive.html':{shows:'Native simplifyEnrichment dendrogram heatmap using average linkage of cached 1−similarity.',learn:'Explore a distinct tree-oriented ordering. This is a view-only dendrogram, not the binary-cut partition tree; cached binary-cut assignments remain unchanged.'},
    'go_cellular_component_interactive.html':{shows:'The official taxid-driven SwissBioPics morphology with gene-to-GO Cellular Component annotations mapped onto native locations.',learn:'Use the native SwissBioPics hierarchy and image highlighting, then click a location to inspect its mapped genes in the linked spreadsheet. The unmatched entry retains annotated genes that the selected morphology cannot represent.'},
    'enrichment_rich_factor_interactive.html':{shows:'RichFactor for enriched terms, with point size and significance providing complementary context.',learn:'Larger RichFactor means a larger fraction of the annotated background for that term is represented among the selected genes; interpret it together with significance and gene count.'},
    'enrichment_circos_interactive.html':{shows:'A circular summary connecting enriched terms with gene counts, regulation direction, significance and RichFactor.',learn:'Use the concentric tracks to compare several enrichment statistics at once, then click a sector to inspect the contributing genes/proteins.'},
    'enrichment_gene_term_chord_interactive.html':{shows:'A circular relationship map with enriched biological terms on the left, genes on the right and gene-coloured links between them.',learn:'Click a term, gene sector or connecting chord to inspect membership; selecting a gene in the linked spreadsheet highlights every relationship containing it.'},
    'enrichment_bar_interactive.html':{shows:'The strongest enriched terms ranked by statistical evidence.',learn:'Longer bars indicate stronger enrichment evidence. Click a bar to inspect the genes/proteins responsible for that term.'},
    'enrichment_dot_interactive.html':{shows:'Enriched terms as points combining enrichment magnitude, significance and gene-set size.',learn:'Look for terms that are both strongly enriched and statistically supported, then inspect their member genes/proteins.'},
    'enrichment_network_interactive.html':{shows:'A term-overlap network in which related enriched terms are connected by shared genes.',learn:'Clusters of connected terms represent related biological themes; isolated terms are more distinct. Click a term to inspect shared/member genes.'},
    'gene_term_network_interactive.html':{shows:'Direct connections between enriched GO/pathway terms and their member genes/proteins.',learn:'Use this graph to identify genes that connect several enriched functions and to trace a term back to its contributing genes.'},
    'gene_network_interactive.html':{shows:'The co-expression or inferred regulatory network using the plotted network-edge result table.',learn:'Use connected groups and high-degree nodes to identify candidate modules and hubs; an edge is an association or prediction, not proof of regulation.'},
    'pathway_enrichment_bar_interactive.html':{shows:'Online KEGG pathway enrichment calculated from the same selected genes and tested-gene universe as the GO analysis.',learn:'Longer bars indicate stronger pathway enrichment evidence. Click a pathway to reveal its member genes in the shared spreadsheet.'},
    'pathway_enrichment_dot_interactive.html':{shows:'Online KEGG pathways combining enrichment magnitude, significance and gene count.',learn:'Prioritize pathways that are strongly enriched, statistically supported and represented by several genes.'},
    'pathway_enrichment_network_interactive.html':{shows:'KEGG pathways connected when they share selected genes.',learn:'Clusters summarize related pathway responses; click a pathway node to inspect its contributing genes.'},
    'pathway_gene_term_network_interactive.html':{shows:'Direct links between selected genes and enriched KEGG pathways.',learn:'Use the graph to identify genes shared by several pathways and pathways driven by the same response genes.'},
    'string_ppi_gene_network_interactive.html':{shows:'STRING protein associations for identifiers resolved in the selected organism, overlaid with available co-expression evidence.',learn:'Use high-connectivity proteins and edges supported by both sources as candidates for follow-up; association does not prove direct regulation.'},
    'module_trait_interactive.html':{shows:'Correlations between automatically detected co-expression modules and sample traits.',learn:'Prioritize module–trait pairs with strong absolute correlations, then inspect biological consistency and sample size before interpreting them.'},
    'module_expression_heatmap_interactive.html':{shows:'Standardized expression of genes grouped by their automatically detected co-expression modules.',learn:'Look for modules with coherent sample patterns and compare those patterns with functional-enrichment labels and experimental conditions.'},
    'module_expression_trends_interactive.html':{shows:'Module-level expression trends across samples or ordered experimental groups.',learn:'Use the trends to compare when modules rise or fall and to identify modules whose behavior matches the biological design.'},
    'gsea_term_profiles_interactive.html':{shows:'Running enrichment score profiles for selected ranked gene sets.',learn:'The ES peak shows where a gene set is concentrated in the ranked list; leading-edge genes drive that enrichment.'},
    'gsea_multi_term_running_score_interactive.html':{shows:'Running enrichment-score curves for several gene sets on the same ranked list.',learn:'Compare the direction and location of enrichment peaks to see which biological programs shift together.'},
    'gsea_global_es_interactive.html':{shows:'The distribution of enrichment scores across all tested gene sets.',learn:'Use the distribution to see whether enrichment is globally biased toward one side of the ranked list and where the strongest gene sets lie.'},
    'gsea_nes_significance_interactive.html':{shows:'Normalized enrichment score (NES) against nominal significance and FDR.',learn:'Prioritize gene sets with large absolute NES and strong statistical support; NES allows comparison across differently sized gene sets.'},
    'ma_interactive.html':{shows:'Log fold change against mean expression for every tested gene.',learn:'Check whether effect sizes depend on abundance and whether low-expression genes dominate apparent extremes.'},
    'pca_interactive.html':{shows:'The two leading axes of variation among samples.',learn:'Look for condition separation, batch structure and sample outliers before interpreting differential expression.'},
    'sample_expression_distributions_interactive.html':{shows:'Per-sample normalized expression distributions, with a batch-adjusted view when a batch was modeled. Color identifies experimental condition, so replicates from the same condition always share one color.',learn:'Compare distributions within and between the condition colors. Strongly different medians, spreads or tails can reveal library or normalization problems that merit investigation.'},
    'sample_correlation_interactive.html':{shows:'Pairwise sample correlations after normalization and, when available, after visualization-only batch adjustment.',learn:'Replicates should generally be more similar to one another than to unrelated conditions. Unexpected blocks can indicate batch effects or mislabeled samples.'},
    'sample_dendrogram_interactive.html':{shows:'Average-linkage hierarchical clustering of samples using correlation distance.',learn:'Check whether replicates cluster together and whether clusters follow the intended biological design.'},
    'sample_pca_3d_interactive.html':{shows:'Interactive PC1–PC3 sample structure before and, when available, after visualization-only batch adjustment.',learn:'Rotate the plot to inspect separation that may be hidden in two dimensions; do not infer significance from visual distance alone.'},
    'source_of_variation_interactive.html':{shows:'The distribution of per-gene variance explained by repeated metadata factors.',learn:'Large median η² identifies factors that structure expression broadly. Compare before/after batch adjustment to confirm that the nominated batch is reduced while condition is preserved.'},
    'de_pvalue_histogram_interactive.html':{shows:'Raw p-value counts for each contrast.',learn:'A near-uniform background with enrichment near zero is expected when some genes truly change. Severe global distortion can indicate model or design problems.'},
    'de_gene_rank_interactive.html':{shows:'Every tested gene ordered by its signed test statistic.',learn:'Inspect the continuous evidence used for ranking rather than relying only on a binary significance cutoff.'},
    'top_variable_genes_heatmap_interactive.html':{shows:'Standardized expression of the most variable genes across samples.',learn:'Look for coherent sample blocks, outliers and groups of genes sharing condition-dependent patterns.'},
    'single_gene_expression_interactive.html':{shows:'Sample-level normalized expression for the gene selected in the linked spreadsheet, grouped by condition.',learn:'Select any gene row in the spreadsheet to inspect its replicate spread and outliers here.'},
    'de_upset_interactive.html':{shows:'Exclusive overlaps among significant-gene sets from multiple treatment-versus-control contrasts.',learn:'Large intersections identify shared responses; single-contrast intersections identify condition-specific responses. Click a bar or dot to inspect the genes.'},
    'de_venn_interactive.html':{shows:'Exclusive and shared significant-gene regions for the two or three pairwise comparisons selected in Contrast.',learn:'Use the Venn view for an intuitive small-set comparison and the UpSet view for precise or larger multi-contrast comparisons. Click a count to inspect its genes.'},
    'fold_change_comparison_interactive.html':{shows:'Log₂ fold changes for the same genes in two contrasts. The gray Y = X guide marks equal changes; the gray Y = −X guide marks equal magnitudes in opposite directions.',learn:'Compare direction and magnitude across contrasts. The zero axes separate the four regulation combinations; click a corner label to inspect its genes.'},
    'expression_trend_clusters_interactive.html':{shows:'Fuzzy clusters of standardized condition-mean expression profiles.',learn:'Centroids summarize response patterns; faint lines show strong member genes. Membership below 0.5 is flagged as ambiguous in Excel, and clustering is exploratory rather than a significance test.'}
  };
  function specializedFilename(){const raw=decodeURIComponent((selectedAnalysisValues()[0]||'').split('/').pop()||'');return raw.replace(/ /g,'_');}
  const ENRICHMENT_TERM_FILES=new Set(['enrichment_bar_interactive.html','enrichment_dot_interactive.html','enrichment_rich_factor_interactive.html','enrichment_circos_interactive.html','enrichment_gene_term_chord_interactive.html','gsea_multi_term_running_score_interactive.html','multi_contrast_enrichment_interactive.html']);
  function enrichmentTermFilenameActive(filename=specializedFilename()){return ENRICHMENT_TERM_FILES.has(String(filename||'').toLowerCase());}
  function directionalOraTable(){
    const path=decodeURIComponent((functionalOraHistogram()?$('oraSetSelect').value:selectedAnalysisValues()[0])||'');
    const direction=/Directional ORA\/(pooled|higher|lower)\//.exec(path)?.[1];
    if(!direction)return null;
    const database=path.includes('Integrated database runs/Pathway/')?'Pathway':'GO';
    return state.tables.find(table=>table.origin==='ora_directional'&&comparisonTableMatches(table)&&table.label===database+' '+({pooled:'ORA',higher:'ORA (upregulated genes)',lower:'ORA (downregulated genes)'})[direction])||null;
  }
  function optionalEnrichmentTable(){const path=decodeURIComponent(selectedAnalysisValues()[0]||'');if(!path.includes('/Optional enrichment/'))return null;if(path.endsWith('/donor_screening_interactive.html'))return state.tables.find(table=>table.origin==='optional_screening');if(path.endsWith('/companion_status_interactive.html'))return state.tables.find(table=>table.origin==='optional_status');const route=path.split('/Optional enrichment/')[1].split('/')[0];return state.tables.find(table=>table.origin==='optional_'+route&&comparisonTableMatches(table));}
  function companionGseaActive(){return /(?:^|\/)GSEA alongside ORA\//.test(decodeURIComponent(selectedAnalysisValues()[0]||''));}
  function comparisonTableMatches(table){return !table.comparison?state.comparisonLabel===(state.functionalComparisons[0]?.contrast||''):table.comparison===state.comparisonLabel;}
  function enrichmentResultsTable(){const optional=optionalEnrichmentTable();if(optional)return optional;if(specializedFilename()==='multi_contrast_enrichment_interactive.html')return state.tables.find(table=>/^Multi-contrast enrichment$/i.test(table.sheet_name||table.label||''));const directional=directionalOraTable();if(directional)return directional;if(companionGseaActive())return state.tables.find(table=>table.origin==='gsea'&&comparisonTableMatches(table));return state.tables.find(table=>comparisonTableMatches(table)&&/^Enrichment results(?: \d+)?$/i.test(String(table.sheet_name||table.label||'')))||state.tables.find(table=>/enrichment results/i.test(String(table.sheet_name||table.label||'')));}
  function enrichmentTermCatalogFiltered(){
    const query=String($('enrichmentTermSearch')?.value||'').trim().toLowerCase(),significance=$('enrichmentTermSignificance')?.value||'all',ontology=$('enrichmentTermOntology')?.value||'all',sort=$('enrichmentTermSort')?.value||'padj',rows=(state.enrichmentTermCatalog||[]).filter(item=>(!query||String(item.id||'').toLowerCase().includes(query)||String(item.label||'').toLowerCase().includes(query))&&(significance==='all'||item.significance===significance)&&(ontology==='all'||String(item.ontology||item.category||'Other')===ontology));
    rows.sort((left,right)=>{if(sort==='name')return String(left.label||left.id).localeCompare(String(right.label||right.id),undefined,{numeric:true,sensitivity:'base'});if(sort==='id')return String(left.id).localeCompare(String(right.id),undefined,{numeric:true,sensitivity:'base'});const a=numeric(left.padj),b=numeric(right.padj);if(a===null&&b===null)return String(left.id).localeCompare(String(right.id));if(a===null)return 1;if(b===null)return -1;return a-b;});return rows;
  }
  function setEnrichmentTermStatus(message='',error=false){const status=$('enrichmentTermStatus');if(!status)return;status.textContent=message;status.classList.toggle('enrichment-term-error',Boolean(error));}
  function renderEnrichmentTermSelector(){
    const list=$('enrichmentTermList'),pageNode=$('enrichmentTermPage');if(!list||!pageNode)return;const selected=new Set(state.enrichmentTermDisplay.termIds||[]),rows=enrichmentTermCatalogFiltered(),pageSize=50,pages=Math.max(1,Math.ceil(rows.length/pageSize));state.enrichmentTermPage=Math.max(0,Math.min(state.enrichmentTermPage,pages-1));const start=state.enrichmentTermPage*pageSize,page=rows.slice(start,start+pageSize),manual=state.enrichmentTermDisplay.mode==='manual';
    list.innerHTML=page.map(item=>`<label class="enrichment-term-item"><input type="checkbox" data-term-id="${esc(item.id)}" ${selected.has(String(item.id))?'checked':''} ${manual?'':'disabled'}><span><strong>${esc(item.id)} · ${esc(item.label)}</strong><small>Adjusted p: ${item.padj===null||item.padj===undefined?'NA':esc(compactPlotNumber(item.padj))} · ${esc(item.significance||'Not available')} · ${esc(item.ontology||item.category||'Other')}</small></span></label>`).join('')||'<p class="hint" style="padding:8px">No terms match these filters.</p>';
    list.querySelectorAll('input[data-term-id]').forEach(input=>input.addEventListener('change',()=>{const values=new Set(state.enrichmentTermDisplay.termIds||[]),id=String(input.dataset.termId||'');if(input.checked)values.add(id);else values.delete(id);state.enrichmentTermDisplay={mode:'manual',termIds:[...values]};applyEnrichmentTermDisplay();renderEnrichmentTermSelector();}));
    pageNode.textContent=`${rows.length.toLocaleString()} terms · Page ${state.enrichmentTermPage+1} of ${pages}`;$('enrichmentTermPrevious').disabled=state.enrichmentTermPage<=0;$('enrichmentTermNext').disabled=state.enrichmentTermPage>=pages-1;
    const count=(state.enrichmentTermDisplay.termIds||[]).length,limit=Number(state.enrichmentTermLimit)||24;if(manual&&count>limit)setEnrichmentTermStatus(`This plot can display up to ${limit} manually selected terms. You currently selected ${count}. Deselect ${count-limit} term${count-limit===1?'':'s'} to apply this view.`,true);else setEnrichmentTermStatus(manual?`${count} term${count===1?'':'s'} selected. All tested terms remain searchable.`:`Automatic uses this plot's existing ranked term set (${state.enrichmentAutoTermIds.length} terms).`);
  }
  function applyEnrichmentTermDisplay(){
    if(functionalExploreActive()){void renderFunctionalExploration();return true;}
    if(!enrichmentTermFilenameActive())return false;const mode=state.enrichmentTermDisplay.mode==='manual'?'manual':'auto',terms=mode==='manual'?[...(state.enrichmentTermDisplay.termIds||[])]:[],limit=Number(state.enrichmentTermLimit)||24;if(mode==='manual'&&terms.length>limit){setEnrichmentTermStatus(`This plot can display up to ${limit} manually selected terms. You currently selected ${terms.length}.`,true);return false;}const frame=currentSpecializedFrame();if(frame?.contentWindow)frame.contentWindow.postMessage({type:'bra-enrichment-term-selection',mode,terms},'*');return true;
  }
  function configureEnrichmentTermControls(){
    const section=$('enrichmentTermSection'),active=functionalExploreActive()||specializedActive()&&enrichmentTermFilenameActive();if(!section)return;section.hidden=!active;if(!active){if(state.rowSubset?.specializedVisibleTerms){state.rowSubset=null;renderLinkedSpreadsheet();}state.specializedVisibleTerms=null;return;}
    document.querySelectorAll('input[name="enrichmentTermMode"]').forEach(input=>{input.checked=input.value===state.enrichmentTermDisplay.mode;});const ontology=$('enrichmentTermOntology'),current=ontology?.value||'all',values=[...new Set((state.enrichmentTermCatalog||[]).map(item=>String(item.ontology||item.category||'Other')).filter(Boolean))].sort();if(ontology){ontology.innerHTML='<option value="all">All</option>'+values.map(value=>`<option value="${esc(value)}">${esc(value)}</option>`).join('');ontology.value=values.includes(current)?current:'all';}renderEnrichmentTermSelector();const appearance=$('appearanceSectionSummary');if(appearance)appearance.textContent='3. Appearance';
  }
  function handleEnrichmentTermCatalog(payload){
    if(!enrichmentTermFilenameActive(payload?.filename))return;state.enrichmentTermCatalog=Array.isArray(payload.catalog)?payload.catalog:[];state.enrichmentAutoTermIds=Array.isArray(payload.autoTerms)?payload.autoTerms.map(String):[];state.enrichmentTermCutoff=Number.isFinite(Number(payload.cutoff))?Number(payload.cutoff):.05;state.enrichmentTermLimit=Math.max(1,Number(payload.limit)||24);configureEnrichmentTermControls();if(state.enrichmentTermDisplay.mode==='manual')applyEnrichmentTermDisplay();
  }
  async function handleVisibleEnrichmentTerms(payload,sourceWindow=null){
    if(!enrichmentTermFilenameActive(payload?.filename)||!enrichmentTermFilenameActive()||(sourceWindow&&currentSpecializedFrame()?.contentWindow!==sourceWindow))return;const target=enrichmentResultsTable();if(companionGseaActive()&&!target)return;if(target&&($('tableSelect').value!==target.key||(companionGseaActive()&&state.loadedTableKey!==target.key))){$('tableSelect').value=target.key;await loadTable({isCurrent:()=>!sourceWindow||currentSpecializedFrame()?.contentWindow===sourceWindow});}if(!enrichmentTermFilenameActive()||(sourceWindow&&currentSpecializedFrame()?.contentWindow!==sourceWindow))return;const idColumn=enrichmentTermIdColumn(),terms=unique((payload.terms||[]).map(value=>String(value||'').trim()).filter(Boolean));if(!idColumn)return;const byId=new Map();state.rows.forEach((row,index)=>{const id=String(row?.[idColumn]??'');if(!byId.has(id))byId.set(id,index);});const indices=specializedFilename()==='multi_contrast_enrichment_interactive.html'?state.rows.flatMap((row,index)=>terms.some(term=>{const item=state.enrichmentTermCatalog.find(item=>item.id===term);return String(row[idColumn])===String(item?.term_id||term.split('\u001f')[0])&&Object.entries(item?.scope||{}).every(([key,value])=>String(row[key]??'')===String(value));})?[index]:[]):terms.map(term=>byId.get(term)).filter(Number.isInteger);state.specializedVisibleTerms={filename:String(payload.filename||''),kind:String(payload.kind||''),terms,indices};state.memberSelection=null;state.memberReturnTerm='';state.rowSubset={indices,label:companionGseaActive()?'Displayed GSEA terms':'Displayed enrichment terms',specializedVisibleTerms:true};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;$('sheetSearch').value='';renderLinkedSpreadsheet();
  }
  function restoreVisibleEnrichmentTerms(){const visible=state.specializedVisibleTerms;if(!visible||!enrichmentTermFilenameActive())return false;state.rowSubset={indices:[...(visible.indices||[])],label:companionGseaActive()?'Displayed GSEA terms':'Displayed enrichment terms',specializedVisibleTerms:true};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;renderLinkedSpreadsheet();return true;}
  function sendCellularFilter(){const frame=currentSpecializedFrame();if(specializedFilename()==='go_cellular_component_interactive.html'&&frame?.contentWindow)frame.contentWindow.postMessage({type:'bra-cellular-filter',mode:$('cellularFilterMode').value},'*');}
  async function handleCellularFilterState(payload,source){
    const isCurrent=()=>specializedFilename()==='go_cellular_component_interactive.html'&&currentSpecializedFrame()?.contentWindow===source;if(!isCurrent())return;
    const target=state.tables.find(table=>/^Gene annotations(?: \d+)?$/i.test(String(table.sheet_name||table.label||'')));
    if(target&&$('tableSelect').value!==target.key){$('tableSelect').value=target.key;await loadTable();}
    if(!isCurrent())return;const genes=new Set((payload.genes||[]).map(String)),column=identityColumn(),indices=[];
    state.rows.forEach((row,index)=>{if(genes.has(String(row[column]??'').trim()))indices.push(index);});
    state.cellularFilterState=payload;state.cellularFilterSource=source;state.cellularBaseSubset={tableKey:String(state.table?.key||''),indices,label:payload.summary?.label||'Cellular genes'};
    state.memberSelection=null;state.memberReturnTerm='';state.rowSubset={...state.cellularBaseSubset,cellularBaseSubset:true};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;$('sheetSearch').value='';
    $('cellularFilterMode').value=payload.mode;
    Object.entries(payload.catalog||{}).forEach(([mode,entry])=>{const option=[...$('cellularFilterMode').options].find(item=>item.value===mode);if(option){option.disabled=!entry.available;option.title=entry.error||'';}});
    const summary=payload.summary||{};$('cellularFilterStatus').textContent=`${summary.label||''} · ${summary.term_count?summary.term_count+' significant terms · ':''}${summary.source_gene_count??0} source genes · ${genes.size} with Cellular Component annotation${summary.error?' · '+summary.error:''}`;
    renderLinkedSpreadsheet();
  }
  function cellularAnnotationColumn(){return (state.columns||[]).map(column=>String(column?.name||'')).find(name=>/^go[_ ]?cc$/i.test(name))||(state.columns||[]).map(column=>String(column?.name||'')).find(name=>/^(cc[_ ]?annotations?|cellular[_ ]?component(?:s|[_ ]?annotations?)?)$/i.test(name))||'';}
  function establishCellularBaseSubset(){
    if(specializedFilename()!=='go_cellular_component_interactive.html')return false;if(state.cellularFilterState&&state.cellularFilterSource===currentSpecializedFrame()?.contentWindow){const wanted=new Set(state.cellularFilterState.genes||[]),identity=identityColumn(),indices=state.rows.map((row,index)=>wanted.has(String(row[identity]??'').trim())?index:null).filter(Number.isInteger);state.cellularBaseSubset={tableKey:String(state.table?.key||''),indices,label:state.cellularFilterState.summary?.label||'Cellular genes'};state.rowSubset={...state.cellularBaseSubset,cellularBaseSubset:true};return true;}const column=cellularAnnotationColumn();if(!column)return false;const present=value=>{const text=String(value??'').trim();return Boolean(text&&!['na','n/a','nan','none','null','missing'].includes(text.toLowerCase()));},indices=state.rows.map((row,index)=>present(row?.[column])?index:null).filter(Number.isInteger);
    state.cellularBaseSubset={tableKey:String(state.table?.key||''),indices,label:'Genes with cellular-component annotations'};state.memberSelection=null;state.memberReturnTerm='';state.rowSubset={...state.cellularBaseSubset,cellularBaseSubset:true};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;return true;
  }
  function restoreCellularBaseSubset(){if(specializedFilename()!=='go_cellular_component_interactive.html'||!state.cellularBaseSubset||String(state.cellularBaseSubset.tableKey)!==String(state.table?.key||''))return false;state.rowSubset={...state.cellularBaseSubset,cellularBaseSubset:true};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;renderLinkedSpreadsheet();return true;}
  function specializedGuide(){
    const key=specializedFilename(),guide=SPECIALIZED_GUIDES[key]||{shows:'A specialized analysis generated from the finalized GO/KEGG result data.',learn:'Use the interactive marks and linked spreadsheet together to inspect the biological genes/proteins behind the pattern.'};
    const node=$('plotGuide');if(node)node.innerHTML=`<p><strong>What it shows</strong><span>${esc(guide.shows)}</span></p><p><strong>What to learn</strong><span>${esc(guide.learn)}</span></p>`;
  }
  function sendSpecializedCommand(command,extra={}){currentSpecializedFrames().forEach(frame=>{if(frame.contentWindow)frame.contentWindow.postMessage({type:'bra-specialized-command',command,...extra},'*');});}
  function sendKeggControl(action,value){const frame=currentSpecializedFrame();if(frame?.contentWindow&&specializedFilename()==='kegg_pathway_maps_interactive.html')frame.contentWindow.postMessage({type:'bra-kegg-control',action,value},'*');}
  function configureKeggSidebar(){
    const active=specializedActive()&&specializedFilename()==='kegg_pathway_maps_interactive.html',cellular=specializedActive()&&specializedFilename()==='go_cellular_component_interactive.html',section=$('keggSidebarSection'),appearanceSection=$('appearanceSection');if(!section)return;
    const dragControl=$('dragMode')?.closest('.toolbar-drag-control');if(dragControl)dragControl.hidden=specializedActive()&&specializedFilename()==='enrichment_circos_interactive.html';section.hidden=!active;if($('cellularFilterSection'))$('cellularFilterSection').hidden=!cellular;if(appearanceSection)appearanceSection.hidden=active||cellular;const appearance=$('appearanceSectionSummary');if(appearance&&!active&&!cellular)appearance.textContent=!$('specializedViewSection')?.hidden?'3. Appearance':'2. Appearance';
  }
  function configureSemanticMethodControl(payload=null){
    const panel=$('goSemanticMethodControl'),select=$('goSemanticMethod'),note=$('goSemanticMethodHint'),help=$('goSemanticMethodHelpPanel'),button=$('goSemanticMethodHelp'),active=specializedActive()&&specializedFilename()==='go_semantic_similarity_interactive.html';if(!panel||!select||!note)return;panel.hidden=!active;if(!active){if(help)help.hidden=true;if(button)button.setAttribute('aria-expanded','false');return;}
    if(payload?.methods){const records=new Map((payload.methods||[]).map(item=>[String(item.method),item])),available=new Set([...records].filter(([_method,item])=>item?.available).map(([method])=>method));for(const option of select.options){const record=records.get(option.value),label=String(record?.displayName||option.value),status=String(record?.status||'');option.disabled=!available.has(option.value);option.textContent=label+(option.disabled?' — unavailable':'');option.dataset.status=status;}if(select.selectedOptions[0]?.disabled)select.value=available.has('Lin')?'Lin':([...select.options].find(option=>!option.disabled)?.value||'Lin');}
    note.hidden=true;note.textContent='';
  }
  function sendSemanticMethod(){const frame=currentSpecializedFrame(),method=$('goSemanticMethod')?.value;if(frame?.contentWindow&&method){frame.contentWindow.postMessage({type:'bra-semantic-method',method},'*');configureSemanticMethodControl();}}
  function populateKeggSidebar(payload){
    const select=$('keggSidebarPathway');if(!select)return;select.replaceChildren();
    const loaded=document.createElement('optgroup');loaded.label='Available in this report';for(const path of payload.pathways||[])loaded.appendChild(new Option(`${path.id} · ${path.title}${path.mapScope==='KEGG reference map'?' · reference':''}`,path.id));select.appendChild(loaded);
    const groups=new Map(),prefix=String(payload.organismPrefix||payload.globalPathwayId||'ko01100').replace(/\d{5}$/,'');
    for(const row of payload.catalog||[]){let group=groups.get(row.category);if(!group){group=document.createElement('optgroup');group.label=row.category;groups.set(row.category,group);select.appendChild(group);}const id=prefix+row.pathway_id,available=(payload.pathways||[]).some(path=>path.id===id||path.id.endsWith(row.pathway_id)),option=new Option(`${row.pathway_id} · ${row.pathway_name}${available?'':' (unavailable)'}`,id);if(!available)option.title=payload.unavailableReasons?.[id]||'Neither the organism-specific nor KEGG reference map was cached or retrievable.';group.appendChild(option);}
    updateKeggSidebar(payload);
  }
  function updateKeggSidebar(payload){
    if($('keggSidebarSection')?.hidden)return;
    const set=(id,value)=>{const target=$(id);if(target)target.textContent=String(value||'');};
    set('keggSidebarStatus',payload.status);set('keggSidebarNotice',payload.notice);
    if(payload.pathwayId)$('keggSidebarPathway').value=payload.pathwayId;
    if(payload.colourMode)$('keggSidebarColour').value=payload.colourMode;if(payload.scale)$('keggSidebarScale').value=payload.scale;
    if(/^#[0-9a-f]{6}$/i.test(String(payload.downColor||'')))$('keggSidebarDownColor').value=payload.downColor;if(/^#[0-9a-f]{6}$/i.test(String(payload.upColor||'')))$('keggSidebarUpColor').value=payload.upColor;updateKeggSidebarLegend();const globalButton=document.querySelector('.kegg-global-map-button');if(globalButton)globalButton.disabled=!payload.globalAvailable;
  }
  function updateKeggSidebarLegend(){
    const scale=Math.max(.01,Number($('keggSidebarScale')?.value)||2),down=colorToHex($('keggSidebarDownColor')?.value,'#287ab5'),up=colorToHex($('keggSidebarUpColor')?.value,'#d1495b'),gradient=$('keggSidebarGradient');if($('keggSidebarLow'))$('keggSidebarLow').textContent='−'+scale;if($('keggSidebarHigh'))$('keggSidebarHigh').textContent='+'+scale;if(gradient)gradient.style.background=`linear-gradient(to right,${down},#fafafa,${up})`;
  }
  function sendSpecializedView(){const frame=currentSpecializedFrame(),select=$('specializedViewSelect');if(frame&&!frame.hidden&&frame.contentWindow&&select&&!$('specializedViewSection').hidden)frame.contentWindow.postMessage({type:'bra-specialized-view',view:select.value},'*');}
  function configureSpecializedView(){
    const section=$('specializedViewSection'),select=$('specializedViewSelect'),checklist=$('specializedViewChecklist'),hint=$('specializedViewHint');if(!section||!select||!checklist)return;
    const views=SPECIALIZED_VIEWS[specializedFilename()]||[];section.hidden=!specializedActive()||!views.length;
    if(views.length){const previous=views.some(v=>v[0]===select.value)?select.value:views[0][0],dag=specializedFilename()==='go_dag_interactive.html';select.innerHTML=views.map(v=>`<option value="${esc(v[0])}">${esc(v[1])}</option>`).join('');select.value=previous;checklist.innerHTML=views.map(v=>`<label class="analysis-check-item"><input class="specialized-view-check" type="checkbox" value="${esc(v[0])}" ${v[0]===previous?'checked':''}><span>${esc(v[1])}</span></label>`).join('');checklist.querySelectorAll('.specialized-view-check').forEach(box=>box.addEventListener('change',async()=>{if(box.checked)checklist.querySelectorAll('.specialized-view-check').forEach(other=>{if(other!==box)other.checked=false;});else box.checked=true;select.value=box.value;await resetSelectionForPlotChange();sendSpecializedView();setTimeout(sendSpecializedAppearance,40);}));hint.hidden=dag;hint.textContent=dag?'':'Tick the gene-length view or the broad GO category composition view.';}
    else checklist.replaceChildren();
    const appearance=$('appearanceSectionSummary');if(appearance)appearance.textContent=(!section.hidden)?'3. Appearance':'2. Appearance';
  }
  function specializedNodeColors(){const colors={};document.querySelectorAll('#specializedNodeColorList input[type="color"]').forEach(input=>{const group=String(input.dataset.group||'');if(group)colors[group]=colorToHex(input.value,'#75bed1');});return colors;}
  function configureSpecializedNetworkColors(payload){
    const section=$('specializedNetworkColorControls'),list=$('specializedNodeColorList'),edge=$('specializedEdgeColor');if(!section||!list||!edge)return;
    const groups=Array.isArray(payload?.nodeGroups)?payload.nodeGroups.filter(group=>group&&String(group.name||'').trim()):[];
    const allowed=currentSpecializedFrame()?.__braCapabilities?.networkColorsVisible!==false;if(!specializedActive()||!groups.length||!allowed){section.hidden=true;list.replaceChildren();return;}
    list.replaceChildren();
    groups.forEach((group,index)=>{const label=document.createElement('label'),span=document.createElement('span'),input=document.createElement('input'),fallback=['#75bed1','#dc7f8c','#edb458','#8b78bd','#65b891','#e98957'][index%6],color=colorToHex(group.color,fallback);span.textContent=String(group.name);input.type='color';input.value=color;input.dataset.group=String(group.name);input.dataset.defaultColor=color;input.setAttribute('aria-label',String(group.name)+' node color');input.addEventListener('input',sendSpecializedAppearance);label.append(span,input);list.append(label);});
    const edgeDefault=colorToHex(payload?.edgeColor,'#52665b');edge.value=edgeDefault;edge.dataset.defaultColor=edgeDefault;edge.oninput=sendSpecializedAppearance;section.hidden=false;
  }
  function specializedPcaColors(){return currentSpecializedFrame()?.__braCapabilities?.networkColorsVisible===true?{}:Object.fromEntries(state.pcaGroupColors||new Map());}
  function configureSpecializedPcaColors(payload){
    const section=$('specializedPcaColorControls'),list=$('specializedPcaColorList');if(!section||!list)return;
    const groups=Array.isArray(payload?.sampleGroups)?payload.sampleGroups.filter(group=>group&&String(group.name||'').trim()):[];
    if(!specializedActive()||!groups.length||currentSpecializedFrame()?.__braCapabilities?.networkColorsVisible===true){section.hidden=true;list.replaceChildren();updateSpecializedCapabilityControls();return;}
    list.replaceChildren();
    groups.forEach((group,index)=>{const name=String(group.name),fallback=repliconPalette[index%repliconPalette.length],reported=colorToHex(group.color,fallback);if(!state.pcaGroupDefaults.has(name))state.pcaGroupDefaults.set(name,reported);const color=colorToHex(state.pcaGroupColors.get(name),state.pcaGroupDefaults.get(name));state.pcaGroupColors.set(name,color);const label=document.createElement('label'),span=document.createElement('span'),input=document.createElement('input');span.textContent=name;input.type='color';input.value=color;input.dataset.group=name;input.dataset.defaultColor=state.pcaGroupDefaults.get(name);input.setAttribute('aria-label',name+' group color');input.addEventListener('input',()=>{state.pcaGroupColors.set(name,colorToHex(input.value,color));sendSpecializedAppearance();});label.append(span,input);list.append(label);});
    const filename=specializedFilename(),title=section.querySelector('h3');if(title)title.textContent=filename==='enrichment_bar_interactive.html'?(groups.some(g=>/^(BP|MF|CC)$|Biological.Process|Molecular.Function|Cellular.Component/i.test(g.name))?'GO ontology colors':'Pathway database colors'):filename==='module_expression_trends_interactive.html'?'Module colors':'Sample group colors';
    section.hidden=false;updateSpecializedCapabilityControls();
  }
  function sendSpecializedAppearance(){
    if(!hasSpecializedWorkspace())return;const keggActive=specializedFilename()==='kegg_pathway_maps_interactive.html',primary=keggActive?colorToHex($('keggSidebarDownColor')?.value,'#287ab5'):colorToHex($('specializedPrimaryColor')?.value,'#2f8f83'),secondary=keggActive?colorToHex($('keggSidebarUpColor')?.value,'#d1495b'):colorToHex($('specializedSecondaryColor')?.value,'#d1775b'),tertiary=colorToHex($('specializedTertiaryColor')?.value,'#6a8cc7'),payload={type:'bra-specialized-appearance',fontFamily:$('fontFamily')?.value||'Segoe UI',fontSize:Number($('fontSize')?.value)||13,fontColor:$('useThemeFontColor')?.checked?'':($('fontColorHex')?.value||$('fontColor')?.value||''),bold:Boolean($('fontBold')?.checked),italic:Boolean($('fontItalic')?.checked),underline:Boolean($('fontUnderline')?.checked),plotTitle:$('plotTitle')?.value||'',backgroundColor:colorToHex($('plotBackgroundColor')?.value,'#ffffff'),showLabels:Boolean($('showSpecializedLabels')?.checked),showGridlines:Boolean($('showSpecializedGrid')?.checked),showSelectionInfo:$('autoSelectionInfo')?.checked!==false,showAxisTitles:$('showAxisTitles')?.checked!==false,hasAxisTitleOverride:Boolean(currentSpecializedFrame()?.__braCapabilities),xAxisTitle:$('xTitle')?.value||'',yAxisTitle:$('yTitle')?.value||'',zAxisTitle:$('zTitle')?.value||'',axisLeftSpace:Number($('yAxisSpace')?.value)||0,axisBottomSpace:Number($('xAxisSpace')?.value)||0,axisRightSpace:Number($('rightAxisSpace')?.value)||0,axisTopSpace:Number($('topAxisSpace')?.value)||0,useCustomColors:Boolean(state.specializedColorsEdited),primaryColor:primary,secondaryColor:secondary,ontologyColors:{BP:secondary,MF:primary,CC:tertiary},specializedColorScale:$('specializedColorScale')?.value||'Viridis',enrichmentCircosColors:{richFactor:colorToHex($('enrichmentCircosRichFactorColor')?.value,'#6f4b8b'),down:colorToHex($('enrichmentCircosDownColor')?.value,'#2f86d3'),up:colorToHex($('enrichmentCircosUpColor')?.value,'#d95f52'),geneCount:colorToHex($('enrichmentCircosGeneCountColor')?.value,'#d6a33d'),BP:colorToHex($('enrichmentCircosBPColor')?.value,'#f8766d'),MF:colorToHex($('enrichmentCircosMFColor')?.value,'#619cff'),CC:colorToHex($('enrichmentCircosCCColor')?.value,'#00ba38')},geneTermChordColors:{termSector:colorToHex($('geneTermChordTermColor')?.value,'#34483c'),palette:$('geneTermChordPalette')?.value||'Plotly',selection:colorToHex($('geneTermChordSelectionColor')?.value,'#7b2cbf')},moduleNames:Object.fromEntries(state.moduleNames||new Map()),sampleGroupColors:specializedPcaColors(),nodeColors:specializedNodeColors(),edgeColor:colorToHex($('specializedEdgeColor')?.value,'#52665b')};
    if(specializedFilename()!=='enrichment_circos_interactive.html')delete payload.enrichmentCircosColors;
    if(currentSpecializedFrame()?.__braCapabilities?.binaryCut){sendBinaryCutOptions();return;}
    if(specializedFilename()!=='enrichment_gene_term_chord_interactive.html')delete payload.geneTermChordColors;
    if(/enrichment_(?:circos|gene_term_chord)_interactive/.test(specializedFilename())){payload.useCustomColors=false;payload.specializedColorScale='Viridis';delete payload.enrichmentCircosColors;delete payload.geneTermChordColors;}
    if(specializedFilename()==='fold_change_comparison_interactive.html')payload.foldComparisonColors=foldComparisonColors();
    if(specializedFilename()==='de_venn_interactive.html')payload.vennSetColors=selectedVennTables().map(table=>state.vennSetColors?.get(table.contrast));
    payload.deLfcDisplay=$('deLfcDisplay')?.value||'original';
    payload.hasAxisTitleOverride=state.specializedAxisTitles.has(currentSpecializedFrame()?.dataset?.src||'');
    payload.y2AxisTitle=$('y2Title')?.value||'';payload.showLegend=$('showLegend')?.checked!==false;payload.legendOrientation=$('legendLayout')?.value||'auto';payload.legendPosition=state.specializedLegendPositions?.get(currentSpecializedFrame()?.dataset?.src||'');
    currentSpecializedFrames().forEach(frame=>{
      if(!frame.contentWindow)return;
      if(frame.hasAttribute('data-ma-pending')&&!frame.__braCapabilities?.maAppearanceCommit)return;
      const exportBox=$('toolbarDownload')?.getBoundingClientRect(),frameBox=frame.getBoundingClientRect(),framePayload={...payload,colorbarTargetX:exportBox?exportBox.left+exportBox.width/2-frameBox.left:undefined};
      {
        const signature=JSON.stringify(framePayload);
        if(frame.__braAppearanceSignature===signature)return;
        frame.__braAppearanceSignature=signature;
      }
      frame.contentWindow.postMessage(framePayload,'*');
    });
  }
  function sendBinaryCutOptions(){currentSpecializedFrame()?.contentWindow?.postMessage({type:'bra-binary-cut-options',ontology:$('binaryCutOntology').value,showKeywords:$('binaryCutKeywords').checked},'*');}
  $('binaryCutOntology').addEventListener('change',sendBinaryCutOptions);$('binaryCutKeywords').addEventListener('change',sendBinaryCutOptions);
  function configurePcaModeControl(){
    const control=$('pcaModeControl'),select=$('pcaMode'),option=$('analysisSelect')?.selectedOptions?.[0],active=pcaAnalysisSelected();if(!control||!select)return;control.hidden=!active;control.style.display=active?'block':'none';if(!active)return;
    const available={'2d':Boolean(pcaModeHref(option,'2d')),'3d':Boolean(pcaModeHref(option,'3d'))};for(const item of select.options)item.disabled=!available[item.value];if(!available[select.value])select.value=available['2d']?'2d':'3d';
  }
  function updateEnrichmentAnalysisMode(){
    syncPlotLabelDefaults();
    if(!hasSpecializedWorkspace())return;const select=$('analysisSelect');if(!select)return;
    if($('feControls'))$('feControls').hidden=!functionalExploreActive();feRefreshDiagnostics();if(functionalExploreActive()){feConfigure();return;}
    updateDEContrastControlVisibility();
    configurePcaModeControl();configureSemanticMethodControl();
    const evidence=$('de-evidence'),evidenceActive=Boolean(deEvidenceKey());
    for(const id of ['de-evidence-controls','de-evidence-colors'])if($(id))$(id).hidden=!evidenceActive;
    if($('de-evidence-qc-controls'))$('de-evidence-qc-controls').hidden=!evidenceActive||deEvidenceKey()!=='qc';
    const wasEvidence=Boolean(evidence&&!evidence.hidden),appearance=$('appearanceSection');
    const thresholdVolcanoActive=deEvidenceKey()==='effect';
    appearance?.toggleAttribute('data-threshold-volcano',thresholdVolcanoActive);
    $('volcanoOptions').querySelector('h3').textContent=thresholdVolcanoActive?'Effect-size threshold plot options':'Volcano plot options';
    if(thresholdVolcanoActive){
      placeDEFoldChangeScale('Volcano',true);
      $('volcanoOptions').hidden=false;
      $('volcanoOptions').style.display='block';
      $('dataColorControls').hidden=false;
      $('deSemanticColorControls').hidden=false;
      $('selectedDataColorControl').hidden=false;
      $('colorScaleControl').hidden=true;
    }
    if(evidence)evidence.hidden=!evidenceActive;
    appearance?.toggleAttribute('data-de-evidence',evidenceActive);
    if(wasEvidence||evidenceActive){
      state.deEvidenceFigure=null;state.figure=null;state.plotEventsBound=false;
      state.tracePointRows=[];state.rowPointMap=new Map();
      Plotly.purge('plot');
    }
    if(evidenceActive){
      configureKeggSidebar();
      if(appearance)appearance.hidden=false;
      const plotType=$('plotType');
      if(plotType.value!=='__de_evidence__'){
        state.preEvidencePlotType=plotType.value;
        if(![...plotType.options].some(option=>option.value==='__de_evidence__')){
          const option=new Option('DE evidence','__de_evidence__');option.hidden=true;plotType.add(option);
        }
        plotType.value='__de_evidence__';
      }
      for(const id of ['plot','specializedViewSection','specializedPlotStack'])$(id).hidden=true;
      $('plotEmptyState').hidden=false;
      $('plotEmptyState').querySelector('span').textContent='See the guidance and options in section 1.';
      $('genericPreviewHead').hidden=false;
      $('analysisModeHint').hidden=true;
      $('appearanceSectionSummary').textContent='2. Appearance';
      for(const id of ['plotTitleControls','axisTitleInputs','axisTitleToggle','axisSpacingControls','themeControl','plotBackgroundControl','showGridControl','showLegendControl','viewPlotCode'])$(id).hidden=false;
      $('axisTitleInputs').classList.remove('has-z-axis');
      for(const id of ['xTitle','yTitle'])$(id).value='';
      $('dragMode').closest('.toolbar-drag-control').hidden=false;
      document.querySelector('.main-panel')?.classList.remove('plot-large','plot-circos','plot-volcano','plot-genome');
      $('plot').style.cursor='';
      for(const control of document.querySelectorAll('.plot-toolbar button, #dragMode'))control.disabled=true;
      for(const option of $('exportFormat').options){option.disabled=false;option.hidden=false;}
      const exportNote=$('publicationExportPanel')?.querySelector('.export-title p');
      if(exportNote?.dataset.original)exportNote.textContent=exportNote.dataset.original;
      rebuildSpecializedFrames();
      requestAnimationFrame(fitLinkedSheetToViewport);
      return;
    }
    if(wasEvidence){
      if($('plotType').value==='__de_evidence__')$('plotType').value=state.preEvidencePlotType;
      $('plotEmptyState').querySelector('span').textContent='Click 1. Analysis / visualization and choose the plot or analysis you want to inspect.';
    }
    const selected=selectedAnalysisValues(),none=!selected.length,generic=!none&&selected.every(genericAnalysisValue),stack=$('specializedPlotStack');
    if(!generic)restoreFunctionalPrimaryControls();
    ['plotTitleControls','axisSpacingControls','plotBackgroundControl'].forEach(id=>{const control=$(id);if(control)control.hidden=false;});
    // Generic visualizations now use their verified automatic variable mapping.
    // Keep the legacy controls in the document for the renderer, but never show
    // the redundant variable-search, drag-role, or auto-assign panel.
    $('genericDataControls').hidden=true;$('genericPlotSection').hidden=true;$('plot').hidden=!generic;if($('plotEmptyState'))$('plotEmptyState').hidden=!none;
    // The same toolbar stays visible for specialized plots; only generic-variable
    // controls and generic data-colour controls are removed.
    $('genericPreviewHead').hidden=false;
    if($('dataColorControls'))$('dataColorControls').hidden=!generic;
    if($('specializedLabelControl'))$('specializedLabelControl').hidden=true;
    if($('specializedGridControl'))$('specializedGridControl').hidden=true;
    if($('specializedPlotColorControls'))$('specializedPlotColorControls').hidden=generic||none||pcaAnalysisSelected()||/enrichment_(?:circos|gene_term_chord)_interactive/.test(specializedFilename());
    if($('specializedPcaColorControls')&&!pcaAnalysisSelected()){$('specializedPcaColorControls').hidden=true;$('specializedPcaColorList')?.replaceChildren();}
    if($('specializedNetworkColorControls'))$('specializedNetworkColorControls').hidden=true;
    // Specialized figures use their own primary/secondary and gradient controls.
    // Hide only the generic plotting controls whose roles do not map to a
    // finalized scientific figure; typography and specialized colors stay live.
    const genericOnlyControls=['theme','barOrientation','showGrid','foldChangeScale','aggregation','colorScale','networkLayout','networkEdges','pointSize','opacity','showLegend','showLabels'];
    genericOnlyControls.forEach(id=>{const el=$(id);if(!el)return;const target=el.closest('label')||el;target.hidden=!generic;});
    if(specializedFilename()==='string_ppi_gene_network_interactive.html')$('aggregationControl').hidden=true;
    if($('axisTitleInputs'))$('axisTitleInputs').hidden=none;
    if($('axisTitleToggle'))$('axisTitleToggle').hidden=none;
    if($('showLabelsControl'))$('showLabelsControl').hidden=!generic;
    if($('selectionInfoControls'))$('selectionInfoControls').hidden=true;
    if($('specializedColorScaleControl'))$('specializedColorScaleControl').hidden=false;
    ['volcanoOptions','histogramOptions','violinOptions','circosOptions','genomeRegionOptions'].forEach(id=>{const el=$(id);if(el)el.hidden=!generic;});
    if($('viewPlotCode'))$('viewPlotCode').hidden=none;
    if(stack){stack.hidden=generic||none;if(!generic&&!none){rebuildSpecializedFrames();}else if(none){stack.replaceChildren();stack.dataset.selection='';}}
    document.querySelectorAll('.plot-toolbar button').forEach(button=>button.disabled=none);
    if($('dragMode'))$('dragMode').disabled=none;
    if(none){try{Plotly.purge('plot');}catch(_err){}state.figure=null;state.plotEventsBound=false;}
    const hint=$('analysisModeHint');if(hint){const message=none&&moduleName!=='combined'?'No plot is selected. Click this list and choose the result you want to inspect.':'';hint.textContent=message;hint.hidden=!message;}
    if(generic||none){if($('specializedViewSection'))$('specializedViewSection').hidden=true;const appearance=$('appearanceSectionSummary');if(appearance)appearance.textContent='2. Appearance';if(none){const guide=$('plotGuide');if(guide)guide.textContent='Choose a plot or analysis in section 1. Nothing is drawn automatically.';}else safeStudioResize();}
    else{configureSpecializedView();specializedGuide();updateSpecializedCapabilityControls();}
    if(!generic&&!none)suppressGenericAppearanceControlsForSpecialized();
    updateDELFCDIsplayControl();
    renderModuleRenameControls();
    configureKeggSidebar();
    configureEnrichmentTermControls();
    if(generic){updateRelevantControls();const exports=$('exportFormat');if(exports)for(const option of exports.options){option.hidden=false;option.disabled=false;}const note=$('publicationExportPanel')?.querySelector('.export-title p');if(note?.dataset.original)note.textContent=note.dataset.original;}
    requestAnimationFrame(fitLinkedSheetToViewport);
  }
  function usableNetworkTable(table){
    if(!table)return false;
    const retained=window.__OFFLINE_STUDIO_DATA__?.tables?.[table.key],columns=retained?.columns||table.columns||[],names=columns.map(column=>typeof column==='string'?column:column.name),source=names.find(name=>/^(source|from|regulator|gene1)$/i.test(name)),target=names.find(name=>/^(target|to|gene2)$/i.test(name));
    if(!source||!target)return false;
    const rows=retained?.rows||(table===state.table?state.rows:null);
    return !Array.isArray(rows)||rows.some(row=>row[source]!==null&&row[source]!==undefined&&String(row[source]).trim()!==''&&row[target]!==null&&row[target]!==undefined&&String(row[target]).trim()!=='');
  }
  function preferredGenericTable(type){
    if(moduleName==='de')return null;
    const name=table=>String(table.sheet_name||table.label||'');
    if(type==='Network'){
      if(usableNetworkTable(state.table))return state.table.key;
      const candidates=state.tables.filter(usableNetworkTable);
      for(const pattern of [/^Network edges$/i,/(?:string|ppi).*edge/i,/network.*edge/i,/edge/i]){
        const match=candidates.find(table=>pattern.test(name(table)));if(match)return match.key;
      }
      return candidates[0]?.key||null;
    }
    if(type==='Line'){
      for(const pattern of [/module.*trend/i,/module.*expression/i]){
        const match=state.tables.find(table=>pattern.test(name(table)));if(match)return match.key;
      }
    }
    return enrichmentResultsTable()?.key||null;
  }
  async function selectTableForGenericPlot(type){
    const contrastChanged=await syncDEContrastTableForPlot();if(contrastChanged)return true;
    if(moduleName==='de'&&$('contrastControls').hidden){
      const table=dePrimaryTable();
      if(table&&($('tableSelect').value!==table.key||state.loadedTableKey!==table.key)){$('tableSelect').value=table.key;await loadTable();return true;}
      return false;
    }
    const target=(functionalOraHistogram()?directionalOraTable()?.key:null)||preferredGenericTable(type);if(target&&($('tableSelect').value!==target||state.loadedTableKey!==target)){$('tableSelect').value=target;await loadTable();return true;}return false;
  }
  async function selectDEEvidenceTable(contrast=''){
    const target=dePrimaryTable(contrast);
    if(!target)return false;
    if(state.contrastTables.includes(target)){
      state.contrastTableKey=target.key;
      if(!state.comparisonScope)$('contrastSelect').value=target.key;
    }
    if($('tableSelect').value===target.key&&state.loadedTableKey===target.key)return false;
    $('tableSelect').value=target.key;
    return loadTable();
  }
  async function showPatternGenes(pattern){
    const id=String(pattern||'').replace(/^Pattern\s+/i,''),target=state.tables.find(table=>/^Expression trend clusters$/i.test(table.sheet_name||''));if(!target)return;
    if(state.loadedTableKey!==target.key){$('tableSelect').value=target.key;await loadTable();}
    const column=state.columns.find(column=>/^(trend_cluster|cluster|pattern)$/i.test(column.name))?.name;if(!column)return;
    showRowSubset(state.rows.flatMap((row,index)=>String(row[column]).replace(/^Pattern\s+/i,'')===id?[index]:[]),'Pattern '+id);
  }
  function deDiagnosticSheetName(){
    if(moduleName!=='de'||!specializedActive())return '';
    return ({
      'pca_interactive.html':'PCA coordinates',
      'sample_pca_3d_interactive.html':'PCA coordinates',
      'sample_expression_distributions_interactive.html':'Sample expression summary',
      'sample_correlation_interactive.html':'Sample correlations',
      'sample_dendrogram_interactive.html':'Sample clustering',
      'source_of_variation_interactive.html':'Source of variation'
    })[specializedFilename()]||'';
  }
  async function selectTableForSpecializedAnalysis(){
    if((selectedAnalysisValues()[0]||'').startsWith('data:text/html')){state.rows=[];state.columns=[];state.selectedRows=new Set();state.rowSubset=null;state.loadedTableKey=null;renderLinkedSpreadsheet();return false;}
    if(deEvidenceKey())return selectDEEvidenceTable();
    if(moduleName==='de'&&specializedFilename()==='fold_change_comparison_interactive.html'){
      const choice=state.foldPairChoice||$('contrastSelect').value, epoch=(state.foldPairEpoch||0)+1;state.foldPairEpoch=epoch;
      await ensureComparisonData();
      if(epoch!==state.foldPairEpoch||specializedFilename()!=='fold_change_comparison_interactive.html'||choice!==(state.foldPairChoice||$('contrastSelect').value))return false;
      const pair=foldComparisonButtons()[Number(String(choice).replace('__fc_pair__:',''))];
      if(!pair)return false;
      const left=window.__OFFLINE_STUDIO_DATA__.tables[pair.left.key].rows;
      const right=new Map(window.__OFFLINE_STUDIO_DATA__.tables[pair.right.key].rows.map(row=>[String(row.gene_id),row]));
      const rows=left.flatMap(row=>{const other=right.get(String(row.gene_id));return other?[{gene_id:row.gene_id,contrast_x:pair.left.contrast,contrast_y:pair.right.contrast,log2FC_x:row.log2FoldChange,padj_x:row.padj,log2FC_y:other.log2FoldChange,padj_y:other.padj}]:[];});
      state.table={key:'fold-pair',rows,sheet_name:'Fold-change comparisons'};state.rows=rows;state.loadedTableKey='fold-pair';
      state.columns=Object.keys(rows[0]||{}).map(name=>({name,kind:/^(log2FC|padj)/.test(name)?'numeric':'categorical'}));
      state.rowSubset=null;state.memberSelection=null;state.selectedRows=new Set();state.rowIndex=new WeakMap();rows.forEach((row,i)=>state.rowIndex.set(row,i));state.sheetColumnOrder=state.columns.map(c=>c.name);
      renderLinkedSpreadsheet();return true;
    }
    const diagnostic=deDiagnosticSheetName();if(diagnostic){const target=state.tables.find(table=>table.sheet_name===diagnostic);if(target){if(state.loadedTableKey!==target.key){$('tableSelect').value=target.key;await loadTable();}return true;}state.rows=[];state.columns=[];state.table={label:diagnostic+' · no saved table',rows:[],columns:[]};state.loadedTableKey=null;state.rowSubset=null;state.memberSelection=null;renderLinkedSpreadsheet();return false;}
    const optional=optionalEnrichmentTable();if(optional){if($('tableSelect').value!==optional.key||state.loadedTableKey!==optional.key){$('tableSelect').value=optional.key;await loadTable();}return true;}
    const filename=specializedFilename(),patterns={
      'enrichment_bar_interactive.html':[/^Enrichment results(?: \d+)?$/i],
      'enrichment_dot_interactive.html':[/^Enrichment results(?: \d+)?$/i],
      'enrichment_rich_factor_interactive.html':[/^Enrichment results(?: \d+)?$/i],
      'enrichment_circos_interactive.html':[/^Enrichment results(?: \d+)?$/i],
      'enrichment_gene_term_chord_interactive.html':[/^Enrichment results(?: \d+)?$/i],
      'kegg_pathway_maps_interactive.html':[/^KEGG matched pathways(?: \d+)?$/i],
      'pathway_gene_term_network_interactive.html':[/^Pathway gene mapping(?: \d+)?$/i],
      'pathway_enrichment_bar_interactive.html':[/^Pathway enrichment(?: \d+)?$/i],
      'pathway_enrichment_dot_interactive.html':[/^Pathway enrichment(?: \d+)?$/i],
      'pathway_enrichment_network_interactive.html':[/^Pathway enrichment(?: \d+)?$/i],
      'string_ppi_gene_network_interactive.html':[/^STRING PPI nodes(?: \d+)?$/i],
      'multi_contrast_enrichment_interactive.html':[/^Multi-contrast enrichment(?: \d+)?$/i],
      'go_annotation_landscape_interactive.html':[/^GO category summary(?: \d+)?$/i,/^GO gene length annotations(?: \d+)?$/i,/^Gene annotations(?: \d+)?$/i],
      'go_cellular_component_interactive.html':[/^Gene annotations(?: \d+)?$/i,/^Selected genes(?: \d+)?$/i,/^GO cellular components(?: \d+)?$/i],
      'module_expression_heatmap_interactive.html':[/^Module expression Z scores(?: \d+)?$/i],
      'module_expression_trends_interactive.html':[/^Module expression trends(?: \d+)?$/i],
      'module_trait_interactive.html':[/^Module trait associations(?: \d+)?$/i],
      'gene_network_interactive.html':[/^Network nodes(?: \d+)?$/i,/^Network edges(?: \d+)?$/i]
    }[filename]||[];
    const preferred=patterns.map(pattern=>state.tables.find(table=>(!comparisonViews().length||comparisonTableMatches(table))&&pattern.test(String(table.sheet_name||table.label||'')))).find(Boolean);
    const target=(filename==='go_annotation_landscape_interactive.html'?preferred:null)||(moduleName==='de'&&filename==='single_gene_expression_interactive.html'&&state.comparisonScope?state.tables.find(table=>table.key===state.allContrastsKey):null)||directionalOraTable()||(companionGseaActive()?enrichmentResultsTable():preferred||(moduleName==='de'?dePrimaryTable():['gsea','ora_directional'].includes(state.table?.origin)?enrichmentResultsTable():null));
    if(target&&($('tableSelect').value!==target.key||state.loadedTableKey!==target.key)){$('tableSelect').value=target.key;await loadTable();return true;}if(filename==='go_cellular_component_interactive.html')establishCellularBaseSubset();return false;
  }
  function configureOraSet(){
    const picker=$('oraSetSelect'), control=$('oraSetControl');
    const views=currentComparisonView()?.ora_views||JSON.parse($('analysisSelect').selectedOptions[0]?.dataset.oraViews||'[]');
    const prior=picker.selectedOptions[0]?.dataset.set;
    picker.replaceChildren(...views.map(([set,label,href])=>{
      const option=new Option(label,href);option.dataset.set=set;return option;
    }));
    const match=[...picker.options].find(option=>option.dataset.set===prior);
    if(match)picker.value=match.value;
    control.hidden=!views.length;
  }
  async function handleAnalysisSelectChange(){
    if(!hasSpecializedWorkspace())return;
    const epoch=(state.analysisChangeEpoch||0)+1;state.analysisChangeEpoch=epoch;
    if(functionalExploreActive()){await resetSelectionForPlotChange();if(epoch===state.analysisChangeEpoch)await renderFunctionalExploration();return;}
    if(specializedFilename()==='gsea_nes_significance_interactive.html')$('showLegend').checked=true;
    leaveKeggContext();updateDEContrastControlVisibility();
    await resetSelectionForPlotChange();if(epoch!==state.analysisChangeEpoch)return;$('sheetBackToResults').hidden=true;
    const genericType=functionalOraHistogram()?'Histogram':genericAnalysisPlotType($('analysisSelect')?.value);if(genericType&&[...$('plotType').options].some(option=>option.value===genericType)){$('plotType').value=genericType;updateSpecialOptions();}
    updateEnrichmentAnalysisMode();
    if(genericType){let loaded;try{loaded=await selectTableForGenericPlot(genericType);}catch(err){if(epoch===state.analysisChangeEpoch)clearGenericPlot('Could not load the selected result table: '+err.message);return;}if(epoch!==state.analysisChangeEpoch)return;if(!loaded)autoAssign();requestAnimationFrame(()=>{if(epoch===state.analysisChangeEpoch&&(functionalOraHistogram()||genericAnalysisPlotType($('analysisSelect')?.value)===genericType)){$('plot').hidden=false;safeStudioResize();}});}
    else await selectTableForSpecializedAnalysis();
    if(epoch!==state.analysisChangeEpoch)return;
    if(deEvidenceKey()){
      const contrast=state.contrastTables.find(table=>table.key===state.contrastTableKey)?.contrast||'';
      $('de-evidence').dispatchEvent(new CustomEvent('viewchange',{detail:{contrast,scope:state.comparisonScope,conditions:expressionComparisonConditions()}}));
    }
    renderLinkedSpreadsheet();
  }
  const FE_VIEWS={leading:'Shared Leading-Edge Genes',gene:'Gene To Term Expression Heatmap',expression:'Term To Gene Expression Heatmap',upset:'Enrichment UpSet',map:'Enrichment Map (Shared Genes)'};
  function functionalExploreKind(){return String($('analysisSelect')?.value||'').startsWith('__functional_explore__:')?$('analysisSelect').value.split(':').pop():'';}
  function functionalExploreActive(){return Boolean(functionalExploreKind());}
  function feData(){if(state.feData)return state.feData;try{state.feData=JSON.parse($('braFunctionalExplorationData')?.textContent||'null')||window.__OFFLINE_STUDIO_DATA__?.functional_exploration||{};}catch(_err){state.feData={};}return state.feData;}
  function feContext(){const rows=feData().comparisons||[];return rows.find(row=>row.contrast===state.comparisonLabel)||rows[0]||{sets:{},diagnostics:{}};}
  function feSource(){if(functionalExploreKind()==='leading')return 'gsea';if(functionalExploreActive())return $('feSource')?.value||'go';return companionGseaActive()?'gsea':decodeURIComponent(selectedAnalysisValues()[0]||'').includes('Integrated database runs/Pathway')?'pathway':'go';}
  function feDirection(){if(feSource()==='gsea')return 'gsea';if(functionalExploreActive())return $('feDirection')?.value||'pooled';const path=decodeURIComponent(selectedAnalysisValues()[0]||'');return path.includes('/higher/')?'higher':path.includes('/lower/')?'lower':'pooled';}
  function feTerms(){return (feContext().sets?.[feSource()]||[]).filter(term=>feSource()==='gsea'||term.direction===feDirection());}
  function feDiagnostics(){
    const context=feContext(),d=context.diagnostics||{},terms=feTerms(),cutoff=context.cutoff||.05,coverage=(d.coverage||[]).find(row=>row.direction===feDirection()),rows=[],add=(stage,status,details,source)=>rows.push({Stage:stage,Status:status,Details:String(details||''),Evidence:source||'Saved result files'});
    if(coverage)add('Identifier Mapping',Number(coverage.mapped_foreground_genes)?'Mapped':'No mapped foreground',`${coverage.mapped_tested_genes} / ${coverage.tested_genes} tested genes mapped; ${coverage.mapped_foreground_genes} / ${coverage.full_foreground_genes} selected genes mapped.`, 'ORA annotation coverage / provenance');
    else add('Identifier Mapping','Not recorded for this route','The saved coverage does not establish a mapping failure.');
    const sizes=d.set_sizes||(coverage?.annotation_terms!==undefined?{annotation_terms:coverage.annotation_terms,below_minimum:coverage.below_minimum,above_maximum:coverage.above_maximum,no_background_overlap:coverage.no_background_overlap,eligible_terms:coverage.eligible_terms,minimum:coverage.minimum_set_size,maximum:coverage.maximum_set_size,source:'Saved ORA coverage'}:null);
    if(sizes)add('Set-Size Filtering','Recorded',`${sizes.annotation_terms} annotation terms: ${sizes.below_minimum} below ${sizes.minimum}, ${sizes.above_maximum} above ${sizes.maximum}, ${sizes.no_background_overlap} without background genes; ${sizes.eligible_terms} eligible.`,sizes.source);
    else if(coverage)add('Set-Size Filtering','Partly recorded',`${coverage.eligible_terms} eligible terms; allowed size ${coverage.minimum_set_size}–${coverage.maximum_set_size}. Separate excluded counts were not retained for this comparison.`);
    const significant=terms.filter(term=>term.padj!==null&&term.padj<=cutoff).length;
    add('Statistical Support',terms.length?'Completed':'No result table retained',terms.length?`${terms.length} tested terms retained; ${significant} meet adjusted p ≤ ${cutoff}. Zero supported terms does not mean that mapping or testing failed.`:'No saved term table was found for this route. The cause is unknown unless another recorded stage explains it.');
    const mapping=d.mapping||{};
    if(['failed','not_attempted'].includes(mapping.status))add('GO Ancestor Propagation',mapping.status,mapping.reason||'No more detailed reason was retained.','GO mapping provenance');
    else if(Number(mapping.propagated_mappings)>0||mapping.status==='completed')add('GO Ancestor Propagation','Completed',`${mapping.direct_mappings} direct annotation pairs; ${mapping.propagated_mappings} added ancestor pairs. ${d.mapping_policy||'Check the saved method policy.'} A historical “unavailable” capability probe does not override completed output.`, 'GO mapping provenance / GO propagated mapping worksheet');
    for(const item of d.external||[])if(!['complete','completed','success'].includes(String(item.status).toLowerCase()))add(item.module||'External Service',item.status||'Not recorded',item.message||'No detailed error retained.');
    for(const item of d.capabilities||[])if(/unavailable|disabled/.test(item.status||'')&&item.feature!=='GO ancestor propagation')add(item.feature,item.status,item.reason,'Saved knowledge-mining capability table');
    const expression=feData().expression||{};add('Expression Matrix',expression.values?.length?'Retained':'Missing',`${expression.values?.length||0} saved genes × ${expression.samples?.length||0} samples. Genes outside this retained matrix cannot be reconstructed by the viewer.`,expression.source);
    return rows;
  }
  function feRefreshDiagnostics(){
    const node=$('feDiagnostics');if(!node)return;
    const rows=feDiagnostics(),paragraphs=rows.filter(row=>!['Weighted enrichment','Bayesian enrichment','Multi-omics aggregation','External AI interpretation','Network/topology-aware enrichment'].includes(row.Stage)).map(row=>{
      let text=row.Details;
      if(row.Stage==='Statistical Support')text=text.split('. ')[0]+'.';
      if(row.Stage==='GO Ancestor Propagation'&&row.Status==='Completed')text=text.split('. ')[0]+'. Primary ORA uses direct annotations.';
      if(row.Stage==='Expression Matrix')text=text.split('. ')[0]+'.';
      return `<p style="margin:10px 0"><strong>${esc(row.Stage)} · ${esc(row.Status)}</strong><br>${esc(text)}</p>`;
    });
    node.innerHTML=paragraphs.join('');
  }
  function feGeneMode(){return functionalExploreKind()==='gene';}
  function feGeneRows(){
    const d=feContext().de||{},annotations=state.memberAnnotations||window.__OFFLINE_STUDIO_DATA__?.member_annotations||{},columns=d.columns||[];
    return (d.rows||[]).map(values=>{const row=Object.fromEntries(columns.map((name,i)=>[name,values[i]])),a=annotations[row.gene_id]||{};return {gene_id:row.gene_id,product:a.function||a.product||'',gene:a.gene||'',start:a.start||'',end:a.end||'',strand:a.strand||'',...row};});
  }
  function feLoadDeTable(){
    const key='__fe_de__:'+feContext().contrast;if(state.loadedTableKey===key)return;
    const rows=feGeneRows(),names=rows.length?Object.keys(rows[0]):['gene_id'],columns=names.map(name=>({name,kind:rows.some(row=>typeof row[name]==='number')?'numeric':'categorical'}));
    state.loadedTableKey=key;state.rows=rows;state.columns=columns;state.table={key,label:'DE Genes',rows,columns};state.sheetColumnOrder=names;state.rowIndex=new WeakMap();rows.forEach((row,i)=>state.rowIndex.set(row,i));state.rowSubset=null;state.memberSelection=null;state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;state.sheetPage=0;state.sheetSort=null;state.sheetSortDirection=1;$('sheetSearch').value='';
    const profiles=new Set((feData().expression?.values||[]).map(row=>row[0])),current=state.feAnchor;
    state.feAnchor=rows.some(row=>row.gene_id===current)?current:rows.find(row=>profiles.has(row.gene_id))?.gene_id||rows[0]?.gene_id||'';
    const index=rows.findIndex(row=>row.gene_id===state.feAnchor);if(index>=0){state.selectedRows=new Set([index]);state.activeRow=index;state.sheetSelectionAnchor=index;}
    renderLinkedSpreadsheet(index>=0?index:null);$('linkedSheetTitle').textContent='DE Genes · '+comparisonCaption(feContext().contrast);
  }
  function feSelectGene(gene,{reveal=true}={}){
    if(!gene)return;state.lastPlotDataClickAt=Date.now();suppressPlotDeselect();state.feAnchor=gene;
    state.enrichmentTermDisplay={mode:'auto',termIds:[]};state.feSignature='';
    const index=state.rows.findIndex(row=>row.gene_id===gene);state.memberSelection=null;state.rowSubset=null;state.selectedRows=new Set(index>=0?[index]:[]);state.activeRow=index>=0?index:null;state.sheetSelectionAnchor=state.activeRow;renderLinkedSpreadsheet(reveal&&index>=0?index:null);
    void renderFunctionalExploration();
  }
  function initFunctionalExplorer(){
    if(!['combined','enrichment'].includes(moduleName)||!$('analysisSelect')||$('feControls'))return;
    const style=document.createElement('style');style.textContent='#feControls[hidden]{display:none!important}#feControls:not([hidden]){display:grid;gap:9px}';document.head.append(style);
    const group=document.createElement('optgroup');group.label='Enrichment Exploration';for(const [key,label]of Object.entries(FE_VIEWS))group.append(new Option(label,'__functional_explore__:'+key));$('analysisSelect').append(group);
    const controls=document.createElement('div');controls.id='feControls';controls.className='special-options';controls.hidden=true;controls.innerHTML='<h3>Exploration Data</h3><label id="feSourceControl">Gene Sets<select id="feSource"><option value="go">GO ORA</option><option value="pathway">KEGG / Pathway ORA</option><option value="gsea">GSEA Leading Edges</option></select></label><label id="feDirectionControl">ORA Gene Set<select id="feDirection"><option value="pooled">Both Directions</option><option value="higher">Upregulated Genes</option><option value="lower">Downregulated Genes</option></select></label><label id="feGeneLimitControl">Genes Displayed<input id="feGeneLimit" type="number" min="5" max="60" value="30"></label><label id="feOverlapControl">Minimum Jaccard Similarity<input id="feOverlap" type="number" min="0" max="1" step="0.05" value="0.1"></label><p id="feViewNote" class="hint" role="status"></p>';
    const evidence=document.createElement('details');evidence.id='feEvidence';evidence.innerHTML='<summary>Run Evidence / Empty-Result Explanation</summary><div id="feDiagnostics" style="font-size:12px;overflow-wrap:anywhere"></div>';
    $('analysisSelect').after(controls,evidence);
    for(const id of ['feSource','feDirection','feGeneLimit','feOverlap'])$(id).addEventListener('change',()=>{state.feSignature='';state.enrichmentTermDisplay={mode:'auto',termIds:[]};void renderFunctionalExploration();});
    feRefreshDiagnostics();
  }
  function feConfigure(){
    syncPlotLabelDefaults();
    const active=functionalExploreActive(),kind=functionalExploreKind();if($('feControls'))$('feControls').hidden=!active||kind==='diagnostics';feRefreshDiagnostics();if(!active)return;if(!state.feLegendInitialized){$('showLegend').checked=true;state.feLegendInitialized=true;}
    const source=feSource(),context=feContext();$('contrastControls').hidden=false;$('contrastSelect').innerHTML=(feData().comparisons||[]).map(row=>`<option value="${esc(row.contrast)}">${esc(comparisonCaption(row.contrast))}</option>`).join('');$('contrastSelect').value=context.contrast;$('contrastSelect').disabled=(feData().comparisons||[]).length<2;$('contrastSelect').title=comparisonCaption(context.contrast||'');
    for(const id of ['specializedPlotStack','specializedViewSection','genericDataControls','genericPlotSection','analysisModeHint','specializedPlotColorControls','specializedNetworkColorControls','specializedPcaColorControls','functionalPrimaryControls'])if($(id))$(id).hidden=true;
    $('plot').hidden=kind==='diagnostics';$('plotEmptyState').hidden=kind!=='diagnostics';$('genericPreviewHead').hidden=false;
    for(const id of ['dataColorControls','themeControl','plotBackgroundControl','showLegendControl','showLabelsControl','axisSpacingControls','colorScaleControl','viewPlotCode'])if($(id))$(id).hidden=false;
    for(const id of ['volcanoOptions','histogramOptions','violinOptions','circosOptions','genomeRegionOptions','axisTitleInputs','axisTitleToggle'])if($(id))$(id).hidden=true;
    $('feSourceControl').hidden=kind==='leading';$('feDirectionControl').hidden=source==='gsea';$('feGeneLimitControl').hidden=!['expression','gene'].includes(kind);$('feOverlapControl').hidden=kind!=='map';$('showLabelsControl').hidden=kind!=='map';$('showLegendControl').hidden=kind==='upset';$('dataColorControls').hidden=kind!=='upset';$('colorScaleControl').hidden=kind==='upset';
    document.querySelectorAll('.plot-toolbar button, #dragMode').forEach(button=>button.disabled=kind==='diagnostics');
    const terms=feTerms(),limit=['expression','gene'].includes(kind)?12:kind==='upset'?8:kind==='map'?18:16,signature=JSON.stringify([context.contrast,source,feDirection(),kind,kind==='gene'?state.feAnchor:'']);
    if(state.feSignature!==signature){state.feSignature=signature;state.enrichmentTermDisplay={mode:'auto',termIds:[]};state.enrichmentTermCatalog=terms.map(t=>({...t,significance:t.padj===null?'Not available':t.padj<=(context.cutoff||.05)?'Significant':'Not significant'}));state.enrichmentAutoTermIds=terms.filter(t=>t.genes.length&&(kind!=='gene'||t.genes.includes(state.feAnchor))).slice(0,Math.min(10,limit)).map(t=>t.id);state.enrichmentTermPage=0;}
    state.enrichmentTermLimit=limit;state.enrichmentTermCutoff=context.cutoff||.05;
    const section=$('enrichmentTermSection');section.hidden=kind==='diagnostics';if(kind!=='diagnostics'){document.querySelectorAll('input[name="enrichmentTermMode"]').forEach(input=>input.checked=input.value===state.enrichmentTermDisplay.mode);renderEnrichmentTermSelector();}
    feUpdateGuide();
    if($('appearanceSectionSummary'))$('appearanceSectionSummary').textContent='3. Appearance';
  }
  function feUpdateGuide(){
    const guides={
      leading:['Pairwise intersections of the saved GSEA leading-edge gene sets. Diagonal cells show each term’s own leading-edge size.','Identify terms driven by the same core genes. Click a cell to inspect the exact shared genes; these counts are descriptive.'],
      gene:['The selected DE gene and related saved member profiles, with gene-wise Z scores across samples and term memberships alongside.','Select a gene in the DE sheet to inspect its associated enriched terms and expression pattern. Compare samples within each gene; Z scores do not compare absolute abundance between genes.'],
      expression:['Expression profiles of genes belonging to the selected enrichment terms, alongside a gene–term membership matrix. Colors show gene-wise Z scores.','Find shared member genes and compare their expression patterns across samples. Select terms in the sidebar; click a gene or membership column to inspect its linked records.'],
      upset:['Exclusive gene intersections across the selected enrichment terms. Bars count genes; filled matrix dots identify the included terms.','Distinguish shared from term-specific gene groups. Click a bar or matrix column to inspect the exact genes in that intersection.'],
      map:['Enrichment terms connected by shared genes at the chosen Jaccard threshold. Node size shows member-gene count; color shows −log₁₀ adjusted p.','Find related or redundant biological themes and inspect the genes connecting them. This descriptive map does not establish regulatory relationships or perform a network-aware enrichment test.']
    },guide=guides[functionalExploreKind()],node=$('plotGuide');
    if(node&&guide)node.innerHTML=`<p><strong>What it shows</strong><span>${esc(guide[0])}</span></p><p><strong>What to learn</strong><span>${esc(guide[1])}</span></p>`;
    if($('feViewNote'))$('feViewNote').hidden=functionalExploreKind()==='map';
  }
  function feResultTable(){
    const source=feSource(),direction=feDirection(),label=(source==='pathway'?'Pathway':'GO')+' '+({pooled:'ORA',higher:'ORA (upregulated genes)',lower:'ORA (downregulated genes)'})[direction],same=t=>!t.comparison?feContext().contrast===feData().comparisons?.[0]?.contrast:t.comparison===feContext().contrast;
    return state.tables.find(t=>same(t)&&(source==='gsea'?t.origin==='gsea':t.origin==='ora_directional'&&t.label===label))||state.tables.find(t=>same(t)&&(source==='pathway'?/^Pathway enrichment$/i.test(t.sheet_name||''):/^Enrichment results$/i.test(t.sheet_name||'')));
  }
  function feWrap(text,width=32){const words=String(text||'').split(/\s+/),lines=[''];for(const word of words){const i=lines.length-1;if(lines[i]&&lines[i].length+word.length+1>width)lines.push(word);else lines[i]+=(lines[i]?' ':'')+word;}return lines.map(esc).join('<br>');}
  function feSelection(genes,label,term=''){return {genes:[...genes],label,term_id:term};}
  function fePayload(genes,label,term=''){return ['FE_SELECTION',[...genes],label,term];}
  function feExpression(terms,layout,geometry){
    const expression=feData().expression||{},members=new Map();for(const term of terms)for(const gene of term.genes){if(!members.has(gene))members.set(gene,[]);members.get(gene).push(term);}
    if(feGeneMode()&&state.feAnchor&&!members.has(state.feAnchor))members.set(state.feAnchor,[]);
    const values=new Map((expression.values||[]).map(([id,...value])=>[id,value])),all=[...members.keys()].sort((a,b)=>(a===state.feAnchor&&feGeneMode()?-1:b===state.feAnchor&&feGeneMode()?1:0)||members.get(b).length-members.get(a).length||a.localeCompare(b)),available=all.filter(gene=>values.has(gene)&&values.get(gene).every(Number.isFinite)),limit=Math.max(5,Math.min(60,Number($('feGeneLimit').value)||30)),genes=available.slice(0,limit),samples=expression.samples||[];
    $('feViewNote').textContent=`Showing ${genes.length} of ${available.length} genes with saved expression (${all.length-available.length} members lack a retained profile). Full selected-term memberships remain available by clicking their membership column. Expression source: ${expression.source||'not retained'}.`;
    if(!genes.length||samples.length<2)return {message:'The selected terms have no complete retained expression profiles. This is missing saved expression, not evidence of zero expression.'};
    const z=genes.map(gene=>{const v=values.get(gene),mean=v.reduce((a,b)=>a+b,0)/v.length,sd=Math.sqrt(v.reduce((a,b)=>a+(b-mean)**2,0)/Math.max(1,v.length-1));return v.map(x=>sd?(x-mean)/sd:0);});
    const fraction=terms.length?Math.max(.55,Math.min(.75,samples.length/(samples.length+terms.length*.8))):.94,y=genes.map(esc),memberships=genes.map(gene=>terms.map(term=>term.genes.includes(gene)?1:0));
    Object.assign(layout,{margin:{...layout.margin,l:145,b:100},xaxis:{domain:[0,fraction],tickangle:-90,tickfont:{size:11},showgrid:false,zeroline:false},xaxis2:{domain:[fraction+.04,1],tickvals:terms.map(t=>t.id),ticktext:terms.map(t=>esc(t.id)),tickangle:-90,tickfont:{size:10},showgrid:false,zeroline:false},yaxis:{autorange:'reversed',tickvals:genes.map(esc),ticktext:genes.map(gene=>gene===state.feAnchor&&feGeneMode()?'<b>'+esc(gene)+'</b>':esc(gene)),tickfont:{size:Math.max(8,Math.min(12,($('plot').clientHeight-180)/genes.length-1))},showgrid:false,ticks:''}});
    const data=[{type:'heatmap',x:samples,y,z,zmid:0,colorscale:$('colorScale').value,showscale:$('showLegend').checked,colorbar:{...geometry.bar,title:{text:'Gene-Wise Z Score',side:'right'}},customdata:genes.map(gene=>samples.map(()=>fePayload([gene],gene))),hovertemplate:'%{y}<br>%{x}<br>Z score: %{z:.3f}<extra></extra>'},{type:'heatmap',xaxis:'x2',x:terms.map(t=>t.id),y,z:memberships,zmin:0,zmax:1,colorscale:[[0,'#f3f5f3'],[1,'#405c4e']],showscale:false,xgap:1,ygap:1,customdata:genes.map(gene=>terms.map(term=>fePayload(term.genes,term.label,term.id))),hovertemplate:'%{y}<br>%{customdata[2]}<br>Membership: %{z}<extra></extra>'}];return {data:terms.length?data:data.slice(0,1),genes};
  }
  function feLeading(terms,layout,geometry){
    const sets=terms.map(t=>new Set(t.genes)),z=terms.map((_t,i)=>terms.map((_s,j)=>[...sets[i]].filter(gene=>sets[j].has(gene)).length)),ticks=terms.map(t=>t.id);
    layout.margin={...layout.margin,l:Math.min(350,$('plot').clientWidth*.32),b:100};layout.xaxis={tickvals:ticks,ticktext:terms.map(t=>esc(t.id)),tickangle:-90,tickfont:{size:11},showgrid:false,ticks:''};layout.yaxis={tickvals:ticks,ticktext:terms.map(t=>feWrap(t.label,34)),autorange:'reversed',showgrid:false,ticks:'',tickfont:{size:11}};
    $('feViewNote').textContent='Each off-diagonal cell counts genes shared by two saved leading edges. The diagonal is each term’s own leading-edge size. Counts are descriptive and have no new p-value.';
    return {data:[{type:'heatmap',x:ticks,y:ticks,z,colorscale:$('colorScale').value,showscale:$('showLegend').checked,colorbar:{...geometry.bar,title:{text:'Shared Leading-Edge Genes',side:'right'}},customdata:terms.map((a,i)=>terms.map((b,j)=>fePayload([...sets[i]].filter(gene=>sets[j].has(gene)),a.label+' ∩ '+b.label))),hovertemplate:'%{customdata[2]}<br>%{z} shared genes<extra></extra>'}]};
  }
  function feUpSet(terms,layout){
    const all=new Set(terms.flatMap(t=>t.genes)),sets=terms.map(t=>new Set(t.genes)),groups=new Map();for(const gene of all){const mask=sets.map(s=>s.has(gene)?1:0).join('');if(!groups.has(mask))groups.set(mask,[]);groups.get(mask).push(gene);}const groupsSorted=[...groups].sort((a,b)=>b[1].length-a[1].length||a[0].localeCompare(b[0])),shown=groupsSorted.slice(0,24),x=shown.map((_,i)=>i+1),data=[];
    data.push({type:'bar',x,y:shown.map(([,genes])=>genes.length),text:shown.map(([,genes])=>genes.length),textposition:'outside',cliponaxis:false,marker:{color:$('generalDataColor')?.value||'#2f8f83'},customdata:shown.map(([mask,genes])=>fePayload(genes,terms.filter((_t,i)=>mask[i]==='1').map(t=>t.label).join(' ∩ ')+' · exclusive intersection')),hovertemplate:'%{y} genes<extra></extra>',showlegend:false});
    shown.forEach(([mask,genes],j)=>{const active=terms.flatMap((_t,i)=>mask[i]==='1'?[i]:[]);if(active.length>1)data.push({type:'scatter',mode:'lines',x:[j+1,j+1],y:[Math.min(...active),Math.max(...active)],xaxis:'x2',yaxis:'y2',line:{color:'#385448',width:2},hoverinfo:'skip',showlegend:false});data.push({type:'scatter',mode:'markers',x:terms.map(()=>j+1),y:terms.map((_,i)=>i),xaxis:'x2',yaxis:'y2',marker:{size:terms.map((_,i)=>mask[i]==='1'?10:5),color:terms.map((_,i)=>mask[i]==='1'?'#385448':'#dce4df')},customdata:terms.map(()=>fePayload(genes,'Exclusive intersection · '+genes.length+' genes')),hovertemplate:'%{customdata[2]}<extra></extra>',showlegend:false});});
    layout.margin={...layout.margin,l:Math.min(340,$('plot').clientWidth*.36),r:30,b:32};layout.xaxis={tickvals:x,showticklabels:false,showgrid:false,zeroline:false,range:[.4,shown.length+.6],showline:true,linecolor:'#000000',linewidth:2.2};layout.xaxis2={...layout.xaxis,anchor:'y2',domain:[0,1]};layout.yaxis={domain:[.52,1],title:{text:'Genes In Exclusive Intersection'},range:[0,Math.max(1,...shown.map(([,genes])=>genes.length))*1.13],showgrid:false,zeroline:false,showline:true,linecolor:'#000000',linewidth:2.2,ticks:'outside',tickcolor:'#000000',tickwidth:1.5};layout.yaxis2={domain:[0,.43],autorange:'reversed',tickvals:terms.map((_,i)=>i),ticktext:terms.map(t=>feWrap(t.label,40)),tickfont:{size:11},showgrid:false,zeroline:false,ticks:'outside',showline:true,linecolor:'#000000',linewidth:2.2,tickcolor:'#000000',tickwidth:1.5};
    $('feViewNote').textContent=`Showing ${shown.length} of ${groupsSorted.length} exclusive intersections across ${terms.length} terms and ${all.size} genes. Bars are exact memberships among the selected terms; omitted intersections are not merged.`;
    return {data};
  }
  function feMap(terms,layout,geometry){
    const n=terms.length,sets=terms.map(t=>new Set(t.genes)),edges=[],nodes=terms.map((term,i)=>({x:.5+.4*Math.cos(i*2*Math.PI/n),y:.5+.4*Math.sin(i*2*Math.PI/n)})),threshold=Math.max(0,Math.min(1,Number($('feOverlap').value)||0));
    for(let i=0;i<n;i++)for(let j=i+1;j<n;j++){const shared=[...sets[i]].filter(gene=>sets[j].has(gene)),union=sets[i].size+sets[j].size-shared.length,similarity=union?shared.length/union:0;if(shared.length&&similarity>=threshold)edges.push({i,j,similarity,genes:shared});}
    for(let k=0;k<220;k++){const force=nodes.map(()=>({x:0,y:0}));for(let i=0;i<n;i++)for(let j=i+1;j<n;j++){const dx=nodes[i].x-nodes[j].x,dy=nodes[i].y-nodes[j].y,d2=Math.max(.004,dx*dx+dy*dy),v=.00025/d2;force[i].x+=dx*v;force[i].y+=dy*v;force[j].x-=dx*v;force[j].y-=dy*v;}for(const e of edges){const dx=nodes[e.j].x-nodes[e.i].x,dy=nodes[e.j].y-nodes[e.i].y;force[e.i].x+=dx*.012;force[e.i].y+=dy*.012;force[e.j].x-=dx*.012;force[e.j].y-=dy*.012;}nodes.forEach((node,i)=>{node.x=Math.max(.08,Math.min(.92,node.x+force[i].x+(.5-node.x)*.0005));node.y=Math.max(.08,Math.min(.92,node.y+force[i].y+(.5-node.y)*.0005));});}
    const data=edges.map(e=>({type:'scatter',mode:'lines',x:[nodes[e.i].x,nodes[e.j].x],y:[nodes[e.i].y,nodes[e.j].y],line:{width:1+e.similarity*3,color:'#adb9b2'},customdata:[fePayload(e.genes,terms[e.i].label+' ∩ '+terms[e.j].label),fePayload(e.genes,terms[e.i].label+' ∩ '+terms[e.j].label)],hovertemplate:'%{customdata[2]}<extra></extra>',showlegend:false})),counts=terms.map(t=>t.genes.length),size=c=>8+20*Math.sqrt(c/Math.max(1,...counts)),height=$('plot').clientHeight,width=$('plot').clientWidth,paperWidth=width-48,center=(geometry.bar.x*width+7-24)/paperWidth,domain=Math.max(.55,center-70/paperWidth);
    data.push({type:'scatter',mode:$('showLabels').checked?'markers+text':'markers',x:nodes.map(p=>p.x),y:nodes.map(p=>p.y),text:terms.map(t=>feWrap(t.label,27)),textposition:nodes.map(p=>p.y>.5?'top center':'bottom center'),textfont:{size:10},marker:{size:counts.map(size),color:terms.map(t=>t.padj===null?0:-Math.log10(Math.max(1e-300,t.padj))),colorscale:$('colorScale').value,showscale:$('showLegend').checked,colorbar:{...geometry.bar,len:.43,y:.34,title:{text:'−log₁₀ Adjusted p',side:'right'}},line:{color:'#ffffff',width:.7}},customdata:terms.map(t=>fePayload(t.genes,t.label,t.id)),hovertext:terms.map(t=>esc(t.label)+'<br>'+t.genes.length+' mapped genes<br>Adjusted p: '+(t.padj===null?'Not retained':Number(t.padj).toPrecision(3))),hoverinfo:'text',showlegend:false});
    const key=[...new Set([Math.min(...counts),Math.round((Math.min(...counts)+Math.max(...counts))/2),Math.max(...counts)])];data.push({type:'scatter',mode:'markers+text',cliponaxis:false,xaxis:'x2',yaxis:'y2',x:key.map(()=>0),y:key.map((_,i)=>key.length-i),marker:{size:key.map(size),color:'#b7c3bd'},text:key.map(String),textposition:'bottom center',textfont:{size:11},hoverinfo:'skip',showlegend:false,visible:$('showLegend').checked});
    Object.assign(layout,{margin:{l:24,r:24,t:24,b:24,autoexpand:false},xaxis:{domain:[0,$('showLegend').checked?domain:1],range:[-.12,1.12],visible:false},yaxis:{range:[-.1,1.1],visible:false},xaxis2:{domain:[center-.5/paperWidth,center+.5/paperWidth],range:[-.5,.5],visible:false},yaxis2:{domain:[.75,.97],range:[0,key.length+1],visible:false},annotations:[{xref:'paper',yref:'paper',x:center,y:1,xanchor:'center',yanchor:'top',text:'Mapped Genes',showarrow:false,visible:$('showLegend').checked,font:{size:12}}]});
    $('feViewNote').textContent='';
    return {data};
  }
  function renderFunctionalExploration(){
    if(!functionalExploreActive())return Promise.resolve();
    state.feRenderRequest=(state.feRenderRequest||0)+1;
    // Invalidate a pending table response or plot callback immediately.
    state.feEpoch=(state.feEpoch||0)+1;
    if(state.feRenderTask)return state.feRenderTask;
    state.feRenderTask=Promise.resolve().then(async()=>{
      try{
        while(functionalExploreActive()){
          const request=state.feRenderRequest;
          try{await renderFunctionalExplorationOnce();}
          catch(error){if(functionalExploreActive()&&request===state.feRenderRequest)throw error;}
          if(request===state.feRenderRequest)break;
        }
      }finally{state.feRenderTask=null;}
    });
    return state.feRenderTask;
  }
  async function renderFunctionalExplorationOnce(){
    if(!functionalExploreActive())return;if(feGeneMode())feLoadDeTable();const epoch=(state.feEpoch||0)+1;state.feEpoch=epoch;feConfigure();const kind=functionalExploreKind(),context=feContext();
    const target=feGeneMode()?null:feResultTable();if(target&&state.loadedTableKey!==target.key){const settings=['showLegend','showLabels','colorScale','generalDataColor'].map(id=>({id,value:$(id).value,checked:$(id).checked}));state.feLoading=true;try{$('tableSelect').value=target.key;await loadTable({isCurrent:()=>functionalExploreActive()&&state.feEpoch===epoch});}finally{state.feLoading=false;for(const item of settings){$(item.id).value=item.value;$(item.id).checked=item.checked;}}if(!functionalExploreActive()||state.feEpoch!==epoch)return;feConfigure();}
    const ids=new Set(state.enrichmentTermDisplay.mode==='manual'?state.enrichmentTermDisplay.termIds:state.enrichmentAutoTermIds),terms=feTerms().filter(t=>ids.has(t.id)),graph=$('plot'),geometry=compactGradientGeometry(graph),font=graphFont(),layout={autosize:true,height:graph.clientHeight,margin:{l:90,r:geometry.right,t:$('plotTitle').value?55:24,b:80},font,paper_bgcolor:$('plotBackgroundColor').value,plot_bgcolor:$('plotBackgroundColor').value,title:{text:esc($('plotTitle').value),x:0,xanchor:'left'},xaxis:{showline:true,linecolor:'#000000',linewidth:1.4,showgrid:false,zeroline:false},yaxis:{showline:true,linecolor:'#000000',linewidth:1.4,showgrid:false,zeroline:false},showlegend:false,hoverlabel:{bgcolor:'#ffffff',bordercolor:'#7d9084',font:{color:'#202b24'}},dragmode:$('dragMode').value,uirevision:state.feSignature};
    layout.meta={bra_functional_exploration:kind,bra_contrast:context.contrast,bra_source:feSource(),bra_direction:feDirection(),bra_terms:terms.map(t=>t.id)};
    if(!terms.length&&!feGeneMode()){Plotly.purge(graph);state.figure=null;state.memberSelection=null;state.rowSubset={indices:[],label:'No terms selected'};renderLinkedSpreadsheet();graph.hidden=true;$('plotEmptyState').hidden=false;$('plotEmptyState').querySelector('span').textContent=feTerms().length?'No terms are selected. Choose Automatic or select terms in the sidebar.':'No saved term results for this route. See Run Evidence for the recorded stage and cause.';return;}
    const figure=kind==='leading'?feLeading(terms,layout,geometry):['expression','gene'].includes(kind)?feExpression(terms,layout,geometry):kind==='upset'?feUpSet(terms,layout):feMap(terms,layout,geometry);
    if(figure.message){Plotly.purge(graph);state.figure=null;graph.hidden=true;$('plotEmptyState').hidden=false;$('plotEmptyState').querySelector('span').textContent=figure.message;return;}
    graph.hidden=false;$('plotEmptyState').hidden=true;$('plotMessage').textContent='';applyGenericTypographyCss();titleCasePlotLabels(layout,figure.data);state.figure={data:figure.data,layout};state.tracePointRows=[];state.rowPointMap=new Map();state.plotEventsBound=false;
    await Plotly.react(graph,figure.data,layout,{responsive:true,displayModeBar:false,displaylogo:false,scrollZoom:true});if(!functionalExploreActive()||state.feEpoch!==epoch)return;
    graph.removeAllListeners?.('plotly_click');graph.on('plotly_click',event=>{if(!functionalExploreActive())return;const value=event.points?.[0]?.customdata;if(value?.[0]==='FE_SELECTION'){state.lastPlotDataClickAt=Date.now();suppressPlotDeselect();state.feSelectionVersion=(state.feSelectionVersion||0)+1;if(feGeneMode()){if(value[1].length===1)feSelectGene(value[1][0]);else{const wanted=new Set(value[1]);showRowSubset(state.rows.flatMap((row,i)=>wanted.has(row.gene_id)?[i]:[]),value[2]);}}else showSpecializedMembers(feSelection(value[1],value[2],value[3]));}});
    feBindAxisLabels(graph);
    const idColumn=state.columns.find(c=>/^(ID|term_id|pathway)$/i.test(c.name))?.name;if(idColumn&&!feGeneMode()&&!state.memberSelection){state.rowSubset={indices:state.rows.flatMap((row,i)=>ids.has(String(row[idColumn]))?[i]:[]),label:'Displayed Enrichment Terms'};state.selectedRows=new Set();state.activeRow=null;state.sheetSelectionAnchor=null;renderLinkedSpreadsheet();}
  }
  function fePlotCode(){
    const mode=$('plotCodeMode').value,kind=functionalExploreKind(),renderer={leading:feLeading,gene:feExpression,expression:feExpression,upset:feUpSet,map:feMap}[kind];
    $('plotCodeText').textContent=mode==='analysis'?(state.analysisSource||'No analysis source was retained.'):mode==='actual'?(renderer?.toString()||'This view shows recorded diagnostics.'):'# Draw the cached exploration figure; no enrichment analysis is recalculated.\nimport json\nimport plotly.graph_objects as go\nfig = go.Figure(json.loads('+JSON.stringify(JSON.stringify(state.figure||{}))+'))\nfig.show()';
    $('plotCodeStatus').textContent=mode==='analysis'?'Original analysis source; the exploration viewer uses saved outputs.':mode==='actual'?'Actual saved-data drawing function.':'Cached Plotly drawing recipe for the current selection.';
  }
  async function feResize(graph){
    if(graph.__feResizing||!graph._fullLayout)return;const w=graph.clientWidth,h=graph.clientHeight;if(graph._fullLayout.width===w&&Math.abs(graph._fullLayout.height-h)<2)return;
    graph.__feResizing=true;try{
      const geometry=compactGradientGeometry(graph),kind=graph.layout.meta?.bra_functional_exploration,update={width:w,height:h},bar={...geometry.bar};
      if(kind==='map'){const paperWidth=w-48,center=(bar.x*w+7-24)/paperWidth;Object.assign(update,{'xaxis.domain':[0,$('showLegend').checked?Math.max(.55,center-70/paperWidth):1],'xaxis2.domain':[center-.5/paperWidth,center+.5/paperWidth],'annotations[0].x':center});Object.assign(bar,{len:.43,y:.34});}else if(kind!=='upset')update['margin.r']=geometry.right;
      await Plotly.relayout(graph,update);for(let i=0;i<graph.data.length;i++){const trace=graph.data[i];if(trace.type==='heatmap'&&trace.showscale!==false)await Plotly.restyle(graph,{colorbar:{...trace.colorbar,...bar}},[i]);else if(trace.marker?.showscale)await Plotly.restyle(graph,{'marker.colorbar':{...trace.marker.colorbar,...bar}},[i]);}
      if(state.figure){state.figure.layout.width=w;state.figure.layout.height=h;}
    }finally{graph.__feResizing=false;}
  }
  function feBindAxisLabels(graph){
    if(!functionalExploreActive())return;
    for(const text of graph.querySelectorAll('.xtick text,.x2tick text,.ytick text,.y2tick text')){text.style.cursor='pointer';text.style.pointerEvents='all';text.parentElement.style.pointerEvents='all';text.setAttribute('role','button');text.setAttribute('tabindex','0');}
    if(graph.__feAxisEmitter!==graph._ev){graph.__feAxisEmitter=graph._ev;graph.on('plotly_afterplot',()=>{if(functionalExploreActive())feBindAxisLabels(graph);});}
    if(graph.__feAxisDomBound)return;graph.__feAxisDomBound=true;
    const select=event=>{
      if(!functionalExploreActive()||event.type==='keydown'&&!['Enter',' '].includes(event.key))return;
      const text=event.target?.closest?.('.xtick text,.x2tick text,.ytick text,.y2tick text');if(!text)return;
      const label=text.textContent.trim(),ids=new Set(graph.layout.meta?.bra_terms||[]),term=feTerms().find(t=>ids.has(t.id)&&(t.id===label||t.label.replace(/\s/g,'')===label.replace(/\s/g,''))),gene=['expression','gene'].includes(functionalExploreKind())&&graph.data[0]?.y?.find(gene=>gene===label);
      if(!term&&!gene)return;event.preventDefault();event.stopPropagation();state.lastPlotDataClickAt=Date.now();suppressPlotDeselect();if(feGeneMode()){if(gene)feSelectGene(gene);else{const wanted=new Set(term.genes);showRowSubset(state.rows.flatMap((row,i)=>wanted.has(row.gene_id)?[i]:[]),term.label);}return;}showSpecializedMembers(feSelection(gene?[gene]:term.genes,gene||term.label,term?.id||''));
    };
    graph.addEventListener('click',select);graph.addEventListener('keydown',select);
  }

  async function init(){
    initFunctionalExplorer();
    if(typeof setupDeEvidence==='function')await setupDeEvidence(showDEEvidenceFigure,selectDEEvidenceTable,deEvidenceKey,(genes,anchor,ordered=false)=>{
      const next=new Set(genes);if(state.deHighlightAnchor===anchor&&state.deDownstreamGenes?.size===next.size&&[...next].every(gene=>state.deDownstreamGenes.has(gene)))return;state.deHighlightAnchor=anchor;
      if(state.deDownstreamGenes?.size||next.size){
        state.deDownstreamGenes=next;

        const focus=anchor&&state.rows.findIndex(row=>String(row.gene_id)===anchor);
        if(next.size)$('sheetSearch').value='';
        renderLinkedSpreadsheet(Number.isInteger(focus)&&focus>=0?focus:null);
      }
    },transformLog2Effect,foldScaleLabel,genomeGeneArrow,thresholdVolcano);
    populatePlotTypes();updateTypographySummary();updateAxisSpacingLabels();
    // Keep Appearance expanded on every first open; only the sidebar itself
    // scrolls, so expanding it never creates a second page-level scrollbar.
    if($('appearanceSection'))$('appearanceSection').open=true;
    const offlineStore=window.__OFFLINE_STUDIO_DATA__?.__liveComparisonCache?null:window.__OFFLINE_STUDIO_DATA__;
    const meta=offlineStore?{tables:offlineStore.meta,member_annotations:offlineStore.member_annotations||{}}:await (await fetch('/api/meta')).json();
    state.liveDEEvidence=meta.de_evidence||null;state.tables=Array.isArray(meta.tables)?meta.tables:[];state.memberAnnotations=meta.member_annotations||offlineStore?.member_annotations||{};state.analysisSource=offlineStore?.analysis_source||'';if(meta.functional_exploration)state.feData=meta.functional_exploration;feRefreshDiagnostics();
    $('tableSelect').innerHTML=state.tables.map(t=>`<option value="${esc(t.key)}">${esc(t.label)}</option>`).join('');
    if(moduleName==='enrichment'){const label=document.querySelector('label[for="tableSelect"]');if(label)label.textContent='GO analysis results · Enrichment results';$('tableSelect').disabled=true;const hint=document.querySelector('.topbar-hint');if(hint)hint.remove();}
    if(moduleName==='network'){const label=document.querySelector('label[for="tableSelect"]');if(label)label.textContent='PPI / network result sheet';const hint=document.querySelector('.topbar-hint');if(hint)hint.remove();const back=$('sheetBackToResults');if(back)back.textContent='Back to network results';}
    if(moduleName==='combined'){const label=document.querySelector('label[for="tableSelect"]');if(label)label.textContent='Combined analysis result sheet';$('tableSelect').disabled=false;const hint=document.querySelector('.topbar-hint');if(hint)hint.remove();}
    if(!state.tables.length){$('dataSummary').textContent='No result tables were embedded in this report. Re-run the analysis to regenerate the interactive HTML after the Excel workbook is created.';return;}
    setupDEContrastControls();
    if(moduleName==='de'&&state.contrastTables.length>=2){state.contrastTableKey=state.contrastTables[0].key;$('contrastSelect').value=state.contrastTableKey;$('tableSelect').value=state.contrastTableKey;}
    await loadTable();
    const initialGeneric=genericAnalysisPlotType($('analysisSelect')?.value);if(initialGeneric&&[...$('plotType').options].some(option=>option.value===initialGeneric)){$('plotType').value=initialGeneric;updateSpecialOptions();await selectTableForGenericPlot(initialGeneric);}
    updateEnrichmentAnalysisMode();
  }
  function activeSheetViewRows() {
    const selection=state.memberSelection;
    if(!selection)return {kind:'primary',rows:orderedSheetIndices()};
    const query=$('sheetSearch').value.trim().toLowerCase();
    if(selection.termRows)return {kind:'terms',rows:binaryCutRows(selection).rows};
    return {kind:'members',rows:memberGenesForSearch(selection,selection.genes||[],query)};
  }
  function renderActiveSheetView(kind,focusOffset=null) {
    if(kind==='members')return renderMemberSpreadsheet();
    if(kind==='terms'){if(Number.isInteger(focusOffset))state.memberSelection.focusRowOffset=focusOffset;return renderBinaryCutSpreadsheet(state.memberSelection);}
    return renderLinkedSpreadsheet();
  }
  function jumpToSheetRow() {
    const view=activeSheetViewRows(),rows=view.rows,requested=Math.trunc(Number($('sheetJumpRow').value));
    if(!Number.isInteger(requested)||requested<1||requested>rows.length){$('sheetPageSummary').textContent=`Enter a row from 1 to ${rows.length.toLocaleString()}.`;return;}
    if(view.kind==='members'){const pageSize=sheetPageSizeFor(rows.length);state.sheetPage=Math.floor((requested-1)/pageSize);state.memberSelection.focusGene=rows[requested-1];renderActiveSheetView(view.kind);return;}
    if(view.kind==='terms'){state.sheetPage=Math.floor((requested-1)/sheetPageSizeFor(rows.length));renderActiveSheetView(view.kind,requested-1);return;}
    selectSpreadsheetRows([rows[requested-1]],{reveal:true,focusPlot:true});
  }
  function jumpToSheetPage() {
    const view=activeSheetViewRows(),pageSize=sheetPageSizeFor(view.rows.length),pages=Math.max(1,Math.ceil(view.rows.length/pageSize)),requested=Math.trunc(Number($('sheetJumpPage').value));
    if(!Number.isInteger(requested)||requested<1||requested>pages){$('sheetPageSummary').textContent=`Enter a page from 1 to ${pages}.`;return;}
    state.sheetPage=requested-1;renderActiveSheetView(view.kind);
  }
  document.querySelectorAll('.role').forEach(el=>{el.addEventListener('dragover',e=>e.preventDefault());el.addEventListener('drop',e=>{e.preventDefault();setRole(el.dataset.role,e.dataTransfer.getData('text/plain'));});el.addEventListener('click',()=>{if(state.selectedVariable)setRole(el.dataset.role,state.selectedVariable);else setRole(el.dataset.role,null);});});
  let renderTimer=null;const scheduleRender=()=>{clearTimeout(renderTimer);renderTimer=setTimeout(renderPlot,180);};
  ['theme','plotBackgroundColor','barOrientation','aggregation','colorScale','networkLayout','networkEdges','pointSize','opacity','showGrid','showLegend','showLabels','plotTitle','volcanoLfcCutoff','volcanoPCutoff','volcanoMinSize','volcanoMaxSize','volcanoLabelCount','volcanoCounts','volcanoConnectors','histogramBins','histogramStatisticColor','histogramFitColor','boxOverlayColor','circosPCutoff','circosSigOnly','circosFreeCamera','genomeRegionGeneCount','genomeRegionAutoScale','genomeRegionGuideLines'].forEach(id=>{const el=$(id);if(el)el.addEventListener('input',()=>{if(id==='barOrientation'&&['enrichment','combined'].includes(moduleName)){const titles=defaultAxisTitles('Bar'),defaults=[prettyAxisName(state.roles.x),prettyAxisName(state.roles.y),''];['xTitle','yTitle'].forEach((key,i)=>{if(defaults.includes($(key).value))$(key).value=titles[i];});}return id==='showLegend'&&specializedActive()?sendSpecializedAppearance():scheduleRender();});});
  $('functionalHistogramMetric').addEventListener('change',()=>{applyDefaultAxisTitles('Histogram');renderPlot();});
  $('histogramFitColor')?.addEventListener('change',scheduleRender);
  if($('showBoxStatistics'))$('showBoxStatistics').addEventListener('change',renderPlot);
  ['showHistogramStatisticsOnPlot','showHistogramFit','histogramFitFamily'].forEach(id=>$(id)?.addEventListener('change',renderPlot));
  if($('showAxisTitles'))$('showAxisTitles').addEventListener('input',()=>specializedActive()?sendSpecializedAppearance():scheduleRender());
  ['xTitle','yTitle','zTitle','y2Title'].forEach(id=>{const el=$(id);if(el)el.addEventListener('input',()=>{if(specializedActive()){rememberSpecializedAxisTitles();sendSpecializedAppearance();}else scheduleRender();});});
  $('showLegend')?.addEventListener('change',()=>{if(specializedActive())sendSpecializedAppearance();});
  $('legendLayout').addEventListener('change',()=>{state.specializedLegendPositions?.delete(currentSpecializedFrame()?.dataset?.src||'');if(specializedActive())sendSpecializedAppearance();else renderPlot();});
  $('dragMode').addEventListener('change',()=>specializedActive()?sendSpecializedCommand($('dragMode').value):setDragMode($('dragMode').value));
  if($('genomeRegionAutoScale'))$('genomeRegionAutoScale').addEventListener('change',()=>{if($('genomeRegionAutoScale').checked)state.genomeRegionYRange=null;});
  const violinAll=$('violinContigAll'),violinNone=$('violinContigNone');if(violinAll)violinAll.addEventListener('click',()=>setAllContigs('Violin',true));if(violinNone)violinNone.addEventListener('click',()=>setAllContigs('Violin',false));
  const histAll=$('histogramContigAll'),histNone=$('histogramContigNone'),circosAll=$('circosContigAll'),circosNone=$('circosContigNone'),genomeAll=$('genomeRegionContigAll'),genomeNone=$('genomeRegionContigNone');if(histAll)histAll.addEventListener('click',()=>setAllContigs('Histogram',true));if(histNone)histNone.addEventListener('click',()=>setAllContigs('Histogram',false));if(circosAll)circosAll.addEventListener('click',()=>setAllContigs('Circos',true));if(circosNone)circosNone.addEventListener('click',()=>setAllContigs('Circos',false));if(genomeAll)genomeAll.addEventListener('click',()=>setAllContigs('Genome region',true));if(genomeNone)genomeNone.addEventListener('click',()=>setAllContigs('Genome region',false));
  $('de-evidence-heatmap')?.addEventListener('change',updateDEContrastControlVisibility);
  $('foldChangeScale').addEventListener('change',()=>{state.genomeRegionYRange=null;if(deEvidenceKey()!=='effect')applyDefaultAxisTitles($('plotType').value);renderPlot();});
  $('deLfcDisplay').addEventListener('change',()=>{renderLinkedSpreadsheet();if(specializedActive())sendSpecializedAppearance();else{applyDELFCRoles($('plotType').value);applyDefaultAxisTitles($('plotType').value);renderPlot();}});
  if($('analysisSelect'))$('analysisSelect').addEventListener('change',()=>{configureOraSet();handleAnalysisSelectChange();});$('oraSetSelect').addEventListener('change',handleAnalysisSelectChange);if($('specializedViewSelect'))$('specializedViewSelect').addEventListener('change',async()=>{await resetSelectionForPlotChange();sendSpecializedView();setTimeout(sendSpecializedAppearance,40);});
  document.querySelectorAll('input[name="enrichmentTermMode"]').forEach(input=>input.addEventListener('change',()=>{if(!input.checked)return;state.enrichmentTermDisplay={...state.enrichmentTermDisplay,mode:input.value==='manual'?'manual':'auto'};state.enrichmentTermPage=0;renderEnrichmentTermSelector();applyEnrichmentTermDisplay();}));
  ['enrichmentTermSearch','enrichmentTermSignificance','enrichmentTermOntology','enrichmentTermSort'].forEach(id=>{const element=$(id);if(element)element.addEventListener(id==='enrichmentTermSearch'?'input':'change',()=>{state.enrichmentTermPage=0;renderEnrichmentTermSelector();});});
  if($('enrichmentTermAutomaticSet'))$('enrichmentTermAutomaticSet').addEventListener('click',()=>{state.enrichmentTermDisplay={mode:'manual',termIds:[...state.enrichmentAutoTermIds]};state.enrichmentTermPage=0;configureEnrichmentTermControls();applyEnrichmentTermDisplay();});
  if($('enrichmentTermClear'))$('enrichmentTermClear').addEventListener('click',()=>{state.enrichmentTermDisplay={mode:'manual',termIds:[]};state.enrichmentTermPage=0;configureEnrichmentTermControls();applyEnrichmentTermDisplay();});
  if($('enrichmentTermPrevious'))$('enrichmentTermPrevious').addEventListener('click',()=>{state.enrichmentTermPage=Math.max(0,state.enrichmentTermPage-1);renderEnrichmentTermSelector();});
  if($('enrichmentTermNext'))$('enrichmentTermNext').addEventListener('click',()=>{state.enrichmentTermPage+=1;renderEnrichmentTermSelector();});
  if($('pcaMode'))$('pcaMode').addEventListener('change',async()=>{if(!pcaAnalysisSelected())return;await resetSelectionForPlotChange();updateEnrichmentAnalysisMode();specializedGuide();});
  $('plotType').addEventListener('change',async()=>{leaveKeggContext();await resetSelectionForPlotChange();updateSpecialOptions();const changed=await syncDEContrastTableForPlot();if(!changed)autoAssign();renderModuleRenameControls();});
  for(const id of ['foldConcordantColor', 'foldDiscordantColor', 'foldOneContrastColor', 'foldNotSignificantColor'])$(id).addEventListener('input',sendSpecializedAppearance);
  for(const id of ['specializedPrimaryColor','specializedSecondaryColor','specializedTertiaryColor','specializedColorScale'])$(id)?.addEventListener('input',()=>{state.specializedColorsEdited=true;if(specializedFilename()==='de_venn_interactive.html'){const index=['specializedPrimaryColor','specializedSecondaryColor','specializedTertiaryColor'].indexOf(id),table=selectedVennTables()[index];if(table)state.vennSetColors.set(table.contrast,$(id).value);}},{capture:true});
  async function handleContrastSelection(){
    if(functionalExploreActive()){
      const next=$('contrastSelect').value;if(state.feContrastPending===next)return;state.feContrastPending=next;
      try{state.comparisonLabel=next;await renderFunctionalExploration();}finally{if(state.feContrastPending===next)state.feContrastPending=null;}return;
    }
    const signature=JSON.stringify([$('analysisSelect').value,$('contrastSelect').value]);if(state.contrastPendingChoice===signature)return;
    state.contrastPendingChoice=signature;const epoch=(state.contrastChangeEpoch||0)+1;state.contrastChangeEpoch=epoch;
    const current=()=>epoch===state.contrastChangeEpoch&&signature===JSON.stringify([$('analysisSelect').value,$('contrastSelect').value]);
    let failed=false;try{if(specializedFilename()==='de_upset_interactive.html')state.upsetComparisonChoice=$('contrastSelect').value;if(moduleName==='de'&&specializedFilename()==='fold_change_comparison_interactive.html'){state.foldPairChoice=$('contrastSelect').value;}else if(moduleName==='de'&&specializedFilename()==='de_venn_interactive.html'){state.vennSubsetChoice=$('contrastSelect').value;}else if(moduleName==='de'){state.comparisonScope=comparisonScope($('contrastSelect').value)?$('contrastSelect').value:'';if(!state.comparisonScope)state.contrastTableKey=$('contrastSelect').value;}else state.comparisonLabel=$('contrastSelect').value;if(moduleName==='de'&&specializedActive()){updateDEContrastControlVisibility();const keep=specializedFilename()==='single_gene_expression_interactive.html'?[...state.selectedRows].map(index=>String(state.rows[index]?.gene_id||'')):[];await selectTableForSpecializedAnalysis();if(!current())return;if(keep.length){const wanted=new Set(keep);selectSpreadsheetRows(state.rows.flatMap((row,index)=>wanted.has(String(row.gene_id))?[index]:[]),{reveal:true,focusPlot:false,syncSpecialized:false});}await sendSpecializedContrast();postDEAnnotationsToSpecialized();sendSpecializedAppearance();return;}if(moduleName==='de'&&deEvidenceKey()){updateDEContrastControlVisibility();await selectDEEvidenceTable();if(!current())return;$('de-evidence').dispatchEvent(new CustomEvent('viewchange',{detail:{contrast:state.contrastTables.find(table=>table.key===state.contrastTableKey)?.contrast||'',scope:state.comparisonScope,conditions:expressionComparisonConditions(),preserveGene:true}}));return;}configureOraSet();await handleAnalysisSelectChange();await sendSpecializedContrast();}catch(error){failed=true;throw error;}finally{if(epoch===state.contrastChangeEpoch){state.contrastPendingChoice=null;if(!failed&&current())state.contrastAppliedChoice=signature;}}
  }
  for(const event of ['input','change'])$('contrastSelect').addEventListener(event,()=>{void handleContrastSelection().catch(error=>{$('plotMessage').textContent='Could not change comparison: '+String(error.message||error);});});
  function bindPaneSplitter(splitter,onMove){let active=false;splitter.addEventListener('pointerdown',event=>{if(window.matchMedia('(max-width:1000px)').matches)return;active=true;splitter.classList.add('dragging');splitter.setPointerCapture(event.pointerId);event.preventDefault();});splitter.addEventListener('pointermove',event=>{if(!active)return;onMove(event);safeStudioResize();});const stop=()=>{active=false;splitter.classList.remove('dragging');safeStudioResize();};splitter.addEventListener('pointerup',stop);splitter.addEventListener('pointercancel',stop);}
  bindPaneSplitter($('sidebarSplitter'),event=>{const workspace=document.querySelector('.workspace'),rect=workspace.getBoundingClientRect();const width=Math.max(260,Math.min(520,event.clientX-rect.left));workspace.style.setProperty('--sidebar-width',width+'px');});
  $('sidebarSplitter').addEventListener('dblclick',()=>document.querySelector('.workspace').style.setProperty('--sidebar-width','330px'));
  bindPaneSplitter($('plotSheetSplitter'),event=>{const panel=document.querySelector('.main-panel'),rect=panel.getBoundingClientRect();const width=Math.max(620,Math.min(rect.width-348,event.clientX-rect.left));panel.style.setProperty('--plot-width',width+'px');try{localStorage.setItem('bra_plot_width',String(width));}catch(_err){}});
  $('plotSheetSplitter').addEventListener('dblclick',()=>{document.querySelector('.main-panel').style.setProperty('--plot-width','760px');try{localStorage.removeItem('bra_plot_width');}catch(_err){}});
  try{const saved=Number(localStorage.getItem('bra_plot_width'));if(Number.isFinite(saved)&&saved>=620)document.querySelector('.main-panel').style.setProperty('--plot-width',Math.min(saved,1200)+'px');}catch(_err){}
  $('cellularFilterMode').addEventListener('change',sendCellularFilter);
  $('tableSelect').addEventListener('change',async()=>{leaveKeggContext();await resetSelectionForPlotChange({renderTable:false});const matching=state.contrastTables.find(t=>t.key===$('tableSelect').value);if(matching){state.contrastTableKey=matching.key;$('contrastSelect').value=matching.key;}await loadTable();});$('rowLimit').addEventListener('change',async()=>{await resetSelectionForPlotChange({renderTable:false});await loadTable();});$('variableSearch').addEventListener('input',e=>renderVariables(e.target.value));$('autoAssign').addEventListener('click',autoAssign);$('clearRoles').addEventListener('click',clearRoles);$('resetView').addEventListener('click',()=>specializedActive()?sendSpecializedCommand('reset'):resetPlotView());$('toolbarZoomIn').addEventListener('click',()=>specializedActive()?sendSpecializedCommand('zoomIn'):zoomCurrentPlot(.72));$('toolbarZoomOut').addEventListener('click',()=>specializedActive()?sendSpecializedCommand('zoomOut'):zoomCurrentPlot(1.38));$('toolbarDownload').addEventListener('click',downloadCurrentPlot);if($('openData'))$('openData').addEventListener('click',()=>$('dataDialog').showModal());if($('closeData'))$('closeData').addEventListener('click',()=>$('dataDialog').close());
  $('viewPlotCode').addEventListener('click',openPlotCodeDialog);$('closePlotCode').addEventListener('click',()=>$('plotCodeDialog').close());$('plotCodeMode').addEventListener('change',updatePlotCodeView);$('copyPlotCode').addEventListener('click',async()=>{const text=$('plotCodeText').textContent||'';try{await navigator.clipboard.writeText(text);$('plotCodeStatus').textContent='Code copied to clipboard.';}catch(_err){const area=document.createElement('textarea');area.value=text;document.body.appendChild(area);area.select();document.execCommand('copy');area.remove();$('plotCodeStatus').textContent='Code copied to clipboard.';}});
  window.addEventListener('resize',()=>requestAnimationFrame(fitLinkedSheetToViewport));window.addEventListener('scroll',()=>requestAnimationFrame(fitLinkedSheetToViewport),{passive:true});requestAnimationFrame(fitLinkedSheetToViewport);
  $('sheetBackToResults').addEventListener('click',restoreEnrichmentResults);
  window.addEventListener('message',event=>{
    const payload=event?.data;if(!payload)return;const activeSource=(specializedActive()||deEvidenceKey()==='effect')&&currentSpecializedFrame()?.contentWindow===event.source;
    if(payload.type==='bra-specialized-samples'){if(!activeSource||!deDiagnosticSheetName()||!Array.isArray(payload.samples))return;const wanted=new Set(payload.samples.map(String)),sample=state.columns.find(c=>/^sample_id$/i.test(c.name))?.name;if(sample){const hits=state.rows.flatMap((row,i)=>wanted.has(String(row[sample]))?[i]:[]);if(hits.length)selectSpreadsheetRows(hits,{reveal:true,focusPlot:false,syncSpecialized:false});}return;}
    if(['bra-ma-appearance-applied','bra-specialized-appearance-applied'].includes(payload.type)&&activeSource){currentSpecializedFrame().removeAttribute('data-ma-pending');return;}
    if(payload.type==='bra-enrichment-term-catalog'&&activeSource){handleEnrichmentTermCatalog(payload);return;}
    if(payload.type==='bra-visible-terms'&&activeSource){handleVisibleEnrichmentTerms(payload,event.source).catch(error=>setEnrichmentTermStatus(`Linked enrichment terms could not be loaded: ${error.message}`,true));return;}
    if(payload.type==='bra-enrichment-term-error'&&activeSource){setEnrichmentTermStatus(String(payload.message||'The selected terms could not be displayed.'),true);return;}
    if(payload.type==='bra-semantic-methods-ready'&&activeSource){configureSemanticMethodControl(payload);sendSemanticMethod();return;}
    if(payload.type==='bra-binary-cut-table'&&activeSource&&currentSpecializedFrame()?.__braCapabilities?.binaryCut&&Array.isArray(payload.rows)){state.memberSelection={label:String(payload.label||'Native cluster assignments'),termRows:payload.rows.filter(row=>row&&typeof row==='object')};state.sheetPage=0;$('sheetSearch').value='';renderLinkedSpreadsheet();return;}
    if(payload.type==='bra-specialized-figure-dirty'){const frame=currentSpecializedFrames().find(item=>item.contentWindow===event.source);if(!frame)return;frame.__braFigureJson='';if(frame===currentSpecializedFrame()&&$('plotCodeDialog')?.open&&$('plotCodeMode')?.value!=='analysis')requestSpecializedFigureCode();return;}
    if(payload.type==='bra-pattern-selection'){const frame=currentSpecializedFrame();if(frame?.contentWindow!==event.source||specializedFilename()!=='expression_trend_clusters_interactive.html')return;void showPatternGenes(payload.pattern);return;}
    if(payload.type==='bra-specialized-figure'){const frame=currentSpecializedFrames().find(item=>item.contentWindow===event.source);if(!frame)return;const requestId=Number(payload.requestId)||0;if(requestId&&requestId<Number(frame.__braCodeRequest||0))return;if(typeof payload.figure==='string'&&payload.figure)frame.__braFigureJson=payload.figure;if(frame===currentSpecializedFrame()&&$('plotCodeDialog')?.open&&$('plotCodeMode')?.value!=='analysis')updatePlotCodeView({refresh:false});return;}
    if(payload.type==='bra-specialized-native-code'){const frame=currentSpecializedFrames().find(item=>item.contentWindow===event.source),code=payload.code,id=payload.requestId;if(!frame?.__braCapabilities?.nativeRCode||!Number.isSafeInteger(id)||id<0||(id&&id!==frame.__braCodeRequest)||!code||!['BP','MF','CC'].includes(code.ontology)||!['clusters','heatmap','dendrogram'].includes(code.view)||!['rendererSource','recipe'].every(key=>typeof code[key]==='string'&&code[key].length<=200000))return;frame.__braNativeCode=code;if(frame===currentSpecializedFrame()&&$('plotCodeDialog')?.open&&$('plotCodeMode')?.value!=='analysis')updatePlotCodeView({refresh:false});return;}
    if(payload.type==='bra-cellular-filter-state'){handleCellularFilterState(payload,event.source);return;}
    if(payload.type==='bra-specialized-selection'){if(!activeSource)return;showSpecializedMembers(payload,event.source);return;}
    if(payload.type==='bra-specialized-legend-position'){const frame=currentSpecializedFrames().find(item=>item.contentWindow===event.source);if(frame&&Number.isFinite(payload.position?.x)&&Number.isFinite(payload.position?.y)){state.specializedLegendPositions=state.specializedLegendPositions||new Map();state.specializedLegendPositions.set(frame.dataset.src,payload.position);}return;}
    if(payload.type==='bra-specialized-clear-selection'){if(!activeSource)return;if(state.memberSelection||(state.rowSubset&&!state.rowSubset.specializedVisibleTerms)||state.selectedRows.size)restoreOverallResults();$('plotMessage').textContent=state.specializedVisibleTerms?'Returned to the displayed enrichment terms.':'Returned to the complete linked result sheet.';return;}
    if(payload.type==='bra-specialized-ready'||payload.type==='bra-specialized-capabilities'){const frame=currentSpecializedFrames().find(item=>item.contentWindow===event.source);if(frame&&payload.capabilities&&typeof payload.capabilities==='object'){frame.__braCapabilities=payload.capabilities;if(payload.capabilities.gseaUnavailable){frame.parentElement?.classList.remove('bra-gsea-frame');frame.parentElement?.classList.add('bra-gsea-unavailable');}}updateSpecializedCapabilityControls();if(payload.type==='bra-specialized-ready'){if(specializedFilename()==='go_cellular_component_interactive.html')sendCellularFilter();configureSpecializedPcaColors(payload);configureSpecializedNetworkColors(payload);void (async()=>{if(!frame)return;postDEAnnotationsToSpecialized(frame);sendSpecializedAppearance();await sendSpecializedContrast(frame);sendSpecializedView();sendSpecializedAppearance();if(!frame.__braCapabilities?.maAppearanceCommit)setTimeout(()=>frame.removeAttribute('data-ma-pending'),100);})();}}
  });
  let sheetSearchTimer;
  $('sheetSearch').addEventListener('input',()=>{
    clearTimeout(sheetSearchTimer);
    const query=$('sheetSearch').value,rows=state.rows,selection=state.memberSelection;
    sheetSearchTimer=setTimeout(()=>{
      if($('sheetSearch').value!==query||state.rows!==rows||state.memberSelection!==selection)return;
      state.sheetPage=0;renderLinkedSpreadsheet();
    },120);
  });$('sheetPageSize').addEventListener('change',()=>{updateSheetPageSizeControls();state.sheetPage=0;renderLinkedSpreadsheet();});$('sheetCustomPageSize').addEventListener('change',()=>{if($('sheetPageSize').value!=='custom')return;state.sheetPage=0;renderLinkedSpreadsheet();});$('sheetCustomPageSize').addEventListener('keydown',e=>{if(e.key==='Enter'&&$('sheetPageSize').value==='custom'){state.sheetPage=0;renderLinkedSpreadsheet();}});updateSheetPageSizeControls();$('sheetPrevious').addEventListener('click',()=>{state.sheetPage=Math.max(0,state.sheetPage-1);renderLinkedSpreadsheet();});$('sheetNext').addEventListener('click',()=>{state.sheetPage+=1;renderLinkedSpreadsheet();});$('sheetJumpRowGo').addEventListener('click',jumpToSheetRow);$('sheetJumpPageGo').addEventListener('click',jumpToSheetPage);$('sheetJumpRow').addEventListener('keydown',e=>{if(e.key==='Enter')jumpToSheetRow();});$('sheetJumpPage').addEventListener('keydown',e=>{if(e.key==='Enter')jumpToSheetPage();});
  const linkedSheet=document.querySelector('.linked-sheet');if(linkedSheet)linkedSheet.addEventListener('click',event=>{if(event.target?.closest?.('tbody tr,thead th,button,input,select,a,label'))return;const selectedMember=$('linkedTable').querySelector('tbody tr.selected-row');if(state.memberSelection&&selectedMember){selectedMember.classList.remove('selected-row');sendSpecializedCommand('clearSelection');$('plotMessage').textContent='Selection cleared; the member list remains open.';return;}if(state.rowSubset||state.selectedRows.size)restoreOverallResults();});
  if($('sheetExportExcel'))$('sheetExportExcel').addEventListener('click',exportLinkedSheetExcel);
  window.addEventListener('message',event=>{
    const payload=event?.data;if(!payload||!['bra-kegg-ready','bra-kegg-state'].includes(payload.type)||!keggSheetActive(event.source))return;
    if(payload.type==='bra-kegg-ready')populateKeggSidebar(payload);else updateKeggSidebar(payload);
    syncKeggSheet(payload,event.source).catch(error=>{if(keggSheetActive(event.source))$('plotMessage').textContent=`KEGG linked sheet unavailable: ${error.message}`;});
  });
  window.addEventListener('message',event=>{const payload=event?.data;if(payload?.type!=='bra-kegg-selection'||!keggSheetActive(event.source))return;if(!state.keggContext||payload.pathway_id!==state.keggContext.pathwayId||payload.contrast!==state.keggContext.contrast)return;applyKeggSheetSelection(payload.gene_ids||[],payload.node_ids||[],Boolean(payload.subset));});
  $('keggSidebarPathway').addEventListener('change',()=>sendKeggControl('open',$('keggSidebarPathway').value));
  $('keggSidebarRegulation').addEventListener('change',()=>applyKeggSheetSelection());
  $('keggSidebarColour').addEventListener('change',()=>sendKeggControl('colour',$('keggSidebarColour').value));
  const sendKeggScale=()=>{updateKeggSidebarLegend();sendKeggControl('scale',$('keggSidebarScale').value);};$('keggSidebarScale').addEventListener('input',sendKeggScale);$('keggSidebarScale').addEventListener('change',sendKeggScale);
  const sendKeggColours=()=>{updateKeggSidebarLegend();sendKeggControl('colors',{down:$('keggSidebarDownColor').value,up:$('keggSidebarUpColor').value});};$('keggSidebarDownColor').addEventListener('input',sendKeggColours);$('keggSidebarUpColor').addEventListener('input',sendKeggColours);updateKeggSidebarLegend();
  $('keggSidebarFindGene').addEventListener('click',()=>sendKeggControl('findGene',$('keggSidebarGene').value));
  $('keggSidebarGene').addEventListener('keydown',event=>{if(event.key==='Enter')$('keggSidebarFindGene').click();});
  if($('goSemanticMethod'))$('goSemanticMethod').addEventListener('change',sendSemanticMethod);
  if($('goSemanticMethodHelp'))$('goSemanticMethodHelp').addEventListener('click',()=>{const panel=$('goSemanticMethodHelpPanel'),button=$('goSemanticMethodHelp');if(!panel||!button)return;panel.hidden=!panel.hidden;button.setAttribute('aria-expanded',String(!panel.hidden));});
  // v40 Circos uses Plotly's native Cartesian pan/zoom. No CSS canvas transform or custom pointer capture is used, so hover/click hit-testing always remains aligned with the visible genes.
  $('circosFreeCamera').addEventListener('change',()=>{if($('plotType').value==='Circos')setDragMode($('circosFreeCamera').checked?'pan':$('dragMode').value);});

  $('resetAppearance').addEventListener('click',resetAppearanceDefaults);$('openTypography').addEventListener('click',openTypographyDialog);$('closeTypography').addEventListener('click',()=>$('typographyDialog').close());$('cancelTypography').addEventListener('click',()=>$('typographyDialog').close());$('applyTypography').addEventListener('click',applyTypography);$('resetTypography').addEventListener('click',()=>setTypographyDraft(defaultTypography()));
  ['fontFamily','fontSize','useThemeFontColor','fontBold','fontItalic','fontUnderline'].forEach(id=>$(id).addEventListener('input',()=>{updateTypographySample();sendSpecializedAppearance();}));$('fontColor').addEventListener('input',()=>{$('useThemeFontColor').checked=false;$('fontColorHex').value=$('fontColor').value;updateTypographySample();});$('fontColorHex').addEventListener('input',()=>{const color=validHexColor($('fontColorHex').value);if(color){$('fontColor').value=color;$('useThemeFontColor').checked=false;}updateTypographySample();});
  ['generalDataColor','upDataColor','downDataColor','nsDataColor','networkNodeColor','networkEdgeColor'].forEach(id=>{const el=$(id);if(el)el.addEventListener('input',scheduleRender);});
  if($('selectedDataColor'))$('selectedDataColor').addEventListener('input',()=>{state.selectedDataColors.set($('plotType')?.value,$('selectedDataColor').value);scheduleRender();});
  const clearTransientSelectionHover=()=>{try{Plotly.Fx.unhover('plot');}catch(_err){}};
  if($('autoSelectionInfo'))$('autoSelectionInfo').addEventListener('change',()=>{if(!$('autoSelectionInfo').checked)clearTransientSelectionHover();if(specializedActive())sendSpecializedAppearance();else if($('autoSelectionInfo').checked)refreshStudioSelectionInfo();else removeStudioSelectionInfo({includeLabel:false});});
  ['yAxisSpace','xAxisSpace','rightAxisSpace','topAxisSpace'].forEach(id=>{
    const range=$(id),number=$(id+'Number');if(!range||!number)return;
    const apply=value=>{range.value=String(Math.max(0,Math.min(Number(range.max),Math.round(Number(value)||0))));updateAxisSpacingLabels();if(specializedActive())sendSpecializedAppearance();else scheduleRender();};
    range.addEventListener('input',()=>apply(range.value));number.addEventListener('input',()=>{if(number.value!=='')apply(number.value);});number.addEventListener('change',()=>apply(number.value));
  });
  ['plotTitle','plotBackgroundColor','fontColor','fontColorHex'].forEach(id=>{const el=$(id);if(el){let last=el.value;const send=()=>{if(el.value===last)return;last=el.value;sendSpecializedAppearance();};el.addEventListener('input',send);el.addEventListener('change',send);}});
  if($('showSpecializedLabels'))$('showSpecializedLabels').addEventListener('change',sendSpecializedAppearance);
  if($('showSpecializedGrid'))$('showSpecializedGrid').addEventListener('change',sendSpecializedAppearance);
  ['specializedPrimaryColor','specializedSecondaryColor','specializedTertiaryColor','specializedColorScale','enrichmentCircosRichFactorColor','enrichmentCircosDownColor','enrichmentCircosUpColor','enrichmentCircosGeneCountColor','enrichmentCircosBPColor','enrichmentCircosMFColor','enrichmentCircosCCColor','geneTermChordTermColor','geneTermChordPalette','geneTermChordSelectionColor'].forEach(id=>{const el=$(id);if(el)el.addEventListener('input',sendSpecializedAppearance);});
  // Publication export controls work in both server and offline reports.
  // Bind defensively so older reports without these controls can still initialize.
  ['exportFormat','paperSize','paperOrientation','dpiMode','customDpi','widthMm','heightMm'].forEach(id=>{const el=$(id);if(!el)return;el.addEventListener('input',()=>{if(id==='paperSize')updatePaperInputs();const customDpi=$('customDpi'),dpiMode=$('dpiMode');if(customDpi&&dpiMode)customDpi.disabled=dpiMode.value!=='custom';if($('paperSize'))updateExportEstimate();});});
  const exportButton=$('exportButton');if(exportButton)exportButton.addEventListener('click',exportPlot);const closeExport=$('closePublicationExport');if(closeExport)closeExport.addEventListener('click',closePublicationExport);const exportName=$('exportName');if(exportName)exportName.addEventListener('input',()=>exportName.dataset.userEdited='1');
  const stopServer=$('stopServer');if(stopServer)stopServer.addEventListener('click',async()=>{await fetch('/api/shutdown',{method:'POST'});const status=$('serverStatus'),exportStatus=$('exportStatus');if(status)status.textContent='Server closing';if(exportStatus)exportStatus.textContent='You may close this browser tab.';});
  let resizeTimer=null;window.addEventListener('resize',()=>{clearTimeout(resizeTimer);resizeTimer=setTimeout(()=>{if(state.figure){safeStudioResize();queueStudioSelectionInfoClamp();}},120);});
  init().catch(err=>{$('dataSummary').textContent='Studio startup failed: '+err.message;});
})();
</script>'''


class StudioHandler(BaseHTTPRequestHandler):
    server_version = "BacterialRNAVisualizationStudio/1.3"

    @property
    def state(self) -> StudioState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))
        sys.stdout.flush()

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        self.state.touch()
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            companion = _companion_analysis_html(self.state.module, self.state.output_dir)
            html = HTML_TEMPLATE.replace("__MODULE__", self.state.module).replace("__TITLE__", MODULE_TITLES[self.state.module])
            specialized_workspace = self.state.module in {"de", "enrichment", "network", "combined"}
            html = html.replace("__SECTION_ONE_TITLE__", "1. Analysis / visualization" if specialized_workspace else "1. Data")
            html = html.replace("__SECTION_ONE_EXTRA__", companion if specialized_workspace else "")
            html = html.replace("__COMPANION_ANALYSES_TOP__", "" if specialized_workspace else companion)
            html = html.replace("__DE_EVIDENCE_PANEL__", "").replace("__DE_EVIDENCE_APPEARANCE__", "").replace("__DE_EVIDENCE_OPTIONS__", "")
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/plotly.min.js":
            self._send(200, py_offline.get_plotlyjs().encode("utf-8"), "application/javascript; charset=utf-8")
            return
        if parsed.path == "/api/meta":
            tables = [self.state.table_metadata(source) for source in self.state.tables]
            if self.state.module in {"enrichment", "combined"} and not hasattr(self.state, "functional_exploration"):
                self.state.functional_exploration = collect_functional_evidence(self.state.output_dir)
            self._json(200, {"module": self.state.module, "title": MODULE_TITLES[self.state.module], "tables": tables, "output_dir": str(self.state.output_dir), "member_annotations": self.state.member_annotations, "functional_exploration": getattr(self.state, "functional_exploration", None), "de_evidence": __import__("de_evidence").report_evidence(self.state.output_dir) if self.state.module == "de" else None})
            return
        if parsed.path == "/api/table":
            query = urllib.parse.parse_qs(parsed.query)
            key = query.get("key", [""])[0]
            try:
                limit = min(MAX_ROWS_HARD, max(1, int(query.get("limit", [str(MAX_ROWS_DEFAULT)])[0])))
            except ValueError:
                limit = MAX_ROWS_DEFAULT
            source = self.state.source(key)
            if not source:
                self._json(404, {"error": "Unknown data table."})
                return
            try:
                frame = read_delimited(source.path, limit + 1, source.sheet_name)
                truncated = len(frame) > limit
                if truncated:
                    frame = frame.iloc[:limit].copy()
                columns = []
                for col in frame.columns:
                    numeric = pd.to_numeric(frame[col], errors="coerce")
                    columns.append({"name": str(col), "kind": "numeric" if numeric.notna().mean() >= 0.75 else "categorical", "unique": int(frame[col].nunique(dropna=True))})
                rows = [{str(k): clean_json_value(v) for k, v in row.items()} for row in frame.to_dict(orient="records")]
                self._json(200, {"key": source.key, "label": source.label, "path": str(source.path), "filename": source.path.name, "sheet_name": source.sheet_name, "columns": columns, "rows": rows, "truncated": truncated})
            except Exception as exc:
                self._json(500, {"error": f"Could not read {source.path.name}: {exc}"})
            return
        if parsed.path not in {"/", "/plotly.min.js"} and not parsed.path.startswith("/api/") and not parsed.path.startswith("/download/"):
            relative = urllib.parse.unquote(parsed.path.lstrip("/"))
            candidate = (self.state.output_dir / relative).resolve()
            root = self.state.output_dir.resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                self._json(403, {"error": "Resource is outside the result directory."})
                return
            if candidate.is_file():
                mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
                self._send(200, candidate.read_bytes(), mime)
                return
        if parsed.path.startswith("/download/"):
            token = parsed.path.rsplit("/", 1)[-1]
            target = self.state.exports.get(token)
            if not target or not target.is_file():
                self._json(404, {"error": "Export file not found."})
                return
            content = target.read_bytes()
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self._send(200, content, mime, {"Content-Disposition": f'attachment; filename="{target.name}"'})
            return
        self._json(404, {"error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        self.state.touch()
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/shutdown":
            self._json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if parsed.path != "/api/export":
            self._json(404, {"error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_JSON_BYTES:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "The export request is too large."})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            result = self._export(payload)
            self._json(200, result)
        except Exception as exc:
            traceback.print_exc()
            self._json(500, {"error": str(exc)})

    def _export(self, payload: dict[str, Any]) -> dict[str, Any]:
        fmt = str(payload.get("format", "tiff")).lower()
        if fmt == "jpg":
            fmt = "jpeg"
        if fmt not in {"png", "jpeg", "webp", "tiff", "svg", "pdf", "html"}:
            raise ValueError("Unsupported export format.")
        width_mm = float(payload.get("width_mm", 297.0))
        height_mm = float(payload.get("height_mm", 210.0))
        if not (20 <= width_mm <= 2000 and 20 <= height_mm <= 2000):
            raise ValueError("Width and height must be between 20 and 2,000 mm.")
        dpi_mode = str(payload.get("dpi_mode", "maximum"))
        requested_dpi = payload.get("dpi")
        width_in, height_in = width_mm / 25.4, height_mm / 25.4
        max_safe = max(72, min(MAX_DPI, int(MAX_EXPORT_DIMENSION / max(width_in, height_in)), int(math.sqrt(MAX_EXPORT_PIXELS / (width_in * height_in)))))
        if dpi_mode == "maximum" or requested_dpi in {None, "", 0}:
            dpi = max_safe
        else:
            dpi = int(float(requested_dpi))
            if not (72 <= dpi <= MAX_DPI):
                raise ValueError("DPI must be between 72 and 2,400.")
            if int(width_in * dpi) > MAX_EXPORT_DIMENSION or int(height_in * dpi) > MAX_EXPORT_DIMENSION or int(width_in * height_in * dpi * dpi) > MAX_EXPORT_PIXELS:
                raise ValueError(f"The requested image is too large for safe export. Use at most {max_safe} DPI for this paper size.")
        width_px = max(100, int(round(width_in * dpi)))
        height_px = max(100, int(round(height_in * dpi)))
        base = safe_name(str(payload.get("filename", "Publication plot")))
        ext = "jpg" if fmt == "jpeg" else ("tif" if fmt == "tiff" else fmt)
        target = self.state.export_dir / f"{base}.{ext}"
        counter = 2
        while target.exists():
            target = self.state.export_dir / f"{base} {counter}.{ext}"
            counter += 1

        if fmt == "html":
            figure = payload.get("figure")
            if not isinstance(figure, dict):
                raise ValueError("The current Plotly figure was not supplied.")
            html = pio.to_html(
                figure,
                include_plotlyjs=True,
                full_html=True,
                config={
                    "responsive": True,
                    "displaylogo": False,
                    "editable": True,
                    "edits": {
                        "annotationPosition": True,
                        "annotationTail": False,
                        "annotationText": False,
                        "axisTitleText": False,
                        "colorbarPosition": True,
                        "colorbarTitleText": False,
                        "legendPosition": False,
                        "legendText": False,
                        "shapePosition": False,
                        "titleText": False,
                    },
                },
            )
            target.write_text(html, encoding="utf-8")
            summary = "Interactive HTML with embedded Plotly.js. Paper size and DPI do not apply to HTML."
        else:
            svg_text = str(payload.get("svg", ""))
            if not svg_text.lstrip().startswith("<svg"):
                raise ValueError("The browser did not provide a valid SVG snapshot.")
            # Give vector exports an exact physical page size while retaining the
            # original Plotly viewBox. CairoSVG then performs high-quality scaling.
            svg_text = re.sub(r'<svg\b([^>]*)\bwidth="[^"]*"', r'<svg\1', svg_text, count=1)
            svg_text = re.sub(r'<svg\b([^>]*)\bheight="[^"]*"', r'<svg\1', svg_text, count=1)
            svg_text = svg_text.replace("<svg", f'<svg width="{width_mm}mm" height="{height_mm}mm"', 1)
            svg_bytes = svg_text.encode("utf-8")
            if fmt == "svg":
                target.write_bytes(svg_bytes)
            else:
                if cairosvg is None:
                    raise RuntimeError(f"CairoSVG is unavailable: {CAIROSVG_IMPORT_ERROR}")
                if fmt == "pdf":
                    cairosvg.svg2pdf(bytestring=svg_bytes, write_to=str(target))
                else:
                    png_bytes = cairosvg.svg2png(bytestring=svg_bytes, output_width=width_px, output_height=height_px)
                    if fmt == "png":
                        if Image is None:
                            target.write_bytes(png_bytes)
                        else:
                            with Image.open(io.BytesIO(png_bytes)) as image:
                                image.save(target, format="PNG", dpi=(dpi, dpi), optimize=True)
                    else:
                        if Image is None:
                            raise RuntimeError(f"Pillow is unavailable: {PIL_IMPORT_ERROR}")
                        with Image.open(io.BytesIO(png_bytes)) as image:
                            image = image.convert("RGB")
                            if fmt == "jpeg":
                                image.save(target, format="JPEG", quality=100, subsampling=0, dpi=(dpi, dpi), optimize=True)
                            elif fmt == "webp":
                                image.save(target, format="WEBP", quality=100, lossless=True, method=6)
                            else:
                                image.save(target, format="TIFF", compression="tiff_lzw", dpi=(dpi, dpi))
            summary = f"{width_mm:.1f} × {height_mm:.1f} mm, {dpi} DPI, {width_px:,} × {height_px:,} pixels."

        token = base64.urlsafe_b64encode(os.urandom(12)).decode("ascii").rstrip("=")
        self.state.exports[token] = target
        return {"ok": True, "path": str(target), "filename": target.name, "download_url": f"/download/{token}", "summary": summary, "dpi": dpi, "width_px": width_px, "height_px": height_px}


def idle_watcher(state: StudioState) -> None:
    while state.server:
        time.sleep(30)
        if time.time() - state.last_activity > state.idle_seconds:
            print(f"Visualization studio idle for {state.idle_seconds} seconds; shutting down.", flush=True)
            state.server.shutdown()
            return




GENERIC_PLOT_TYPES = {
    "de": ["Volcano", "MA plot", "Circos", "Genome region", "Scatter", "Violin + box", "Histogram"],
    "enrichment": ["Bar", "Scatter", "Heatmap", "Network", "Histogram"],
    "network": ["Network", "Scatter", "Bar", "Violin + box", "Heatmap", "Histogram"],
    "combined": ["Network", "Bar", "Scatter", "Heatmap", "Histogram"],
}


COMPANION_ANALYSES = {
    "enrichment": [
        ("go_cellular_component_interactive.html", "Bacterial cellular-component map"),
        ("go_dag_interactive.html", "GO DAG focus + context"),
        ("go_annotation_landscape_interactive.html", "GO annotation landscape"),
        ("go_semantic_similarity_interactive.html", "GO semantic-similarity clusters"),
        ("go_binary_cut_clusters_interactive.html", "GO binary-cut heatmap + native word clouds"),
        ("go_semantic_dendrogram_interactive.html", "GO semantic dendrogram heatmap"),
        ("multi_contrast_enrichment_interactive.html", "Multi-contrast enrichment comparison"),
        ("enrichment_rich_factor_interactive.html", "RichFactor enrichment"),
        ("enrichment_circos_interactive.html", "Enrichment Circos-style summary"),
        ("enrichment_gene_term_chord_interactive.html", "Gene–term chord Circos"),
        ("enrichment_bar_interactive.html", "Enrichment bar plot"),
        ("enrichment_dot_interactive.html", "Enrichment dot plot"),
        ("enrichment_network_interactive.html", "Term-overlap network"),
        ("gene_term_network_interactive.html", "Gene-term network"),
        ("gsea_term_profiles_interactive.html", "GSEA term profiles"),
        ("gsea_multi_term_running_score_interactive.html", "GSEA multi-term ES"),
        ("gsea_global_es_interactive.html", "GSEA global ES"),
        ("gsea_nes_significance_interactive.html", "GSEA NES vs significance"),
    ],
    "network": [
        ("gene_network_interactive.html", "Exploratory expression-association network"),
        ("module_trait_interactive.html", "Module–trait associations"),
        ("module_expression_heatmap_interactive.html", "Module expression heatmap"),
        ("module_expression_trends_interactive.html", "Module expression trends"),
    ],
    "pathway": [
        ("pathway_enrichment_bar_interactive.html", "Pathway enrichment bar plot"),
        ("pathway_enrichment_dot_interactive.html", "Pathway enrichment dot plot"),
        ("pathway_enrichment_network_interactive.html", "Pathway-overlap network"),
        ("pathway_gene_term_network_interactive.html", "Gene-pathway network"),
    ],
    "string": [
        ("string_ppi_gene_network_interactive.html", "STRING protein-association network"),
    ],
    "de": [
        ("kegg_pathway_maps_interactive.html", "KEGG pathway expression maps"),
        ("pca_interactive.html", "Sample PCA · 2D"),
        ("sample_pca_3d_interactive.html", "Sample PCA · interactive 3D"),
        ("sample_expression_distributions_interactive.html", "Sample expression distributions"),
        ("sample_correlation_interactive.html", "Sample correlation heatmap"),
        ("sample_dendrogram_interactive.html", "Hierarchical sample clustering"),
        ("source_of_variation_interactive.html", "Source of variation / batch diagnostic"),
        ("de_pvalue_histogram_interactive.html", "Raw p-value diagnostic"),
        ("de_gene_rank_interactive.html", "Ranked differential-expression statistic"),
        ("top_variable_genes_heatmap_interactive.html", "Top-variable-gene heatmap"),
        ("single_gene_expression_interactive.html", "Single-gene expression explorer"),
        ("de_upset_interactive.html", "Multi-contrast UpSet"),
        ("de_venn_interactive.html", "Two-/three-contrast Venn"),
        ("fold_change_comparison_interactive.html", "Fold-change vs fold-change"),
        ("expression_trend_clusters_interactive.html", "Condition expression-pattern clusters"),
    ],
}


DE_EVIDENCE_VIEWS = (
    ('qc', 'Alignment and feature assignment'),
    ('dispersion', 'edgeR tagwise dispersion'),
    ('gene', 'Replicate expression for a gene'),
    ('heatmap', 'Heatmap'),
    ('region', 'Regional fold change'),
    ('region-expression', 'Genes expression plot'),
    ('effect', 'Effect-size threshold test'),
)


ORA_VIEW_LABELS = {"pooled": "ORA", "higher": "ORA (upregulated genes)", "lower": "ORA (downregulated genes)"}


def _companion_analysis_html(module: str, output_dir: Path, *, inline_de: bool = False) -> str:
    """Build the analysis selector used by specialized report workspaces.

    Enrichment results is the only generic X/Y plotting table. Every other
    choice is a purpose-built specialized visualization shown in the main plot
    canvas, never inside the sidebar and never in a new browser page.
    """
    figures = output_dir / "Figures"
    comparison_directories = [output_dir / row["directory"] for row in report_comparisons(output_dir)] if module in {"combined", "enrichment"} else []
    options: list[tuple[str, str, str]] = []
    companion_groups = ("enrichment", "network", "pathway", "string") if module == "combined" else (("enrichment", "pathway") if module == "enrichment" else (module,))
    gsea_dir = companion_gsea_directory(output_dir) if module == "combined" else None
    for companion_module in companion_groups:
        for filename, label in COMPANION_ANALYSES.get(companion_module, []):
            if gsea_dir is not None and filename.startswith("gsea_"):
                candidates = [gsea_dir / filename]
            else:
                candidates = [
                    figures / filename,
                    figures / filename.replace("_", " "),
                    output_dir / filename,
                    output_dir / filename.replace("_", " "),
                ]
            if companion_module != "network":
                candidates.extend(directory / filename for directory in comparison_directories)
                if filename.startswith("gsea_"):
                    candidates.extend(directory / "Intermediate files" / "GSEA alongside ORA" / filename for directory in comparison_directories)
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
            if path is None:
                continue
            try:
                relative = path.relative_to(output_dir).as_posix()
            except ValueError:
                relative = path.name
            display_label = (
                label
            )
            options.append((companion_module, display_label, urllib.parse.quote(relative, safe="/._-()")))
    from publication_bundle import optional_route_status
    blocked_optional, optional_rows, _, optional_scopes = optional_route_status(output_dir) if module in {"combined", "enrichment"} else ({}, [], [], set())
    optional_status = output_dir / "Intermediate files" / "Optional enrichment status.tsv"
    if module in {"combined", "enrichment"} and optional_rows:
        companion_groups = (*companion_groups, "nsea", "mesh")
        rows = optional_rows
        for label in dict.fromkeys(row["analysis"] for row in rows):
            available = [output_dir / row["directory"] for row in rows if row["analysis"] == label and row["status"] == "completed" and (output_dir / row["directory"]).resolve() not in blocked_optional]
            group = "nsea" if label == "NSEA" else "mesh"
            files = []
            plots = COMPANION_ANALYSES["enrichment"]
            for filename, caption in plots:
                if filename.startswith(("enrichment_", "gene_term_network")) or (label == "MeSH GSEA" and filename.startswith("gsea_")):
                    files.append((filename, label + " · " + caption))
            for filename, caption in files:
                candidates = [path for directory in available for path in (directory / filename, directory / "Intermediate files" / "Directional ORA" / "pooled" / filename)]
                path = next((path for path in candidates if path.is_file()), None)
                if path:
                    inferred = any(row["analysis"] == label and "Inferred orthology" in str(row.get("message", "")) for row in rows)
                    options.append((group, caption + (" · Inferred Orthology" if inferred else ""), urllib.parse.quote(path.relative_to(output_dir).as_posix(), safe="/._-()")))
    screen = output_dir / "Intermediate files/Optional enrichment/Donor screening/Donor screening coverage.tsv"
    if module in {"combined", "enrichment"} and screen.is_file():
        options.append(("nsea", "Donor Screening Coverage", urllib.parse.quote(screen.with_name("donor_screening_interactive.html").relative_to(output_dir).as_posix())))
    ora_views = {}
    for database, directory in (("GO", output_dir), ("Pathway", output_dir / "Intermediate files" / "Integrated database runs" / "Pathway")):
        group = "enrichment" if database == "GO" else "pathway"
        if group not in companion_groups:
            continue
        plots = [*COMPANION_ANALYSES["enrichment"], ("ora_go_histogram_interactive.html", "Histogram")]
        for filename, label in plots:
            if filename.startswith(("gsea_", "multi_contrast")):
                continue
            views = []
            for direction, caption in ORA_VIEW_LABELS.items():
                path = directory / "Intermediate files" / "Directional ORA" / direction / filename
                if not path.is_file():
                    suffix = directory.relative_to(output_dir) / "Intermediate files" / "Directional ORA" / direction / filename
                    path = next((candidate / suffix for candidate in comparison_directories if (candidate / suffix).is_file()), path)
                if path.is_file():
                    views.append([direction, caption, urllib.parse.quote(path.relative_to(output_dir).as_posix())])
            if views:
                href = "__ora_histogram__" if filename == "ora_go_histogram_interactive.html" else views[0][2]
                ora_views[href] = views
                options = [item for item in options if not (
                    item[0] == group and Path(urllib.parse.unquote(item[2])).name.replace(" ", "_") == filename)]
                options.append((group, label, href))
    if module == "combined":
        status_path = output_dir / "integrated_database_status.tsv"
        if status_path.is_file():
            try:
                status = pd.read_csv(status_path, sep="\t", keep_default_na=False)
                status_groups = {
                    "Pathway database enrichment": ("pathway", {
                        "pathway_enrichment_bar_interactive.html", "pathway_enrichment_dot_interactive.html",
                        "pathway_enrichment_network_interactive.html", "pathway_gene_term_network_interactive.html",
                    }),
                    "STRING PPI": ("string", {"string_ppi_gene_network_interactive.html"}),
                }
                for row in status.to_dict("records"):
                    status_definition = status_groups.get(str(row.get("module", "")))
                    if not status_definition or str(row.get("enabled", "")).casefold() != "yes":
                        continue
                    group, expected_filenames = status_definition
                    has_result = any(
                        item_group == group and Path(urllib.parse.unquote(href)).name.replace(" ", "_").casefold() in expected_filenames
                        for item_group, _label, href in options if href
                    )
                    if has_result:
                        continue
                    detail = str(row.get("message", "") or row.get("status", "unavailable"))
                    options.append((group, f"{row.get('module')} · No results — {detail}", ""))
            except Exception:
                pass
    if module not in {"de", "enrichment", "network", "combined"}:
        if not options:
            return ""
        links = ''.join(f'<a href="{href}" target="bra_specialized_analysis">{html.escape(label)}</a>' for _group, label, href in options)
        return '<section class="companion-analyses"><strong>Specialized analyses</strong><div class="companion-links">' + links + '</div></section>'

    comparisons = report_comparisons(output_dir) if module in {"combined", "enrichment"} else []

    def comparison_attributes(href):
        variants = []
        if companion_module not in {"enrichment", "pathway", "string", "nsea", "mesh"}:
            return ""
        if not href or href.startswith("__generic__") or Path(urllib.parse.unquote(href)).name.replace(" ", "_").casefold() == "multi_contrast_enrichment_interactive.html":
            return ""
        for row in comparisons:
            prefix = Path(row["directory"])
            def resolve_view(value):
                relative = Path(urllib.parse.unquote(value))
                for other in comparisons:
                    other_prefix = Path(other["directory"])
                    if other_prefix != Path(".") and relative.is_relative_to(other_prefix):
                        relative = relative.relative_to(other_prefix)
                        break
                if relative.name == "donor_screening_interactive.html":
                    return urllib.parse.quote(relative.as_posix(), safe="/._-()")
                # Optional views must never fall back to an unrelated primary GO figure.
                if "Optional enrichment" in relative.parts:
                    index = relative.parts.index("Optional enrichment")
                    scope = Path(*relative.parts[:index + 2])
                    candidates = (prefix / relative, prefix / scope / relative.name, prefix / scope / "Figures" / relative.name)
                else:
                    candidates = (prefix / relative, prefix / relative.name, prefix / "Figures" / relative.name)
                for candidate in candidates:
                    for filename in dict.fromkeys((candidate.name, candidate.name.replace(" ", "_"), candidate.name.replace("_", " "))):
                        resolved_candidate = candidate.with_name(filename)
                        full_candidate = (output_dir / resolved_candidate).resolve()
                        optional_owner = next((scope for scope in optional_scopes if full_candidate.is_relative_to(scope)), None)
                        eligible_optional = optional_owner is None or (optional_owner not in blocked_optional and any((output_dir / item["directory"]).resolve() == optional_owner and item["status"] == "completed" for item in optional_rows))
                        if eligible_optional and (output_dir / resolved_candidate).is_file():
                            return urllib.parse.quote(resolved_candidate.as_posix(), safe="/._-()")
                message = "No result was calculated for this view in " + row["contrast"] + "."
                provenance_path = output_dir / prefix / relative.parent / "go_binary_cut_provenance.json"
                if relative.name.replace(" ", "_") == "go_semantic_dendrogram_interactive.html" and provenance_path.is_file():
                    provenance = json.loads(provenance_path.read_text(encoding="utf-8-sig"))
                    branches = provenance.get("branches", {})
                    message += " " + "; ".join(str(branch) + ": " + str(details.get("terms", 0)) + " eligible terms — " + str(details.get("reason") or details.get("status", "unavailable")) for branch, details in branches.items())
                status_path = output_dir / prefix / "integrated_database_status.tsv"
                if status_path.is_file() and companion_module in {"pathway", "string"}:
                    status = pd.read_csv(status_path, sep="\t", keep_default_na=False)
                    wanted = "Pathway database enrichment" if companion_module == "pathway" else "STRING PPI"
                    details = status.loc[status["module"].eq(wanted), "message"].astype(str).tolist() if {"module", "message"}.issubset(status.columns) else []
                    if details:
                        message += " " + details[0]
                document = '<!doctype html><meta charset="utf-8"><p style="font:18px Segoe UI;color:#253b2d;padding:24px">' + html.escape(message) + '</p>'
                return "data:text/html;charset=utf-8," + urllib.parse.quote(document, safe="")
            views = [[direction, label, resolve_view(value)] for direction, label, value in ora_views.get(href, [])]
            views = [view for view in views if view[2]]
            resolved = "__ora_histogram__" if href == "__ora_histogram__" and views else resolve_view(href)
            if resolved:
                variants.append(dict(contrast=row["contrast"], href=resolved, ora_views=views))
        return ' data-comparison-views="' + html.escape(json.dumps(variants), quote=True) + '"' if variants else ""

    def ora_attributes(href):
        return ' data-ora-views="' + html.escape(json.dumps(ora_views[href]), quote=True) + '"' if href in ora_views else ""

    option_html = ['<option value="" selected>Click to choose a plot or analysis…</option>']
    generic_options = ''.join(
        f'<option value="__generic__:{urllib.parse.quote(plot_type, safe="")}">{html.escape(plot_type)}</option>'
        for plot_type in GENERIC_PLOT_TYPES[module]
        if not (module in {"enrichment", "combined"} and plot_type == "Histogram"
                and "__ora_histogram__" in ora_views)
    )
    if generic_options and module != "de":
        option_html.append('<optgroup label="Standard interactive plots">' + generic_options + '</optgroup>')
    group_labels = {
        "de": "Differential-expression analyses",
        "enrichment": "Functional enrichment / GO",
        "network": "Co-expression analyses",
        "pathway": "KEGG / pathway database analyses",
        "string": "STRING PPI analyses",
        "nsea": "NSEA network-aware enrichment",
        "mesh": "MeSH enrichment",
    }
    evidence_options = ''.join(
        f'<option value="__de_evidence__:{key}">{html.escape(label)}</option>'
        for key, label in DE_EVIDENCE_VIEWS
    ) if inline_de else ""
    de_group_added = False
    for companion_module in companion_groups:
        grouped = [(label, href) for group, label, href in options if group == companion_module]
        if grouped:
            rendered_options: list[str] = []
            if companion_module == "de":
                pca_paths: dict[str, str] = {}
                pca_insert_at: int | None = None
                for label, href in grouped:
                    filename = Path(urllib.parse.unquote(href)).name.replace(" ", "_").casefold()
                    if inline_de and filename in {"top_variable_genes_heatmap_interactive.html", "sample_correlation_interactive.html"}:
                        continue
                    if filename in {"pca_interactive.html", "sample_pca_3d_interactive.html"}:
                        if pca_insert_at is None:
                            pca_insert_at = len(rendered_options)
                        pca_paths["2d" if filename == "pca_interactive.html" else "3d"] = href
                        continue
                    rendered_options.append(f'<option value="{href}">{html.escape(label)}</option>')
                if pca_paths:
                    pca_attributes = ''.join(
                        f' data-pca-{mode}="{html.escape(href, quote=True)}"'
                        for mode, href in pca_paths.items()
                    )
                    rendered_options.insert(pca_insert_at or 0, f'<option value="__pca__"{pca_attributes}>Sample PCA</option>')
            else:
                rendered_options = [f'<option value="{href}"{ora_attributes(href)}{comparison_attributes(href)}{(" disabled" if not href else "")}>{html.escape(label)}</option>' for label, href in grouped]
            rendered_group = ''.join(rendered_options)
            if module == "de" and companion_module == "de":
                option_html.append('<optgroup label="Plots and analyses">' + generic_options + rendered_group + evidence_options + '</optgroup>')
                de_group_added = True
            else:
                option_html.append('<optgroup label="' + html.escape(group_labels.get(companion_module, companion_module.title())) + '">' + rendered_group + '</optgroup>')
    if module == "de" and generic_options and not de_group_added:
        option_html.append('<optgroup label="Plots and analyses">' + generic_options + evidence_options + '</optgroup>')
    initial_hint = "" if module == "combined" else 'Choose an analysis or visualization. Nothing is drawn until you choose.'
    hint_hidden = " hidden" if module == "combined" else ""
    return (
        '<label for="analysisSelect">Analysis / visualization</label>'
        '<select id="analysisSelect">' + ''.join(option_html) + '</select>'
        + '<div id="contrastControls" class="contrast-controls" hidden><label for="contrastSelect">Contrast</label><select id="contrastSelect"></select></div>'
        + '<label id="oraSetControl" hidden>ORA gene set <select id="oraSetSelect"></select></label>'
        + '<p class="hint" id="analysisModeHint"' + hint_hidden + '>' + html.escape(initial_hint) + '</p>'
    )


def _static_report_filename(module: str) -> str:
    return {
        "de": "Differential expression interactive.html",
        "enrichment": "GO enrichment interactive.html",
        "network": "Network analysis interactive.html",
        "combined": "Functional enrichment and co-expression interactive.html",
    }[module]



GENE_KEY_ALIASES = ("gene_id", "geneid", "gene", "locus_tag", "locus", "id")
ANNOTATION_COLUMNS = (
    "gene", "name", "locus_tag", "original_id", "gene_function", "product", "description",
    "protein_name", "gene_names", "matched_accession", "entry_name",
    "go_ids", "go_bp", "go_mf", "go_cc", "kegg", "pathway", "eggnog",
    "contig", "seqid", "start", "end", "strand", "feature_type",
)


def _gene_key_column(frame: pd.DataFrame) -> str | None:
    lowered = {str(column).strip().casefold(): str(column) for column in frame.columns}
    for alias in GENE_KEY_ALIASES:
        if alias in lowered:
            return lowered[alias]
    for column in frame.columns:
        text = str(column).strip().casefold()
        if "gene" in text and "id" in text:
            return str(column)
    return None


def _read_de_annotation_frames(output_dir: Path, sources: list[TableSource], max_rows: int, source_reader=None) -> list[pd.DataFrame]:
    frames: list[pd.DataFrame] = []
    for source in sources:
        sheet = str(source.sheet_name or "").casefold()
        label = str(source.label or "").casefold()
        if "gene annotation" not in sheet and "gene annotation" not in label:
            continue
        try:
            frame = (source_reader(source, merge_coordinates=True, retain=True) if source_reader else
                     read_delimited(source.path, max_rows + 1, source.sheet_name))
        except Exception:
            continue
        if _gene_key_column(frame):
            frames.append(frame)

    config_candidates = [
        output_dir / "Intermediate files" / "de configuration.json",
        output_dir / "Intermediate files" / "de_config.json",
        output_dir / "de configuration.json",
        output_dir / "de_config.json",
    ]
    for config_path in config_candidates:
        try:
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        for key in ("annotation_file", "coordinate_file"):
            value = str(config.get(key, "") or "").strip()
            if not value:
                continue
            candidate = Path(value)
            if not candidate.is_file():
                continue
            try:
                frame = read_delimited(candidate, max_rows + 1)
            except Exception:
                continue
            if _gene_key_column(frame):
                frames.append(frame)
        break
    # Workbook IGV audit and retained reference data also belong in the plotted DE rows.
    for path in dict.fromkeys(source.path for source in sources):
        frames.extend(_reference_annotation_frames_for_source(path, max_rows=max_rows + 1))
    return frames



def _prepare_de_annotation_frames(annotation_frames):
    allowed = {name.casefold() for name in ANNOTATION_COLUMNS}
    prepared = []
    for ann_index, annotation in enumerate(annotation_frames, start=1):
        right_key = _gene_key_column(annotation)
        if not right_key:
            continue
        candidate_columns = [str(column) for column in annotation.columns if str(column) != right_key and str(column).casefold() in allowed]
        if not candidate_columns:
            continue
        right = annotation[[right_key, *candidate_columns]].copy()
        right["__studio_gene_key__"] = right[right_key].astype("string").fillna("").str.strip()
        right = right.loc[right["__studio_gene_key__"].ne("")].drop_duplicates("__studio_gene_key__", keep="first")
        right = right.drop(columns=[right_key])
        rename_map = {column: f"__ann_{ann_index}_{re.sub(r'[^A-Za-z0-9]+', '_', column)}" for column in candidate_columns}
        right = right.rename(columns=rename_map)
        prepared.append((right, rename_map))
    return prepared

def _merge_de_annotations(frame: pd.DataFrame, annotation_frames: list[pd.DataFrame], prepared=None) -> pd.DataFrame:
    """Merge biological annotation while repairing incomplete coordinate fields.

    Older/IGV-derived sheets may contain a strand column filled with ``.``.  A
    later canonical gene-coordinate/SAF table must be allowed to repair that
    column instead of being ignored merely because the column name already
    exists.  The same fill-only rule is used for missing coordinates and labels;
    valid values already present in the DE table are never overwritten.
    """
    left_key = _gene_key_column(frame)
    if not left_key or not annotation_frames:
        return frame
    result = frame.copy()
    result["__studio_gene_key__"] = result[left_key].astype("string").fillna("").str.strip()
    allowed = {name.casefold() for name in ANNOTATION_COLUMNS}

    def existing_column(name: str) -> str | None:
        folded = name.casefold()
        return next((str(column) for column in result.columns if str(column).casefold() == folded), None)

    def empty_mask(series: pd.Series) -> pd.Series:
        text = series.astype("string").fillna("").str.strip()
        return series.isna() | text.eq("") | text.str.casefold().isin({"0", "nan", "na", "none", "null", ".", "?"})

    prepared = prepared if prepared is not None else _prepare_de_annotation_frames(annotation_frames)
    for right, rename_map in prepared:

        result = result.merge(right, on="__studio_gene_key__", how="left", validate="many_to_one")

        for source_name, temp_name in rename_map.items():
            candidate = result[temp_name]
            target = existing_column(source_name)
            key = source_name.casefold()
            if target is None:
                result[source_name] = candidate
                continue
            if key == "strand":
                current_norm = _normalize_strand_series(result[target])
                candidate_norm = _normalize_strand_series(candidate)
                result[target] = current_norm.where(current_norm.isin(["+", "-"]), candidate_norm)
            elif key in {"start", "end", "chromstart", "chromend"}:
                current_num = pd.to_numeric(result[target], errors="coerce")
                candidate_num = pd.to_numeric(candidate, errors="coerce")
                good_current = current_num.notna()
                if key in {"start", "end"}:
                    good_current &= current_num.gt(0)
                result[target] = result[target].where(good_current, candidate_num)
            else:
                mask = empty_mask(result[target])
                result[target] = result[target].where(~mask, candidate)

        result = result.drop(columns=list(rename_map.values()), errors="ignore")

    result = result.drop(columns=["__studio_gene_key__"], errors="ignore")
    strand_name = existing_column("strand")
    if strand_name:
        result[strand_name] = _normalize_strand_series(result[strand_name])

    # Put the most useful biological annotation beside the gene identifier so
    # users do not have to scroll through every statistical column to find it.
    preferred = [
        left_key, "gene", "name", "locus_tag", "gene_function", "product", "protein_name",
        "gene_names", "description", "matched_accession", "go_ids", "go_bp",
        "go_mf", "go_cc", "kegg", "pathway", "eggnog", "contig", "seqid",
        "start", "end", "strand", "feature_type",
    ]
    front = []
    seen = set()
    for wanted in preferred:
        found = next((str(column) for column in result.columns if str(column).casefold() == str(wanted).casefold()), None)
        if found and found not in seen:
            front.append(found)
            seen.add(found)
    remainder = [str(column) for column in result.columns if str(column) not in seen]
    return result[front + remainder]


"""Read completed Functional outputs for exploration; never execute an analysis."""
from pathlib import Path
import csv,json,math,re
from collections import Counter,defaultdict

def _functional_number(value):
 try:
  number=float(value)
  return number if math.isfinite(number) else None
 except (ValueError,TypeError):return None

def _functional_genes(value):
 if isinstance(value,list):return list(dict.fromkeys(str(x).strip() for x in value if str(x).strip()))
 text=str(value or '').strip()
 if text.startswith('['):
  try:return _functional_genes(json.loads(text))
  except (ValueError,TypeError):pass
 return list(dict.fromkeys(x.strip(' \"\'()') for x in re.split(r'[/;,|\s]+',text) if x.strip(' \"\'()')))

def _functional_terms(rows,kind):
 result=[];seen=set()
 for row in rows:
  identity=str(row.get('ID') or row.get('term_id') or row.get('pathway') or '').strip()
  direction=str(row.get('direction') or ('gsea' if kind=='gsea' else 'pooled'))
  key=(identity,direction)
  if not identity or key in seen:continue
  seen.add(key)
  raw=next((row[k] for k in (['leadingEdge','core_enrichment'] if kind=='gsea' else ['geneID','genes']) if row.get(k)), '')
  padj=next((_functional_number(row[k]) for k in ['p.adjust','p_adjust_BH','padj','FDR'] if k in row),None)
  result.append(dict(id=identity,label=str(row.get('Description') or row.get('term_name') or identity),genes=_functional_genes(raw),padj=padj,
   direction=direction,ontology=str(row.get('ONTOLOGY') or row.get('ontology') or row.get('category') or row.get('source') or 'Other'),
   count=_functional_number(row.get('Count') or row.get('overlap_count') or row.get('setSize')),nes=_functional_number(row.get('NES'))))
 return sorted(result,key=lambda x:(x['padj'] if x['padj'] is not None else math.inf,x['label'].casefold(),x['id']))

def collect_functional_evidence(output_dir,comparisons=None):
 root=Path(output_dir).resolve()
 if str(root)[1:3]==':\\' and not str(root).startswith('\\\\?\\'):root=Path('\\\\?\\'+str(root))
 normal=lambda value:re.sub(r'[_\s-]+',' ',str(value).replace('\\','/')).casefold()
 index={normal(p.relative_to(root).as_posix()):p for p in root.rglob('*') if p.is_file() and p.suffix.lower() in {'.tsv','.json','.xlsx','.gz'}}
 def find(rel):return index.get(normal(rel)) or index.get(normal(str(rel)+".gz"))
 def read_json(rel):
  p=find(rel)
  if not p:return {}
  try:
   import gzip
   with (gzip.open(p,'rt',encoding='utf-8-sig') if p.suffix=='.gz' else p.open(encoding='utf-8-sig')) as stream:return json.load(stream)
  except (OSError,ValueError):return {}
 def read_rows(rel):
  p=find(rel)
  if not p:return []
  try:
   with p.open(encoding='utf-8-sig',newline='') as stream:return list(csv.DictReader(stream,delimiter='\t'))
  except (OSError,ValueError,csv.Error):return []
 if comparisons is None:
  manifest=read_json('Intermediate files/Comparisons/index.json')
  comparisons=manifest if isinstance(manifest,list) else manifest.get('comparisons',[])
 if not comparisons:comparisons=[dict(contrast='Primary comparison',directory='.')]
 workbook=next((p for p in index.values() if p.parent==root and p.suffix.lower()=='.xlsx'),None)
 sheets={};expression=dict(samples=[],values=[],source='Not retained',scale='Saved expression')
 if workbook:
  try:
   import openpyxl
   book=openpyxl.load_workbook(workbook,read_only=True,data_only=True)
   try:
    for name in ['Expression used','Sample metadata','Gene universe','Direct annotation mapping','Knowledge mining status','Full tested DE genes']:
     if name not in book.sheetnames:continue
     stream=book[name].values;header=next(stream,[])
     sheets[name]=[dict(zip(header,row)) for row in stream if any(x is not None for x in row)]
   finally:book.close()
  except (ImportError,OSError,ValueError) as exc:expression['source']='Saved expression could not be read: '+str(exc)
 if sheets.get('Expression used'):
  first=sheets['Expression used'][0];gene=next((k for k in first if normal(k) in {'gene id','gene','id'}),None)
  samples=[str(k) for k in first if k!=gene and all(_functional_number(row.get(k)) is not None for row in sheets['Expression used'][:8])]
  if gene and samples:
   expression=dict(samples=samples,values=[[str(row[gene]),*[_functional_number(row.get(k)) for k in samples]] for row in sheets['Expression used']],
    source=workbook.name+' · Expression used',scale='Saved expression',metadata=sheets.get('Sample metadata',[]))
 results=[]
 for comparison in comparisons:
  directory=str(comparison.get('directory') or '.').strip('./')
  base=(directory+'/') if directory else ''
  summary=read_json(base+'enrichment_summary.json') or read_json(base+'Intermediate files/enrichment summary.json')
  ora=read_json(base+'ora_method_provenance.json') or read_json(base+'Intermediate files/ora method provenance.json')
  mapping=read_json(base+'go_mapping_provenance.json') or read_json(base+'Intermediate files/Provenance/go mapping provenance.json')
  config=read_json(comparison.get('config','')) if comparison.get('config') else {}
  de_rows=read_rows(comparison.get('input','')) if comparison.get('input') else []
  if not de_rows:de_rows=read_rows(base+'comparison_input.tsv') or (sheets.get('Full tested DE genes',[]) if not directory else [])
  de_columns=list(de_rows[0]) if de_rows else []
  de_values=[[(_functional_number(row.get(k)) if k not in {'gene_id','contrast','test_level','reference_level'} and _functional_number(row.get(k)) is not None else row.get(k)) for k in de_columns] for row in de_rows]
  gsea=read_rows(base+'Intermediate files/GSEA alongside ORA/enrichment_results.tsv')
  go=read_rows(base+'enrichment_results.tsv') or read_rows(base+'Intermediate files/enrichment results.tsv')
  pathway=read_rows(base+'pathway_enrichment_results.tsv') or read_rows(base+'Intermediate files/Integrated database runs/Pathway/enrichment_results.tsv')
  if not directory:
   if not go:go=sheets.get('Enrichment results',[])
   if not pathway:pathway=read_rows('Intermediate files/Integrated database runs/Pathway/enrichment_results.tsv')
  external=read_json(base+'integrated_external_summary.json') or read_json(base+'Intermediate files/integrated external summary.json')
  coverage=ora.get('coverage',[]) or read_rows(base+'ora_annotation_coverage.tsv') or read_rows(base+'Intermediate files/ora annotation coverage.tsv')
  diagnostics=dict(summary=summary,coverage=coverage,mapping=mapping,mapping_policy=ora.get('mapping_policy','Not recorded'),external=external.get('modules',[]),
   gsea=read_json(base+'Intermediate files/GSEA alongside ORA/gsea_method_provenance.json'),capabilities=read_rows(base+'knowledge_mining_capabilities.tsv') or read_rows(base+'Intermediate files/GSEA alongside ORA/knowledge_mining_capabilities.tsv'))
  results.append(dict(contrast=comparison.get('contrast') or config.get('contrast') or 'Primary comparison',sets=dict(go=_functional_terms(go,'go'),gsea=_functional_terms(gsea,'gsea'),pathway=_functional_terms(pathway,'pathway')),diagnostics=diagnostics,
   cutoff=float(config.get('term_padj_cutoff') or .05),de=dict(columns=de_columns,rows=de_values)))
 # Derive exclusion counts from the retained direct mapping and the saved background;
 # these are descriptive counts, not new enrichment tests.
 direct=sheets.get('Direct annotation mapping',[]);universe={str(row.get('gene_id')) for row in sheets.get('Gene universe',[]) if row.get('gene_id')}
 exclusions={}
 if direct and universe:
  members=defaultdict(set)
  for row in direct:
   term=str(row.get('term_id') or '');gene=str(row.get('gene_id') or '')
   if term:members[term].update([gene] if gene in universe else [])
  summary=results[0]['diagnostics']['summary'] if results else {};bounds=summary.get('gene_set_size',{})
  lo=int(bounds.get('minimum',3));hi=int(bounds.get('maximum',500));sizes=Counter(len(v) for v in members.values())
  exclusions=dict(annotation_terms=len(members),no_background_overlap=sizes[0],below_minimum=sum(n for size,n in sizes.items() if 0<size<lo),above_maximum=sum(n for size,n in sizes.items() if size>hi),eligible_terms=sum(n for size,n in sizes.items() if lo<=size<=hi),minimum=lo,maximum=hi,source='Saved direct mapping and saved Gene universe')
  if results:results[0]['diagnostics']['set_sizes']=exclusions
 return dict(schema=1,comparisons=results,expression=expression,capability_audit=sheets.get('Knowledge mining status',[]),analysis_runs=0)


def build_static_report(module: str, output_dir: Path, destination: Path | None = None, max_rows: int = 50_000) -> Path:
    '''Build one offline interactive HTML report that needs no local server.'''
    output_dir = output_dir.resolve()
    if destination is None:
        destination = output_dir / _static_report_filename(module)
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    print("STATIC_INTERACTIVE_STAGE\tDiscovering result tables", flush=True)
    state = StudioState(module, output_dir, 7200)

    # Prefer the user-facing Excel workbook. It already groups the scientifically
    # relevant result tables and avoids embedding duplicate technical TSV files.
    workbook_sources = [
        source for source in state.tables
        if source.origin == "result"
        and source.path.parent == output_dir
        and source.path.suffix.lower() in {".xlsx", ".xlsm"}
    ]
    sources = workbook_sources or [source for source in state.tables if source.origin == "result"]
    if module == "enrichment":
        enrichment_sheet = [s for s in sources if str(s.sheet_name or "").casefold() == "enrichment results"]
        if enrichment_sheet:
            sources = enrichment_sheet[:1]
    elif module == "combined" and workbook_sources:
        combined_sheets = {name.casefold() for name in PREFERRED_WORKBOOK_SHEETS["combined"]}
        selected = [s for s in sources if str(s.sheet_name or "").casefold() in combined_sheets]
        if selected:
            order = {name.casefold(): index for index, name in enumerate(PREFERRED_WORKBOOK_SHEETS["combined"])}
            sources = sorted(selected, key=lambda source: order.get(str(source.sheet_name or "").casefold(), len(order)))
    elif module == "network" and workbook_sources:
        network_sheets = {name.casefold() for name in PREFERRED_WORKBOOK_SHEETS["network"]}
        selected = [s for s in sources if str(s.sheet_name or "").casefold() in network_sheets]
        if selected:
            sources = selected

    if module in {"enrichment", "combined"}:
        sources = [*sources, *(source for source in state.tables if (source.origin in {"gsea", "ora_directional", "comparison"} or source.origin.startswith("optional_")))]

    with ExitStack() as readers:
        books = {}
        raw_cache = {}

        def read_source(source, *, merge_coordinates=False, retain=False):
            identity = (source.path, source.sheet_name)
            frame = raw_cache.pop(identity, None)
            if frame is None:
                book = None
                if source.path.suffix.lower() in {".xlsx", ".xlsm"}:
                    if source.path not in books:
                        books[source.path] = readers.enter_context(pd.ExcelFile(source.path, engine="openpyxl"))
                    book = books[source.path]
                table_limit = MAX_ROWS_HARD if str(source.sheet_name or "").casefold() == "fold-change comparisons" else max_rows
                frame = read_delimited(source.path, table_limit + 1, source.sheet_name,
                                       merge_coordinates=False, excel_book=book)
            if retain:
                raw_cache[identity] = frame
            return _merge_genome_coordinates(frame, source.path) if merge_coordinates else frame

        print(f"STATIC_INTERACTIVE_STAGE\tPreparing shared annotation ({len(sources)} table source(s))", flush=True)
        de_annotation_frames = _read_de_annotation_frames(output_dir, sources, max_rows, read_source) if module == "de" else []
    
        prepared_de_annotations = _prepare_de_annotation_frames(de_annotation_frames)
        meta: list[dict[str, Any]] = []
        tables: dict[str, dict[str, Any]] = {}
        for source_index, source in enumerate(sources, start=1):
            print(f"STATIC_INTERACTIVE_STAGE\tLoading table {source_index}/{len(sources)}: {source.sheet_name or source.path.name}", flush=True)
            try:
                # For DE, coordinates/strand are resolved once through annotation_frames
                # below. Do not rerun coordinate discovery for every Excel worksheet.
                frame = read_source(source, merge_coordinates=(module != "de"))
            except Exception as exc:
                print(f"STATIC REPORT WARNING: could not read {source.label}: {exc}", file=sys.stderr)
                continue
            table_limit = MAX_ROWS_HARD if str(source.sheet_name or "").casefold() == "fold-change comparisons" else max_rows
            truncated = len(frame) > table_limit
            if truncated:
                frame = frame.iloc[:table_limit].copy()
            if module == "de":
                sheet_key = str(source.sheet_name or "").casefold()
                if sheet_key in {"differential expression", "significant genes", "all contrasts", "all contrast rows", "expression trend clusters"} or sheet_key.startswith("de "):
                    frame = _merge_de_annotations(frame, de_annotation_frames, prepared_de_annotations)
            columns = []
            for column_name in frame.columns:
                series = frame[column_name]
                numeric_values = pd.to_numeric(series, errors="coerce")
                numeric_fraction = float(numeric_values.notna().mean()) if len(series) else 0.0
                columns.append({
                    "name": str(column_name),
                    "kind": "numeric" if numeric_fraction >= 0.75 else "categorical",
                    "unique": int(series.nunique(dropna=True)),
                })
            column_names = [str(column_name) for column_name in frame.columns]
            rows = [
                {column_name: clean_json_value(value.item() if isinstance(value, np.generic) else value) for column_name, value in zip(column_names, row)}
                for row in frame.itertuples(index=False, name=None)
            ]
            entry = {
                "key": source.key,
                "label": source.label,
                "origin": source.origin,
                "comparison": source.comparison,
                "filename": source.path.name,
                "sheet_name": source.sheet_name,
                "columns": columns,
                "rows": rows,
                "truncated": truncated,
            }
            meta.append({key: entry[key] for key in ("key", "label", "origin", "filename", "sheet_name", "columns", "comparison")})
            tables[source.key] = entry

    if not meta:
        raise RuntimeError(
            f"No tabular result files were found in {output_dir}. "
            "The interactive HTML is built after the user-facing Excel workbook is finalized; "
            "check the result folder and re-run report generation."
        )

    analysis_source_dir = Path(__file__).resolve().parents[1] / "R"
    if module == "combined":
        analysis_source_parts = []
        for source_name in ("enrichment_analysis.R", "network_analysis.R"):
            try:
                analysis_source_parts.append((analysis_source_dir / source_name).read_text(encoding="utf-8-sig"))
            except Exception:
                continue
        analysis_source = "\n\n# ---- Co-expression analysis ----\n\n".join(analysis_source_parts)
    else:
        analysis_source_path = analysis_source_dir / {"de": "de_analysis.R", "enrichment": "enrichment_analysis.R", "network": "network_analysis.R"}[module]
        try:
            analysis_source = analysis_source_path.read_text(encoding="utf-8-sig")
        except Exception:
            analysis_source = ""
    print("STATIC_INTERACTIVE_STAGE\tSerializing interactive data", flush=True)
    de_evidence = {}
    if module == "de":
        from de_evidence import regional_expression_statistics, multigroup_expression_statistics, pack_multigroup_statistics, report_evidence
        try:
            de_evidence = report_evidence(output_dir)
            try:
                de_evidence["regional_statistics"] = regional_expression_statistics(
                    de_evidence["summary"], de_evidence["expression"], tables)
                de_evidence["multigroup_statistics"] = pack_multigroup_statistics(multigroup_expression_statistics(
                    de_evidence["summary"], de_evidence["expression"], tables))
            except (ImportError, ValueError, KeyError) as exc:
                print(f"STATIC REPORT WARNING: regional expression statistics unavailable: {exc}", file=sys.stderr)
        except (OSError, ValueError) as exc:
            print(f"Optional DE report evidence could not be read: {exc}", file=sys.stderr)
    functional_exploration = {}
    if module in {"combined", "enrichment"}:
        try:
            functional_exploration = collect_functional_evidence(output_dir, report_comparisons(output_dir))
        except Exception as exc:
            functional_exploration = {"error": str(exc), "analysis_runs": 0}
            print(f"STATIC REPORT WARNING: saved exploration evidence could not be read: {exc}", file=sys.stderr)
    payload_data = {"comparisons": report_comparisons(output_dir) if module in {"combined", "enrichment"} else [], "de_evidence": de_evidence, "meta": meta, "tables": tables, "analysis_source": analysis_source, "member_annotations": state.member_annotations, "functional_exploration": functional_exploration}
    payload = "__BRA_OFFLINE_DATA_STREAM_809423__"
    # Avoid terminating the script element if a result string happens to contain it.
    payload = payload.replace("</", "<\\/")
    print("STATIC_INTERACTIVE_STAGE\tEmbedding Plotly runtime", flush=True)
    plotly_js = py_offline.get_plotlyjs()

    offline_bootstrap = f'''<script>
window.__OFFLINE_STUDIO_DATA__ = {payload};
window.fetch = async function(input, init) {{
  const url = String(input || '');
  const store = window.__OFFLINE_STUDIO_DATA__;
  if (url.startsWith('/api/meta')) {{
    return {{ok:true, status:200, json:async()=>({{tables:store.meta,member_annotations:store.member_annotations||{{}}}})}};
  }}
  if (url.startsWith('/api/table')) {{
    const query = url.includes('?') ? url.split('?',2)[1] : '';
    const params = new URLSearchParams(query);
    const key = params.get('key') || '';
    const requested = Math.max(1, Number(params.get('limit') || 50000));
    const source = store.tables[key];
    if (!source) return {{ok:false,status:404,json:async()=>({{error:'Table not found in this offline report.'}})}};
    const rows = source.rows.slice(0, requested);
    return {{ok:true,status:200,json:async()=>({{...source,rows,truncated:source.truncated || rows.length < source.rows.length}})}};
  }}
  if (url.startsWith('/api/export')) {{
    return {{ok:false,status:409,json:async()=>({{error:'This is an offline report. Use the Export control above the plot or the Publication-quality export panel. SVG is available for unlimited enlargement.'}})}};
  }}
  if (url.startsWith('/api/shutdown')) {{
    return {{ok:true,status:200,json:async()=>({{status:'offline'}})}};
  }}
  return {{ok:false,status:404,json:async()=>({{error:'Offline report resource not found.'}})}};
}};
window.addEventListener('DOMContentLoaded', () => {{
  const status = document.getElementById('serverStatus');
  if (status) status.remove();
  const stop = document.getElementById('stopServer');
  if (stop) stop.style.display = 'none';
  const pdfOption = document.querySelector('#exportFormat option[value="pdf"]');
  if (pdfOption) {{ pdfOption.textContent = 'PDF · publication page'; pdfOption.disabled = false; }}
  const exportStatus = document.getElementById('exportStatus');
  if (exportStatus) exportStatus.textContent = '';
}});
</script>'''

    companion = _companion_analysis_html(module, output_dir, inline_de=module == 'de') + functional_coverage_html(output_dir)
    body = HTML_TEMPLATE.replace("__MODULE__", module).replace("__TITLE__", "")
    specialized_workspace = module in {"de", "enrichment", "network", "combined"}
    body = body.replace("__SECTION_ONE_TITLE__", "1. Analysis / visualization" if specialized_workspace else "1. Data")
    body = body.replace("__SECTION_ONE_EXTRA__", companion if specialized_workspace else "")
    inline_evidence = ""
    if module == "de":
        inline_evidence = Path(__file__).with_name("de_evidence.html").read_text(encoding="utf-8")
    body = body.replace("__COMPANION_ANALYSES_TOP__", "" if specialized_workspace else companion)
    appearance = controls = ""
    if module == "de":
        inline_evidence, appearance, controls = inline_evidence.split("<!-- DE APPEARANCE -->")
    body = (body.replace("__DE_EVIDENCE_PANEL__", inline_evidence)
                .replace("__DE_EVIDENCE_APPEARANCE__", appearance)
                .replace("__DE_EVIDENCE_OPTIONS__", controls))
    body = body.replace('Local and private', 'Offline interactive HTML')
    body = body.replace('<script src="/plotly.min.js"></script>', f'<script>{plotly_js}</script>\n{offline_bootstrap}')
    title = MODULE_TITLES[module]
    banner = ""
    if module == "combined" and (output_dir / "Functional run status.json").is_file():
        banner = ('<aside role="status" style="padding:12px;background:#fff3ce;color:#382c00">'
                  'Partial results: network complete. GO mapping was unavailable and dependent database steps were skipped.</aside>')
    if module == "combined" and (output_dir / "Intermediate files" / "GSEA alongside ORA failed.txt").is_file():
        banner += ('<aside role="status" style="padding:12px;background:#fff3ce;color:#382c00">'
                   'Optional GSEA did not finish. See the analysis log. Primary results are shown below.</aside>')
    document = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="bra-report-build" content="Unit609"><title>{title}</title></head><body>{banner}{body}</body></html>'
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    print(f"STATIC_INTERACTIVE_STAGE\tWriting HTML ({len(document) / 1_000_000:.1f} MB)", flush=True)
    head, tail = document.split(payload, 1)
    with destination.open("w", encoding="utf-8") as stream:
        stream.write(head)
        stream.write(json.dumps(payload_data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/"))
        stream.write(tail)
    print(f"STATIC_INTERACTIVE_REPORT\t{destination}")
    print(f"STATIC_INTERACTIVE_TABLES\t{len(meta)}")
    if module in {"de", "combined"}:
        from finalize_results import clear_report_cache
        try:
            clear_report_cache()
        except OSError:
            pass
    return destination


def build_combined_static_report(
    output_dir: Path,
    destination: Path | None = None,
    max_rows: int = 50_000,
) -> Path:
    """Build one unified studio for enrichment and co-expression results.

    The combined report uses one section-1 dropdown, one plot viewport and one
    linked spreadsheet.  It deliberately avoids nested full-report iframes and
    the former Functional-enrichment / Co-expression mode tabs.
    """
    print("COMBINED_INTERACTIVE_STAGE\tBuilding unified specialized-analysis workspace", flush=True)
    result = build_static_report("combined", output_dir, destination, max_rows=max_rows)
    print(f"COMBINED_STATIC_INTERACTIVE_REPORT\t{result}")
    return result

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build an offline interactive report or launch the legacy local visualization studio.")
    parser.add_argument("--module", choices=sorted(MODULE_TITLES), required=True)
    parser.add_argument("--output", required=True, help="Completed result directory.")
    parser.add_argument("--ready-file", help="Legacy server mode: file that receives the local URL after startup.")
    parser.add_argument("--build-static", nargs="?", const="AUTO", help="Build one self-contained offline HTML report and exit. Optional destination path.")
    parser.add_argument("--max-static-rows", type=int, default=50000, help="Maximum rows embedded per result table in the offline HTML.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--idle-seconds", type=int, default=7200)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir = Path(args.output)
    if not output_dir.is_dir():
        print(f"ERROR: Result directory does not exist: {output_dir}", file=sys.stderr)
        return 2
    if args.build_static is not None:
        destination = None if args.build_static == "AUTO" else Path(args.build_static)
        max_rows = max(100, min(args.max_static_rows, MAX_ROWS_HARD))
        if args.module == "combined":
            build_combined_static_report(output_dir, destination, max_rows=max_rows)
        else:
            build_static_report(args.module, output_dir, destination, max_rows=max_rows)
        return 0
    if args.module == "combined":
        print("ERROR: The combined workspace is available as a self-contained offline HTML report only.", file=sys.stderr)
        return 2
    if not args.ready_file:
        print("ERROR: --ready-file is required in legacy server mode.", file=sys.stderr)
        return 2
    state = StudioState(args.module, output_dir, args.idle_seconds)

    # Keep startup logging compact. Earlier builds dumped this entire source
    # file before binding the local server, which could create very large logs
    # and trigger the Windows startup timeout on mounted drives.
    source_path = Path(__file__).resolve()
    print(f"Visualization studio source: {source_path}", flush=True)
    print(f"Visualization studio version: {APP_VERSION}", flush=True)
    print(f"Launch module: {args.module}", flush=True)
    print(f"Launch output: {output_dir.resolve()}", flush=True)

    server = ThreadingHTTPServer((args.host, args.port), StudioHandler)
    server.state = state  # type: ignore[attr-defined]
    state.server = server
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    ready_path = Path(args.ready_file)
    ready_path.parent.mkdir(parents=True, exist_ok=True)
    ready_path.write_text(url, encoding="utf-8")
    print(f"Visualization studio {APP_VERSION}", flush=True)
    print(f"Module: {args.module}", flush=True)
    print(f"Results: {output_dir.resolve()}", flush=True)
    print(f"URL: {url}", flush=True)
    print(f"Tables: {len(state.tables)}", flush=True)
    threading.Thread(target=idle_watcher, args=(state,), daemon=True).start()

    def stop_handler(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        try:
            ready_path.unlink(missing_ok=True)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
