#!/usr/bin/env python3
"""Overlay transcriptome log2 fold changes on original KEGG PNG/KGML maps.

This is a pathway visualization, not an enrichment test or a flux estimate.
Only exact, organism-qualified gene IDs or explicit KO assignments are used.
Network access is confined to run(); importing the module does not fetch data.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

API = "https://rest.kegg.jp"
VIEWER_NAME = "kegg_pathway_maps_interactive.html"
CATALOG_PATH = Path(__file__).with_name("kegg_pathway_catalog.json")
GLOBAL_DEFAULT_NUMBER = "01100"
GLOBAL_OVERVIEW_PREFIXES = {"011", "012", "013"}
TABLES = [
    ("KEGG map summary", "kegg_map_summary.tsv"),
    ("KEGG matched pathways", "kegg_matched_pathways.tsv"),
    ("KEGG mapped genes", "kegg_map_genes.tsv"),
    ("KEGG mapping audit", "kegg_map_audit.tsv"),
    ("KEGG map nodes", "kegg_map_nodes.tsv"),
    ("KEGG reconstruction audit", "kegg_reconstruction_audit.tsv"),
]
MAPPING_AUDIT_COLUMNS = [
    "gene_id", "gene_name", "locus_tag", "contrast", "log2FoldChange", "pvalue", "padj",
    "regulation", "significant", "function", "ko_ids", "kegg_ids", "accepted_kegg_gene_id",
    "alias_rule", "candidate_ids", "matched_pathway_count", "matched_pathway_ids",
    "matched_pathway_names", "matched_node_ids", "unavailable_pathway_ids", "status",
]
MAX_PATHWAYS = 12
MAX_RECONSTRUCTION_IDENTIFIERS = 2000
MAX_RESPONSE = 24 * 1024 * 1024


def truth(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def local_path(value: Any) -> Path:
    text = str(value or "").strip()
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", text)
    if match and os.name != "nt":
        text = f"/mnt/{match[1].lower()}/" + match[2].replace("\\", "/")
    return Path(text).expanduser()


def atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def write_json(path: Path, data: Any) -> None:
    atomic_bytes(path, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def load_pathway_catalog(path: Path = CATALOG_PATH) -> list[dict[str, str]]:
    """Load the one curated quick-navigation catalogue shared by GUI and HTML."""
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError("The KEGG pathway catalogue must be a JSON list.")
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each KEGG pathway catalogue entry must be an object.")
        pathway_id = str(row.get("pathway_id", "")).strip()
        pathway_name = str(row.get("pathway_name", "")).strip()
        category = str(row.get("category", "")).strip()
        note = str(row.get("optional_note", "")).strip()
        if not re.fullmatch(r"\d{5}", pathway_id) or not pathway_name or not category or pathway_id in seen:
            raise ValueError(f"Invalid or duplicate KEGG pathway catalogue entry: {pathway_id or row!r}")
        seen.add(pathway_id)
        result.append({"pathway_id": pathway_id, "pathway_name": pathway_name, "category": category, "optional_note": note})
    return result


def bacterial_global_pathway_numbers(catalog: list[dict[str, str]]) -> set[str]:
    """Return curated bacterial pathway numbers plus KEGG overview-map families."""
    return {row["pathway_id"] for row in catalog}


def is_bacterial_global_pathway(pathway_id: str, allowed_numbers: set[str]) -> bool:
    number_id = str(pathway_id or "")[-5:]
    return number_id in allowed_numbers or number_id[:3] in GLOBAL_OVERVIEW_PREFIXES


def filter_bacterial_reconstructed_pathways(
    represented: dict[str, set[int]], catalog: list[dict[str, str]]
) -> tuple[dict[str, set[int]], list[str]]:
    """Filter auto-reconstructed global results without restricting specific IDs."""
    allowed_numbers = bacterial_global_pathway_numbers(catalog)
    kept = {
        pathway_id: indices
        for pathway_id, indices in represented.items()
        if is_bacterial_global_pathway(pathway_id, allowed_numbers)
    }
    excluded = sorted(set(represented) - set(kept))
    return kept, excluded


def organism_code(organism: str = "") -> str:
    org = re.split(r"\s*[·|]\s*", str(organism or "").strip())[0].strip().lower()
    if org and not re.fullmatch(r"[a-z][a-z0-9]{1,5}", org):
        raise ValueError("Enter a KEGG organism code (for example eco), or leave it empty for KO maps.")
    if org in {"map", "ko", "ec", "rn", "br"}:
        raise ValueError("Choose a KEGG organism code, not a reference-map prefix.")
    return org


def normalize_pathway_id(value: Any, organism: str = "") -> str:
    """Normalize 00010/map00010/ko00010/organism IDs without restricting the catalogue."""
    org = organism_code(organism)
    token = str(value or "").strip().lower().removeprefix("path:")
    match = re.fullmatch(r"([a-z][a-z0-9]*?)?(\d{5})", token)
    if not match:
        raise ValueError(f"Invalid KEGG pathway ID: {value}. Examples: 00010, map00010, eco00010, ko00010.")
    prefix, number = match.groups()
    if prefix in {"ec", "rn", "br"}:
        raise ValueError(f"{value} is not a gene or KO map. Use an organism pathway ID or ko{number}.")
    prefix = (org or "ko") if not prefix or prefix == "map" else prefix
    if org and prefix not in {org, "ko"}:
        raise ValueError(f"Pathway {value} belongs to {prefix}, but the selected organism is {org}.")
    return prefix + number


def parse_pathways(value: Any, organism: str = "") -> list[str]:
    """Resolve generic map IDs to the selected organism, or to KO if none.

    Explicit organism pathway IDs must agree with the selected organism.
    This prevents a plausible-looking map assembled from the wrong species.
    """
    raw = value if isinstance(value, list) else re.split(r"[\s,;]+", str(value or "").strip())
    result = []
    for item in raw:
        if not str(item).strip():
            continue
        canonical = normalize_pathway_id(item, organism)
        if canonical not in result:
            result.append(canonical)
    if not result or len(result) > MAX_PATHWAYS:
        raise ValueError(f"Enter between 1 and {MAX_PATHWAYS} KEGG pathway IDs, separated by commas or spaces.")
    return result


def column(frame: pd.DataFrame, names: tuple[str, ...]) -> str | None:
    lookup = {re.sub(r"[^a-z0-9]", "", str(c).lower()): str(c) for c in frame.columns}
    return next((lookup[n] for name in names if (n := re.sub(r"[^a-z0-9]", "", name.lower())) in lookup), None)


def read_table(path: Path, sheet: str = "", *, de: bool = False) -> pd.DataFrame:
    if not path.is_file():
        raise FileNotFoundError(f"Input table not found: {path}")
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        with pd.ExcelFile(path, engine="openpyxl") as book:
            if sheet:
                chosen = sheet
            elif de:
                lookup = {s.casefold(): s for s in book.sheet_names}
                chosen = next((lookup[s] for s in ("all contrast rows", "differential expression") if s in lookup), None)
                if chosen is None:
                    # Do not accidentally read a run-summary or significant-only sheet.
                    matches = []
                    for name in book.sheet_names:
                        if "significant" in name.lower():
                            continue
                        head = pd.read_excel(book, sheet_name=name, nrows=0)
                        if column(head, ("log2FoldChange", "logFC", "log2FC")) and column(head, ("gene_id", "gene", "locus_tag", "GeneID")):
                            matches.append(name)
                    if len(matches) != 1:
                        raise ValueError("Choose a DE worksheet with gene_id and log2FoldChange, or export the full contrast as TSV. Multiple candidate worksheets are ambiguous.")
                    chosen = matches[0]
            else:
                chosen = book.sheet_names[0]
            return pd.read_excel(book, sheet_name=chosen, dtype=str).fillna("")
    return pd.read_csv(path, sep="," if path.suffix.lower() == ".csv" else "\t", dtype=str, keep_default_na=False).fillna("")


def number(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def tokens(value: Any) -> list[str]:
    return [s for s in re.split(r"[\s,;|/]+", str(value or "").strip()) if s and s.upper() not in {"NA", "NAN", "NONE", "-"}]


def row_text(row: dict[str, Any], fields: list[str | None]) -> str:
    """Return the first meaningful value across equivalent annotation fields."""
    for field in fields:
        if not field:
            continue
        value = row.get(field)
        try:
            if value is None or pd.isna(value):
                continue
        except (TypeError, ValueError):
            pass
        text = str(value).strip()
        if text.casefold() not in {"", "0", "na", "nan", "none", "null", ".", "?", "<na>"}:
            return text
    return ""


def resolve_de_source(config: dict[str, Any]) -> Path:
    """Resolve either an explicit DE result or the normal DE-module output."""
    configured = str(config.get("result_file", "") or "").strip()
    if configured:
        candidate = local_path(configured)
        if candidate.is_file():
            output = local_path(config.get("output_dir"))
            long_result = output / "differential_expression_long.tsv"
            if candidate.resolve() == (output / "differential_expression.tsv").resolve() and long_result.is_file():
                return long_result
            return candidate
    output = local_path(config.get("output_dir"))
    long_result = output / "differential_expression_long.tsv"
    if long_result.is_file():
        return long_result
    fallback = output / "differential_expression.tsv"
    if fallback.is_file():
        return fallback
    requested = configured or "<not configured>"
    raise FileNotFoundError(
        "No differential-expression result is available for KEGG mapping: "
        f"result_file={requested}; fallback={fallback}"
    )


def input_records(config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    source_path = resolve_de_source(config)
    frame = read_table(source_path, str(config.get("kegg_map_result_sheet", "")), de=True)
    # Reuse the visualization studio's bounded, fill-only annotation handling.
    # The finalized identifier bridge records the exact canonical reference
    # inputs used by the analysis; no recursive project-drive search is needed.
    from visualization_studio import (
        _merge_de_annotations, _merge_genome_coordinates,
        _reference_annotation_frames_for_source,
    )
    output_dir = local_path(config.get("output_dir"))
    bridge_path = output_dir / "Functional annotation" / "identifier_bridge.tsv"
    annotation_frames: list[pd.DataFrame] = []
    configured_annotation = str(config.get("annotation_file", "") or "").strip()
    if configured_annotation:
        annotation_path = local_path(configured_annotation)
        if annotation_path.is_file():
            configured_frame = read_table(annotation_path)
            if not configured_frame.empty:
                annotation_frames.append(configured_frame)
    annotation_frames.extend(_reference_annotation_frames_for_source(
        source_path, bridge_path if bridge_path.is_file() else None,
    ))
    frame = _merge_de_annotations(frame, annotation_frames)
    frame = _merge_genome_coordinates(frame, source_path)
    gene_col = column(frame, (str(config.get("result_gene_column", "gene_id")), "gene_id", "GeneID", "gene", "locus_tag"))
    lfc_col = column(frame, (str(config.get("lfc_column", "log2FoldChange")), "log2FoldChange", "logFC", "log2FC"))
    padj_col = column(frame, (str(config.get("padj_column", "padj")), "padj", "FDR", "adj.P.Val", "adjusted_p_value"))
    pvalue_col = column(frame, ("pvalue", "p_value", "P.Value", "pval", "raw_p_value"))
    contrast_col = column(frame, ("contrast", "comparison", "contrast_name"))
    function_cols = list(dict.fromkeys(filter(None, (column(frame, (name,)) for name in ("product", "function", "description", "gene_function", "protein_name")))))
    gene_name_cols = list(dict.fromkeys(filter(None, (column(frame, (name,)) for name in ("gene_name", "gene_symbol", "symbol", "gene", "name")))))
    locus_tag_col = column(frame, ("locus_tag", "locus", "feature_id"))
    seqid_col = column(frame, ("seqid", "contig", "chrom", "chromosome", "replicon"))
    start_col = column(frame, ("start", "gene_start"))
    end_col = column(frame, ("end", "gene_end"))
    strand_col = column(frame, ("strand", "orientation"))
    status_col = column(frame, ("status", "direction", "regulation"))
    if gene_col is None or lfc_col is None:
        raise ValueError("The DE input must contain gene_id and log2FoldChange (or logFC/log2FC). A selected-gene list without fold changes cannot be mapped.")
    warnings = []
    if padj_col is None:
        warnings.append("No adjusted p-value column: expression changes are shown, but significance is unknown.")
    id_names = {"keggid", "kegggeneid", "ko", "koid", "keggko", "locustag", "ec", "ecnumber", "reaction", "reactionid", "uniprot", "uniprotid", "ncbigeneid", "proteinid"}
    id_cols = [c for c in frame.columns if re.sub(r"[^a-z0-9]", "", str(c).lower()) in id_names]
    bridge: dict[str, list[str]] = defaultdict(list)
    mapping = str(config.get("kegg_map_gene_mapping", "")).strip()
    if mapping:
        mapping_frame = read_table(local_path(mapping))
        key = column(mapping_frame, ("gene_id", "input_gene_id", "gene", "locus_tag"))
        targets = [c for c in mapping_frame.columns if re.sub(r"[^a-z0-9]", "", str(c).lower()) in {"keggid", "kegggeneid", "ko", "koid", "keggko", "locustag"} and c != key]
        if key is None or not targets:
            raise ValueError("The optional gene-ID mapping requires gene_id and kegg_id and/or ko_id columns. TERM2GENE is a different file format.")
        for row in mapping_frame.to_dict("records"):
            bridge[str(row[key]).strip()].extend(t for c in targets for t in tokens(row[c]))
    records, seen = [], set()
    for row in frame.to_dict("records"):
        gene = str(row[gene_col]).strip()
        if not gene:
            raise ValueError("The DE table contains an empty gene ID. Remove or correct that row before mapping.")
        contrast = str(row[contrast_col]).strip() if contrast_col else str(config.get("contrast_label", "DE contrast"))
        contrast = contrast or "DE contrast"
        if (gene, contrast) in seen:
            raise ValueError(f"Duplicate gene/contrast: {gene} / {contrast}. Supply one DE result per gene and contrast; values will not be averaged.")
        seen.add((gene, contrast))
        mapping_aliases = sorted(set(bridge.get(gene, [])))
        column_aliases = sorted({t for c in id_cols for t in tokens(row[c])})
        aliases = {gene, *mapping_aliases, *column_aliases}
        # Prefix external IDs only when the column declares their namespace.
        for c in id_cols:
            kind = re.sub(r"[^a-z0-9]", "", str(c).lower())
            namespace = {"uniprot": "uniprot", "uniprotid": "uniprot", "ncbigeneid": "ncbi-geneid", "proteinid": "ncbi-proteinid",
                         "ec": "ec", "ecnumber": "ec", "reaction": "rn", "reactionid": "rn"}.get(kind)
            if namespace:
                aliases.update(f"{namespace}:{t}" for t in tokens(row[c]) if ":" not in t)
                aliases.difference_update(t for t in tokens(row[c]) if t != gene and ":" not in t)
        padj = number(row[padj_col]) if padj_col else None
        if padj is not None and not 0 <= padj <= 1:
            raise ValueError(f"Adjusted p-value outside [0, 1] for {gene} / {contrast}.")
        fold_change = number(row[lfc_col])
        regulation = str(row[status_col]).strip() if status_col else ("missing" if fold_change is None else "upregulated" if fold_change > 0 else "downregulated" if fold_change < 0 else "unchanged")
        normalized_aliases = sorted(aliases)
        records.append({"gene_id": gene, "gene_name": row_text(row, gene_name_cols),
                        "locus_tag": str(row[locus_tag_col]).strip() if locus_tag_col else "", "contrast": contrast,
                        "seqid": str(row[seqid_col]).strip() if seqid_col else "",
                        "start": number(row[start_col]) if start_col else None,
                        "end": number(row[end_col]) if end_col else None,
                        "strand": str(row[strand_col]).strip() if strand_col else "",
                        "log2FoldChange": fold_change, "pvalue": number(row[pvalue_col]) if pvalue_col else None, "padj": padj,
                        "regulation": regulation, "function": row_text(row, function_cols),
                        "ko_ids": sorted({"ko:" + value.removeprefix("ko:") for value in normalized_aliases if re.fullmatch(r"(?:ko:)?K\d{5}", value)}),
                        "kegg_ids": sorted(value for value in normalized_aliases if ":" in value and not value.startswith(("uniprot:", "ncbi-"))),
                        "explicit_kegg_ids": sorted(value for value in column_aliases if ":" in value and not value.startswith(("uniprot:", "ncbi-"))),
                        "mapping_aliases": mapping_aliases,
                        "ids": normalized_aliases})
    if not records:
        raise ValueError("The DE input is empty.")
    return records, warnings


class KeggClient:
    """Small bounded REST client; successful, validated responses are cached."""
    def __init__(self, cache: Path, offline: bool = False, timeout: float = 25):
        self.cache, self.offline, self.timeout = cache, offline, timeout
        self.last_request = 0.0
        self.provenance: list[dict[str, Any]] = []

    def get(self, operation: str, filename: str, validate=None) -> bytes:
        path = self.cache / filename
        data = path.read_bytes() if path.is_file() else None
        cached = data is not None
        if data is not None and validate:
            try:
                validate(data)
            except Exception:
                data = None
                cached = False
        if data is None:
            if self.offline:
                raise FileNotFoundError(f"Cached KEGG file missing or invalid: {path}. Run once with cached-only mode cleared to download it.")
            last_error = None
            success = False
            for attempt in range(2):
                # KEGG requests are spaced below its documented 3 requests/sec.
                time.sleep(max(0, .4 - (time.monotonic() - self.last_request)))
                self.last_request = time.monotonic()
                try:
                    request = urllib.request.Request(f"{API}/{operation}", headers={"User-Agent": "BacterialRNAAnalysis/1.9.77 KEGGPathwayMaps"})
                    with urllib.request.urlopen(request, timeout=self.timeout) as response:
                        data = response.read(MAX_RESPONSE + 1)
                    if not data or len(data) > MAX_RESPONSE:
                        raise ValueError("KEGG returned an empty or oversized response.")
                    if validate:
                        validate(data)
                    atomic_bytes(path, data)
                    success = True
                    break
                except (OSError, ValueError, ET.ParseError) as exc:
                    last_error = exc
                    if isinstance(exc, urllib.error.HTTPError) and exc.code in {400, 404}:
                        break
                    if attempt == 0:
                        time.sleep(1)
            else:
                data = None
            if not success:
                raise RuntimeError(f"KEGG retrieval failed ({API}/{operation}): {last_error}") from last_error
        self.provenance.append({"url": f"{API}/{operation}", "cache_file": str(path), "cached": cached,
                                "sha256": hashlib.sha256(data).hexdigest(), "used_at_utc": datetime.now(timezone.utc).isoformat()})
        return data


def png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        raise ValueError("KEGG image is not a PNG.")
    width, height = struct.unpack(">II", data[16:24])
    if not (0 < width <= 16000 and 0 < height <= 16000):
        raise ValueError("KEGG image dimensions are invalid.")
    from io import BytesIO
    from PIL import Image
    with Image.open(BytesIO(data)) as image:
        image.verify()
    return width, height


def parse_kgml(
    data: bytes, pathway: str, allowed_pathway_numbers: set[str] | None = None,
    gene_ec_relation: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    if b"<!ENTITY" in data.upper():
        raise ValueError("KGML entity declarations are not supported.")
    root = ET.fromstring(data)
    if root.tag != "pathway" or root.get("name", "").removeprefix("path:") != pathway:
        raise ValueError(f"KGML pathway identity does not match {pathway}.")
    expected_org = re.sub(r"\d{5}$", "", pathway)
    if root.get("org") != expected_org:
        raise ValueError(f"KGML organism does not match pathway {pathway}.")
    entries = {e.get("id"): e for e in root.findall("entry")}
    def identifiers(entry, visiting):
        entry_id = entry.get("id")
        if entry_id in visiting:
            return set()
        if entry.get("type") == "group":
            return set().union(*(identifiers(entries[c.get("id")], visiting | {entry_id}) for c in entry.findall("component") if c.get("id") in entries))
        return set(entry.get("name", "").split()) if entry.get("type") in {"gene", "ortholog"} else set()
    nodes, links = [], []
    for entry_id, entry in entries.items():
        if entry.get("type") == "map":
            target_match = re.search(r"(?:path:)?(?:map|ko|[a-z][a-z0-9]{1,5})?(\d{5})", " ".join((entry.get("name", ""), entry.get("link", ""))))
            if target_match:
                target = ("ko" if expected_org == "ko" else expected_org) + target_match.group(1)
                catalog_available = allowed_pathway_numbers is None or is_bacterial_global_pathway(target, allowed_pathway_numbers)
                for gi, graphic in enumerate(entry.findall("graphics")):
                    x, y = number(graphic.get("x")), number(graphic.get("y"))
                    width, height = number(graphic.get("width", 45)), number(graphic.get("height", 17))
                    if None not in (x, y, width, height):
                        links.append({"id": f"{entry_id}.{gi}", "target": target, "label": graphic.get("name", target),
                                      "shape": graphic.get("type", "rectangle"), "x": x, "y": y,
                                      "width": max(1, width), "height": max(1, height),
                                      "catalog_available": catalog_available})
            continue
        ids = sorted(identifiers(entry, set()))
        if not ids:
            continue
        for gi, graphic in enumerate(entry.findall("graphics")):
            kind = graphic.get("type", "rectangle")
            coords = [number(s) for s in graphic.get("coords", "").split(",")] if graphic.get("coords") else []
            if any(s is None for s in coords) or len(coords) % 2:
                coords = []
            x, y = number(graphic.get("x")), number(graphic.get("y"))
            width, height = number(graphic.get("width", 45)), number(graphic.get("height", 17))
            if kind == "line" and len(coords) >= 4:
                xs, ys = coords[0::2], coords[1::2]
                x, y, width, height = (min(xs)+max(xs))/2, (min(ys)+max(ys))/2, max(4,max(xs)-min(xs)), max(4,max(ys)-min(ys))
            if x is None or y is None or width is None or height is None:
                continue
            ec_ids = sorted({
                ec_id.removeprefix("ec:")
                for kegg_id in ids for ec_id in (gene_ec_relation or {}).get(kegg_id, set())
                if re.fullmatch(r"(?:ec:)?[0-9-]+(?:\.[0-9-]+){3}", ec_id)
            })
            native_label = graphic.get("name", "")
            nodes.append({"id": f"{entry_id}.{gi}", "entry_id": entry_id, "type": entry.get("type"), "shape": kind,
                           "x": x, "y": y, "width": max(1,width), "height": max(1,height), "coords": coords,
                           "label": native_label, "display_label": "; ".join(ec_ids) or native_label,
                           "ec_ids": ec_ids, "ids": ids})
    return {"id": pathway, "title": root.get("title", pathway), "organism": root.get("org", ""), "nodes": nodes, "links": links}


def normalized_ids(record: dict[str, Any], organism: str, conversions: dict[str, set[str]]) -> set[str]:
    result = set()
    for value in [*record["ids"], *record.get("validated_kegg_ids", [])]:
        if re.fullmatch(r"(?:ko:)?K\d{5}", value):
            result.add("ko:" + value.removeprefix("ko:"))
        elif value.startswith(organism + ":") and organism != "ko":
            result.add(value)
        elif ":" not in value and organism != "ko":
            result.add(f"{organism}:{value}")
        result.update(conversions.get(value, set()))
    return result


def parse_pathway_links(data: bytes) -> list[tuple[str, str]]:
    """Parse a bounded KEGG link response as (identifier, pathway-number) pairs."""
    result = []
    for raw in data.decode("utf-8-sig").splitlines():
        if not raw.strip():
            continue
        fields = raw.split("\t")
        if len(fields) != 2:
            raise ValueError("KEGG pathway-link response contains a malformed row.")
        source, target = fields
        if source.startswith("path:"):
            source, target = target, source
        match = re.fullmatch(r"path:(?:map|ko|[a-z][a-z0-9]{1,5})?(\d{5})", target.strip())
        if not match:
            raise ValueError("KEGG pathway-link response contains an invalid pathway ID.")
        result.append((source.strip(), match.group(1)))
    return result


def parse_enzyme_links(data: bytes) -> list[tuple[str, str]]:
    """Parse an organism-wide KEGG gene-to-enzyme relation response."""
    result: list[tuple[str, str]] = []
    for raw in data.decode("utf-8-sig").splitlines():
        if not raw.strip():
            continue
        fields = [field.strip() for field in raw.split("\t")]
        if len(fields) != 2:
            raise ValueError("KEGG enzyme-link response contains a malformed row.")
        left, right = fields
        enzyme = left if left.startswith("ec:") else right if right.startswith("ec:") else ""
        gene = right if enzyme == left else left
        if not re.fullmatch(r"ec:[0-9-]+(?:\.[0-9-]+){3}", enzyme) or not re.fullmatch(r"[a-z][a-z0-9]{1,5}:[^\s]+", gene):
            raise ValueError("KEGG enzyme-link response contains an invalid gene or EC identifier.")
        result.append((gene, enzyme))
    return result


def reconstruct_pathways(records: list[dict[str, Any]], organism: str, client: KeggClient, *, return_audit: bool = False):
    """Map this transcriptome through the cached organism relation, then KOs separately."""
    org = organism_code(organism)
    warnings: list[str] = []
    represented: dict[str, set[int]] = defaultdict(set)
    accepted_by_row: dict[int, tuple[str, str]] = {}
    pathways_by_row: dict[int, set[str]] = defaultdict(set)
    candidate_ids: set[str] = set()

    def qualified(value: Any) -> str | None:
        token = str(value or "").strip()
        if not token or re.fullmatch(r"(?:ko:)?K\d{5}", token, re.I):
            return None
        if ":" in token:
            return token if token.startswith(org + ":") else None
        return f"{org}:{token}" if org else None

    relation: dict[str, set[str]] = defaultdict(set)
    relation_available = False
    if org:
        try:
            data = client.get(f"link/pathway/{org}", f"{org}_gene_pathway_relation.tsv", parse_pathway_links)
            for source, number_id in parse_pathway_links(data):
                if source.startswith(org + ":"):
                    relation[source].add(org + number_id)
            relation_available = True
        except Exception as exc:
            warnings.append(f"Organism-wide KEGG gene-to-pathway relation unavailable; using conservative exact-ID batches. {exc}")

    fallback_rows: dict[str, set[int]] = defaultdict(set)
    for index, record in enumerate(records):
        ordered: list[tuple[str, str]] = []
        for value in record.get("explicit_kegg_ids", []):
            if (candidate := qualified(value)):
                ordered.append((candidate, "exact"))
        for value in (record.get("gene_id", ""), record.get("locus_tag", "")):
            if (candidate := qualified(value)):
                ordered.append((candidate, "exact"))
        for value in record.get("mapping_aliases", []):
            if (candidate := qualified(value)):
                ordered.append((candidate, "mapping-file"))
        ordered = list(dict.fromkeys(ordered))
        candidate_ids.update(candidate for candidate, _rule in ordered)
        if relation_available:
            accepted = next(((candidate, rule) for candidate, rule in ordered if candidate in relation), None)
            if accepted is None:
                for value in (record.get("gene_id", ""), record.get("locus_tag", "")):
                    token = str(value or "").strip()
                    match = re.fullmatch(r"(.+)_RS(\d+)", token, re.I)
                    if not match:
                        continue
                    legacy = f"{org}:{match.group(1)}_{match.group(2)}"
                    candidate_ids.add(legacy)
                    if legacy in relation:
                        accepted = (legacy, "refseq-rs-to-kegg-legacy")
                        break
            if accepted:
                accepted_by_row[index] = accepted
                record.setdefault("validated_kegg_ids", []).append(accepted[0])
                for pathway_id in relation[accepted[0]]:
                    represented[pathway_id].add(index)
                    pathways_by_row[index].add(pathway_id)
        else:
            for candidate, _rule in ordered:
                fallback_rows[candidate].add(index)

    def retrieve_batches(identifier_rows: dict[str, set[int]], prefix: str, cache_stem: str) -> None:
        identifiers = sorted(identifier_rows)
        if len(identifiers) > MAX_RECONSTRUCTION_IDENTIFIERS:
            warnings.append(f"Global reconstruction used the first {MAX_RECONSTRUCTION_IDENTIFIERS} of {len(identifiers)} unique {cache_stem} identifiers to keep retrieval bounded.")
            identifiers = identifiers[:MAX_RECONSTRUCTION_IDENTIFIERS]
        for offset in range(0, len(identifiers), 50):
            batch = identifiers[offset:offset + 50]
            digest = hashlib.sha256("\n".join(batch).encode("utf-8")).hexdigest()[:16]
            try:
                data = client.get(f"link/pathway/{'+'.join(batch)}", f"reconstruct_{cache_stem}_{digest}.tsv", parse_pathway_links)
                for source, number_id in parse_pathway_links(data):
                    variants = {source, source.removeprefix("ko:"), "ko:" + source if re.fullmatch(r"K\d{5}", source) else source}
                    rows = set().union(*(identifier_rows.get(candidate, set()) for candidate in variants))
                    for row_index in rows:
                        pathway_id = prefix + number_id
                        represented[pathway_id].add(row_index)
                        pathways_by_row[row_index].add(pathway_id)
                        if row_index not in accepted_by_row:
                            accepted_by_row[row_index] = (source, "ko" if prefix == "ko" else "exact")
                            records[row_index].setdefault("validated_kegg_ids", []).append(source)
            except Exception as exc:
                warnings.append(f"KEGG {cache_stem} reconstruction batch {offset // 50 + 1} was unavailable: {exc}")

    if fallback_rows:
        retrieve_batches(fallback_rows, org or "ko", org or "gene")
    ko_rows: dict[str, set[int]] = defaultdict(set)
    for index, record in enumerate(records):
        ko_ids = list(record.get("ko_ids", []))
        ko_ids.extend(value for value in record.get("ids", []) if re.fullmatch(r"(?:ko:)?K\d{5}", str(value or ""), re.I))
        for raw_ko_id in ko_ids:
            ko_id = "ko:" + re.sub(r"^ko:", "", str(raw_ko_id), flags=re.I).upper()
            ko_rows[ko_id].add(index)
            candidate_ids.add(ko_id)
    if ko_rows:
        retrieve_batches(ko_rows, "ko", "ko")

    audit = []
    for index, record in enumerate(records):
        accepted, rule = accepted_by_row.get(index, ("", ""))
        audit.append({"original_gene_id": record.get("gene_id", ""), "contrast": record.get("contrast", ""),
                      "accepted_kegg_gene_id": accepted, "alias_rule": rule,
                      "pathway_ids": ";".join(sorted(pathways_by_row.get(index, set()))),
                      "status": "matched" if pathways_by_row.get(index) else "unmatched"})
    if not candidate_ids:
        warnings.append("No exact KEGG gene IDs or KO assignments were available for global reconstruction; the global overview can still be displayed without inferred matches.")
    result = (represented, warnings, audit, len(candidate_ids))
    return result if return_audit else result[:2]


def existing_pathway_statistics(output: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Reuse existing pathway-enrichment rows without rerunning enrichment."""
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for candidate in (output / "pathway_enrichment_results.tsv", output / "enrichment_results.tsv"):
        if not candidate.is_file():
            continue
        try:
            frame = read_table(candidate)
        except Exception:
            continue
        id_col = column(frame, ("pathway_id", "ID", "term_id", "pathway"))
        if id_col is None:
            continue
        name_col = column(frame, ("pathway_name", "Description", "term_name", "name"))
        contrast_col = column(frame, ("contrast", "comparison", "contrast_name"))
        count_col = column(frame, ("Count", "gene_count", "mapped_gene_count", "setSize"))
        genes_col = column(frame, ("geneID", "genes", "gene_ids", "members"))
        pvalue_col = column(frame, ("pvalue", "p_value", "P.Value"))
        padj_col = column(frame, ("p.adjust", "padj", "FDR", "adjusted_p_value"))
        source_col = column(frame, ("source", "database", "collection"))
        for row in frame.to_dict("records"):
            raw_id = str(row[id_col]).strip()
            match = re.search(r"(\d{5})$", raw_id)
            if not match or (source_col and str(row[source_col]).strip() and "kegg" not in str(row[source_col]).casefold() and not re.fullmatch(r"(?:map|ko|[a-z][a-z0-9]{1,5})?\d{5}", raw_id, re.I)):
                continue
            genes = tokens(row[genes_col]) if genes_col else []
            result[(match.group(1), str(row[contrast_col]).strip() if contrast_col else "")] = {
                "pathway_name": str(row[name_col]).strip() if name_col else "",
                "enrichment_count": int(number(row[count_col]) or len(genes)) if count_col or genes else None,
                "enrichment_pvalue": number(row[pvalue_col]) if pvalue_col else None,
                "enrichment_padj": number(row[padj_col]) if padj_col else None,
            }
        if result:
            break
    return result


