# Co-expression and Networks legacy entry

This launcher now opens the combined **Functional Enrichment and Co-expression Networks** workflow. Co-expression no longer requests a second input scan, output folder, environment check, or analysis run. Its required normalized expression matrix and sample metadata appear once in section 1 of the combined GUI.

The combined run prepares annotation once, executes enrichment and the selected CEMiTool, WGCNA, or GENIE3 method, and writes one workbook plus one interactive report containing both result modules.

## GUI ↔ manual counterpart

Follow the [network handbook](Documentation/Instructions.html) or [combined Functional handbook](../GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html). The current combined action is **Run all analyses**. Supply genes-by-samples normalized expression and metadata with exactly matching sample IDs; a DE results table is not sample-level expression. Log2(x+1) applies to nonnegative normalized counts/CPM, not already transformed VST/rlog/voom/logCPM/z-scores. Below 15 independent samples inference is exploratory; at least 20 is preferable. Technical runs do not add biological independence.

The [native network recipe](../../Documentation/Manual%20workflows/network_core.R) supports WGCNA, CEMiTool and GENIE3 with declared CORE-ONLY scope:

**Linux / Bash**

```bash
Rscript "/path/to/Application/Documentation/Manual workflows/network_core.R" \
  "/path/to/normalized-expression.tsv" "/path/to/sample-metadata.tsv" wgcna "/path/to/new-manual-network"
```

The method name must match the handbook and output must be new. This tutorial requires at least 20 sample columns even though the GUI has an exploratory small-sample route. The fictional 24-sample recipe smoke is not experimental validation or complete network/trait/report parity; a valid CEMiTool zero-module result must remain empty. GENIE3 predicts directed candidates, not causal regulation.

Source: [network_gui.ps1](App/network_gui.ps1) routes this legacy entry to the shared application; [network_analysis.R](../Shared%20Downstream%20Components/R/network_analysis.R) performs the actual transformation/method calculations. [Manual availability](../../Documentation/Official%20documentation%20availability.html) lists authored summaries versus upstream help.
