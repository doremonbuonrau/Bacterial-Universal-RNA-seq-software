# Linked interactive spreadsheets

The Differential Expression and combined Functional/Network visualization studios display a synchronized spreadsheet alongside the interactive plotting workspace. Responsive layouts may rearrange those panels; the linked table is not a second independent analysis.

## Opening data

The studio discovers the user-facing Excel workbook and chooses the appropriate worksheet automatically for the selected item in **1. Analysis / visualization**. Technical TSV and CSV tables remain available as fallbacks and for specialized plots. Spreadsheet paging and search work without exposing a separate data-source or browser-row-limit control.

## Spreadsheet to graph

Click any spreadsheet row to locate its graph element. The studio highlights the corresponding point, bar, term, heatmap cell, gene feature, or network node, restores the relevant visible axis range when necessary, scrolls to the graph, and opens its Plotly hover card. Search, column sorting, and paging do not break the underlying row link.

## Graph to spreadsheet

Click a graph element to select its source row and scroll the spreadsheet to that row. Aggregated bars and heatmap cells can select several contributing rows. A network node selects every displayed edge row that contains that node. The primary row is green and additional related rows are blue.

## Notes

- The spreadsheet and graph always refer to the currently selected worksheet or table.
- Hover remains available independently of row selection.
- Use **Clear selection** to restore the normal graph opacity and remove spreadsheet highlighting.
- Very large sheets are paged automatically; search or the page controls can locate rows that are not on the current page.

## GO/category/component member sheets

An aggregate term, GO landscape slice or cellular-component selection can open
a member-gene sheet rather than select one enrichment row. The selection carries
the actual category/term ID, description and gene membership. Use Back/clear to
return to overall results. Empty membership is shown as zero mapped genes, not
invented annotation. Gene selection in the sheet can highlight multiple matching
slices or structures.

## GUI ↔ manual data model

Mouse selection is a GUI-only interaction; there is no honest R/CLI command
that reproduces that gesture. The underlying statistical/membership tables are
independently inspectable. The [Functional handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html#run)
and [DE handbook](../Modules/Differential%20Expression/Documentation/Instructions.html#plots)
identify the real cached inputs and qualified manual calculations.

Source: [visualization_studio.py](../Modules/Shared%20Downstream%20Components/Python/visualization_studio.py)
`showSpecializedMembers` / `renderLinkedSpreadsheet`, and
[interactive_plots.py](../Modules/Shared%20Downstream%20Components/Python/interactive_plots.py)
selection payload/click handlers. Cached report regeneration is a separate
write operation; use a copied result/configuration, not the original tree.
