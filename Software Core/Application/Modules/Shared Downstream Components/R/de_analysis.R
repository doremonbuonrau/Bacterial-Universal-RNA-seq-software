#!/usr/bin/env Rscript
script_dir <- Sys.getenv("BACTERIAL_RNA_DOWNSTREAM_R_DIR", unset = "")
if (!nzchar(script_dir) || !file.exists(file.path(script_dir, "common.R"))) {
  script_arg <- grep("^--file=", commandArgs(trailingOnly = FALSE), value = TRUE)[1]
  script_path <- sub("^--file=", "", script_arg)
  script_path <- gsub("~+~", " ", script_path, fixed = TRUE)
  script_dir <- dirname(normalizePath(script_path, mustWork = TRUE))
}
source(file.path(script_dir, "common.R"))
source(file.path(script_dir, "de_design.R"))

cfg <- read_config()
advanced <- if (!is.null(cfg$de_advanced)) fromJSON(commandArgs(trailingOnly = TRUE)[[1]], simplifyVector = FALSE)$de_advanced else NULL
effect_threshold <- advanced$effect_threshold
if (!is.null(effect_threshold) && (!is.numeric(effect_threshold) || length(effect_threshold) != 1L ||
    !is.finite(effect_threshold) || effect_threshold <= 0 || effect_threshold > 50)) stop("Effect threshold must be above 0 and at most 50.")
out_dir <- cfg$output_dir
dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)
engine <- tolower(cfg$engine)
condition_col <- cfg$condition_column
batch_col <- if (!is.null(cfg$batch_column) && nzchar(cfg$batch_column)) cfg$batch_column else NULL
reference_level <- as.character(cfg$reference_level)
raw_test_levels <- if (!is.null(cfg$test_levels) && length(cfg$test_levels)) cfg$test_levels else cfg$test_level
test_levels <- unique(as.character(unlist(raw_test_levels)))
test_levels <- test_levels[nzchar(trimws(test_levels))]
min_count <- as.integer(cfg$min_count)
min_samples <- as.integer(cfg$min_samples)
alpha <- as.numeric(cfg$padj_cutoff)
lfc_cutoff <- as.numeric(cfg$lfc_cutoff)
if (length(alpha) != 1L || !is.finite(alpha) || alpha < 0 || alpha > 1) stop("Adjusted p-value cutoff must be a finite number between 0 and 1.")
if (length(lfc_cutoff) != 1L || !is.finite(lfc_cutoff) || lfc_cutoff < 0) stop("Absolute log2 fold-change cutoff must be a finite non-negative number.")
if (is.na(min_samples) || min_samples < 3L) stop("Minimum samples must be at least 3 for differential-expression filtering.")

safe_slug <- function(value) {
  x <- gsub("[^A-Za-z0-9._-]+", "_", trimws(as.character(value)))
  x <- gsub("_+", "_", x)
  x <- gsub("^_+|_+$", "", x)
  if (!nzchar(x)) x <- "contrast"
  substr(x, 1, 80)
}
contrast_tests <- setNames(test_levels, test_levels)
contrast_references <- setNames(rep(reference_level, length(test_levels)), test_levels)
if (as_flag(cfg$all_pairwise) && length(test_levels) > 1L) {
  pairs <- combn(test_levels, 2L, simplify = FALSE)
  for (pair in pairs) {
    key <- paste0(".pair", length(contrast_tests) + 1L)
    while (key %in% names(contrast_tests)) key <- paste0(key, "_")
    contrast_tests[[key]] <- pair[[2L]]
    contrast_references[[key]] <- pair[[1L]]
  }
}
contrast_keys <- names(contrast_tests)
contrast_label <- function(test) {
  label <- paste(contrast_tests[[test]], "versus", contrast_references[[test]])
  format_profile <- function(x) paste(paste(names(x), unlist(x), sep = "="), collapse = ", ")
  if (length(advanced$design$at)) label <- paste0(label, " at ", format_profile(advanced$design$at))
  if (length(advanced$design$against)) label <- paste0(label, " minus the same contrast at ", format_profile(advanced$design$against))
  label
}
contrast_slug <- function(test) paste0(safe_slug(contrast_tests[[test]]), "_vs_", safe_slug(contrast_references[[test]]))
if (anyDuplicated(tolower(vapply(contrast_keys, contrast_slug, character(1))))) stop("Selected treatment labels produce duplicate output names. Rename the groups to distinct filename-safe names before analysis.")

counts_df <- standardize_gene_column(read_table_auto(cfg$count_file, identifier_column = if (is.null(cfg$gene_column)) "" else cfg$gene_column), cfg$gene_column)
metadata <- standardize_sample_column(read_table_auto(cfg$metadata_file, identifier_column = c(if (is.null(cfg$sample_column)) "" else cfg$sample_column, condition_col, batch_col, unlist(advanced$design$factors))), cfg$sample_column)
if (anyDuplicated(colnames(counts_df))) stop("Matrix column names must be unique; each biological sample needs one column.")
if (!condition_col %in% colnames(metadata)) stop("Condition column not found in metadata: ", condition_col)
if (!is.null(batch_col) && !batch_col %in% colnames(metadata)) stop("Batch column not found in metadata: ", batch_col)

