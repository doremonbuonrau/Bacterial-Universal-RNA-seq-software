# Publication bundle

This optional ZIP composes existing results; it never reruns analyses or
re-renders plots. No new dependency or online service is required.

Enable the Functional checkbox or set `publication_bundle_enabled: true` in a
downstream configuration (DE, enrichment, network or combined). Finalization
creates `Publication bundle.zip` before compacting raw result tables. It retains
the raw statistical tables, verified workbook, existing figures, annotated DE
sidecars, supplementary enrichment, annotation coverage/evidence/provenance,
available software/session summaries and existing QC outputs.

The archive contains `INDEX.md` and machine-readable `manifest.json` with sorted
file names, roles, sizes and SHA-256 hashes, parameters, component statuses and
explicit missing/omitted outputs. ZIP metadata is fixed: the same unchanged
inputs produce identical bytes in the same runtime. Original outputs are not
modified. Failed enrichment scopes do not publish leftover successful-looking
tables. Missing vector figures are reported, not silently converted; use the
existing plot browser SVG/PDF export for publication-quality figures.

For a completed result, an explicit source-only composition command is:

**Expected output (folder layout)**

```text
python "/path/to/Application/Modules/Shared Downstream Components/Python/publication_bundle.py" de "/path/to/copied-configuration.json"
```

Use the script under `Application/Modules/Shared Downstream Components/Python`
in the existing downstream environment, with the appropriate mode and config.
After cleanup, raw files that were deleted cannot be recreated by this command;
the verified workbook and retained evidence are collected and missing tables
are listed explicitly. Enable bundling during finalization to preserve every
raw table. The aggregate interactive report is generated later in the normal
workflow; this ZIP packages already-existing individual figure HTML, not a
claim that the later aggregate report was included.

Optional Processing QC is read from `qc/additional` when present. A separate
existing QC summary can be explicitly supplied as `publication_qc_summary_file`;
no other project directory is scanned automatically. Absent QC is recorded.

Credential-like parameter keys are redacted in the publication manifest, and
raw configuration files are excluded. Inspect included logs/workbooks, filenames, personal
paths and provider licenses before public sharing; automated redaction is not a
guarantee that free text contains no private information.

## GUI ↔ manual composition and safe inspection

The GUI checkbox requests bundling during normal finalization. The explicit
command above sets publication_bundle_enabled for that one composition and
atomically replaces Publication bundle.zip at the configured output_dir. Use a
copy of the existing results/configuration with output_dir changed to that copy;
the command is not a no-overwrite/read-only action. It never reconstructs raw
tables already compacted away or regenerates missing scientific figures.

Inspect an existing archive without extraction or analysis:

**Linux / Bash**

```bash
python -m zipfile -t "/path/to/Publication bundle.zip"
python -m zipfile -l "/path/to/Publication bundle.zip"
```

CRC testing detects archive damage, not validity of the biology or approval to
redistribute provider content. Compare manifest SHA-256 hashes and review its
omitted/status entries. [Output contracts](Output%20files.md) distinguish
Processing from downstream paths; [linked sheets](Linked%20interactive%20spreadsheets.md)
explain interactive presentation.

Source: [publication_bundle.py](../Modules/Shared%20Downstream%20Components/Python/publication_bundle.py)
`build_publication_bundle` and
[finalize_results.py](../Modules/Shared%20Downstream%20Components/Python/finalize_results.py).
This documentation refresh did not create a new archive from private results.


Workbook configuration references are included with the optional result ZIP, including compressed complete configuration JSON. Credential fields are redacted in the bundle copy and this is recorded in the manifest. The local configuration remains intact. Oversized payloads in the bundle manifest use the same concise references as the workbook.

Comparison-specific raw tables and NSEA/MeSH results, Plotly scripts and GSEA curve data are included when present. The archive retains their result-relative paths so individual plots can run offline after extraction.
