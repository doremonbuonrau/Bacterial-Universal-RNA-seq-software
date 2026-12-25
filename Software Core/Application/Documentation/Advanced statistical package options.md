# Guided statistical package options

Differential Expression and the combined functional-analysis workspace provide **Guided package options...** for documented package and database-API arguments.

## Supported packages

Differential Expression uses guided options for DESeq2, edgeR, and limma-voom. GO/Enrichment uses clusterProfiler, GOSemSim, fgsea, and topGO. Network analysis uses WGCNA, CEMiTool, and GENIE3. The combined workspace also retains dedicated KEGG and STRING pages: KEGG accepts an organism code, while STRING accepts its numeric taxonomy ID, physical/functional network type, 0–1000 required score, added-partner count, and an optional verified identifier-alias table.

## Offline manuals

Every package-function page has **Open offline manual**. These bundled HTML pages are **application-written quick references**, not untouched full upstream manuals. They list the functions used by this application, GUI arguments/defaults, protected workflow arguments and online official sources. [Original manual availability](Official%20documentation%20availability.html) distinguishes installed R help/vignettes from vendor documents shipped in the product. Internet is required for links to upstream websites, not for reading the local summaries.

## Guided-only policy

Free-form unlisted JSON or R arguments are intentionally not exposed. Only the named, documented arguments shown in the guided table can be overridden. Data objects, designs, contrasts, gene sets, mappings, fitted objects, and other workflow-owned arguments remain protected.

The run log still records the effective package/API calls and selected overrides for reproducibility.

## DESeq2 diagnostic LFC shrinkage

The main statistical-design panel offers `apeglm`, `ashr`, `normal` and `none` only for DESeq2. Existing configurations without the setting retain `normal`. `apeglm` is preferred when installed and the requested contrast is a verified fitted coefficient; arbitrary or unsupported coefficients are explicitly unavailable, never silently substituted. `apeglm` and `ashr` are optional packages compatible with the installed DESeq2/Bioconductor release, not new mandatory environment dependencies. The environment check reports their installed versions or absence. No package is installed during analysis.

Shrinkage never changes native fold changes, SE, tests, p/FDR or significant-gene sets. When available, Original/Shrunken display controls switch Volcano, MA, LFC Histogram and ranked-plot LFC colors; ranks still use the native signed statistic. Cutoff guides on a shrunken display are descriptive, not a new hypothesis test. Linked data/workbooks retain both `log2FoldChange` and the compatible `shrunkenLog2FoldChange` / `log2FoldChange_shrunken` aliases. Per-contrast summary and main-log provenance record requested/actual method, coefficient, package versions, status and reason.

## Optional GO binary-cut rendering

The cached-score visualization follows GO applicability automatically. There is no separate binary-cut checkbox. Similarity metric, adjusted-P cutoff and maximum terms per ontology are compact visible controls directly below Signed GSEA rank; they are greyed out when GO is inapplicable. Non-GO modes skip it unless expanded GO annotation is selected. Wang,200 terms/ontology (maximum500), and adjusted P≤.05 remain the defaults. New Functional runs default to Directional ORA with ranked GSEA alongside it; imported method selections are preserved. Missing inputs/packages are an optional skip, not a failed analysis. Identical certified inputs/options/renderer/exports reuse the prior visualization without repeating clustering.

Use **Check bundled runtime** in DE or Functional to check the installed tools. **Runtime information** shows the selected runtime. Use [Package updates](Package%20Updates.html) for compatible maintenance and [Update from ZIP](Local%20Updates.html) for a qualified application/runtime release. Portable supplies the shared downstream environment; no WSL installation or GO-specific installer is needed.

A missing optional renderer skips that view while supported analyses continue. Report generation never installs packages. The bundled R/Bioconductor versions and optional library overlays must remain compatible; an unrestricted R or scientific-package upgrade is not a repair procedure.

**Retry cached result** is a visualization-only action and remains separate from package maintenance. Retry selects the completed Functional/combined configuration, verifies available recorded cached-input SHA-256 hashes, retains its metric/cutoff/limit/seed, and writes a timestamped **Visualization retries** subfolder with its own workbook and interactive report. Original outputs are never overwritten. It uses cached GOSemSim scores and never runs enrichment or semantic similarity. Detailed provenance is collapsed; ontology counts and package guidance remain visible.

## Current single-gene visualization

The visible default is the in-plot pinched callout-box design, not a separate summary rail/table. Metric/value panels are placed beside their condition box, with pointers facing the associated geometry. The current implementation shows Max, Q3, Median, Mean ± sample SD, Q1 and Min without adding Treatment/Control prefixes to the statistic text. Automatic information ON preserves the panels during hover; OFF restores the intended nonpersistent behavior. Placement uses plot/paper geometry without changing the scientific y scale. See `interactive_plots.py::showSingleGeneStatistics`; do not infer a different scientific design from older screenshots.

## GUI ↔ independently executable package calls

Use the [DE handbook](../Modules/Differential%20Expression/Documentation/Instructions.html), [Functional handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html) and [network handbook](../Modules/Co-expression%20and%20Networks/Documentation/Instructions.html) for actual argument/data transformations and source links. The [manual recipe index](Manual%20workflows/README.html) provides native R programs with new-output guards. These are CORE-ONLY; default-design parity/smoke checks do not validate arbitrary guided overrides.

The actual shared `R/common.R::call_with_advanced_options` merges allowed named arguments, rejects protected data/design fields and records the effective call. Do not copy a textbook default into a saved configuration and assume it matches the GUI. Use the run's own effective options and package/session versions; package updates can change results. Reading documentation does not install or repair packages.
