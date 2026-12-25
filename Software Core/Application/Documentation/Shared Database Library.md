# Shared Database Library

Portable retains reusable databases in its persistent **User Data/Database Library**, separate from individual result folders. Use **Database library** in the application to open the selected Windows folder; do not browse an internal guest path to locate it.

The runtime exposes that folder internally at `/home/bra/work/database-library`. The source/backend default `~/.local/share/prok-rnaseq/Database Library` applies to standalone Linux/legacy WSL use. An explicitly configured `BRA_DATABASE_LIBRARY` remains an intentional override.

Use **Database library** in Functional or a specialist module where offered. The selected library location and retained manifest identify the cache used by that run.

## Why this exists

Large reference resources should not be downloaded separately for every project. Once a valid database is retrieved, the suite stores it in this library and reuses it across projects and software versions. A resource is downloaded again only when the user explicitly selects **Update shared ... library copy**, the cached file fails integrity validation, or the user removes it.

## Library contents

- `UniProt/` contains the reviewed Swiss-Prot fallback, exact-organism reviewed + TrEMBL FASTA files, conservative genus-lineage reviewed + TrEMBL sequence-rescue libraries when an exact strain is absent, organism-specific annotation tables, metadata, and reusable DIAMOND indexes. Taxonomic sequence rescue is stored under `UniProt/Taxonomy sequence libraries/` and is reused automatically.
- `STRING/` contains reusable STRING REST responses keyed by organism and exact request parameters. Identical future requests can run from the cached response.
- `KEGG/` contains organism-specific pathway-to-gene mappings retrieved by the configured online route. Review KEGG conditions before enabling it; the current combined GUI records confirmation internally rather than presenting a separate acknowledgement checkbox. A CLI confirmation argument does not grant redistribution rights.
- `Rfam/` contains user-supplied `Rfam.cm`, `Rfam.clanin`, and matching pressed database files copied from the first Transcript Discovery run. Later runs can reuse them without selecting the files again.
- `Pathway mappings/` preserves imported BioCyc, MetaCyc, and custom TERM2GENE mappings for reuse and provenance. The software does not bypass third-party licensing requirements.
- `library_manifest.json` records the location, size, version/provenance information, and update time of reusable resources.

Functional companion resources use the Portable knowledge-download cache at `User Data/RuntimeData/<user scope>/knowledge-downloads`. NSEA network/alias bundles and MeSH mapping bundles are keyed by organism, TaxID, provider/source, release and request settings. The Functional organism dropdown groups **Downloaded** and **Not downloaded** entries and checks this cache automatically; a valid bundle is reused and a missing or failed-integrity bundle is downloaded in the background. Users do not need to browse for, or manually activate, a completed automatic download. Small copies and provenance remain in the project result folder for reproducibility.

## Genes that do not match Swiss-Prot

Swiss-Prot is manually reviewed and intentionally incomplete, so bacterial genes should not be expected to match it all. The software therefore uses a conservative rescue ladder rather than forcing a Swiss-Prot assignment:

1. Recover exact identifiers, product/function text, and explicit GO terms from the retained RNA Processing GFF/GTF and gene metadata.
2. Try exact-organism UniProtKB reviewed + TrEMBL identifiers and proteins.
3. If a recently deposited strain has no exact UniProt proteome, search the nearest genus-lineage UniProtKB reviewed + TrEMBL protein library by sequence with DIAMOND. Very large lineage libraries are not downloaded automatically.
4. Use the global reviewed Swiss-Prot database as the final high-confidence homology fallback.
5. Keep genes without defensible GO evidence explicitly unmatched rather than inventing annotations. `genes_without_go.tsv` records those genes and the reason.

The lineage step is sequence-homology only. A gene name shared between species is never sufficient by itself to transfer an annotation.

## Existing installations

When GO/Network annotation starts, the suite automatically checks the older functional-annotation cache under `~/.cache/bacterial-rna-analysis/functional-annotation`. Valid existing UniProt/Swiss-Prot downloads are migrated into the Shared Database Library so that users do not need to download them again.

## Updating a database

Normally leave update/refresh controls off. Use them only when you intentionally want a newer database release or need to replace a damaged cache. Project result folders still receive copies of the relevant small mapping/audit files needed for reproducibility; the large reusable database itself remains in the shared library.

## GUI ↔ manual cache inspection

GUI: Database library opens the persistent resource folder; the provider settings
control deliberate refresh. Package repair is not a database-release update.

For a standalone Linux backend, the following read-only probe inspects that account's default library. For Portable, inspect the Windows folder opened by **Database library** instead:

**Linux / Bash**

```bash
python -c 'import os,pathlib; p=pathlib.Path(os.environ.get("BRA_DATABASE_LIBRARY") or str(pathlib.Path.home()/".local/share/prok-rnaseq/Database Library")); print(p); print((p/"library_manifest.json").read_text() if (p/"library_manifest.json").is_file() else "No registered manifest at this location")'
```

This prints a local manifest; it does not create folders, download, delete or
validate the scientific meaning of a cache. Review paths/identifiers before
sharing it. Calling the production `ensure_database_library()` is different:
it creates directories and a library README, so it is not a read-only probe.

Source: [scientific_expansion.py](../Modules/Scientific%20Expansion/Backend/scientific_expansion.py),
`DATABASE_LIBRARY_ROOT` / `ensure_database_library`. See [annotation reuse](Additional%20annotation%20databases.md),
[KEGG maps](KEGG_pathway_expression_maps.md) and the [pathway handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Pathway%20Database%20Analysis%20Instructions.html)
for actual cache keys and evidence limits. License-compatible data availability
and full upstream manual availability are separate questions.
