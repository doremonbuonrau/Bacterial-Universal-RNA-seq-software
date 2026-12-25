"""Run explicitly requested NSEA / MeSH companions without replacing primary results."""
from __future__ import annotations

import base64
import csv
import os
import html
import json
import subprocess
import sys
import signal
import io
import hashlib
import sqlite3
import tempfile
import zipfile
import gzip
import itertools
import math
import re
import shutil
import urllib.parse
from pathlib import Path
from collections import OrderedDict
from threading import RLock
from types import MappingProxyType
from comparison_execution import parallel_map, run_command, worker_count, read_comparison_manifest


ROUTES = (("nsea", "NSEA", "nsea"), ("mesh", "MeSH ORA", "ora"), ("mesh", "MeSH GSEA", "fgsea"))

class CoverageUnavailable(ValueError):
    pass


def _safe_result_path(root, relative):
    """Resolve a result-relative path without allowing symlink or traversal writes."""
    root = Path(root).resolve()
    relative = Path(str(relative or "."))
    if relative.is_absolute():
        raise ValueError("Comparison output directory must be relative to the result folder.")
    candidate = root / relative
    if not candidate.resolve().is_relative_to(root):
        raise ValueError("Comparison output directory escapes the result folder.")
    current = root
    for part in relative.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            raise ValueError("Comparison output directory must not traverse a symlink.")
    return candidate


def strict_fasta(text):
    sequences = {}; name = None
    for line in text.splitlines():
        line = line.strip()
        if not line: continue
        if line.startswith('>'):
            fields = line[1:].split()
            if not fields or fields[0] in sequences:
                raise ValueError('Blank or duplicate FASTA identifier in orthology input.')
            name = fields[0];sequences[name] = []
        elif name is None:
            raise ValueError('FASTA sequence occurs before its header.')
        else:
            sequences[name].append(line.upper())
    sequences={name:''.join(parts) for name,parts in sequences.items()}
    if not sequences or any(not sequence for sequence in sequences.values()):
        raise ValueError('Empty orthology FASTA input.')
    return sequences


def translate_cds(sequence):
    codons = dict(zip(map(''.join, itertools.product('TCAG', repeat=3)),
                      'FFLLSSSSYY**CC*WLLLLPPPPHHQQRRRRIIIMTTTTNNKKSSRRVVVVAAAADDEEGGGG'))
    if len(sequence) % 3 or sequence[:3] not in {'ATG','GTG','TTG','CTG','ATT','ATC','ATA'}:
        raise ValueError('Incomplete coding sequence or unsupported start codon.')
    amino = ''.join(codons.get(sequence[i:i+3], 'X') for i in range(0,len(sequence),3))
    if not amino.endswith('*') or '*' in amino[:-1] or 'X' in amino:
        raise ValueError('Missing stop, internal stop or ambiguous coding sequence.')
    amino = 'M'+amino[1:-1]
    if len(amino) < 30:
        raise ValueError('Coding sequence is shorter than the 30 amino-acid validation limit.')
    return amino


def reference_proteome(annotation, contigs):
    groups = {}
    for line in annotation.splitlines():
        if not line or line.startswith('#'): continue
        fields = line.split('\t')
        if len(fields) != 9 or fields[2].upper() != 'CDS': continue
        attrs = {}
        if '=' in fields[8]:
            attrs = {key:urllib.parse.unquote(value) for item in fields[8].split(';') if '=' in item for key,value in [item.split('=',1)]}
        else:
            attrs = dict(re.findall(r'([^;\s]+)\s+"([^"]*)"',fields[8]))
        token = attrs.get('protein_id') or attrs.get('ID')
        parent = attrs.get('Parent') or attrs.get('gene_id') or token
        if not token: continue
        key = (token,parent,fields[0],fields[6])
        groups.setdefault(key,[]).append((fields,attrs))
    proteins={};tokens={};excluded=[]
    for key,features in sorted(groups.items()):
        try:
            protein,parent,contig,strand = key
            if strand not in {'+','-'} or contig not in contigs:
                raise ValueError('Reference contig or coding strand does not match.')
            ordered=sorted(features,key=lambda item:int(item[0][3]),reverse=strand=='-')
            sequence='';aliases={protein,parent}
            for fields,attrs in ordered:
                if attrs.get('transl_table','11') != '11':
                    raise ValueError('Only bacterial translation table 11 is qualified for automatic CDS translation.')
                if any(name in attrs for name in ('pseudo','pseudogene','transl_except','exception')) or attrs.get('partial','false').lower()=='true' or attrs.get('gene_biotype','protein_coding') not in {'protein_coding','mRNA'}:
                    raise ValueError('Partial, pseudogene or exceptional coding sequence excluded.')
                start,end,phase=int(fields[3]),int(fields[4]),int(fields[7])
                if not 1<=start<=end<=len(contigs[contig]) or phase!=(3-len(sequence)%3)%3:
                    raise ValueError('Invalid CDS coordinates or phase.')
                part=contigs[contig][start-1:end]
                if strand=='-':part=part.translate(str.maketrans('ACGT','TGCA'))[::-1]
                sequence+=part
                for name in ('ID','Parent','gene_id','locus_tag','old_locus_tag','protein_id','transcript_id'):
                    aliases.update(value for value in attrs.get(name,'').split(',') if value)
            translated=translate_cds(sequence)
            query=f'Q{len(proteins)+1:06d}';proteins[query]=translated;tokens[query]=aliases
        except (ValueError,KeyError) as exc:
            excluded.append(dict(protein_id=key[0],reason=str(exc)))
    if not proteins:
        raise CoverageUnavailable('No complete, translatable reference CDS proteins are available for orthology comparison.')
    return proteins,tokens,excluded


