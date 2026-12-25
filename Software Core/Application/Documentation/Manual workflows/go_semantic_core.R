#!/usr/bin/env Rscript
# CORE-ONLY custom bacterial GO semantic matrices; no enrichment or online queries.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L || file.exists(args[[4]])) stop("Usage: Rscript go_semantic_core.R DIRECT_GO_mapping.tsv GO_results.tsv BP|MF|CC NEW_OUTPUT")
for (package in c("GOSemSim", "GO.db", "AnnotationDbi", "jsonlite", "Rcpp")) {
  if (!requireNamespace(package, quietly = TRUE)) stop("Missing installed package: ", package)
}
# Explicitly load the installed compiled-call provider in this standalone session.
suppressPackageStartupMessages(library(Rcpp))
branch <- toupper(args[[3]])
if (!branch %in% c("BP", "MF", "CC")) stop("Choose one ontology: BP, MF or CC")
mapping <- read.delim(args[[1]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = "character")
result <- read.delim(args[[2]], check.names = FALSE, stringsAsFactors = FALSE)
if (!all(c("gene_id", "term_id") %in% names(mapping)) || !"ID" %in% names(result)) stop("Mapping needs gene_id,term_id; result needs ID")
if (anyNA(mapping$gene_id) || any(!nzchar(mapping$gene_id)) || anyNA(mapping$term_id) || anyNA(result$ID)) stop("Nonblank gene/GO identifiers required")
ids <- unique(c(mapping$term_id, result$ID))
if (any(!grepl("^GO:[0-9]{7}$", ids)) || !all(ids %in% AnnotationDbi::keys(GO.db::GO.db, keytype = "GOID"))) stop("Genuine IDs in installed GO.db required")
nodes <- AnnotationDbi::select(GO.db::GO.db, keys = ids, keytype = "GOID", columns = c("TERM", "ONTOLOGY"))
nodes <- setNames(unique(nodes[c("GOID", "TERM", "ONTOLOGY")]), c("GO_ID", "term", "ontology"))
annotation <- unique(data.frame(GENE = mapping$gene_id, GO = mapping$term_id,
  ONTOLOGY = nodes$ontology[match(mapping$term_id, nodes$GO_ID)]))
annotation <- annotation[annotation$ONTOLOGY == branch & !is.na(annotation$ONTOLOGY), , drop = FALSE]
terms <- unique(as.character(result$ID[result$ID %in% nodes$GO_ID[nodes$ontology == branch]]))
if (length(terms) < 2L || !nrow(annotation)) stop("Need two result terms and direct annotations in this ontology")
sem_data <- GOSemSim::godata(annoDb = annotation, ont = branch, computeIC = TRUE)
if (!dir.create(args[[4]], recursive = TRUE)) stop("Cannot create NEW output")
methods <- c("Lin", "Wang", "Resnik", "Rel", "Jiang")
provenance <- list(engine = "GOSemSim", ontology = branch,
  package_version = as.character(packageVersion("GOSemSim")), methods = list(),
  scope = "CORE-ONLY; direct bacterial annotation; term similarity only; no new enrichment")
for (metric in methods) {
  mat <- as.matrix(GOSemSim::mgoSim(terms, terms, semData = sem_data, measure = metric, combine = NULL))
  if (!identical(dim(mat), c(length(terms), length(terms)))) stop("Returned matrix dimensions differ from requested terms")
  # Strict tutorial scope: reject omitted/reordered IDs instead of inventing scores.
  if (is.null(rownames(mat)) && is.null(colnames(mat))) dimnames(mat) <- list(terms, terms)
  if (!identical(rownames(mat), terms) || !identical(colnames(mat), terms)) stop("Returned GO IDs differ from requested order")
  write.table(data.frame(term_id = terms, mat, check.names = FALSE),
    file.path(args[[4]], paste0("go_gosemsim_matrix_", metric, ".tsv")),
    sep = "\t", quote = FALSE, row.names = FALSE, na = "NA")
  provenance$methods[[metric]] <- list(status = if (all(is.finite(mat))) "complete" else "partial",
    terms = length(terms), missing_scores = sum(!is.finite(mat)))
}
write.table(nodes, file.path(args[[4]], "go_ontology_nodes.tsv"), sep = "\t", quote = FALSE, row.names = FALSE, na = "")
jsonlite::write_json(provenance, file.path(args[[4]], "go_semantic_provenance.json"), auto_unbox = TRUE, pretty = TRUE)
capture.output(sessionInfo(), file = file.path(args[[4]], "R_session_info.txt"))
message("CORE-ONLY semantic matrices complete; missing scores retained; raw Resnik not certified for binary cut")
