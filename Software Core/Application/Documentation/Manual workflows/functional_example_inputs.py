"""2026-10-12: fictional enrichment/network schemas, NOT biological estimates.

No statistical inference, annotation, network calls or installs. New folder only.
The normalized-expression values are teaching data, not output of the DE table.
"""
import argparse
import csv
from pathlib import Path
import random


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new folder; never overwritten')
    root = parser.parse_args().output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    randomizer = random.Random(20261012)
    genes = [f'gene_{i:03}' for i in range(1,121)]
    samples = [f'{group.lower()}_{i}' for group in ('Control','Treatment') for i in range(1,4)]
    def table(name, headers, rows):
        with (root/name).open('x',encoding='utf-8',newline='') as stream:
            writer=csv.writer(stream,delimiter='\t'); writer.writerow(headers); writer.writerows(rows)
    result=[]
    for i,gene in enumerate(genes):
        effect=2. if i<20 else -2. if i<40 else .1
        result.append([gene,100.,effect,(8.-i/100.) if i<20 else -(8.-i/100.) if i<40 else (i-80)/100., .0001 if i<40 else .6,.001 if i<40 else .8])
    table('differential_expression.tsv',['gene_id','baseMean','log2FoldChange','stat','pvalue','padj'],result)
    table('normalized_expression.tsv',['gene_id',*samples],[[gene,*[round(randomizer.uniform(10,500),3) for _ in samples]] for gene in genes])
    table('sample_metadata.tsv',['sample_id','condition','batch'],[[sample,'Control' if i<3 else 'Treatment',''] for i,sample in enumerate(samples)])
    table('gene_to_term_mapping.tsv',['gene_id','term_id','term_name','source'],[[gene,f'TOY_SET_{i//20+1}',f'Fictional teaching set {i//20+1}','Custom'] for i,gene in enumerate(genes)])
    # Separate GO contract example; intentionally simulated assignments.
    table('go_mapping_example.tsv',['gene_id','term_id','term_name','source'],[[gene,*(["GO:0005886","plasma membrane"] if i<40 else ["GO:0005829","cytosol"] if i<80 else ["GO:0009295","nucleoid"]),"GO"] for i,gene in enumerate(genes)])
    table('gene_universe.tsv',['gene_id'],[[gene] for gene in genes])
    table('regulators.tsv',['gene_id'],[[gene] for gene in genes[:3]])
    table('term2gene.tsv',['term_id','gene_id'],[[f'TOY_SET_{i//20+1}',gene] for i,gene in enumerate(genes)])
    print(root)


if __name__ == '__main__': main()