def orthology_best_hits(path, queries, subjects):
    hits={}
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            row=line.rstrip('\n').split('\t')
            if len(row)!=7 or row[0] not in queries or row[1] not in subjects:
                raise ValueError('Malformed DIAMOND orthology alignment output.')
            identity,evalue,score,qcov,scov=map(float,row[2:])
            if not all(math.isfinite(value) for value in (identity,evalue,score,qcov,scov)) or not (0<=identity<=100 and 0<=qcov<=100 and 0<=scov<=100 and evalue>=0 and score>0):
                raise ValueError('Invalid DIAMOND orthology alignment values.')
            hits.setdefault(row[0],[]).append((score,row[1],identity,evalue,qcov,scov))
    best={};rejected={}
    for query,rows in hits.items():
        rows=sorted(rows,key=lambda row:(-row[0],row[1]));top=rows[0]
        if len(rows)>1 and rows[1][0]>=top[0]*.95:
            rejected[query]='Ambiguous best hit (runner-up within 5% of best bit score).';continue
        score,subject,identity,evalue,qcov,scov=top
        if identity<40 or evalue>1e-5 or min(qcov,scov)<70:
            rejected[query]='Best hit fails identity, E-value or bidirectional coverage limits.';continue
        best[query]=dict(subject=subject,identity=identity,evalue=evalue,bitscore=score,query_coverage=qcov,subject_coverage=scov)
    for query in set(queries)-set(hits):rejected[query]='No significant sequence match.'
    return best,rejected


def prepare_reference_context(config, comparisons, config_path, root, contents):
    from finalize_results import read_table
    queries,tokens,excluded=reference_proteome(contents['annotation.txt'].decode('utf-8-sig'),strict_fasta(contents['genome.fasta'].decode('utf-8-sig')))
    ids=[]
    for comparison in comparisons:
        frame=read_table(root/comparison['input'],dtype={config.get('result_gene_column') or 'gene_id':'string'})
        ids.extend(frame[config.get('result_gene_column') or 'gene_id'].dropna().astype(str))
    ids=list(dict.fromkeys(ids));reference,_,_=reference_identifiers(config,config_path,ids)
    return queries,tokens,excluded,ids,reference


def prepare_orthology(config, comparisons, config_path, root, execute=run_command, directory=None, reference_context=None):
    from finalize_results import read_table
    import online_annotation as annotation
    data=dict(config.get('companion_downloads',{}).get('nsea',{}))
    if data.get('status')!='ready': return data
    donor=str(config.get('nsea_orthology_taxid',''))
    source=str(config.get('annotation_organism',''))
    if not donor.isdigit() or donor!=str(data.get('taxid','')) or (donor==source and config.get('donor_screening_mode','exact')=='exact'):
        raise ValueError('Orthology requires the explicitly selected related organism and a different input taxon.')
    bundle=config.get('nsea_orthology_reference',{})
    if bundle.get('status')!='ready':raise CoverageUnavailable(bundle.get('message','Reference coding annotation and genomic FASTA are required.'))
    directory=directory or root/'Intermediate files/Optional enrichment/NSEA orthology';directory.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(bundle['zip_base64'],validate=True))) as archive:
        if set(archive.namelist())!={'annotation.txt','genome.fasta'} or len(archive.namelist())!=2 or any(item.file_size>256*1024**2 for item in archive.infolist()):
            raise ValueError('Invalid orthology reference bundle.')
        contents={name:archive.read(name) for name in archive.namelist()}
    for name,value in contents.items():
        if hashlib.sha256(value).hexdigest()!=bundle['sha256'][name].lower():raise ValueError('Reference bundle checksum mismatch.')
        (directory/name).write_bytes(value)
    if reference_context is None:
        reference_context = prepare_reference_context(config, comparisons, config_path, root, contents)
    if callable(reference_context):
        reference_context = reference_context(contents)
    queries, tokens, excluded, ids, reference = reference_context
    compressed=base64.b64decode(data['protein_fasta_gz_base64'],validate=True)
    if hashlib.sha256(compressed).hexdigest()!=data['protein_fasta_gz_sha256'].lower():raise ValueError('Donor protein FASTA checksum mismatch.')
    # Bound expansion before parsing provider data.
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:raw=stream.read(256*1024**2+1)
    if len(raw)>256*1024**2:raise ValueError('Donor protein FASTA exceeds the validated size limit.')
    targets=strict_fasta(raw.decode('utf-8-sig'))
    if any(not name.startswith(donor+'.') or any(letter not in 'ACDEFGHIKLMNPQRSTVWYBXZJUO*' for letter in sequence) for name,sequence in targets.items()):
        raise ValueError('Donor sequences do not match the selected STRING taxon or protein alphabet.')
    annotation._write_fasta(directory/'query_proteome.fasta',queries)
    annotation._write_fasta(directory/'donor_proteome.fasta',targets)
    query_genes={};alias_owners={}
    for gene,aliases in reference.items():
        for alias in aliases:alias_owners.setdefault(alias,set()).add(gene)
    for query,aliases in tokens.items():
        owners=set().union(*(alias_owners.get(alias,set()) for alias in aliases))
        if len(owners)==1:query_genes[query]=next(iter(owners))
    gene_queries={}
    for query,gene in query_genes.items():gene_queries.setdefault(gene,set()).add(query)
    query_genes={query:gene for query,gene in query_genes.items() if len(gene_queries[gene])==1}
    diamond=shutil.which('diamond')
    if not diamond:raise CoverageUnavailable('DIAMOND is unavailable; orthology NSEA was skipped.')
    commands=[]
    with (directory/'Sequence comparison.log').open('w',encoding='utf-8') as log:
        for stem in ('query','donor'):
            args=[diamond,'makedb','--in',str(directory/(stem+'_proteome.fasta')),'--db',str(directory/stem)]
            commands.append(args)
            if execute(args,stdout=log,stderr=subprocess.STDOUT).returncode:raise RuntimeError('DIAMOND orthology database preparation failed.')
        for name,query,subject in [('forward','query','donor'),('reverse','donor','query')]:
            args=[diamond,'blastp','--query',str(directory/(query+'_proteome.fasta')),'--db',str(directory/subject),'--out',str(directory/(name+'.tsv')),'--outfmt','6','qseqid','sseqid','pident','evalue','bitscore','qcovhsp','scovhsp','--evalue','1e-3','--max-target-seqs','0','--max-hsps','1','--very-sensitive','--threads',str(max(1,min(int(config.get('threads') or 1),8)))]
            commands.append(args)
            if execute(args,stdout=log,stderr=subprocess.STDOUT).returncode:raise RuntimeError('DIAMOND reciprocal sequence comparison failed.')
    forward,forward_rejected=orthology_best_hits(directory/'forward.tsv',queries,targets)
    reverse,reverse_rejected=orthology_best_hits(directory/'reverse.tsv',targets,queries)
    pairs=[]
    for query,hit in forward.items():
        donor_id=hit['subject']
        if query in query_genes and reverse.get(donor_id,{}).get('subject')==query:
            pairs.append(dict(gene_id=query_genes[query],query_protein=query,reference_ids=';'.join(sorted(tokens[query])),donor_protein=donor_id,**{key:value for key,value in hit.items() if key!='subject'},reverse_identity=reverse[donor_id]['identity'],reverse_query_coverage=reverse[donor_id]['query_coverage'],reverse_subject_coverage=reverse[donor_id]['subject_coverage']))
    provenance=dict(schema=1,status='mapped' if pairs else 'unavailable',network_basis='inferred reciprocal-best-hit orthology',input_taxid=source,donor_taxid=donor,reference_sources=bundle.get('sources',{}),reference_sha256=bundle['sha256'],donor_fasta_sha256=hashlib.sha256(raw).hexdigest(),donor_download_sha256=hashlib.sha256(compressed).hexdigest(),donor_fasta_url=data.get('protein_fasta_url',''),query_proteins=len(queries),donor_proteins=len(targets),tested_genes=len(ids),mapped_genes=len(pairs),excluded_CDS=len(excluded),forward_rejected=len(forward_rejected),reverse_rejected=len(reverse_rejected),criteria=dict(minimum_identity_percent=40,minimum_coverage_each_direction_percent=70,maximum_evalue=1e-5,runner_up_score_exclusion_fraction=.95,translation_table=11,minimum_reference_protein_length=30),commands=commands,caveat='Reciprocal best hits are inferred orthology candidates, not proof of conserved interactions. All complete translatable reference CDS and all donor proteins compete; DE significance is not used for mapping.')
    annotation.write_tsv(directory/'Orthology pairs.tsv',pairs,list(pairs[0]) if pairs else ['gene_id','query_protein','donor_protein'])
    annotation.write_tsv(directory/'Excluded reference CDS.tsv',excluded,['protein_id','reason'])
    annotation.write_tsv(directory/'Rejected sequence mappings.tsv',[dict(direction=direction,protein_id=protein,reason=reason) for direction,rows in [('forward',forward_rejected),('reverse',reverse_rejected)] for protein,reason in sorted(rows.items())],['direction','protein_id','reason'])
    provenance['weight_policy']='Donor STRING weights are retained as analysis weights; they are not calibrated probabilities for interactions in the input organism.'
    provenance['mapped_tested_genes']=len(set(ids).intersection(row['gene_id'] for row in pairs))
    provenance['mapped_gene_fraction']=provenance['mapped_tested_genes']/len(ids) if ids else 0
    (directory/'Orthology provenance.json').write_text(json.dumps(provenance,indent=2),encoding='utf-8')
    if not pairs:raise CoverageUnavailable('No unique reciprocal protein matches pass orthology validation; inspect NSEA orthology audits.')
    output=io.StringIO();writer=csv.writer(output,delimiter='\t',lineterminator='\n');writer.writerow(['alias','string_id']);writer.writerows((row['gene_id'],row['donor_protein']) for row in pairs)
    data.update(aliases_tsv=output.getvalue(),orthology_provenance=provenance,provenance=data['provenance']+f'; INFERRED orthology transfer from taxon {donor} to {source}; {len(pairs)} validated reciprocal matches')
    data.pop('protein_fasta_gz_base64',None)
    return data


