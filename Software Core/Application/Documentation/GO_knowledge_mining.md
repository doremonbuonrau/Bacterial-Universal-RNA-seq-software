# GO and gene-set knowledge mining

Enrichment Circos retains the full closed main circle and a separate semicircular layer key explaining ontology/category, gene count, significance, up/down expression and Rich factor. The key is explanatory, not another set of term statistics or detached line leaders on the main circle. Selection/rebuilt/resized figures retain ring values and linked term payloads. Exports preserve the live logical canvas; no Cartesian grid is added.

The Functional/GO workflow keeps custom bacterial `TERM2GENE`/`TERM2NAME` input as its primary annotation contract. It supports clusterProfiler ORA, fgsea ranked enrichment, clusterProfiler custom GSEA, and topGO. GMT input is accepted without converting the user's source file.

For GO mappings, the workflow preserves the supplied direct gene-to-GO evidence and builds a separate ancestor-propagated analysis mapping with `clusterProfiler::buildGOmap()`. The original input is never overwritten. `annotation_mapping_direct.tsv`, `go_propagated_annotations.tsv`, and `go_mapping_provenance.json` distinguish direct from propagated evidence and record counts and source.

GOSemSim is the primary GO semantic engine. The backend calculates Lin, Wang, Resnik, Rel and Jiang from a custom bacterial `GENE`/`GO`/`ONTOLOGY` data frame; the display selector chooses an existing matrix without recalculating. A species-specific OrgDb is not substituted. Outputs include term, selected-gene and gene-cluster similarity, semantic clusters, redundancy mapping and method/package/mapping provenance when available. Insufficient annotations retain missing scores and an explicit partial/unavailable status; they do not invent similarities or fail ordinary enrichment.

The workbook adds tidy sheets for direct/propagated mappings, database provenance, GOSemSim matrices, gene and gene-cluster similarity, semantic clusters, redundancy mapping, simplified enrichment, GSON snapshot provenance, explicit multi-contrast enrichment, and optional KEGG statistical results. Existing linked bar, dot, term-network, gene-term network, GO DAG, semantic heatmap/network, cellular-component, ranked-score, leading-edge, and multi-term GSEA views continue to use Visualization Studio's shared spreadsheet and export controls.

## Optional genuine GO binary-cut companion

Portable includes the shared downstream runtime. Use **Check bundled runtime** and **Runtime information** to inspect readiness, **Package updates** for compatible maintenance, and **Update from ZIP** for a qualified release. Missing optional renderer packages skip only that view. **Retry cached result** uses saved inputs and is separate from package installation.

The current Functional GUI follows genuine GO applicability automatically; there
is no separate binary-cut checkbox. Compact cached visualization controls use:
Wang, adjusted P <= 0.05 and at most 200 terms per ontology by default (maximum
500). BP/MF/CC are separate. Normalized Lin/Rel/Jiang are accepted only after
finite/symmetric/[0,1]/unit-diagonal checks. Raw Resnik is not normalized or
clamped into this view. Missing/obsolete/duplicate/unscorable terms and bounded
selection exclusions are recorded; cross-ontology NA is never changed to zero.

`R/go_binary_cut_plot.R` calls actual `simplifyEnrichment::binary_cut` on cached
GOSemSim matrices. ComplexHeatmap draws white-to-red blocks with black boundaries
and aligned native word-cloud annotations. Native `ht_clusters` generates GO
word clouds with its own count-based GO annotation function. The exported keyword
table contains diagnostic token frequencies from selected descriptions; it is
not asserted to be the literal input consumed by that native word-cloud routine.
Tiny clusters retain their assignments even when text is omitted.
The existing Plotly semantic heatmap is unchanged.

