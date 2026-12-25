# Functional Enrichment and Co-expression Networks

This is one coordinated analysis module in the stable Windows/WSL suite. One scan loads the differential-expression result, normalized expression matrix, sample metadata, optional regulator list, mapping and tested universe. One shared annotation stage feeds both enrichment and network interpretation. **Run all analyses** produces one result folder, workbook and interactive HTML report. Online KEGG/STRING outputs depend on service access and trusted organism/identifier matching; an unavailable online branch does not discard completed core analyses.

Use **Parameter guide** for the combined scientific settings and **Guided package options** to browse documented functions for the selected clusterProfiler, fgsea, or topGO enrichment method and the selected CEMiTool, WGCNA, or GENIE3 network method in one dialog. Workflow-owned inputs and fitted objects remain protected, and every effective call is retained in the persistent run log.

**Map expression onto KEGG pathways** is configured in section 2 and integrated into **Run all analyses**; there is no separate Map pathways button in the current combined GUI. Original PNG/KGML maps, expression overlays, mapped-gene tables and audits enter the workbook/report when available. See [KEGG maps](../../Documentation/KEGG_pathway_expression_maps.md).

## GUI ↔ manual route and inputs

Follow [Instructions](Documentation/Instructions.html) for named controls and copyable schemas. ORA needs selected genes, a tested/mapped background and annotations; fgsea needs the complete finite signed rank, not only DEGs. topGO needs genuine GO identifiers. The combined editor additionally requires sample-level normalized expression and matching metadata; DE-only statistics cannot reproduce correlations.

The [manual recipe index](../../Documentation/Manual%20workflows/README.html) links native custom ORA/fgsea, GO ancestors/ORA, topGO and semantic examples with verified narrow scope. These are CORE-ONLY and do not reproduce annotation services, the whole combined pipeline or report packaging. CEMiTool/WGCNA/GENIE3 use separate native recipes and an adequate-sized fictional network fixture.

Source: [shared GUI](../Shared%20Downstream%20Components/App/downstream_gui.ps1), [enrichment_analysis.R](../Shared%20Downstream%20Components/R/enrichment_analysis.R) and [run_downstream.sh](../Shared%20Downstream%20Components/App/run_downstream.sh). The actual full saved-config counterpart is:

**Linux / Bash**

```bash
bash "/path/to/Application/Modules/Shared Downstream Components/App/run_downstream.sh" \
  combined "/path/to/reviewed-new-output-configuration.json"
```

This deliberately runs analysis/selected online stages; it is not a read-only or plot-refresh command. Use a new output location and the matching installed environment. It was not rerun for this guide. Original upstream manuals are separately classified in [Official documentation availability](../../Documentation/Official%20documentation%20availability.html).
