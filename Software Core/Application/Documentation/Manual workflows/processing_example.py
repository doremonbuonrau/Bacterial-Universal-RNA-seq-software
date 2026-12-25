"""2026-10-12: deterministic teaching reads, not a biological benchmark.

Creates a NEW folder only. Run the matching installed pipeline separately using
project.json; --validate-only/--dry-run do not execute external scientific tools.
"""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import random


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new example input folder (must not exist)')
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    reads = root / 'reads'; reads.mkdir()
    randomizer = random.Random(20261012)
    genome = ''.join(randomizer.choice('ACGT') for _ in range(24000))
    (root / 'genome.fasta').write_text('>demo_contig\n' + '\n'.join(genome[i:i+80] for i in range(0,len(genome),80)) + '\n', encoding='utf-8')
    features = ['##gff-version 3'] + [
        f'demo_contig\tdemo\tCDS\t{1+i*600}\t{450+i*600}\t.\t+\t0\tID=gene_{i+1:03};locus_tag=gene_{i+1:03};gene=gene_{i+1:03}'
        for i in range(40)]
    (root / 'annotation.gff3').write_text('\n'.join(features)+'\n',encoding='utf-8')
    samples = []
    complement = str.maketrans('ACGT','TGCA')
    for condition in ('Control', 'Treatment'):
        for replicate in range(1,4):
            sample = f'{condition.lower()}_{replicate}'
            r1 = reads / f'{sample}.mate1.fastq'; r2 = reads / f'{sample}.mate2.fastq'
            with r1.open('x',encoding='utf-8') as first, r2.open('x',encoding='utf-8') as second:
                for number in range(600):
                    start = randomizer.randrange(len(genome)-250)
                    fragment = genome[start:start+250]
                    first.write(f'@{sample}_{number}\n{fragment[:100]}\n+\n'+ 'I'*100+'\n')
                    second.write(f'@{sample}_{number}\n{fragment[-100:].translate(complement)[::-1]}\n+\n'+ 'I'*100+'\n')
            samples.append(dict(include=True,sample_id=sample,condition=condition,replicate=str(replicate),batch='',
                                short_r1=str(r1),short_r2=str(r2),long_reads='',pod5_dir='',long_platform=''))
    with (root/'samples.csv').open('x',encoding='utf-8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(samples[0]));writer.writeheader();writer.writerows(samples)
    configuration = dict(schema_version=2,
        project=dict(name='synthetic_processing_demo',analysis_type='short',output_dir=str(root/'planned-output'),threads=2,min_mapq=10,resume=True,strict_strand_audit=False),
        reference=dict(fasta=str(root/'genome.fasta'),annotation=str(root/'annotation.gff3'),feature_type='auto',id_attribute='auto'),
        library=dict(short_strand='unstranded',long_strand='auto'),
        methods=dict(short_qc='fastqc_fastp_multiqc',short_alignment='bowtie2_accuracy',quantification='featurecounts',coverage='cpm_bigwig_stranded'),
        options=dict(bowtie2_preset='sensitive',bowtie2_mode='end-to-end',additional_qc=dict(gene_body=False,saturation=False,allocation=False)),samples=samples)
    (root/'project.json').write_text(json.dumps(configuration,indent=2),encoding='utf-8')
    with (root/'input-checksums.sha256').open('x',encoding='utf-8') as stream:
        for path in sorted(root.rglob('*')):
            if path.is_file() and path.name != 'input-checksums.sha256':
                stream.write(hashlib.sha256(path.read_bytes()).hexdigest()+'  '+path.relative_to(root).as_posix()+'\n')
    print(root/'project.json')


if __name__ == '__main__':
    main()