Outputs: `go_binary_cut_clusters.tsv`, `go_binary_cut_cluster_keywords.tsv`,
`go_binary_cut_exclusions.tsv`, `go_binary_cut_provenance.json`; vector SVG/PDF
and 200-DPI PNG under `Figures/GO binary cut/`. The
`go_binary_cut_clusters_interactive.html` companion explicitly identifies its
heatmap as **static**, with a selectable actual term table. Tables enter the
Functional/Combined workbook and retained supporting files; publication bundles
collect existing figure assets/provenance. No ORA or GO scores are recalculated.

For a completed cached result, an explicit plot-only request is supported:
`python interactive_plots.py go-binary-cut configuration.json`. It reads retained
matrices/provenance and raw or workbook enrichment/ontology tables. It does not
run enrichment, network inference or annotation.

Optional renderer availability is reported by the Portable runtime check. Keep the qualified R/Bioconductor package combination; do not use an unrestricted upgrade to repair a missing view. Missing packages skip only the companion view. No optional packages are installed during report generation.

The lowercase CRAN `gson` package freezes both the supplied direct mapping and the effective propagated analysis mapping as round-trip-validated local `.gson` files. The provenance table records the source, package version, access date, key type, term/mapping counts, and checksum. clusterProfiler ORA/GSEA consumes that frozen effective snapshot when available. `compareCluster()` runs only when the input contains at least two explicit contrast labels; it never invents groups. KEGG ORA/GSEA wrappers run only with an explicit validated KEGG-gene-ID column and a valid organism code, preserve original RNA-seq IDs in a separate column, and remain non-fatal if the online KEGG annotation service is unavailable.

The cellular-component view uses the official vendored SwissBioPics visualizer, GO/SL classes, and API-resolved organism image instead of a hand-drawn cell schematic. Successful official SVG resolution is cached with taxon, source, checksum, version, and license provenance. Unrepresented GO terms remain visible as an explicit list, and a clearly labelled legacy fallback is used only when no official cached or resolvable image exists. SwissBioPics artwork attribution is CC BY 4.0; the component code is ISC licensed.

The newer enrichit topology-aware, weighted, Bayesian, and multi-omics algorithms remain conditional/unavailable because enrichit is not installed in the maintained environment. Ordinary ORA/GSEA/topGO/network workflows remain available. External AI interpretation is not enabled; no result data or credentials leave the machine through this workflow.

## Faithful classical GSEA profile

Only a successful native fgsea/clusterProfiler GSEA run can supply this view.
R exports the exact eligible signed ranks and pathway hit indices after its
existing input guard, universe filtering, native ordering and weighting:
`gsea_ranked_metric.tsv`, `gsea_pathway_hits.tsv`,
`gsea_display_provenance.json`. No inferential statistic is changed.

Python validates the exported file hashes, rank/ID correspondence, finite signed
metric and native weight/score type; it never rebuilds ranks from DE or mapping
files. The signed ES must agree with the native result within absolute 1e-6
(TSV/summation roundoff). Inconsistent, no-hit/all-hit or uncertified legacy
profiles are skipped with precise validation status, never silently repaired.
Native equal opposite extrema have ES zero and no misleading peak marker.

`gsea_term_profiles_interactive.html` retains its term dropdown and three
panels: configurable green running ES with zero/true signed extremum, black
exact hit ticks, grey full signed ranked metric with its real column name.
Clicking the profile/hits/extremum sends its native term, members, ES/NES/p/FDR,
size and leading edge to the existing persistent-information/member-sheet
bridge. Known products reuse existing annotations; no annotation job is run.
Multi-term ES and native ES/NES summary views and existing exports are retained.
Only the two three-panel GSEA cards receive a scrollable minimum height.

ORA/topGO and legacy caches without certified native inputs show an informative
unavailable page. Regenerating HTML alone cannot invent missing GSEA inputs.
Numerical profile/validation tables enter Functional and Combined workbooks;
native ranks/hits/provenance remain available after compaction. GSEA introduces
no new package dependency or enrichment engine.

## GUI ↔ manually executable native calculations