sample_cols <- setdiff(colnames(counts_df), "gene_id")
missing_meta <- setdiff(sample_cols, metadata$sample_id)
missing_counts <- setdiff(metadata$sample_id, sample_cols)
if (length(missing_meta)) stop("Count columns missing from metadata: ", paste(missing_meta, collapse = ", "))
if (length(missing_counts)) message("Metadata samples not present in the count matrix were ignored: ", paste(missing_counts, collapse = ", "))
metadata <- metadata[match(sample_cols, metadata$sample_id), , drop = FALSE]

count_matrix <- as.matrix(counts_df[, sample_cols, drop = FALSE])
mode(count_matrix) <- "numeric"
if (any(!is.finite(count_matrix)) || any(count_matrix < 0)) stop("Counts must be finite, non-negative numbers.")
if (any(abs(count_matrix - round(count_matrix)) > 1e-8)) stop("DESeq2, edgeR, and limma-voom require raw integer counts. TPM, FPKM, CPM, and other normalized values are not accepted.")
count_matrix <- round(count_matrix)
rownames(count_matrix) <- counts_df$gene_id

if (any(is.na(metadata[[condition_col]]) | !nzchar(trimws(as.character(metadata[[condition_col]]))))) stop("Condition values must be present for every analyzed sample.")
metadata$.condition <- factor(metadata[[condition_col]])
condition_levels <- levels(metadata$.condition)
if (!reference_level %in% condition_levels) stop("Reference level not found: ", reference_level)
if (!length(test_levels)) stop("Select at least one test level.")
if (any(!test_levels %in% condition_levels)) stop("Test level(s) not found: ", paste(test_levels[!test_levels %in% condition_levels], collapse = ", "))
if (reference_level %in% test_levels) stop("The reference level cannot also be selected as a treatment/test level.")
metadata$.condition <- relevel(metadata$.condition, ref = reference_level)

reference_count <- sum(as.character(metadata$.condition) == reference_level)
if (reference_count < 3L) stop("At least three biological samples are required in the reference level '", reference_level, "'.")
for (test_level in test_levels) {
  test_count <- sum(as.character(metadata$.condition) == test_level)
  if (test_count < 3L) stop("At least three biological samples are required in test level '", test_level, "'. Detected ", test_count, ".")
}

if (!is.null(batch_col)) {
  if (any(is.na(metadata[[batch_col]]) | !nzchar(trimws(as.character(metadata[[batch_col]]))))) stop("Batch values must be present for every analyzed sample when a batch column is selected.")
  metadata$.batch <- factor(metadata[[batch_col]])
  if (nlevels(metadata$.batch) < 2L) stop("The selected batch column has fewer than two levels. Choose no batch or a valid batch variable.")
}

keep <- rowSums(count_matrix >= min_count) >= min_samples
if (sum(keep) < 2L) stop("Too few genes passed the low-count filter. Reduce the filtering thresholds or inspect the count matrix.")
filtered <- count_matrix[keep, , drop = FALSE]
write_tsv(data.frame(gene_id = rownames(filtered), filtered, check.names = FALSE), file.path(out_dir, "filtered_raw_counts.tsv"))

design_spec <- make_de_design(metadata, batch_col, advanced$design, reference_level, test_levels)
metadata <- design_spec$metadata
design_formula <- design_spec$formula
design_check <- design_spec$matrix
if (qr(design_check)$rank < ncol(design_check)) stop("The design matrix is not full rank. Condition and batch may be confounded, or one factor level may be redundant.")
if (nrow(design_check) <= ncol(design_check)) stop("The design has no residual degrees of freedom.")
write_tsv(data.frame(sample_id = metadata$sample_id, design_check, check.names = FALSE), file.path(out_dir, "de_design_matrix.tsv"))
contrast_weights <- function(key) {
  weight <- function(level) {
    if (level == reference_level) return(rep(0, ncol(design_check)))
    if (!is.null(design_spec$contrasts)) return(unname(design_spec$contrasts[[level]]))
    value <- rep(0, ncol(design_check))
    value[condition_coefficient(design_check, level, "DE")] <- 1
    value
  }
  weight(contrast_tests[[key]]) - weight(contrast_references[[key]])
}
if (!is.null(design_spec$contrasts)) {
  weights <- do.call(rbind, lapply(contrast_keys, contrast_weights))
  colnames(weights) <- colnames(design_check)
  write_tsv(data.frame(contrast = vapply(contrast_keys, contrast_label, character(1)), weights, check.names = FALSE),
            file.path(out_dir, "de_contrast_weights.tsv"))
}
effect_results <- list()
save_effect <- function(test, method, gene, lfc, pvalue, padj) {
  data.frame(contrast = contrast_label(test), method = method,
    absolute_log2_threshold = effect_threshold, gene_id = gene, log2FoldChange = lfc,
    pvalue = pvalue, padj = padj, passes_fdr = !is.na(padj) & padj <= alpha)
}
deseq_contrast <- function(test) {
  if (is.null(design_spec$contrasts)) return(c(".condition", contrast_tests[[test]], contrast_references[[test]]))
  contrast_weights(test)
}
message("Engine: ", engine)
message("Design: ", deparse(design_formula))
message("Contrasts: ", paste(vapply(contrast_keys, contrast_label, character(1)), collapse = "; "))

