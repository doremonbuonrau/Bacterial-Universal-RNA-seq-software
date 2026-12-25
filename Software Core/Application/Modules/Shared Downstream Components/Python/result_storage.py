"""Compact completed downstream exports without recalculating results."""
from __future__ import annotations
import gzip
import csv
import hashlib
import html
import json
import os
import re
import tempfile
import urllib.parse
import zlib
from pathlib import Path


def _atomic_write(path: Path, content: str) -> None:
    """Use a unique sibling so interrupted prior runs cannot block retries."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=path.parent, prefix=path.name + ".", suffix=".storage-tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _compress_json(path: Path, root: Path) -> dict | None:
    target = path.with_suffix(".json.gz")
    original = path.read_bytes()
    json.loads(original.decode("utf-8-sig"))
    if target.exists():
        # A run may stop after publishing gzip but before removing JSON.
        # Never overwrite conflicting or damaged retained artifacts.
        if target.is_symlink():
            raise ValueError("Compressed provenance destination must not be a symlink")
        try:
            with gzip.open(target, "rb") as stream:
                identical = stream.read() == original
        except (OSError, EOFError, zlib.error) as exc:
            raise ValueError("Compressed provenance destination is unreadable; both files preserved") from exc
        if not identical:
            raise ValueError("Compressed provenance destination conflicts; both files preserved")
    else:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=target.name + ".",
                                             suffix=".storage-tmp", delete=False) as stream:
                temporary = Path(stream.name)
                with gzip.GzipFile(filename="", mode="wb", fileobj=stream, compresslevel=6, mtime=0) as zipped:
                    zipped.write(original)
            with gzip.open(temporary, "rb") as stream:
                if stream.read() != original:
                    raise ValueError("Compressed JSON verification failed")
            if temporary.stat().st_size >= len(original):
                return None
            # Link publishes a fully verified sibling without overwriting a race.
            os.link(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    with gzip.open(target, "rb") as stream:
        if stream.read() != original:
            raise ValueError("Published compressed JSON verification failed; source preserved")
    path.unlink()
    return {"original": path.relative_to(root).as_posix(),
            "retained": target.relative_to(root).as_posix(), "sha256": hashlib.sha256(original).hexdigest(),
            "original_bytes": len(original), "retained_bytes": target.stat().st_size}


def _file_stamp(value):
    # Windows fstat may report last-write time as ctime while path.stat reports
    # creation time. Compare compatible fields there; Unix ctime detects writes.
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns) + (
        (value.st_ctime_ns,) if os.name != "nt" else ())


def _assert_runtime_stable(path, stream, expected):
    if (path.is_symlink() or _file_stamp(os.fstat(stream.fileno())) != expected
            or _file_stamp(path.stat()) != expected):
        raise ValueError("Plot runtime changed during compaction; copies preserved")


def _hash_runtime_stream(path, stream, expected):
    _assert_runtime_stable(path, stream, expected)
    digest = hashlib.sha256()
    while block := stream.read(1024 * 1024):
        digest.update(block)
    _assert_runtime_stable(path, stream, expected)
    return digest.hexdigest()


def _hash_runtime(path, expected=None):
    with path.open("rb") as stream:
        stamp = _file_stamp(os.fstat(stream.fileno()))
        if expected is not None and stamp != expected:
            raise ValueError("Plot runtime changed during compaction; copies preserved")
        return _hash_runtime_stream(path, stream, stamp), stamp


def _inside(root, relative):
    value = Path(relative)
    if value.is_absolute() or not value.parts or any(part in {"..", "."} for part in value.parts):
        raise ValueError("Unsafe Plotly cleanup path; copies preserved")
    path = root / value
    if not path.resolve().is_relative_to(root) or any(
            item.is_symlink() for item in (path, *path.parents) if item.is_relative_to(root)):
        raise ValueError("Unsafe Plotly cleanup path; copies preserved")
    return path


def _plotly_pages(root, aliases, runtimes, rewrite=None):
    script = re.compile(r"""(<script\b[^>]*?\ssrc\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
    users = {path: [] for path in aliases}
    protected, plans = set(), {}
    for page in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".html", ".htm"}):
        _inside(root, page.relative_to(root))
        raw = page.read_bytes()
        content = raw.decode("utf-8")
        if re.search(r"<base\b[^>]*\shref\s*=", content, re.I):
            protected.update(aliases)
            continue
        def without_url(match):
            group = next(i for i in (2, 3, 4) if match[i] is not None)
            start, end = match.span(group)
            return match[0][:start - match.start()] + match[0][end - match.start():]
        residual = urllib.parse.unquote(html.unescape(script.sub(without_url, content)))
        if (re.search(r"plotly\.min\.js", residual, re.I) or
                re.search(r"""(?:createElement\s*\(\s*['"]script['"]|import\s*\(|document\.write\s*\([^)]*<script\b)""", residual, re.I)):
            protected.update(aliases)
        for match in script.finditer(content):
            group = next(i for i in (2, 3, 4) if match[i] is not None)
            url = urllib.parse.urlsplit(html.unescape(match[group]))
            if (url.scheme or url.netloc or not url.path or
                    (page.parent / urllib.parse.unquote(url.path)).resolve() not in runtimes):
                protected.update(aliases)
        changed = set()
        def replace(match):
            group = next(i for i in (2, 3, 4) if match[i] is not None)
            url = urllib.parse.urlsplit(html.unescape(match[group]))
            if url.scheme or url.netloc or not url.path:
                return match[0]
            source = (page.parent / urllib.parse.unquote(url.path)).resolve()
            if source not in aliases:
                return match[0]
            canonical, _ = aliases[source]
            reference = urllib.parse.quote(os.path.relpath(canonical, page.parent).replace(os.sep, "/"), safe="/")
            reference = html.escape(urllib.parse.urlunsplit(("", "", reference, url.query, url.fragment)), quote=True)
            changed.add(source)
            start, end = match.span(group)
            return match[0][:start - match.start()] + reference + match[0][end - match.start():]
        updated = script.sub(replace, content)
        if changed:
            relative = page.relative_to(root).as_posix()
            after = updated.encode("utf-8")
            plans[page] = (hashlib.sha256(raw).hexdigest(), hashlib.sha256(after).hexdigest())
            if rewrite is not None:
                rewrite(page, raw, after)
            for source in changed:
                users[source].append(relative)
    return users, protected, plans