The [Functional handbook](../Modules/GO%20Enrichment%20and%20Pathways/Documentation/Instructions.html)
pairs actual GUI input/mapping/method controls with native R calls and the
[manual recipe index](Manual%20workflows/README.html). `go_ora_core.R` preserves
direct evidence and builds ancestors; `topgo_core.R` applies a single-ontology
graph; `go_semantic_core.R` uses direct custom bacterial annotations and actual
result GO terms. These are independently executed CORE-ONLY tutorials, not full
combined jobs or biological evidence. The small fixture produced missing IC-based
scores in four methods; those are explicitly retained, not imputed.

For cached binary-cut rendering, use the exact config/command in the handbook's
semantic chapter and a separate output directory. The native renderer was
smoke-tested on three eligible fictional CC terms, including all PDF/SVG/PNG
cluster/heatmap/dendrogram exports. This does not certify an absent optional
renderer on another host. Do not rerun GO enrichment merely to read the figure.

Source: [enrichment_analysis.R](../Modules/Shared%20Downstream%20Components/R/enrichment_analysis.R)
`align_semantic_matrix`/semantic branches and
[go_binary_cut_plot.R](../Modules/Shared%20Downstream%20Components/R/go_binary_cut_plot.R)
`prepare_binary_cut_branch`, `run_go_binary_cut`, `draw_binary_cut`.
Original upstream manuals and authored summaries are distinguished in
[Official documentation availability](Official%20documentation%20availability.html).


## Optional bacterial network-aware and MeSH routes

Network-aware NSEA uses the selected mapping and a local full-background network with columns `from`, `to`, and optional positive `weight`. Select **Network-aware NSEA (supplied network)**, use a signed statistic such as `stat`, and document organism/taxon, network source/release and identifier namespace under **Optional network / MeSH inputs**. The R environment needs `enrichit >= 0.2.7` with the whole-pipeline API. Missing dependencies stop this route explicitly; the software never substitutes ordinary GSEA of smoothed scores. Each permutation repeats diffusion and enrichment. With B permutations, the smallest empirical p-value is 1/(B+1); low counts limit FDR resolution. The saved R object, scores, retained graph and provenance support review. A graph selected only from DEGs is unsuitable. Networks derived from the same expression data can introduce selection bias; independently curated bacterial interactions are preferable.

MeSH can describe literature-linked bacterial functions or concepts when an appropriate mapping exists. It is less comprehensive for non-model bacteria and does not establish pathway activation. Choose local mapping and annotation source **MeSH**, with columns `gene_id`, `term_id`, `term_name` and optional `source` set to `MeSH`. Term IDs must be D/C descriptor IDs, descriptions are required, and mapping gene IDs must already match the DE table. Record species/taxon, mapping source (for example gene2pubmed/gendoo or a documented orthology transfer), release and identifier conversion. Confirm that mapping under **Optional network / MeSH inputs**. ORA and the existing ranked GSEA engines operate on these supplied sets; no human MeSH database, implicit orthology conversion or remote download is substituted. This custom-set route does not require the meshes package. A MeSHDb/Entrez mapping must be exported and explicitly translated to the bacterial DE IDs before import.

These optional analyses apply to future runs only. Opening an existing report does not run them or alter saved p-values.

The report offers **Gene To Term Expression Heatmap** (DE sheet selection selects a gene and its saved associated enriched terms) and **Term To Gene Expression Heatmap** (term selection displays member profiles). Both use gene-wise z scores of retained expression. Memberships refer to saved foreground genes or GSEA leading edges; absent expression or absent memberships are stated explicitly. Run evidence is grouped by mapping, set-size filtering, support, propagation, availability and expression.


## Download NSEA and MeSH inputs inside the Functional module

Expand **NSEA networks and MeSH databases**. The bundled STRING 12.5 and MeSH organism catalogues are loaded automatically. Each organism control is a type-ahead dropdown: type a full or partial bacterial name, strain, or numeric TaxID, then click the exact `Species [taxid: NCBI_TAXON_ID]` entry. There is no separate search box. When the selection changes, Portable checks the validated cache first and downloads only when the requested organism/database recipe is missing or invalid. **Reload organisms** rereads the bundled catalogue. No external browser is opened and no saved analysis is rerun. An exact-organism download never silently changes the selected species. Donor screening, when selected for analysis, is a separately reported orthology route.