def reference_identifiers(config, config_path, ids):
    import online_annotation as annotation
    tables = []
    for key in ('annotation_file', 'gene_annotation_file', 'gene_metadata_file', 'coordinate_file'):
        if config.get(key) and Path(config[key]).is_file():
            tables.append(Path(config[key]))
    staged = config.get('staged_annotation_reference')
    if staged:
        expected = Path(config_path).resolve().parent / 'inputs' / 'annotation-reference'
        if Path(staged).resolve(strict=True) != expected:
            raise ValueError('The staged reference annotation must belong to this job.')
        found, _, _ = annotation.discover_identifier_context('enrichment', config, Path(config_path), authorized_roots=[expected])
        tables.extend(found)
    return annotation.build_identifier_bridge(ids, dict.fromkeys(tables), exact=True)


def unique_translation(ids, reference, aliases, source, target):
    catalog = {}
    for row in aliases:
        key, value = str(row.get(source, '')).strip(), str(row.get(target, '')).strip()
        if key and value:
            catalog.setdefault(key, set()).add(value)
    candidates = {}
    for gene in ids:
        hits = set().union(*(catalog.get(alias, set()) for alias in reference[gene]))
        if len(hits) == 1:
            candidates[gene] = next(iter(hits))
    owners = {}
    for gene, protein in candidates.items():
        owners.setdefault(protein, set()).add(gene)
    return {gene: protein for gene, protein in candidates.items() if len(owners[protein]) == 1}


def effective_gene_set_bounds(config, method=None):
    """Match R's resolved bounds, including JSON-encoded package overrides."""
    method = str(method or config.get('enrichment_method') or config.get('method') or 'ora').lower()
    if method in {'ora', 'clusterprofiler', 'enricher'}:
        key, lower, upper = 'clusterprofiler_enricher', 'minGSSize', 'maxGSSize'
    elif method == 'clusterprofiler_gsea':
        key, lower, upper = 'clusterprofiler_gsea', 'minGSSize', 'maxGSSize'
    else:
        key, lower, upper = 'fgsea_multilevel', 'minSize', 'maxSize'
    options = (config.get('advanced_package_options') or {}).get(key, {})
    if isinstance(options, str):
        options = json.loads(options) if options.strip() else {}
    if not isinstance(options, dict):
        raise ValueError('Advanced gene-set options must be a JSON object.')
    def base_bound(name):
        value = config.get(name)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return value
        return value
    minimum = options[lower] if lower in options else base_bound('min_gene_set_size')
    maximum = options[upper] if upper in options else base_bound('max_gene_set_size')
    def integer(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value == int(value) and 1 <= value <= 2147483647)
    if not integer(minimum) or not integer(maximum) or maximum < minimum:
        raise ValueError('Gene-set size bounds must be positive integers with maximum >= minimum.')
    return int(minimum), int(maximum)


