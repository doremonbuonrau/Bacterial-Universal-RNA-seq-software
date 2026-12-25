Bacterial downstream example data

counts_example.tsv
  240 genes by 24 samples. The first 20 genes are simulated as upregulated and the next 20 as downregulated in Treatment.

metadata_example.tsv
  Sample ID, condition, and batch for the 24 samples.

gene_coordinates_example.tsv
  Gene ID, chromosome, start, end, and strand for the interactive circular genome plot.

term2gene_example.tsv
  Custom gene-to-term mapping containing GO-like, KEGG-like, COG-like, and regulon categories.

regulators_example.tsv
  Example transcription-factor or regulator list for GENIE3.

Suggested first test

1. Differential expression
   Counts: counts_example.tsv
   Metadata: metadata_example.tsv
   Coordinates: gene_coordinates_example.tsv
   Condition: condition
   Reference: Control
   Test: Treatment
   Batch: batch

2. Combined functional analysis
   Click Use latest DE analysis results, Scan DE / functional folder, or Manual Excel input.
   The same scan loads differential_expression.tsv, normalized_counts.tsv, and analysis_metadata.tsv from step 1.
   Mapping: term2gene_example.tsv, or enable online annotation once for both analyses.
   Enrichment method: clusterProfiler ORA or fgsea for the mixed custom mapping.
   For topGO, use a GO-only mapping with genuine installed GO.db identifiers;
   KEGG/COG/regulon IDs are not GO graph nodes.
   Network method: CEMiTool, WGCNA, or GENIE3.
   Click Run all analyses once. The result folder contains one Excel workbook and
   one interactive HTML report. Current combined settings include STRING; KEGG
   mapping is controlled by its pathway settings. Online results require access
   and trustworthy organism/identifier matching.

Functional Enrichment and Co-expression example inputs.xlsx contains the complete manual-input structure in one workbook.

Guided manual Excel input

The "Manual input workbooks" folder contains one workbook for each supported analysis entry point:
Differential Expression, Functional Enrichment and Co-expression, Co-expression/Network,
STRING PPI, Pathway Database Analysis, Transcript Discovery, and TU Architecture.
Manual Excel input opens these structures directly inside the application. Pale examples appear
immediately inside empty cells and do not become input values. Type or paste real data, then choose
Use data. Excel import/export is optional, and exported workbooks contain no separate example sheets.

GUI and independently executable manual routes

Read Application/Documentation/Manual workflows/README.html and the detailed
Processing, DE, Functional and Network HTML handbooks. Recipes are CORE-ONLY;
they use new output folders and do not replace the complete GUI report workflow.
The existing populated DE, combined Functional and network XLSX examples were
accepted by manual_input_workbook.py::extract_workbook without editing them.
The empty DE/combined/network/STRING/pathway templates are correctly rejected
until user data are entered. Schema validation does not establish scientific
validity, independent replicates or adequate network sample number.
