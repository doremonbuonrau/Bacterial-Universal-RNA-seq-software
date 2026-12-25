# Advanced bacterial RNA Processing QC

The Processing methods page has a collapsible **Advanced QC** section. All
three actions default **ON when applicable** for new projects and missing legacy flags;
explicit saved false values (including string `false`) remain off. The section
starts collapsed, with individual opt-outs and numeric settings inside it.
Independent-depth rarefaction adds sampling/recounting time; existing valid
checkpoints remain reusable. Missing tools or inputs produce per-action
unavailable status, not a core processing failure. Disabling all three leaves the normal BAM,
counting, normalization and downstream statistical paths unchanged. These
diagnostics never replace the raw count matrix or feed normalized values into DE.

## Gene-body coverage

**What it shows.** Read coverage across 100 relative positions along annotated genes, from the 5′ end to the 3′ end.

**What to learn.** Compare sample profiles for uneven coverage or end bias. The curve is descriptive QC; it does not by itself establish RNA degradation or transcript boundaries.

**Effect on other results.** These QC values do not replace the raw count matrix or enter DE, enrichment or module–trait calculations. A QC-curve difference alone does not demonstrate a change in those results; compare their saved tables separately.

**Reproducibility.** Native depth-limited pileup can depend on the order of tied alignments. Exact historical equality requires the original BAM and matching settings; do not assume that a small difference proves or disproves agreement elsewhere.


Uses optional RSeQC **5.0.5**, the current normalized counted-gene annotation,
and the primary BAMs. BED12 conversion uses 1-based inclusive GFF to 0-based
half-open blocks, groups multipart rows by stable counted ID, unions overlapping
blocks, retains genuine gaps and minus strand, and never adds parent/CDS genes.
Unknown strands, reference mismatches, short features, and multipart features
touching both ends of a circular contig are excluded with explicit reasons.
Out-of-bounds origin features are never flattened into a contiguous interval.

RSeQC requires at least **100 bp**. The configurable default is 100 bp, appropriate
for many bacterial coding genes but explicitly excludes shorter annotated RNAs.
This is a descriptive 5′→3′ coverage-bias profile, not validated transcript
boundaries, automatic sample rejection, or proof of RNA integrity.

Before RSeQC, SAMtools applies the Processing MAPQ cutoff and excludes flags
3844 (unmapped, secondary, QC-fail, duplicate, supplementary). Native RSeQC/pysam
pileup base-quality, mate-overlap and depth behavior remains in effect; coverage
pools read strands and reverses the profile for minus-strand features. It is not
a stranded expression estimate. Raw coverage and mean-scaled profiles are kept.
The installed script version/checksum and input/reference hashes are recorded.

RSeQC is optional; its availability must be checked on the actual runtime. The
absence path reports unavailable instead of claiming a successful profile.
The manual command below does not establish successful installation/execution.
Select Gene-body coverage and use the existing **Install optional tools** button
to install *only* pinned RSeQC, or run in the configured WSL distribution:

**Linux / Bash**

```bash
bash 'Application/App/environment/install_optional_tools.sh' --additional-qc-only
```