def matched_pathway_rows(represented: dict[str, set[int]], records: list[dict[str, Any]], contrasts: list[str],
                         catalog: list[dict[str, str]], enrichment: dict[tuple[str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    names = {row["pathway_id"]: row["pathway_name"] for row in catalog}
    rows = []
    for pathway_id, indices in represented.items():
        number_id = pathway_id[-5:]
        for contrast in contrasts:
            hits = [records[index] for index in sorted(indices) if records[index]["contrast"] == contrast]
            if not hits:
                continue
            stats = enrichment.get((number_id, contrast), enrichment.get((number_id, ""), {}))
            rows.append({"pathway_id": pathway_id, "pathway_number": number_id,
                         "pathway_name": stats.get("pathway_name") or names.get(number_id, ""), "contrast": contrast,
                         "mapped_gene_count": len({row["gene_id"] for row in hits}),
                         "upregulated_count": len({row["gene_id"] for row in hits if row["log2FoldChange"] is not None and row["log2FoldChange"] > 0}),
                         "downregulated_count": len({row["gene_id"] for row in hits if row["log2FoldChange"] is not None and row["log2FoldChange"] < 0}),
                         "enrichment_count": stats.get("enrichment_count"), "enrichment_pvalue": stats.get("enrichment_pvalue"),
                         "enrichment_padj": stats.get("enrichment_padj"), "available": False})
    return sorted(rows, key=lambda row: (-row["mapped_gene_count"], row["pathway_id"], row["contrast"]))


def global_pathway_ids(represented: dict[str, set[int]], rows: list[dict[str, Any]], organism: str, extra: Any = "",
                       allowed_pathway_numbers: set[str] | None = None,
                       catalog: list[dict[str, str]] | None = None) -> list[str]:
    prefix = organism_code(organism) or "ko"
    default_prefix = prefix if not represented or any(pathway_id.startswith(prefix) for pathway_id in represented) else "ko"
    result = [default_prefix + GLOBAL_DEFAULT_NUMBER]
    overview = sorted(pathway_id for pathway_id in represented if pathway_id[-5:-2] in GLOBAL_OVERVIEW_PREFIXES)
    ranked = list(dict.fromkeys(row["pathway_id"] for row in rows))
    explicit = parse_pathways(extra, organism) if str(extra or "").strip() else []
    for pathway_id in [*overview, *ranked, *explicit]:
        if allowed_pathway_numbers is not None and not is_bacterial_global_pathway(pathway_id, allowed_pathway_numbers):
            continue
        if pathway_id not in result:
            result.append(pathway_id)
    # Global reports embed the bounded, software-curated bacterial catalogue so
    # zero-hit pathways remain openable.  This deliberately does not expand to
    # the full KEGG universe.
    for row in catalog or []:
        pathway_id = prefix + row["pathway_id"]
        if pathway_id not in result:
            result.append(pathway_id)
    return result


def pathway_asset_candidates(pathway_id: str, organism: str, *, allow_reference: bool) -> list[str]:
    """Try a selected-organism map first, then its KO reference equivalent."""
    candidates = [pathway_id]
    org = organism_code(organism)
    if allow_reference and org and pathway_id.startswith(org):
        reference = "ko" + pathway_id[-5:]
        if reference not in candidates:
            candidates.append(reference)
    return candidates


def map_node_label(node: dict[str, Any], records: list[dict[str, Any]], hits: list[int]) -> str:
    """Choose concise on-map text without exposing local locus identifiers."""
    enzyme_labels = [str(value).strip() for value in node.get("ec_ids", []) if str(value).strip()]
    if enzyme_labels:
        return "; ".join(enzyme_labels)

    native = str(node.get("label", "")).strip()
    matched = [records[index] for index in hits]
    private_ids = {
        str(value).strip().casefold()
        for record in matched
        for value in (record.get("gene_id", ""), record.get("locus_tag", ""))
        if str(value).strip()
    }
    private_ids.update(
        str(value).split(":", 1)[-1].strip().casefold()
        for value in node.get("ids", []) if str(value).strip()
    )
    native_tokens = {
        token.strip().casefold()
        for token in re.split(r"[\s,;+]+", native.replace("...", ""))
        if token.strip()
    }
    locus_style = bool(native) and bool(re.fullmatch(
        r"[A-Za-z0-9]+_(?:RS)?\d+(?:\.\.\.)?", native,
    ))
    if native and not locus_style and not (native_tokens and native_tokens.issubset(private_ids)):
        return native

    def useful(values: Iterable[object]) -> list[str]:
        result: list[str] = []
        for value in values:
            text = str(value or "").strip()
            if not text or text.casefold() in {"0", "na", "nan", "none", "unknown"}:
                continue
            if text.casefold() in private_ids or text in result:
                continue
            result.append(text)
        return result

    gene_names = useful(record.get("gene_name", "") for record in matched)
    if gene_names:
        return "; ".join(gene_names)
    ko_labels = useful(
        str(value).removeprefix("ko:")
        for record in matched for value in record.get("ko_ids", [])
    )
    if ko_labels:
        return "; ".join(ko_labels)
    functions = useful(record.get("function", "") for record in matched)
    if functions:
        return "; ".join(functions)
    return "Gene node" if str(node.get("type", "")) in {"gene", "ortholog"} else (native or "Pathway node")


def map_pathway(pathway: dict[str, Any], records: list[dict[str, Any]],
                candidate_ids_by_record: list[set[str]],
                candidate_index: dict[str, set[int]] | None = None) -> tuple[list[dict], list[dict]]:
    index = candidate_index
    if index is None:
        index = defaultdict(set)
        for ri, candidate_ids in enumerate(candidate_ids_by_record):
            for value in candidate_ids:
                index[value].add(ri)
    memberships: dict[int, list[str]] = defaultdict(list)
    node_rows, mapped = [], []
    for node in pathway["nodes"]:
        hits = sorted(set().union(*(index.get(k, set()) for k in node["ids"])))
        node["records"] = hits
        node["map_label"] = map_node_label(node, records, hits)
        for ri in hits:
            memberships[ri].append(node["id"])
        node_rows.append({"pathway_id": pathway["id"], "node_id": node["id"], "label": node["label"],
                          "display_label": node.get("display_label", node["label"]),
                          "map_label": node["map_label"],
                          "ec_ids": ";".join(node.get("ec_ids", [])),
                          "kegg_ids": ";".join(node["ids"]), "shape": node["shape"], "x": node["x"], "y": node["y"],
                          "width": node["width"], "height": node["height"], "matched_genes": len({records[i]["gene_id"] for i in hits})})
    # Unmatched inputs are retained in the separate compact mapping audit.
    # Only construct pathway rows that will actually be emitted, in input order.
    for ri in sorted(memberships):
        record = records[ri]
        common = {k: record[k] for k in ("gene_id", "gene_name", "locus_tag", "seqid", "start", "end", "strand", "contrast", "log2FoldChange", "pvalue", "padj", "regulation", "significant", "function")}
        common.update(ko_ids=";".join(record.get("ko_ids", [])), kegg_ids=";".join(record.get("kegg_ids", [])))
        common.update(pathway_id=pathway["id"], pathway_name=pathway["title"], node_ids=";".join(memberships.get(ri, [])))
        status = "matched" if ri in memberships else "not_on_pathway_or_unmapped"
        if ri in memberships and record["log2FoldChange"] is None:
            status = "matched_missing_fold_change"
        if ri in memberships:
            mapped.append({**common, "status": status})
    return mapped, node_rows


def build_compact_mapping_audit(records: list[dict[str, Any]], mapped: list[dict[str, Any]],
                                pathways: list[dict[str, Any]], unavailable_pathway_ids: set[str],
                                candidate_cache: dict[str, list[set[str]]],
                                reconstruction_audit: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return one deterministic audit row for each input gene/contrast record."""
    reconstruction = {
        (str(row.get("original_gene_id", "")), str(row.get("contrast", ""))): row
        for row in reconstruction_audit
    }
    matches: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for row in mapped:
        key = (str(row.get("gene_id", "")), str(row.get("contrast", "")))
        pathway_id = str(row.get("pathway_id", ""))
        pathway_match = matches[key].setdefault(
            pathway_id,
            {"name": str(row.get("pathway_name", "")), "nodes": set()},
        )
        pathway_match["nodes"].update(token for token in str(row.get("node_ids", "")).split(";") if token)

    unavailable = ";".join(sorted(unavailable_pathway_ids))
    available = bool(pathways)
    audit = []
    for record_index, record in enumerate(records):
        key = (str(record.get("gene_id", "")), str(record.get("contrast", "")))
        record_matches = matches.get(key, {})
        pathway_ids = sorted(record_matches)
        pathway_names = [record_matches[pathway_id]["name"] for pathway_id in pathway_ids if record_matches[pathway_id]["name"]]
        node_context = []
        for pathway_id in pathway_ids:
            node_ids = sorted(record_matches[pathway_id]["nodes"])
            if node_ids:
                node_context.append(f"{pathway_id}:{','.join(node_ids)}")
        candidates = set()
        for organism in sorted(candidate_cache):
            candidates.update(candidate_cache[organism][record_index])
        reconstruction_row = reconstruction.get(key, {})
        status = (
            "matched_missing_fold_change" if pathway_ids and record.get("log2FoldChange") is None else
            "matched" if pathway_ids else
            "not_on_loaded_pathways_or_unmapped" if available else
            "no_available_pathways"
        )
        audit.append({
            "gene_id": record.get("gene_id", ""),
            "gene_name": record.get("gene_name", ""),
            "locus_tag": record.get("locus_tag", ""),
            "contrast": record.get("contrast", ""),
            "log2FoldChange": record.get("log2FoldChange"),
            "pvalue": record.get("pvalue"),
            "padj": record.get("padj"),
            "regulation": record.get("regulation", ""),
            "significant": record.get("significant", False),
            "function": record.get("function", ""),
            "ko_ids": ";".join(record.get("ko_ids", [])),
            "kegg_ids": ";".join(record.get("kegg_ids", [])),
            "accepted_kegg_gene_id": reconstruction_row.get("accepted_kegg_gene_id", ""),
            "alias_rule": reconstruction_row.get("alias_rule", ""),
            "candidate_ids": ";".join(sorted(candidates)),
            "matched_pathway_count": len(pathway_ids),
            "matched_pathway_ids": ";".join(pathway_ids),
            "matched_pathway_names": ";".join(pathway_names),
            "matched_node_ids": ";".join(node_context),
            "unavailable_pathway_ids": unavailable,
            "status": status,
        })
    return audit


def write_tables(output: Path, summaries, matched_pathways, mapped, audit, nodes, reconstruction_audit) -> None:
    columns = [
        ["pathway_id", "contrast", "title", "status", "input_genes", "matched_genes", "upregulated_genes", "downregulated_genes", "coloured_genes", "unmatched_genes", "message", "native_gene_nodes", "mapped_nodes", "significant_genes", "missing_de_genes", "coverage_percent"],
        ["pathway_id", "pathway_number", "pathway_name", "contrast", "mapped_gene_count", "upregulated_count", "downregulated_count", "enrichment_count", "enrichment_pvalue", "enrichment_padj", "available"],
        ["pathway_id", "pathway_name", "gene_id", "gene_name", "locus_tag", "seqid", "start", "end", "strand", "contrast", "log2FoldChange", "pvalue", "padj", "regulation", "significant", "function", "ko_ids", "kegg_ids", "node_ids", "status"],
        MAPPING_AUDIT_COLUMNS,
        ["pathway_id", "node_id", "label", "display_label", "map_label", "ec_ids", "kegg_ids", "shape", "x", "y", "width", "height", "matched_genes"],
        ["original_gene_id", "contrast", "accepted_kegg_gene_id", "alias_rule", "pathway_ids", "status"],
    ]
    for (_, filename), rows, names in zip(TABLES, (summaries, matched_pathways, mapped, audit, nodes, reconstruction_audit), columns):
        pd.DataFrame(rows, columns=names).to_csv(output / filename, sep="\t", index=False)


def update_workbook(output: Path) -> None:
    """Replace only this operation's sheets, retaining other analysis sheets."""
    from openpyxl import Workbook, load_workbook
    from finalize_results import write_frame, workbook_name
    target = output / workbook_name("de", {})
    workbook = load_workbook(target) if target.is_file() else Workbook()
    if workbook.sheetnames == ["Sheet"] and workbook.active.max_row == 1:
        workbook.remove(workbook.active)
    for title, filename in TABLES:
        for old in list(workbook.sheetnames):
            if old == title or re.fullmatch(re.escape(title) + r" \d+", old):
                del workbook[old]
        frame = pd.read_csv(output / filename, sep="\t", keep_default_na=False)
        if frame.empty:
            workbook.create_sheet(title).append(list(frame.columns))
        else:
            write_frame(workbook, title, frame)
    temporary = target.with_name(target.stem + ".tmp.xlsx")
    workbook.save(temporary)
    workbook.close()
    temporary.replace(target)


def run(config: dict[str, Any], *, standalone: bool = False) -> dict[str, Any]:
    output = local_path(config["output_dir"])
    output.mkdir(parents=True, exist_ok=True)
    map_mode = str(config.get("kegg_map_mode", "specific") or "specific").strip().casefold()
    if map_mode not in {"global", "specific"}:
        raise ValueError("KEGG map mode must be global or specific.")
    organism = str(config.get("integrated_kegg_organism", ""))
    catalog = load_pathway_catalog()
    records, warnings = input_records(config)
    if any(not row["function"] for row in records):
        from visualization_studio import _member_annotation_lookup
        annotations = _member_annotation_lookup(output)
        for row in records:
            if not row["function"]:
                row["function"] = str(annotations.get(row["gene_id"], {}).get("function", ""))
    padj_cutoff, lfc_cutoff = number(config.get("padj_cutoff", .05)), number(config.get("lfc_cutoff", 1))
    if padj_cutoff is None or not 0 <= padj_cutoff <= 1 or lfc_cutoff is None or lfc_cutoff < 0:
        raise ValueError("Mapping requires a valid adjusted p-value cutoff [0,1] and a non-negative absolute log2 fold-change cutoff.")
    for row in records:
        row["significant"] = row["padj"] is not None and row["padj"] <= padj_cutoff and row["log2FoldChange"] is not None and abs(row["log2FoldChange"]) >= lfc_cutoff
        row["source_regulation"] = row["regulation"]
        row["regulation"] = ("Missing DE" if row["log2FoldChange"] is None else
                             "Not significant" if not row["significant"] else
                             "Up" if row["log2FoldChange"] > 0 else "Down")
    cache_root = local_path(config.get("kegg_map_cache_dir") or os.environ.get("BRA_DATABASE_LIBRARY") or (Path.home()/".local/share/prok-rnaseq/Database Library"))
    client = KeggClient(cache_root / "KEGG" / "Pathway maps", truth(config.get("kegg_map_offline", False)))
    gene_ec_relation: dict[str, set[str]] = defaultdict(set)
    selected_organism = organism_code(organism)
    if selected_organism:
        try:
            enzyme_data = client.get(
                f"link/enzyme/{selected_organism}",
                f"{selected_organism}_gene_enzyme_relation.tsv",
                parse_enzyme_links,
            )
            for gene_id, ec_id in parse_enzyme_links(enzyme_data):
                gene_ec_relation[gene_id].add(ec_id)
        except Exception as exc:
            warnings.append(
                "Organism-wide KEGG gene-to-enzyme relation unavailable; "
                f"native node labels are retained. {exc}"
            )
    contrasts = list(dict.fromkeys(r["contrast"] for r in records))
    represented: dict[str, set[int]] = {}
    matched_pathways: list[dict[str, Any]] = []
    reconstruction_audit: list[dict[str, Any]] = []
    reconstruction_candidate_count = 0
    global_allowed_numbers: set[str] | None = None
    if map_mode == "global":
        reconstruction_result = reconstruct_pathways(records, organism, client, return_audit=True)
        if len(reconstruction_result) == 2:  # compatibility with focused test/extension mocks
            represented, reconstruction_warnings = reconstruction_result
        else:
            represented, reconstruction_warnings, reconstruction_audit, reconstruction_candidate_count = reconstruction_result
        warnings.extend(reconstruction_warnings)
        represented, excluded_pathways = filter_bacterial_reconstructed_pathways(represented, catalog)
        if excluded_pathways:
            warnings.append(
                f"Filtered {len(excluded_pathways)} non-bacterial pathway(s) from the reconstructed global view."
            )
        global_allowed_numbers = bacterial_global_pathway_numbers(catalog)
        matched_pathways = matched_pathway_rows(represented, records, contrasts, catalog, existing_pathway_statistics(output))
        pathway_ids = global_pathway_ids(
            represented, matched_pathways, organism, config.get("kegg_map_pathway_ids", ""),
            global_allowed_numbers, catalog,
        )
    else:
        pathway_ids = parse_pathways(config.get("kegg_map_pathway_ids"), organism)
    pathways, summaries, mapped, nodes = [], [], [], []
    conversion_cache: dict[str, dict[str, set[str]]] = {}
    candidate_cache: dict[str, list[set[str]]] = {}
    candidate_indexes: dict[str, dict[str, set[int]]] = {}
    contrast_totals = {contrast: sum(r["contrast"] == contrast for r in records) for contrast in contrasts}
    unavailable_pathway_ids: set[str] = set()
    unavailable_pathway_reasons: dict[str, str] = {}
    loaded_pathway_ids: set[str] = set()
    for requested_pid in pathway_ids:
        print(f"KEGG_MAP\t{requested_pid}\tRetrieving native diagram and mapping measured genes", flush=True)
        try:
            retrieval_errors: list[str] = []
            pathway = None
            png = None
            pid = requested_pid
            for candidate_pid in pathway_asset_candidates(requested_pid, organism, allow_reference=map_mode == "global"):
                if candidate_pid in loaded_pathway_ids:
                    pathway = "already-loaded"
                    pid = candidate_pid
                    break
                try:
                    kgml = client.get(
                        f"get/{candidate_pid}/kgml", f"{candidate_pid}.kgml",
                        lambda data, candidate_pid=candidate_pid: parse_kgml(data, candidate_pid, global_allowed_numbers, gene_ec_relation),
                    )
                    candidate_pathway = parse_kgml(kgml, candidate_pid, global_allowed_numbers, gene_ec_relation)
                    candidate_png = client.get(f"get/{candidate_pid}/image", f"{candidate_pid}.png", png_size)
                    pathway, png, pid = candidate_pathway, candidate_png, candidate_pid
                    break
                except Exception as candidate_error:
                    retrieval_errors.append(f"{candidate_pid}: {candidate_error}")
            if pathway == "already-loaded":
                if pid != requested_pid:
                    warnings.append(f"{requested_pid}: using already embedded KEGG reference pathway {pid}.")
                continue
            if pathway is None or png is None:
                raise RuntimeError("; ".join(retrieval_errors) or "No KEGG pathway asset candidate was available.")
            pathway["requested_id"] = requested_pid
            pathway["map_scope"] = "KEGG reference map" if pid.startswith("ko") and selected_organism else "Organism-specific map" if selected_organism else "KEGG reference map"
            pathway["reference_for"] = requested_pid if pid != requested_pid else ""
            if pid != requested_pid:
                warnings.append(f"{requested_pid}: organism-specific pathway unavailable; loaded {pid} as a KEGG reference map.")
            pathway["width"], pathway["height"] = png_size(png)
            pathway["image"] = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            pathway["url"] = f"https://www.kegg.jp/pathway/{pid}"
            org = pathway["organism"]
            if org not in conversion_cache:
                conversions: dict[str, set[str]] = defaultdict(set)
                if org != "ko":
                    namespaces = {v.split(":", 1)[0] for r in records for v in r["ids"] if v.startswith(("uniprot:","ncbi-geneid:","ncbi-proteinid:"))}
                    for namespace in sorted(namespaces):
                        try:
                            lines = client.get(f"conv/{org}/{namespace}", f"{org}_{namespace}.tsv").decode("utf-8").splitlines()
                            for line in lines:
                                pair = line.split("\t")
                                if len(pair) == 2:
                                    a,b=pair
                                    if a.startswith(org+":"): a,b=b,a
                                    if b.startswith(org+":"): conversions[a].add(b)
                        except Exception as exc:
                            warnings.append(f"{pid}: external ID conversion unavailable; exact gene IDs still used. {exc}")
                conversion_cache[org] = conversions
            if org not in candidate_cache:
                candidate_cache[org] = [normalized_ids(record, org, conversion_cache[org]) for record in records]
                index: dict[str, set[int]] = defaultdict(set)
                for ri, candidate_ids in enumerate(candidate_cache[org]):
                    for value in candidate_ids:
                        index[value].add(ri)
                candidate_indexes[org] = index
            m, n = map_pathway(pathway, records, candidate_cache[org], candidate_indexes[org])
            mapped.extend(m); nodes.extend(n)
            pathways.append(pathway)
            loaded_pathway_ids.add(pid)
            for contrast in contrasts:
                total = contrast_totals[contrast]
                hits = [r for r in m if r["contrast"] == contrast]
                native_gene_nodes = sum(bool(node.get("ids")) for node in pathway["nodes"])
                mapped_nodes = len({node_id for row in hits for node_id in row["node_ids"].split(";") if node_id})
                summaries.append({"pathway_id":pid,"contrast":contrast,"title":pathway["title"],"status":"mapped" if hits else "no_matches",
                                  "input_genes":total,"matched_genes":len(hits),
                                  "upregulated_genes":sum(r["regulation"] == "Up" for r in hits),
                                  "downregulated_genes":sum(r["regulation"] == "Down" for r in hits),
                                  "coloured_genes":sum(r["log2FoldChange"] is not None for r in hits),
                                  "unmatched_genes":total-len(hits),"native_gene_nodes":native_gene_nodes,"mapped_nodes":mapped_nodes,
                                  "significant_genes":sum(r["significant"] for r in hits),
                                  "missing_de_genes":sum(r["log2FoldChange"] is None for r in hits),
                                  "coverage_percent":round(100*mapped_nodes/native_gene_nodes,2) if native_gene_nodes else None,
                                  "message":"" if hits else f"No exact gene/KO matches among {total} input genes and {native_gene_nodes} native gene/KO nodes in {pid} ({org}). Check identifiers and the optional gene-ID mapping; DE values and unmatched genes are not assumed unchanged."})
        except Exception as exc:
            message = str(exc)
            unavailable_pathway_ids.add(requested_pid)
            unavailable_pathway_reasons[requested_pid] = message
            warnings.append(f"{requested_pid}: {message}")
            summaries.append({"pathway_id":requested_pid,"contrast":"","title":"","status":"unavailable","input_genes":len(records),"matched_genes":0,
                              "upregulated_genes":0,"downregulated_genes":0,"coloured_genes":0,"unmatched_genes":"","message":message})
    audit = build_compact_mapping_audit(
        records, mapped, pathways, unavailable_pathway_ids, candidate_cache, reconstruction_audit
    )
    available = {pathway["id"]: pathway for pathway in pathways}
    available_numbers = {pathway_id[-5:] for pathway_id in available}
    for pathway in pathways:
        for link in pathway.get("links", []):
            # Native KGML geometry is retained even when the linked diagram is
            # not embedded.  Availability is a viewer-state property, not a
            # parsing filter, and number matching normalizes map/ko/organism IDs.
            link["available"] = str(link.get("target", ""))[-5:] in available_numbers
    for row in matched_pathways:
        row["available"] = row["pathway_id"][-5:] in available_numbers
        if not row["pathway_name"] and row["available"]:
            row["pathway_name"] = next(pathway["title"] for pathway in pathways if pathway["id"][-5:] == row["pathway_id"][-5:])
    global_id = (pathways[0]["id"] if map_mode == "global" and pathways else pathway_ids[0]) if map_mode == "global" else (organism_code(organism) or "ko") + GLOBAL_DEFAULT_NUMBER
    initial_path = next((index for index, pathway in enumerate(pathways) if pathway["id"] == global_id), 0)
    reconstruction_diagnostic = {"organism": organism_code(organism) or "ko", "input_identifiers": len(records),
                                 "candidate_identifiers": reconstruction_candidate_count,
                                 "matched_identifiers": sum(row["status"] == "matched" for row in reconstruction_audit),
                                 "unmatched_identifiers": sum(row["status"] == "unmatched" for row in reconstruction_audit),
                                 "represented_pathways": len(represented),
                                 "unmatched_sample": [row["original_gene_id"] for row in reconstruction_audit if row["status"] == "unmatched"][:8]}
    if map_mode == "global" and not represented:
        warnings.append("KEGG reconstruction matched 0 represented pathways: " + json.dumps(reconstruction_diagnostic, ensure_ascii=False))
    source_path = resolve_de_source(config)
    payload = {"schema_version":2,"map_mode":map_mode,"catalog":catalog,"organism_prefix":selected_organism or "ko","global_pathway_id":global_id,"initialPath":initial_path,
               "pathways":pathways,"matched_pathways":matched_pathways,"records":records,"contrasts":contrasts,"summary":summaries,"warnings":warnings,
               "unavailable_pathway_reasons":unavailable_pathway_reasons,
               "reconstruction_audit":reconstruction_audit,"reconstruction_diagnostic":reconstruction_diagnostic,
               "padj_cutoff":padj_cutoff,"lfc_cutoff":lfc_cutoff,"generated_at":datetime.now(timezone.utc).isoformat(),"provenance":client.provenance,
               "source_table":str(source_path),"source_sha256":hashlib.sha256(source_path.read_bytes()).hexdigest()}
    write_tables(output, summaries, matched_pathways, mapped, audit, nodes, reconstruction_audit)
    technical = output / "Intermediate files" / "KEGG pathway maps"
    write_json(technical / "mapping data.json", payload)
    template = Path(__file__).with_name("kegg_pathway_viewer.html").read_text(encoding="utf-8")
    # JSON is data, never executable HTML; neutralize script-closing text in annotations.
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c").replace("\u2028","\\u2028").replace("\u2029","\\u2029")
    atomic_bytes(output / "Figures" / VIEWER_NAME, template.replace("__KEGG_MAP_DATA__", encoded).encode("utf-8"))
    if standalone:
        update_workbook(output)
        from visualization_studio import build_static_report
        build_static_report("de", output)
    print(f"KEGG_MAP_RESULT\t{len(pathways)}/{len(pathway_ids)} diagrams available; {len(mapped)} mapped gene/contrast rows", flush=True)
    for warning in warnings:
        print(f"WARNING\t{warning}", flush=True)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--standalone", action="store_true", help="Update the DE workbook and interactive report without rerunning differential-expression statistics")
    args = parser.parse_args()
    try:
        payload = run(json.loads(args.config.read_text(encoding="utf-8-sig")), standalone=args.standalone)
        return 0 if payload["pathways"] else 2
    except Exception as exc:
        print(f"ERROR: KEGG pathway mapping: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
