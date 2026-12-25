#!/usr/bin/env Rscript
# Cached visualization only: never run enrichment or calculate new GO similarities.
renderer_series <- paste(R.version$major, strsplit(R.version$minor, ".", fixed = TRUE)[[1]][1], sep = ".")
renderer_overlay <- Sys.getenv("BRA_GO_RENDERER_LIBRARY", file.path(dirname(dirname(R.home())), "bra-go-renderer-library", renderer_series))
if (dir.exists(renderer_overlay)) .libPaths(c(renderer_overlay, .libPaths()))
prepare_binary_cut_branch <- function(result, nodes, mat, branch, metric = "Wang", cutoff = .05, limit = 200L) {
  if (!metric %in% c("Wang", "Lin", "Rel", "Jiang")) stop("Metric is not certified normalized for binary_cut (raw Resnik is not supported).")
  if (!is.finite(cutoff) || cutoff < 0 || cutoff > 1 || !is.finite(limit) || limit < 2 || limit > 500) stop("Invalid binary-cut selection limits.")
  if (!all(c("ID", "p.adjust") %in% names(result)) || !all(c("GO_ID", "ontology", "term") %in% names(nodes))) stop("Real enrichment/ontology metadata is required.")
  if (is.null(rownames(mat)) || is.null(colnames(mat)) || anyDuplicated(rownames(mat)) || anyDuplicated(colnames(mat))) stop("Similarity IDs must be unique and explicit.")
  exclusions <- data.frame(term_id = character(), ontology = character(), reason = character())
  exclude <- function(ids, reason) {
    if (length(ids)) exclusions <<- rbind(exclusions, data.frame(term_id = ids, ontology = branch, reason = reason))
  }
  result$ID <- as.character(result$ID)
  result$p.adjust <- suppressWarnings(as.numeric(result$p.adjust))
  result <- result[order(result$p.adjust, result$ID, na.last = TRUE), , drop = FALSE]
  exclude(result$ID[duplicated(result$ID)], "duplicate enrichment ID; retained smallest FDR")
  result <- result[!duplicated(result$ID), , drop = FALSE]
  node <- match(result$ID, as.character(nodes$GO_ID))
  invalid <- is.na(node) | !grepl("^GO:[0-9]{7}$", result$ID)
  if ("obsolete" %in% names(nodes)) invalid <- invalid | (!is.na(node) & tolower(as.character(nodes$obsolete[node])) %in% c("true", "1"))
  exclude(result$ID[invalid], "unknown/obsolete/non-GO ID")
  result <- result[!invalid, , drop = FALSE]
  node <- match(result$ID, as.character(nodes$GO_ID))
  result <- result[as.character(nodes$ontology[node]) == branch & !is.na(nodes$ontology[node]), , drop = FALSE]
  eligible <- is.finite(result$p.adjust) & result$p.adjust <= cutoff & result$p.adjust >= 0
  exclude(result$ID[!eligible], "outside adjusted-P selection")
  result <- result[eligible, , drop = FALSE]
  if (nrow(result) > limit) exclude(result$ID[seq.int(limit + 1L, nrow(result))], "bounded term limit")
  result <- head(result, as.integer(limit))
  present <- result$ID %in% rownames(mat) & result$ID %in% colnames(mat)
  exclude(result$ID[!present], "not scored in cached matrix")
  result <- result[present, , drop = FALSE]
  selected <- mat[result$ID, result$ID, drop = FALSE]
  # ponytail: at most 500 rows; deterministic conservative exclusion, never fill NA with 0.
  while (nrow(selected) && any(!is.finite(selected))) {
    bad <- which.max(rowSums(!is.finite(selected)) + colSums(!is.finite(selected)))
    exclude(rownames(selected)[bad], "unscorable/missing similarity; no zero imputation")
    selected <- selected[-bad, -bad, drop = FALSE]
  }
  result <- result[match(rownames(selected), result$ID), , drop = FALSE]
  if (nrow(selected) >= 2L) {
    if (max(abs(selected - t(selected))) > 1e-8) stop("Cached similarity matrix is asymmetric.")
    if (any(selected < 0 | selected > 1) || any(abs(diag(selected) - 1) > 1e-8)) stop("Cached similarity is not verified on a normalized [0,1] scale; no clamping.")
  }
  result$Description <- as.character(nodes$term[match(result$ID, nodes$GO_ID)])
  list(result = result, matrix = selected, exclusions = exclusions,
       checks = list(terms = nrow(selected), finite = all(is.finite(selected)), no_cross_ontology_scores = TRUE,
                     symmetry_tolerance = 1e-8, normalized_scale = "0..1; unit diagonal"))
}

