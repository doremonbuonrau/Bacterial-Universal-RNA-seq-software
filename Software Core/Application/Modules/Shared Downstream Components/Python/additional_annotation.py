#!/usr/bin/env python3
"""Opt-in local/imported eggNOG evidence; never predict genes or download data."""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import online_annotation as shared

EGGNOG_VERSION = "2.1.13"
EGGNOG_DB_VERSION = "5.0.2"
EGGNOG_PROVIDER = "https://github.com/eggnogdb/eggnog-mapper/releases/tag/2.1.13"
EGGNOG_DB_FILES = ("eggnog.db", "eggnog.taxa.db", "eggnog_proteins.dmnd")
EGGNOG_FIELDS = {
    "Preferred_name": "eggnog_gene_name", "Description": "eggnog_description",
    "GOs": "eggnog_go", "KEGG_ko": "eggnog_ko", "KEGG_Pathway": "eggnog_pathway",
    "KEGG_Module": "eggnog_module", "EC": "eggnog_ec",
    "COG_category": "eggnog_cog_category", "eggNOG_OGs": "eggnog_ortholog_groups",
}


def parse_eggnog(path: Path, declared_version: str) -> tuple[list[dict[str, str]], list[str]]:
    """Header names are authoritative; comments/footer are not data records."""
    if declared_version != EGGNOG_VERSION:
        raise ValueError(f"Supported eggNOG-mapper version is {EGGNOG_VERSION}; got {declared_version!r}")
    fields = []
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for line in handle:
            version = re.search(r"\bemapper-([\w.]+)", line) if line.startswith("##") else None
            if version and version.group(1) != declared_version:
                raise ValueError("eggNOG result header conflicts with declared tool version")
            database = re.search(r"(?:Installed eggNOG DB version:|eggNOG DB version:)\s*([\w.]+)", line) if line.startswith("##") else None
            if database and database.group(1) != EGGNOG_DB_VERSION:
                raise ValueError("eggNOG result header conflicts with declared database release")
            if line.startswith("##") or not line.strip():
                continue
            values = next(csv.reader([line], delimiter="\t"))
            if values[0].lstrip("#") == "query":
                fields = [value.lstrip("#") for value in values]
                if len(fields) != len(set(fields)):
                    raise ValueError("Duplicate eggNOG column names")
                if {"gene_id", "identifier_status"}.intersection(fields):
                    raise ValueError("Unexpected reserved eggNOG evidence column")
                required = {"query", "seed_ortholog", "evalue", "score", "GOs", "KEGG_ko", "eggNOG_OGs"}
                if not required.issubset(fields):
                    raise ValueError(f"Incompatible eggNOG columns: missing {sorted(required - set(fields))}")
                continue
            if line.startswith("#"):
                continue
            if not fields or len(values) != len(fields):
                raise ValueError("eggNOG row is missing its named header or has a mismatched column count")
            row = dict(zip(fields, values))
            if not row['query'].strip() or row['seed_ortholog'].strip() in {'','-'}:
                raise ValueError('eggNOG annotation row is missing its query/seed ortholog evidence')
            for name in ("evalue", "score"):
                number = float(row[name])
                if not math.isfinite(number) or number < 0:
                    raise ValueError(f"Invalid eggNOG {name} for {row['query']}")
            rows.append(row)
    if not fields:
        raise ValueError("No eggNOG annotation header found (import .emapper.annotations, not .hits)")
    return rows, fields


def match_query(query: str, aliases: dict[str, str | None]) -> tuple[str, str]:
    tokens = shared.identifier_variants(query)
    if any(token in aliases and aliases[token] is None for token in tokens):
        return "", "ambiguous_identifier"
    matches = {aliases[token] for token in tokens if aliases.get(token)}
    if len(matches) == 1:
        return next(iter(matches)), "mapped"
    return "", "ambiguous_identifier" if matches else "outside_counted_gene_universe"


def protein_queries(path: Path, aliases: dict[str, str | None], destination: Path) -> tuple[dict[str, str], list[dict[str, str]]]:
    opener = shared.gzip.open if path.name.lower().endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8-sig") as handle:
        names = [line[1:].strip().split()[0] for line in handle if line.startswith(">") and line[1:].strip()]
    if len(names) != len(set(names)):
        raise ValueError("Duplicate protein FASTA IDs are not a safe gene-to-query mapping")
    sequences = shared.parse_fasta(path)
    if sequences and all(set(sequence.upper().rstrip('*')) <= set('ACGTUN') for sequence in sequences.values()):
        raise ValueError('Nucleotide-only/ambiguous FASTA is not validated reference protein input; browse to assembly-matched .faa. No automatic translation is performed.')
    query_genes = {}
    retained = {}
    audit = []
    for i, (protein_id, sequence) in enumerate(sequences.items(), 1):
        gene, status = match_query(protein_id, aliases)
        query = f"BRAQ{i:08d}" if gene else ""
        if gene:
            sequence = sequence.rstrip("*")
            if sequence and set(sequence.upper()) <= set('ACGTUN'):
                raise ValueError(f'Nucleotide-only/ambiguous query {protein_id} is not validated protein input; no automatic translation is performed')
            if not sequence or re.search(r"[^ACDEFGHIKLMNPQRSTVWYBXZJUO]", sequence):
                raise ValueError(f"Invalid supplied protein sequence {protein_id}; no automatic gene prediction/translation is performed")
            retained[query] = sequence
            query_genes[query] = gene
        audit.append({"gene_id": gene, "protein_id": protein_id, "query_id": query, "status": status,
                      "sequence_sha256": shared.hashlib.sha256(sequence.encode()).hexdigest()})
    if not retained:
        raise ValueError("No supplied proteins map unambiguously to the counted gene universe")
    shared._write_fasta(destination, retained)
    return query_genes, audit


def local_eggnog(options: dict, queries: Path, work: Path) -> tuple[Path, dict]:
    data_dir = Path(str(options.get("data_dir", ""))).expanduser().resolve()
    if not str(options.get("data_dir", "")).strip():
        raise ValueError("Configure the existing local eggNOG DB directory; no automatic database download is allowed")
    tool = str(options.get("tool_path", "")).strip() or shutil.which("emapper.py")
    if not tool:
        candidates = [Path.home() / prefix / "envs/prok-rnaseq-eggnog/bin/emapper.py"
                      for prefix in (".local/share/prok-rnaseq/miniforge3", "miniforge3")]
        tool = str(next((path for path in candidates if path.is_file()), candidates[0]))
    if not Path(tool).is_file():
        raise ValueError("Optional eggNOG-mapper is unavailable; install the optional tool or import a compatible result")
    env = dict(os.environ, EGGNOG_DATA_DIR=str(data_dir))
    env["PATH"] = str(Path(tool).resolve().parent) + os.pathsep + env.get("PATH", "")
    version_command = [tool, "--version", "--data_dir", str(data_dir)]
    version = subprocess.run(version_command, env=env, check=True, capture_output=True, text=True, timeout=60)
    version_text = version.stdout + version.stderr
    if not re.search(r"\bemapper-2\.1\.13(?=\s|/|$)", version_text):
        raise ValueError(f"Local eggNOG-mapper must be {EGGNOG_VERSION}")
    if not re.search(r"Installed eggNOG DB version:\s*5\.0\.2(?=\s|/|$)", version_text):
        raise ValueError(f"Local eggNOG DB must be {EGGNOG_DB_VERSION}; incompatible/unknown DB rejected")
    checksums = {}
    for name in EGGNOG_DB_FILES:
        path = data_dir / name
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Incomplete local eggNOG database: {name}")
        checksums[name] = shared.sha256_file(path)
    shared._record_library_entry(f"eggNOG {EGGNOG_DB_VERSION}", data_dir, {
        "provider": EGGNOG_PROVIDER, "release": EGGNOG_DB_VERSION,
        "tool_version": EGGNOG_VERSION, "checksums": checksums,
        "license_note": "eggNOG v5 data: CC BY-NC 4.0; verify provider terms before use",
    })
    (work / "tool_version.txt").write_text(version_text, encoding="utf-8")
    cpu = int(options.get("threads", 2))
    if not 1 <= cpu <= 256:
        raise ValueError("eggNOG CPU threads must be 1..256")
    command = [tool, "-i", str(queries), "--itype", "proteins", "-m", "diamond",
               "--data_dir", str(data_dir), "--cpu", str(cpu), "--output_dir", str(work), "-o", "annotation"]
    print("Running optional local eggNOG-mapper on audited supplied proteins (no gene prediction).", flush=True)
    subprocess.run(command, env=env, check=True)
    return work / "annotation.emapper.annotations", {"command": command, "version_command": version_command,
            "version_output": version_text, "database_dir": str(data_dir), "database_checksums": checksums,
            "protein_queries_sha256": shared.sha256_file(queries)}


