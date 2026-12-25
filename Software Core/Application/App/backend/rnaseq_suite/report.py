from __future__ import annotations

import base64
import csv
import gzip
import io
import html
import mimetypes
import json
import os
import threading
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

from .parsers import sha256_file


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _human_size(size: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def write_checksums(analysis_ready: Path, *, threads: int = 1, check_stop=None) -> Path:
    checksum_path = analysis_ready / "Intermediate files" / "Checksums.sha256"
    temporary = checksum_path.with_name(".Checksums.sha256.tmp")
    checksum_path.parent.mkdir(parents=True, exist_ok=True)
    files = sorted(
        path
        for path in analysis_ready.rglob("*")
        if path.is_file() and path not in {checksum_path, temporary}
    )
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    workers = max(1, min(4, int(threads), cpus, len(files)))
    cancelled = threading.Event()

    def check():
        if cancelled.is_set():
            raise RuntimeError("Checksum generation cancelled")
        if check_stop:
            check_stop()

    def fingerprint(path):
        return sha256_file(path, check_stop=check), path.relative_to(analysis_ready).as_posix()

    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            for digest, relative in pool.map(fingerprint, files):
                check()
                handle.write(f"{digest}  {relative}\n")
    except BaseException:
        cancelled.set()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    os.replace(temporary, checksum_path)
    return checksum_path


def refresh_checksum_entries(analysis_ready: Path, paths: Iterable[Path], *, checksum_path: Path | None = None) -> Path:
    """Refresh selected entries without rehashing large unchanged BAM files."""

    checksum_path = checksum_path or analysis_ready / "Intermediate files" / "Checksums.sha256"
    if not checksum_path.is_file():
        raise RuntimeError(f"Checksum manifest is missing: {checksum_path}")
    checksum_path.parent.mkdir(parents=True, exist_ok=True)
    entries: dict[str, str] = {}
    for line in checksum_path.read_text(encoding="utf-8", errors="replace").splitlines():
        digest, separator, relative = line.partition("  ")
        if separator and digest and relative:
            entries[relative] = digest
    root = analysis_ready.resolve()
    for path in paths:
        resolved = path.resolve()
        try:
            relative = resolved.relative_to(root).as_posix()
        except ValueError as exc:
            # The one canonical job log exists at the result root throughout staging.
            if resolved in {root.parent / "Analysis log.log", root.parent / "Complete pipeline log.txt"}:
                relative = "../" + resolved.name
            else:
                raise RuntimeError(f"Refusing to checksum a path outside the export: {path}") from exc
        if not resolved.is_file():
            raise RuntimeError(f"Cannot refresh checksum for a missing file: {path}")
        if relative in {"Analysis log.log", "Complete pipeline log.txt"}:
            entries.pop("../" + relative, None)
        entries[relative] = sha256_file(resolved)

    temporary = checksum_path.with_name(".Checksums.sha256.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        for relative in sorted(entries):
            handle.write(f"{entries[relative]}  {relative}\n")
    os.replace(temporary, checksum_path)
    return checksum_path



def _qc_text_preview(path: Path, max_chars: int = 250_000) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as stream:
            text = stream.read(max_chars + 1)
    except OSError as exc:
        return f"Unable to read {path.name}: {exc}"
    if len(text) > max_chars:
        return text[:max_chars] + "\n\n[Preview truncated; the complete source is retained under intermediate/QC.]"
    return text


def _qc_pack(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data, mtime=0)).decode("ascii")


def _qc_table(headers: list[str], rows: Iterable[Iterable[object]]) -> str:
    headings = "".join(f"<th>{_escape(value)}</th>" for value in headers)
    body = "".join("<tr>" + "".join(f"<td>{_escape(value)}</td>" for value in row) + "</tr>" for row in rows)
    return f"<div class='data-scroll'><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>"


def _qc_source(path: Path, qc_root: Path, source_id: str) -> dict[str, object]:
    suffix = path.suffix.lower()
    item: dict[str, object] = dict(id=source_id, label=path.relative_to(qc_root).as_posix(),
        name=path.name, size=_human_size(path.stat().st_size), mime=mimetypes.guess_type(path.name)[0] or "application/octet-stream")
    try:
        if suffix in {".html", ".htm", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}:
            raw = path.read_bytes()
            item.update(kind="html" if suffix in {".html", ".htm"} else "pdf" if suffix == ".pdf" else "image", body=_qc_pack(raw))
            item["needsPlotly"] = suffix in {".html", ".htm"} and (b"opengene.org/plotly" in raw or b"cdn.plot.ly/" in raw)
            return item
        text = _qc_text_preview(path)
        marker = "\n\n[Preview truncated;"
        limited = marker in text
        if limited:
            text = text.split(marker, 1)[0].rsplit("\n", 1)[0]
        view = ""
        if suffix in {".tsv", ".csv"}:
            reader = csv.reader(io.StringIO(text), delimiter="," if suffix == ".csv" else "\t", strict=True)
            try:
                headers = next(reader, [])
                rows: list[list[str]] = []
                for row in reader:
                    if len(rows) >= 2000:
                        limited = True
                        break
                    if row:
                        rows.append(row)
                if len(headers) > 1:
                    view = _qc_table(headers[:80], (row[:80] for row in rows))
                    limited = limited or len(headers) > 80
            except csv.Error:
                limited = True
        if not view:
            view = "<pre>" + _escape(text) + "</pre>"
        if limited:
            view = "<p class='data-note'>Bounded preview. The complete source file is retained under intermediate/QC.</p>" + view
        item.update(kind="markup", body=_qc_pack(view.encode("utf-8")), download=_qc_pack(text.encode("utf-8")), preview=limited)
    except OSError as exc:
        item.update(kind="markup", body=_qc_pack(("<p>Unable to read this QC source: " + _escape(exc) + "</p>").encode("utf-8")))
    return item


def generate_qc_report(
    qc_root: Path,
    report_path: Path,
    *,
    project_name: str,
    analysis_type: str,
    alignment_summary: list[dict[str, object]],
    strand_summary: list[dict[str, object]],
    warnings: Iterable[str],
    threads: int = 1,
) -> Path:
    """Display existing QC outputs in a two-pane, offline report workspace."""
    qc_root.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    alignment = [("sample_id", "Sample"), ("modality", "Read type"), ("role", "Role"),
                 ("aligner", "Aligner"), ("primary_records", "Primary"),
                 ("mapped_primary_records", "Mapped"), ("mapped_percent", "Mapped %")]
    strand = [("sample_id", "Sample"), ("modality", "Read type"), ("declared", "Declared"),
              ("inferred", "Inferred"), ("effective", "Effective"), ("forward_assigned", "Forward"),
              ("reverse_assigned", "Reverse"), ("status", "Status")]
    summaries = []
    for name, columns, rows in [("Alignment summary", alignment, alignment_summary), ("Strand audit", strand, strand_summary)]:
        value = _qc_table([caption for _, caption in columns], ([row.get(key, "") for key, _ in columns] for row in rows)) if rows else "<p>No summary is available for this run.</p>"
        summaries.append(dict(id=f"overview-{len(summaries)}", label=name, name=name, kind="markup", body=_qc_pack(value.encode("utf-8"))))
    notes = "".join("<li>" + _escape(value) + "</li>" for value in warnings) or "<li>No pipeline warnings were recorded.</li>"
    summaries.append(dict(id="overview-warnings", label="Warnings and interpretation notes", name="Warnings and interpretation notes", kind="markup", body=_qc_pack(("<ul>" + notes + "</ul>").encode("utf-8"))))
    groups = [dict(id="overview", label="QC overview", sources=summaries)]
    friendly = {"multiqc": "MultiQC", "short": "FastQC", "short_raw": "FastQC · raw reads",
        "short_clean": "FastQC · cleaned reads", "fastp": "Read cleaning · fastp", "long": "Long-read QC",
        "alignment": "Alignment QC", "strand_audit": "Strand audit", "additional": "Additional bacterial QC", "summaries": "Summary data"}
    priority = {name: index for index, name in enumerate(friendly)}
    supported = {".html", ".htm", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf", ".txt", ".tsv", ".csv", ".json", ".yaml", ".yml", ".log"}
    source_count = 0
    for directory in sorted((p for p in qc_root.iterdir() if p.is_dir()), key=lambda p: (priority.get(p.name.casefold(), 99), p.name.casefold())):
        paths = [p for p in directory.rglob("*") if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in supported]
        paths.sort(key=lambda p: (0 if p.suffix.lower() in {".html", ".htm"} else 1 if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf"} else 2, p.as_posix().casefold()))
        workers = max(1, min(4, threads, len(paths)))
        # Large embedded documents stay serial to bound temporary raw buffers.
        embedded = {".html", ".htm", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
        if any(path.suffix.lower() in embedded and path.stat().st_size > 32 * 1024**2 for path in paths):
            workers = 1
        def pack_source(item):
            index, path = item
            return _qc_source(path, qc_root, f"source-{index}")
        items = enumerate(paths, start=source_count)
        if workers == 1:
            sources = [pack_source(item) for item in items]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                sources = list(pool.map(pack_source, items))
        source_count += len(paths)
        if sources:
            groups.append(dict(id=f"group-{len(groups)}", label=friendly.get(directory.name.casefold(), directory.name.replace("_", " ").title()), sources=sources))
    library = ""
    if any(source.get("needsPlotly") for group in groups for source in group["sources"]):
        try:
            from plotly.offline import get_plotlyjs
            library = _qc_pack(get_plotlyjs().encode("utf-8"))
        except ImportError:
            pass  # Native reports retain their original renderer links when Plotly is unavailable.
    payload = dict(project=project_name, readType=analysis_type,
        created=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), groups=groups, plotly=library)
    template = Path(__file__).with_name("qc_workspace.html").read_text(encoding="utf-8")
    document = template.replace("__QC_TITLE__", _escape(project_name)).replace("__QC_PAYLOAD__", json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c"))
    report_path.write_text(document, encoding="utf-8")
    return report_path

def generate_html_report(
    analysis_ready: Path,
    config: dict[str, Any],
    *,
    warnings: Iterable[str],
    annotation_summary: dict[str, object] | None,
    alignment_summary: list[dict[str, object]],
    strand_summary: list[dict[str, object]],
    status: str = "complete",
) -> Path:
    report_path = analysis_ready / "Intermediate files" / "Analysis Ready Report.html"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    project = config.get("project", {})
    methods = config.get("methods", {})
    samples = [sample for sample in config.get("samples", []) if sample.get("include", True)]

    sample_rows = "".join(
        "<tr>"
        f"<td>{_escape(sample.get('sample_id', ''))}</td>"
        f"<td>{_escape(sample.get('condition', ''))}</td>"
        f"<td>{_escape(sample.get('replicate', ''))}</td>"
        f"<td>{'Yes' if sample.get('short_r1') else 'No'}</td>"
        f"<td>{'Yes' if sample.get('long_reads') or sample.get('pod5_dir') else 'No'}</td>"
        "</tr>"
        for sample in samples
    )

    method_rows = "".join(
        f"<tr><td>{_escape(key.replace('_', ' ').title())}</td><td>{_escape(value)}</td></tr>"
        for key, value in sorted(methods.items())
        if not key.startswith("adapter_")
    )

    alignment_rows = "".join(
        "<tr>"
        f"<td>{_escape(row.get('sample_id', ''))}</td>"
        f"<td>{_escape(row.get('modality', ''))}</td>"
        f"<td>{_escape(row.get('role', ''))}</td>"
        f"<td>{_escape(row.get('aligner', ''))}</td>"
        f"<td>{_escape(row.get('primary_records', ''))}</td>"
        f"<td>{_escape(row.get('mapped_primary_records', ''))}</td>"
        f"<td>{_escape(row.get('mapped_percent', ''))}</td>"
        "</tr>"
        for row in alignment_summary
    ) or "<tr><td colspan='7'>Alignment summary is available after a real run.</td></tr>"

    strand_rows = "".join(
        "<tr>"
        f"<td>{_escape(row.get('sample_id', ''))}</td>"
        f"<td>{_escape(row.get('modality', ''))}</td>"
        f"<td>{_escape(row.get('declared', ''))}</td>"
        f"<td>{_escape(row.get('inferred', ''))}</td>"
        f"<td>{_escape(row.get('forward_assigned', ''))}</td>"
        f"<td>{_escape(row.get('reverse_assigned', ''))}</td>"
        f"<td>{_escape(row.get('status', ''))}</td>"
        "</tr>"
        for row in strand_summary
    ) or "<tr><td colspan='7'>Strand audit is available after a real run.</td></tr>"

    warning_items = "".join(f"<li>{_escape(item)}</li>" for item in warnings)
    if not warning_items:
        warning_items = "<li>No configuration warnings were recorded.</li>"

    annotation_text = "Not generated"
    if annotation_summary:
        annotation_text = (
            f"{_escape(annotation_summary.get('unique_gene_ids', 0))} unique gene IDs from "
            f"{_escape(annotation_summary.get('feature_rows', 0))} "
            f"{_escape(annotation_summary.get('feature_type', 'feature'))} rows; identifier field "
            f"{_escape(annotation_summary.get('id_attribute', 'unknown'))}."
        )

    inventory_rows = []
    for path in sorted(analysis_ready.rglob("*")):
        if not path.is_file() or path == report_path:
            continue
        relative = path.relative_to(analysis_ready).as_posix()
        inventory_rows.append(
            f"<tr><td>{_escape(relative)}</td><td>{_human_size(path.stat().st_size)}</td></tr>"
        )

    created = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status_badge = "Command plan only" if status == "dry_run" else "Preprocessing complete"
    status_text = (
        "No bioinformatics command was executed. Review the command plan, then start a real run."
        if status == "dry_run"
        else "The workflow intentionally stops before differential expression, enrichment, operon prediction, variant calling, or transcript discovery."
    )
    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_escape(project.get('name', 'Project'))} - Analysis Ready Report</title>
<style>
:root{{--green:#4a8453;--green-dark:#33663e;--soft:#e7f3e9;--blue:#417b9a;--ink:#1f2b24;--muted:#5b6961;--border:#d2ded6;}}
*{{box-sizing:border-box}} body{{margin:0;background:#f6f9f7;color:var(--ink);font:15px/1.5 "Segoe UI",Arial,sans-serif}}
header{{background:white;border-bottom:1px solid var(--border);padding:28px 6vw}} header h1{{margin:0;color:var(--green-dark)}} header p{{margin:6px 0 0;color:var(--muted)}}
main{{max-width:1180px;margin:24px auto;padding:0 22px 50px}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr));gap:16px}}
.card{{min-width:0;overflow-wrap:anywhere;background:white;border:1px solid var(--border);border-radius:12px;padding:18px;margin-bottom:16px;box-shadow:0 3px 14px #1f2b240c}}
h2{{font-size:20px;color:var(--green-dark);margin:0 0 12px}} h3{{font-size:16px;margin:18px 0 8px}} .badge{{display:inline-block;background:var(--soft);color:var(--green-dark);padding:5px 9px;border-radius:999px;font-weight:600}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th,td{{border-bottom:1px solid #e8eeea;text-align:left;padding:8px;vertical-align:top}} th{{background:#f2f7f3;color:var(--green-dark);position:sticky;top:0}}
.scroll{{min-width:0;max-width:100%;overflow:auto;max-height:520px;border:1px solid var(--border);border-radius:8px}} code{{background:#eef4f0;padding:2px 5px;border-radius:4px}} ul{{margin:8px 0;padding-left:22px}}
.note{{border-left:4px solid var(--blue);padding:10px 14px;background:#e8f2f8}} footer{{color:var(--muted);text-align:center;padding:24px}}
</style>
</head>
<body>
<header><h1>Analysis Ready Export</h1><p>{_escape(project.get('name', 'Project'))} · {_escape(project.get('analysis_type', ''))} reads · generated {created}</p></header>
<main>
<div class="grid">
  <section class="card"><h2>Run status</h2><span class="badge">{status_badge}</span><p>{status_text}</p></section>
  <section class="card"><h2>Reference normalization</h2><p>{annotation_text}</p></section>
</div>
<section class="card"><h2>Which files to use next</h2>
<div class="grid">
<div><h3>Counts and annotation</h3><p>The final Results folder publishes <code>Counts &amp; Annotation.xlsx</code>, with raw integer counts beside portable gene annotation plus separate annotation and sample-metadata sheets.</p></div>
<div><h3>Alignment and IGV</h3><p>The final <code>BAM-BAI-IGV/</code> folder contains the flattened BAM/BAI files and an IGV session. Reference and coverage resources are retained under <code>intermediate/</code>.</p></div>
<div><h3>QC</h3><p>The final <code>QC Analysis.html</code> combines the useful FastQC, cleaning/basecalling, alignment, strand-audit and MultiQC information. Original machine-readable QC sources remain under <code>intermediate/QC/</code>.</p></div>
<div><h3>Main job log</h3><p><a href="../Analysis%20log.log">Analysis log.log</a> remains at the Results-folder root from job start, including failed or stopped runs.</p></div>
<div><h3>Transcript / operon analysis</h3><p>Transcript Discovery and TU Architecture reuse the retained reference, coverage, metadata and strand evidence under <code>intermediate/</code> without changing the raw gene-count matrix.</p></div>
</div>
<p class="note">FPKM and TPM are not used as input for later differential-expression significance testing. The exported raw integer matrix is the correct starting point.</p>
<p class="note">During processing the pipeline may use an internal <code>analysis_ready</code> staging folder. After a successful verified run it is published into the minimal Results-folder layout; failed or stopped runs keep their checkpoints for safe resume.</p>
</section>
<section class="card"><h2>Samples</h2><div class="scroll"><table><thead><tr><th>Sample</th><th>Condition</th><th>Replicate</th><th>Short</th><th>Long</th></tr></thead><tbody>{sample_rows}</tbody></table></div></section>
<section class="card"><h2>Selected methods</h2><div class="scroll"><table><thead><tr><th>Stage</th><th>Selection</th></tr></thead><tbody>{method_rows}</tbody></table></div></section>
<section class="card"><h2>Alignment summary</h2><div class="scroll"><table><thead><tr><th>Sample</th><th>Modality</th><th>Role</th><th>Aligner</th><th>Primary records</th><th>Mapped</th><th>Mapped %</th></tr></thead><tbody>{alignment_rows}</tbody></table></div></section>
<section class="card"><h2>Strand audit</h2><div class="scroll"><table><thead><tr><th>Sample</th><th>Read type</th><th>Declared</th><th>Inferred</th><th>Forward assigned</th><th>Reverse assigned</th><th>Status</th></tr></thead><tbody>{strand_rows}</tbody></table></div></section>
<section class="card"><h2>Warnings and interpretation notes</h2><ul>{warning_items}</ul></section>
<section class="card"><h2>Exported file inventory</h2><div class="scroll"><table><thead><tr><th>Relative path</th><th>Size</th></tr></thead><tbody>{''.join(inventory_rows)}</tbody></table></div></section>
</main>
<footer>Bacterial RNA Analysis · preprocessing and analysis-ready export</footer>
</body></html>
"""
    report_path.write_text(document, encoding="utf-8")
    return report_path


def write_run_manifest(
    path: Path,
    config: dict[str, Any],
    *,
    status: str,
    warnings: Iterable[str],
    outputs: Iterable[Path],
) -> None:
    payload = {
        "schema_version": 1,
        "status": status,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "project": config.get("project", {}),
        "methods": config.get("methods", {}),
        "warnings": list(warnings),
        "outputs": [os.fspath(item) for item in outputs],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temp, path)


def finalize_export_metadata(root: Path, staging: Path, moves, *, checksum_path: Path, manifest_path: Path) -> None:
    """Publish portable paths and reuse digests for files moved without editing."""
    root = root.resolve()
    def published(path):
        current = Path(path)
        for source, destination in moves:
            try:
                current = Path(destination) / current.relative_to(source)
            except ValueError:
                pass
        return current
    previous = {}
    for line in checksum_path.read_text(encoding="utf-8").splitlines():
        digest, sep, relative = line.partition("  ")
        if not sep or len(digest) != 64:
            raise RuntimeError("Invalid existing checksum record")
        old = (staging / relative).resolve()
        new = published(old)
        if new.is_file() and new.is_relative_to(root):
            key = new.relative_to(root).as_posix()
            if key in previous and previous[key] != digest:
                raise RuntimeError("Conflicting final export checksum paths")
            previous[key] = digest
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = sorted(path for path in root.rglob("*") if path.is_file()
                   and not path.is_relative_to(root / "project")
                   and ".rnaseq_suite" not in path.relative_to(root).parts
                   and path != root / "rnaseq_project.json")
    # The final manifest describes retained exports, including newly written IGV files.
    exported = [path for path in files if path.is_relative_to(root / "intermediate")
                or path.is_relative_to(root / "BAM-BAI-IGV")
                or path.parent == root]
    manifest["outputs"] = [path.relative_to(root).as_posix() for path in exported]
    manifest["output_path_base"] = "result_folder"
    manifest["status"] = "complete"
    temporary = manifest_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, manifest_path)
    previous.pop(manifest_path.relative_to(root).as_posix(), None)
    entries = {}
    for path in exported:
        if path == checksum_path:
            continue
        relative = path.relative_to(root).as_posix()
        entries[relative] = previous.get(relative) or sha256_file(path)
    temporary = checksum_path.with_name(".Checksums.sha256.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        for relative, digest in sorted(entries.items()):
            handle.write(f"{digest}  {relative}\n")
    os.replace(temporary, checksum_path)