STRING 12.5 offers functional or physical full-organism networks and confidence thresholds. The software downloads the network plus exact STRING aliases, converts scores from 0–1000 to positive 0–1 edge weights, and fills the NSEA input. During analysis it translates exact aliases to tested DE IDs and excludes ambiguous/missing matches. The exact-organism route does not transfer identifiers between species. Automatic donor screening and explicitly selected multi-organism orthology are separate validated routes; their coverage and inferred provenance are recorded. No selected-DEG-only network is substituted. NSEA still requires a compatible enrichit >= 0.2.7 runtime.

The default MeSH download builds a literature-based mapping from NCBI Gene → PubMed → NLM MeSH 2026 descriptors. The bacterial taxonomy list is a search aid, not a coverage guarantee; a numeric NCBI TaxID can also be entered. Exact-taxon publication-linked Gene records are validated before downloading. No linked Gene records, no publications or no indexed MeSH headings each produce a specific unavailable message. Historical Gene records may be included when they retain publication links. Only exact, unique GeneID/locus/symbol aliases that have retained annotations are imported; other species and unverified orthology are never substituted.

The automatic cache fills the mapping/network input with a SHA-256-checked bundle containing mappings, aliases and provenance. Choose the database source (`gene2pubmed`, `uniprot`, `gendoo` or `RBBH`) and, for AnnotationHub, `All` or one MeSH category (A–N, V, Z). Sources, release, cache checksum and mapping coverage are recorded with the future run. MeSH headings describe literature linked to genes; they are not evidence of a direct molecular mechanism.

The optional AnnotationHub v007 provider exposes its official organism metadata and gene2pubmed/gendoo/RBBH sources. Its database objects are currently in the provider's cold archive and can return an unavailable-file error; the software explains this instead of silently substituting a database. Users may use the default NCBI route or a validated local mapping. Importing an available AnnotationHub SQLite bundle additionally requires DBI/RSQLite.


The bundled catalogue contains organism names and taxonomy IDs, not full interaction networks or MeSH gene mappings. The MeSH list is a taxonomy search aid; mapping availability is checked for the selected exact taxon. Source, release, checksum and attribution are included under `Shared Downstream Components/Assets/Knowledge/README.md`.


## Run NSEA and MeSH alongside ORA

In panel **5. NSEA and MeSH enrichment**, enable **NSEA network-aware enrichment** and/or **MeSH enrichment**. The main **Functional annotation organism** supplies the default exact taxon. A selected organism/database is prepared automatically when the run is submitted: a valid cached bundle is reused, otherwise the background worker downloads it. The companion route never replaces the primary GO mapping.

NSEA uses STRING 12.5 networks and the signed ranking column. Automatic screening combines validated donors by default. Inferred mappings retain their donor provenance. Exact-organism mode uses the chosen species and exact aliases. MeSH uses current exact-taxon NCBI Gene–PubMed links and NLM MeSH descriptors. MeSH ORA always runs when requested; MeSH GSEA also runs when the existing ranked GSEA option is enabled. Every DE comparison is processed independently.

The Functional HTML analysis selector has **NSEA network-aware enrichment** and **MeSH enrichment** groups. **Results / availability** explains each route's outcome for the selected contrast; available plots link to their own enrichment tables. The workbook has **NSEA and MeSH status** plus each completed route's result sheets. Unsupported species, insufficient mapping, excluded gene-set sizes and failed analysis/service requests are recorded without dropping the main ORA/GSEA results. Validated donor-screening results are marked as inferred orthology; they do not relabel another species as the selected exact organism.