def run_eggnog(config_path: Path) -> int:
    cfg = shared.read_json(config_path)
    additional = cfg.get("additional_annotation", {})
    if not isinstance(additional, dict) or not isinstance(additional.get("eggnog", {}), dict):
        raise ValueError("additional_annotation.eggnog must be a configuration object")
    options = additional.get("eggnog", {})
    if not shared.as_bool(options.get("enabled"), False):
        return 0  # No new output/cache/commands with the option OFF.
    if str(options.get("db_version", "")) != EGGNOG_DB_VERSION:
        raise ValueError(f"Declare eggNOG DB release {EGGNOG_DB_VERSION}; do not silently combine releases")
    if str(options.get("tool_version", "")) != EGGNOG_VERSION:
        raise ValueError(f"Declare eggNOG-mapper version {EGGNOG_VERSION}")
    universe = Path(str(options.get("gene_universe_file", "")))
    genes = shared.read_first_column(universe, str(options.get("gene_column", "gene_id")))
    if not genes:
        raise ValueError("The authoritative counted-gene table/matrix is empty")
    # Explicit local inputs only: do not scan other projects or infer new IDs.
    bridge = str(options.get("identifier_bridge_file", "")).strip()
    aliases_by_gene, _, sources = shared.build_identifier_bridge(genes, [Path(bridge)] if bridge else [])
    aliases = shared._requested_alias_index(aliases_by_gene)
    destination = Path(cfg["output_dir"]) / "Intermediate files/Additional annotation/eggNOG"
    fingerprint = annotation_fingerprint(options, 'eggnog')
    if annotation_reusable(destination, fingerprint):
        print('Reusing equivalent checksum-verified eggNOG annotation; no tool/annotation rerun.', flush=True)
        return 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    provenance = {"source": "eggNOG", "provider": EGGNOG_PROVIDER,
                  "tool_version": EGGNOG_VERSION, "database_release": EGGNOG_DB_VERSION,
                  "date_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "counted_universe_sha256": shared.sha256_file(universe), "counted_genes": len(genes),
                  "identifier_bridge_sources": sources,
                  "identifier_bridge_sha256": shared.sha256_file(Path(bridge)) if bridge else "",
                  "mode": str(options.get("mode", "import"))}
    with tempfile.TemporaryDirectory(prefix="eggNOG_", dir=destination.parent) as temporary:
        work = Path(temporary)
        query_genes = {}
        protein_audit = []
        if provenance["mode"] == "local":
            proteins = Path(str(options.get("protein_file", "")))
            query_genes, protein_audit = protein_queries(proteins, aliases, work / "audited_proteins.faa")
            provenance["supplied_proteins_sha256"] = shared.sha256_file(proteins)
            source, local_provenance = local_eggnog(options, work / "audited_proteins.faa", work)
            provenance.update(local_provenance)
        elif provenance["mode"] == "import":
            source = Path(str(options.get("result_file", "")))
            provenance["database_validation"] = "user-declared release; standalone annotation file does not verify database contents"
        else:
            raise ValueError("eggNOG mode must be import or local")
        records, fields = parse_eggnog(source, EGGNOG_VERSION)
        provenance["source_result_sha256"] = shared.sha256_file(source)
        evidence = []
        per_gene = defaultdict(list)
        for record in records:
            gene, status = (query_genes[record["query"]], "mapped") if record["query"] in query_genes else match_query(record["query"], aliases)
            evidence.append({"gene_id": gene, "identifier_status": status, **record})
            if gene:
                per_gene[gene].append(record)
        rows = []
        for gene in genes:
            hits = per_gene.get(gene, [])
            row = {"gene_id": gene, "eggnog_status": "annotated" if hits else "no_hit_or_no_eligible_protein",
                   "eggnog_seed_ortholog": ";".join(sorted({r['seed_ortholog'] for r in hits}))}
            for source_field, output_field in EGGNOG_FIELDS.items():
                row[output_field] = ";".join(sorted({value.strip() for r in hits
                    for value in ([str(r.get(source_field, ""))] if source_field == "Description" else str(r.get(source_field, "")).split(","))
                    if value.strip() not in {"", "-"}}))
            rows.append(row)
        shared.write_tsv(work / "eggnog_gene_annotations.tsv", rows, list(rows[0]))
        shared.write_tsv(work / "eggnog_evidence.tsv", evidence, ["gene_id", "identifier_status", *fields])
        shared.write_tsv(work / "gene_protein_query_audit.tsv", protein_audit,
                         ["gene_id", "protein_id", "query_id", "status", "sequence_sha256"])
        shared.write_identifier_bridge(work / "identifier_bridge.tsv", aliases_by_gene, sources)
        mapping = []
        for row in rows:
            for key, prefix, label in (("eggnog_go", "", "GO"), ("eggnog_ko", "ko:", "KO")):
                for term in filter(None, row[key].split(";")):
                    term = term.removeprefix(prefix)
                    if re.fullmatch(r"GO:\d{7}" if label == "GO" else r"K\d{5}", term):
                        mapping.append({"gene_id": row["gene_id"], "term_id": term, "term_name": term,
                                        "source": label, "annotation_provenance": f"eggNOG {EGGNOG_DB_VERSION}"})
        shared.write_tsv(work / "eggnog_term2gene.tsv", mapping,
                         ["gene_id", "term_id", "term_name", "source", "annotation_provenance"])
        shared.write_tsv(work / "eggnog_gene_to_ko.tsv", [{"gene_id": row['gene_id'], "ko_id": term.removeprefix('ko:'),
                          "mapping_provenance": f"eggNOG {EGGNOG_DB_VERSION}; KO/reference, not organism-specific"}
                          for row in rows for term in filter(None,row['eggnog_ko'].split(';')) if re.fullmatch(r'(?:ko:)?K\d{5}',term)],
                         ['gene_id','ko_id','mapping_provenance'])
        provenance.update(annotated_genes=len(per_gene), rejected_queries=sum(not r["gene_id"] for r in evidence))
        shared.write_json_atomic(work / "provenance.json", provenance)
        shutil.copy2(source, work / "source.emapper.annotations")
        # Publish only after complete validation; a failed import/run leaves previous results intact.
        destination.mkdir(exist_ok=True)
        for path in work.iterdir():
            if path.is_file():
                os.replace(path, destination / path.name)
    record_annotation_fingerprint(destination, fingerprint)
    print(f"Optional eggNOG evidence ready: {len(per_gene)}/{len(genes)} counted genes; all genes retained.", flush=True)
    return 0