results <- list()
normalized <- NULL
plot_expression <- NULL
method_label <- NULL

add_wald_intervals <- function(result, estimate, se) {
  valid <- is.finite(estimate) & is.finite(se) & se > 0
  half_width <- stats::qnorm(0.975) * se
  result$wald_log2fc <- ifelse(is.finite(estimate), estimate, NA_real_)
  result$wald_95_low <- ifelse(valid, estimate - half_width, NA_real_)
  result$wald_95_high <- ifelse(valid, estimate + half_width, NA_real_)
  result
}

edger_wald_information <- function(fit) {
  design <- fit$design
  mu <- fit$fitted.values
  # Share contrast-independent matrices with forked workers; retain the original
  # calculation for designs whose cache would exceed 128 MiB.
  cache_bytes <- nrow(mu) * (8 * as.double(ncol(design))^2 + 256)
  if (!is.finite(cache_bytes) || cache_bytes > 128 * 1024^2) return(NULL)
  dispersion <- fit$dispersion
  if (!is.null(fit$average.ql.dispersion)) dispersion <- dispersion / fit$average.ql.dispersion
  information_weight <- mu / (1 + mu * dispersion)
  if (!is.null(fit$weights)) information_weight <- information_weight * fit$weights
  posterior <- rep_len(fit$s2.post, nrow(mu))
  lapply(seq_len(nrow(mu)), function(i) {
    if (!is.finite(posterior[i]) || posterior[i] <= 0) return(NULL)
    weights <- information_weight[i, ]
    if (any(!is.finite(weights) | weights < 0) || !any(weights > 0)) return(NULL)
    information <- crossprod(design * sqrt(weights))
    if (rcond(information) < 1e-12) return(NULL)
    information
  })
}

edger_wald_intervals <- function(result, fit, selection, information_cache = NULL) {
  design <- fit$design
  contrast <- selection$contrast
  if (is.null(contrast)) contrast <- diag(ncol(design))[, selection$coef]
  coefficients <- fit$unshrunk.coefficients
  if (is.null(coefficients)) coefficients <- fit$coefficients
  index <- match(result$gene_id, rownames(coefficients))
  estimate <- drop(coefficients[index, , drop = FALSE] %*% contrast) / log(2)
  # Match the working negative-binomial dispersion used by edgeR's QL fit.
  dispersion <- fit$dispersion
  if (!is.null(fit$average.ql.dispersion)) dispersion <- dispersion / fit$average.ql.dispersion
  mu <- fit$fitted.values
  if (is.null(information_cache)) {
    information_weight <- mu / (1 + mu * dispersion)
    if (!is.null(fit$weights)) information_weight <- information_weight * fit$weights
  }
  posterior <- rep_len(fit$s2.post, nrow(mu))
  se <- vapply(index, function(i) {
    if (is.na(i) || !is.finite(posterior[i]) || posterior[i] <= 0) return(NA_real_)
    if (is.null(information_cache)) {
      weights <- information_weight[i, ]
      if (any(!is.finite(weights) | weights < 0) || !any(weights > 0)) return(NA_real_)
      information <- crossprod(design * sqrt(weights))
      if (rcond(information) < 1e-12) return(NA_real_)
    } else {
      information <- information_cache[[i]]
      if (is.null(information)) return(NA_real_)
    }
    variance <- sum(contrast * solve(information, contrast)) * posterior[i]
    if (!is.finite(variance) || variance <= 0) return(NA_real_)
    sqrt(variance) / log(2)
  }, numeric(1))
  add_wald_intervals(result, estimate, se)
}

order_result <- function(result) {
  result <- result[order(result$padj, result$pvalue, na.last = TRUE), , drop = FALSE]
  rownames(result) <- NULL
  result
}

