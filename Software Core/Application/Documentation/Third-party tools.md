# Third-party tools and installation policy

The Portable edition carries its tested runtime and scientific tools inside the package; the original Polished WSL edition installs them into external environments. The core installer resolves packages from conda-forge and Bioconda when that edition is used. Optional source tools install only when selected. Vendored web assets such as SwissBioPics are identified separately below.

| Tool family | Role | Installation |
|---|---|---|
| FastQC, fastp, Cutadapt, MultiQC | short-read QC/cleaning/reporting | core Conda environment |
| Bowtie2, BWA-MEM2, HISAT2 | selectable short-read bacterial alignment | core Conda environment |
| SAMtools | BAM sort, merge, index, validation, statistics | core Conda environment |
| Minimap2, Winnowmap2, meryl | long-read mapping and repeat audit | core Conda environment |
| NanoPlot, Chopper | long-read QC and optional filtering | core Conda environment |
| featureCounts/Subread, HTSeq | raw count preparation and strand audit | core Conda environment |
| deepTools bamCoverage | BigWig/bedGraph coverage | core Conda environment |
| FADU + Julia | optional prokaryotic overlap audit | explicit optional installer from [IGS/FADU](https://github.com/IGS/FADU) |
| LongQC | optional reference-free long-read diagnostic | explicit optional installer from [yfukasawa/LongQC](https://github.com/yfukasawa/LongQC) |
| Dorado | optional ONT neural basecalling | user-selected official build from [nanoporetech/dorado](https://github.com/nanoporetech/dorado) |

Each project exports resolved executable paths, version text, executable SHA-256, and one bounded record per installed Conda package. The package record includes version, build, channel, license, dependencies, binary/upstream URLs, package hash, and SHA-256 of the complete original Conda metadata record when available. Conda `files` and `paths_data.paths` arrays are not printed because they are installation file inventories rather than source code or generated analysis code; excluding them prevents hundreds of thousands of irrelevant log lines without weakening package identity. Consult the upstream project for the citation, supported platforms, and current release notes before publication or regulated use.

The Methods page provides **Guided tool options**, workflow-owned inputs, **Use** checkboxes, validated values, effective-argument previews and locally authored offline reference summaries. These are not the publisher's original manuals. Bowtie2 preset/mode are configured on its alignment page; free-form flags are not exposed. Structured settings and exact commands remain in provenance logs.


## Downstream analysis environment

Portable includes the shared `prok-rnaseq-downstream` environment for DE and Functional analyses. Opening a module does not install it or start a calculation. **Check bundled runtime** verifies readiness; **Package updates** prepares compatible maintenance separately.

| Tool family | Role | Installation |
|---|---|---|
| edgeR, DESeq2, limma-voom | replicated count-based differential expression | downstream Conda environment |
| clusterProfiler | custom over-representation analysis and result framework | downstream Conda environment |
| GOSemSim | GO-term, gene and gene-cluster semantic similarity from custom bacterial GENE/GO/ONTOLOGY mappings | downstream Conda environment |
| gson | local, auditable gene-set snapshots consumed by clusterProfiler ORA/GSEA | downstream Conda environment |
| fgsea | ranked gene-set enrichment | downstream Conda environment |
| topGO | GO topology-aware enrichment | downstream Conda environment |
| enrichit | optional NSEA with whole-pipeline permutations | qualified version-matched enrichment library |
| MeSH ORA / GSEA | optional enrichment against validated gene-to-MeSH literature mappings | retained mappings and the existing ORA/GSEA engines |
| CEMiTool | automated co-expression modules | downstream Conda environment |
| WGCNA | advanced weighted co-expression modules and module-trait analysis | downstream Conda environment |
| GENIE3 | directed regulator-target prediction | downstream Conda environment |
| pandas, NumPy, SciPy, Plotly, NetworkX | table handling, sparse graph layout, and local interactive visualization | downstream Conda environment |
| CairoSVG, Pillow | PDF, PNG, JPEG, and TIFF publication export from browser-generated SVG | downstream Conda environment |
| SwissBioPics visualizer 0.0.29 | official GO-aware bacterial cellular-component visualization | exact JavaScript package vendored under `Application/App/assets/SwissBioPics`; component code ISC, artwork CC BY 4.0 |

The suite does not bundle remote pathway databases. For non-model bacteria, users supply a compatible gene-to-term table or GMT file and retain responsibility for its source, version, identifier mapping, and licensing.

## GUI ↔ manual: verify, then install deliberately

Use **Check bundled runtime** and **Runtime information** in Portable. Follow [Package updates](Package%20Updates.html) for compatible maintenance or [Update from ZIP](Local%20Updates.html) for a qualified release. Optional GO binary-cut rendering needs simplifyEnrichment/ComplexHeatmap; a missing renderer skips that view without invalidating completed enrichment. The [downstream specification](../Modules/Shared%20Downstream%20Components/App/environment-downstream.yml) describes the managed R/Python dependencies.
