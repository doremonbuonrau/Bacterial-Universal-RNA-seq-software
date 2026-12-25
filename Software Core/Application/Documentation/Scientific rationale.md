# Scientific rationale and pipeline comparison

## Bacterial design

This workflow treats a bacterial genome as unspliced. Bowtie2 initially uses sensitive end-to-end behavior with guided preset/mode selection; BWA-MEM2 provides an independent alignment audit; HISAT2 keeps splicing and soft clipping disabled. Long reads use Minimap2 platform presets without a splice preset; Winnowmap2 provides a repeat-placement audit. The Methods page exposes named, validated guided options and effective-command previews, not unrestricted free-form arguments. Workflow-owned inputs/outputs and bacterial safeguards remain protected.

PCR duplicates are not removed by default. In RNA-seq, duplicate reads may reflect genuine highly expressed molecules, so removing them can distort abundance. Secondary alignments remain in the BAM for evidence preservation, while primary gene counting and coverage explicitly exclude secondary/supplementary mappings and apply the selected MAPQ threshold.

## Strand-specific short-read methodology

Separate wet-lab library preparation from computational settings. This explains the application's choices; it is not a bundled sequencing-company protocol or proof of a sample's library orientation.

| Methodological element | Software treatment |
|---|---|
| fastp Q20 cleaning | retained, with raw and cleaned FastQC plus MultiQC |
| Bowtie2 | sensitive end-to-end initial setting with validated preset/mode options |
| dUTP strand specificity | reverse-stranded default plus a per-sample forward/reverse count audit |
| HTSeq | available for reproduction, but featureCounts is the primary modern count export |
| FPKM | not used as later DE significance input; raw integer counts are exported |
| advanced analyses | Processing exports handoff files; separate DE/Functional modules run downstream analyses when explicitly selected |

Wet-lab actions such as RNA integrity measurement, rRNA depletion, library construction, and sequencing cannot be performed or verified by this software. Their records should accompany the sample metadata.

## nf-core/rnaseq assessment

[nf-core/rnaseq](https://github.com/nf-core/rnaseq) is a strong, reproducible Nextflow pipeline and a valuable engineering reference. It is not used wholesale here because its standard choices and reporting are mainly designed around conventional reference-based, predominantly eukaryotic short-read RNA-seq. The bacterial application needs explicit unspliced alignment, prokaryotic annotation normalization, bacterial overlap auditing, direct strand handoff, long-read support, and a Windows-first guided interface.

Concepts deliberately learned from nf-core include strict sample-sheet validation, immutable inputs, technical-replicate grouping, strand cross-checking, MultiQC aggregation, resumability, software-version capture, consistent result folders, and the ability to continue from BAM evidence. This is design context, not a new benchmark of the current upstream pipeline or a claim of equivalent implementations.

## AI and machine learning

AI is selected only where it has a validated direct role. [Oxford Nanopore Dorado](https://github.com/nanoporetech/dorado) uses neural models to decode POD5 electrical signal; SUP is the accuracy-first option and HAC is the lower-compute alternative. It is optional because it applies only when raw ONT signal is available.

Fastp, Bowtie2, BWA-MEM2, HISAT2, Minimap2, Winnowmap2, featureCounts, FADU, NanoPlot, LongQC, deepTools, and SAMtools are algorithmic bioinformatics tools, not AI. Adding a generic neural component to bacterial alignment would not improve accuracy without a validated task-specific model.

## GUI ↔ manual ↔ source

The [Processing handbook](RNA-seq%20Processing%20Guide.html) pairs GUI steps with actual command plans, inputs and outputs. [Manual workflows](Manual%20workflows/README.html) identifies CORE-ONLY calculations and unverified full-pipeline parity. The [annotation normalizer](../App/backend/rnaseq_suite/annotation.py) and [configuration](../App/backend/rnaseq_suite/config.py) are actual reference/parameter sources. Retain emitted commands, hashes, annotation decisions, library orientation and versions rather than substituting generic aligner commands.

DE uses raw counts, not TPM/FPKM. Functional enrichment needs a selected set, tested background and documented ID mapping. See the [DE handbook](../Modules/Differential%20Expression/Documentation/Instructions.html) and [Functional handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html). [Bundled summaries are not original upstream manuals](Official%20documentation%20availability.html).

## Primary method references

- [Bowtie2 manual](https://bowtie-bio.sourceforge.net/bowtie2/manual.shtml)
- [Minimap2](https://github.com/lh3/minimap2)
- [Winnowmap2](https://github.com/marbl/Winnowmap)
- [fastp](https://github.com/OpenGene/fastp)
- [Cutadapt guide](https://cutadapt.readthedocs.io/en/stable/guide.html)
- [featureCounts](https://subread.sourceforge.net/featureCounts.html)
- [FADU](https://github.com/IGS/FADU)
- [NanoPlot](https://github.com/wdecoster/NanoPlot)
- [LongQC](https://github.com/yfukasawa/LongQC)
- [deepTools bamCoverage](https://deeptools.readthedocs.io/en/latest/content/tools/bamCoverage.html)
- [Dorado models](https://software-docs.nanoporetech.com/dorado/latest/models/models/)