verified_deseq2_coefficient <- function(dds, res, contrast) {
  unavailable <- function(reason) list(coefficient = NULL, reason = reason)
  if (length(contrast) != 3L || contrast[[1]] != ".condition") return(unavailable("Unsupported coefficient contrast"))
  metadata <- as.data.frame(SummarizedExperiment::colData(dds))
  formula <- DESeq2::design(dds)
  fitted <- attr(dds, "modelMatrix")
  names <- DESeq2::resultsNames(dds)
  original <- model.matrix(formula, metadata)
  if (!is.matrix(fitted) || !identical(colnames(fitted), names) ||
      !isTRUE(all.equal(unname(fitted), unname(original), check.attributes = FALSE))) {
    return(unavailable("Fitted coefficient matrix cannot be verified against the actual design"))
  }
  test <- reference <- metadata
  test$.condition <- factor(rep(contrast[[2]], nrow(metadata)), levels = levels(metadata$.condition))
  reference$.condition <- factor(rep(contrast[[3]], nrow(metadata)), levels = levels(metadata$.condition))
  difference <- model.matrix(formula, test) - model.matrix(formula, reference)
  if (anyNA(difference) || !all(abs(sweep(difference, 2, difference[1, ], "-")) < 1e-8)) {
    return(unavailable("Contrast is not a single design coefficient across samples/batches"))
  }
  nonzero <- which(abs(difference[1, ]) > 1e-8)
  if (length(nonzero) != 1L || abs(difference[1, nonzero] - 1) > 1e-8) {
    return(unavailable("Contrast requires multiple or reversed coefficients; select ashr/normal instead"))
  }
  coefficient <- names[[nonzero]]
  native <- DESeq2::results(dds, name = coefficient)
  if (!identical(rownames(native), rownames(res)) ||
      !isTRUE(all.equal(native$log2FoldChange, res$log2FoldChange, tolerance = 1e-7)) ||
      !isTRUE(all.equal(native$lfcSE, res$lfcSE, tolerance = 1e-7))) {
    return(unavailable("Coefficient estimates do not match the requested native contrast"))
  }
  list(coefficient = coefficient, reason = NULL)
}

deseq2_shrinkage <- function(dds, res, contrast, method = "normal",
                             available = function(package) requireNamespace(package, quietly = TRUE)) {
  selected <- tolower(as.character(method))
  provenance <- list(configured_method = method, actual_method = NULL, contrast = contrast,
    coefficient = NULL, status = "unavailable", reason = NULL,
    versions = list(DESeq2 = as.character(utils::packageVersion("DESeq2"))))
  skipped <- function(reason, status = "unavailable") {
    provenance$reason <- reason
    provenance$status <- status
    list(result = NULL, provenance = provenance)
  }
  if (length(selected) != 1L || !selected %in% c("apeglm", "ashr", "normal", "none")) return(skipped("Invalid shrinkage method; native results retained"))
  if (selected == "none") return(skipped("Shrinkage disabled by user", "not_requested"))
  if (selected %in% c("apeglm", "ashr")) {
    if (!available(selected)) return(skipped(paste("Optional package not installed:", selected)))
    provenance$versions[[selected]] <- as.character(utils::packageVersion(selected))
  }
  tryCatch({
    arguments <- list(dds = dds, res = res, type = selected, quiet = TRUE)
    if (selected == "apeglm") {
      verified <- verified_deseq2_coefficient(dds, res, contrast)
      if (is.null(verified$coefficient)) return(skipped(verified$reason))
      provenance$coefficient <- verified$coefficient
      arguments$coef <- verified$coefficient
    } else arguments$contrast <- contrast
    shrunken <- do.call(DESeq2::lfcShrink, arguments)
    frame <- as.data.frame(shrunken)
    if (!identical(rownames(frame), rownames(res))) stop("Shrinkage row identity/order mismatch")
    provenance$actual_method <- selected
    provenance$status <- "complete"
    list(result = frame, provenance = provenance)
  }, error = function(error) skipped(conditionMessage(error), "failed"))
}

shrinkage_provenance <- list()

