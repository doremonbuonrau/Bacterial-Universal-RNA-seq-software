"""Applicable descriptive QC; never changes alignments, primary counts, or DE inputs."""
from __future__ import annotations

import csv
import html
import glob
import json
import math
import shutil
import statistics
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any

from .annotation import fasta_lengths, read_features
from .config import additional_qc_options
from .parsers import parse_featurecounts_assigned, parse_featurecounts_counts, sha256_file
from .runner import PipelineStopped
from .rseqc import gene_body_command


def write_table(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, delimiter='\t', extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Union zero-based half-open blocks, retaining gaps in multipart features."""
    result: list[tuple[int, int]] = []
    for start, end in sorted(set(intervals)):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def gene_body_bed(normalized_gff: Path, fasta: Path, destination: Path,
                  minimum_length: int = 100) -> list[dict[str, Any]]:
    """Use only normalized counted genes, not a second gene/CDS universe."""
    if minimum_length < 100:
        raise ValueError('RSeQC requires a gene-body minimum length of at least 100 bp.')
    lengths = fasta_lengths(fasta)
    grouped: dict[str, list[Any]] = defaultdict(list)
    for feature in read_features(normalized_gff):
        if feature.feature_type == 'gene':
            grouped[feature.attributes.get('ID', '')].append(feature)
    audit = []
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('w', encoding='utf-8', newline='') as handle:
        for gene_id, features in grouped.items():
            contigs = {f.seqid for f in features}
            strands = {f.strand for f in features}
            reason = ''
            if not gene_id or any(c.isspace() for c in gene_id):
                reason = 'missing_or_invalid_stable_id'
            elif len(contigs) != 1 or len(strands) != 1:
                reason = 'multipart_contig_or_strand_conflict'
            elif not contigs.issubset(lengths):
                reason = 'contig_not_in_reference'
            elif not strands.issubset({'+', '-'}):
                reason = 'unknown_strand'
            elif any(f.end > lengths[f.seqid] for f in features):
                reason = 'crosses_origin_or_out_of_bounds'
            blocks = merge_intervals([(f.start - 1, f.end) for f in features])
            length = sum(end - start for start, end in blocks)
            if not reason and len(blocks) > 1 and blocks[0][0] == 0 and blocks[-1][1] == lengths[features[0].seqid]:
                # Do not invent a linear traversal across a circular origin.
                reason = 'multipart_touches_both_contig_ends'
            if not reason and length < minimum_length:
                reason = 'shorter_than_minimum_length'
            audit.append({'gene_id': gene_id, 'length_bp': length,
                          'status': 'excluded' if reason else 'eligible', 'reason': reason})
            if reason:
                continue
            start, end = blocks[0][0], blocks[-1][1]
            row = [features[0].seqid, start, end, gene_id, 0, features[0].strand,
                   start, end, 0, len(blocks),
                   ','.join(str(b - a) for a, b in blocks),
                   ','.join(str(a - start) for a, b in blocks)]
            handle.write('\t'.join(map(str, row)) + '\n')
    if not grouped:
        raise ValueError('No normalized counted genes were available for gene-body QC.')
    write_table(destination.with_suffix('.audit.tsv'), ['gene_id', 'length_bp', 'status', 'reason'], audit)
    return audit


def samples(pipeline: Any):
    for modality, bams in pipeline.primary_bams.items():
        for sample_id, bam in bams.items():
            if not Path(bam).is_file():
                raise ValueError(f'Primary BAM is unavailable for {modality}/{sample_id}: {bam}')
            paired = modality == 'short' and pipeline.sample_layout.get(sample_id) == 'paired'
            strand = pipeline.effective_strand.get((modality, sample_id))
            if strand not in {'forward', 'reverse', 'unstranded'}:
                raise ValueError(f'No audited counting strand for {modality}/{sample_id}.')
            yield modality, sample_id, bam, paired, strand


def checkpoint_command(pipeline: Any, name: str, command: list[Any], outputs: list[Path], **kwargs) -> None:
    pipeline.runner.check_stop()
    if not pipeline._checkpoint_valid(name, outputs):
        pipeline.runner.run(name, command, **kwargs)
        pipeline._mark_checkpoint(name, outputs)


def read_gene_body_profile(path: Path) -> list[float]:
    with path.open(encoding='utf-8') as handle:
        rows = list(csv.reader(handle, delimiter='\t'))
    if (len(rows) != 2 or not rows[0] or rows[0][0] != 'Percentile'
            or rows[0][1:] != [str(i) for i in range(1, 101)] or len(rows[1]) != 101):
        raise ValueError('expected one complete ordered 100-bin RSeQC profile')
    values = [float(value) for value in rows[1][1:]]
    if not all(math.isfinite(v) and v >= 0 for v in values):
        raise ValueError('coverage values must be finite and nonnegative')
    return values


def run_gene_body(pipeline: Any, root: Path, options: dict[str, Any]) -> dict[str, Any]:
    command = gene_body_command()
    if not command:
        return {'status': 'not_run_dependency_unavailable', 'detail': 'Optional RSeQC 5.0.5 is not installed; normal processing is unaffected.'}
    minimum = int(options.get('gene_body_min_length', 100))
    bed = root / 'counted_genes.bed'
    audit = gene_body_bed(pipeline.normalized_gff, pipeline.reference_fasta, bed, minimum)
    eligible = sum(row['status'] == 'eligible' for row in audit)
    if not eligible:
        raise ValueError('No eligible gene-body features; see counted_genes.audit.tsv.')
    version = root / 'RSeQC_version.txt'
    pipeline.runner.run('gene_body_version', [*command, '--version'], stdout_path=version)
    version_text = version.read_text(encoding='utf-8').strip()
    if not any(v in version_text.split() for v in ('5.05', '5.0.5')):
        raise ValueError(f'Unvalidated RSeQC version: {version_text}; use the optional pinned 5.0.5 installer.')
    rows, inputs = [], []
    sample_total = sum(len(bams) for bams in pipeline.primary_bams.values())
    for index, (modality, sample_id, bam, paired, strand) in enumerate(samples(pipeline), 1):
        pipeline._emit('coverage', f'Gene-body coverage QC: sample {index}/{sample_total} — {sample_id} ({modality})', 86)
        target = root / modality / sample_id
        target.mkdir(parents=True, exist_ok=True)
        filtered = target / f'{sample_id}.{modality}.gene_body.bam'
        checkpoint_command(pipeline, f'gene_body_filter_{modality}_{sample_id}',
                           ['samtools', 'view', '-b', '-q', str(pipeline.min_mapq), '-F', '3844', '-o', filtered, bam], [filtered])
        checkpoint_command(pipeline, f'gene_body_index_{modality}_{sample_id}',
                           ['samtools', 'index', filtered], [Path(str(filtered) + '.bai')])
        prefix = target / 'profile'
        raw = target / 'profile.geneBodyCoverage.txt'
        checkpoint_command(pipeline, f'gene_body_profile_{modality}_{sample_id}',
                           [*gene_body_command(coverage_only=True, workers=pipeline.threads), '-i', filtered, '-r', bed, '-l', str(minimum), '-o', prefix, '--skip-plot'], [raw], cwd=target)
        values = read_gene_body_profile(raw)
        if not all(math.isfinite(v) and v >= 0 for v in values) or not sum(values):
            raise ValueError(f'No valid coverage signal: {raw}')
        mean = statistics.mean(values)
        rows.extend({'sample_id': sample_id, 'modality': modality, 'percentile': i,
                     'raw_coverage': value, 'mean_scaled_coverage': value / mean}
                    for i, value in enumerate(values, 1))
        inputs.append({'sample_id': sample_id, 'modality': modality, 'bam_sha256': sha256_file(bam), 'audited_library_strand': strand})
    if not rows:
        raise ValueError('No primary BAMs available for gene-body coverage.')
    write_table(root / 'gene_body_profiles.tsv', ['sample_id', 'modality', 'percentile', 'raw_coverage', 'mean_scaled_coverage'], rows)
    return {'status': 'complete', 'detail': "Descriptive 5'→3' coverage bias; not transcript boundaries, sample rejection, or proof of RNA integrity.",
            'engine': version_text, 'engine_sha256': sha256_file(Path(command[-1])), 'inputs': inputs,
            'minimum_length_bp': minimum, 'eligible_features': eligible, 'excluded_features': len(audit) - eligible,
            'mapq_prefilter': pipeline.min_mapq, 'excluded_flags': 3844,
            'filters': 'Prefilter unmapped/secondary/QC-fail/duplicate/supplementary; native RSeQC/pysam pileup base-quality, overlap and depth rules remain in effect.',
            'orientation': 'Features reverse on minus strand; coverage pools read strands, not a stranded expression estimate.'}


def saturation_fractions(value: Any) -> list[float]:
    if isinstance(value, str):
        value = value.replace(';', ',').split(',')
    fractions = sorted({float(v) for v in value})
    if not fractions or len(fractions) > 20 or any(not math.isfinite(v) or not 0 < v <= 1 for v in fractions):
        raise ValueError('Saturation requires 1–20 fractions in (0, 1].')
    return sorted(set(fractions + [1.0]))


def abundance_stability(full: dict[str, float], counts: dict[str, float], pseudocount: float = .5) -> list[dict[str, Any]]:
    """Assigned-count CPM; full-depth reference is an estimate, never DE input."""
    if set(full) != set(counts):
        raise ValueError('Subsampled count IDs differ from the full-depth counted universe.')
    full_total, total = sum(full.values()), sum(counts.values())
    rows = []
    for gene_id, value in full.items():
        ref = 1e6 * value / full_total if full_total else 0.0
        cpm = 1e6 * counts[gene_id] / total if total else 0.0
        stratum = 'zero' if ref == 0 else '0–1 CPM' if ref < 1 else '1–10 CPM' if ref < 10 else '>=10 CPM'
        rows.append({'gene_id': gene_id, 'full_count': value, 'subsample_count': counts[gene_id],
                     'full_cpm': ref, 'subsample_cpm': cpm, 'stratum': stratum,
                     'absolute_cpm_error': abs(cpm - ref),
                     'absolute_log2_error': abs(math.log2((cpm + pseudocount) / (ref + pseudocount)))})
    return rows


def _saturation_sample(pipeline: Any, item) -> tuple[list, list, list, list]:
    sample, root, fractions, seed, threshold = item
    modality, sample_id, full_bam, paired, strand = sample
    rows, stability, errors, inputs = [], [], [], []
    # Fractions stay sequential; each sample receives its own bounded thread budget.
    io_threads = ['-@', str(max(0, min(4, pipeline.threads - 1)))]
    sample_root = root / modality / sample_id
    sample_root.mkdir(parents=True, exist_ok=True)
    counts_by_fraction = {}
    for fraction in fractions:
        label = (format(fraction, '.8g') if sum(format(v, '.8g') == format(fraction, '.8g') for v in fractions) == 1 else repr(fraction)).replace('.', '_')
        selected = full_bam
        if fraction < 1:
            selected = sample_root / f'fraction_{label}.bam'
            # Every fraction reads the SAME complete BAM, never another fraction.
            checkpoint_command(pipeline, f'saturation_sample_{modality}_{sample_id}_{label}',
                               ['samtools', 'view', *io_threads, '-b', '--subsample', str(fraction), '--subsample-seed', str(seed),
                                '-o', selected, full_bam], [selected])
        count_path = sample_root / f'fraction_{label}.featureCounts.tsv'
        summary = Path(str(count_path) + '.summary')
        command = pipeline._featurecounts_command(selected, count_path, strand, paired=paired, long_read=modality == 'long')
        # Recount 100% too: no unsafe assumption that a cached count used identical settings.
        checkpoint_command(pipeline, f'saturation_count_{modality}_{sample_id}_{label}', command, [count_path, summary])
        counts = parse_featurecounts_counts(count_path)
        if not counts or any(not math.isfinite(v) or v < 0 for v in counts.values()):
            raise ValueError(f'Empty/invalid saturation counts: {count_path}')
        counts_by_fraction[fraction] = counts
        mapped = sample_root / f'fraction_{label}.mapped.txt'
        checkpoint_command(pipeline, f'saturation_depth_{modality}_{sample_id}_{label}',
                           ['samtools', 'view', *io_threads, '-c', '-F', '2308', '-q', str(pipeline.min_mapq), selected], [mapped], stdout_path=mapped)
        mapped_records = int(mapped.read_text().strip())
        templates = ''
        if paired:
            depth = sample_root / f'fraction_{label}.templates.txt'
            checkpoint_command(pipeline, f'saturation_templates_{modality}_{sample_id}_{label}',
                               ['samtools', 'view', *io_threads, '-c', '-f', '65', '-F', '2316', '-q', str(pipeline.min_mapq), selected], [depth], stdout_path=depth)
            templates = int(depth.read_text().strip())
        rows.append({'sample_id': sample_id, 'modality': modality, 'fraction': fraction, 'seed': seed,
                     'mapped_primary_records': mapped_records, 'both_mapped_read1_templates': templates,
                     'assigned_count': parse_featurecounts_assigned(summary),
                     'detected_genes': sum(value >= threshold for value in counts.values()),
                     'detection_threshold_raw_count': threshold, 'strand': strand,
                     'unit': 'fragments' if paired else 'long reads' if modality == 'long' else 'reads'})
    full = counts_by_fraction[1.0]
    if not sum(full.values()):
        raise ValueError('Full-depth BAM has no assigned counts; abundance-stability reference is undefined. Raw diagnostic counts were retained.')
    for fraction, counts in counts_by_fraction.items():
        values = abundance_stability(full, counts)
        for value in values:
            value.update({'sample_id': sample_id, 'modality': modality, 'fraction': fraction})
        errors.extend(values)
        for stratum in dict.fromkeys(v['stratum'] for v in values):
            group = [v for v in values if v['stratum'] == stratum]
            stability.append({'sample_id': sample_id, 'modality': modality, 'fraction': fraction, 'stratum': stratum,
                              'genes': len(group), 'mean_absolute_cpm_error': statistics.mean(v['absolute_cpm_error'] for v in group),
                              'median_absolute_log2_error': statistics.median(v['absolute_log2_error'] for v in group)})
    inputs.append({'sample_id': sample_id, 'modality': modality, 'bam_sha256': sha256_file(full_bam), 'strand': strand,
                   'count_command_full_depth': [str(v) for v in pipeline._featurecounts_command(full_bam, sample_root / 'fraction_1.featureCounts.tsv', strand, paired=paired, long_read=modality == 'long')]})
    return rows, stability, errors, inputs


def run_saturation(pipeline: Any, root: Path, options: dict[str, Any]) -> dict[str, Any]:
    if pipeline.methods['quantification'] not in {'featurecounts', 'featurecounts_fadu_audit'}:
        return {'status': 'not_run_unsupported_count_engine', 'detail': 'This optional diagnostic reuses featureCounts only; selected primary counting engine was not changed.'}
    pipeline.runner.require_tools(['samtools', 'featureCounts'])
    fractions = saturation_fractions(options.get('saturation_fractions', [.1, .25, .5, .75, 1]))
    seed = int(options.get('saturation_seed', 47))
    threshold = float(options.get('detection_threshold', 1))
    if not 0 <= seed <= 2147483647 or not math.isfinite(threshold) or threshold <= 0:
        raise ValueError('Saturation requires a nonnegative 32-bit seed and a positive finite detection threshold.')
    rows, stability, errors, inputs = [], [], [], []
    jobs = [(sample, root, fractions, seed, threshold) for sample in samples(pipeline)]
    for sample_rows, sample_stability, sample_errors, sample_inputs in pipeline._run_light_tasks("Saturation QC", jobs, _saturation_sample):
        rows.extend(sample_rows)
        stability.extend(sample_stability)
        errors.extend(sample_errors)
        inputs.extend(sample_inputs)
    if not rows:
        raise ValueError('No primary BAMs were available for saturation QC.')
    write_table(root / 'detected_gene_rarefaction.tsv', list(rows[0]), rows)
    write_table(root / 'abundance_stability.tsv', list(stability[0]), stability)
    write_table(root / 'gene_abundance_errors.tsv', list(errors[0]), errors)
    return {'status': 'complete', 'detail': 'Depth/abundance stability diagnostic; full depth is a reference estimate, not truth or proof of sufficient DE power.',
            'seed': seed, 'fractions': fractions, 'normalization': 'CPM divided by sum of assigned gene counts; zero denominator gives 0 CPM.',
            'log2_pseudocount_cpm': .5, 'detection_threshold_raw_count': threshold,
            'sampling': 'Independent direct SAMtools subsamples of the full BAM; query-name template/pair preserving, no pre-sampling filters.',
            'depth_definition': 'MAPQ-filtered primary mapped alignments; PE template depth counts both-mapped read1 records, excluding secondary and supplementary alignments, before featureCounts assignment policies.',
            'long_read_policy': 'Single long-read/query-name sampling with existing featureCounts -L; no PE assumptions.',
            'saf_sha256': sha256_file(pipeline.saf), 'inputs': inputs}


RNA_CLASSES = ['protein_coding', 'rRNA', 'tRNA', 'sRNA_other_ncRNA', 'other_annotated']


def allocation_saf(annotation: Path, fasta: Path, destination: Path) -> set[str]:
    """Union genuine annotated classes; inherit parent/child class, never infer RNA by length."""
    lengths = fasta_lengths(fasta)
    features = read_features(annotation)
    excluded = [f for f in features if f.seqid not in lengths or f.start < 1 or f.end > lengths.get(f.seqid, 0)]
    if excluded:
        destination.parent.mkdir(parents=True, exist_ok=True)
        audit = destination.with_suffix('.excluded.tsv')
        write_table(audit, ['seqid', 'start', 'end', 'feature_type', 'identifier', 'reason'], [
            dict(seqid=f.seqid, start=f.start, end=f.end, feature_type=f.feature_type,
                 identifier=f.attributes.get('locus_tag') or f.attributes.get('gene_id') or f.attributes.get('ID', ''),
                 reason='Missing contig or outside reference bounds; topology was not inferred') for f in excluded])
        warnings.warn(f'Allocation excluded {len(excluded)} out-of-reference annotation rows. See {audit.name}.')
        features = [f for f in features if f.seqid in lengths and f.start >= 1 and f.end <= lengths[f.seqid]]
    identifiers = {}
    children: dict[str, list[int]] = defaultdict(list)
    parents: dict[int, list[str]] = {}
    explicit = {}
    usable = set()
    for i, f in enumerate(features):
        if f.seqid not in lengths or f.end > lengths[f.seqid]:
            raise ValueError('Allocation annotation/reference coordinates do not match; no intervals were invented.')
        kind = f.feature_type.lower()
        if kind in {'gene', 'cds', 'exon', 'transcript'} or 'rna' in kind:
            usable.add(i)
        identity = f.attributes.get('ID') or f.attributes.get('transcript_id') or f.attributes.get('gene_id')
        if identity:
            identifiers.setdefault(identity, []).append(i)
        ancestors = f.attributes.get('Parent', '').split(',') if f.attributes.get('Parent') else []
        if not ancestors and f.attributes.get('gene_id') and kind != 'gene':
            ancestors = [f.attributes['gene_id']]
        parents[i] = ancestors
        for parent in ancestors:
            children[parent].append(i)
        evidence = ' '.join([kind] + [f.attributes.get(k, '').lower() for k in ('gene_biotype', 'gene_type', 'biotype', 'transcript_biotype', 'ncRNA_class')])
        if 'rrna' in evidence:
            explicit[i] = 'rRNA'
        elif 'trna' in evidence:
            explicit[i] = 'tRNA'
        elif kind == 'cds' or 'protein_coding' in evidence or kind == 'mrna':
            explicit[i] = 'protein_coding'
        elif 'rna' in evidence:
            explicit[i] = 'sRNA_other_ncRNA'
    def classes(index: int, visiting: set[int]) -> set[str]:
        if index in visiting:
            return set()
        if index in explicit:
            return {explicit[index]}
        f = features[index]
        identity = f.attributes.get('ID') or f.attributes.get('gene_id') or f.attributes.get('transcript_id')
        child_indices = children.get(identity or '', [])
        result = set().union(*(classes(j, visiting | {index}) for j in child_indices)) if child_indices else set()
        if not result:
            for parent in parents[index]:
                for j in identifiers.get(parent, []):
                    result.update(classes(j, visiting | {index}))
        return result
    intervals: dict[tuple[str, str, str], list[tuple[int, int]]] = defaultdict(list)
    for i in usable:
        f = features[i]
        choices = classes(i, set())
        if len(choices) > 1:
            # A composite parent spanning different RNA classes is not an extra class feature.
            continue
        classification = next(iter(choices), 'other_annotated')
        intervals[classification, f.seqid, f.strand].append((f.start - 1, f.end))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('w', encoding='utf-8', newline='') as handle:
        handle.write('GeneID\tChr\tStart\tEnd\tStrand\n')
        for (classification, contig, strand), blocks in sorted(intervals.items()):
            for start, end in merge_intervals(blocks):
                handle.write(f'{classification}\t{contig}\t{start + 1}\t{end}\t{strand}\n')
    if not intervals:
        raise ValueError('No supported supplied annotation features for allocation QC.')
    return {key[0] for key in intervals}


def allocation_rows(counts: dict[str, float], summary: dict[str, float], available: set[str]) -> list[dict[str, Any]]:
    assigned = summary.get('Assigned', 0)
    if not math.isclose(sum(counts.values()), assigned, abs_tol=1e-6):
        raise ValueError('Allocation did not partition assignments uniquely; no percentages were reported.')
    denominator = assigned + summary.get('Unassigned_NoFeatures', 0) + summary.get('Unassigned_Ambiguity', 0)
    values = {**counts, 'intergenic': summary.get('Unassigned_NoFeatures', 0), 'ambiguous': summary.get('Unassigned_Ambiguity', 0)}
    rows = []
    for name in RNA_CLASSES + ['intergenic', 'ambiguous']:
        present = name in available or name in {'intergenic', 'ambiguous'}
        value = values.get(name, 0) if present else ''
        rows.append({'class': name, 'status': 'available' if present else 'unavailable_not_annotated', 'count': value,
                     'percent_of_eligible': 100 * value / denominator if present and denominator else '', 'eligible_denominator': denominator})
    return rows


def run_allocation(pipeline: Any, root: Path, options: dict[str, Any]) -> dict[str, Any]:
    pipeline.runner.require_tools(['featureCounts'])
    args = pipeline._tool_args('featurecounts')
    if any(a in args for a in ('-O', '-M', '--fraction', '-f', '--largestOverlap')):
        return {'status': 'not_run_incompatible_overlap_policy', 'detail': 'Allocation requires unique class-level assignment. Existing multi-overlap/multi-map/feature-level options were preserved, not overridden.'}
    saf = root / 'annotation_classes.saf'
    original = pipeline.reference_config['annotation']
    from .paths import runtime_path
    available = allocation_saf(runtime_path(original), pipeline.reference_fasta, saf)
    rows, summaries, inputs = [], [], []
    for modality, sample_id, bam, paired, strand in samples(pipeline):
        count_path = root / modality / sample_id / 'class_counts.tsv'
        count_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path = Path(str(count_path) + '.summary')
        command = pipeline._featurecounts_command(bam, count_path, strand, paired=paired, long_read=modality == 'long')
        command[command.index('-a') + 1] = saf
        checkpoint_command(pipeline, f'allocation_{modality}_{sample_id}', command, [count_path, summary_path])
        with summary_path.open(encoding='utf-8') as handle:
            records = list(csv.reader(handle, delimiter='\t'))
        summary = {record[0]: float(record[1]) for record in records[1:] if len(record) >= 2}
        if not summary or any(not math.isfinite(v) or v < 0 for v in summary.values()):
            raise ValueError('Missing/invalid allocation summary.')
        for row in allocation_rows(parse_featurecounts_counts(count_path), summary, available):
            row.update({'sample_id': sample_id, 'modality': modality, 'unit': 'fragments' if paired else 'reads', 'strand': strand})
            rows.append(row)
        for name, value in summary.items():
            summaries.append({'sample_id': sample_id, 'modality': modality, 'featureCounts_status': name, 'count': value,
                              'included_in_denominator': name in {'Assigned', 'Unassigned_NoFeatures', 'Unassigned_Ambiguity'}})
        inputs.append({'sample_id': sample_id, 'modality': modality, 'bam_sha256': sha256_file(bam), 'command': list(map(str, command))})
    if not rows:
        raise ValueError('No primary BAMs for allocation QC.')
    write_table(root / 'bacterial_allocation.tsv', list(rows[0]), rows)
    write_table(root / 'allocation_assignment_audit.tsv', list(summaries[0]), summaries)
    return {'status': 'complete', 'detail': 'Descriptive annotated RNA-class allocation; rRNA fraction is not wet-lab depletion efficiency.',
            'eligible_denominator': 'Unique class assignments + NoFeatures + Ambiguity after configured featureCounts filters; every other exclusion is retained in allocation_assignment_audit.tsv.',
            'overlap_policy': 'One class per counted unit; within-class regions unioned, between-class overlaps ambiguous; original featureCounts overlap threshold retained.',
            'mapq': pipeline.min_mapq, 'available_classes': sorted(available), 'original_annotation_sha256': sha256_file(runtime_path(original)), 'inputs': inputs}


def run_additional_qc(pipeline: Any) -> None:
    options = additional_qc_options(pipeline.options)
    if not any(options[key] for key in ('gene_body', 'saturation', 'allocation')):
        return
    if pipeline.dry_run:
        pipeline.runner._append_log('ADVANCED QC: planned only; no descriptive QC executed in dry-run mode.')
        return
    root = pipeline.ready_dir / 'qc' / 'additional'
    root.mkdir(parents=True, exist_ok=True)
    statuses = []
    actions = [('gene_body', run_gene_body), ('saturation', run_saturation), ('allocation', run_allocation)]
    for name, action in actions:
        if not options[name]:
            continue
        pipeline.runner.check_stop()
        label = {'gene_body': 'Gene-body coverage QC', 'saturation': 'Read-depth saturation QC',
                 'allocation': 'RNA feature-assignment QC'}[name]
        pipeline._emit('coverage', label + ': preparing selected samples',
                       {'gene_body': 86, 'saturation': 88, 'allocation': 90}[name])
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        inputs = [Path(getattr(pipeline, key, '') or '') for key in ('reference_fasta', 'normalized_gff')]
        try:
            required = ['geneBody_coverage.py', 'samtools'] if name == 'gene_body' else ['samtools', 'featureCounts']
            missing = [tool for tool in required if not (gene_body_command() if tool == 'geneBody_coverage.py' else shutil.which(tool))]
            absent = [str(path) for path in inputs if not path.is_file()]
            if missing:
                result = {'status': 'not_run_dependency_unavailable', 'detail': 'Required QC tools unavailable: ' + ', '.join(missing)}
            elif absent or not getattr(pipeline, 'primary_bams', {}):
                result = {'status': 'not_run_inputs_unavailable', 'detail': 'Reference/eligible annotation/primary BAMs unavailable: ' + ', '.join(absent)}
            else:
                result = action(pipeline, directory, options)
            if result['status'] != 'complete' and options.get('fail_on_error', False):
                raise RuntimeError(result['detail'])
            if result['status'] == 'complete':
                render_qc_figures(directory, name)
        except PipelineStopped:
            raise
        except Exception as exc:
            result = {'status': 'failed_optional_qc', 'detail': str(exc)}
            if options.get('fail_on_error', False):
                raise
        result.update({'analysis': name, 'reference_sha256': sha256_file(inputs[0]) if inputs[0].is_file() else '',
                       'annotation_sha256': sha256_file(inputs[1]) if inputs[1].is_file() else ''})
        (directory / 'metadata.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        statuses.append(result)
        pipeline.runner._append_log(f"OPTIONAL QC {name}: {result['status']} — {result['detail']}")
        if result['status'] != 'complete':
            pipeline.warnings.append(f"Optional {name}: {result['status']} — {result['detail']}")
    write_table(root / 'additional_qc_status.tsv', ['analysis', 'status', 'detail'], statuses)
    status_html = '<table><tr><th>Optional QC</th><th>Status</th><th>Interpretation</th></tr>' + ''.join(
        '<tr>' + ''.join('<td>' + html.escape(str(r[k])) + '</td>' for k in ('analysis', 'status', 'detail')) + '</tr>' for r in statuses) + '</table>'
    (root / 'additional_qc_status_mqc.json').write_text(json.dumps({'id': 'bra_additional_qc_status', 'section_name': 'Optional bacterial QC status',
                                                                 'plot_type': 'html', 'data': status_html}, indent=2), encoding='utf-8')
    pipeline.outputs.extend(path for path in root.rglob('*') if path.is_file())


def render_qc_figures(root: Path, analysis: str) -> None:
    """Add source-backed figures/custom content to the existing QC dashboard."""
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib import pyplot as plt

    if analysis == 'gene_body':
        jobs = [('gene_body_profiles.tsv', 'percentile', 'mean_scaled_coverage', 'Descriptive gene-body coverage bias', "Gene-body percentile (5′→3′)", 'Coverage / sample mean')]
    elif analysis == 'saturation':
        jobs = [('detected_gene_rarefaction.tsv', 'fraction', 'detected_genes', 'Detected-gene rarefaction', 'Requested depth fraction', 'Detected genes (configured raw-count threshold)'),
                ('abundance_stability.tsv', 'fraction', 'median_absolute_log2_error', 'Abundance stability versus full-depth reference', 'Requested depth fraction', 'Median absolute log2 CPM error (+0.5 CPM)')]
    else:
        jobs = [('bacterial_allocation.tsv', 'class', 'percent_of_eligible', 'Bacterial allocation (unannotated classes unavailable)', 'Annotated RNA class', '% of explicit eligible denominator')]
    for filename, xfield, yfield, title, xlab, ylab in jobs:
        with (root / filename).open(encoding='utf-8') as handle:
            rows = list(csv.DictReader(handle, delimiter='\t'))
        data: dict[str, Any] = defaultdict(dict if analysis == 'allocation' else list)
        for row in rows:
            if row[yfield] == '':
                continue
            label = f"{row['sample_id']} · {row['modality']}"
            if 'stratum' in row:
                label += f" · {row['stratum']}"
            if analysis == 'allocation':
                data[label][row[xfield]] = float(row[yfield])
            else:
                data[label].append([float(row[xfield]), float(row[yfield])])
        if not data:
            raise ValueError(f'No numerical data for optional {title}; no empty success figure was made.')
        figure, axis = plt.subplots(figsize=(9, 5))
        try:
            if analysis == 'allocation':
                labels = list(data)
                bottom = [0.0] * len(labels)
                for category in RNA_CLASSES + ['intergenic', 'ambiguous']:
                    if not any(category in d for d in data.values()):
                        continue
                    values = [data[label].get(category, 0) for label in labels]
                    axis.bar(labels, values, bottom=bottom, label=category)
                    bottom = [a + b for a, b in zip(bottom, values)]
                axis.tick_params(axis='x', labelrotation=30)
            else:
                for label, points in data.items():
                    points.sort(key=lambda p: p[0])
                    axis.plot([p[0] for p in points], [p[1] for p in points], label=label)
            axis.set(title=title, xlabel=xlab, ylabel=ylab)
            axis.legend(fontsize=7, loc='best')
            figure.tight_layout()
            figure.savefig(root / filename.replace('.tsv', '.svg'))
        finally:
            plt.close(figure)
        if analysis == 'gene_body':
            # Native min-max normalization is undefined for flat profiles. Keep
            # their raw counts and show the already defined mean-scaled curve.
            flat = {}
            raw_profiles = defaultdict(list)
            for row in rows:
                raw_profiles[f"{row['sample_id']} · {row['modality']}"].append(float(row['raw_coverage']))
            for label, points in data.items():
                selected = raw_profiles[label]
                if selected and min(selected) == max(selected) and selected[0] > 0:
                    flat[label] = {point[0]: point[1] for point in points}
            if flat:
                (root / 'flat_gene_body_profiles_mqc.json').write_text(json.dumps({
                    'id': 'bra_flat_gene_body', 'section_name': 'Flat gene-body coverage',
                    'description': 'Raw profiles are retained. Min–max normalization and skewness are undefined for a flat profile; coverage / sample mean is shown.',
                    'plot_type': 'linegraph', 'pconfig': {'id': 'bra_flat_gene_body',
                    'title': 'Flat gene-body coverage', 'xlab': xlab, 'ylab': ylab},
                    'data': flat}, indent=2), encoding='utf-8')
        if analysis != 'gene_body':  # RSeQC's native MultiQC module consumes its original numeric profiles.
            identifier = 'bra_' + filename.removesuffix('.tsv')
            (root / filename.replace('.tsv', '_mqc.json')).write_text(json.dumps({
                'id': identifier, 'section_name': title, 'plot_type': 'bargraph' if analysis == 'allocation' else 'linegraph',
                'pconfig': {'id': identifier, 'title': title, 'xlab': xlab, 'ylab': ylab}, 'data': data}, indent=2), encoding='utf-8')


def gene_body_multiqc_args(ready_dir: Path) -> list[str]:
    """Exclude only undefined flat curves from native min-max MultiQC parsing.

    Original profiles remain saved; non-flat profiles keep native RSeQC parsing.
    MultiQC 1.35 applies path ignores to directories, so use the exact native
    profile directory rather than a filename or a broad sample-name ignore.
    Positive flat profiles have a separate mean-scaled custom-content figure.
    """
    result = []
    root = ready_dir / 'qc' / 'additional' / 'gene_body'
    for path in sorted(root.glob('*/*/profile.geneBodyCoverage.txt')):
        try:
            values = read_gene_body_profile(path)
            if min(values) == max(values):
                result.extend(['--ignore', '*/' + glob.escape(path.parent.relative_to(ready_dir).as_posix())])
        except (OSError, ValueError, UnicodeError, csv.Error) as exc:
            warnings.warn(f"Malformed or unreadable gene-body profile excluded from MultiQC: {path}: {exc}", RuntimeWarning)
            result.extend(['--ignore', '*/' + glob.escape(path.parent.relative_to(ready_dir).as_posix())])
    return result
