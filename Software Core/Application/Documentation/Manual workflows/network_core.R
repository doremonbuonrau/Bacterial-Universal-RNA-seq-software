#!/usr/bin/env Rscript
# CORE-ONLY: native network calls on non-negative normalized expression, no overrides.
# Full traits, bounded edge tables, annotation and report packaging use network_analysis.R.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L) stop("Usage: Rscript network_core.R expression.tsv metadata.tsv wgcna|cemitool|genie3 NEW_OUTPUT")
method <- args[[3]]
packages <- c(wgcna = "WGCNA", cemitool = "CEMiTool", genie3 = "GENIE3")
if (!method %in% names(packages)) stop("Choose wgcna, cemitool or genie3")
if (file.exists(args[[4]])) stop("Choose a NEW output folder")
if (!requireNamespace(packages[[method]], quietly = TRUE)) stop("Missing installed package: ", packages[[method]])
table <- read.delim(args[[1]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = c(gene_id = "character"))
metadata <- read.delim(args[[2]], check.names = FALSE, stringsAsFactors = FALSE, colClasses = c(sample_id = "character"))
if (!"gene_id" %in% names(table) || !"sample_id" %in% names(metadata)) stop("Required headers: gene_id / sample_id")
if (anyNA(table$gene_id) || any(!nzchar(table$gene_id)) || anyDuplicated(table$gene_id)) stop("Unique non-empty gene IDs required")
if (anyNA(metadata$sample_id) || any(!nzchar(metadata$sample_id)) || anyDuplicated(metadata$sample_id)) stop("Unique non-empty sample IDs required")
samples <- setdiff(names(table), "gene_id")
if (length(samples) < 20L) stop("This non-exploratory tutorial requires at least20 independent sample columns")
if (!all(samples %in% metadata$sample_id)) stop("Expression samples missing from metadata")
metadata <- metadata[match(samples, metadata$sample_id), , drop = FALSE]
expr <- as.matrix(table[, samples, drop = FALSE])
mode(expr) <- "numeric"
if (any(!is.finite(expr)) || any(expr < 0)) stop("Finite non-negative normalized expression required; do NOT pass already logged values")
rownames(expr) <- table$gene_id
expr <- log2(expr + 1)
keep <- is.finite(apply(expr, 1, var)) & apply(expr, 1, var) > 0 & rowMeans(expr) >= 0
expr <- expr[keep, , drop = FALSE]
if (nrow(expr) < 10L) stop("Too few variable genes")
if (nrow(expr) > 5000L) expr <- expr[order(apply(expr, 1, var), decreasing = TRUE)[seq_len(5000L)], , drop = FALSE]
diagnostics <- NULL
if (method == "wgcna") {
  # Native WGCNA internals resolve cor by name, as in the production entrypoint.
  suppressPackageStartupMessages(library(WGCNA))
  dat_expr <- t(expr)
  qc <- WGCNA::goodSamplesGenes(dat_expr, verbose = 1)
  if (!qc$allOK) dat_expr <- dat_expr[qc$goodSamples, qc$goodGenes, drop = FALSE]
  diagnostics <- WGCNA::pickSoftThreshold(dat_expr,
    powerVector = c(1:10, seq(12, 20, 2)), networkType = "signed", verbose = 1)$fitIndices
  candidates <- diagnostics$Power[diagnostics$SFT.R.sq >= .80]
  power <- if (length(candidates)) candidates[1] else diagnostics$Power[which.max(diagnostics$SFT.R.sq)]
  if (!length(power) || !is.finite(power)) power <- 6L
  native <- WGCNA::blockwiseModules(dat_expr, power = power,
    networkType = "signed", TOMType = "signed", minModuleSize = 20,
    mergeCutHeight = .25, numericLabels = FALSE, pamRespectsDendro = FALSE,
    maxBlockSize = ncol(dat_expr), verbose = 2)
  output <- data.frame(gene_id = colnames(dat_expr), module = as.character(native$colors))
} else if (method == "cemitool") {
  native <- CEMiTool::cemitool(as.data.frame(expr, check.names = FALSE),
    filter = TRUE, plot = FALSE, verbose = TRUE, cor_method = "pearson",
    network_type = "signed", min_ngen = 20)
  output <- as.data.frame(CEMiTool::module_genes(native))
} else {
  # CPU-safe tutorial differs only in worker count from GUI default4; no seeded parity claim.
  native <- GENIE3::GENIE3(exprMatr = expr, regulators = rownames(expr),
    nTrees = 1000, nCores = 1, verbose = TRUE)
  output <- GENIE3::getLinkList(native, reportMax = 5000)
}
if (!dir.create(args[[4]], recursive = TRUE)) stop("Cannot create NEW output")
write.table(output, file.path(args[[4]], "native_network.tsv"), sep = "\t", quote = FALSE, row.names = FALSE, na = "")
write.table(data.frame(gene_id = rownames(expr), expr, check.names = FALSE),
  file.path(args[[4]], "network_expression_used.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
if (!is.null(diagnostics)) write.table(diagnostics, file.path(args[[4]], "soft_threshold_diagnostics.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
saveRDS(native, file.path(args[[4]], "native_object.rds"))
capture.output(sessionInfo(), file = file.path(args[[4]], "R_session_info.txt"))
message("CORE-ONLY native ", method, " complete; rows: ", nrow(output))