if (engine == "deseq2") {
  check_packages(c("DESeq2"))
  suppressPackageStartupMessages(library(DESeq2))
  dds <- call_with_advanced_options(
    DESeq2::DESeqDataSetFromMatrix,
    list(countData = filtered, colData = metadata, design = design_formula),
    cfg, "deseq2_dataset", "DESeq2::DESeqDataSetFromMatrix",
    protected = c("countData", "colData", "design", "tidy")
  )
  dds <- call_with_advanced_options(
    DESeq2::DESeq,
    list(object = dds, quiet = FALSE),
    cfg, "deseq2_deseq", "DESeq2::DESeq",
    protected = c("object", "full", "reduced")
  )
  fitted_design <- attr(dds, "modelMatrix")
  if (!is.null(design_spec$contrasts) &&
      (!identical(dim(fitted_design), dim(design_check)) || !isTRUE(all.equal(as.numeric(fitted_design), as.numeric(design_check))))) {
    stop("DESeq2 fitted a different design matrix. Advanced contrasts require the ordinary model matrix.")
  }
  parts <- comparison_apply(contrast_keys, function(contrast_key) {
    effect_result <- NULL
    test_level <- contrast_tests[[contrast_key]]
    contrast_reference <- contrast_references[[contrast_key]]
    res <- call_with_advanced_options(
      DESeq2::results,
      list(object = dds, contrast = deseq_contrast(contrast_key), alpha = alpha),
      cfg, "deseq2_results", "DESeq2::results",
      protected = c("object", "contrast", "name", "alpha", "format", "tidy")
    )
    if (!is.null(effect_threshold)) {
      args <- list(object = dds, contrast = deseq_contrast(contrast_key), alpha = alpha,
        lfcThreshold = effect_threshold, altHypothesis = "greaterAbs")
      options <- advanced_package_options(cfg, "deseq2_results")
      for (key in intersect(names(options), c("independentFiltering", "pAdjustMethod", "cooksCutoff"))) args[[key]] <- options[[key]]
      effect <- do.call(DESeq2::results, args)
      effect_result <- save_effect(contrast_key, "DESeq2 greaterAbs", rownames(effect), effect$log2FoldChange, effect$pvalue, effect$padj)
    }
    result <- as.data.frame(res)
    result <- add_wald_intervals(result, result$log2FoldChange, result$lfcSE)
    # Shrunken fold changes are useful for ranking and visual comparison when
    # low-count genes have unstable maximum-likelihood estimates.  Preserve the
    # analysis-native log2FoldChange used by the established significance rules,
    # and add a separate column so this diagnostic cannot silently change which
    # genes pass the user's threshold.
    shrinkage <- if (!is.null(design_spec$contrasts)) {
      list(result = NULL, provenance = list(status = "unavailable", reason = "Advanced numerical contrast"))
    } else deseq2_shrinkage(dds, res, c(".condition", test_level, contrast_reference),
      method = if (is.null(cfg$deseq2_shrinkage_method)) "normal" else cfg$deseq2_shrinkage_method)
    message("DESeq2 shrinkage ", contrast_label(contrast_key), ": configured=", shrinkage$provenance$configured_method,
      "; actual=", if (is.null(shrinkage$provenance$actual_method)) "none" else shrinkage$provenance$actual_method,
      "; status=", shrinkage$provenance$status, "; coefficient=", shrinkage$provenance$coefficient,
      "; reason=", shrinkage$provenance$reason,
      "; versions=", paste(names(shrinkage$provenance$versions), unlist(shrinkage$provenance$versions), collapse = ", "))
    if (!is.null(shrinkage$result)) {
      result$shrunkenLog2FoldChange <- shrinkage$result$log2FoldChange
      result$log2FoldChange_shrunken <- result$shrunkenLog2FoldChange
      if ("lfcSE" %in% colnames(shrinkage$result)) result$lfcSE_shrunken <- shrinkage$result$lfcSE
    }
    result$gene_id <- rownames(result)
    result <- result[, c("gene_id", setdiff(colnames(result), "gene_id")), drop = FALSE]
    list(result = order_result(result), effect = effect_result, shrinkage = shrinkage$provenance)
  }, cfg)
  results <- lapply(parts, `[[`, "result")
  effect_results <- Filter(Negate(is.null), lapply(parts, `[[`, "effect"))
  shrinkage_provenance <- setNames(lapply(parts, `[[`, "shrinkage"), vapply(contrast_keys, contrast_label, character(1)))
  normalized <- call_with_advanced_options(
    DESeq2::counts,
    list(object = dds, normalized = TRUE),
    cfg, "deseq2_counts", "DESeq2::counts",
    protected = c("object", "normalized")
  )
  plot_expression <- log2(normalized + 1)
  method_label <- "DESeq2"
  capture.output({
    cat("DESeq2 size factors\n")
    print(sizeFactors(dds))
    cat("\nContrasts\n")
    for (contrast_key in contrast_keys) {
    test_level <- contrast_tests[[contrast_key]]
    contrast_reference <- contrast_references[[contrast_key]]
      cat("\n", contrast_label(contrast_key), "\n", sep = "")
      print(summary(DESeq2::results(dds, contrast = deseq_contrast(contrast_key), alpha = alpha)))
    }
  }, file = file.path(out_dir, "model_diagnostics.txt"))
} else if (engine == "edger") {
  check_packages(c("edgeR"))
  suppressPackageStartupMessages(library(edgeR))
  design <- model.matrix(design_formula, data = metadata)
  y <- call_with_advanced_options(
    edgeR::DGEList, list(counts = filtered), cfg, "edger_dge_list", "edgeR::DGEList",
    protected = c("counts", "group", "lib.size", "norm.factors", "samples", "genes")
  )
  keep_edger <- call_with_advanced_options(
    edgeR::filterByExpr, list(y = y, design = design), cfg, "edger_filter_by_expr", "edgeR::filterByExpr",
    protected = c("y", "design", "group", "lib.size")
  )
  y <- y[keep_edger, , keep.lib.sizes = FALSE]
  y <- call_with_advanced_options(
    edgeR::calcNormFactors, list(object = y, method = "TMM"), cfg,
    "edger_calc_norm_factors", "edgeR::calcNormFactors", protected = "object"
  )
  y <- call_with_advanced_options(
    edgeR::estimateDisp, list(y = y, design = design, robust = TRUE), cfg,
    "edger_estimate_disp", "edgeR::estimateDisp", protected = c("y", "design")
  )
  fit <- call_with_advanced_options(
    edgeR::glmQLFit, list(y = y, design = design, robust = TRUE), cfg,
    "edger_glm_ql_fit", "edgeR::glmQLFit", protected = c("y", "design")
  )
  edge_cpm <- call_with_advanced_options(
    edgeR::cpm, list(y = y, normalized.lib.sizes = TRUE, log = FALSE), cfg,
    "edger_cpm_normalized", "edgeR::cpm [normalized matrix]", protected = c("y", "log")
  )
  if (length(y$tagwise.dispersion) == nrow(y) && length(y$AveLogCPM) == nrow(y)) {
    write_tsv(data.frame(gene_id = rownames(y), mean_log2_cpm = y$AveLogCPM,
                        tagwise_dispersion = y$tagwise.dispersion), file.path(out_dir, "edger_tagwise_dispersion.tsv"))
  }
  wald_information <- if (length(contrast_keys) > 1L) edger_wald_information(fit) else NULL
  parts <- comparison_apply(contrast_keys, function(contrast_key) {
    effect_result <- NULL
    test_level <- contrast_tests[[contrast_key]]
    contrast_reference <- contrast_references[[contrast_key]]
    selection <- if (is.null(design_spec$contrasts) && contrast_reference == reference_level) {
      list(coef = condition_coefficient(design, test_level, "edgeR"))
    } else list(contrast = contrast_weights(contrast_key))
    if (!is.null(effect_threshold)) {
      effect <- do.call(edgeR::glmTreat, c(list(glmfit = fit, lfc = effect_threshold, null = "worst.case"), selection))
      effect <- edgeR::topTags(effect, n = Inf, sort.by = "none")$table
      effect_result <- save_effect(contrast_key, "edgeR glmTreat worst.case", rownames(effect), effect$logFC, effect$PValue, effect$FDR)
    }
    test <- call_with_advanced_options(
      edgeR::glmQLFTest, c(list(glmfit = fit), selection), cfg,
      "edger_glm_ql_test", "edgeR::glmQLFTest", protected = c("glmfit", "coef", "contrast")
    )
    tab <- call_with_advanced_options(
      edgeR::topTags, list(object = test, n = Inf, sort.by = "none"), cfg,
      "edger_top_tags", "edgeR::topTags", protected = c("object", "n", "sort.by")
    )$table
    result <- data.frame(
      gene_id = rownames(tab),
      baseMean = rowMeans(edge_cpm[rownames(tab), , drop = FALSE]),
      log2FoldChange = tab$logFC,
      stat = sign(tab$logFC) * sqrt(tab$F),
      pvalue = tab$PValue,
      padj = tab$FDR,
      logCPM = tab$logCPM,
      check.names = FALSE
    )
    result <- edger_wald_intervals(result, fit, selection, wald_information)
    list(result = order_result(result), effect = effect_result)
  }, cfg)
  results <- lapply(parts, `[[`, "result")
  effect_results <- Filter(Negate(is.null), lapply(parts, `[[`, "effect"))
  normalized <- edge_cpm
  plot_expression <- call_with_advanced_options(
    edgeR::cpm, list(y = y, normalized.lib.sizes = TRUE, log = TRUE, prior.count = 2), cfg,
    "edger_cpm_plot", "edgeR::cpm [plot matrix]", protected = c("y", "log")
  )
  method_label <- "edgeR quasi-likelihood"
  capture.output({
    cat("edgeR normalization factors\n")
    print(y$samples)
    cat("\nDesign matrix\n")
    print(design)
    cat("\nDispersion summary\n")
    print(summary(y$tagwise.dispersion))
    cat("\nContrasts\n")
    print(vapply(contrast_keys, contrast_label, character(1)))
  }, file = file.path(out_dir, "model_diagnostics.txt"))
} else if (engine %in% c("limma", "limma-voom", "voom")) {
  check_packages(c("edgeR", "limma"))
  suppressPackageStartupMessages({library(edgeR); library(limma)})
  design <- model.matrix(design_formula, data = metadata)
  y <- call_with_advanced_options(
    edgeR::DGEList, list(counts = filtered), cfg, "limma_dge_list", "edgeR::DGEList [limma-voom]",
    protected = c("counts", "group", "lib.size", "norm.factors", "samples", "genes")
  )
  keep_voom <- call_with_advanced_options(
    edgeR::filterByExpr, list(y = y, design = design), cfg,
    "limma_filter_by_expr", "edgeR::filterByExpr [limma-voom]", protected = c("y", "design", "group", "lib.size")
  )
  y <- y[keep_voom, , keep.lib.sizes = FALSE]
  y <- call_with_advanced_options(
    edgeR::calcNormFactors, list(object = y), cfg,
    "limma_calc_norm_factors", "edgeR::calcNormFactors [limma-voom]", protected = "object"
  )
  v <- call_with_advanced_options(
    limma::voom, list(counts = y, design = design, plot = FALSE), cfg,
    "limma_voom", "limma::voom", protected = c("counts", "design", "plot")
  )
  fit <- call_with_advanced_options(
    limma::lmFit, list(object = v, design = design), cfg,
    "limma_lm_fit", "limma::lmFit", protected = c("object", "design")
  )
  unmoderated <- fit
  moderate <- function(fit) call_with_advanced_options(
    limma::eBayes, list(fit = fit, robust = TRUE), cfg,
    "limma_ebayes", "limma::eBayes", protected = "fit"
  )
  fit <- moderate(fit)
  limma_cpm <- call_with_advanced_options(
    edgeR::cpm, list(y = y, normalized.lib.sizes = TRUE, log = FALSE), cfg,
    "limma_cpm_normalized", "edgeR::cpm [limma-voom normalized matrix]", protected = c("y", "log")
  )
  parts <- comparison_apply(contrast_keys, function(contrast_key) {
    effect_result <- NULL
    test_level <- contrast_tests[[contrast_key]]
    contrast_reference <- contrast_references[[contrast_key]]
    model <- fit
    raw_model <- unmoderated
    if (is.null(design_spec$contrasts) && contrast_reference == reference_level) {
      coef_index <- condition_coefficient(design, test_level, "limma")
    } else {
      parameterization <- limma::contrastAsCoef(design, matrix(contrast_weights(contrast_key), ncol = 1L))
      raw_model <- call_with_advanced_options(
        limma::lmFit, list(object = v, design = parameterization$design), cfg,
        "limma_lm_fit", "limma::lmFit [contrast coefficient]", protected = c("object", "design")
      )
      model <- moderate(raw_model)
      coef_index <- parameterization$coef[[1L]]
    }
    if (!is.null(effect_threshold)) {
      options <- advanced_package_options(cfg, "limma_ebayes")
      args <- list(fit = raw_model, lfc = effect_threshold, robust = TRUE)
      for (key in intersect(names(options), c("trend", "robust", "winsor.tail.p"))) args[[key]] <- options[[key]]
      effect <- limma::topTreat(do.call(limma::treat, args), coef = coef_index, number = Inf, sort.by = "none")
      effect_result <- save_effect(contrast_key, "limma TREAT", rownames(effect), effect$logFC, effect$P.Value, effect$adj.P.Val)
    }
    tab <- call_with_advanced_options(
      limma::topTable, list(fit = model, coef = coef_index, number = Inf, sort.by = "none"), cfg,
      "limma_top_table", "limma::topTable", protected = c("fit", "coef", "number", "sort.by")
    )
    result <- data.frame(
      gene_id = rownames(tab),
      baseMean = rowMeans(limma_cpm[rownames(tab), , drop = FALSE]),
      log2FoldChange = tab$logFC,
      lfcSE = if ("t" %in% colnames(tab)) abs(tab$logFC / tab$t) else NA_real_,
      stat = tab$t,
      pvalue = tab$P.Value,
      padj = tab$adj.P.Val,
      AveExpr = tab$AveExpr,
      check.names = FALSE
    )
    fit_rows <- match(result$gene_id, rownames(model$coefficients))
    model_se <- model$stdev.unscaled[fit_rows, coef_index] * sqrt(model$s2.post[fit_rows])
    result <- add_wald_intervals(result, result$log2FoldChange, model_se)
    list(result = order_result(result), effect = effect_result)
  }, cfg)
  results <- lapply(parts, `[[`, "result")
  effect_results <- Filter(Negate(is.null), lapply(parts, `[[`, "effect"))
  normalized <- limma_cpm
  plot_expression <- v$E
  method_label <- "limma-voom"
  capture.output({
    cat("limma-voom design matrix\n")
    print(design)
    cat("\nEmpirical Bayes summary\n")
    print(summary(decideTests(fit)))
    cat("\nContrasts\n")
    print(vapply(contrast_keys, contrast_label, character(1)))
  }, file = file.path(out_dir, "model_diagnostics.txt"))
} else {
  stop("Unknown differential-expression engine: ", engine)
}