class MeshCatalogCache:
    """Per-run immutable LRU; serialize misses to bound concurrent extraction."""
    def __init__(self, max_bytes=32 * 1024**2):
        self.max_bytes = max_bytes
        self.bytes = 0
        self.entries = OrderedDict()
        self.lock = RLock()

    def get(self, data, category, loader):
        # The downloaded ZIP text is immutable; retain it in the key so identity
        # cannot be reused for a different download. Cache hits need no reread.
        key = (data['mapping_zip_base64'], str(data['taxid']),
               data.get('database_source', 'gene2pubmed'), category)
        with self.lock:
            if key in self.entries:
                value, size = self.entries.pop(key)
                self.entries[key] = (value, size)
                return value
            value = loader()
            # Conservative accounting includes dict overhead and repeated strings.
            size = sys.getsizeof(key) + sum(sys.getsizeof(item) for item in key)
            for rows in value:
                size += sys.getsizeof(rows)
                for row in rows:
                    size += sys.getsizeof(row) + 256
                    size += sum(sys.getsizeof(k) + sys.getsizeof(v) for k, v in row.items())
            if size <= self.max_bytes:
                while self.entries and self.bytes + size > self.max_bytes:
                    _, (_, removed) = self.entries.popitem(last=False)
                    self.bytes -= removed
                self.entries[key] = (value, size)
                self.bytes += size
            return value


def _verified_mesh_member(bundle, name, expected, destination):
    digest = hashlib.sha256()
    with bundle.open(name) as source, destination.open('wb') as target:
        while block := source.read(1024 * 1024):
            digest.update(block)
            target.write(block)
    if digest.hexdigest() != str(expected).lower():
        raise ValueError('MeSH bundle checksum mismatch: ' + name)


def read_mesh_catalog(path, taxid, source, category, audit):
    """Stream verified extraction; materialize only the selected immutable rows."""
    audit = Path(audit)
    audit.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=audit) as temporary:
        temporary = Path(temporary)
        with zipfile.ZipFile(path) as bundle:
            names = set(bundle.namelist())
            text = 'mapping.tsv' in names
            required = {'mapping.tsv' if text else 'mapping.sqlite', 'gene-aliases.tsv', 'manifest.json'}
            if not text:
                required.add('terms.sqlite')
            if names != required or len(bundle.namelist()) != len(required) or any(item.file_size > 4*1024**3 for item in bundle.infolist()):
                raise ValueError('Unsupported MeSH download bundle.')
            with bundle.open('manifest.json') as stream:
                manifest = json.load(stream)
            if str(manifest['taxid']) != str(taxid):
                raise ValueError('MeSH bundle taxon does not match the selected organism.')
            for part in ('mapping', 'aliases') if text else ('mapping', 'aliases', 'terms'):
                name = {'mapping': 'mapping.tsv' if text else 'mapping.sqlite',
                        'aliases': 'gene-aliases.tsv', 'terms': 'terms.sqlite'}[part]
                _verified_mesh_member(bundle, name, manifest[part + '_sha256'], temporary / name)
        with (temporary / 'gene-aliases.tsv').open(encoding='utf-8-sig', newline='') as stream:
            aliases = tuple(MappingProxyType(row) for row in csv.DictReader(stream, delimiter='\t'))
        required = {'GENEID', 'MESHID', 'MESHCATEGORY', 'SOURCEDB'}
        def selected(row):
            return (((row['SOURCEDB'] not in {'gene2pubmed', 'uniprot', 'gendoo'})
                     if source == 'RBBH' else row['SOURCEDB'] == source)
                    and (category == 'All' or row['MESHCATEGORY'] == category))
        def valid(row):
            if not required.issubset(row):
                raise ValueError('Unsupported MeSH annotation schema.')
            if not row.get('MESHTERM') or not re.fullmatch(r'[DC][0-9]{6,9}', str(row['MESHID'])):
                raise ValueError('Invalid MeSH descriptor or missing description.')
            return row
        if text:
            annotations = []
            with (temporary / 'mapping.tsv').open(encoding='utf-8-sig', newline='') as stream:
                for row in csv.DictReader(stream, delimiter='\t'):
                    valid(row)
                    if selected(row):
                        annotations.append(MappingProxyType(row))
        else:
            connection = sqlite3.connect((temporary / 'mapping.sqlite').as_uri() + '?mode=ro', uri=True)
            try:
                connection.row_factory = sqlite3.Row
                where = "(SOURCEDB COLLATE BINARY NOT IN ('gene2pubmed','uniprot','gendoo') OR SOURCEDB IS NULL)" if source == 'RBBH' else 'SOURCEDB COLLATE BINARY = ?' 
                parameters = [] if source == 'RBBH' else [source]
                if category != 'All':
                    where += ' AND MESHCATEGORY COLLATE BINARY = ?'
                    parameters.append(category)
                # Preserve DISTINCT-before-filter semantics and last descriptor
                # row wins, while keeping validation and labels disk-backed.
                terms = sqlite3.connect((temporary / 'terms.sqlite').as_uri() + '?mode=ro', uri=True)
                labels = sqlite3.connect(temporary / 'validated-labels.sqlite')
                try:
                    labels.execute('CREATE TABLE DATA(MESHID PRIMARY KEY, MESHTERM)')
                    labels.executemany('INSERT INTO DATA VALUES(?,?) ON CONFLICT(MESHID) DO UPDATE SET MESHTERM=excluded.MESHTERM',
                                       terms.execute('SELECT MESHID, MESHTERM FROM DATA'))
                    labels.commit()
                finally:
                    labels.close()
                    terms.close()
                connection.execute('ATTACH DATABASE ? AS descriptors', (str(temporary / 'validated-labels.sqlite'),))
                join = ' LEFT JOIN descriptors.DATA AS labels ON mapping.MESHID = labels.MESHID'
                # The old loader rejected malformed IDs/missing names anywhere,
                # including unselected categories. Check every distinct ID using
                # a streaming cursor before restricting the selected rows.
                validation = 'SELECT DISTINCT mapping.MESHID, labels.MESHTERM FROM main.DATA AS mapping' + join
                for mesh_id, name in connection.execute(validation):
                    if not name or not re.fullmatch(r'[DC][0-9]{6,9}', str(mesh_id)):
                        raise ValueError('Invalid MeSH descriptor or missing description.')
                query = ('SELECT mapping.GENEID, mapping.MESHID, mapping.MESHCATEGORY, mapping.SOURCEDB, labels.MESHTERM '
                         'FROM (SELECT DISTINCT GENEID, MESHID, MESHCATEGORY, SOURCEDB FROM main.DATA) AS mapping'
                         + join + ' WHERE ' + where)
                annotations = [MappingProxyType(valid(dict(row))) for row in connection.execute(query, parameters)]
            finally:
                connection.close()
        return tuple(annotations), aliases


