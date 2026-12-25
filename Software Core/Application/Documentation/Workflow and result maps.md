# Workflow and result maps

Use **Open software workflow map** beside the overall Guide on the welcome page, or open **Software Workflow Map.html** in this folder. The branch-aware map has local manuals, module folders, example inputs and a searchable package/tool inventory. Declared constraints and evidence paths are separate from verified installed versions. Portable includes its qualified scientific runtime; a separately installed WSL distribution is not required. Declared optional tools still need a successful readiness check before use. The map is self-contained and needs no internet or Linux runtime. Optional operon/transcript paths are not mandatory pipeline stages.

Completed RNA Processing and DE/Functional/network jobs create **Analysis Files Map.html** at the result root. Its versioned manifest is embedded in that standalone HTML and retained for machine inspection under **Intermediate files/Metadata/Analysis Files Map.json**. Regeneration leaves a legacy root-level map JSON untouched; new maps use the embedded/current internal manifest, not that older snapshot. Essential scientific JSON, workbooks and logs are not moved or deleted. The map scans retained files only; it never runs an analysis or changes scientific tables. Select a node for its calculation, selected method, retained files and containing folders. Use the native camera, search, upstream/downstream and path controls to explore; keyboard Enter activates a node. The file search also finds filenames and configured tools. Unavailable optional branches can be collapsed.

“Produced” means an artifact exists. It may be cached or imported; this is not proof of a fresh computation. “Missing” means a selected output branch has no matching retained artifact. “Not run” means no matching artifact was found for an unselected branch, not a claim that upstream work never occurred. Timings are shown only when actual measured stage records exist. External input files are labelled not bundled and are not linked outside the allowed result root.

Keep the entire output folder when moving it. Paths are relative and support spaces/Unicode. Regenerate the map after deleting or adding files. HTML/JSON maps are documentation and do not replace the verified workbook, native data, checksums or analysis log. An optional map-generation failure reports a warning without discarding completed science.

Some browsers restrict local file links, downloads or folder navigation; folder actions are explicitly labelled as browser-dependent. **Copy path** copies the actual local path in file mode (or the displayed root-relative path in HTTP mode). If clipboard access is blocked, a selectable path field is provided. A local loopback viewer may be used, confined to the result folder. Do not disable browser security. Network-mode links check that a target is available before navigation; absent targets show a useful missing/inaccessible state. No script/executable launch links are offered.

The viewer is generated with Archify (MIT); see **Archify license.txt**. Embedded fonts retain their upstream notices. No internal development notes, credentials or developer-machine paths are included in the map.

## GUI ↔ manual map maintenance

GUI: use the existing workflow-map action or open a completed result's Analysis
Files Map.html. This is navigation/documentation, not an analysis command.

Manual regeneration on a **copy** of the completed results:

**Linux / Bash**

```bash
python "/path/to/Application/Modules/Shared Downstream Components/Python/analysis_files_map.py" \
  --output "/path/to/copied-results" --mode combined
```

Choose processing/de/enrichment/network/combined to match the existing result.
This regenerates map documentation/current metadata and can replace the map
HTML; it does not recalculate science. Preserve the original folder and legacy
root map JSON. `--software` is a different software-inventory action, not a
result-map repair. Source: [analysis_files_map.py](../Modules/Shared%20Downstream%20Components/Python/analysis_files_map.py)
`generate_map` / `build_manifest`; [manual workflow index](Manual%20workflows/README.html)
explains the actual scientific calculations. Existing validated map design is
retained, not regenerated for this documentation refresh.
