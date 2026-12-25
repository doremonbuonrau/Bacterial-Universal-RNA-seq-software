#!/usr/bin/env Rscript
# CORE-ONLY: offline custom (non-GO) ORA/fgsea, one selected-gene rule, no overrides.
# GO ancestor propagation/semantic/topGO and complete packaging use the real source.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L) stop("Usage: Rscript functional_core.R DE.tsv mapping.tsv ora|fgsea NEW_OUTPUT")
method <- args[[3]]
if (!method %in% c("ora", "fgsea")) stop("Choose ora or fgsea")
if (file.exists(args[[4]])) stop("Choose a NEW output folder")
package <- if (method == "ora") "clusterProfiler" else "fgsea"
if (!requireNamespace(package, quietly = TRUE)) stop("Missing installed package: ", package)
result <- read.delim(args[[1]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = c(gene_id = "character"))
mapping <- read.delim(args[[2]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = "character")
if (!all(c("gene_id", "log2FoldChange", "padj", "stat") %in% names(result))) stop("DE headers: gene_id,log2FoldChange,padj,stat")
if (!all(c("gene_id", "term_id", "term_name") %in% names(mapping))) stop("Mapping headers: gene_id,term_id,term_name")
if (anyNA(result$gene_id) || any(!nzchar(result$gene_id)) || anyDuplicated(result$gene_id)) stop("Unique non-empty gene IDs required")
if (anyNA(mapping$gene_id) || anyNA(mapping$term_id) || any(!nzchar(mapping$gene_id)) || any(!nzchar(mapping$term_id))) stop("Mapping IDs cannot be blank")
if (any(grepl("^GO:[0-9]{7}$", mapping$term_id))) stop("This narrow tutorial does NOT implement GO ancestor propagation; use the real enrichment entrypoint for GO IDs")
for (column in c("log2FoldChange", "padj", "stat")) {
  original <- result[[column]]; result[[column]] <- suppressWarnings(as.numeric(original))
  if (any(is.na(result[[column]]) & !is.na(original) & nzchar(as.character(original)))) stop("Non-numeric ", column)
}
universe <- intersect(unique(result$gene_id), unique(mapping$gene_id))
if (length(universe) < 2L) stop("Too few tested-and-mappable genes")
selected <- intersect(result$gene_id[!is.na(result$padj) & result$padj <= .05 & !is.na(result$log2FoldChange) & abs(result$log2FoldChange) >= 1], universe)
term2gene <- unique(mapping[, c("term_id", "gene_id")]); names(term2gene) <- c("term", "gene")
term2name <- unique(mapping[, c("term_id", "term_name")]); names(term2name) <- c("term", "name")
if (method == "ora") {
  if (!length(selected)) stop("No genes pass selected thresholds")
  native <- clusterProfiler::enricher(gene = selected, universe = universe,
    TERM2GENE = term2gene, TERM2NAME = term2name, pAdjustMethod = "BH",
    pvalueCutoff = 1, qvalueCutoff = 1, minGSSize = 3, maxGSSize = 500)
  output <- as.data.frame(native)
} else {
  ranks <- setNames(result$stat, result$gene_id)
  ranks <- sort(ranks[names(ranks) %in% universe & is.finite(ranks)], decreasing = TRUE)
  pathways <- lapply(split(term2gene$gene, term2gene$term), function(x) intersect(unique(x), names(ranks)))
  pathways <- pathways[lengths(pathways) >= 3 & lengths(pathways) <= 500]
  if (!length(pathways)) stop("No eligible gene sets")
  # Tutorial-only reproducibility: production fgsea entrypoint has no fixed seed.
  set.seed(20261012)
  native <- fgsea::fgseaMultilevel(pathways = pathways, stats = ranks,
    minSize = 3, maxSize = 500, eps = 0, scoreType = "std")
  output <- as.data.frame(native)
  output$leadingEdge <- vapply(output$leadingEdge, paste, collapse = ",", FUN.VALUE = character(1))
}
if (!dir.create(args[[4]], recursive = TRUE)) stop("Cannot create NEW output")
write.table(output, file.path(args[[4]], "native_enrichment.tsv"), sep = "\t", quote = FALSE, row.names = FALSE, na = "")
write.table(data.frame(gene_id = universe), file.path(args[[4]], "gene_universe_used.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
write.table(data.frame(gene_id = selected), file.path(args[[4]], "selected_genes.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
capture.output(sessionInfo(), file = file.path(args[[4]], "R_session_info.txt"))
message("CORE-ONLY custom ", method, " tutorial complete; terms: ", nrow(output))
