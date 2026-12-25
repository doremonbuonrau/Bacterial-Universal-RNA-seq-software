# Portable troubleshooting

[Software guide](User%20Guide.html) · [Processing handbook](RNA-seq%20Processing%20Guide.html#trouble) · [DE handbook](../Modules/Differential%20Expression/Documentation/Instructions.html#trouble) · [Functional handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html#trouble)

## GUI ↔ read-only diagnosis

Identify the failed layer: input validation, environment, statistical analysis,
online annotation, plotting or finalization. Preserve completed outputs; an
unavailable optional figure or valid no-hit/no-module result is not proof that
the biological analysis failed. Reading logs does not submit a new job.

**PowerShell 5.1**

```powershell
Get-Content -LiteralPath 'User Data\Logs\launcher.log' -Tail 60
Get-ChildItem -LiteralPath 'User Data\RuntimeData' -Filter 'gui-startup.log' -Recurse -File |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1 |
    ForEach-Object { Get-Content -LiteralPath $_.FullName -Tail 60 }
```

Run these commands from the Portable folder, or use the log path shown by the
GUI. Portable startup logs remain inside User Data. Review personal paths, sample identifiers
and credentials before sharing logs. The shared handbook documents the actual
`manual_input_workbook.py extract` input-validation command; it does not run a
biological analysis. Diagnostic commands are not installation/full-pipeline
recipes. See the [manual recipe index](Manual%20workflows/README.html) for tested
scientific cores and their qualified limits.

## The GUI does not open

Open `User Data/RuntimeData/state-<user>/native-runtime-data/gui/gui-startup.log` and `User Data/Logs/launcher.log`. The native `Bacterial RNA Analysis.exe` launcher records startup failures and the GUI displays the failing message. If more detail is needed, run `Software Core/Application/Maintenance/Debug Bacterial RNA Analysis.bat`. Keep the entire extracted folder together; the GUI requires `Software Core/Application/App/method_catalog.json` and the icon assets.

## Windows warns about an unknown publisher

The launcher is not commercially code-signed. Verify the source and supplied SHA-256 before using a downloaded release, and follow your organization’s security policy. A matching checksum proves integrity against that digest, not publisher trust by itself. Never disable Windows Security or bypass a warning merely to make a test pass.

## Runtime readiness or a tool/package check fails

Portable includes its Linux runtime and scientific environments. No separate WSL distribution, Ubuntu or Miniforge installation is required. In DE/Functional use **Check bundled runtime** and **Runtime information**; OpDetect uses **Readiness check**, and rSeqTU uses **Check runtime**. RNA Processing checks the selected tool family on its Environment page.

Read the exact failed check, exit code and retained stdout/stderr. Virtualization, Windows Hypervisor Platform, storage or a damaged release can prevent startup before calculation. Follow the computer owner's normal administration procedure for operating-system changes.

Use [Package updates](Package%20Updates.html) for compatible maintenance and [Update from ZIP](Local%20Updates.html) for a qualified application/runtime release. Missing scientific packages require a compatible qualified runtime; an unrestricted R/Conda upgrade is not a repair. Missing OpenPyXL can prevent export even if alignment succeeds. Preserve work and logs before repairing readiness.

## The run stopped

Read the Results-folder `Analysis log.log`, detailed project log folder and retained runtime paths shown in the error dialog. Recovery layouts can also retain `00_project/logs/pipeline.log` and `.rnaseq_suite/state.json`. Correct the cause and run the same JSON project again with resume enabled. A checkpoint is reused only if the configuration hash matches and its outputs still exist.

## Strand contradiction

Do not ignore it automatically. Confirm the library kit with the sequencing provider. The attached company dUTP workflow normally corresponds to reverse-stranded counting. Correct the declared setting and rerun. Disabling strict strand checking is appropriate only when the assay is genuinely unstranded or the audit is too shallow.

## Low mapping rate

Check sample identity, reference strain/plasmids, rRNA depletion, contamination, adapter content, read quality, and annotation/reference contig names. Compare the independent audit BAM if dual alignment was selected. Do not merge the primary and audit BAMs.

## Safe stop

The GUI writes a stop request. The runner can send SIGTERM to the active tool and its children, then force termination if needed; it does **not** promise to finish that command. Completed checkpoints are preserved, but an interrupted BAM is not automatically complete. Closing during a run offers request-stop-and-close, leave-Linux-processing-active, or cancel-and-keep-open choices. Final provenance loops also check stop requests. Resume only with the matching configuration and valid outputs; do not delete active work. Source: `Software Core/Application/App/backend/rnaseq_suite/runner.py::_terminate_active_process` and the Processing handbook.

## Final export remains at 97–99% or the log exceeds 100,000 lines

Distinguish active final export from a stalled process or enormous historical log. Current provenance uses bounded package identity records, not every installed package-file path; metadata-record hashes retain identity without huge dumps. The live console displays a bounded tail while the persistent log remains complete. Inspect exit/progress and actual workbook/checksum status rather than assuming completed alignments imply successful finalization. A matching resumed run retains checkpoints and archives prior runtime logs; do not erase the audit yourself. See [Output files](Output%20files.md) for current compact paths.

## DE, Functional or optional NSEA/MeSH results are unavailable

Inspect the run's log, mapping coverage, excluded set sizes and availability status. A listed organism does not guarantee a usable gene-to-term mapping. Exact identifiers and reference aliases are checked before enrichment. Validated donor screening and multi-organism orthology are separately marked as inferred; another species is not relabeled as an exact match.

Unavailable NSEA or MeSH is skipped individually while supported ORA/GSEA work continues. Valid testing with no statistical support differs from a missing mapping, dependency or failed service. Keep the status/provenance sheets with the result.

## The HTML initially has no plot

In **1. Analysis / visualization**, select the plot to inspect. The initial report deliberately draws nothing. Regional views then need a gene selected in the linked sheet; GSEA profiles use term selection. Copy the entire result folder, including Figures, for offline use. Opening an older HTML does not calculate a newly added analysis.

## A package check or update fails

A failed online version check does not establish that packages are current. Retry **Check online** with a working connection. Retain a local-inventory warning; a partly filled table is not a completed check. **Prepare selected updates** builds a separate candidate. Activate only after validation and after closing workers. A failed preparation leaves the active runtime unchanged; keep journals and use **Restore previous runtime** for interrupted activation. See the package guide.

## The EXE appears to open slowly

A lightweight loading window now appears immediately while the full integrated
workspace is constructed. It closes automatically when the main analysis page
is ready.

## The interface is clipped or suddenly much smaller

This build leaves DPI virtualization to the Windows PowerShell host. It does
not force Per-Monitor V2 on the legacy fixed-size WinForms layout, because that
mode can enlarge child controls beyond the available work area and clip text,
buttons, and panels. Close Bacterial RNA Analysis normally,
then restart the current launcher so the corrected display mode takes effect.

## Legacy WSL instructions

Distribution markers, Ubuntu first-run setup, Miniforge and Bash setup errors apply to the separate original WSL edition. They are not prerequisites for Portable. Use the Portable runtime guide and exact native-runtime error instead.

## FADU is unavailable after featureCounts succeeds

FADU is an optional secondary bacterial-overlap audit. In the recommended combined choice, a missing Julia/FADU installation or a failed FADU audit no longer stops the run. The featureCounts integer matrix is retained for differential expression, the pipeline continues through coverage and final export, and the `FADU audit` worksheet in `RNA-seq QC and alignment.xlsx` records whether the audit completed, was skipped, or failed. Check the optional tool's qualified readiness before requesting that audit. Do not reinstall a separate WSL environment for Portable.