def coverage_preflight(child, comparison, config_path, destination, mesh_catalog=None):
    from finalize_results import read_table
    import online_annotation as annotation
    frame = read_table(Path(child['result_file']), dtype={child.get('result_gene_column') or 'gene_id': 'string'})
    column = child.get('result_gene_column') or 'gene_id'
    ids = list(dict.fromkeys(frame[column].dropna().astype(str)))
    if child.get('universe_file'):
        background = read_table(Path(child['universe_file']), dtype='string')
        allowed = set(background.iloc[:, 0].dropna().astype(str))
        ids = [gene for gene in ids if gene in allowed]
    reference, _, sources = reference_identifiers(comparison, config_path, ids)
    audit = destination / 'Intermediate files'
    annotation.write_identifier_bridge(audit / 'Reference identifier bridge.tsv', reference, sources)
    coverage = dict(tested_genes=len(ids), reference_sources=sources,
                    genes_with_reference_aliases=sum(len(values) > 1 for values in reference.values()),
                    identifier_policy='Exact reference IDs and unique one-to-one database matches; no species transfer or fuzzy matching')
    transfer = child.get('nsea_orthology_provenance') if child['enrichment_method'] == 'nsea' else child.get('mesh_orthology_provenance')
    if isinstance(transfer, dict) and transfer:
        coverage['identifier_policy'] = ('Donor knowledge transferred through validated reciprocal protein matches, '
                                         'followed by exact reference IDs and unique one-to-one identifier mapping.')
        coverage['knowledge_basis'] = 'inferred orthology'
        coverage['donor_taxids'] = transfer.get('donor_taxids') or ([str(transfer['donor_taxid'])] if transfer.get('donor_taxid') else [])
    reason = ''
    if child['enrichment_method'] == 'nsea':
        aliases = list(csv.DictReader(io.StringIO(child['nsea_aliases_tsv']), delimiter='\t'))
        edges = list(csv.DictReader(io.StringIO(child['nsea_network_tsv']), delimiter='\t'))
        for node in {row.get(key, '').strip() for row in edges for key in ('from', 'to')}:
            aliases.append(dict(alias=node, string_id=node))
        translated = unique_translation(ids, reference, aliases, 'alias', 'string_id')
        nodes = set(translated.values())
        retained = sum(row.get('from', '').strip() in nodes and row.get('to', '').strip() in nodes and row.get('from', '').strip() != row.get('to', '').strip() for row in edges)
        coverage.update(mapped_genes=len(translated), retained_edges=retained)
        output = io.StringIO(); writer = csv.writer(output, delimiter='\t', lineterminator='\n')
        writer.writerow(['alias', 'string_id']);writer.writerows(translated.items())
        child['nsea_aliases_tsv'] = output.getvalue()
        if not retained:
            reason = 'No network edges connect uniquely mapped tested genes.'
    else:
        if child.get('mesh_orthology_provenance'):
            projected=list(csv.DictReader(Path(child['mapping_file']).open(encoding='utf-8-sig'),delimiter='\t'))
            annotations=[dict(GENEID=row['gene_id'],MESHID=row['term_id']) for row in projected]
            aliases=[dict(gene_id=gene,entrez_id=gene) for gene in {row['GENEID'] for row in annotations}]
        else:
            annotations, aliases = mesh_catalog if mesh_catalog is not None else read_mesh_catalog(
                child['mapping_file'], child['mesh_download_taxid'], child['mesh_database_source'], child['mesh_category'], audit)
        aliases = list(aliases)
        proteins = {str(row['GENEID']) for row in annotations}
        aliases.extend(dict(gene_id=protein, entrez_id=protein) for protein in proteins)
        translated = unique_translation(ids, reference, aliases, 'gene_id', 'entrez_id')
        translated = {gene: protein for gene, protein in translated.items() if protein in proteins}
        mapped_proteins = set(translated.values())
        coverage.update(mapped_genes=len(translated), mapped_terms=len({row['MESHID'] for row in annotations if str(row['GENEID']) in mapped_proteins}))
        if child.get('min_gene_set_size') is not None and child.get('max_gene_set_size') is not None:
            minimum, maximum = effective_gene_set_bounds(child)
            coverage['effective_gene_set_size'] = dict(minimum=minimum, maximum=maximum)
            terms = {}
            for row in annotations:
                if str(row['GENEID']) in mapped_proteins:
                    terms.setdefault(row['MESHID'], set()).add(str(row['GENEID']))
            coverage.update(eligible_terms=sum(minimum <= len(genes) <= maximum for genes in terms.values()),
                            below_minimum=sum(len(genes) < minimum for genes in terms.values()),
                            above_maximum=sum(len(genes) > maximum for genes in terms.values()))
            if terms and not coverage['eligible_terms']:
                reason = f'No mapped MeSH gene sets pass the configured size limits ({minimum}–{maximum}).'
        output = io.StringIO();writer = csv.writer(output, delimiter='\t', lineterminator='\n')
        writer.writerow(['gene_id','entrez_id']);writer.writerows(translated.items())
        child['mesh_reference_aliases_tsv'] = output.getvalue()
        if not translated:
            reason = 'No tested genes map uniquely to MeSH annotations for the selected source and category.'
    coverage.update(status='unavailable' if reason else 'ready', reason=reason)
    (audit/'Identifier coverage.json').write_text(json.dumps(coverage, indent=2), encoding='utf-8')
    return coverage