if (!length(results)) stop("No differential-expression contrast was generated.")
if (length(effect_results)) write_tsv(do.call(rbind, effect_results), file.path(out_dir, "de_effect_threshold.tsv"))
first_test <- contrast_keys[[1]]
first_result <- results[[first_test]]
write_tsv(first_result, file.path(out_dir, "differential_expression.tsv"))
write_tsv(data.frame(gene_id = rownames(normalized), normalized, check.names = FALSE), file.path(out_dir, "normalized_counts.tsv"))
write_tsv(data.frame(gene_id = rownames(plot_expression), plot_expression, check.names = FALSE), file.path(out_dir, "plot_expression_matrix.tsv"))
write_tsv(metadata, file.path(out_dir, "analysis_metadata.tsv"))

# Batch correction is used only for exploratory visualization and sample
# diagnostics.  Differential-expression inference above continues to model the
# batch term directly in the count-based design, which is the statistically
# appropriate source of p-values and fold changes.  The condition design is
# preserved so biological group differences are not deliberately subtracted.
batch_corrected_for_plots <- FALSE
if (!is.null(batch_col) && is.null(design_spec$contrasts)) {
  check_packages(c("limma"))
  preserve_condition <- model.matrix(~ .condition, data = metadata)
  adjusted_plot_expression <- limma::removeBatchEffect(
    plot_expression,
    batch = metadata$.batch,
    design = preserve_condition
  )
  write_tsv(
    data.frame(gene_id = rownames(adjusted_plot_expression), adjusted_plot_expression, check.names = FALSE),
    file.path(out_dir, "batch_corrected_plot_expression.tsv")
  )
  batch_corrected_for_plots <- TRUE
}

