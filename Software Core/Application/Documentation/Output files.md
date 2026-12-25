# Processing and downstream output contracts

[Software guide](User%20Guide.html) · [Processing handbook](RNA-seq%20Processing%20Guide.html#outputs) · [Shared downstream handbook](../Modules/Shared%20Downstream%20Components/Documentation/Instructions.html#outputs)

## Processing: final published results, not staging

The current `Pipeline._publish_minimal_result_root()` publishes the successful run directly into the selected Results folder. `analysis_ready/` is a staging folder during execution; it is not the final root to distribute. The workbook, required QC export and BAM/BAI validation must succeed before publication. Failed/stopped runs retain checkpoints instead of pretending to be complete.

| Final path relative to Results | Meaning / downstream use |
|---|---|
| `Counts & Annotation.xlsx` | Raw integer gene count matrices, matching sample metadata and real annotation; primary DE input |
| `QC Analysis.html` | Consolidated QC review; inspect warnings before biological interpretation |
| `BAM-BAI-IGV/` | Verified sorted BAM/BAI plus IGV session; filenames retain short/long and primary/audit context |
| `intermediate/Reference/` | Exact FASTA, normalized annotation and reference/identifier support |
| `intermediate/Coverage tracks/` | CPM BigWig by default; raw/bedGraph conditional on selected export settings |
| `intermediate/QC/` | Detailed QC, MultiQC and summaries |
| `intermediate/` | Retained count/metadata handoffs, configuration, source/provenance, processing report, manifest and checksums; consult the actual result map for exact retained names |
| `Analysis log.log` | Main run audit and recorded commands; available Portable failure logs are combined here with the failure reason |
| `Log files of <project name> project/` | Detailed command logs and plan; Portable `stdout.log` / `stderr.log` are copied unchanged here on success or failure. Legacy WSL runs can retain their launcher log in the same folder. |
| `Analysis Files Map.html` | Portable navigation to the actual retained result files |

Failed or stopped Portable runs publish only diagnostics to a new result folder; that folder does not indicate a completed analysis. Existing folders are never overwritten. Logs also remain in User Data/RuntimeData if the results drive is unavailable or full. The main `Analysis log.log` stays at the Results-folder root beside `Counts & Annotation.xlsx`; the named log folder is inside that same Results folder. Unsupported filename characters are replaced and very long project names are shortened only in the folder caption. The separate `.bra-work-<job ID>` folder is temporary runtime storage, not the log folder; failed-run recovery data is retained there.

Before starting RNA Processing, page 5 shows an approximate final-size range, an additional-free-space budget including temporary/export copies, and current free space on the results drive. These are planning figures, not guaranteed limits. POD5 and unreadable inputs are identified as unestimated. The completed result size can be much smaller than peak working storage. See [Disk-space planning](RNA-seq%20Processing%20Guide.html#storage).

Older result layouts may retain `RNA-seq counts.xlsx`, `RNA-seq QC and alignment.xlsx` or `Intermediate files/` beside `analysis_ready/`. Do not rename or delete an existing result to imitate the new layout. The suite's input scanner and generated result map should be used for the actual tree.

### GUI ↔ manual inspection

GUI: open the count workbook, QC report and result map after success; load the selected raw integer count family plus matching metadata into DE.

Manual: inspect the published files read-only. A SHA check verifies transfer integrity, not scientific correctness.

**PowerShell 5.1**

```powershell
Get-ChildItem -LiteralPath 'C:\analysis-results'
Get-FileHash -LiteralPath 'C:\analysis-results\Counts & Annotation.xlsx' -Algorithm SHA256
```

For an existing completed BAM in the matching Linux environment:

**Linux / Bash**

```bash
samtools quickcheck -v "/path/to/completed-sample.bam"
samtools idxstats "/path/to/completed-sample.bam"
```

These are diagnostics, not processing or recounting. Record the exit code. The complete commands that create counts/coverage are in the [Processing manual chapter](RNA-seq%20Processing%20Guide.html#commands); the [DE recipes](Manual%20workflows/README.html) reproduce only qualified statistical cores.

Source: [pipeline.py](../App/backend/rnaseq_suite/pipeline.py), `_final_report`, `_compact_outputs`, `_publish_minimal_result_root`. No full biological rerun was performed to document this final-path contract.

### Counts, strands and safe resume

Raw integer counts are not TPM/FPKM/CPM/log expression. Keep FADU fractional overlap allocations separate. Independent short/long and Bowtie2/HISAT2 counting families are technical alternatives, not new biological replicates, and must not be merged blindly.

`plus_transcript` / `minus_transcript` label inferred RNA molecule orientation, not merely the BAM alignment flag. A contradictory library-strand audit invalidates strand-specific interpretation.

`work/`, `00_project/` and `.rnaseq_suite/` hold active work/state. A stop request can terminate the active tool and its children; completed checkpoints remain. Do not assume the current BAM is complete or delete work while a job is active. Follow [Troubleshooting](Troubleshooting.md) and the original matching configuration for safe reuse.

## Downstream result folders

The folder selected in a downstream GUI is treated as a parent location. The software creates a named child folder: `DESeq2 analysis` (or the selected DE engine) or `Functional enrichment and co-expression analysis`. Each child folder is Excel-first and deliberately keeps the root uncluttered.

### Differential expression

| Path | Meaning |
|---|---|
| `DESeq2 analysis results.xlsx` (engine name varies) | primary workbook containing run summary, complete DE statistics, significant genes, normalized/filtered counts, plot matrix, metadata, and the IGV audit when available |
| `Differential expression interactive.html` | unified linked visualization/report beside the workbook; uses the adjacent `Figures` folder for purpose-built analyses |
| `Figures/` | automatic DE diagnostics, sample QC, multi-contrast comparisons, trend clusters, and the shared offline Plotly runtime |
| `BedGraph/` | signed gene-level log2-fold-change tracks, written when 1-based gene coordinates are supplied |
| `Inputs for other modules/` | one parent folder that keeps every downstream handoff together; it contains the four input folders below |
| `Inputs for other modules/GO Enrichment and Pathways Input/` | complete DE table, tested-gene universe, significant-gene list, handoff manifest, and recovered reference/identifier support for GO/enrichment |
| `Inputs for other modules/Co-expression and Networks Input/` | normalized expression matrix, sample metadata, DE reference table, handoff manifest, and recovered reference/identifier support |
| `Inputs for other modules/Pathway Database Analysis Input/` | DE-selected genes, all tested genes as the universe, DE reference table, and handoff manifest |
| `Inputs for other modules/STRING Protein Associations Input/` | DE-selected genes, DE reference table, and handoff manifest |
| `Intermediate files/` | compact lossless DE handoff/provenance tables plus configuration, diagnostics, R session information, and complete code-bearing logs |

### Functional enrichment and co-expression networks

| Path | Meaning |
|---|---|
| `Functional enrichment and co-expression results.xlsx` | one primary workbook containing enrichment, selected genes, annotation mapping, modules, nodes, edges, eigengenes, traits, expression used, metadata, and applicable diagnostics |
| `Functional enrichment and co-expression interactive.html` | one unified interactive report with a shared Specialized analysis dropdown and curated linked result sheets |
| `Functional annotation/` | the single online annotation pass and its identifier/database provenance, when online annotation is selected |
| `Figures/` | all automatic enrichment and network figures |
| `Intermediate files/` | essential enrichment, edge, node, and module-assignment handoff tables plus one configuration, both statistical summaries, R session information, progress state, and complete code-bearing logs |

The Excel workbook is the normal file to open. Only TSV files required for automatic lossless module handoff are retained in `Intermediate files`; other recognized tables are deleted after their workbook worksheets have been reopened and verified. Unknown user files are never moved or deleted.

Processing final publication uses the compact Results root described above. Downstream named result folders retain their own workbook/report/Intermediate files layout; do not assume the two modules have identical folder naming.


### Bowtie2 + HISAT2 dual alignment
When this option is selected, both aligners run independently on the same cleaned short reads. Both BAM/BAI sets are retained. If raw gene counting is enabled, `Counts & Annotation.xlsx` contains separate `Bowtie2 Raw Counts` and `HISAT2 Raw Counts` sheets. These matrices are technical alternatives and must not be merged or treated as biological replicates.

## Disk-space planning in the other modules

Use **Disk space estimate** before starting DE, Functional/co-expression, pathway/STRING, OpDetect, rSeqTU, Transcript Discovery or TU Architecture. DE has the button below its filtering actions; Functional includes it in its action row. Specialist consoles place it beside Stop. OpDetect has it beside the run actions and rSeqTU in the left action panel. It shows an approximate final-size range, a recommended free-space budget including temporary/export copies, and current results-drive free space. The estimate is advisory and does not save settings, create output folders, launch workers or change calculations.

Only file metadata is inspected. DE budgets scale with selected contrasts; Functional/network budgets include the selected gene cap and method. OpDetect accounts for the optional BAM export. Compressed inputs and BigWig tracks have additional working-space allowances. Folder scans are bounded and do not follow links; missing/unreadable inputs or incomplete scans are labelled unestimated. New database downloads, local annotation databases and the runtime working drive can require separate space. Actual storage may exceed these planning heuristics. RNA Processing retains its estimate on page 5.


Complete run configuration is saved losslessly in Intermediate files/Provenance/Complete run configuration.json.gz. The workbook summarizes large embedded values using their lengths and SHA-256 hashes. The compressed JSON retains their complete original values. Existing results are preserved.

Final RNA checksum entries and manifest paths follow the published layout. Large retained downstream configuration and GSEA provenance JSON may use .json.gz. Decompression recovers the exact original bytes. Duplicate offline Plotly libraries share a result-local copy through relative script links.