binary_cut_keywords <- function(descriptions, clusters) {
  empty <- data.frame(cluster = integer(), word = character(), weight = integer(), rank = integer())
  rows <- lapply(sort(unique(clusters)), function(cluster) {
    words <- unlist(strsplit(tolower(paste(descriptions[clusters == cluster], collapse = " ")), "[^[:alpha:]]+"))
    stopwords <- c("the", "and", "of", "in", "to", "a", "an", "by", "with", "from", "for", "on", "as", "via")
    words <- words[nchar(words) >= 3 & !words %in% stopwords]
    counts <- table(words)
    if (!length(counts)) return(empty)
    counts <- counts[order(-as.integer(counts), names(counts))]
    data.frame(cluster = cluster, word = names(counts), weight = as.integer(counts), rank = seq_along(counts))
  })
  if (length(rows)) do.call(rbind, rows) else empty
}

draw_binary_cut <- function(mat, clusters, keywords, branch, filename, device, view = "clusters", draw_word_cloud = TRUE) {
  native_cloud <- view == "clusters" && draw_word_cloud
  height <- min(18, max(if (native_cloud) 7 else 6, nrow(mat) * .08))
  width <- if (native_cloud) 12.6 else 8.6
  if (device == "png") grDevices::png(filename, width = width, height = height, units = "in", res = 200, type = "cairo")
  else if (device == "svg") grDevices::svg(filename, width = width, height = height)
  else grDevices::pdf(filename, width = width, height = height, useDingbats = FALSE)
  on.exit(grDevices::dev.off())
  legend_padding <- ComplexHeatmap::ht_opt$HEATMAP_LEGEND_PADDING
  ComplexHeatmap::ht_opt(HEATMAP_LEGEND_PADDING = grid::unit(6, "mm"))
  on.exit(ComplexHeatmap::ht_opt(HEATMAP_LEGEND_PADDING = legend_padding), add = TRUE)
  colour <- circlize::colorRamp2(c(0, 1), c("white", "red"))
  if (view == "dendrogram") {
    # View-only ordering of cached similarities, not a reconstructed binary-cut tree.
    tree <- stats::hclust(stats::as.dist(1 - mat), method = "average")
    # ht_clusters' dendrogram shortcut draws immediately and ignores padding.
    heatmap <- ComplexHeatmap::Heatmap(mat, name = "Similarity", col = colour,
      cluster_rows = stats::as.dendrogram(tree), cluster_columns = stats::as.dendrogram(tree),
      show_row_names = FALSE, show_column_names = FALSE, show_row_dend = TRUE,
      show_column_dend = FALSE, row_dend_width = grid::unit(4, "cm"), border = "#404040",
      row_title = NULL, use_raster = FALSE,
      column_title = paste(branch, "· cached similarity · average-linkage view"))
    order <- tree$order
  } else {
    heatmap <- simplifyEnrichment::ht_clusters(mat, clusters, col = colour, min_term = 1,
      draw_word_cloud = draw_word_cloud, stat = "count", min_stat = 1, max_words = 6,
      fontsize_range = c(16, 22), word_cloud_grob_param = list(max_width = grid::unit(48, "mm"),
        word_space = grid::unit(18, "pt"), line_space = grid::unit(10, "pt")),
      use_raster = FALSE, run_draw = FALSE,
      column_title = paste(branch, "·", nrow(mat), "GO terms · native binary-cut blocks"))
    if (native_cloud && length(heatmap@ht_list) > 1L && inherits(heatmap@ht_list[[2]], "HeatmapAnnotation")) {
      annotation <- heatmap@ht_list[[2]]
      annotation <- ComplexHeatmap::re_size(annotation, annotation_width = annotation@width + grid::unit(6, "mm"))
      # anno_zoom caches its panel width separately from the annotation width.
      annotation@anno_list[[1]]@fun@var_env$anno_size$width <- annotation@width
      heatmap@ht_list[[2]] <- annotation
    }
  }
  # Native cloud measurement already starts a device page.
  heatmap <- ComplexHeatmap::draw(heatmap, newpage = !native_cloud, show_heatmap_legend = TRUE,
    padding = grid::unit(c(3, 3, 3, 12), "mm"))
  if (view != "dendrogram") order <- unlist(ComplexHeatmap::row_order(heatmap), use.names = FALSE)
  geometry <- new.env(parent = emptyenv())
  ComplexHeatmap::decorate_heatmap_body("Similarity", {
    lower <- grid::deviceLoc(grid::unit(0, "npc"), grid::unit(0, "npc"), valueOnly = TRUE)
    upper <- grid::deviceLoc(grid::unit(1, "npc"), grid::unit(1, "npc"), valueOnly = TRUE)
    geometry$bounds <- list(x = lower$x / width, y = 1 - upper$y / height,
      width = (upper$x - lower$x) / width, height = (upper$y - lower$y) / height)
  })
  invisible(list(term_order = rownames(mat)[order], bounds = geometry$bounds, aspect = width / height))
}

