#!/usr/bin/env Rscript
# 2026-10-12 CORE-ONLY tutorial: one contrast, no batch or guided overrides.
# Native package calls mirror R/de_analysis.R. Does not create workbook/HTML.
# R4.4.3 smoke target: DESeq2 1.46.0, edgeR 4.4.0, limma 3.62.1.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L) stop("Usage: Rscript de_core.R counts.tsv metadata.tsv edger|deseq2|limma-voom NEW_OUTPUT")
engine <- args[[3]]
if (!engine %in% c("edger", "deseq2", "limma-voom")) stop("Unknown engine")
if (file.exists(args[[4]])) stop("Output already exists; choose a NEW folder")
needed <- switch(engine, edger = c("edgeR", "statmod"), deseq2 = "DESeq2", c("edgeR", "limma", "statmod"))
missing <- needed[!vapply(needed, requireNamespace, logical(1), quietly = TRUE)]
if (length(missing)) stop("Missing installed packages: ", paste(missing, collapse = ", "))
tab <- read.delim(args[[1]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = c(gene_id = "character"))
metadata <- read.delim(args[[2]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = c(sample_id = "character"))
if (!"gene_id" %in% names(tab) || !all(c("sample_id", "condition") %in% names(metadata))) stop("Required headers: gene_id; sample_id,condition")
if (anyNA(tab$gene_id) || any(!nzchar(tab$gene_id)) || anyDuplicated(tab$gene_id)) stop("Invalid/duplicate gene IDs")
if (anyNA(metadata$sample_id) || any(!nzchar(metadata$sample_id)) || anyDuplicated(metadata$sample_id)) stop("Invalid/duplicate sample IDs")
samples <- setdiff(names(tab), "gene_id")
if (!length(samples) || any(!samples %in% metadata$sample_id)) stop("Count columns must have matching metadata")
metadata <- metadata[match(samples, metadata$sample_id), , drop = FALSE]
if (anyNA(metadata$condition) || any(!nzchar(trimws(metadata$condition)))) stop("Missing condition")
if (!setequal(metadata$condition, c("Control", "Treatment"))) stop("Tutorial requires Control and Treatment only")
if (any(table(metadata$condition) < 3L)) stop("At least three biological samples per group")
counts <- as.matrix(tab[, samples, drop = FALSE]); mode(counts) <- "numeric"
if (any(!is.finite(counts)) || any(counts < 0) || any(abs(counts-round(counts)) > 1e-8)) stop("Use raw finite non-negative integer counts, not CPM/TPM/FPKM")
counts <- round(counts); rownames(counts) <- tab$gene_id
metadata$.condition <- relevel(factor(metadata$condition), ref = "Control")
rownames(metadata) <- metadata$sample_id
filtered <- counts[rowSums(counts >= 10) >= 3, , drop = FALSE]
if (nrow(filtered) < 2L) stop("Too few genes pass count10 in at least3 samples")
design <- model.matrix(~ .condition, metadata)
if (qr(design)$rank != ncol(design)) stop("Design not full rank")
if (engine == "deseq2") {
  dds <- DESeq2::DESeqDataSetFromMatrix(filtered, metadata, ~ .condition)
  dds <- DESeq2::DESeq(dds, quiet = FALSE)
  res <- DESeq2::results(dds, contrast = c(".condition", "Treatment", "Control"), alpha = 0.05)
  result <- data.frame(gene_id = rownames(res), as.data.frame(res), check.names = FALSE)
  # Separate diagnostic LFC: never replace native effect or p/padj with shrinkage.
  shrunk <- DESeq2::lfcShrink(dds, res = res, contrast = c(".condition", "Treatment", "Control"), type = "normal", quiet = TRUE)
  result$shrunkenLog2FoldChange <- shrunk$log2FoldChange
  result$log2FoldChange_shrunken <- result$shrunkenLog2FoldChange
  result$lfcSE_shrunken <- shrunk$lfcSE
  normalized <- DESeq2::counts(dds, normalized = TRUE)
  plot_expression <- log2(normalized + 1)
} else {
  y <- edgeR::DGEList(counts = filtered)
  y <- y[edgeR::filterByExpr(y, design = design), , keep.lib.sizes = FALSE]
  y <- edgeR::calcNormFactors(y, method = "TMM")
  coef_index <- match(".conditionTreatment", colnames(design))
  normalized <- edgeR::cpm(y, normalized.lib.sizes = TRUE, log = FALSE)
  if (engine == "edger") {
    y <- edgeR::estimateDisp(y, design, robust = TRUE)
    fit <- edgeR::glmQLFit(y, design, robust = TRUE)
    test <- edgeR::glmQLFTest(fit, coef = coef_index)
    native <- edgeR::topTags(test, n = Inf, sort.by = "none")$table
    result <- data.frame(gene_id = rownames(native), baseMean = rowMeans(normalized),
      log2FoldChange = native$logFC, stat = sign(native$logFC)*sqrt(native$F),
      pvalue = native$PValue, padj = native$FDR, logCPM = native$logCPM)
    plot_expression <- edgeR::cpm(y, normalized.lib.sizes = TRUE, log = TRUE, prior.count = 2)
  } else {
    v <- limma::voom(y, design, plot = FALSE)
    fit <- limma::eBayes(limma::lmFit(v, design), robust = TRUE)
    native <- limma::topTable(fit, coef = coef_index, number = Inf, sort.by = "none")
    result <- data.frame(gene_id = rownames(native), baseMean = rowMeans(normalized),
      log2FoldChange = native$logFC, lfcSE = abs(native$logFC/native$t), stat = native$t,
      pvalue = native$P.Value, padj = native$adj.P.Val, AveExpr = native$AveExpr)
    plot_expression <- v$E
  }
}
result <- result[order(result$padj, result$pvalue, na.last = TRUE), , drop = FALSE]
if (!dir.create(args[[4]], recursive = TRUE)) stop("Cannot create NEW output")
write_tsv <- function(x, name) write.table(x, file.path(args[[4]], name), sep = "\t", row.names = FALSE, quote = FALSE, na = "")
write_tsv(result, "differential_expression.tsv")
write_tsv(result[!is.na(result$padj) & result$padj <= .05 & abs(result$log2FoldChange) >= 1, , drop = FALSE], "significant_genes.tsv")
write_tsv(data.frame(gene_id = rownames(filtered), filtered, check.names = FALSE), "filtered_raw_counts.tsv")
write_tsv(data.frame(gene_id = rownames(normalized), normalized, check.names = FALSE), "normalized_counts.tsv")
write_tsv(data.frame(gene_id = rownames(plot_expression), plot_expression, check.names = FALSE), "plot_expression_matrix.tsv")
capture.output(sessionInfo(), file = file.path(args[[4]], "R_session_info.txt"))
message("CORE-ONLY tutorial complete. Tested genes: ", nrow(result))