def prepare_child(config, comparison, label, method, data, root):
    child = dict(config)
    destination = root / comparison["directory"] / "Intermediate files" / "Optional enrichment" / label
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "Intermediate files").mkdir(exist_ok=True)
    child.update(output_dir=str(destination), result_file=str(root / comparison["input"]),
                 contrast=comparison["contrast"], comparison_child=True,
                 method=method, enrichment_method=method, gsea_alongside_ora=False,
                 nsea_alongside_ora=False, mesh_alongside_ora=False,
                 companion_downloads={}, optional_enrichment_companion=True,
                 gsea_companion=method == "fgsea", rank_metric_signed=True,
                 online_annotation_enabled=False, integrated_kegg_organism="",
                 biological_mapping_provenance=data["provenance"])
    child.pop("comparison_input_tsv", None)
    child.pop('nsea_orthology_reference', None)
    if method == "nsea":
        child.update(nsea_network_tsv=data["network_tsv"], nsea_network_format="tsv",
                     nsea_aliases_tsv=data["aliases_tsv"], nsea_download_taxid=data["taxid"],
                     nsea_background_confirmed=True)
        if data.get('orthology_provenance'):
            child['nsea_orthology_provenance']=data['orthology_provenance']
    else:
        mapping = destination / "Intermediate files" / "MeSH download.zip"
        if data.get('validated_transfer'):
            mapping=mapping.with_suffix('.tsv');mapping.write_text(data['mapping_tsv'],encoding='utf-8')
            child['mesh_orthology_provenance']=data['validated_transfer']
        else:
            mapping.write_bytes(base64.b64decode(data["mapping_zip_base64"], validate=True))
        child.update(mapping_file=str(mapping), annotation_mapping_file=str(mapping),
                     annotation_source="MeSH", mesh_download_enabled=not bool(data.get("validated_transfer")),
                     mesh_download_taxid=data["taxid"], mesh_database_source=data.get("database_source", "gene2pubmed"),
                     mesh_mapping_confirmed=True, mapping_gene_column="gene_id",
                     mapping_term_column="term_id", mapping_name_column="term_name",
                     mapping_source_column="source")
    path = destination / "Intermediate files" / "Companion configuration.json"
    path.write_text(json.dumps(child, ensure_ascii=False, indent=2), encoding="utf-8")
    return destination, path


def _retained_companion_status(root):
    """Keep unrelated current routes when a retry selects only some analyses."""
    path = root / "Intermediate files/Optional enrichment status.tsv"
    fields = ["analysis", "contrast", "status", "message", "taxid", "directory"]
    if not path.is_file():
        return [], fields
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t", strict=True)
        original_fields = reader.fieldnames or []
        if not {"analysis", "contrast", "status", "directory"}.issubset(original_fields) or len(original_fields) != len(set(original_fields)):
            raise ValueError("Existing optional-analysis status has missing or duplicate columns")
        rows = []
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("Existing optional-analysis status has a malformed row")
            directory = _safe_result_path(root, row["directory"])
            if (not row["directory"].strip() or directory.name != row["analysis"]
                    or directory.name not in {label for _, label, _ in ROUTES}
                    or directory.parent.name != "Optional enrichment"
                    or directory.parent.parent.name != "Intermediate files" or not row["status"].strip()):
                raise ValueError("Existing optional-analysis status contains an invalid route")
            rows.append(row)
    return rows, list(dict.fromkeys([*original_fields, *fields]))


def _active_comparison_input(root, comparison):
    """Validate active inputs without inventing a substitute from another contrast."""
    path = root / comparison["input"]
    if not path.is_file() or path.is_symlink():
        return "Declared comparison input is missing or is a symlink: " + str(path)
    if path.is_relative_to(root):
        try:
            _safe_result_path(root, path.relative_to(root))
        except (ValueError, OSError) as exc:
            return "Declared comparison input is unsafe: " + str(exc)
    return ""