run_go_binary_cut <- function(config_path) {
  cfg <- jsonlite::fromJSON(config_path, simplifyVector = TRUE)
  out <- cfg$output_dir; dir.create(out, recursive = TRUE, showWarnings = FALSE)
  options <- cfg$options
  metric <- if (is.null(options$metric)) "Wang" else as.character(options$metric)
  cutoff <- if (is.null(options$padj_cutoff)) .05 else as.numeric(options$padj_cutoff)
  limit <- if (is.null(options$max_terms)) 200L else as.integer(options$max_terms)
  provenance <- list(engine = "simplifyEnrichment::binary_cut", status = "unavailable", metric = metric,
    padj_cutoff = cutoff, max_terms_per_ontology = limit, seed = if (is.null(options$seed)) 20261008L else as.integer(options$seed),
    no_new_enrichment_or_similarity = TRUE, rasterized_heatmap = FALSE,
    keyword_method = "native ht_clusters / anno_word_cloud_from_GO; count statistic; up to 6 words; min_term=1",
    native_rendering = "simplifyEnrichment::ht_clusters; integrated word clouds, no HTML keyword panel",
    dendrogram_method = "view-only average linkage of cached 1-similarity; binary-cut assignments unchanged",
    branches = list(), package_versions = list())
  all_clusters <- data.frame(term_id = character(), Description = character(), ontology = character(), cluster = integer(),
    p.adjust = numeric(), similarity_metric = character(), visual_order = integer(), cluster_size = integer(), geneID = character())
  all_keywords <- data.frame(ontology = character(), cluster = integer(), word = character(), weight = integer(), rank = integer())
  all_exclusions <- data.frame(term_id = character(), ontology = character(), reason = character())
  save <- function() {
    for (item in list(c("go_binary_cut_clusters.tsv", "all_clusters"), c("go_binary_cut_cluster_keywords.tsv", "all_keywords"), c("go_binary_cut_exclusions.tsv", "all_exclusions")))
      write.table(get(item[2]), file.path(out, item[1]), sep = "\t", quote = FALSE, row.names = FALSE, na = "")
    jsonlite::write_json(provenance, file.path(out, "go_binary_cut_provenance.json"), auto_unbox = TRUE, pretty = TRUE, null = "null")
  }
  on.exit(save())
  result <- read.delim(cfg$result_file, check.names = FALSE, stringsAsFactors = FALSE)
  nodes <- read.delim(cfg$nodes_file, check.names = FALSE, stringsAsFactors = FALSE)
  scored <- read.delim(cfg$matrix_file, check.names = FALSE, stringsAsFactors = FALSE)
  if (anyDuplicated(scored[[1]])) stop("Duplicate cached matrix IDs.")
  mat <- as.matrix(scored[-1]); storage.mode(mat) <- "double"; rownames(mat) <- as.character(scored[[1]])
  source_provenance <- jsonlite::fromJSON(cfg$semantic_provenance_file, simplifyVector = FALSE)
  if (!identical(source_provenance$engine, "GOSemSim") || !isTRUE(source_provenance$methods[[metric]]$status %in% c("complete", "partial"))) stop("Cached metric lacks GOSemSim provenance.")
  provenance$semantic_provenance <- source_provenance
  provenance$input_md5 <- as.list(tools::md5sum(c(cfg$result_file, cfg$nodes_file, cfg$matrix_file, cfg$semantic_provenance_file)))
  cached_clusters <- NULL
  if (!is.null(cfg$cached_clusters_file)) {
    cached_clusters <- read.delim(cfg$cached_clusters_file, check.names = FALSE, stringsAsFactors = FALSE)
    if (!all(c("term_id", "ontology", "cluster", "similarity_metric") %in% names(cached_clusters))) stop("Cached cluster metadata is incomplete.")
    provenance$cached_assignments_md5 <- as.list(tools::md5sum(cfg$cached_clusters_file))
  }
  missing <- c("simplifyEnrichment", "ComplexHeatmap", "circlize")[!vapply(c("simplifyEnrichment", "ComplexHeatmap", "circlize"), requireNamespace, logical(1), quietly = TRUE)]
  provenance$missing_packages <- missing
  for (package in setdiff(c("simplifyEnrichment", "ComplexHeatmap", "circlize"), missing)) provenance$package_versions[[package]] <- as.character(utils::packageVersion(package))
  set.seed(provenance$seed)
  assets <- file.path(out, "Figures", "GO binary cut"); dir.create(assets, recursive = TRUE, showWarnings = FALSE)
  for (branch in c("BP", "MF", "CC")) {
    prepared <- tryCatch(prepare_binary_cut_branch(result, nodes, mat, branch, metric, cutoff, limit), error = identity)
    if (inherits(prepared, "error")) {provenance$branches[[branch]] <- list(status = "unavailable", reason = conditionMessage(prepared)); next}
    all_exclusions <- rbind(all_exclusions, prepared$exclusions)
    if (nrow(prepared$matrix) < 2L || length(missing)) {
      provenance$branches[[branch]] <- list(status = if (nrow(prepared$matrix) < 2L) "too_few_terms" else "unavailable", terms = nrow(prepared$matrix), reason = if (nrow(prepared$matrix) < 2L) "Fewer than two eligible/scorable terms" else paste("Missing optional package:", paste(missing, collapse = ", ")), checks = prepared$checks)
      next
    }
    tryCatch({
      if (is.null(cached_clusters)) {
        clusters <- simplifyEnrichment::binary_cut(prepared$matrix)
      } else {
        cached <- cached_clusters[cached_clusters$ontology == branch, , drop = FALSE]
        if (anyDuplicated(cached$term_id) || !setequal(cached$term_id, rownames(prepared$matrix)) || any(cached$similarity_metric != metric)) stop("Cached assignments do not match the selected ontology/metric/GO IDs.")
        clusters <- cached$cluster[match(rownames(prepared$matrix), cached$term_id)]
      }
      if (length(clusters) != nrow(prepared$matrix) || anyNA(clusters)) stop("Native binary_cut returned invalid assignments.")
      if (any(!is.finite(clusters) | clusters < 1 | clusters != as.integer(clusters))) stop("Invalid cached cluster labels.")
      keywords <- binary_cut_keywords(prepared$result$Description, clusters)
      order <- order(clusters, prepared$result$ID)
      rows <- prepared$result[order, , drop = FALSE]; ordered_clusters <- clusters[order]
      all_clusters <- rbind(all_clusters, data.frame(term_id = rows$ID, Description = rows$Description, ontology = branch,
        cluster = ordered_clusters, p.adjust = rows$p.adjust, similarity_metric = metric, visual_order = seq_len(nrow(rows)),
        cluster_size = as.integer(table(clusters)[as.character(ordered_clusters)]),
        geneID = if ("geneID" %in% names(rows)) as.character(rows$geneID) else ""))
      if (nrow(keywords)) all_keywords <- rbind(all_keywords, data.frame(ontology = branch, keywords))
      views <- list()
      for (view in c("clusters", "heatmap", "dendrogram")) {
        exports <- list()
        for (device in c("pdf", "svg", "png")) {
          filename <- file.path(assets, paste0("go_binary_cut_", branch, if (view == "clusters") "" else paste0("_", view), ".", device))
          exports[[device]] <- tryCatch({
            geometry <- draw_binary_cut(prepared$matrix, clusters, keywords, branch, filename, device,
              view = if (view == "dendrogram") view else "clusters", draw_word_cloud = view == "clusters")
            list(status = "complete", path = filename, geometry = geometry)
          }, error = function(e) list(status = "unavailable", reason = conditionMessage(e)))
        }
        views[[view]] <- list(status = if (all(vapply(exports, function(x) identical(x$status, "complete"), logical(1)))) "complete" else "render_failed", exports = exports)
      }
      provenance$branches[[branch]] <- list(status = views$clusters$status, terms = nrow(rows), clusters = length(unique(clusters)), checks = prepared$checks,
        assignments = if (is.null(cached_clusters)) "native binary_cut" else "reused certified cached binary_cut assignments", exports = views$clusters$exports, views = views)
    }, error = function(e) {provenance$branches[[branch]] <<- list(status = "unavailable", reason = conditionMessage(e))})
  }
  provenance$status <- if (any(vapply(provenance$branches, function(x) identical(x$status, "complete"), logical(1)))) "complete" else "unavailable"
  invisible(provenance)
}

if (sys.nframe() == 0L) {
  args <- commandArgs(trailingOnly = TRUE)
  if (length(args) != 1L) stop("Usage: go_binary_cut_plot.R cached-visualization-config.json")
  run_go_binary_cut(args[[1]])
}
