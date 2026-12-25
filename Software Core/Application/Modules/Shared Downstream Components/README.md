# Shared downstream components

Internal shared R, Python, WSL2 environment, plotting, examples, and WinForms implementation used by Differential Expression and the combined functional-analysis application:

- Differential Expression
- Functional Enrichment and Co-expression Networks

The functional application uses one scan, one annotation pass, one environment, one coordinated run, one Excel workbook, and one combined interactive HTML report. Legacy GO and network launchers resolve to this same workflow.

## Result organization

`Python/finalize_results.py` creates and reopens a verified Excel-first package for every completed analysis. The combined functional result root contains one workbook with both enrichment and network worksheets, plus one combined interactive HTML report. Automatic figures are stored in `Figures/`, DE genome-browser tracks in `BedGraph/`, and the complete code-bearing log plus the minimum machine-readable handoff/provenance set in `Intermediate files/`. Redundant recognized TSV tables are deleted only after their workbook worksheets are verified. The combined workflow retains the enrichment result and the edge, node, and module-assignment tables needed for later handoff.

## Interactive visualization studio

Completed runs also create a separate, self-contained `Analysis Files Map.html` with its manifest embedded and retained under `Intermediate files/Metadata/Analysis Files Map.json`. Legacy root map JSON is preserved unchanged during regeneration. `Python/analysis_files_map.py` resolves only existing files inside the result root and preserves relative paths when the folder is moved. Maps are generated after final publication, never in dry runs; an optional documentation failure leaves scientific results intact. See `Application/Documentation/Workflow and result maps.md` for statuses and local-browser limitations.

New downstream runs keep the readable `Analysis log.log` at the result root. Complete execution output is retained in `Intermediate files/Diagnostics/full run.log`, with a separate software-provenance log; the main log retains warnings, errors, cache/skip reasons, measured stage durations and native exit status. Previous root/full logs are archived together before a new run. Historical result logs are not rewritten. Exact parameters remain in the retained configuration rather than printing credential values into the shareable log.

GSEA multi-term HTML keeps all native curves in an adjacent `.assets/` folder and loads only selected curves into the browser. Keep this folder and `plotly.min.js` with the HTML when copying or sharing a standalone figure; no internet or local HTTP server is required. Finalization and publication bundles retain these resources. Native ranks, hits, scores, term membership and workbook results are unchanged.

`Python/visualization_studio.py` builds offline browser workspaces with drag-and-drop roles, immediate Plotly previews, specialized analysis choices, and publication export. The combined HTML uses one Specialized analysis dropdown, one visible plot region, and one curated linked-sheet selector for functional enrichment, network edges, module–trait associations, module expression heatmaps, and module expression trends. Selecting a spreadsheet row focuses its corresponding graph element, and selecting a graph element reveals the linked row. Typography, biological-label visibility, and export settings apply in the same unified workspace.

## Shared Database Library

Reusable online annotation resources are stored outside project result folders at `/root/.local/share/prok-rnaseq/Database Library`. GO/Enrichment and Co-expression/Networks share the same UniProt/Swiss-Prot/TrEMBL FASTA files, annotation tables, and DIAMOND indexes. Existing valid files from the older `~/.cache/bacterial-rna-analysis/functional-annotation` location are migrated automatically. The update control now performs a real release check first. If the local UniProt cache matches the current online release, it is kept and no protein database is downloaded. If UniProt has a newer release, only the affected cached library is refreshed and its DIAMOND index is rebuilt. A failed integrity check or manual deletion still triggers a download.

The library uses the runner's actual Linux account; `BRA_DATABASE_LIBRARY` can select an explicit shared location. Do not confuse a deliberate biological database refresh with a scientific-package update. See [Shared Database Library](../../Documentation/Shared%20Database%20Library.md).

## GUI ↔ manual ↔ source

The [shared handbook](Documentation/Instructions.html) links the actual GUI input controls, parser schemas, native package calls and safe manual recipes. [DE](../Differential%20Expression/Documentation/Instructions.html) accepts integer counts/metadata; [Functional](../GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html) additionally needs appropriate DE/rank, mapping/background and sample-level network inputs. All current legacy Functional/network launchers route to the same combined workspace.

The [manual index](../../Documentation/Manual%20workflows/README.html) provides small source-matched R/Python examples with new-output guards, explicit versions and CORE-ONLY/UNVERIFIED limits; narrow numerical matches are qualified, not advertised as full-pipeline EXACT parity. Saved receipts must not be generalized to untested branches or package versions. GUI-only mouse linkage has a documented data model, not a fabricated CLI equivalent.

Source entrypoints: [run_downstream.sh](App/run_downstream.sh), [de_analysis.R](R/de_analysis.R), [enrichment_analysis.R](R/enrichment_analysis.R), [network_analysis.R](R/network_analysis.R), [interactive_plots.py](Python/interactive_plots.py) and [finalize_results.py](Python/finalize_results.py). Only refresh cached reports on a copy with matching configuration/retained tables; do not invoke the full runner merely to view an existing figure.

Offline manual pages are application-written references, not original full publisher manuals. See [Official documentation availability](../../Documentation/Official%20documentation%20availability.html); installed package help is recorded separately. Stable execution still uses WSL; no bundled guest or approved updater is claimed by this module.
