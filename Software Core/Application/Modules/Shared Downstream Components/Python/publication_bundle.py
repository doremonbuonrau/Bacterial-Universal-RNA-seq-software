#!/usr/bin/env python3
"""Compose existing results into a deterministic, audited ZIP; never analyze."""
from __future__ import annotations

import argparse
import csv
import hashlib
import gzip
import json
import os
import platform
import re
import zipfile
import zlib
from pathlib import Path

import online_annotation as shared


CREDENTIAL = re.compile(r'password|secret|token|api[_-]?key|credential', re.I)


def public_parameters(value):
    """This parameter copy excludes credential keys; original artifacts stay intact."""
    if isinstance(value, dict):
        return {key: '[REDACTED]' if CREDENTIAL.search(key)
                else public_parameters(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [public_parameters(item) for item in value]
    return value


def public_workbook(path):
    """Patch only credential cells in the generated inline-string summary."""
    import io
    from xml.etree import ElementTree as ET
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True)
    try:
        if 'Run summary' not in book.sheetnames:
            return None
        sheet = book['Run summary']
        member = sheet._worksheet_path.lstrip('/')
        sensitive = set()
        for number, (key, value) in enumerate(sheet.iter_rows(max_col=2, values_only=True), 1):
            if value is not None and (CREDENTIAL.search(str(key)) or
                    (str(key).startswith('configuration.') and
                     re.search(r"""['"][^'"]*(?:password|secret|token|api[_-]?key|credential)[^'"]*['"]\s*:""", str(value), re.I))):
                sensitive.add(f'B{number}')
    finally:
        book.close()
    if not sensitive:
        return None
    result = io.BytesIO()
    ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(result, 'w') as target:
        for item in source.infolist():
            if item.filename != member:
                with source.open(item) as src, target.open(item, 'w') as dst:
                    import shutil
                    shutil.copyfileobj(src, dst)
                continue
            tree = ET.fromstring(source.read(item))
            for cell in tree.iter(ns + 'c'):
                if cell.get('r') not in sensitive:
                    continue
                if cell.get('t') == 's':
                    raise ValueError('Cannot safely redact a shared-string credential')
                sensitive.remove(cell.get('r'))
                cell[:] = []
                cell.set('t', 'inlineStr')
                ET.SubElement(ET.SubElement(cell, ns + 'is'), ns + 't').text = '[REDACTED]'
            target.writestr(item, ET.tostring(tree, encoding='utf-8'))
    if sensitive:
        raise ValueError('Unresolved summary credential cells')
    return result.getvalue()


OPTIONAL_ROUTES = {'NSEA', 'MeSH ORA', 'MeSH GSEA'}


def optional_route_status(output):
    """Resolve portable TSV directories against their owning result roots."""
    output = output.resolve()
    scopes = {path.resolve() for path in output.rglob('*')
              if path.is_dir() and path.name in OPTIONAL_ROUTES
              and path.parent.name == 'Optional enrichment'
              and path.parent.parent.name == 'Intermediate files'
              and not path.is_symlink() and path.resolve().is_relative_to(output)}
    status_files = sorted(path for path in output.rglob('Optional enrichment status.tsv')
                          if path.is_file() and path.parent.name == 'Intermediate files'
                          and not path.is_symlink() and path.resolve().is_relative_to(output))
    records, invalid_roots = {}, []
    for status_file in status_files:
        owner = status_file.parent.parent.resolve()
        try:
            with status_file.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.DictReader(stream, delimiter='\t', strict=True)
                fields = reader.fieldnames or []
                if (not {'analysis', 'contrast', 'status', 'directory'}.issubset(fields)
                        or len(fields) != len(set(fields))):
                    raise ValueError('Missing or duplicate route status columns')
                rows = []
                for row in reader:
                    if None in row or any(row.get(key) is None for key in ('analysis', 'contrast', 'status', 'directory')):
                        raise ValueError('Malformed route status row')
                    directory = str(row['directory']).strip()
                    scope = (owner / directory).resolve()
                    if (not directory or Path(directory).is_absolute() or '..' in Path(directory).parts
                            or any(part.is_symlink() for part in (owner / directory, *(owner / directory).parents) if part.is_relative_to(output))
                            or not scope.is_relative_to(output)
                            or scope.name not in OPTIONAL_ROUTES
                            or scope.parent.name != 'Optional enrichment'
                            or scope.parent.parent.name != 'Intermediate files'
                            or row['analysis'] != scope.name or not row['status'].strip()):
                        raise ValueError('Invalid route status directory or analysis')
                    rows.append((scope, dict(row)))
            for scope, row in rows:
                records.setdefault(scope, []).append(row)
        except (OSError, UnicodeError, csv.Error, ValueError) as exc:
            invalid_roots.append((owner, str(exc)))
    scopes.update(records)
    blocked, summaries = {}, []
    for scope in sorted(scopes):
        current = records.get(scope, [])
        problem = next((reason for owner, reason in invalid_roots if scope.is_relative_to(owner)), None)
        if problem:
            reason = 'Malformed current route status: ' + problem
        elif not current:
            reason = 'Current route status is missing'
        elif all(row['status'] == 'disabled' for row in current):
            reason = 'Current route was explicitly disabled'
        elif any(row['status'] not in {'completed', 'empty'} for row in current):
            reason = 'Current route status is not completed or empty'
        elif len({(row['status'], row['contrast']) for row in current}) != 1:
            reason = 'Current route status records conflict'
        elif current[0]['status'] == 'completed' and not (scope / 'enrichment_results.tsv').is_file():
            reason = 'Current completed route result table is missing'
        elif (scope / 'enrichment_results.tsv').is_file() and ((scope / 'enrichment_results.tsv').is_symlink()
                or not (scope / 'enrichment_results.tsv').resolve().is_relative_to(output)):
            reason = 'Current route result table is outside the result directory or a symlink'
        else:
            reason = ''
            if current[0]['status'] == 'empty' and (scope / 'enrichment_results.tsv').is_file():
                try:
                    with (scope / 'enrichment_results.tsv').open(encoding='utf-8-sig', newline='') as stream:
                        if next(csv.DictReader(stream, delimiter='\t', strict=True), None) is not None:
                            reason = 'Current empty route retains nonempty results'
                except (OSError, UnicodeError, csv.Error):
                    reason = 'Current empty route result table could not be verified'
        if reason:
            blocked[scope] = reason
        summaries.append({'analysis': scope.name,
                          'contrast': current[0]['contrast'] if current else '',
                          'status': ('disabled' if not problem and current and all(row['status'] == 'disabled' for row in current)
                                     else 'not_available') if reason else current[0]['status'],
                          'directory': scope.relative_to(output).as_posix(),
                          'reason': reason})
    return blocked, summaries, status_files, scopes


def ko_scope_artifacts(scope, status):
    """Accept only checksum-stamped artifacts from the current successful engine run."""
    if isinstance(status, dict) and status.get('status') == 'disabled':
        return set(), 'Current KO/Pathway route was explicitly disabled'
    if (not isinstance(status, dict) or not isinstance(status.get('status'), str) or status.get('status') not in {'complete', 'empty'}
            or status.get('artifact_schema') != 1 or status.get('tables_produced') is not True):
        return set(), 'Current KO/Pathway engine artifacts are not confirmed'
    records = status.get('current_artifacts')
    if not isinstance(records, list):
        return set(), 'Current KO/Pathway artifact inventory is invalid'
    allowed = set()
    try:
        for record in records:
            relative = record['path']
            if (not isinstance(relative, str) or not relative or '\\' in relative
                    or Path(relative).is_absolute() or '..' in Path(relative).parts):
                raise ValueError('Invalid artifact path')
            artifact = scope / relative
            compacted = relative == 'gsea_method_provenance.json' and not artifact.exists() and (scope / (relative + '.gz')).is_file()
            if compacted:
                artifact = scope / (relative + '.gz')
            if (artifact in allowed or not artifact.is_file()
                    or any(part.is_symlink() for part in (artifact, *artifact.parents) if part.is_relative_to(scope))
                    or not artifact.resolve().is_relative_to(scope.resolve())
):
                raise ValueError('Artifact checksum, size or path differs')
            if compacted:
                digest, size = hashlib.sha256(), 0
                with gzip.open(artifact, 'rb') as stream:
                    while chunk := stream.read(1024 * 1024):
                        size += len(chunk)
                        digest.update(chunk)
                        if size > record['size_bytes']:
                            raise ValueError('Compacted artifact size differs')
                checksum = digest.hexdigest()
            else:
                size, checksum = artifact.stat().st_size, shared.sha256_file(artifact)
            if size != record['size_bytes'] or checksum != record['sha256']:
                raise ValueError('Artifact checksum or size differs')
            allowed.add(artifact)
        table = scope / 'enrichment_results.tsv'
        if table not in allowed:
            raise ValueError('Current result table is missing from inventory')
        if status['status'] == 'empty':
            with table.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.DictReader(stream, delimiter='\t', strict=True)
                if not reader.fieldnames or next(reader, None) is not None:
                    raise ValueError('Empty result must be a fresh header-only table')
    except (OSError, EOFError, zlib.error, UnicodeError, csv.Error, KeyError, TypeError, ValueError) as exc:
        return set(), 'Current KO/Pathway artifacts could not be verified: ' + str(exc)
    return allowed, ''


def ko_route_status(output):
    output = output.resolve()
    scopes = {path for path in output.rglob('*') if path.is_dir()
              and path.name in {'KO enrichment', 'Pathway enrichment'}
              and path.parent.name == 'Additional annotation'
              and path.parent.parent.name == 'Intermediate files'
              and not any(part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(output))}
    blocked, summaries, statuses, artifacts = {}, [], [], {}
    for scope in sorted(scopes):
        status_path = scope / 'status.json'
        try:
            if status_path.is_symlink():
                raise ValueError('Symlink status')
            status = json.loads(status_path.read_text(encoding='utf-8-sig'))
            statuses.append(status_path)
            allowed, reason = ko_scope_artifacts(scope, status)
        except (OSError, UnicodeError, ValueError) as exc:
            status, allowed, reason = {}, set(), 'Current KO/Pathway status unavailable: ' + type(exc).__name__
        if reason:
            blocked[scope] = reason
        early_empty = (isinstance(status, dict) and status.get('status') == 'empty' and status.get('artifact_schema') == 1
                       and status.get('tables_produced') is False and status.get('current_artifacts') == [])
        artifacts[scope] = allowed
        summaries.append({'analysis': scope.name, 'directory': scope.relative_to(output).as_posix(),
                          'status': ('disabled' if isinstance(status, dict) and status.get('status') == 'disabled'
                                     else 'empty' if early_empty else 'not_available') if reason else status['status'], 'reason': reason})
    return blocked, summaries, statuses, scopes, artifacts


def optional_route_fingerprint(output):
    """Bind generated optional sheets to exact current scope decisions and inputs."""
    output = output.resolve()
    blocked, summaries, statuses, scopes = optional_route_status(output)
    files = sorted(set(statuses) | {scope / 'enrichment_results.tsv' for scope in scopes
                                  if scope not in blocked and (scope / 'enrichment_results.tsv').is_file()})
    payload = {'scopes': summaries, 'files': [(path.relative_to(output).as_posix(), shared.sha256_file(path))
                                             for path in files]}
    ko_blocked, ko_summaries, ko_statuses, ko_scopes, ko_artifacts = ko_route_status(output)
    prefix = 'BRA-optional-v1:'
    if ko_scopes:
        ko_files = sorted(set(ko_statuses))  # Status binds logical names and uncompressed digests across gzip compaction.
        payload['ko_scopes'] = ko_summaries
        payload['ko_files'] = [(path.relative_to(output).as_posix(), shared.sha256_file(path)) for path in ko_files]
        prefix = 'BRA-optional-v2:'
    return prefix + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def verified_optional_workbook(path, output, has_scopes):
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True)
    try:
        has_sheets = any(re.match(r'^(?:NSEA|MeSH ORA|MeSH GSEA|KO enrichment|KO mapping|KO background|Pathway enrichment|Pathway mapping|Pathway background)(?: |$)', name)
                         for name in book.sheetnames)
        return (not has_scopes and not has_sheets) or book.properties.identifier == optional_route_fingerprint(output)
    finally:
        book.close()


