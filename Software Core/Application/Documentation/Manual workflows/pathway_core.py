"""CORE-ONLY offline pathway ORA: SciPy hypergeometric tail + BH, no services."""
import csv
from pathlib import Path
import sys
from scipy.stats import hypergeom


def read(path):
    with Path(path).open(encoding='utf-8-sig',newline='') as stream:
        return list(csv.DictReader(stream,delimiter='\t'))


def main():
    if len(sys.argv)!=5: raise ValueError('Usage: python pathway_core.py selected.tsv universe.tsv mapping.tsv NEW_OUTPUT')
    output=Path(sys.argv[4])
    if output.exists(): raise FileExistsError('Choose a NEW output folder')
    selected_rows, universe_rows, mappings=[read(path) for path in sys.argv[1:4]]
    if not selected_rows or not universe_rows or not mappings: raise ValueError('Nonempty selected/universe/mapping required')
    if not all('gene_id' in row for row in selected_rows+universe_rows): raise ValueError('gene_id header required')
    if not all('gene_id' in row and 'term_id' in row for row in mappings): raise ValueError('Mapping headers: gene_id,term_id')
    universe={row['gene_id'].strip() for row in universe_rows}
    selected={row['gene_id'].strip() for row in selected_rows}&universe
    if '' in universe or not selected: raise ValueError('Nonblank universe and overlapping selection required')
    members, names, sources={}, {}, {}
    for row in mappings:
        gene=row['gene_id']; bare=gene.split(':',1)[-1]
        if gene!=bare and gene in universe and bare in universe: raise ValueError('Ambiguous prefixed and bare IDs; resolve explicitly')
        matched=gene if gene in universe else bare if bare in universe else None
        if matched:
            term=row['term_id']; members.setdefault(term,set()).add(matched)
            names[term]=row.get('term_name',term); sources[term]=row.get('source','')
    rows=[]
    for term, genes in members.items():
        overlap=sorted(selected&genes)
        if not overlap: continue
        rows.append(dict(source=sources[term],term_id=term,term_name=names[term],
          GeneRatio=f'{len(overlap)}/{len(selected)}',BgRatio=f'{len(genes)}/{len(universe)}',
          Count=len(overlap),pvalue=float(hypergeom.sf(len(overlap)-1,len(universe),len(genes),len(selected))),genes=','.join(overlap)))
    # Same reverse-cumulative BH as the production Python pathway backend.
    order=sorted(range(len(rows)),key=lambda index:rows[index]['pvalue']); running=1.0
    for rank_index in range(len(rows)-1,-1,-1):
        index=order[rank_index]
        running=min(running,rows[index]['pvalue']*len(rows)/(rank_index+1))
        rows[index]['p_adjust_BH']=min(1.0,running)
    rows.sort(key=lambda row:(row['p_adjust_BH'],row['pvalue']))
    output.mkdir(parents=True,exist_ok=False)
    fields=['source','term_id','term_name','GeneRatio','BgRatio','Count','pvalue','genes','p_adjust_BH']
    with (output/'native_pathway_ora.tsv').open('x',encoding='utf-8',newline='') as stream:
        writer=csv.DictWriter(stream,fields,delimiter='\t');writer.writeheader();writer.writerows(rows)
    print(f'CORE-ONLY offline pathway ORA; {len(rows)} overlapping terms; no online request')


if __name__=='__main__': main()