The environment checker reports optional availability without making ordinary
Processing/DE startup fail. No tool is installed automatically during analysis.
See [RSeQC's official documentation](https://rseqc.sourceforge.net/) and
[the upstream gene-body implementation](https://github.com/liguowang/RSeQC/blob/master/scripts/geneBody_coverage.py)
for the native minimum length and filtering behavior.

## Detected-gene rarefaction and abundance stability

Only runs when primary counting is featureCounts (including its optional FADU
audit mode). Other counting engines are reported as unsupported, not silently
replaced. Every fraction is sampled directly from the **same full BAM**, with a
recorded integer seed. No fraction is derived from a preceding subsample.
SAMtools keeps query-name templates/pairs together. Using the same seed across
fractions generally produces nested selections, not statistically independent
replicate samples. Defaults are 0.1, 0.25, 0.5, 0.75 and 1.0; 100% is always
included and recounted to avoid unsafe cached-count reuse.

The existing featureCounts command is reused exactly: SAF, audited strand,
MAPQ, read/fragment policy, long-read `-L`, overlap options and protected tool
arguments. Short paired libraries count fragments; SE and long-read data retain
their existing read-count policies. Sampling itself has no extra filters.

Numeric output records requested fraction, retained primary mapped alignments,
both-mapped read1 templates for PE, assigned counts and detected genes. The
template depth is a pre-assignment count, not the featureCounts eligible
denominator. Detection defaults to raw count ≥1 and is configurable.

Abundance is CPM divided by the sum of assigned gene counts (zero library sum
gives zero CPM). Log2 errors use +0.5 CPM; full-depth strata are zero, 0–1 CPM,
1–10 CPM and ≥10 CPM. Per-gene errors and stratum summaries are retained.
Full depth is a reference estimate, not truth or proof of sufficient DE power.
Commands, seed, fractions, inputs and reference/SAF hashes are recorded. Existing
job stop handling and checkpoints cover every subsampling/counting command.

See the [official SAMtools subsampling contract](https://www.htslib.org/doc/samtools-view.html#OPTIONS).

## RNA-class / intergenic allocation

Uses the supplied annotation's feature types, biotypes and parent relationships;
never infers sRNA from length. Within-class regions are unioned. Cross-class
overlaps remain ambiguous. A composite parent spanning different classes is
not counted as another broad feature. Native class counts use the current
featureCounts MAPQ, audited strand and read/fragment policies. Multi-assignment,
feature-level or largest-overlap expert policies are reported as incompatible,
not overridden.

Classes are protein coding, rRNA, tRNA, annotated sRNA/other ncRNA, other
annotated features, intergenic and ambiguous. Missing annotation classes are
**unavailable / not annotated**, not zero. The explicit eligible denominator is
Assigned + Unassigned_NoFeatures + Unassigned_Ambiguity after featureCounts
filters; every other exclusion stays visible in the assignment-audit table.
Counts must partition the denominator uniquely before percentages are reported.
Annotated rRNA allocation is not a measurement of wet-lab rRNA depletion.

## Output, failure and configuration

Outputs start under `analysis_ready/qc/additional/`; existing finalization moves
them with detailed QC into the current final `intermediate/QC/additional/` layout. Source tables,
metadata, figures and per-command checkpoints remain available. The current
workbook receives additional QC sheets; the current QC HTML includes the new
section. Native MultiQC RSeQC parsing is used for gene-body source profiles;
rarefaction, stability, allocation and status use documented custom content.
See [MultiQC custom content](https://docs.seqera.io/multiqc/custom_content).

Failures or missing dependencies produce visible status/warnings, never an empty
success. Ordinary processing continues without deleting BAMs/counts. The JSON-only
`fail_on_error: true` option explicitly requests a fatal optional-QC failure.

**JSON configuration**

```json
"additional_qc": {
  "gene_body": false,
  "saturation": false,
  "allocation": false,
  "gene_body_min_length": 100,
  "saturation_fractions": [0.1, 0.25, 0.5, 0.75, 1.0],
  "saturation_seed": 47,
  "detection_threshold": 1,
  "fail_on_error": false
}
```

This object belongs inside the existing `options` object. Fractions use decimal
points, not percentages. No new gene prediction, enrichment, annotation search,
or expensive full-data pipeline is required for the focused validation fixtures.

A full-depth diagnostic recount with zero assigned counts is an explicit QC
failure, not a valid all-zero stability curve. Raw diagnostic counts are retained
to help resolve strand/annotation mismatches; normal processing counts are untouched.

## GUI ↔ manual diagnostic counterpart

GUI: expand Advanced QC, review the three independent opt-outs, detection
threshold and recorded fractions/seed. The parent Processing workflow supplies
the counted annotation, BAM family, strand and exact featureCounts policy.

The current sampling core reads the same full BAM at every fraction:

**Linux / Bash**

```bash
set -Eeuo pipefail
mkdir "/path/to/new-rarefaction-demo"
samtools view -b --subsample 0.25 --subsample-seed 47 \
  -o "/path/to/new-rarefaction-demo/fraction_0_25.bam" "/path/to/full-primary.bam"
```

CORE-ONLY command-construction example, not independently executed here. Do not
replace full-primary.bam with an earlier fraction. Recount using the original
run's exact SAF/MAPQ/strand/read-or-fragment command in a new folder; a generic
featureCounts invocation would not prove equivalence. The [Processing handbook](RNA-seq%20Processing%20Guide.html#commands)
describes those protected flags. Sampling/recounting can be costly and is not
required to read an existing diagnostic.

Gene-body and allocation calculations depend on pipeline-managed coordinates
and exclusion policies; use their recorded commands and input checksums rather
than inventing a standalone replacement. Source: [additional_qc.py](../App/backend/rnaseq_suite/additional_qc.py),
`run_gene_body`, `run_saturation`, `run_allocation`, `run_additional_qc` and
[pipeline.py](../App/backend/rnaseq_suite/pipeline.py) `_featurecounts_command`.