SPECIALIST_LABELS = {"card": "CARD RGI/model-based prediction (not a measured resistance phenotype)",
                     "vfdb": "VFDB homolog / virulence-factor homolog",
                     "phi": "PHI-base homolog", "nr": "Local NR protein homolog"}
SPECIALIST_PROVIDERS = {"card": "https://card.mcmaster.ca/", "vfdb": "https://www.mgc.ac.cn/VFs/",
                       "phi": "https://www.phi-base.org/", "nr": "https://www.ncbi.nlm.nih.gov/"}
HOMOLOGY_FIELDS = ["query", "accession", "identity", "alignment_length", "evalue", "bitscore", "query_coverage", "subject_coverage"]


def specialist_records(path: Path, source: str) -> tuple[list[dict[str, str]], list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        fields = reader.fieldnames or []
        required = ({"ORF_ID", "Cut_Off", "Model_ID", "Model_type", "ARO", "Pass_Bitscore", "Best_Hit_Bitscore"}
                    if source == "card" else set(HOMOLOGY_FIELDS) - {"alignment_length"})
        if len(fields) != len(set(fields)) or not required.issubset(fields):
            raise ValueError(f"Invalid {source} evidence header; missing {sorted(required - set(fields))}")
        if {"gene_id", "identifier_status", "accepted", "interpretation"}.intersection(fields):
            raise ValueError("Reserved specialist evidence columns in imported table")
        rows = list(reader)
    if any(None in row or any(value is None for value in row.values()) for row in rows):
        raise ValueError("Malformed specialist evidence row")
    return rows, fields


def local_card(options: dict, queries: Path, work: Path) -> tuple[Path, dict]:
    tool = str(options.get("tool_path", "")).strip() or shutil.which("rgi")
    if not tool:
        raise ValueError("Optional CARD RGI is unavailable; import a genuine RGI result instead")
    version_command = [tool, "main", "--version"]
    version = subprocess.run(version_command, check=True, capture_output=True, text=True, timeout=60)
    version_text = version.stdout + version.stderr
    if not re.search(r"\b6\.0\.7\b", version_text):
        raise ValueError("The local CARD wrapper requires RGI 6.0.7; other native versions are not validated")
    database = Path(options["input_file"]).resolve()
    content = shared.read_json(database)
    if str(content.get("_version", "")) != str(options["release"]):
        raise ValueError("CARD JSON release does not match the configured release")
    load = [tool, "load", "--card_json", str(database), "--local"]
    # Native RGI runs in a private working directory; never mutate a global model database.
    subprocess.run(load, check=True, cwd=work)
    command = [tool, "main", "-i", str(queries), "-o", str(work / "rgi"),
               "--input_type", "protein", "--alignment_tool", "BLAST", "--local"]
    subprocess.run(command, check=True, cwd=work)
    return work / "rgi.txt", {"tool_version": "6.0.7", "version_output": version_text,
            "version_command": version_command, "database_load_command": load, "command": command}


def run_specialists(config_path: Path) -> int:
    cfg = shared.read_json(config_path)
    additional = cfg.get("additional_annotation", {})
    if not isinstance(additional, dict):
        raise ValueError('additional_annotation must be a configuration object')
    enabled = [(name, additional[name]) for name in SPECIALIST_LABELS
               if isinstance(additional.get(name), dict) and shared.as_bool(additional[name].get("enabled"), False)]
    for name, options in enabled:
        if not str(options.get("release", "")).strip():
            raise ValueError(f"Declare the {name} database release, not an unversioned generic best-hit source")
        genes = shared.read_first_column(Path(options["gene_universe_file"]), str(options.get("gene_column", "gene_id")))
        if not genes:
            raise ValueError("Empty counted gene universe")
        bridge = str(options.get("identifier_bridge_file", "")).strip()
        aliases_by_gene, _, _ = shared.build_identifier_bridge(genes, [Path(bridge)] if bridge else [])
        aliases = shared._requested_alias_index(aliases_by_gene)
        destination = Path(cfg["output_dir"]) / "Intermediate files/Additional annotation" / name
        fingerprint = annotation_fingerprint(options, name)
        if annotation_reusable(destination, fingerprint):
            print(f'Reusing equivalent checksum-verified {name} annotation; no tool/annotation rerun.', flush=True)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        mode = str(options.get("mode", "import"))
        metadata = {"source": name, "database_release": str(options["release"]), "provider": SPECIALIST_PROVIDERS[name],
                    "mode": mode, "interpretation": SPECIALIST_LABELS[name], "counted_genes": len(genes),
                    "counted_universe_sha256": shared.sha256_file(Path(options["gene_universe_file"])),
                    "bridge_sha256": shared.sha256_file(Path(bridge)) if bridge else "",
                    "date_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        limits = {key: float(options.get(key, default)) for key, default in
                  (("identity", 30), ("query_coverage", 50), ("subject_coverage", 50), ("evalue", 1e-5))}
        if any(not math.isfinite(v) or v < 0 for v in limits.values()) or any(limits[key] > 100 for key in ('identity', 'query_coverage', 'subject_coverage')):
            raise ValueError("Invalid specialist homology thresholds")
        metadata['thresholds'] = limits if name != 'card' else {'accepted_hit_classes': ['Perfect', 'Strict'], 'native_model_cutoffs': True}
        with tempfile.TemporaryDirectory(prefix=f"{name}_", dir=destination.parent) as temporary:
            work = Path(temporary)
            query_genes = {}
            if mode == "local":
                queries = work / "audited_proteins.faa"
                proteins = Path(options["protein_file"])
                query_genes, audit = protein_queries(proteins, aliases, queries)
                shared.write_tsv(work / "gene_protein_query_audit.tsv", audit, ['gene_id', 'protein_id', 'query_id', 'status', 'sequence_sha256'])
                metadata['protein_sha256'] = shared.sha256_file(proteins)
                database = Path(options["input_file"])
                metadata['database_sha256'] = shared.sha256_file(database)
                if name == "card":
                    source, local_metadata = local_card(options, queries, work)
                    metadata.update(local_metadata)
                else:
                    # Existing DIAMOND runner, with a local-only database override; no UniProt fallback/download.
                    _, local_metadata = shared.run_diamond(queries, 'protein_fasta', work, False, limits['evalue'], limits['identity'],
                        local_database=database, local_metadata={'sequence_database': name.upper(), 'release': str(options['release'])})
                    version = subprocess.run([shutil.which('diamond'), 'version'], check=True, capture_output=True, text=True, timeout=30)
                    metadata['tool_version'] = version.stdout.strip()
                    metadata['command'] = json.loads(local_metadata['command'])
                    source = work / 'homology.tsv'
                    with (work / 'sequence_database_hits.tsv').open() as handle:
                        hits = [dict(zip(HOMOLOGY_FIELDS, row)) for row in csv.reader(handle, delimiter='\t') if row]
                    shared.write_tsv(source, hits, HOMOLOGY_FIELDS)
                shared._record_library_entry(f"{name.upper()} {options['release']}", database, {
                    'release': str(options['release']), 'provider': SPECIALIST_PROVIDERS[name],
                    'sha256': metadata['database_sha256'], 'tool_version': metadata['tool_version']})
            elif mode == 'import':
                source = Path(options['input_file'])
                metadata['tool_version'] = str(options.get('tool_version', '')).strip()
                if not metadata['tool_version']:
                    raise ValueError('Declare the imported RGI/DIAMOND tool version for source provenance')
                metadata['database_validation'] = 'user-declared source release; standalone hit table cannot verify database contents'
            else:
                raise ValueError('Specialist annotation mode must be import or local')
            records, fields = specialist_records(source, name)
            per_gene = defaultdict(set)
            evidence = []
            for record in records:
                query = record['ORF_ID'] if name == 'card' else record['query']
                gene, status = (query_genes[query], 'mapped') if query in query_genes else match_query(query, aliases)
                if name == 'card':
                    if not record['Model_ID'].strip() or not record['ARO'].strip() or not record['Model_type'].strip():
                        raise ValueError('RGI model/ARO evidence is missing')
                    if record['Cut_Off'] not in {'Perfect', 'Strict', 'Loose'}:
                        raise ValueError('Invalid RGI hit class (generic homology is not an RGI prediction)')
                    accepted = record['Cut_Off'] in {'Perfect', 'Strict'}
                    accession = record['ARO']
                else:
                    values = {key: float(record[key]) for key in ('identity', 'query_coverage', 'subject_coverage', 'evalue', 'bitscore')}
                    if any(not math.isfinite(v) or v < 0 for v in values.values()) or any(values[k] > 100 for k in ('identity','query_coverage','subject_coverage')):
                        raise ValueError('Nonfinite/out-of-range homology evidence')
                    accepted = all(values[key] >= limits[key] for key in ('identity','query_coverage','subject_coverage')) and values['evalue'] <= limits['evalue']
                    accession = record['accession']
                evidence.append({'gene_id': gene, 'identifier_status': status, 'accepted': str(accepted and bool(gene)).lower(),
                                 'interpretation': SPECIALIST_LABELS[name], **record})
                if accepted and gene:
                    per_gene[gene].add(accession)
            rows = [{'gene_id': gene, f'{name}_status': 'accepted_evidence' if per_gene.get(gene) else 'no_accepted_evidence',
                     f'{name}_accessions': ';'.join(sorted(per_gene.get(gene, [])))} for gene in genes]
            shared.write_tsv(work / f'{name}_gene_annotations.tsv', rows, list(rows[0]))
            shared.write_tsv(work / f'{name}_evidence.tsv', evidence, ['gene_id','identifier_status','accepted','interpretation',*fields])
            metadata.update(source_result_sha256=shared.sha256_file(source), annotated_genes=len(per_gene),
                            rejected_identifiers=sum(not row['gene_id'] for row in evidence))
            shared.write_json_atomic(work / 'provenance.json', metadata)
            shutil.copy2(source, work / 'source_evidence.tsv')
            destination.mkdir(exist_ok=True)
            for path in work.iterdir():
                if path.is_file():
                    os.replace(path, destination / path.name)
        record_annotation_fingerprint(destination, fingerprint)
        print(f"Optional {name} evidence: {len(per_gene)}/{len(genes)} counted genes; all genes retained.", flush=True)
    return 0


def consolidate_annotation(config_path: Path) -> Path | None:
    """One row per counted ID, source-prefixed fields and independent evidence."""
    cfg = shared.read_json(config_path)
    additional = cfg.get('additional_annotation', {})
    selected = [(name, additional[name]) for name in ('eggnog', *SPECIALIST_LABELS)
                if isinstance(additional.get(name), dict) and shared.as_bool(additional[name].get('enabled'), False)]
    if not selected:
        return None
    genes = shared.read_first_column(Path(selected[0][1]['gene_universe_file']), str(selected[0][1].get('gene_column', 'gene_id')))
    root = Path(cfg['output_dir']) / 'Intermediate files/Additional annotation'
    unified = {gene: {'gene_id': gene} for gene in genes}
    annotated = set()
    coverage = []
    provenance = []
    for name, options in selected:
        source_dir = root / ('eggNOG' if name == 'eggnog' else name)
        with (source_dir / f'{name}_gene_annotations.tsv').open(encoding='utf-8-sig', newline='') as handle:
            reader = csv.DictReader(handle, delimiter='\t')
            rows = list(reader)
        if [row['gene_id'] for row in rows] != genes:
            raise ValueError(f'{name} annotation gene universe/order differs from the authoritative counted table')
        mapped = set()
        for row in rows:
            gene = row['gene_id']
            unified[gene].update({key: value for key, value in row.items() if key != 'gene_id'})
            if row.get(f'{name}_status') in {'annotated', 'accepted_evidence'}:
                mapped.add(gene)
        annotated.update(mapped)
        coverage.append({'source': name, 'counted_genes': len(genes), 'annotated_genes': len(mapped),
                         'unannotated_genes': len(genes)-len(mapped), 'percent_annotated': 100*len(mapped)/len(genes)})
        provenance.append({'source': name, **shared.read_json(source_dir/'provenance.json')})
    # Existing annotation remains independent; conflicting products are never overwritten.
    current_path = str(additional.get('current_annotation_file', cfg.get('annotation_table_file', ''))).strip()
    if not current_path:
        candidate = Path(cfg['output_dir']) / 'Functional annotation/gene_annotations.tsv'
        current_path = str(candidate) if candidate.is_file() else ''
    if current_path:
        path = Path(current_path)
        with path.open(encoding='utf-8-sig', newline='') as handle:
            reader = csv.DictReader(handle, delimiter=shared.detect_delimiter(path))
            if not reader.fieldnames or 'gene_id' not in reader.fieldnames:
                raise ValueError('Current annotation must carry audited stable gene_id values')
            current_rows = list(reader)
        retained = defaultdict(lambda: defaultdict(set))
        unknown = set()
        for row in current_rows:
            gene = row.get('gene_id', '')
            if gene not in unified:
                unknown.add(gene)
                continue
            for key, value in row.items():
                if key != 'gene_id' and value and value.strip() not in {'-', 'NA', 'nan'}:
                    retained[gene][f'current_{key}'].add(value.strip())
        for gene, fields in retained.items():
            unified[gene].update({key: ';'.join(sorted(values)) for key, values in fields.items()})
        annotated.update(retained)
        coverage.append({'source': 'current', 'counted_genes': len(genes), 'annotated_genes': len(retained),
                         'unannotated_genes': len(genes)-len(retained), 'percent_annotated': 100*len(retained)/len(genes)})
        provenance.append({'source': 'current', 'path': str(path), 'sha256': shared.sha256_file(path),
                           'rejected_out_of_universe_ids': sorted(unknown)})
    rows = list(unified.values())
    columns = list(dict.fromkeys(key for row in rows for key in row))
    unknown_rows = [{'gene_id': gene, 'reason': 'No retained current annotation or accepted additional-source evidence'} for gene in genes if gene not in annotated]
    destination = root / 'unified_gene_annotations.tsv'
    with tempfile.TemporaryDirectory(prefix='unified_', dir=root) as temporary:
        work = Path(temporary)
        shared.write_tsv(work/destination.name, rows, columns)
        shared.write_tsv(work/'annotation_coverage.tsv', coverage, ['source','counted_genes','annotated_genes','unannotated_genes','percent_annotated'])
        shared.write_tsv(work/'unannotated_genes.tsv', unknown_rows, ['gene_id','reason'])
        shared.write_json_atomic(work/'annotation_sources.json', {'counted_genes': len(genes), 'sources': provenance,
                                'policy': 'source-prefixed fields; child evidence tables; no statistical rows added or changed'})
        for path in work.iterdir():
            os.replace(path, root/path.name)
    return destination


def prepare_expanded_go_mapping(config_path: Path, *, allow_missing_primary: bool = False) -> Path | None:
    """Optional input handoff to existing R engines, never rerun them here."""
    cfg = shared.read_json(config_path)
    options = cfg.get('additional_annotation', {})
    if not shared.as_bool(options.get('enrichment_go_enabled'), False):
        return None
    if not shared.as_bool(options.get('eggnog', {}).get('enabled'), False):
        raise ValueError('Expanded GO handoff requires an enabled, validated eggNOG source')
    root = Path(cfg['output_dir']) / 'Intermediate files/Additional annotation'
    with (root/'eggNOG/eggnog_term2gene.tsv').open() as handle:
        extra = [row for row in csv.DictReader(handle, delimiter='\t') if row['source']=='GO']
    original = options.get('enrichment_original_mapping_file') or cfg.get('mapping_file')
    original_mapping = Path(original) if original else None
    mapping = []
    if original_mapping is None and allow_missing_primary:
        print('Checking the explicitly selected local eggNOG GO mapping independently.', flush=True)
    elif original_mapping is None:
        raise ValueError('Expanded GO handoff requires a primary mapping')
    elif original_mapping.suffix.lower()=='.gmt':
        for line in original_mapping.read_text(encoding='utf-8-sig').splitlines():
            fields=line.split('\t')
            if len(fields)>=3:
                mapping.extend({'gene_id': gene, 'term_id': fields[0], 'term_name': fields[1], 'source':'GO'} for gene in fields[2:])
    else:
        with original_mapping.open(encoding='utf-8-sig', newline='') as handle:
            reader=csv.DictReader(handle,delimiter=shared.detect_delimiter(original_mapping))
            fields=reader.fieldnames or []
            if len(fields)<2:
                raise ValueError('Existing gene-to-term mapping needs at least two named columns')
            gene_col=cfg.get('mapping_gene_column') if cfg.get('mapping_gene_column') in fields else fields[0]
            term_col=cfg.get('mapping_term_column') if cfg.get('mapping_term_column') in fields else fields[1]
            mapping=[{'gene_id': row[gene_col], 'term_id': row[term_col],
                      'term_name': row.get(cfg.get('mapping_name_column','term_name'),row[term_col]), 'source':'GO'} for row in reader]
    merged={}
    for row in [*mapping,*extra]:
        if re.fullmatch(r'GO:\d{7}',row['term_id']):
            merged.setdefault((row['gene_id'],row['term_id']),row)
    result_path=Path(cfg['result_file'])
    with result_path.open(encoding='utf-8-sig',newline='') as handle:
        reader=csv.DictReader(handle,delimiter=shared.detect_delimiter(result_path));fields=reader.fieldnames or [];result=list(reader)
    gene_col=str(cfg.get('result_gene_column','gene_id'))
    if gene_col not in fields:
        raise ValueError('Expanded annotation handoff requires the explicit tested-result gene ID column')
    authoritative=set(shared.read_first_column(Path(options['eggnog']['gene_universe_file']),str(options['eggnog'].get('gene_column','gene_id'))))
    ranked=str(cfg.get('enrichment_method',cfg.get('method',''))).lower() in {'fgsea','ranked','gsea','clusterprofiler_gsea'}
    metric=str(cfg.get('rank_column','stat')) if ranked else next((name for name in
        (cfg.get('pvalue_column','pvalue'),'PValue','P.Value',cfg.get('padj_column','padj'),'FDR','p.adjust') if name in fields),'')
    if metric not in fields:
        raise ValueError('Expanded annotation handoff cannot audit eligible tested/ranked genes without their numeric result metric')
    def finite_metric(row: dict) -> bool:
        try:
            return math.isfinite(float(row[metric]))
        except (ValueError,TypeError):
            return False
    tested=list(dict.fromkeys(row[gene_col] for row in result if row[gene_col] in authoritative and finite_metric(row)))
    mapped_genes={key[0] for key in merged};tested_set=set(tested)
    mappable=[gene for gene in tested if gene in mapped_genes]
    if len(mappable)<2:
        if allow_missing_primary and original_mapping is None:
            return None
        raise ValueError('Expanded GO input has fewer than two tested-and-mappable genes; no enrichment was run')
    target=root/'expanded_go_term2gene.tsv'
    shared.write_tsv(target,[row for (gene,_),row in merged.items() if gene in tested_set],['gene_id','term_id','term_name','source'])
    universe=root/'expanded_go_tested_mappable_universe.tsv'
    shared.write_tsv(universe,[{'gene_id':gene} for gene in mappable],['gene_id'])
    shared.write_tsv(root/'expanded_go_tested_universe.tsv',[{'gene_id':gene} for gene in tested],['gene_id'])
    # R retains its native selected_flag and complete finite signed GSEA ranking.
    # This preparer never thresholds or rewrites the result/ranking table.
    shared.write_json_atomic(root/'expanded_go_input_provenance.json', {
        'tested_result_sha256':shared.sha256_file(result_path),'original_mapping':str(original_mapping) if original_mapping else None,
        'original_mapping_sha256':shared.sha256_file(original_mapping) if original_mapping else None, 'tested_genes':len(tested),
        'tested_and_mappable_genes':len(mappable), 'selection_and_ranking':'unchanged existing enrichment R implementation',
        'eligible_result_metric':metric, 'ranked_input':ranked,
        'mapping_policy':'GO only; exact gene/term deduplication; counted and tested IDs only'})
    cfg['additional_annotation'].setdefault('enrichment_original_universe_file', cfg.get('universe_file', ''))
    cfg.update(mapping_file=str(target),annotation_mapping_file=str(target),universe_file=str(universe),annotation_source='GO',
               mapping_gene_column='gene_id',mapping_term_column='term_id',mapping_name_column='term_name',mapping_source_column='source')
    if original_mapping:
        cfg['additional_annotation']['enrichment_original_mapping_file']=str(original_mapping)
    shared.write_json_atomic(config_path,cfg)
    return target


def read_named_table(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    """Reject malformed named tables before joining or publishing any output."""
    with path.open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle, delimiter=shared.detect_delimiter(path))
        fields = reader.fieldnames or []
        if not fields or len(fields) != len(set(fields)):
            raise ValueError(f'Missing/duplicate column names: {path}')
        rows = list(reader)
    if any(None in row or any(value is None for value in row.values()) for row in rows):
        raise ValueError(f'Malformed annotation/result row: {path}')
    return rows, fields


def annotation_fingerprint(options: dict, source: str) -> str:
    """Reuse requires the same configuration and exact input/resource bytes."""
    paths = {key: shared.sha256_file(Path(options[key])) for key in
             ('gene_universe_file', 'identifier_bridge_file', 'protein_file', 'result_file', 'input_file')
             if str(options.get(key, '')).strip() and Path(options[key]).is_file()}
    if source == 'eggnog' and options.get('mode') == 'local':
        for name in EGGNOG_DB_FILES:
            paths[name] = shared.sha256_file(Path(options['data_dir'])/name)
    if options.get('mode') == 'local':
        tool = options.get('tool_path') or shutil.which('rgi' if source == 'card' else 'emapper.py' if source == 'eggnog' else 'diamond')
        if source == 'eggnog' and not tool:
            candidates = [Path.home()/prefix/'envs/prok-rnaseq-eggnog/bin/emapper.py'
                          for prefix in ('.local/share/prok-rnaseq/miniforge3','miniforge3')]
            tool = next((path for path in candidates if path.is_file()), None)
        if tool and Path(tool).is_file():
            paths['tool_executable'] = shared.sha256_file(Path(tool))
        else:
            paths['tool_executable'] = 'unavailable; local reuse not certified'
    payload = {'schema': 1, 'source': source, 'options': options, 'input_sha256': paths}
    return shared.hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def annotation_reusable(directory: Path, fingerprint: str) -> bool:
    marker = directory/'reuse_manifest.json'
    if not marker.is_file():
        return False
    try:
        manifest = shared.read_json(marker)
        return (manifest.get('fingerprint') == fingerprint and isinstance(manifest.get('outputs'), dict) and bool(manifest['outputs'])
                and all((directory/name).is_file() and shared.sha256_file(directory/name) == checksum
                        for name, checksum in manifest['outputs'].items()
                        if Path(name).name == name)
                and all(Path(name).name == name for name in manifest['outputs']))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def record_annotation_fingerprint(directory: Path, fingerprint: str) -> None:
    shared.write_json_atomic(directory/'reuse_manifest.json', {'schema': 1, 'fingerprint': fingerprint,
        'outputs': {path.name: shared.sha256_file(path) for path in sorted(directory.iterdir())
                    if path.is_file() and path.name != 'reuse_manifest.json'}})


def join_de_annotations(config: dict, output: Path) -> list[Path]:
    """Add string-preserving annotation sidecars; never modify statistical tables."""
    options = config.get('additional_annotation', {})
    root = output/'Intermediate files/Additional annotation'
    paths = [Path(options['unified_annotation_file'])] if options.get('unified_annotation_file') else []
    if not paths and (root/'unified_gene_annotations.tsv').is_file():
        paths.append(root/'unified_gene_annotations.tsv')
    current = options.get('current_annotation_file', config.get('annotation_table_file', ''))
    if not current and (output/'Functional annotation/gene_annotations.tsv').is_file():
        current = str(output/'Functional annotation/gene_annotations.tsv')
    if current and Path(current) not in paths:
        paths.append(Path(current))
    if not paths:
        return []
    merged = defaultdict(lambda: defaultdict(set))
    provenance = []
    annotation_fields = []
    for path in paths:
        rows, fields = read_named_table(path)
        if 'gene_id' not in fields:
            raise ValueError('DE annotation join requires canonical gene_id; arbitrary IDs are not inferred')
        prefix = '' if path.name == 'unified_gene_annotations.tsv' or path == Path(str(options.get('unified_annotation_file',''))) else 'current_'
        annotation_fields.extend(prefix+key for key in fields if key != 'gene_id')
        duplicates = len(rows)-len({row['gene_id'] for row in rows})
        for row in rows:
            gene = row['gene_id'].strip()
            if not gene:
                continue
            for key, value in row.items():
                if key != 'gene_id' and value.strip() not in {'', '-', 'NA', 'nan'}:
                    merged[gene][prefix+key].add(value)
        source_metadata = path.parent/'annotation_sources.json'
        provenance.append({'path': str(path), 'sha256': shared.sha256_file(path),
                           'source_metadata': shared.read_json(source_metadata) if source_metadata.is_file() else 'not supplied',
                           'rows': len(rows), 'duplicate_id_rows_collapsed': duplicates,
                           'empty_id_rows': sum(not row['gene_id'].strip() for row in rows)})
    annotation_fields = list(dict.fromkeys(annotation_fields))
    targets = [output/name for name in ('differential_expression.tsv', 'differential_expression_all_contrasts.tsv', 'differential_expression_long.tsv')]
    contrasts = output/'contrasts'
    if contrasts.is_dir():
        targets.extend(sorted(contrasts.glob('*.tsv')))
    published = []
    audits = []
    destination = root/'DE annotated tables'
    destination.mkdir(parents=True, exist_ok=True)
    for source in targets:
        if not source.is_file():
            continue
        rows, fields = read_named_table(source)
        if 'gene_id' not in fields:
            raise ValueError(f'DE table lacks canonical gene_id: {source}')
        columns = list(fields)
        field_map = {}
        for key in annotation_fields:
            name = 'annotation_'+key
            while name in columns:
                name = 'annotation_'+name
            columns.append(name)
            field_map[key] = name
        annotated_rows = []
        matched = set()
        for row in rows:
            gene = row['gene_id']
            retained = merged.get(gene, {})
            annotated_rows.append({**row, **{field_map[key]: ';'.join(sorted(retained.get(key, set()))) for key in annotation_fields}})
            if any(values for key, values in retained.items()
                   if not re.search(r'_(?:status|reason|database|annotation_method|source|date)$', key)):
                matched.add(gene)
        name = source.name if source.parent == output else 'contrast_'+source.name
        path = destination/name
        signature = {'source_sha256': shared.sha256_file(source), 'annotation_sources': provenance,
                     'field_map': field_map, 'policy': 'exact canonical IDs; duplicate evidence collapsed; every original row/order/string retained'}
        signature_path = path.with_suffix('.provenance.json')
        previous = shared.read_json(signature_path) if signature_path.is_file() else {}
        reusable = (path.is_file() and previous.get('inputs') == signature
                    and previous.get('output_sha256') == shared.sha256_file(path))
        if not reusable:
            temporary = path.with_suffix('.tsv.tmp')
            shared.write_tsv(temporary, annotated_rows, columns)
            os.replace(temporary, path)
            shared.write_json_atomic(signature_path, {'inputs': signature, 'output_sha256': shared.sha256_file(path)})
        genes = {row['gene_id'] for row in rows if row['gene_id']}
        audits.append({'table': name, 'rows': len(rows), 'unique_result_ids': len(genes), 'annotated_ids': len(matched),
                       'unannotated_ids': len(genes-matched), 'missing_id_rows': sum(not row['gene_id'] for row in rows),
                       'duplicate_result_id_rows': len(rows)-len({row['gene_id'] for row in rows}),
                       'annotation_ids_absent_from_result': len(set(merged)-genes), 'reused': reusable})
        published.append(path)
        print(f'DE annotation join: {name}; {len(rows)} rows unchanged; {len(matched)}/{len(genes)} IDs annotated; reused={reusable}', flush=True)
    shared.write_tsv(destination/'coverage.tsv', audits, ['table','rows','unique_result_ids','annotated_ids','unannotated_ids',
                     'missing_id_rows','duplicate_result_id_rows','annotation_ids_absent_from_result','reused'])
    return published


def _ko_output_is_safe(output: Path, path: Path) -> bool:
    """Keep route state and summaries inside the declared output without links."""
    try:
        if not path.resolve().is_relative_to(output.resolve()):
            return False
        current = output
        if current.is_symlink():
            return False
        for part in path.relative_to(output).parts:
            current = current / part
            if current.is_symlink():
                return False
        return True
    except (ValueError, OSError):
        return False


def _record_disabled_ko_enrichment(cfg: dict, output: Path) -> list[dict]:
    """Mark only previously materialized local routes as excluded from this run."""
    options = cfg.get('additional_annotation', {})
    if options.get('enrichment_ko_enabled') is not False:
        return []
    root = output / 'Intermediate files/Additional annotation'
    statuses = []
    reason = 'Disabled in the current configuration; retained files are historical and are not selected for this package.'
    scope_roots = [root]
    comparisons = output / 'Intermediate files/Comparisons'
    if comparisons.is_dir() and not comparisons.is_symlink():
        output_resolved = output.resolve()
        for comparison_dir in comparisons.iterdir():
            if comparison_dir.is_symlink() or not comparison_dir.is_dir():
                continue
            nested_root = comparison_dir / 'Intermediate files/Additional annotation'
            if (nested_root.is_dir() and nested_root.resolve().is_relative_to(output_resolved)
                    and not any(part.is_symlink() for part in (comparison_dir, comparison_dir / 'Intermediate files', nested_root))):
                scope_roots.append(nested_root)
    for scope_root in scope_roots:
        for kind in ('KO', 'Pathway'):
            scope = scope_root / f'{kind} enrichment'
            status_path = scope / 'status.json'
            if not _ko_output_is_safe(output, status_path):
                continue
            if not status_path.is_file() and not (scope / 'enrichment_results.tsv').is_file():
                continue
            status = {'scope': kind, 'status': 'disabled', 'reason': reason,
                      'directory': scope.relative_to(output).as_posix(),
                      'artifact_schema': 1, 'tables_produced': False, 'current_artifacts': []}
            shared.write_json_atomic(status_path, status)
            statuses.append(status)
    if statuses and _ko_output_is_safe(output, root / 'ko_pathway_enrichment_status.tsv'):
        shared.write_tsv(root / 'ko_pathway_enrichment_status.tsv', statuses,
                         ['scope', 'status', 'reason', 'directory'])
    return statuses


def _run_optional_ko_enrichment(config_path: Path) -> list[dict]:
    """Offline KO/reference-pathway supplements through the existing R engine."""
    cfg = shared.read_json(config_path)
    options = cfg.get('additional_annotation', {})
    if not shared.as_bool(options.get('enrichment_ko_enabled'), False):
        return _record_disabled_ko_enrichment(cfg, Path(cfg['output_dir']))
    seed_value = options.get('enrichment_seed', 47)
    if not re.fullmatch(r'\d{1,10}', str(seed_value)) or int(seed_value) > 2147483647:
        raise ValueError('Optional enrichment_seed must be an integer from 0 to 2147483647')
    seed = int(seed_value)
    output = Path(cfg['output_dir'])
    root = output / 'Intermediate files/Additional annotation'
    if not _ko_output_is_safe(output, root / 'ko_pathway_enrichment_status.tsv'):
        raise ValueError('Optional enrichment status must stay inside the result folder without symlinks')
    root.mkdir(parents=True, exist_ok=True)
    result_path = Path(cfg['result_file'])
    result, fields = read_named_table(result_path)
    gene_column = str(cfg.get('result_gene_column', 'gene_id'))
    method_value = cfg.get('enrichment_method', cfg.get('method', 'ora'))
    method = str(method_value[0] if isinstance(method_value, list) and method_value else method_value).lower()
    ranked = method in {'fgsea', 'ranked', 'gsea', 'clusterprofiler_gsea'}
    metric = str(cfg.get('rank_column', 'stat')) if ranked else next((name for name in
        (cfg.get('padj_column', 'padj'), 'FDR', 'adj.P.Val', 'p.adjust') if name in fields), '')
    tested_metric = metric if ranked else next((name for name in
        (cfg.get('pvalue_column','pvalue'),'PValue','P.Value',metric) if name in fields), '')
    if gene_column not in fields or metric not in fields:
        raise ValueError('KO enrichment requires canonical result IDs and a numeric tested/ranked metric')
    tested = []
    for row in result:
        try:
            eligible = bool(row[gene_column].strip()) and math.isfinite(float(row[tested_metric]))
        except (ValueError, TypeError):
            eligible = False
        if eligible:
            tested.append(row[gene_column])
    tested = list(dict.fromkeys(tested))
    universe_path = options.get('enrichment_original_universe_file', cfg.get('universe_file', ''))
    if universe_path:
        declared = set(shared.read_first_column(Path(universe_path)))
        tested = [gene for gene in tested if gene in declared]
    mapping = {'KO': {}, 'Pathway': {}}
    sources = []
    annotation = Path(str(options.get('unified_annotation_file', root/'unified_gene_annotations.tsv')))
    annotation_inputs = [(result_path, [{**row,'gene_id':row[gene_column]} for row in result])]
    if annotation.is_file():
        rows, _ = read_named_table(annotation)
        annotation_inputs.append((annotation,rows))
    for annotation_path, rows in annotation_inputs:
        for row in rows:
            gene = row.get('gene_id', '')
            for column, value in row.items():
                kind = 'KO' if re.search(r'(?:^|_)(?:ko|ko_id|kegg_ko)$', column, re.I) else (
                    'Pathway' if re.search(r'(?:^|_)(?:pathway|pathways|kegg_pathway)$', column, re.I) else '')
                if not kind:
                    continue
                for term in re.split(r'[;,\s]+', value):
                    term = term.removeprefix('ko:').removeprefix('path:')
                    if re.fullmatch(r'K\d{5}' if kind == 'KO' else r'(?:ko|map)\d{5}', term):
                        if kind == 'Pathway':
                            term = 'map'+term[-5:]
                        mapping[kind][(gene, term)] = term
        metadata_path = annotation_path.parent/'annotation_sources.json'
        sources.append({'path': str(annotation_path), 'sha256': shared.sha256_file(annotation_path),
                        'metadata': shared.read_json(metadata_path) if metadata_path.is_file() else 'not supplied'})
    if options.get('gene_ko_file'):
        path = Path(options['gene_ko_file'])
        rows, columns = read_named_table(path)
        if not {'gene_id', 'ko_id'}.issubset(columns):
            raise ValueError('Local gene/KO table requires gene_id and ko_id columns')
        for row in rows:
            for term in filter(None,re.split(r'[;,\s]+',row['ko_id'])):
                term = term.removeprefix('ko:')
                if not re.fullmatch(r'K\d{5}', term):
                    raise ValueError(f'Invalid local KO identifier: {term!r}')
                mapping['KO'][(row['gene_id'], term)] = term
        sources.append({'path': str(path), 'sha256': shared.sha256_file(path)})
    elif cfg.get('kegg_map_gene_mapping'):
        path = Path(cfg['kegg_map_gene_mapping'])
        rows, columns = read_named_table(path)
        if {'gene_id','ko_id'}.issubset(columns):
            for row in rows:
                for term in re.split(r'[;,\s]+', row['ko_id']):
                    term = term.removeprefix('ko:')
                    if re.fullmatch(r'K\d{5}', term):
                        mapping['KO'][(row['gene_id'],term)] = term
            sources.append({'path':str(path),'sha256':shared.sha256_file(path)})
    if options.get('ko_pathway_mapping_file'):
        path = Path(options['ko_pathway_mapping_file'])
        rows, columns = read_named_table(path)
        if not {'ko_id', 'pathway_id'}.issubset(columns):
            raise ValueError('Local KO/pathway mapping requires ko_id and pathway_id columns')
        genes_by_ko = defaultdict(set)
        for gene, ko in mapping['KO']:
            genes_by_ko[ko].add(gene)
        for row in rows:
            ko = row['ko_id'].removeprefix('ko:')
            term = row['pathway_id'].removeprefix('path:')
            if not re.fullmatch(r'K\d{5}', ko) or not re.fullmatch(r'(?:ko|map)\d{5}', term):
                raise ValueError('Invalid KO/reference-pathway identifier in local mapping')
            for gene in genes_by_ko[ko]:
                term = 'map'+term[-5:]
                mapping['Pathway'][(gene, term)] = row.get('pathway_name') or term
        sources.append({'path': str(path), 'sha256': shared.sha256_file(path),
                        'version': options.get('ko_pathway_mapping_version', 'not supplied')})
    statuses = []
    lfc_column = next((name for name in (cfg.get('lfc_column', 'log2FoldChange'), 'logFC', 'log2fc') if name in fields), '')
    def selected_row(row: dict) -> bool:
        try:
            padj, lfc = float(row[metric]), float(row[lfc_column])
        except (ValueError, KeyError, TypeError):
            return False
        direction = str(cfg.get('direction', 'all')).lower()
        return (math.isfinite(padj) and math.isfinite(lfc) and padj <= float(cfg.get('padj_cutoff', .05))
                and abs(lfc) >= float(cfg.get('lfc_cutoff', 1))
                and (direction == 'all' or (direction == 'up' and lfc > 0) or (direction == 'down' and lfc < 0)))
    for kind, links in mapping.items():
        scope = root / f'{kind} enrichment'
        if not _ko_output_is_safe(output, scope / 'status.json'):
            continue
        scope.mkdir(exist_ok=True)
        tested_set = set(tested)
        eligible_links = {key: name for key, name in links.items() if key[0] in tested_set}
        mapped_set = {key[0] for key in eligible_links}
        mappable = [gene for gene in tested if gene in mapped_set]
        status = {'scope': kind, 'status': 'unavailable', 'tested_genes': len(tested),
                  'mapped_genes': len(mappable), 'mapped_terms': len(set(key[1] for key in eligible_links)),
                  'method': method, 'source': 'local KO/reference mapping; not organism-specific KEGG IDs',
                  'seed': seed, 'artifact_schema': 1, 'tables_produced': False, 'current_artifacts': [],
                  'tested_metric': tested_metric,
                  'sources': sources, 'result_sha256': shared.sha256_file(result_path),
                  'parameters': {key:cfg.get(key) for key in ('padj_cutoff','lfc_cutoff','direction','min_gene_set_size',
                      'max_gene_set_size','p_adjust_method','rank_column','term_padj_cutoff','advanced_package_options')}}
        shared.write_json_atomic(scope/'status.json', status)
        set_sizes = defaultdict(set)
        for gene, term in eligible_links:
            set_sizes[term].add(gene)
        if not eligible_links:
            status['reason'] = 'No local annotations for this scope; no online lookup attempted'
        elif len(mappable) < 2:
            status['reason'] = 'Fewer than two tested-and-mappable genes'
        elif method in {'topgo', 'go-topology'}:
            status['reason'] = 'GO topology method is not applicable to KO/pathways; choose existing ORA or ranked method'
        elif not any(int(cfg.get('min_gene_set_size',1)) <= len(genes) <= int(cfg.get('max_gene_set_size',10000)) for genes in set_sizes.values()):
            status.update(status='empty', reason='No mapped gene sets meet the unchanged size limits')
        elif not ranked and not any(selected_row(row) for row in result if row[gene_column] in mappable):
            status.update(status='empty', reason='No mapped genes meet the unchanged DE selection thresholds')
        elif not shutil.which('Rscript'):
            status['reason'] = 'Existing downstream R runtime unavailable'
        else:
            try:
                with tempfile.TemporaryDirectory(prefix='enrichment_', dir=scope) as temporary:
                    work = Path(temporary)
                    term_file = work/'term2gene.tsv'
                    shared.write_tsv(term_file, [{'gene_id': gene, 'term_id': term, 'term_name': name, 'source': kind}
                        for (gene, term), name in sorted(eligible_links.items())], ['gene_id','term_id','term_name','source'])
                    universe = work/'tested_mappable_genes.tsv'
                    shared.write_tsv(universe, [{'gene_id': gene} for gene in mappable], ['gene_id'])
                    child = dict(cfg, output_dir=str(work), mapping_file=str(term_file), universe_file=str(universe),
                                 annotation_source=kind, mapping_gene_column='gene_id', mapping_term_column='term_id',
                                 mapping_name_column='term_name', mapping_source_column='source', kegg_organism='',
                                 online_annotation_enabled=False)
                    child['additional_annotation'] = dict(options, enrichment_seed=seed)
                    child_path = work/'configuration.json'
                    shared.write_json_atomic(child_path, child)
                    r_dir = Path(__file__).resolve().parents[1]/'R'
                    expression = f'set.seed({seed}L); source({json.dumps(str(r_dir/"enrichment_analysis.R"))})'
                    command = [shutil.which('Rscript'), '-e', expression, str(child_path)]
                    status['command'] = command
                    print(f'Optional {kind} enrichment: existing R engine, local mapping only.', flush=True)
                    completed = subprocess.run(command, capture_output=True, text=True, timeout=1800,
                                               env=dict(os.environ, BACTERIAL_RNA_DOWNSTREAM_R_DIR=str(r_dir)))
                    (scope/'engine.log').write_text(completed.stdout+completed.stderr, encoding='utf-8')
                    if completed.returncode:
                        raise ValueError(f'R enrichment exit {completed.returncode}; see {scope / "engine.log"}')
                    enriched, _ = read_named_table(work/'enrichment_results.tsv')
                    status.update(status='complete' if enriched else 'empty', reported_terms=len(enriched))
                    # Retain stable provenance paths after publishing, not vanished temporary paths.
                    child.update(output_dir=str(scope), mapping_file=str(scope/term_file.name), universe_file=str(scope/universe.name))
                    shared.write_json_atomic(child_path, child)
                    current_artifacts = []
                    for path in sorted(work.rglob('*')):
                        if not path.is_file():
                            continue
                        relative = path.relative_to(work)
                        target = scope / relative
                        if (path.is_symlink() or not path.resolve().is_relative_to(work.resolve())
                                or any(item.is_symlink() for item in (target, *target.parents) if item.is_relative_to(scope))):
                            raise ValueError('Optional enrichment artifact must stay inside its scope')
                        current_artifacts.append({'path': relative.as_posix(), 'sha256': shared.sha256_file(path),
                                                  'size_bytes': path.stat().st_size})
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(path, target)
                    status.update(artifact_schema=1, tables_produced=True, current_artifacts=current_artifacts)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                status.update(status='failed', reason=str(exc), tables_produced=False, current_artifacts=[])
        shared.write_json_atomic(scope/'status.json', status)
        statuses.append(status)
        print(f'Optional {kind} enrichment: {status["status"]}; {status.get("reason", "native result retained")}', flush=True)
    shared.write_tsv(root/'ko_pathway_enrichment_status.tsv', statuses,
                     ['scope','status','tested_genes','mapped_genes','mapped_terms','reported_terms','method','reason'])
    return statuses


def run_optional_ko_enrichment(config_path: Path) -> list[dict]:
    cfg = shared.read_json(config_path)
    if not shared.as_bool(cfg.get('additional_annotation', {}).get('enrichment_ko_enabled'), False):
        return _record_disabled_ko_enrichment(cfg, Path(cfg['output_dir']))
    try:
        return _run_optional_ko_enrichment(config_path)
    except (OSError, ValueError) as exc:
        output = Path(cfg['output_dir'])
        root = output/'Intermediate files/Additional annotation'
        if not _ko_output_is_safe(output, root / 'ko_pathway_enrichment_status.tsv'):
            return []
        root.mkdir(parents=True, exist_ok=True)
        statuses = []
        for kind in ('KO','Pathway'):
            scope = root/f'{kind} enrichment'
            if not _ko_output_is_safe(output, scope / 'status.json'):
                continue
            scope.mkdir(exist_ok=True)
            status = {'scope':kind,'status':'failed','reason':str(exc),
                      'artifact_schema':1,'tables_produced':False,'current_artifacts':[]}
            shared.write_json_atomic(scope/'status.json',status)
            statuses.append(status)
        shared.write_tsv(root/'ko_pathway_enrichment_status.tsv',statuses,['scope','status','reason'])
        print(f'WARNING: Optional local KO/pathway enrichment input unavailable/invalid: {exc}; core analysis unchanged.',flush=True)
        return statuses


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument('--annotations-only', action='store_true', help='DE preparation without running enrichment')
    parser.add_argument('--allow-go-without-primary', action='store_true')
    arguments = parser.parse_args()
    try:
        run_eggnog(arguments.config)
        run_specialists(arguments.config)
        consolidate_annotation(arguments.config)
        if not arguments.annotations_only:
            prepare_expanded_go_mapping(arguments.config, allow_missing_primary=arguments.allow_go_without_primary)
            run_optional_ko_enrichment(arguments.config)
        raise SystemExit(0)
    except (ValueError, OSError, KeyError, TypeError, csv.Error, subprocess.SubprocessError) as exc:
        parser.exit(2, f"ERROR: Optional additional annotation: {exc}\n")
