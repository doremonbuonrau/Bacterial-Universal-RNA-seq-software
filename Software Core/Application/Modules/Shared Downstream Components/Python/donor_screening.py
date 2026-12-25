"""Coverage-based donor selection; species transfers always require sequence validation."""
import base64
import csv
import gzip
import hashlib
import io
import json
import math
from pathlib import Path


def rows(text):
    return list(csv.DictReader(io.StringIO(text), delimiter='\t'))


def table(records, columns):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=columns, delimiter='\t', lineterminator='\n', extrasaction='ignore')
    writer.writeheader(); writer.writerows(records)
    return stream.getvalue()


def mesh_protein_bridge(string_aliases, mesh_aliases, canonical):
    # Only direct accessions cross namespaces; gene names and BLAST aliases are unsafe here.
    import re
    owners = {}
    for row in mesh_aliases:
        alias, target = row.get('gene_id', ''), row.get('entrez_id', '')
        if target in canonical: owners.setdefault(alias, set()).add(target)
    for target in canonical: owners.setdefault(target, set()).add(target)
    candidates = {}
    for row in rows(string_aliases):
        sources = set(row.get('source', '').split())
        alias = row.get('alias', '')
        direct = bool(sources & {'UniProt_AC', 'UniProtKB_AC', 'RefSeq', 'RefSeq_Protein', 'NCBI_GeneID', 'EntrezGene'})
        accession = bool(re.fullmatch(r'(?:[A-Z][A-Z0-9]{5,9}|(?:WP|NP|YP|XP|AP|ZP)_\d+\.\d+|\d+)', alias))
        if direct and accession:
            candidates.setdefault(row['string_id'], set()).update(owners.get(alias, set()))
    unique = {protein:next(iter(hits)) for protein,hits in candidates.items() if len(hits)==1}
    reverse = {}
    for protein, target in unique.items(): reverse.setdefault(target, set()).add(protein)
    return {protein:target for protein,target in unique.items() if len(reverse[target])==1}


def project_network(data, pairs):
    bridge = {row['donor_protein']:row['gene_id'] for row in pairs}
    edges = {}
    for row in rows(data['network_tsv']):
        left,right = bridge.get(row['from']),bridge.get(row['to'])
        weight = float(row.get('weight', 1))
        if not math.isfinite(weight) or not 0<=weight<=1: raise ValueError('Invalid donor network weight.')
        if left and right and left!=right:
            key=tuple(sorted((left,right)));edges[key]=max(edges.get(key,0),weight)
    return edges


def merge_networks(donors):
    edges={};evidence=[]
    for donor in donors:
        for key,weight in donor['edges'].items():
            edges[key]=max(edges.get(key,0),weight)
            evidence.append(dict(from_gene=key[0],to_gene=key[1],weight=weight,donor_taxid=donor['taxid']))
    return edges,evidence


def bounds(config, method):
    from companion_enrichment import effective_gene_set_bounds
    return effective_gene_set_bounds(dict(config, advanced_package_options={}), 'ora') if method == 'nsea' else effective_gene_set_bounds(config, method)


def score_candidate(donor, genes, mapping, minimum, maximum, kind):
    if kind=='nsea':
        edges={key:value for key,value in donor['edges'].items() if set(key)<=genes}
        mapped=set(gene for edge in edges for gene in edge)
        memberships={}
        for row in mapping:
            if row['gene_id'] in mapped:memberships.setdefault(row['term_id'],set()).add(row['gene_id'])
    else:
        edges={};memberships={};mapped=set()
        for row in donor['mesh']:
            if row['gene_id'] in genes:
                memberships.setdefault(row['term_id'],set()).add(row['gene_id']);mapped.add(row['gene_id'])
    eligible={term:members for term,members in memberships.items() if minimum<=len(members)<=maximum}
    covered=set().union(*eligible.values()) if eligible else set()
    return dict(mapped_genes=len(mapped),eligible_genes=len(covered),eligible_terms=len(eligible),retained_edges=len(edges),
                status='ready' if eligible and (kind!='nsea' or edges) else 'unavailable')