The qualified native runtime can use the additive enrichit 0.2.7 library under `bra-enrichment-library/<R-series>`. Setup also installs and tests the pinned engine in this separate library, leaving existing R packages in place. NSEA uses whole-pipeline permutations; the default 1,000 permutations limits attainable p-value resolution. These changes affect new runs; saved analysis statistics are preserved.


## Parallel comparisons in DE and Functional analyses

Parallel comparison execution is automatic for every new DE and Functional run. Up to six independent comparisons run concurrently, reduced by the CPUs and available RAM inside the allocated analysis environment. No mode selection is required. The log records the effective allocation and `Intermediate files/Comparison execution.json` retains it.

DE fits one shared DESeq2, edgeR or limma-voom model, then calculates contrasts concurrently. Functional enrichment shares annotation inputs, runs comparison-specific ORA/GSEA work concurrently, and uses the same bounded pool for NSEA and MeSH comparisons. KEGG/pathway and STRING comparisons also run in a bounded process pool after the first comparison prepares shared organism mappings. Shared cache updates are locked and cache files are replaced atomically; requests to each service are serialized. Functional workers retain separate output/log files; DE workers return independent tables to one writer. Combined tables retain the original comparison order. Shared downloads, co-expression model inference and final report assembly remain coordinated stages. Worker concurrency does not change thresholds, tested-gene backgrounds, FDR families or NSEA permutation counts.


## Selecting and reusing NSEA / MeSH databases

New analyses default to **Automatic screen: combine validated donors**. Donor transfer requires sequence validation, and the results are labelled inferred. Choose **Automatic screen: best coverage** or **Exact organism / selected NSEA donor** when those modes are required.

Type a full or partial bacterial species/strain name directly in the organism dropdown to see matching entries, then click the exact organism. You can also type a TaxID. Suggestions use this same dropdown, with no separate search field or native autocomplete popup; the clicked entry and its TaxID stay selected. A uniquely matching full name can be used directly. Reloading the catalogue preserves a selected entry when it is still available. The same dropdown groups downloaded and not-downloaded organisms; category headings are not organisms.

The organism dropdown itself is the only selection control required for the automatic route; there are no separate **Downloaded networks**, **Downloaded MeSH mappings**, **Download and use**, or **Use selected** steps. Existing downloads from earlier Portable runs are discovered automatically. Downloads are stored under `User Data/RuntimeData/<user scope>/knowledge-downloads`; the same organism, network type, confidence score or MeSH provider/source is reused when its files, manifest and SHA-256 checksums are valid. Incomplete or changed files are rejected and re-fetched. Automatic selection requires no separate cache-selection or source/release field. Provenance is saved with the cache and analysis. Deliberately supplied local resources remain subject to identifier and coverage checks.

An organism catalogue entry does not establish MeSH coverage. A missing publication-linked mapping is reported separately with the selected species and TaxID. Failed downloads are not shown as available cached mappings. Exact-organism downloads never silently substitute another species. Combined-donor screening deliberately uses validated related-organism evidence and labels that evidence as inferred.


## Automatic MeSH source fallback

**Automatic: NCBI / UniProt** first uses exact-organism NCBI Gene-to-PubMed links. If those links or usable MeSH headings are absent, it retrieves reviewed UniProtKB/Swiss-Prot proteins for the same exact TaxID, follows the publication references attached to each protein, and derives MeSH associations from those PubMed records. This is a derived literature mapping, not a prebuilt MeSHDb or orthology transfer. Network/service errors are reported separately and never trigger species substitution.

UniProt snapshots, gene/protein aliases, evidence source and database release are cached in the local knowledge-download cache and recorded in the run status/provenance. Automatic MeSH ORA/GSEA companions use the actual source selected during preparation. Imports match exact UniProt accessions, gene/locus names and listed protein cross-references; ambiguous matches are excluded. A different bacterium's mapping cannot be used by relabeling the species.

Reviewed coverage can be sparse even for a listed bacterium. Check the actual mapped/tested-gene counts and gene-set-size exclusions in the run's provenance. Database catalogue membership does not guarantee an enrichment result.
