# Differential Expression

This is the dedicated DE view in the Windows/WSL suite, using shared R/Python, environment and plotting components under `Modules/Shared Downstream Components`. Its instructions, result controls and logs remain separate from the combined Functional workflow.

The selected parent output location receives an engine-named analysis folder containing one formatted Excel workbook, one unified offline interactive report, and grouped `Figures`, `BedGraph`, and `Intermediate files` folders when applicable. The report includes sample-distribution QC, correlation and hierarchical clustering, 2D/3D PCA, source-of-variation, p-value, gene-rank, top-variable-gene, and single-gene analyses. Multi-contrast runs add UpSet, a two-/three-contrast Venn view, and fold-change-comparison analyses; designs with at least three condition levels add fuzzy expression-pattern clusters. All source tables are workbook sheets, and gene-bearing plot marks link to the spreadsheet.

After workbook verification, the DE result root contains all handoff files needed by Functional Enrichment and Co-expression Networks, Pathway Database Analysis, and STRING Protein Associations. The combined functional-analysis GUI scans the DE result once and loads its enrichment table, normalized expression matrix, sample metadata, universe, and retained reference/identifier support together. The original compact handoff/provenance tables remain grouped under `Intermediate files`. When a 1-based inclusive gene-coordinate table is supplied, the module also exports a signed log2-fold-change bedGraph for IGV and includes its auditable mapping in the workbook.

Use **Guided package options...** to browse documented DESeq2, edgeR, or limma-voom arguments. Check **Use**, then set Boolean options with checkboxes, fixed choices with drop-downs, and numeric or list values with validated fields. Workflow-owned data, design, contrast, and completeness arguments are protected; every effective function call and override is retained in the persistent run log. Unlisted free-form arguments are intentionally not exposed; only documented guided options can be changed.

## GUI ↔ manual route

Open [Instructions](Documentation/Instructions.html). Use latest RNA-seq result, Scan RNA Processing folder or Manual Excel input. Provide unique gene rows of nonnegative raw integer counts and matching sample metadata, at least three independent biological replicates per compared group, a new result parent and a full-rank condition/optional-batch design. CPM/TPM/FPKM/log values are not raw count inputs; Processing is not required when valid external counts are already available.

The [manual recipe index](../../Documentation/Manual%20workflows/README.html) provides independently executable edgeR QL, DESeq2 and limma-voom R cores. Their four output tables matched the tested one-contrast/no-batch/default-normal-shrinkage backend fixture. That narrow evidence does not certify arbitrary advanced options or reproduce all diagnostics/workbook/linkage/export.

**Linux / Bash**

```bash
Rscript "/path/to/Application/Documentation/Manual workflows/de_core.R" \
  "/path/to/raw-counts.tsv" "/path/to/sample-metadata.tsv" edger "/path/to/new-manual-de"
```

Choose edger, deseq2 or limma-voom as documented; the output folder must not exist. This tutorial uses the fixed Control/Treatment contrast and no batch/overrides; it is not a general replacement for arbitrary GUI designs. Read the handbook for actual filtering/normalization/model calls and the test-minus-reference log2FC sign. Source: [de_analysis.R](../Shared%20Downstream%20Components/R/de_analysis.R), [manual_input_workbook.py](../Shared%20Downstream%20Components/Python/manual_input_workbook.py), [shared GUI](../Shared%20Downstream%20Components/App/downstream_gui.ps1). [Official manual availability](../../Documentation/Official%20documentation%20availability.html) separates authored summaries from installed help and upstream manuals.