def optional_route_diagnostic(path, disabled=False):
    if disabled:
        # Historical coverage and status pages can still describe a completed run.
        if path.suffix.lower() in {'.log', '.txt'}:
            return True
        if path.name == 'status.json':
            try:
                state = json.loads(path.read_text(encoding='utf-8-sig'))
                return isinstance(state, dict) and state.get('status') == 'disabled'
            except (OSError, UnicodeError, ValueError):
                return False
        return False
    return (path.name in {'companion_status_interactive.html', 'status.json',
                          'Identifier coverage.json', 'Reference identifier bridge.tsv'}
            or path.suffix.lower() in {'.log', '.txt'})



def close_archive_script_dependencies(output, included, generated, omitted):
    """Resolve literal local script dependencies in archive copies only."""
    import html
    import posixpath
    import urllib.parse
    from html.parser import HTMLParser
    root = output.resolve()
    trusted = {"3b6e15d45dbb7fca5bd2094291e961ddc5472cd887009e6009a56dab668d721f": 4815814}
    verified = {}

    class Scripts(HTMLParser):
        def __init__(self, text):
            super().__init__(convert_charrefs=False)
            self.offsets = [0] + [match.end() for match in re.finditer("\\n", text)]
            self.refs = []
            self.base = None
        def handle_starttag(self, tag, attrs):
            if tag == "base":
                values = [v for k,v in attrs if k == "href" and v]
                if values:
                    if self.base is not None: raise ValueError("Ambiguous base URL")
                    self.base = values[0]
            if tag != "script": return
            values = [v for k,v in attrs if k == "src"]
            if not values: return
            if len(values) != 1 or values[0] is None: raise ValueError("Ambiguous script URL")
            raw = self.get_starttag_text()
            attribute = re.compile(r"""([^\s/>=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]*)))?""")
            begin = re.match(r"<\s*script\b", raw, re.I).end()
            tokens = [token for token in attribute.finditer(raw, begin) if token[1].lower() == "src"]
            if len(tokens) != 1: raise ValueError("Unrecognized script URL")
            match = tokens[0]
            group = next((i for i in (2,3,4) if match[i] is not None), None)
            if group is None or html.unescape(match[group]) != values[0]:
                raise ValueError("Script URL source span is ambiguous")
            line,col = self.getpos()
            start = self.offsets[line-1] + col
            self.refs.append((start+match.start(group), start+match.end(group), values[0]))

    def local_path(directory, value):
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme or parsed.netloc:
            if parsed.scheme in ("http","https","data") or (not parsed.scheme and parsed.netloc): return None, parsed
            raise ValueError("Non-portable script URL")
        decoded = urllib.parse.unquote(parsed.path)
        if "\\" in decoded or ":" in decoded or decoded.startswith("/") or any(ord(c)<32 or ord(c)==127 for c in decoded):
            raise ValueError("Unsafe local script path")
        member = posixpath.normpath(posixpath.join(directory, decoded))
        if member == ".." or member.startswith("../") or member.startswith("/"):
            raise ValueError("Script dependency escaped the result folder")
        return member, parsed

    def runtime(member):
        path = root / member
        current = path
        while current != root:
            stat = current.lstat()
            if current.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
                raise ValueError("Linked script dependency is not collected")
            current = current.parent
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file() or path.name.lower() != "plotly.min.js":
            raise ValueError("Missing or unverified local script dependency")
        before = path.stat()
        identity = (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)
        if identity in verified: return verified[identity]
        if before.st_size not in trusted.values(): raise ValueError("Unverified Plotly runtime size")
        digest = hashlib.sha256()
        blocks = []
        with path.open("rb") as stream:
            remaining = before.st_size
            while remaining:
                block = stream.read(min(1024*1024, remaining))
                if not block: raise ValueError("Script dependency shortened during verification")
                digest.update(block)
                blocks.append(block)
                remaining -= len(block)
            if stream.read(1): raise ValueError("Script dependency grew during verification")
        after = path.stat()
        if identity != (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
            raise ValueError("Script dependency changed during verification")
        value = digest.hexdigest()
        if trusted.get(value) != after.st_size: raise ValueError("Unverified Plotly runtime content")
        answer = (path, value, b"".join(blocks))
        verified[identity] = answer
        return answer

    for name in sorted(list(included)):
        if Path(name).suffix.lower() not in (".html", ".htm"): continue
        source = included[name][0]
        try:
            original = generated.get(name)
            if original is None: original = source.read_bytes()
            text = original.decode("utf-8-sig")
            parser = Scripts(text);parser.feed(text);parser.close()
            directory = posixpath.dirname(name)
            if parser.base:
                base, base_url = local_path(directory, parser.base)
                if base is None: raise ValueError("Remote base URL prevents offline script verification")
                if base_url.path:
                    directory = base if base_url.path.endswith("/") else posixpath.dirname(base)
            patches, pending, assets = [], {}, {}
            for start,end,value in parser.refs:
                member, url = local_path(directory, value)
                if member is None or not url.path: continue
                if member in included: continue
                path,digest,payload = runtime(member)
                neutral = "Figures/_shared/plotly-" + digest + ".min.js"
                collisions = [key for key in included if key.casefold() == neutral.casefold()]
                if collisions:
                    if collisions != [neutral]:
                        raise ValueError("Shared script archive destination has a case collision")
                    prior = generated.get(neutral)
                    if prior is None:
                        with included[neutral][0].open("rb") as stream:
                            prior = stream.read(len(payload)+1)
                    if prior != payload:
                        raise ValueError("Shared script archive destination conflicts")
                pending[neutral] = (path, "Verified shared offline Plotly runtime")
                assets[neutral] = payload
                relative = posixpath.relpath(neutral, directory or ".")
                updated = urllib.parse.urlunsplit(("", "", urllib.parse.quote(relative, safe="/._-"), url.query, url.fragment))
                patches.append((start,end,html.escape(updated, quote=True)))
            for start,end,value in reversed(patches): text = text[:start] + value + text[end:]
            included.update(pending)
            generated.update(assets)
            if patches:
                generated[name] = (b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")
        except (OSError, ValueError, UnicodeError) as error:
            included.pop(name, None);generated.pop(name, None)
            omitted.append({"path":name,"reason":"Offline script dependency could not be verified: "+str(error)})


def close_archive_gsea_dependencies(output, included, generated, omitted):
    """Check declarative curve payloads without evaluating any JavaScript."""
    import math
    import posixpath
    import struct
    import urllib.parse
    from html.parser import HTMLParser

    class Scripts(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.inside = False
            self.parts = []
            self.has_base = False
        def handle_starttag(self, tag, attrs):
            if tag == 'base' and any(key == 'href' for key, _ in attrs): self.has_base = True
            self.inside = tag == 'script'
        def handle_endtag(self, tag):
            if tag == 'script': self.inside = False
        def handle_data(self, data):
            if self.inside and re.search(r'"running_asset"\s*:', data): self.parts.append(data)

    root = output.resolve()
    eligible = re.compile(r'(?:^|/)gsea\.assets/([a-f0-9]{64})\.js$')
    decoder = json.JSONDecoder()
    cache, used = {}, set()

    def validate(member):
        if member in cache: return cache[member]
        if member not in included: raise ValueError('Declared GSEA curve asset is missing: ' + member)
        path = included[member][0]
        if (not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(root))):
            raise ValueError('Unsafe GSEA curve asset path: ' + member)
        payload = generated.get(member)
        if payload is None: payload = path.read_bytes()
        match = re.fullmatch(rb'window\.BRA_gseaCurveLoaded\("([a-f0-9]{64})",(\[.*\])\);\n?', payload, re.S)
        if not match: raise ValueError('Invalid GSEA curve callback: ' + member)
        key = Path(member).stem
        if match[1].decode('ascii') != key or hashlib.sha256(match[2]).hexdigest() != key:
            raise ValueError('GSEA curve JSON digest differs: ' + member)
        values = json.loads(match[2])
        if (not isinstance(values, list) or not values or any(type(v) not in (int, float) or not math.isfinite(v) for v in values)):
            raise ValueError('GSEA curve must be a finite numeric vector: ' + member)
        digest = hashlib.sha256()
        for value in values: digest.update(struct.pack('<d', value))
        answer = (len(values), digest.hexdigest(), hashlib.sha256(payload).hexdigest())
        cache[member] = answer
        return answer

    def declarations(value, ranks=None):
        if isinstance(value, dict):
            if 'bra_gsea_ranks' in value:
                rank_values = value['bra_gsea_ranks']
                if not isinstance(rank_values, list): raise ValueError('GSEA rank vector is invalid')
                ranks = len(rank_values)
            if 'running_asset' in value: yield value, ranks
            for item in value.values():
                if isinstance(item, (dict, list)): yield from declarations(item, ranks)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, (dict, list)): yield from declarations(item, ranks)

    for name in sorted(list(included)):
        if Path(name).suffix.lower() not in {'.html', '.htm'}: continue
        try:
            raw = generated.get(name)
            if raw is None: raw = included[name][0].read_bytes()
            text = raw.decode('utf-8-sig')
            if not re.search(r'"running_asset"\s*:', text): continue
            parser = Scripts(); parser.feed(text); parser.close()
            if parser.has_base: raise ValueError('GSEA curve base URL is not portable')
            found, page_assets = 0, set()
            for script in parser.parts:
                offset = 0
                while True:
                    start = re.search(r'[\[{]', script[offset:])
                    if start is None: break
                    begin = offset + start.start()
                    try:
                        value, end = decoder.raw_decode(script, begin)
                    except ValueError:
                        offset = begin + 1
                        continue
                    offset = end
                    # Legacy diagnostic pages may pass a term directly to the loader.
                    argument = re.match(r'\s*,\s*(\d+)\s*\)', script[end:])
                    legacy_ranks = int(argument[1]) if argument else None
                    for row, ranks in declarations(value, legacy_ranks):
                        found += 1
                        if ('running_sha256' in row) != ('running_length' in row):
                            raise ValueError('GSEA curve verification metadata is incomplete')
                        asset = row['running_asset']
                        if not isinstance(asset, str): raise ValueError('Invalid declared GSEA curve URL')
                        url = urllib.parse.urlsplit(asset)
                        decoded = urllib.parse.unquote(url.path)
                        if (url.scheme or url.netloc or not decoded or '\\' in decoded or ':' in decoded or decoded.startswith('/')
                                or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
                            raise ValueError('Unsafe declared GSEA curve URL')
                        member = posixpath.normpath(posixpath.join(posixpath.dirname(name), decoded))
                        if not eligible.search(member) or member.startswith('../'):
                            raise ValueError('Invalid declared GSEA curve filename: ' + member)
                        length, digest, _ = validate(member)
                        expected = row.get('running_length', ranks)
                        if (type(expected) is not int or expected != length or (ranks is not None and ranks != length)):
                            raise ValueError('GSEA curve/rank length differs: ' + member)
                        if 'running_sha256' in row and row['running_sha256'] != digest:
                            raise ValueError('GSEA curve numerical digest differs: ' + member)
                        page_assets.add(member)
            if not found: raise ValueError('Declared GSEA curve metadata could not be verified')
            used.update(page_assets)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError, UnicodeError) as exc:
            included.pop(name, None); generated.pop(name, None)
            omitted.append({'path': name, 'reason': 'GSEA curve dependency could not be verified: ' + str(exc)})
    for name in sorted(list(included)):
        if eligible.search(name) and name not in used:
            included.pop(name, None); generated.pop(name, None)
            omitted.append({'path': name, 'reason': 'GSEA curve is not referenced by a verified archived page'})
    return {name: cache[name][2] for name in used}


def build_publication_bundle(mode: str, config: dict, output: Path, tables: list[tuple[str, str]],
                             figures: set[str], workbook: Path) -> Path | None:
    if not shared.as_bool(config.get('publication_bundle_enabled'), False):
        return None
    from finalize_results import report_configuration, read_optional_enrichment_status
    output = output.resolve()
    included = {}
    generated = {}
    configuration_redacted = False
    omitted = []
    expected = []
    additional = output/'Intermediate files/Additional annotation'
    components = {}
    blocked_routes, optional_status, optional_status_files, optional_scopes = optional_route_status(output)
    disabled_optional = {output / row['directory'] for row in optional_status if row['status'] == 'disabled'}
    if optional_status:
        components['NSEA/MeSH routes'] = optional_status
    ko_blocked, ko_summaries, ko_statuses, ko_scopes, ko_artifacts = ko_route_status(output)
    if ko_summaries:
        components['KO/Pathway routes'] = ko_summaries
    failed_scopes = []
    for kind in ('KO', 'Pathway'):
        scope = additional/f'{kind} enrichment'
        status_path = scope/'status.json'
        status, status_problem = read_optional_enrichment_status(status_path)
        components[kind+' enrichment'] = status if status is not None and not status_problem else {
            'status': 'not_available', 'reason': status_problem or 'status file is missing'
        }
        if status_problem or status is None:
            failed_scopes.append(scope)
        if isinstance(status, dict) and status.get('status') == 'disabled':
            components[kind+' enrichment'] = status
        if (isinstance(status, dict) and status.get('status') == 'empty' and status.get('artifact_schema') == 1
                and status.get('tables_produced') is False and status.get('current_artifacts') == []):
            components[kind+' enrichment'] = status
    components['DE annotated tables'] = 'available' if (additional/'DE annotated tables').is_dir() else 'not_available'
    qc_folders = (output/'qc/additional', output/'Additional QC')
    components['QC'] = 'available' if any(path.is_dir() for path in qc_folders) or (
        config.get('publication_qc_summary_file') and Path(config['publication_qc_summary_file']).is_file()) else 'not_available'

    def add(path: Path, role: str, archive_name: str | None = None) -> None:
        relative = archive_name or path.relative_to(output).as_posix()
        if not path.is_file():
            expected.append({'path': relative, 'status':'not_available', 'role':role})
            return
        if path.is_symlink() or (archive_name is None and not path.resolve().is_relative_to(output)):
            omitted.append({'path':relative,'reason':'Symlink/outside result directory; not collected'})
            return
        blocked_scope = next((scope for scope in blocked_routes if path.is_relative_to(scope)), None)
        if blocked_scope is not None and not optional_route_diagnostic(path, blocked_scope in disabled_optional):
            omitted.append({'path': relative, 'reason': blocked_routes[blocked_scope]
                            + '; retained local result artifact was not published'})
            return
        ko_scope = next((scope for scope in ko_scopes if path.is_relative_to(scope)), None)
        if (ko_scope is not None and path.name != 'status.json' and path.suffix.lower() not in {'.log', '.txt'}
                and path not in ko_artifacts[ko_scope]):
            omitted.append({'path': relative, 'reason': ko_blocked.get(ko_scope,
                'Artifact is absent from current KO/Pathway inventory') + '; retained local artifact was not published'})
            return
        failed_scope = next((scope for scope in failed_scopes if path.is_relative_to(scope)), None)
        if failed_scope is not None and path.name != 'status.json' and path.suffix.lower() not in {'.log', '.txt'}:
            omitted.append({'path':relative,'reason':'Current enrichment status is not confirmed complete; retained local data was not published'})
            return
        included[relative] = (path, role)

    for status_file in optional_status_files:
        add(status_file, 'Current NSEA/MeSH route status, with original comparison labels')
    # Preserve diagnostic evidence even when stale tables and figures are gated.
    for scope in sorted(optional_scopes):
        for artifact in sorted(scope.rglob('*')):
            if artifact.is_file() and optional_route_diagnostic(artifact):
                add(artifact, 'Retained NSEA/MeSH route diagnostics and status')
    for title, filename in tables:
        add(output/filename, title)
    if workbook.is_file():
        try:
            verified = verified_optional_workbook(workbook, output, bool(optional_scopes or optional_status_files or ko_scopes))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            verified = False
        if verified:
            add(workbook, 'Verified result workbook')
        else:
            omitted.append({'path': workbook.name, 'reason':
                'Workbook optional-route integrity is unverified or differs from current status/tables; '
                'regenerate the workbook before publishing. Original local workbook preserved.'})
    else:
        add(workbook, 'Verified result workbook')
    if (output/'plotly.min.js').is_file():
        add(output/'plotly.min.js', 'Offline plot runtime')
    for folder in (output/'contrasts', output/'gsea.assets', output/'Intermediate files/Contrasts',
                   output/'Intermediate files/Comparisons', output/'Intermediate files/Directional ORA',
                   output/'Intermediate files/GSEA alongside ORA', output/'Intermediate files/Optional enrichment',
                   output/'Intermediate files/Integrated database runs'):
        if folder.is_dir():
            for item in sorted(folder.rglob('*')):
                if item.is_file() and (item.suffix.lower() in {'.tsv','.csv','.html','.js','.svg','.rds','.npz','.gson'} or
                    item.name in {'status.json','gsea rng provenance.json','gsea rng before.rds','gsea rng after.rds'}):
                    add(item, 'Comparison/optional analysis result and figure dependencies')
    for name in sorted(figures):
        assets = output/(('gsea.assets') if name.startswith('gsea_') else str(Path(name).with_suffix('.assets')))
        if assets.is_dir():
            for item in sorted(assets.rglob('*')):
                if item.is_file() and item.suffix.lower() == '.js':
                    add(item,'Offline figure data')
    for name in sorted(figures):
        if (output/name).is_file():
            add(output/name, 'Existing interactive/vector/raster figure')
    for folder in (output/'Figures', additional, *qc_folders):
        if folder.is_dir():
            for path in sorted(folder.rglob('*')):
                if path.name == 'configuration.json':
                    continue  # Parameters are redacted once in manifest.json, not copied raw.
                if path.is_file() and path.suffix.lower() in {'.tsv','.csv','.json','.txt','.log','.svg','.pdf','.png','.html','.js','.gson'}:
                    add(path, 'Figure' if folder.name == 'Figures' else 'Annotation/QC evidence and provenance')
    for name in ('R_session_info.txt','de_summary.json','enrichment_summary.json','network_summary.json',
                 'integrated_external_summary.json','Functional run status.json','Analysis log.log','Complete pipeline log.txt','de run.log','enrichment run.log','network run.log','combined run.log'):
        if (output/name).is_file():
            add(output/name, 'Run summary/software provenance/log')
    for path in sorted((output/'Intermediate files').glob('*')):
        if path.is_file() and path.suffix in {'.json','.txt'} and path.name.lower() != 'configuration.json':
            add(path, 'Run/software/database provenance')
    # Retain workbook configuration references in exported result bundles.
    for name in ('Complete run configuration.json.gz', 'Complete run configuration.json'):
        artifact = output / 'Intermediate files' / 'Provenance' / name
        if not artifact.is_file():
            continue
        add(artifact, 'Complete run configuration with credential values redacted')
        relative = artifact.relative_to(output).as_posix()
        if relative not in included:
            continue
    for name in ('gsea rng before.rds', 'gsea rng after.rds', 'gsea rng provenance.json', 'expression trend inputs.npz'):
        for folder in (output, output/'Intermediate files'):
            if (folder/name).is_file():
                add(folder/name, 'Exact analysis reproducibility state')
    if config.get('publication_qc_summary_file'):
        path=Path(config['publication_qc_summary_file'])
        add(path,'Explicit QC summary','QC/'+path.name)
    if not any(role == 'Figure' or 'figure' in role for _,role in included.values()):
        expected.append({'path':'Figures/','status':'not_available','role':'Key figures; no re-render performed'})
    if not any(path.suffix.lower() in {'.svg','.pdf'} for path,_ in included.values()):
        expected.append({'path':'Vector figures','status':'not_available','role':'Use existing browser vector export; no conversion invented'})
    for name, (path, role) in list(included.items()):
        if path.suffix.lower() == '.xlsx':
            safe_book = public_workbook(path)
            if safe_book is not None:
                generated[name] = safe_book
                configuration_redacted = True
        elif name not in generated and path.name.lower().endswith(('.json', '.json.gz')):
            opener = gzip.open if path.suffix.lower() == '.gz' else open
            try:
                with opener(path, 'rt', encoding='utf-8-sig') as stream:
                    raw = json.load(stream)
            except (OSError, EOFError, UnicodeError, json.JSONDecodeError, zlib.error):
                # Optional evidence must not abort the entire publication bundle,
                # nor be copied unchecked when its credential keys cannot be read.
                omitted.append({'path': name, 'reason': 'Unreadable JSON; credential redaction could not be verified'})
                del included[name]
                continue
            sanitized = public_parameters(raw)
            if sanitized != raw:
                payload = json.dumps(sanitized, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                generated[name] = gzip.compress(payload, mtime=0) if opener is gzip.open else payload
                configuration_redacted = True
    close_archive_script_dependencies(output, included, generated, omitted)
    curve_checksums = close_archive_gsea_dependencies(output, included, generated, omitted)
    records=[]
    for name,(path,role) in sorted(included.items()):
        records.append({'path':name,'role':role,'size_bytes':len(generated[name]) if name in generated else path.stat().st_size,'sha256':hashlib.sha256(generated[name]).hexdigest() if name in generated else shared.sha256_file(path)})
    checksums = {row['path']: row['sha256'] for row in records}
    if any(checksums.get(name) != digest for name, digest in curve_checksums.items()):
        raise ValueError('GSEA curve changed after dependency verification')
    manifest = {'schema':1,'mode':mode,'policy':'Existing outputs only; no analyses or figure re-rendering',
                'files':records,'missing_outputs':expected,'omitted_outputs':omitted,'components':public_parameters(components),
                'bundle_runtime':{'python':platform.python_version(),'compression':'ZIP_DEFLATED level 6'},
                'parameters':public_parameters(report_configuration(config)),
                'configuration_credentials_redacted':configuration_redacted}
    target = output/'Publication bundle.zip'
    temporary = target.with_suffix('.zip.tmp')
    def entry(name: str) -> zipfile.ZipInfo:
        item = zipfile.ZipInfo(name, date_time=(1980,1,1,0,0,0))
        item.compress_type = zipfile.ZIP_DEFLATED
        item.create_system = 3
        item.external_attr = 0o100644 << 16
        return item
    try:
        with zipfile.ZipFile(temporary,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6,allowZip64=True) as archive:
            for name,(path,_) in sorted(included.items()):
                if name in generated:
                    archive.writestr(entry(name), generated[name])
                    continue
                digest=hashlib.sha256()
                with path.open('rb') as source, archive.open(entry(name),'w',force_zip64=True) as destination:
                    while block := source.read(1024*1024):
                        digest.update(block);destination.write(block)
                if digest.hexdigest() != checksums[name]:
                    raise ValueError(f'Output changed during bundle assembly: {path}')
            archive.writestr(entry('manifest.json'),json.dumps(manifest,indent=2,sort_keys=True).encode())
            lines=['# Publication bundle', '', 'Composed from existing outputs; no new scientific analysis.', '',
                   '## Included files', *[f"- {row['path']} — {row['role']}" for row in records], '',
                   '## Missing or omitted outputs', *[f"- {row['path']}: {row.get('reason','not available')}" for row in expected+omitted], '',
                   '## Optional component status', *[f'- {key}: {value.get("status") if isinstance(value,dict) else value}' for key,value in components.items()], '',
                   'Machine-readable metadata, parameters and SHA-256 hashes: manifest.json.',
                   'Check provider licensing and personal paths/logs before public distribution.']
            archive.writestr(entry('INDEX.md'),'\n'.join(lines).encode())
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise ValueError('Publication ZIP verification failed')
        os.replace(temporary,target)
    finally:
        temporary.unlink(missing_ok=True)
    print(f'PUBLICATION_BUNDLE\t{target}\t{len(records)} files; {len(expected)+len(omitted)} missing/omitted entries',flush=True)
    return target


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['de','enrichment','network','combined'])
    parser.add_argument('config',type=Path)
    args=parser.parse_args()
    from finalize_results import TABLES, AUTOMATIC_FIGURES, workbook_name
    cfg=shared.read_json(args.config)
    cfg['publication_bundle_enabled']=True  # Explicit CLI action, no GUI/pipeline analysis rerun.
    root=Path(cfg['output_dir'])
    build_publication_bundle(args.mode,cfg,root,TABLES[args.mode],AUTOMATIC_FIGURES[args.mode],root/workbook_name(args.mode,cfg))
