#!/usr/bin/env python3
"""Portable, observed-artifact maps; never runs or recalculates an analysis."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
import os
import stat
from pathlib import Path
import re
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
APPLICATION = HERE.parents[2]
MAP_NAME = "Analysis Files Map.html"
MANIFEST_NAME = "Analysis Files Map.json"
MANIFEST_PATH = Path("Intermediate files") / "Metadata" / MANIFEST_NAME
SAFE_SUFFIXES = {".html", ".htm", ".json", ".tsv", ".csv", ".xlsx", ".txt", ".log", ".md", ".pdf", ".svg", ".png", ".jpg", ".fasta", ".fa", ".faa", ".fna", ".gff", ".gff3", ".gtf", ".bed", ".bedgraph", ".bw", ".bam", ".bai", ".xml", ".sha256", ".zip", ".gz", ".rds", ".npz"}
NODES = {
    "inputs": ("Inputs and configuration", "Retained references, mappings, sample metadata and configured inputs."),
    "processing": ("RNA-seq processing", "Read QC, optional basecalling, alignment and strand-aware counting."),
    "evidence": ("Reusable evidence", "Retained counts, alignments, coverage and cross-module handoffs."),
    "de": ("Differential expression", "Configured contrasts and native differential-expression statistics."),
    "functional": ("Functional enrichment", "GO/KEGG ORA or native ranked GSEA; available semantic views."),
    "network": ("Co-expression and PPI", "Selected expression-network inference and optional STRING evidence."),
    "operon": ("Operons and transcription units", "Optional rSeqTU, OpDetect or TU-architecture evidence."),
    "discovery": ("Transcript discovery", "Optional strand-aware transcript and sRNA candidates."),
    "figures": ("Interactive figures", "Cached visualization of retained scientific results, not a new analysis."),
    "exports": ("Results and diagnostics", "Verified workbooks, reports, logs, manifests and publication resources."),
}
EDGES = [("inputs", "processing"), ("inputs", "operon"), ("processing", "evidence"), ("evidence", "de"), ("evidence", "functional"), ("evidence", "network"), ("evidence", "operon"), ("evidence", "discovery"), ("de", "functional"), ("de", "figures"), ("functional", "figures"), ("network", "figures"), ("figures", "exports")]


def software_inventory(application: Path) -> dict[str, list[dict]]:
    """Read declared environments offline; declaration is never an install claim."""
    inventory = {key: [] for key in NODES}
    roles = {
        "processing": ("fastqc", "fastp", "cutadapt", "multiqc", "bowtie2", "bwa-mem2", "hisat2", "minimap2", "winnowmap", "meryl", "nanoplot", "chopper", "pigz", "seqkit"),
        "evidence": ("samtools", "subread", "htseq", "deeptools", "pybigwig", "pysam", "bedtools"),
        "de": ("bioconductor-deseq2", "bioconductor-edger", "bioconductor-limma"),
        "functional": ("bioconductor-clusterprofiler", "bioconductor-gosemsim", "bioconductor-fgsea", "bioconductor-topgo", "diamond"),
        "network": ("r-wgcna", "bioconductor-cemitool", "bioconductor-genie3", "networkx"),
        "discovery": ("infernal", "prodigal"),
        "figures": ("plotly", "cairosvg", "pillow", "r-ggplot2", "matplotlib"),
        "exports": ("openpyxl", "jinja2", "python-docx"),
    }
    aliases = {"bioconductor-deseq2": "DESeq2", "bioconductor-edger": "edgeR", "bioconductor-limma": "limma", "bioconductor-clusterprofiler": "clusterProfiler", "bioconductor-gosemsim": "GOSemSim", "bioconductor-fgsea": "fgsea", "bioconductor-topgo": "topGO", "r-wgcna": "WGCNA", "bioconductor-cemitool": "CEMiTool", "bioconductor-genie3": "GENIE3"}
    environments = [
        ("core", "App/environment/environment-core.yml"),
        ("downstream", "Modules/Shared Downstream Components/App/environment-downstream.yml"),
        ("OpDetect", "Modules/Operon Prediction Suite/Applications/OpDetect/App/environment.yml"),
    ]
    for runtime, relative in environments:
        source = application / relative
        in_dependencies = False
        for number, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1):
            if line.strip() == "dependencies:":
                in_dependencies = True
                continue
            match = re.fullmatch(r"\s+-\s+([A-Za-z0-9_.-]+)([^#]*?)(?:\s+#.*)?", line)
            if not in_dependencies or not match or match[1] == "pip" and match[2].strip() == ":":
                continue
            package, constraint = match[1], match[2].strip()
            node = "operon" if runtime == "OpDetect" else next((key for key, packages in roles.items() if package in packages), "processing" if runtime == "core" else "figures")
            category = "R / Bioconductor" if package.startswith(("r-", "bioconductor-")) else "Scientific tool" if any(package in names for key, names in roles.items() if key in {"processing", "evidence", "discovery"}) else "Python / runtime support"
            inventory[node].append({"name": aliases.get(package, package), "package": package,
                "purpose": NODES[node][1], "role": node, "category": category,
                "declared_constraint": constraint or "not pinned", "installed_version": None,
                "status": "declared dependency; installed version not verified; not bundled",
                "runtime": runtime, "optional": runtime == "OpDetect",
                "connectivity": "local analysis after environment setup; installation needs package sources",
                "evidence": {"path": relative, "line": number}})
    renderer = "Modules/Shared Downstream Components/R/install_go_renderer.R"
    for name in ("simplifyEnrichment", "ComplexHeatmap", "circlize"):
        inventory["functional"].append({"name": name, "package": name, "purpose": "Optional cached GO binary-cut semantic visualization", "role": "functional", "category": "R / Bioconductor", "declared_constraint": "same-R compatible renderer overlay", "installed_version": None, "status": "optional declaration; installed version not verified; not bundled", "runtime": "downstream", "optional": True, "connectivity": "local rendering after optional setup", "evidence": {"path": renderer, "line": 8}})
    inventory["inputs"].append({"name": "Shared reference databases", "purpose": "Organism-specific references and optional online annotation", "role": "inputs", "category": "Reference data", "declared_constraint": "user-selected database/release", "installed_version": None, "status": "not bundled; availability depends on project/cache", "runtime": "core / downstream", "optional": True, "connectivity": "local references; KEGG / UniProt / STRING live requests are online", "evidence": {"path": "Documentation/Additional annotation databases.md"}})
    inventory["inputs"].append({"name": "Windows PowerShell", "purpose": "Windows GUI and module routing", "role": "inputs", "category": "Windows UI", "declared_constraint": "5.1", "installed_version": None, "status": "host requirement; not bundled", "runtime": "Windows UI", "optional": False, "connectivity": "offline GUI and guide viewing", "evidence": {"path": "App/rnaseq_gui.ps1"}})
    return inventory


def artifact(root: Path, path: Path, page_dir: Path) -> dict | None:
    """Links are existing files/folders inside the resolved allowed root only."""
    target = path.resolve()
    if not target.is_relative_to(root):
        return None
    try:
        metadata = target.stat()
    except OSError:
        # Preserve Path.exists() error handling on inaccessible or unusual paths.
        if not target.exists():
            return None
        raise
    regular_file = stat.S_ISREG(metadata.st_mode)
    if regular_file and target.suffix.lower() not in SAFE_SUFFIXES:
        return None  # Never offer executable/script launch actions.
    relative = target.relative_to(root).as_posix()
    href = quote(Path(os.path.relpath(target, page_dir)).as_posix(), safe="/")
    return {"path": relative, "href": href, "kind": "folder" if stat.S_ISDIR(metadata.st_mode) else "file", "bytes": metadata.st_size if regular_file else None, "cache_resource": any(word in relative.lower() for word in ("cache", "snapshot", "mapping data"))}


def groups_for(path: str) -> set[str]:
    name = path.lower()
    groups = {"exports"}
    if name.endswith((".html", ".htm", ".svg", ".png", ".jpg")):
        groups.add("figures")
    if any(word in name for word in ("configuration", "reference", "metadata", "gene_to_go", "gene to go")) or name.endswith((".fasta", ".fa", ".faa", ".fna", ".gff", ".gff3", ".gtf")):
        groups.add("inputs")
    if any(word in name for word in ("counts", "coverage", "bedgraph", "inputs for other modules", "bam-bai-igv")) or name.endswith((".bam", ".bai", ".bw")):
        groups.add("evidence")
    if any(word in name for word in ("qc analysis", "counts & annotation", "rna-seq counts", "rna-seq qc and alignment", "run manifest")):
        groups.add("processing")
    if any(word in name for word in ("differential expression", "edger analysis results", "deseq2 analysis results", "limma", "volcano", "ma interactive")) and "inputs for other modules" not in name:
        groups.add("de")
    if any(word in name for word in ("enrichment", "gsea", "go binary", "go semantic", "gene_to_go", "kegg", "richfactor")) and "inputs for other modules" not in name:
        groups.add("functional")
    if any(word in name for word in ("network", "co-expression", "coexpression", "string", "module eigengene", "module assignment")) and "inputs for other modules" not in name:
        groups.add("network")
    if any(word in name for word in ("operon", "rseqtu", "opdetect", "tu architecture")):
        groups.add("operon")
    if any(word in name for word in ("predicted transcript", "candidate srna", "antisense")):
        groups.add("discovery")
    return groups


def build_manifest(root: Path, mode: str, config: dict | None = None, page_dir: Path | None = None) -> dict:
    root = root.resolve(strict=True)
    page_dir = (page_dir or root).resolve()
    if not page_dir.is_relative_to(root):
        raise ValueError("Map must be inside the allowed output root")
    config = config or {}
    nodes = {key: {"id": key, "title": title, "calculation": description, "status": "not run", "files": [], "inputs": [], "method": "", "note": "No corresponding artifact retained; this is not evidence of execution."} for key, (title, description) in NODES.items()}
    excluded = {MAP_NAME, MANIFEST_NAME}
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name in excluded or any(part in {".git", "__pycache__", ".codex"} for part in path.relative_to(root).parts):
            continue
        record = artifact(root, path, page_dir)
        if record is None:
            continue
        files.append(record)
        for key in groups_for(record["path"]):
            nodes[key]["files"].append(record)
    expected = {"processing": {"processing"}, "de": {"de"}, "enrichment": {"functional"}, "network": {"network"}, "combined": {"functional", "network"}}.get(mode, set())
    for key, node in nodes.items():
        if node["files"]:
            node["status"] = "produced"
            node["note"] = "Artifacts exist in this folder; retained/cached files do not prove fresh computation."
        elif key in expected or key in {"figures", "exports"}:
            node["status"] = "missing"
            node["note"] = "Expected for this selected mode, but no corresponding retained artifact was found."
    # Whitelist scientific choices only; never serialize the entire configuration.
    methods = config.get("methods", {}) if isinstance(config.get("methods"), dict) else {}
    for key, field in (("de", "engine"), ("functional", "enrichment_method"), ("network", "network_method")):
        value = str(config.get(field, "")).strip() if key != "de" or mode == "de" else ""
        if value and len(value) <= 80 and re.fullmatch(r"[A-Za-z0-9_. +/()-]+", value) and not re.match(r"[A-Za-z]:|/|https?", value):
            nodes[key]["method"] = value
    nodes["processing"]["method"] = ", ".join(f"{key}: {value}" for key, value in methods.items() if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,60}", key) and re.fullmatch(r"[A-Za-z0-9_.+-]{1,60}", value))
    parameters = {key: value for key in ("padj_cutoff", "lfc_cutoff", "min_count", "min_samples", "p_adjust_method", "reference_level", "test_level") if isinstance(value := config.get(key), (int, float, bool)) or isinstance(value, str) and len(value) <= 80 and re.fullmatch(r"[A-Za-z0-9_. +()-]+", value)}
    for key, value in config.items():
        if not key.endswith(("_file", "_fasta", "_gff")) or not isinstance(value, str) or not value.strip():
            continue
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = root / candidate
        record = artifact(root, candidate, page_dir)
        nodes["inputs"]["inputs"].append(record or {"path": "External input (not bundled)", "kind": "unavailable", "parameter": key})
    edges = [{"from": source, "to": target, "kind": "capability/handoff; execution not inferred", "active": nodes[source]["status"] == nodes[target]["status"] == "produced"} for source, target in EDGES]
    for node in nodes.values():
        parents = sorted({str(Path(record["path"]).parent) for record in node["files"]})
        node["folders"] = [record for parent in parents if (record := artifact(root, root / parent, page_dir))]
    stages = []
    log = root / "Analysis log.log"
    if log.is_file() and log.resolve().is_relative_to(root):
        with log.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                match = re.fullmatch(r"STAGE END\t([0-9TZ:.-]+)\t([A-Za-z0-9 /()-]{1,100})\tstatus=(completed|failed|cancelled)\texit=(\d+)\tduration_seconds=(\d+)\s*", line)
                if match:
                    time, label, status, code, duration = match.groups()
                    stages.append({"time": time, "label": label, "status": status, "exit": int(code), "duration_seconds": int(duration)})
    return {"schema_version": 1, "title": "Analysis files · " + mode, "mode": mode, "generated_utc": datetime.now(timezone.utc).isoformat(), "root_href": quote(Path(os.path.relpath(root, page_dir)).as_posix(), safe="/") + "/", "nodes": list(nodes.values()), "edges": edges, "files": files, "parameters": parameters, "measured_stages": stages, "notice": "Observed file snapshot. Optional branches are capabilities, not execution claims. Move the complete folder; regenerate this map after deleting or adding outputs."}


def render_map(manifest: dict, destination: Path) -> None:
    template = (HERE / "analysis_map_template.html").read_text(encoding="utf-8")
    adapter = (HERE / "analysis_map_links.js").read_text(encoding="utf-8")
    payload = json.dumps(manifest, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    title = html.escape(manifest["title"])
    template = template.replace("<html lang=\"en\" data-theme=\"dark\"", "<html lang=\"en\" data-theme=\"light\"", 1)
    template = template.replace("Bacterial RNA Analysis · Software workflow", title)
    # A new map defaults light; the existing viewer still supports theme switching.
    template = template.replace("var theme = null;", "var theme = 'light';", 1)
    destination.write_text(template.replace("</body>", f'<script id="bra-file-manifest" type="application/json">{payload}</script>\n<script>{adapter}</script>\n</body>', 1), encoding="utf-8")


def generate_map(root: Path, mode: str, config: dict | None = None, *, compact_retained: bool = False) -> Path:
    root = root.resolve(strict=True)
    if compact_retained and mode in {"de", "enrichment", "network", "combined"}:
        from result_storage import compact_retained_outputs
        compact_retained_outputs(root)
    manifest = build_manifest(root, mode, config)
    manifest["schema_version"] = 2
    manifest["map_manifest_path"] = MANIFEST_PATH.as_posix()
    manifest["legacy_root_manifest_retained"] = (root / MANIFEST_NAME).is_file()
    metadata = root / MANIFEST_PATH
    if not metadata.resolve().is_relative_to(root):
        raise ValueError("Map metadata must be inside the allowed output root")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    render_map(manifest, root / MAP_NAME)
    metadata.write_text(json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    return root / MAP_NAME


def generate_software_map(application: Path = APPLICATION) -> Path:
    application = application.resolve(strict=True)
    page_dir = application / "Documentation"
    manifest = {"schema_version": 2, "mode": "software", "title": "Bacterial RNA Analysis · Software workflow", "root_href": "../", "files": [], "nodes": [{"id": key, "title": title, "calculation": description} for key, (title, description) in NODES.items()], "edges": [{"from": source, "to": target, "kind": "capability/handoff; execution not inferred"} for source, target in EDGES], "notice": "Stable WSL edition · declared packages are not bundled or certified installed. Select a node for methods, dependencies and verified relative paths. For actual run files use that run's Analysis Files Map."}
    inventory = software_inventory(application)
    docs = {
        "inputs": ["Examples/samples_template.csv", "Examples/project_config.example.json"],
        "processing": ["Documentation/RNA-seq Processing Guide.html", "Documentation/Additional bacterial QC.md"],
        "evidence": ["Documentation/Output files.md"],
        "de": ["Documentation/Offline manuals/Statistical packages/edgeR.html", "Documentation/Offline manuals/Statistical packages/DESeq2.html", "Documentation/Differential expression plots and IGV.md"],
        "functional": ["Documentation/GO_knowledge_mining.md", "Documentation/KEGG_pathway_expression_maps.md", "Documentation/Additional annotation databases.md"],
        "network": ["Documentation/Offline manuals/Statistical packages/WGCNA.html", "Documentation/Offline manuals/Statistical packages/CEMiTool.html"],
        "operon": ["Modules/Operon Prediction Suite/Applications/rSeqTU/Instructions.html", "Modules/Operon Prediction Suite/Applications/OpDetect/Instructions.html", "Modules/Operon Prediction Suite/Applications/TU Architecture/Instructions.html"],
        "discovery": ["Documentation/Scientific rationale.md"],
        "figures": ["Documentation/Linked interactive spreadsheets.md", "Documentation/Visualization typography controls.md"],
        "exports": ["Documentation/Publication bundle.md", "Documentation/Package layout.md"],
    }
    folders = {"inputs": "App", "processing": "App/backend", "evidence": "App/backend/rnaseq_suite", "de": "Modules/Shared Downstream Components", "functional": "Modules/GO Enrichment and Pathways", "network": "Modules/Co-expression and Networks", "operon": "Modules/Operon Prediction Suite", "discovery": "Modules/Transcript Discovery", "figures": "Modules/Shared Downstream Components/Python", "exports": "Documentation"}
    io = {"inputs": ("FASTQ/POD5, FASTA, GFF/GTF, sample/config tables, reference databases", "validated project inputs"), "processing": ("short/long reads and matched reference", "QC, BAM/BAI, counts and coverage"), "evidence": ("processed alignments/counts", "reusable module handoffs"), "de": ("replicated counts, metadata and contrasts", "DE workbooks, native statistics and plots"), "functional": ("GO/KEGG mapping, gene sets or ranked statistics", "ORA/GSEA, semantic views and pathway maps"), "network": ("expression or protein/gene list", "co-expression modules, inferred networks or STRING evidence"), "operon": ("rSeqTU/TU: stranded BAM; OpDetect: short-read FASTQ", "transcription units and operon evidence"), "discovery": ("strand-aware alignments and matching annotation", "novel/antisense transcript and sRNA candidates"), "figures": ("retained Python/R scientific result tables", "interactive HTML, linked spreadsheet and native exports"), "exports": ("completed results and diagnostic logs", "Excel, HTML, scientific files and publication bundles")}
    for node in manifest["nodes"]:
        node.update(status="optional" if node["id"] in {"operon", "discovery"} else "available", files=[], folders=[], inputs=[], method="", note="Documented software capability; no run status is inferred.")
        node.update(packages=inventory[node["id"]], input_types=io[node["id"]][0], output_types=io[node["id"]][1], next_stages=[target for source, target in EDGES if source == node["id"]])
        folder = artifact(application, application / folders[node["id"]], page_dir)
        if folder:
            node["folders"].append(folder)
        for relative in docs[node["id"]]:
            record = artifact(application, application / relative, page_dir)
            if record:
                node["files"].append(record)
                manifest["files"].append(record)
    destination = page_dir / "Software Workflow Map.html"
    render_map(manifest, destination)
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--mode", choices=["processing", "de", "enrichment", "network", "combined"], default="combined")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--software", action="store_true")
    parser.add_argument("--compact-retained-outputs", action="store_true",
                        help="Compact known duplicate retained outputs after a completed pipeline stage")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig")) if args.config else {}
    if not isinstance(config, dict):
        raise ValueError("Configuration must be an object")
    if not args.software and not args.output:
        parser.error("--output is required for a run map")
    path = generate_software_map() if args.software else generate_map(
        args.output, args.mode, config, compact_retained=args.compact_retained_outputs
    )
    print(f"FILES_MAP\t{path.name}\tactual retained artifacts; no analysis rerun")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
