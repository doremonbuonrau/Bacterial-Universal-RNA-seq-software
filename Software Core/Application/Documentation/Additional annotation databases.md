# Optional local/import annotation

The Functional input page has a collapsed **Additional annotation databases**
section. Its eggNOG option is OFF by default. The existing UniProt annotation,
DE statistics and enrichment methods are not replaced. No database is downloaded
during analysis, and no new genes are predicted.

## eggNOG-mapper

The supported pair is eggNOG-mapper **2.1.13** with eggNOG DB **5.0.2**, verified
against the [upstream version declaration](https://github.com/eggnogdb/eggnog-mapper/blob/2.1.13/eggnogmapper/version.py).
The optional tool installer creates/updates only `prok-rnaseq-eggnog`, using
Python 3.10 (the pinned tool imports distutils). It does not modify the working
DE/Functional environment or install any databases. Installation has not been
executed/validated locally in this continuation.

Import mode needs an existing `.emapper.annotations` file and the authoritative
counted-gene table/matrix. Columns are parsed by names, not positions. An explicit
gene/protein identifier bridge can resolve reference protein IDs to counted IDs.
The pinned version/release must be declared; conflicting embedded version metadata
is rejected. A standalone annotations file cannot independently verify its DB
contents: that user-declared provenance is recorded honestly.

Local mode needs supplied proteins from the same processing annotation, the
counted-gene table/matrix, and existing `eggnog.db`, `eggnog.taxa.db`, and
`eggnog_proteins.dmnd`. No CDS translation is attempted: if proteins are not
available, supply audited translations externally or import an existing result.
Multiple proteins for one gene retain separate query/evidence records; ambiguous
or out-of-universe IDs are excluded and audited, never assigned by fuzzy names.
Duplicate protein FASTA IDs are rejected. Missing/untranslated/no-hit genes remain
in the annotation table in their original counted order.

Before a local run the tool reports its installed DB release; incompatible or
unknown releases fail clearly. All three resource SHA-256 hashes are recorded.
Hashing multi-GB files adds I/O; it does not rerun annotation or alter databases.
Existing local paths are registered in the **same Database Library manifest**.
They may be stored in its `eggNOG/` directory or kept at another explicit local
path. No second database manager or hardcoded download URL is introduced.

Allow multi-GB disk space for v5 annotation, taxonomy and DIAMOND resources,
plus working outputs; exact requirements depend on supplied files. Review
[upstream licensing](https://github.com/eggnogdb/eggnog-mapper/blob/2.1.13/eggnogmapper/common.py)
before acquiring/using data: v5 data carry CC BY-NC 4.0 terms, distinct from the
tool's GPLv2 license. Large provider retrieval is deliberately not performed here.

Validated evidence is published to
`Intermediate files/Additional annotation/eggNOG/` with gene-level fields,
unchanged source annotations, per-query evidence, identifier/query audit,
deduplicated GO/KO TERM2GENE and provenance. Imports/local failures leave prior
validated output untouched until a complete replacement is ready. The current
adapter does not silently alter existing enrichment or DE tables. The additional
**Feed expanded eggNOG GO mapping** checkbox is OFF by default: when enabled, it
merges/deduplicates genuine GO links, retains only authoritative counted/tested
genes, records the tested-and-mappable background, and passes those inputs to the
existing R engines. Native significance/direction selection and the complete
eligible signed GSEA ranking remain in the existing R implementation. The input
table is not filtered to significant genes or rewritten. Too few mapped genes
fail clearly before enrichment. Repeated preparation reuses the original mapping,
not a chain of regenerated inputs.

`eggnog_gene_to_ko.tsv` has the current KEGG viewer's `gene_id`/`ko_id` interface,
with explicit KO/reference provenance distinct from organism-specific KEGG IDs.
Supplementary KO/reference-pathway enrichment and exact DE annotation joins are
implemented as described below. They are optional, distinct from organism-specific
KEGG overlays, and are not certified by the ORA tutorial alone.

Headless use: add this object to an existing configuration and run
`Python/additional_annotation.py "configuration.json"` in the shared downstream
environment (also invoked before R by the normal Functional runner).

**JSON configuration**

```json
"additional_annotation": {
  "eggnog": {
    "enabled": false,
    "mode": "import",
    "tool_version": "2.1.13",
    "db_version": "5.0.2",
    "gene_universe_file": "counts.tsv",
    "gene_column": "gene_id",
    "identifier_bridge_file": "gene_metadata.tsv",
    "result_file": "previous.emapper.annotations",
    "protein_file": "reference.faa",
    "data_dir": "existing-local-eggnog-db",
    "threads": 2
  }
}
```

## Specialist tracks and consolidated evidence

Four independently enabled OFF-by-default controls support imported evidence or
local protein runs. They reuse the counted-gene table, supplied proteins and
optional ID bridge above. Each requires a declared DB release; imports also
require the generating tool version. Local tool versions/commands, source and DB
hashes, thresholds and dates are recorded in the existing Database Library and
per-source provenance. No specialist/NR resource is downloaded automatically.

CARD import accepts genuine RGI `.txt` output with ORF_ID, Cut_Off, Model_ID,
Model_type, ARO and native score fields, retaining every additional model/SNP field.
Perfect/Strict evidence is accepted; Loose evidence remains visible but separate.
Generic DIAMOND hits are rejected as CARD predictions. Local mode needs an existing
RGI **6.0.7** tool (or explicit JSON `tool_path`) plus a legitimate local `card.json`
whose embedded release matches the declared release. It loads only a private
working-directory database and uses RGI protein/BLAST mode without gene prediction,
nudge or automatic Loose acceptance. Native RGI execution/installation is
UNTESTED / DEPENDENCY NOT AVAILABLE here; only import and command fixtures passed.
See [native RGI protein/model documentation](https://github.com/arpcard/rgi/blob/master/docs/rgi_main.rst).

VFDB/PHI-base/NR local mode uses the existing DIAMOND runner with an explicit
`.dmnd` override and no UniProt download/fallback. Imported named TSVs require
query, accession, identity, query_coverage, subject_coverage, evalue and bitscore
(optional alignment_length). Percentages are 0..100; all returned evidence,
including failed thresholds, remains in the source table. Defaults are identity
>=30%, query/subject coverage >=50%, E<=1e-5; set JSON per-source threshold keys to
override them. Local DIAMOND's own E-value prefilter/max-5-hit/sensitive conventions
remain unchanged and are recorded in its command. Labels describe homologs, never
proven virulence/pathogenicity. Consult the conditions of the exact supplied
[VFDB](https://www.mgc.ac.cn/VFs/) and [PHI-base](https://www.phi-base.org/disclaimer.htm)
release; archived/new PHI data can have different license terms. NR is local-only.
Only a two-protein synthetic DIAMOND fixture was executed, not provider datasets.

CLI source configuration uses the following pattern inside `additional_annotation`
(replace `vfdb` with `phi`, `nr`, or `card`; local CARD input is card.json):

**JSON configuration**

```json
"vfdb": {
  "enabled": false,
  "mode": "import",
  "release": "exact-supplied-release",
  "tool_version": "exact-generating-tool-version",
  "input_file": "named-homology.tsv",
  "gene_universe_file": "counts.tsv",
  "protein_file": "reference.faa",
  "identifier_bridge_file": "gene_metadata.tsv",
  "identity": 30,
  "query_coverage": 50,
  "subject_coverage": 50,
  "evalue": 0.00001
}
```

Consolidation writes one `unified_gene_annotations.tsv` row per counted gene,
source-specific evidence tables, annotation coverage and unannotated genes.
Existing local annotation is optionally reused from `annotation_table_file`, the
current Functional annotation output or explicit `current_annotation_file`.
Its fields receive `current_` prefixes; disagreements are not silently overwritten.
Duplicate evidence is kept in child tables and delimited fields, not duplicate
statistical rows. These tables/evidence are appended as existing workbook sheets
when present. DE finalization now adds string-preserving annotated sidecars and
workbook sheets without modifying the original statistical tables. KOfamScan
is not represented as an active adapter here. DESeq2 shrinkage is separately
documented in the [DE handbook](../Modules/Differential%20Expression/Documentation/Instructions.html)
and does not change these annotation evidence tables.

## Offline KO and reference-pathway enrichment

The optional Functional checkbox runs supplementary KO and reference-pathway
enrichment through the same installed `enrichment_analysis.R` ORA or ranked
engine, in separate directories under `Intermediate files/Additional annotation`.
It does not replace primary GO enrichment or use online KEGG wrappers.
GO-topology methods are explicitly inapplicable to these supplements.

Configuration options live under `additional_annotation`:

**JSON configuration**

```json
{
  "enrichment_ko_enabled": true,
  "enrichment_seed": 47,
  "unified_annotation_file": "existing/unified_gene_annotations.tsv",
  "gene_ko_file": "optional_gene_to_ko.tsv",
  "ko_pathway_mapping_file": "optional_local_ko_to_pathway.tsv",
  "ko_pathway_mapping_version": "declared-local-release"
}
```

All file paths must be valid in the execution environment. Omit unused optional
file keys, rather than supplying example paths. KO annotations are reused from
existing result columns, the current unified table and the existing
`kegg_map_gene_mapping` interface. `gene_ko_file` has `gene_id, ko_id` columns;
the optional local pathway mapping has `ko_id, pathway_id, pathway_name` columns.
Use tab-separated rows, not the comma-separated column examples here.
Reference `koNNNNN` and `mapNNNNN` pathways normalize to one `mapNNNNN`
hypothesis; they are not validated organism-specific KEGG gene IDs.
eggNOG pathway fields can supply direct memberships without a separate mapping.

The complete original result/ranking is preserved. Each scope records tested
and mapped counts, mapping hashes/available source versions, unchanged selection,
set-size/adjustment parameters, a fixed recorded RNG seed and native R session
information. Its actual tested-and-mappable background is retained. Missing
annotations/resources, small backgrounds, empty selections and failures have
explicit status rows; no online lookup or invented mapping is attempted.
Successful tables/backgrounds and status records become workbook sheets.
For ORA, a finite raw test p-value defines eligibility when available; missing
adjusted p-values do not remove a genuinely tested gene from the background.
Selection still uses the unchanged adjusted-p-value/fold-change thresholds.

## DE joins and equivalent annotation reuse

DE finalization reads the current unified artifact or explicit
`additional_annotation.unified_annotation_file`, plus an available
`annotation_table_file` / `additional_annotation.current_annotation_file`.
Only exact canonical `gene_id` joins are allowed. Duplicate annotation records
are collapsed into sorted, delimited source fields; every original DE row,
order and numeric string is preserved, including multiple contrasts and missing
IDs. Original statistical files are never overwritten. Sidecars, source hashes,
available source metadata and join coverage are retained under
`Intermediate files/Additional annotation/DE annotated tables` and in the workbook.

Optional DE source adapters execute only when explicitly enabled, after existing
DE statistics; their annotations-only mode never starts enrichment. Equivalent
eggNOG/specialist artifacts are reused only if configuration, input/resource
fingerprints and every recorded output hash match. Corrupted outputs or changed
inputs invalidate reuse. Old un-fingerprinted artifacts are not silently
certified as equivalent. Native eggNOG/RGI remain environment-dependent checks;
these reuse tests do not certify unavailable engines.

## Project scan and persistent database paths

Scan a matching project or use its latest DE handoff to prefill one counted
universe and the available old/new gene metadata or ID bridge. Multiple count
modalities require a manual choice; they are never merged. DNA reference/gene
FASTA is not protein input. Without assembly-matched, audited proteins, local
annotation still requires Browse and manual verification.

The existing Database Library retains optional per-provider paths via **Save DB
paths / Load DB paths** in the annotation panel. Loading only fills available
paths with declared release/tool metadata, never enables a provider, installs
a tool or downloads a database. Native content/version validation still occurs
before execution. Missing/incompatible resources remain a visible manual input.

Automatic prefill of a cached GO mapping requires an explicit numeric taxonomy
selection and **Expected cached UniProt release**, the same counted gene IDs,
matching reference and bridge bytes, and an intact mapping checksum. Newly
generated annotation reports record this reuse context. Old reports or ambiguous
reference provenance require manual verification rather than a false cache hit.
Changing genes, reference, taxonomy or release invalidates an automatic selection
again at Run. A shared gene count alone is not sufficient provenance.

## GUI ↔ manual execution and scientific scope

GUI: use the collapsed Additional annotation databases section; enable only the
desired provider/import and, separately, any expanded-GO or supplementary-KO
analysis. Supply the declared release, same counted genes and audited protein/ID
bridge. Merely loading saved DB paths does not enable a provider.

Manual full adapter route, using a copied reviewed configuration with a separate
output directory and authorized local/import inputs:

**Linux / Bash**

```bash
python "/path/to/Application/Modules/Shared Downstream Components/Python/additional_annotation.py" \
  "/path/to/copied-configuration.json" --annotations-only
```

This command can execute enabled annotation adapters; it is not a read-only
validation command. `--annotations-only` omits expanded-GO preparation and
supplementary KO enrichment, not the enabled protein annotation runs. Omit it
only when those configured analyses are deliberately requested. No adapter
downloads provider databases automatically. Native optional engines remain
environment/license/data dependent; this documentation refresh did not run them.

Source: [additional_annotation.py](../Modules/Shared%20Downstream%20Components/Python/additional_annotation.py),
`run_eggnog`, `run_specialists`, `prepare_expanded_go_mapping`,
`run_optional_ko_enrichment`, `join_de_annotations`. The [Functional handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html)
provides native ORA/fgsea/topGO/semantic counterparts with tested, explicitly
CORE-ONLY scope. ID/source provenance and tested universes must not be replaced
by a convenient guessed annotation or by significant genes alone.