def run_companions(config_path, execute=run_command):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    requested = {kind for kind in ("nsea", "mesh") if config.get(kind + "_alongside_ora") is True}
    explicitly_disabled = {kind for kind in ("nsea", "mesh")
                           if config.get(kind + "_alongside_ora") is False}
    if not requested and not explicitly_disabled:
        return []
    root = Path(config["output_dir"]).resolve()
    # Validate summary writes as well as individual route directories.
    _safe_result_path(root, "Intermediate files/Optional enrichment status.tsv")
    retained_rows, status_fields = _retained_companion_status(root)
    index, comparisons = read_comparison_manifest(root)
    removed_retained = False
    if index is not None:
        current_contrasts = {_safe_result_path(root, row["directory"]).resolve(): row["contrast"]
                             for row in comparisons}
        retained = [row for row in retained_rows
                    if current_contrasts.get(_safe_result_path(root, row["directory"]).parent.parent.parent.resolve()) == row["contrast"]]
        removed_retained = len(retained) != len(retained_rows)
        retained_rows = retained
    if index is None:
        result_file = config.get("result_file", "")
        if requested and not result_file:
            raise KeyError("result_file")
        comparisons = []
        root_route_dir = root / "Intermediate files" / "Optional enrichment"
        has_root_history = any((root_route_dir / label / name).is_file()
                               for _, label, _ in ROUTES for name in ("enrichment_results.tsv", "status.json"))
        if result_file or has_root_history:
            comparisons.append(dict(directory=".", contrast=config.get("contrast", "Selected comparison"), input=result_file))
        nested_root = root / "Intermediate files" / "Comparisons"
        if (explicitly_disabled or config.get("gsea_alongside_ora") is False) and nested_root.is_dir() and not nested_root.is_symlink():
            for nested in sorted(nested_root.iterdir(), key=lambda path: path.name.casefold()):
                if nested.is_symlink() or not nested.is_dir():
                    continue
                try:
                    relative = nested.relative_to(root).as_posix()
                    _safe_result_path(root, relative)
                except (ValueError, OSError):
                    continue
                nested_routes = nested / "Intermediate files" / "Optional enrichment"
                has_nested_history = any((nested_routes / label / name).is_file()
                                         for _, label, _ in ROUTES for name in ("enrichment_results.tsv", "status.json"))
                if has_nested_history:
                    comparisons.append(dict(directory=relative, contrast=nested.name, input="", _disable_only=True))
    active_comparisons = [comparison for comparison in comparisons if not comparison.get("_disable_only")]
    if requested:
        for comparison in active_comparisons:
            comparison["_input_problem"] = _active_comparison_input(root, comparison)
        # The R pipeline canonicalizes declared comparison inputs to gene_id.
        # Standalone raw tables keep their configured identifier column.
        original_gene_column = config.get("result_gene_column", "gene_id")
        canonical_inputs = [comparison for comparison in active_comparisons if not comparison.get("_input_problem")]
        canonical = bool(index is not None and canonical_inputs)
        for comparison in canonical_inputs:
            path = root / comparison["input"]
            if comparison["_input_problem"] or path.name != "comparison_input.tsv":
                canonical = False
                break
            with path.open(encoding="utf-8-sig", newline="") as stream:
                fields = next(csv.reader(stream, delimiter="\t"), [])
            if "gene_id" not in fields or (original_gene_column != "gene_id" and original_gene_column in fields):
                canonical = False
                break
        if canonical:
            config = dict(config, result_gene_column="gene_id")
    screening_comparisons = [comparison for comparison in active_comparisons if not comparison.get("_input_problem")]
    screened={}
    automatic=config.get('donor_screening_mode','exact') in {'best','combine'}
    if requested and automatic and screening_comparisons:
        try:
            from donor_screening import prepare
            screened=prepare(config,screening_comparisons,config_path,root,execute)
        except InterruptedError:raise
        except Exception as exc:
            config['companion_downloads']={kind:dict(status='unavailable',message='Donor screening unavailable: '+str(exc)) for kind in requested}
    if requested and screening_comparisons and not automatic and 'nsea' in requested and config.get('nsea_orthology_enabled') is True:
        downloads=dict(config.get('companion_downloads',{}))
        try:
            downloads['nsea']=prepare_orthology(config,screening_comparisons,config_path,root,execute)
        except InterruptedError:
            raise
        except Exception as exc:
            downloads['nsea']=dict(status='unavailable',taxid=config.get('nsea_orthology_taxid',''),message='Orthology NSEA unavailable: '+str(exc))
        config['companion_downloads']=downloads
    mesh_catalogs = MeshCatalogCache()

    def run_comparison(comparison):
        rows = []
        comparison_directory = _safe_result_path(root, comparison.get("directory", "."))
        for kind, label, method in ROUTES:
            directory = comparison_directory / "Intermediate files" / "Optional enrichment" / label
            try:
                _safe_result_path(root, directory.relative_to(root))
                _safe_result_path(root, (directory / "status.json").relative_to(root))
            except (ValueError, OSError):
                continue
            if kind not in requested:
                if kind in explicitly_disabled:
                    result_path = directory / "enrichment_results.tsv"
                    route_status = directory / "status.json"
                    if (result_path.is_file() or route_status.is_file()) and not route_status.is_symlink():
                        directory.mkdir(parents=True, exist_ok=True)
                        message = "Disabled in the current configuration; retained files are historical and are not selected for this package."
                        status_record = {"analysis": label, "contrast": comparison["contrast"],
                                         "status": "disabled", "message": message,
                                         "taxid": "", "directory": directory.relative_to(root).as_posix(),
                                         "artifact_schema": 1, "tables_produced": False,
                                         "current_artifacts": []}
                        (directory / "status.json").write_text(json.dumps(status_record, ensure_ascii=False, indent=2), encoding="utf-8")
                        rows.append({key: status_record[key] for key in ("analysis", "contrast", "status", "message", "taxid", "directory")})
                continue
            if method == "fgsea" and not config.get("gsea_alongside_ora"):
                if config.get("gsea_alongside_ora") is False:
                    result_path = directory / "enrichment_results.tsv"
                    route_status = directory / "status.json"
                    if (result_path.is_file() or route_status.is_file()) and not route_status.is_symlink():
                        message = "GSEA was explicitly disabled in the current configuration; retained files are historical and are not selected for this package."
                        status_record = {"analysis": label, "contrast": comparison["contrast"],
                                         "status": "disabled", "message": message,
                                         "taxid": "", "directory": directory.relative_to(root).as_posix(),
                                         "artifact_schema": 1, "tables_produced": False,
                                         "current_artifacts": []}
                        (directory / "status.json").write_text(json.dumps(status_record, ensure_ascii=False, indent=2), encoding="utf-8")
                        rows.append({key: status_record[key] for key in ("analysis", "contrast", "status", "message", "taxid", "directory")})
                continue
            if comparison.get("_disable_only"):
                continue
            directory.mkdir(parents=True, exist_ok=True)
            previous_route_status = directory / "status.json"
            replace_route_status = previous_route_status.is_file()
            data = screened.get((comparison["directory"],kind+"_"+method),config.get("companion_downloads", {}).get(kind, {}))
            if comparison.get("_input_problem"):
                data = {"status": "unavailable", "message": comparison["_input_problem"]}
            status, message = "unavailable", data.get("message", "No matching download was prepared.")
            print(f"Companion {label} | {comparison['contrast']}", flush=True)
            inferred = False
            if data.get("status") == "ready":
                try:
                    inferred = kind=='nsea' and config.get('nsea_orthology_enabled') is True and bool(data.get('orthology_provenance')) and str(data.get('taxid',''))==str(config.get('nsea_orthology_taxid',''))
                    inferred = inferred or (automatic and bool(data.get('validated_transfer')))
                    if not inferred and str(data.get("taxid", "")) != str(config.get("annotation_organism", "")):
                        raise ValueError("Downloaded taxon differs from the selected organism; no substitution is allowed.")
                    directory, child = prepare_child(config, comparison, label, method, data, root)
                    payload = json.loads(child.read_text(encoding='utf-8'))
                    catalog = None
                    if kind == 'mesh' and not data.get('validated_transfer'):
                        catalog = mesh_catalogs.get(data, payload['mesh_category'], lambda: read_mesh_catalog(
                            payload['mapping_file'], payload['mesh_download_taxid'], payload['mesh_database_source'],
                            payload['mesh_category'], directory / 'Intermediate files'))
                    coverage = coverage_preflight(payload, config, config_path, directory, mesh_catalog=catalog)
                    if coverage['status'] == 'unavailable':
                        raise CoverageUnavailable(f"{coverage['mapped_genes']:,}/{coverage['tested_genes']:,} tested genes mapped. " + coverage['reason'])
                    child.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
                    log = directory / "Companion analysis.log"
                    with log.open("w", encoding="utf-8") as stream:
                        result = execute(["Rscript", str(Path(__file__).parents[1] / "R" / "enrichment_analysis.R"), str(child)], stdout=stream, stderr=subprocess.STDOUT)
                    if result.returncode:
                        if result.returncode in (130, 143, -2, -15):
                            raise SystemExit(130)
                        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()
                        errors = [line for line in tail if line.startswith(("Error", "  "))]
                        detail = " ".join(errors[-3:]) or "Statistical step failed; see Companion analysis.log."
                        if any(message in detail for message in ('Network-aware enrichment requires enrichit', 'No gene sets pass the size limits', 'No non-self network edges match', 'Too few finite, nonzero signed scores')):
                            raise CoverageUnavailable(detail)
                        raise RuntimeError(detail)
                    with (directory / "enrichment_results.tsv").open(encoding="utf-8-sig", newline="") as stream:
                        count, term_ids = 0, set()
                        for row in csv.DictReader(stream, delimiter="\t"):
                            count += 1
                            term_ids.add(row["ID"])
                        unique_terms = len(term_ids)
                    status = "completed" if count else "empty"
                    provenance = directory / "mesh_provenance.json"
                    unavailable = json.loads(provenance.read_text(encoding="utf-8")) if kind == "mesh" and provenance.is_file() else {}
                    message = (f"{unique_terms:,} distinct terms across {count:,} directional tests. " if count != unique_terms else f"{count:,} terms tested. ") + "Inspect adjusted p-values for statistical support." if count else "No eligible terms remained after mapping and gene-set size limits. See the route's coverage and provenance tables."
                    if inferred:
                        donor_taxa=','.join(data.get('validated_transfer',{}).get('donor_taxids',[])) or str(data['taxid'])
                        message += f" Inferred orthology from taxa {donor_taxa}; {coverage['mapped_genes']:,}/{coverage['tested_genes']:,} genes mapped."
                    if unavailable.get("status") == "unavailable":
                        status, message = "unavailable", unavailable["reason"]
                    else:
                        with log.open("a", encoding="utf-8") as stream:
                            figures = execute([sys.executable, str(Path(__file__).with_name("interactive_plots.py")), "enrichment", str(child)], stdout=stream, stderr=subprocess.STDOUT)
                        if figures.returncode:
                            message += " Plot generation failed; the statistical table is retained."
                except InterruptedError:
                    raise
                except CoverageUnavailable as exc:
                    status, message = 'unavailable', str(exc)
                except Exception as exc:
                    status, message = "failed", str(exc)
            display_label=(label+' · Inferred Orthology' if automatic else label+' · Inferred Orthology Network' if kind=='nsea' and config.get('nsea_orthology_enabled') is True else label)
            text = (f"<!doctype html><meta charset='utf-8'><style>body{{font:16px 'Segoe UI',sans-serif;color:#253b2d;background:white;padding:24px}}p{{max-width:70ch}}</style>"
                    f"<h2>{html.escape(display_label)}</h2><p><b>What it shows</b><br>{'Network-aware enrichment using signed scores and whole-pipeline permutation.' if kind == 'nsea' else 'Literature-linked MeSH term enrichment for the selected organism.'}</p>"
                    f"<p><b>What to learn</b><br>{('Inspect inferred network coverage, donor provenance and adjusted p-values.' if inferred else 'Inspect the supplied network coverage and adjusted p-values.') if kind == 'nsea' else 'Look for literature themes supported by mapped genes; sparse coverage limits interpretation.'}</p>"
                    f"<p><b>{html.escape(comparison['contrast'])}: {status}</b><br>{html.escape(message)}</p>")
            (directory / "companion_status_interactive.html").write_text(text, encoding="utf-8")
            row = dict(analysis=label, contrast=comparison["contrast"], status=status,
                       message=message, taxid=data.get("taxid", ""), directory=directory.relative_to(root).as_posix())
            if replace_route_status:
                current_artifacts = []
                result_path = directory / "enrichment_results.tsv"
                if status in {"completed", "empty"} and result_path.is_file():
                    current_artifacts.append({"path": "enrichment_results.tsv", "size_bytes": result_path.stat().st_size,
                                              "sha256": hashlib.sha256(result_path.read_bytes()).hexdigest()})
                state = dict(row, artifact_schema=1, tables_produced=bool(current_artifacts),
                             current_artifacts=current_artifacts)
                (directory / "status.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            rows.append(row)
            print(f"{label}: {status} — {message}", flush=True)
        return rows
    if requested:
        print(f"Optional enrichment: {len(comparisons)} comparisons; up to {worker_count(config, len(comparisons))} at once.", flush=True)
    rows = [row for group in parallel_map(run_comparison, comparisons, config) for row in group]
    if not rows and not removed_retained:
        return []
    status_path = root / "Intermediate files" / "Optional enrichment status.tsv"
    status_path.parent.mkdir(exist_ok=True)
    touched = {_safe_result_path(root, row["directory"]).resolve() for row in rows}
    merged = [row for row in retained_rows if _safe_result_path(root, row["directory"]).resolve() not in touched]
    merged.extend(rows)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=status_path.parent,
                                         prefix=".optional-status-", suffix=".tsv", delete=False) as stream:
            temporary = Path(stream.name)
            writer = csv.DictWriter(stream, fieldnames=status_fields, delimiter="\t")
            writer.writeheader(); writer.writerows(merged)
        os.replace(temporary, status_path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return rows


if __name__ == "__main__":
    def cancelled(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, cancelled)
    try:
        run_companions(sys.argv[1])
    except KeyboardInterrupt:
        raise SystemExit(130)