def compact_retained_outputs(root: Path) -> dict:
    root = root.resolve()
    receipt = {"schema": 1, "shared_plotly": [], "compressed_json": []}
    journal = _inside(root, "Intermediate files/Provenance/Plotly compaction pending.json")
    pending = {}
    if journal.exists():
        payload = json.loads(journal.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != 1 or not isinstance(payload.get("pending"), list):
            raise ValueError("Invalid Plotly cleanup journal; copies preserved")
        for record in payload["pending"]:
            source = _inside(root, record["removed"])
            canonical = _inside(root, record["retained"])
            if (source.name != "plotly.min.js" or canonical.name != "plotly.min.js" or source == canonical
                    or source in pending or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
                    or not isinstance(record["pages"], dict) or not record["pages"]):
                raise ValueError("Invalid Plotly cleanup record; copies preserved")
            for relative, hashes in record["pages"].items():
                page = _inside(root, relative)
                if page.suffix.lower() not in {".html", ".htm"} or any(
                        not re.fullmatch(r"[0-9a-f]{64}", hashes[key]) for key in ("before", "after")):
                    raise ValueError("Invalid Plotly cleanup consumer; copies preserved")
                if hashlib.sha256(page.read_bytes()).hexdigest() not in {hashes["before"], hashes["after"]}:
                    raise ValueError("Plotly cleanup consumer changed; copies preserved")
            digest, _ = _hash_runtime(canonical, tuple(record["retained_stamp"]))
            if digest != record["sha256"]:
                raise ValueError("Plot runtime changed during recovery; copies preserved")
            if source.exists():
                digest, _ = _hash_runtime(source, tuple(record["source_stamp"]))
                if digest != record["sha256"]:
                    raise ValueError("Plot runtime changed during recovery; copies preserved")
                pending[source] = record
    libraries, stamps = {}, {}
    for path in sorted(root.rglob("plotly.min.js")):
        _inside(root, path.relative_to(root))
        digest, stamps[path] = _hash_runtime(path)
        libraries.setdefault(digest, []).append(path)
    aliases = {}
    runtimes = {path for paths in libraries.values() for path in paths}
    for digest, paths in libraries.items():
        retained = {_inside(root, record["retained"]) for record in pending.values() if record["sha256"] == digest}
        if len(retained) > 1:
            raise ValueError("Conflicting Plotly cleanup canonicals; copies preserved")
        canonical = next(iter(retained)) if retained else min(paths, key=lambda p: (len(p.relative_to(root).parts), str(p)))
        for path in paths:
            if path != canonical:
                aliases[path] = (canonical, digest)
    # Recovery retains the original verified canonical, even if a new copy appeared.
    for source, record in pending.items():
        aliases[source] = (_inside(root, record["retained"]), record["sha256"])
    users, protected, plans = _plotly_pages(root, aliases, runtimes) if aliases else ({}, set(), {})
    # Protected consumers are left untouched, with no stale intent to constrain future edits.
    for source in protected:
        pending.pop(source, None)
    for source, pages in users.items():
        if not pages or source in protected:
            continue
        canonical, digest = aliases[source]
        record = pending.setdefault(source, {"removed": source.relative_to(root).as_posix(),
            "retained": canonical.relative_to(root).as_posix(), "sha256": digest,
            "source_stamp": list(stamps[source]), "retained_stamp": list(stamps[canonical]), "pages": {}})
        for relative in pages:
            before, after = plans[root / relative]
            record["pages"][relative] = {"before": before, "after": after}
    def save_pending():
        if pending:
            journal.parent.mkdir(parents=True, exist_ok=True)
            _inside(root, journal.relative_to(root))
            _atomic_write(journal, json.dumps({"schema": 1, "pending": list(pending.values())}, indent=2) + "\n")
        elif journal.exists():
            journal.unlink()
    # Publish recovery intent before any HTML rewrite, including the final one.
    save_pending()
    active_aliases = {source: aliases[source] for source in pending}
    def rewrite_verified(page, before, after):
        _inside(root, page.relative_to(root))
        if (hashlib.sha256(before).hexdigest(), hashlib.sha256(after).hexdigest()) != plans.get(page):
            raise ValueError("Plot page changed during compaction; copies preserved")
        if page.read_bytes() != before:
            raise ValueError("Plot page changed during compaction; copies preserved")
        _atomic_write(page, after.decode("utf-8"))
    if active_aliases:
        _plotly_pages(root, active_aliases, runtimes, rewrite=rewrite_verified)
    # Re-index every page after rewriting; new/uncertain consumers prevent deletion.
    remaining, protected_after, _ = _plotly_pages(root, active_aliases, runtimes) if active_aliases else ({}, set(), {})
    protected.update(protected_after)
    canonical_handles = {}
    try:
        for source, record in list(pending.items()):
            if source in protected or remaining.get(source):
                continue
            for relative, hashes in record["pages"].items():
                if hashlib.sha256(_inside(root, relative).read_bytes()).hexdigest() != hashes["after"]:
                    raise ValueError("Plotly cleanup consumer changed; copies preserved")
            canonical = _inside(root, record["retained"])
            _inside(root, record["removed"])
            if canonical not in canonical_handles:
                canonical_stream = canonical.open("rb")
                canonical_handles[canonical] = canonical_stream
                if _hash_runtime_stream(canonical, canonical_stream, tuple(record["retained_stamp"])) != record["sha256"]:
                    raise ValueError("Plot runtime changed during compaction; copies preserved")
            canonical_stream = canonical_handles[canonical]
            duplicate_digest, stamp = _hash_runtime(source, tuple(record["source_stamp"]))
            if duplicate_digest != record["sha256"]:
                raise ValueError("Plot runtime changed during compaction; copies preserved")
            _assert_runtime_stable(canonical, canonical_stream, tuple(record["retained_stamp"]))
            if source.is_symlink() or _file_stamp(source.stat()) != stamp:
                raise ValueError("Plot runtime changed during compaction; copies preserved")
            source.unlink()
            receipt["shared_plotly"].append({"removed": record["removed"], "retained": record["retained"],
                "sha256": record["sha256"], "bytes_saved": stamp[2]})
            del pending[source]
            save_pending()
    finally:
        for stream in canonical_handles.values():
            stream.close()
    # Configurations are consumed by indexes, workbooks, R and plot replay.
    # Keep their original JSON paths; compress retained provenance only.
    names = {"gsea_method_provenance.json"}
    # Coverage/workbook links are written before final storage compaction.
    # Preserve exactly the linked companion provenance; other files still gzip.
    linked = root / "Intermediate files/GSEA alongside ORA/gsea_method_provenance.json"
    preserve_link = False
    coverage = root / "Intermediate files/analysis coverage.tsv"
    if coverage.is_file():
        try:
            with coverage.open(encoding="utf-8-sig", newline="") as stream:
                preserve_link = any(row.get("evidence") == linked.relative_to(root).as_posix()
                                    for row in csv.DictReader(stream, delimiter="\t", strict=True))
        except (OSError, UnicodeError, csv.Error):
            pass
    for path in sorted(root.rglob("*.json")):
        if preserve_link and path == linked:
            continue
        if path.name not in names or path.stat().st_size < 1024*1024:
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError("Retained JSON must stay inside its result folder")
        compressed = _compress_json(path, root)
        if compressed:
            receipt["compressed_json"].append(compressed)
    if receipt["shared_plotly"] or receipt["compressed_json"]:
        folder = root/"Intermediate files"/"Provenance"
        folder.mkdir(parents=True, exist_ok=True)
        _atomic_write(folder/"Result storage.json", json.dumps(receipt,indent=2)+"\n")
    return receipt
