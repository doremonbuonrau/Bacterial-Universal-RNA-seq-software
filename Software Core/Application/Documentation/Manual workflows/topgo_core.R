#!/usr/bin/env Rscript
# CORE-ONLY topGO counterpart, default tests, one explicit ontology, no overrides.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L || file.exists(args[[4]])) stop("Usage: Rscript topgo_core.R DE.tsv EFFECTIVE_GO_mapping.tsv BP|MF|CC NEW_OUTPUT")
for (package in c("topGO", "GO.db", "AnnotationDbi")) {
  if (!requireNamespace(package, quietly = TRUE)) stop("Missing installed package: ", package)
}
# annFUN.gene2GO resolves ontology lookup objects through the attached packages.
suppressPackageStartupMessages(library(topGO))
branch <- toupper(args[[3]])
if (!branch %in% c("BP", "MF", "CC")) stop("Choose one GO ontology: BP, MF or CC")
result <- read.delim(args[[1]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = c(gene_id = "character"))
mapping <- read.delim(args[[2]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = "character")
if (!all(c("gene_id", "padj", "log2FoldChange") %in% names(result))) stop("DE headers: gene_id,padj,log2FoldChange")
if (!all(c("gene_id", "term_id") %in% names(mapping))) stop("Mapping headers: gene_id,term_id")
if (anyNA(result$gene_id) || any(!nzchar(result$gene_id)) || anyDuplicated(result$gene_id)) stop("Unique nonblank DE gene IDs required")
if (anyNA(mapping$gene_id) || any(!nzchar(mapping$gene_id)) || anyNA(mapping$term_id) || any(!grepl("^GO:[0-9]{7}$", mapping$term_id))) stop("Nonblank mapped genes and genuine GO IDs required")
for (column in c("padj", "log2FoldChange")) if (!is.numeric(result[[column]])) stop("Numeric ", column, " required")
if (any(result$padj < 0 | result$padj > 1, na.rm = TRUE)) stop("padj must be in [0,1] or missing")
if (!all(mapping$term_id %in% AnnotationDbi::keys(GO.db::GO.db, keytype = "GOID"))) stop("Unknown IDs in installed GO.db")
mapping <- unique(mapping[c("gene_id", "term_id")])
universe <- intersect(result$gene_id, mapping$gene_id)
selected <- intersect(result$gene_id[is.finite(result$padj) & result$padj <= .05 & is.finite(result$log2FoldChange) & abs(result$log2FoldChange) >= 1], universe)
if (!length(selected) || length(universe) < 2L) stop("Too few eligible tested/selected genes")
gene2go <- lapply(split(mapping$term_id, mapping$gene_id), unique)
all_genes <- factor(as.integer(universe %in% selected))
names(all_genes) <- universe
go_data <- methods::new("topGOdata", ontology = branch, allGenes = all_genes,
  geneSel = function(x) x == 1L, annot = topGO::annFUN.gene2GO,
  gene2GO = gene2go, nodeSize = 3)
if (!length(topGO::usedGO(go_data))) stop("No GO terms remain in this ontology at nodeSize=3")
secondary <- topGO::runTest(go_data, algorithm = "classic", statistic = "fisher")
primary <- topGO::runTest(go_data, algorithm = "weight01", statistic = "fisher")
tab <- topGO::GenTable(go_data, secondaryResult = secondary,
  primaryResult = primary, topNodes = length(topGO::usedGO(go_data)))
parse_p <- function(x) suppressWarnings(as.numeric(sub("^<\\s*", "", as.character(x))))
output <- data.frame(ID = tab$GO.ID, Description = tab$Term, ontology = branch,
  Annotated = as.integer(tab$Annotated), Significant = as.integer(tab$Significant),
  Expected = as.numeric(tab$Expected), secondaryPvalue = parse_p(tab$secondaryResult),
  pvalue = parse_p(tab$primaryResult),
  geneID = vapply(tab$GO.ID, function(go) paste(intersect(selected,
    names(Filter(function(x) go %in% x, gene2go))), collapse = "/"), character(1)),
  Count = as.integer(tab$Significant), secondary_test = "classic/fisher",
  primary_test = "weight01/fisher", method = paste("topGO weight01 fisher", branch),
  check.names = FALSE)
# Match the suite's BH over GenTable-formatted p values, not unrounded score().
output$p.adjust <- p.adjust(output$pvalue, method = "BH")
output$qvalue <- output$p.adjust
output <- output[order(output$p.adjust, output$pvalue, output$ontology, na.last = TRUE), , drop = FALSE]
if (!dir.create(args[[4]], recursive = TRUE)) stop("Cannot create NEW output")
write_table <- function(value, name) write.table(value, file.path(args[[4]], name), sep = "\t", quote = FALSE, row.names = FALSE, na = "")
write_table(output, "native_topgo.tsv")
write_table(data.frame(gene_id = universe), "gene_universe_used.tsv")
write_table(data.frame(gene_id = selected), "selected_genes.tsv")
capture.output(sessionInfo(), file = file.path(args[[4]], "R_session_info.txt"))
message("CORE-ONLY topGO complete; one ontology, no combined report or online analysis")