contrast_summaries <- list()
long_parts <- list()
manifest_rows <- list()
for (contrast_key in contrast_keys) {
    test_level <- contrast_tests[[contrast_key]]
    contrast_reference <- contrast_references[[contrast_key]]
  result <- results[[contrast_key]]
  label <- contrast_label(contrast_key)
  slug <- contrast_slug(contrast_key)
  sig <- !is.na(result$padj) & result$padj <= alpha & abs(result$log2FoldChange) >= lfc_cutoff
  contrast_summaries[[length(contrast_summaries) + 1L]] <- list(
    contrast = label,
    test_level = test_level,
    reference_level = contrast_reference,
    tested_genes = nrow(result),
    significant_genes = sum(sig),
    upregulated = sum(sig & result$log2FoldChange > 0, na.rm = TRUE),
    downregulated = sum(sig & result$log2FoldChange < 0, na.rm = TRUE)
  )
  part <- result
  part$contrast <- label
  part$test_level <- test_level
  part$reference_level <- contrast_reference
  part <- part[, c("gene_id", "contrast", "test_level", "reference_level", setdiff(colnames(part), c("gene_id", "contrast", "test_level", "reference_level"))), drop = FALSE]
  long_parts[[length(long_parts) + 1L]] <- part
  if (length(contrast_keys) > 1L) {
    contrast_dir <- file.path(out_dir, "contrasts")
    dir.create(contrast_dir, recursive = TRUE, showWarnings = FALSE)
    filename <- paste0("differential_expression__", slug, ".tsv")
    write_tsv(result, file.path(contrast_dir, filename))
    manifest_rows[[length(manifest_rows) + 1L]] <- data.frame(
      contrast = label, test_level = test_level, reference_level = contrast_reference,
      contrast_id = slug, file = file.path("contrasts", filename), stringsAsFactors = FALSE
    )
  }
}