def prepare(config, comparisons, config_path, root, execute):
    import companion_enrichment as ce
    import online_annotation as annotation
    from finalize_results import read_table
    directory=root/'Intermediate files/Optional enrichment/Donor screening'
    directory.mkdir(parents=True,exist_ok=True)
    payload=config.get('companion_downloads',{}).get('_screening',{})
    if payload.get('status')!='ready':raise ce.CoverageUnavailable(payload.get('message','No screened donor downloads were prepared.'))
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(payload['pack_gz_base64'],validate=True))) as stream:
        raw=stream.read(512*1024**2+1)
    if len(raw)>512*1024**2:raise ValueError('Donor screening bundle exceeds its size limit.')
    pack=json.loads(raw)
    candidates=pack['candidates']
    if not 1<=len(candidates)<=12 or len({str(row['taxid']) for row in candidates})!=len(candidates):
        raise ValueError('Invalid or duplicate screened donor catalogue.')
    scope={key:value for key,value in pack.items() if key!='candidates'}
    scope['candidates']=[{key:value for key,value in candidate.items() if key!='downloads'} for candidate in candidates]
    (directory/'Screening scope.json').write_text(json.dumps(scope,indent=2),encoding='utf-8')
    from comparison_execution import parallel_map, worker_count, resource_limits
    cpus, _memory = resource_limits()
    workers = min(worker_count(config, len(candidates)), cpus)
    execution = dict(config, comparison_execution=dict(config.get('comparison_execution', {}), workers=workers))
    import threading
    context_lock = threading.Lock()
    reference_context = []
    def shared_reference(child, contents):
        with context_lock:
            if not reference_context:
                reference_context.append(ce.prepare_reference_context(child, comparisons, config_path, root, contents))
            return reference_context[0]
    def validate_donor(candidate):
        donors=[];failures=[]
        taxid=str(candidate['taxid']);species=candidate['species']
        print(f"Validating donor {species} [{taxid}]",flush=True)
        try:
            if not taxid.isdigit():raise ValueError('Invalid donor TaxID.')
            network=candidate['downloads'].get('nsea',{})
            if network.get('status')!='ready':raise ce.CoverageUnavailable(network.get('message','No donor protein/network download.'))
            if network.get('network_message'):failures.append(dict(taxid=taxid,species=species,analysis='NSEA network',reason=network['network_message']))
            audit=directory/taxid;audit.mkdir(exist_ok=True)
            for name,key in [('Donor network.tsv','network_tsv'),('Donor aliases.tsv','aliases_tsv')]:
                (audit/name).write_text(network[key],encoding='utf-8')
            child=dict(config,threads=max(1,min(int(config.get('threads') or 1),cpus//workers)),nsea_orthology_taxid=taxid,nsea_orthology_enabled=True,companion_downloads={'nsea':network})
            prepared=ce.prepare_orthology(child,comparisons,config_path,root,execute,directory=directory/taxid,reference_context=lambda contents: shared_reference(child, contents))
            pairs=rows(prepared['aliases_tsv'])
            pairs=[dict(gene_id=row['alias'],donor_protein=row['string_id']) for row in pairs]
            donor=dict(taxid=taxid,species=species,edges=project_network(network,pairs),mesh=[],provenance=prepared['orthology_provenance'])
            donor['provenance']['network_sha256']=hashlib.sha256(network['network_tsv'].encode()).hexdigest()
            donor['provenance']['aliases_sha256']=hashlib.sha256(network['aliases_tsv'].encode()).hexdigest()
            mesh=candidate['downloads'].get('mesh',{})
            if mesh.get('status')=='ready':
                try:
                    archive=directory/taxid/'Donor MeSH.zip'
                    archive.write_bytes(base64.b64decode(mesh['mapping_zip_base64'],validate=True))
                    donor['provenance']['mesh_bundle_sha256']=hashlib.sha256(archive.read_bytes()).hexdigest()
                    annotations,aliases=ce.read_mesh_catalog(archive,taxid,mesh.get('database_source','gene2pubmed'),config.get('mesh_category','All'),directory/taxid)
                    bridge=mesh_protein_bridge(network['aliases_tsv'],aliases,{str(row['GENEID']) for row in annotations})
                    query={bridge[row['donor_protein']]:row['gene_id'] for row in pairs if row['donor_protein'] in bridge}
                    donor['mesh']=[dict(gene_id=query[str(row['GENEID'])],term_id=row['MESHID'],term_name=row['MESHTERM'],source='MeSH') for row in annotations if str(row['GENEID']) in query]
                    donor['mesh_source']=mesh['provenance']
                except InterruptedError:raise
                except Exception as exc:failures.append(dict(taxid=taxid,species=species,analysis='MeSH',reason=str(exc)))
            else:failures.append(dict(taxid=taxid,species=species,analysis='MeSH',reason=mesh.get('message','MeSH was not requested.')))
            donors.append(donor)
        except InterruptedError:raise
        except Exception as exc:failures.append(dict(taxid=taxid,species=species,analysis='Sequence validation',reason=str(exc)))
        return donors, failures
    validated=parallel_map(validate_donor,candidates,execution)
    donors=[donor for group,_ in validated for donor in group]
    failures=[failure for _,group in validated for failure in group]
    annotation.write_tsv(directory/'Unavailable donors.tsv',failures,['taxid','species','analysis','reason'])
    mapping_path=root/'annotation_mapping_direct.tsv'
    if not mapping_path.is_file():mapping_path=Path(config.get('mapping_file') or '')
    mapping=read_table(mapping_path).to_dict('records') if mapping_path.is_file() else []
    output={};ranking=[]
    network_cache={}
    def combined_network(chosen):
        key=tuple(donor['taxid'] for donor in chosen)
        if key not in network_cache:
            network_cache[key]=merge_networks(chosen)
        return network_cache[key]
    allowed=None
    if config.get('universe_file'):
        allowed=set(read_table(Path(config['universe_file']),dtype='string').iloc[:,0].dropna().astype(str))
    for comparison in comparisons:
        frame=read_table(root/comparison['input'],dtype={config.get('result_gene_column') or 'gene_id':'string'})
        effective=root/comparison['directory']/'annotation_mapping_direct.tsv'
        comparison_mapping=read_table(effective).to_dict('records') if effective.is_file() else mapping
        gene_col=config.get('result_gene_column') or 'gene_id'
        all_genes=set(frame[gene_col].dropna().astype(str))
        if allowed is not None:all_genes &= allowed
        for kind,method in [('nsea','nsea'),('mesh','ora'),('mesh','fgsea')]:
            if not config.get(kind+'_alongside_ora') or (method=='fgsea' and not config.get('gsea_alongside_ora')):continue
            genes=all_genes
            if method in {'nsea','fgsea'}:
                col=config.get('rank_column') or 'stat'
                if col in frame:
                    def valid(value):
                        try:return math.isfinite(float(value)) and (method!='nsea' or float(value)!=0)
                        except (TypeError,ValueError):return False
                    genes=genes & set(frame.loc[frame[col].map(valid),gene_col].astype(str))
                else:genes=set()
            minimum,maximum=bounds(config,method)
            scored=[(donor,score_candidate(donor,genes,comparison_mapping,minimum,maximum,kind)) for donor in donors]
            scored.sort(key=lambda item:(-int(item[1]['status']=='ready'),-item[1]['eligible_genes'],-item[1]['eligible_terms'],-item[1]['mapped_genes'],-item[1]['retained_edges'],int(item[0]['taxid'])))
            eligible=[donor for donor,score in scored if score['status']=='ready']
            chosen=([donor for donor,score in scored if score['mapped_genes'] and (kind!='nsea' or score['retained_edges'])]
                    if config['donor_screening_mode']=='combine' else eligible[:1])
            if chosen and config['donor_screening_mode']=='combine':
                union=dict(edges=combined_network(chosen)[0],mesh=[row for donor in chosen for row in donor['mesh']])
                if score_candidate(union,genes,comparison_mapping,minimum,maximum,kind)['status']!='ready':chosen=[]
            selected={donor['taxid'] for donor in chosen}
            for rank,(donor,score) in enumerate(scored,1):ranking.append(dict(contrast=comparison['contrast'],analysis=kind.upper()+' '+method,rank=rank,taxid=donor['taxid'],species=donor['species'],selected=donor['taxid'] in selected,**score))
            if not chosen and not donors and failures and all(f['analysis']=='Sequence validation' for f in failures):
                reasons=list(dict.fromkeys(f['reason'] for f in failures))
                output[(comparison['directory'],kind+'_'+method)]=dict(status='unavailable',message='Donor sequence validation failed. '+(reasons[0] if len(reasons)==1 else 'See Unavailable donors.tsv for details.'))
                continue
            if not chosen:
                output[(comparison['directory'],kind+'_'+method)]=dict(status='unavailable',message=f'No screened donor has eligible {kind.upper()} sets at sizes {minimum}–{maximum}. See Donor screening coverage and unavailable-donor audits.')
                continue
            taxids=','.join(donor['taxid'] for donor in chosen)
            provenance=dict(schema=1,network_basis='validated orthology donor screening',input_taxid=str(config['annotation_organism']),donor_taxids=[donor['taxid'] for donor in chosen],mode=config['donor_screening_mode'],scope=pack.get('scope',''),selection='Eligible gene coverage, eligible terms, mapped genes, edges, then numeric TaxID; enrichment p-values are never used',donors=[donor['provenance'] for donor in chosen])
            data=dict(status='ready',taxid=str(config['annotation_organism']),validated_transfer=provenance,provenance=f'INFERRED orthology from taxa {taxids}; {pack.get("scope", "bounded bacterial screen")}; no direct input-organism evidence is claimed')
            if kind=='nsea':
                edges,evidence=combined_network(chosen)
                name=hashlib.sha256((comparison['directory']+method).encode()).hexdigest()[:12]
                annotation.write_tsv(directory/(name+' Network evidence.tsv'),evidence,['from_gene','to_gene','weight','donor_taxid'])
                data.update(network_tsv=table([dict(**{'from':key[0],'to':key[1]},weight=weight) for key,weight in sorted(edges.items())],['from','to','weight']),aliases_tsv=table([dict(alias=gene,string_id=gene) for gene in sorted({gene for edge in edges for gene in edge})],['alias','string_id']),orthology_provenance=dict(provenance,weight_policy='Maximum donor weight per undirected edge, never summed; inferred support, not calibrated input-organism confidence'))
            else:
                memberships={};evidence=[]
                for donor in chosen:
                    for row in donor['mesh']:
                        key=(row['gene_id'],row['term_id']);memberships.setdefault(key,row)
                        evidence.append(dict(**row,donor_taxid=donor['taxid'],evidence_source=donor['mesh_source']))
                name=hashlib.sha256((comparison['directory']+method).encode()).hexdigest()[:12]
                annotation.write_tsv(directory/(name+' MeSH evidence.tsv'),evidence,['gene_id','term_id','term_name','source','donor_taxid','evidence_source'])
                data['mapping_tsv']=table([memberships[key] for key in sorted(memberships)],['gene_id','term_id','term_name','source'])
            output[(comparison['directory'],kind+'_'+method)]=data
    columns=['contrast','analysis','rank','taxid','species','selected','mapped_genes','eligible_genes','eligible_terms','retained_edges','status']
    annotation.write_tsv(directory/'Donor screening coverage.tsv',ranking,columns)
    import html
    body=''.join('<tr>'+''.join('<td>'+html.escape(str(row[column]))+'</td>' for column in columns)+'</tr>' for row in ranking)
    (directory/'donor_screening_interactive.html').write_text('<!doctype html><meta charset="utf-8"><style>body{background:white;font:14px Segoe UI,sans-serif;color:#253b2d}td,th{padding:5px;text-align:left;border-bottom:1px solid #ddd}table{border-collapse:collapse}</style><h2>Donor Screening Coverage</h2><p><b>What it shows</b><br>Validated donor coverage and selected donors for each comparison.</p><p><b>What to learn</b><br>Compare usable gene and term coverage. Selection uses set-size limits, never enrichment p-values. Transferred evidence is inferred; inspect provenance before interpretation.</p><table><tr>'+''.join('<th>'+html.escape(column)+'</th>' for column in columns)+'</tr>'+body+'</table>',encoding='utf-8')
    return output