if (length(contrast_keys) > 1L) {
  long_result <- do.call(rbind, long_parts)
  write_tsv(long_result, file.path(out_dir, "differential_expression_long.tsv"))
  manifest <- do.call(rbind, manifest_rows)
  write_tsv(manifest, file.path(out_dir, "contrast_manifest.tsv"))

  base <- results[[first_test]][, intersect(c("gene_id", "baseMean"), colnames(results[[first_test]])), drop = FALSE]
  if (!"gene_id" %in% colnames(base)) base$gene_id <- results[[first_test]]$gene_id
  combined <- base
  metric_names <- c("log2FoldChange", "shrunkenLog2FoldChange", "log2FoldChange_shrunken", "lfcSE_shrunken", "lfcSE", "stat", "pvalue", "padj", "wald_log2fc", "wald_95_low", "wald_95_high")
  for (contrast_key in contrast_keys) {
    test_level <- contrast_tests[[contrast_key]]
    contrast_reference <- contrast_references[[contrast_key]]
    slug <- contrast_slug(contrast_key)
    result <- results[[contrast_key]]
    indexed <- result[match(combined$gene_id, result$gene_id), , drop = FALSE]
    for (metric in metric_names) {
      if (metric %in% colnames(indexed)) combined[[paste0(metric, "__", slug)]] <- indexed[[metric]]
    }
  }
  write_tsv(combined, file.path(out_dir, "differential_expression_all_contrasts.tsv"))
}

summary_obj <- list(
  module = "differential_expression",
  engine = method_label,
  design = deparse(design_formula),
  contrast = contrast_label(first_test),
  advanced_design = advanced$design,
  effect_threshold = effect_threshold,
  multi_contrast = length(contrast_keys) > 1L,
  reference_level = reference_level,
  test_levels = test_levels,
  all_pairwise = as_flag(cfg$all_pairwise),
  contrasts = contrast_summaries,
  input_genes = nrow(count_matrix),
  tested_genes = nrow(first_result),
  samples = ncol(count_matrix),
  significant_genes = contrast_summaries[[1]]$significant_genes,
  upregulated = contrast_summaries[[1]]$upregulated,
  downregulated = contrast_summaries[[1]]$downregulated,
  padj_cutoff = alpha,
  lfc_cutoff = lfc_cutoff,
  deseq2_shrunken_log2fc_column = if (engine == "deseq2") "shrunkenLog2FoldChange (diagnostic; thresholds retain analysis-native log2FoldChange)" else NULL,
  deseq2_shrinkage = if (engine == "deseq2") shrinkage_provenance else NULL,
  batch_corrected_visualization_matrix = batch_corrected_for_plots,
  advanced_package_options = if (is.null(cfg$advanced_package_options)) list() else cfg$advanced_package_options
)
write_json_file(summary_obj, file.path(out_dir, "analysis_summary.json"))
writeLines(session_lines(), file.path(out_dir, "R_session_info.txt"))
message("DE analysis complete. Contrasts: ", length(contrast_keys), "; first contrast tested genes: ", nrow(first_result), "; significant: ", contrast_summaries[[1]]$significant_genes)
