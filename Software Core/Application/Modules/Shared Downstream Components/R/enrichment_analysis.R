#!/usr/bin/env Rscript
# Record each warning in the run log before R prints its capped summary.
withCallingHandlers({
script_dir <- Sys.getenv("BACTERIAL_RNA_DOWNSTREAM_R_DIR", unset = "")
if (!nzchar(script_dir) || !file.exists(file.path(script_dir, "common.R"))) {
  script_arg <- grep("^--file=", commandArgs(trailingOnly = FALSE), value = TRUE)[1]
  script_path <- sub("^--file=", "", script_arg)
  # Some Rscript builds represent spaces in --file= as ~+~. Decode that
  # representation before resolving the helper path.
  script_path <- gsub("~+~", " ", script_path, fixed = TRUE)
  script_dir <- dirname(normalizePath(script_path, mustWork = TRUE))
}
source(file.path(script_dir, "common.R"))

correct_clusterprofiler_leading_edges <- function(output, gene_list, gene_sets) {
  if (!nrow(output)) return(output)
  negative <- which(is.finite(output$enrichmentScore) & output$enrichmentScore < 0)
  if (!length(negative)) return(output)
  # shortcut: DOSE 4.0.0 records reverse trough ranks; requalify other versions before admission.
  if (!identical(as.character(utils::packageVersion("DOSE")), "4.0.0")) {
    stop("The installed DOSE leading-edge rank contract requires qualification before correction.")
  }
  required <- c("ID", "rank", "setSize", "core_enrichment", "leading_edge")
  if (!all(required %in% names(output)) || !is.character(output$core_enrichment) ||
      !is.character(output$leading_edge) || is.null(names(gene_list)) ||
      anyNA(names(gene_list)) || anyDuplicated(names(gene_list))) {
    stop("Invalid clusterProfiler leading-edge reporting inputs.")
  }
  total <- length(gene_list)
  for (row in negative) {
    rank <- output$rank[row]
    size <- output$setSize[row]
    members <- gene_sets[[as.character(output$ID[row])]]
    hits <- which(names(gene_list) %in% members)
    if (is.null(members) || !is.finite(rank) || rank != as.integer(rank) ||
        rank < 1L || rank > total || !is.finite(size) || size != length(hits) ||
        size < 1L || size >= total) {
      stop("Unqualified clusterProfiler leading-edge rank or gene-set membership.")
    }
    trough <- total - rank + 1L
    core <- names(gene_list)[hits[hits >= trough]]
    tags <- length(core) / size
    list_fraction <- rank / total
    signal <- tags * (1 - list_fraction) * (total / (total - size))
    output$core_enrichment[row] <- paste(core, collapse = "/")
    output$leading_edge[row] <- paste0("tags=", round(tags * 100), "%, list=",
                                     round(list_fraction * 100), "%, signal=", round(signal * 100), "%")
  }
  output
}

normalize_enrichment_method <- function(cfg) {
  method_values <- if (!is.null(cfg$enrichment_method)) {
    as.character(cfg$enrichment_method)
  } else {
    as.character(cfg$method)
  }
  method_values <- trimws(method_values[!is.na(method_values)])
  method_values <- method_values[nzchar(method_values)]
  if (!length(method_values)) stop("No enrichment method was specified.")
  if (length(method_values) > 1L) {
    warning(
      "Multiple enrichment methods were found in the configuration; using the first value for backward compatibility: ",
      method_values[[1L]]
    )
  }
  method <- tolower(method_values[[1L]])
  supported <- c("ora", "clusterprofiler", "enricher", "fgsea", "ranked", "gsea",
                 "clusterprofiler_gsea", "topgo", "go-topology", "nsea")
  if (!method %in% supported) stop("Unknown enrichment method: ", method)
  method
}

export_gsea_display_inputs <- function(ranks, pathways, result, out_dir, metric, exponent, score_type, engine, signed_metric = TRUE) {
  # Exact post-universe/dedup/sort inputs; no new enrichment calculation.
  old_digits <- getOption("digits"); options(digits = 17); on.exit(options(digits = old_digits))
  rank_path <- file.path(out_dir, "gsea_ranked_metric.tsv")
  write_tsv(data.frame(rank = seq_along(ranks), gene_id = names(ranks), ranking_metric = unname(ranks)), rank_path)
  reported <- if ("ID" %in% names(result)) as.character(result$ID) else character()
  hit_rows <- lapply(intersect(names(pathways), reported), function(term) {
    indices <- which(names(ranks) %in% pathways[[term]])
    data.frame(term_id = rep(term, length(indices)), gene_id = names(ranks)[indices], rank = indices)
  })
  hits <- if (length(hit_rows)) do.call(rbind, hit_rows) else data.frame(term_id = character(), gene_id = character(), rank = integer())
  hit_path <- file.path(out_dir, "gsea_pathway_hits.tsv"); write_tsv(hits, hit_path)
  jsonlite::write_json(list(schema = 1, status = "complete", engine = engine,
    rank_metric = metric, rank_metric_is_signed = isTRUE(signed_metric), gseaParam = exponent, scoreType = score_type,
    rank_count = length(ranks), full_eligible_ranked_list = TRUE,
    universe = "exact tested-and-mappable finite ranks supplied to native engine",
    duplicate_policy = "Reject duplicated gene IDs", tie_order = "Descending signed metric then ascending gene ID using radix order",
    input_md5 = as.list(tools::md5sum(c(rank_path, hit_path))),
    package_version = as.character(utils::packageVersion(if (engine == "fgsea") "fgsea" else "clusterProfiler"))),
    file.path(out_dir, "gsea_display_provenance.json"), auto_unbox = TRUE, pretty = TRUE, digits = 17)
}

directional_ora <- function(result_df, mapping, universe, cfg, padj_col, lfc_col) {
  sources <- unique(as.character(mapping$source))
  if (length(sources) > 1L) {
    parts <- lapply(sources, function(source) directional_ora(result_df,
      mapping[mapping$source == source, , drop = FALSE], universe,
      modifyList(cfg, list(annotation_source = source)), padj_col, lfc_col))
    return(list(results = do.call(rbind, lapply(parts, `[[`, "results")),
      coverage = do.call(rbind, lapply(parts, `[[`, "coverage")),
      foregrounds = parts[[1]]$foregrounds, universe = Reduce(union, lapply(parts, `[[`, "universe"))))
  }
  options <- advanced_package_options(cfg, "clusterprofiler_enricher")
  minimum <- as.integer(if (!is.null(options$minGSSize)) options$minGSSize else cfg$min_gene_set_size)
  maximum <- as.integer(if (!is.null(options$maxGSSize)) options$maxGSSize else cfg$max_gene_set_size)
  if (length(minimum) != 1L || is.na(minimum) || minimum < 1L ||
      length(maximum) != 1L || is.na(maximum) || maximum < minimum) stop("Invalid ORA gene-set size bounds.")
  adjustment <- if (!is.null(options$pAdjustMethod)) options$pAdjustMethod else cfg$p_adjust_method
  if (!is.null(adjustment) && tolower(adjustment) != "bh") stop("Directional ORA requires BH adjustment over the complete eligible term family.")
  tested <- unique(result_df$gene_id)
  universe <- intersect(intersect(tested, universe), unique(mapping$gene_id))
  memberships <- split(as.character(mapping$gene_id), as.character(mapping$term_id))
  memberships <- lapply(memberships, function(genes) intersect(unique(genes), universe))
  all_set_sizes <- lengths(memberships)
  memberships <- memberships[all_set_sizes >= minimum & all_set_sizes <= maximum]
  labels <- setNames(as.character(mapping$term_name), as.character(mapping$term_id))
  padj <- result_df[[padj_col]]
  effect <- result_df[[lfc_col]]
  eligible <- is.finite(padj) & padj <= as.numeric(cfg$padj_cutoff) & is.finite(effect)
  foregrounds <- list(
    higher = unique(result_df$gene_id[eligible & effect > 0 & effect >= as.numeric(cfg$lfc_cutoff)]),
    lower = unique(result_df$gene_id[eligible & effect < 0 & effect <= -as.numeric(cfg$lfc_cutoff)])
  )
  foregrounds$pooled <- union(foregrounds$higher, foregrounds$lower)
  directions <- c("pooled", if (identical(tolower(cfg$direction), "up")) "higher" else if (identical(tolower(cfg$direction), "down")) "lower" else c("higher", "lower"))
  database <- if (!is.null(cfg$annotation_source)) as.character(cfg$annotation_source) else "Custom"
  coverage <- list()
  tables <- lapply(directions, function(direction) {
    foreground <- intersect(foregrounds[[direction]], universe)
    M <- length(universe); n <- length(foreground)
    counts <- vapply(memberships, function(genes) length(intersect(foreground, genes)), integer(1))
    sizes <- lengths(memberships)
    p <- if (M && n) phyper(counts - 1L, sizes, M - sizes, n, lower.tail = FALSE) else rep(1, length(sizes))
    result <- data.frame(
      ID = as.character(names(memberships)), Description = unname(labels[names(memberships)]),
      database = rep(database, length(sizes)), direction = rep(direction, length(sizes)),
      universe_size = rep(M, length(sizes)), full_foreground_size = rep(length(foregrounds[[direction]]), length(sizes)),
      mapped_foreground_size = rep(n, length(sizes)), term_size_in_universe = unname(sizes),
      overlap_count = unname(counts), GeneRatio = sprintf("%d/%d", counts, rep(n, length(counts))), BgRatio = sprintf("%d/%d", sizes, rep(M, length(sizes))),
      fold_enrichment = if (n && M) (counts / n) / (sizes / M) else rep(0, length(sizes)),
      pvalue = unname(p), p.adjust = p.adjust(p, method = "BH"), qvalue = p.adjust(p, method = "BH"),
      geneID = vapply(memberships, function(genes) paste(sort(intersect(foreground, genes)), collapse = "/"), character(1)),
      Count = unname(counts), method = rep(if (direction == "pooled") "Pooled hypergeometric ORA + BH" else "Directional hypergeometric ORA + BH", length(sizes)),
      correction_family = rep("All size-eligible terms within each annotation source and foreground", length(sizes)),
      stringsAsFactors = FALSE
    )
    coverage[[direction]] <<- data.frame(database = database, direction = direction,
      tested_genes = length(tested), mapped_tested_genes = M,
      mapped_percent = if (length(tested)) 100 * M / length(tested) else 0,
      full_foreground_genes = length(foregrounds[[direction]]), mapped_foreground_genes = n,
      eligible_terms = length(memberships), minimum_set_size = minimum, maximum_set_size = maximum,
      annotation_terms = length(all_set_sizes), no_background_overlap = sum(all_set_sizes == 0L),
      below_minimum = sum(all_set_sizes > 0L & all_set_sizes < minimum), above_maximum = sum(all_set_sizes > maximum),
      interpretation = "Unmapped identifiers do not establish biological absence.", stringsAsFactors = FALSE)
    result[order(result$p.adjust, result$pvalue, result$ID), , drop = FALSE]
  })
  list(results = do.call(rbind, tables), coverage = do.call(rbind, coverage), foregrounds = foregrounds, universe = universe)
}

gsea_seed_value <- function(cfg) {
  seed <- if (is.null(cfg$gsea_seed)) 42 else cfg$gsea_seed
  if (length(seed) != 1L || !is.numeric(seed) || !is.finite(seed) ||
      seed < 0 || seed > 2147483646 || seed != floor(seed)) stop("GSEA seed must be an integer from 0 to 2147483646.")
  as.integer(seed)
}

strict_gsea_ranks <- function(result_df, rank_col, universe) {
  if (is.null(rank_col) || length(rank_col) != 1L || is.na(rank_col) || !rank_col %in% names(result_df)) stop("The selected signed GSEA ranking column is missing.")
  if (tolower(gsub("[^[:alnum:]]", "", rank_col)) %in% c("p", "pval", "pvalue", "padj", "padjust", "fdr", "qvalue", "adjpval")) stop("GSEA requires a signed statistic. A p-value cannot be used as the ranking.")
  ids <- as.character(result_df$gene_id)
  if (anyNA(ids) || any(!nzchar(ids)) || anyDuplicated(ids)) stop("GSEA requires one unique gene ID per row in a single complete DE contrast.")
  keep <- ids %in% universe
  values <- safe_numeric(result_df[[rank_col]][keep], rank_col)
  if (!length(values) || any(!is.finite(values))) stop("GSEA requires one finite ranking value for every tested gene in the mapped universe.")
  names(values) <- ids[keep]
  values[order(-values, names(values), method = "radix")]
}

# Resolve explicit bounds before filtering; retain the original configuration.
effective_ranked_bounds <- function(cfg, method = normalize_enrichment_method(cfg)) {
  key <- if (method == "clusterprofiler_gsea") "clusterprofiler_gsea" else "fgsea_multilevel"
  options <- advanced_package_options(cfg, key)
  minimum_key <- if (method == "clusterprofiler_gsea") "minGSSize" else "minSize"
  maximum_key <- if (method == "clusterprofiler_gsea") "maxGSSize" else "maxSize"
  minimum <- if (minimum_key %in% names(options)) options[[minimum_key]] else suppressWarnings(as.numeric(cfg$min_gene_set_size))
  maximum <- if (maximum_key %in% names(options)) options[[maximum_key]] else suppressWarnings(as.numeric(cfg$max_gene_set_size))
  valid <- function(value) is.numeric(value) && length(value) == 1L && is.finite(value) &&
    value == floor(value) && value >= 1 && value <= .Machine$integer.max
  if (!valid(minimum) || !valid(maximum) || maximum < minimum) {
    stop("Ranked gene-set size bounds must be positive integers with maximum >= minimum.")
  }
  list(minimum = as.integer(minimum), maximum = as.integer(maximum))
}

gsea_run_provenance <- function(cfg, ranks, pathways, seed, engine) {
  paths <- unique(c(cfg$result_file, cfg$mapping_file, cfg$universe_file))
  paths <- paths[!is.na(paths) & nzchar(paths) & file.exists(paths)]
  version <- function(package) if (requireNamespace(package, quietly = TRUE)) as.character(utils::packageVersion(package)) else NULL
  list(schema = 2, status = "complete", engine = engine, seed = seed, rng_kind = RNGkind(),
       r_version = R.version.string, fgsea_version = version("fgsea"),
       bioconductor_version = if (requireNamespace("BiocManager", quietly = TRUE)) as.character(BiocManager::version()) else version("BiocVersion"),
       operating_system = as.list(Sys.info()), rank_column = cfg$rank_column,
       ranked_genes = length(ranks), eligible_gene_sets = length(pathways),
       effective_gene_set_size = effective_ranked_bounds(cfg),
       tie_order = "Descending signed rank, then ascending gene ID using radix order",
       universe = "DE-tested genes intersected with the supplied database mapping and optional tested-universe restriction",
       input_md5 = as.list(tools::md5sum(paths)), configuration = cfg,
       database = list(source = cfg$annotation_source, mapping_file = cfg$mapping_file,
                       mapping_modified_utc = if (file.exists(cfg$mapping_file)) format(file.info(cfg$mapping_file)$mtime, tz = "UTC", usetz = TRUE) else NULL),
       reproducibility = "Requires identical inputs, code, package versions, parameters, RNG kind and execution context.",
       session_info = capture.output(utils::sessionInfo()))
}

exact_knowledge_ids <- function(ids, aliases, from, to) {
  aliases <- unique(aliases[!is.na(aliases[[from]]) & !is.na(aliases[[to]]), c(from, to), drop = FALSE])
  aliases <- aliases[aliases[[from]] %in% ids & nzchar(aliases[[to]]), , drop = FALSE]
  ambiguous_from <- names(which(table(aliases[[from]]) > 1L))
  aliases <- aliases[!aliases[[from]] %in% ambiguous_from, , drop = FALSE]
  ambiguous_to <- names(which(table(aliases[[to]]) > 1L))
  aliases <- aliases[!aliases[[to]] %in% ambiguous_to, , drop = FALSE]
  list(pairs = aliases, ambiguous = length(ambiguous_from) + length(ambiguous_to))
}

read_enrichment_input <- function(path, gene_column = NULL) {
  # Comparison labels are identifiers: preserve 01, 1 and literal NA distinctly.
  sep <- if (tolower(tools::file_ext(path)) == "csv") "," else "\t"
  headers <- names(read.delim(path, sep = sep, nrows = 0, quote = "\"", comment.char = "",
                             check.names = FALSE, stringsAsFactors = FALSE))
  comparisons <- headers[tolower(headers) %in% c("contrast", "comparison", "contrast_name")]
  read_table_auto(path, identifier_column = c(if (is.null(gene_column)) "" else gene_column, comparisons))
}
import_downloaded_mesh <- function(cfg, result_df, out_dir) {
  check_packages("digest")
  contents <- utils::unzip(cfg$mapping_file, list = TRUE)
  text_bundle <- "mapping.tsv" %in% contents$Name
  expected <- if (text_bundle) c("mapping.tsv", "gene-aliases.tsv", "manifest.json") else c("mapping.sqlite", "terms.sqlite", "gene-aliases.tsv", "manifest.json")
  if (!setequal(contents$Name, expected) || anyDuplicated(contents$Name) || any(contents$Length > 4 * 1024^3)) stop("Unsupported MeSH download bundle. Download it again using the software's MeSH controls.")
  directory <- file.path(out_dir, "Intermediate files", "Downloaded MeSH")
  dir.create(directory, recursive = TRUE, showWarnings = FALSE)
  utils::unzip(cfg$mapping_file, files = expected, exdir = directory)
  manifest <- jsonlite::fromJSON(file.path(directory, "manifest.json"))
  for (item in if (text_bundle) c("mapping", "aliases") else c("mapping", "terms", "aliases")) {
    name <- switch(item, mapping = if (text_bundle) "mapping.tsv" else "mapping.sqlite", terms = "terms.sqlite", aliases = "gene-aliases.tsv")
    hash <- tolower(digest::digest(file = file.path(directory, name), algo = "sha256"))
    if (!identical(hash, tolower(manifest[[paste0(item, "_sha256")]]))) stop("Downloaded MeSH bundle checksum mismatch: ", name)
  }
  if (!is.null(cfg$mesh_download_taxid) && nzchar(as.character(cfg$mesh_download_taxid)) && as.character(cfg$mesh_download_taxid) != as.character(manifest$taxid)) stop("MeSH selected taxon does not match the downloaded bundle.")
  source <- as.character(cfg$mesh_database_source)
  category <- as.character(cfg$mesh_category)
  if (length(source) != 1L || !source %in% c("gene2pubmed", "uniprot", "gendoo", "RBBH")) stop("Choose a MeSH evidence source: gene2pubmed, uniprot, gendoo or RBBH.")
  if (length(category) != 1L || !category %in% c("All", LETTERS[1:14], "V", "Z")) stop("Choose a valid MeSH category.")
  required <- c("GENEID", "MESHID", "MESHCATEGORY", "SOURCEDB")
  if (text_bundle) {
    annotations <- read_table_auto(file.path(directory, "mapping.tsv"), colClasses = "character")
    if (!all(c(required, "MESHTERM") %in% names(annotations))) stop("Unsupported downloaded MeSH table schema.")
    keep <- if (source == "RBBH") !annotations$SOURCEDB %in% c("gene2pubmed", "gendoo", "uniprot") else annotations$SOURCEDB == source
    if (category != "All") keep <- keep & annotations$MESHCATEGORY == category
    annotations <- unique(annotations[keep, , drop = FALSE])
  } else {
    check_packages(c("DBI", "RSQLite"))
    con <- DBI::dbConnect(RSQLite::SQLite(), file.path(directory, "mapping.sqlite"), flags = RSQLite::SQLITE_RO)
    on.exit(DBI::dbDisconnect(con), add = TRUE)
    if (!all(required %in% DBI::dbListFields(con, "DATA"))) stop("Unsupported MeSH mapping database schema.")
    where <- if (source == "RBBH") "SOURCEDB NOT IN ('gene2pubmed','gendoo','uniprot')" else "SOURCEDB = ?"
    params <- if (source == "RBBH") list() else list(source)
    if (category != "All") { where <- paste(where, "AND MESHCATEGORY = ?");params <- c(params, list(category)) }
    sql <- paste("SELECT DISTINCT GENEID, MESHID FROM DATA WHERE", where)
    annotations <- if (length(params)) DBI::dbGetQuery(con, sql, params = params) else DBI::dbGetQuery(con, sql)
  }

  annotations$GENEID <- as.character(annotations$GENEID)
  aliases <- read_table_auto(file.path(directory, "gene-aliases.tsv"), colClasses = "character")
  ids <- as.character(result_df$gene_id)
  direct <- data.frame(gene_id = ids[ids %in% annotations$GENEID], entrez_id = ids[ids %in% annotations$GENEID])
  aliases <- unique(rbind(aliases[, c("gene_id", "entrez_id"), drop = FALSE], direct))
  if (!is.null(cfg$mesh_reference_aliases_tsv) && nzchar(cfg$mesh_reference_aliases_tsv)) {
    reference <- utils::read.delim(text = cfg$mesh_reference_aliases_tsv, colClasses = "character", check.names = FALSE, na.strings = NULL)
    if (!all(c("gene_id", "entrez_id") %in% names(reference))) stop("Malformed reference MeSH identifier bridge.")
    aliases <- unique(rbind(aliases, reference[, c("gene_id", "entrez_id"), drop = FALSE]))
  }

  mapped <- exact_knowledge_ids(ids, aliases, "gene_id", "entrez_id")
  joined <- merge(mapped$pairs, annotations, by.x = "entrez_id", by.y = "GENEID")
  if (!nrow(joined)) {
    reason <- if (!nrow(annotations)) {
      paste0("No MeSH annotations for evidence source ", source, " and category ", category, ".")
    } else "No tested DE genes uniquely match the selected MeSH mapping."
    return(data.frame(gene_id = character(), term_id = character(), term_name = character(),
                      source = character()) |>
             structure(mesh_unavailable = reason))
  }
  if (text_bundle) labels <- unique(annotations[, c("MESHID", "MESHTERM"), drop = FALSE]) else {
    term_con <- DBI::dbConnect(RSQLite::SQLite(), file.path(directory, "terms.sqlite"), flags = RSQLite::SQLITE_RO)
    on.exit(DBI::dbDisconnect(term_con), add = TRUE)
    if (!all(c("MESHID", "MESHTERM") %in% DBI::dbListFields(term_con, "DATA"))) stop("Unsupported MeSH descriptor schema.")
    labels <- unique(DBI::dbGetQuery(term_con, "SELECT DISTINCT MESHID, MESHTERM FROM DATA"))
  }
  joined$term_name <- labels$MESHTERM[match(joined$MESHID, labels$MESHID)]
  missing <- is.na(joined$term_name) | !nzchar(joined$term_name)
  if (any(missing)) stop("The downloaded MeSH descriptor database lacks names for ", sum(missing), " mapped rows. Re-download the matching database release.")
  mapping <- unique(data.frame(gene_id = joined$gene_id, term_id = joined$MESHID, term_name = joined$term_name, source = "MeSH", stringsAsFactors = FALSE))
  write_tsv(mapping, file.path(directory, "gene_to_mesh_used.tsv"))
  write_json_file(list(status = "imported", taxid = manifest$taxid, species = manifest$species,
    release = manifest$release, source_date = manifest$source_date, resource = manifest$resource,
    evidence_source = source, category = category, tested_genes = length(unique(ids)),
    mapped_genes = length(unique(mapping$gene_id)), ambiguous_identifiers_excluded = mapped$ambiguous,
    source_mapping_rows = nrow(annotations), retained_mapping_rows = nrow(mapping),
    identifier_policy = if (source == "uniprot") "Exact reviewed UniProt accession, gene/locus names and protein cross-references for the selected taxon; unique one-to-one matches only" else "Exact NCBI GeneID and downloaded NCBI Gene aliases; unique one-to-one matches only"), file.path(directory, "import_provenance.json"))
  mapping
}

map_downloaded_network_ids <- function(net, result_df, cfg, out_dir) {
  if (is.null(cfg$nsea_aliases_tsv) || !nzchar(cfg$nsea_aliases_tsv)) return(net)
  file <- file.path(out_dir, "Intermediate files", "NSEA", "downloaded_aliases.tsv")
  dir.create(dirname(file), recursive = TRUE, showWarnings = FALSE)
  writeLines(cfg$nsea_aliases_tsv, file, useBytes = TRUE)
  aliases <- read_table_auto(file, colClasses = "character")
  if (!all(c("string_id", "alias") %in% names(aliases))) stop("The downloaded STRING alias table is malformed. Download the network again.")
  ids <- unique(as.character(result_df$gene_id));nodes <- unique(c(net$from, net$to))
  direct <- data.frame(string_id = intersect(ids, nodes), alias = intersect(ids, nodes))
  aliases <- unique(rbind(aliases[, c("string_id", "alias"), drop = FALSE], direct))
  mapped <- exact_knowledge_ids(ids, aliases, "alias", "string_id")
  translation <- setNames(mapped$pairs$alias, mapped$pairs$string_id)
  from <- unname(translation[net$from]);to <- unname(translation[net$to])
  keep <- !is.na(from) & !is.na(to)
  write_json_file(list(status = if (any(keep)) "mapped" else "no_overlap", tested_genes = length(ids),
    uniquely_mapped_genes = nrow(mapped$pairs), ambiguous_identifiers_excluded = mapped$ambiguous,
    downloaded_edges = nrow(net), retained_edges = sum(keep), taxid = cfg$nsea_download_taxid,
    identifier_policy = if (!is.null(cfg$nsea_orthology_provenance)) "Explicitly selected donor network transferred using validated unique reciprocal protein matches; inferred orthology" else "Exact STRING aliases matching tested DE IDs; no fuzzy matching or species transfer"), file.path(dirname(file), "identifier_mapping.json"))
  if (!any(keep)) stop("The downloaded STRING network has no edges between uniquely mapped tested DE genes. Check the exact organism and identifier namespace; no cross-species substitution was applied.")
  net <- net[keep, , drop = FALSE];net$from <- from[keep];net$to <- to[keep]
  net
}


cfg <- read_config()
comparison_inner_threads()
run_ranked_comparison <- function(child) {
  if (!as_flag(child$gsea_alongside_ora) || !method %in% c("ora", "clusterprofiler", "enricher")) return(invisible(NULL))
  ranked <- child
  ranked$output_dir <- file.path(child$output_dir, "Intermediate files", "GSEA alongside ORA")
  dir.create(file.path(ranked$output_dir, "Intermediate files"), recursive = TRUE, showWarnings = FALSE)
  ranked$method <- ranked$enrichment_method <- "fgsea"
  ranked$gsea_alongside_ora <- FALSE; ranked$gsea_companion <- TRUE; ranked$rank_metric_signed <- TRUE
  ranked_path <- file.path(ranked$output_dir, "GSEA configuration.json")
  write_json_file(ranked, ranked_path)
  message("Functional task: ", child$contrast, " | Starting companion ranked GSEA; ORA results retained")
  status <- system2(file.path(R.home("bin"), "Rscript"), c(shQuote(file.path(script_dir, "enrichment_analysis.R")), shQuote(ranked_path)),
                    stdout = file.path(ranked$output_dir, "GSEA analysis.log"), stderr = file.path(ranked$output_dir, "GSEA analysis.log"))
  if (status != 0L) writeLines("Optional GSEA failed for this comparison; ORA was retained.", file.path(child$output_dir, "Intermediate files", "GSEA alongside ORA failed.txt"))
  else write_json_file(list(status = "complete"), file.path(ranked$output_dir, "gsea_execution_complete.json"))
}
comparison_job <- NULL
comparison_parent <- FALSE
out_dir <- cfg$output_dir
dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)
method <- normalize_enrichment_method(cfg)
if (any(grepl("refseq-rs-to-kegg-legacy", unlist(cfg), fixed = TRUE))) {
  stop("Inferred numeric-suffix KEGG mapping is forbidden in inferential configuration.")
}
write_json_file(list(schema = 1, status = "not_applicable", method = method,
  reason = "A successful native ranked GSEA run is required; ORA/topGO cannot supply a running ES"), file.path(out_dir, "gsea_display_provenance.json"))
result_df <- if (!is.null(cfg$comparison_input_tsv) && nzchar(cfg$comparison_input_tsv)) {
  payload_path <- file.path(out_dir, "Intermediate files", "Comparisons", "source.tsv")
  dir.create(dirname(payload_path), recursive = TRUE, showWarnings = FALSE)
  writeLines(cfg$comparison_input_tsv, payload_path, useBytes = TRUE)
  read_enrichment_input(payload_path, cfg$result_gene_column)
} else read_enrichment_input(cfg$result_file, cfg$result_gene_column)
contrast_column <- names(result_df)[tolower(names(result_df)) %in% c("contrast", "comparison", "contrast_name")][1L]
if (!is.na(contrast_column) && !as_flag(cfg$comparison_child)) {
  labels <- unique(as.character(result_df[[contrast_column]]))
  if (anyNA(labels) || any(!nzchar(trimws(labels)))) stop("Every DE row requires an explicit comparison label.")
  if (length(labels) > 1L) {
    cfg$comparison_cache_dir <- tempfile("bra-comparison-cache-", tmpdir = tempdir())
    dir.create(cfg$comparison_cache_dir)
    manifest <- list()
    comparison_children <- list()
    comparison_parent <- TRUE
    for (i in seq_along(labels)) {
      subset <- standardize_gene_column(result_df[result_df[[contrast_column]] == labels[[i]], , drop = FALSE], cfg$result_gene_column)
      relative <- if (i == 1L) "." else file.path("Intermediate files", "Comparisons", sprintf("comparison_%03d", i))
      directory <- file.path(out_dir, relative)
      dir.create(directory, recursive = TRUE, showWarnings = FALSE)
      storage <- if (i == 1L) file.path(out_dir, "Intermediate files", "Comparisons", "primary") else directory
      dir.create(storage, recursive = TRUE, showWarnings = FALSE)
      input <- file.path(storage, "comparison_input.tsv")
      write_tsv(subset, input)
      child <- cfg
      child$result_file <- normalizePath(input, mustWork = TRUE)
      child$result_gene_column <- "gene_id"
      child$output_dir <- normalizePath(directory, mustWork = TRUE)
      child$contrast <- labels[[i]]
      child$comparison_child <- TRUE
      child$comparison_input_tsv <- NULL
      child_path <- file.path(storage, "comparison_configuration.json")
      write_json_file(child, child_path)
      manifest[[i]] <- data.frame(contrast = labels[[i]], directory = relative,
        config = if (i == 1L) file.path("Intermediate files", "Comparisons", "primary", "comparison_configuration.json") else file.path(relative, "comparison_configuration.json"),
        input = if (i == 1L) file.path("Intermediate files", "Comparisons", "primary", "comparison_input.tsv") else file.path(relative, "comparison_input.tsv"))
      comparison_children[[i]] <- list(config = child, path = child_path)
      if (i == 1L) {primary <- subset; primary_config <- child}
    }
    run_secondary <- function(i) {
      child <- comparison_children[[i]]$config
      message("Functional comparison ", i, "/", length(labels), ": ", labels[[i]])
      status <- system2(file.path(R.home("bin"), "Rscript"), c(shQuote(file.path(script_dir, "enrichment_analysis.R")), shQuote(comparison_children[[i]]$path)),
                        stdout = file.path(child$output_dir, "Comparison analysis.log"), stderr = file.path(child$output_dir, "Comparison analysis.log"))
      if (status != 0L) stop("Functional comparison failed: ", labels[[i]], ". See Comparison analysis.log.")
      run_ranked_comparison(child)
      message("Functional task: ", labels[[i]], " | Comparison completed")
      TRUE
    }
    workers <- comparison_worker_count(cfg, length(labels))
    message("Functional comparisons: ", length(labels), "; running up to ", workers, " at once.")
    if (workers > 1L) {
      comparison_job <- parallel::mcparallel({
        finished <- parallel::mclapply(seq_along(labels)[-1L], run_secondary,
          mc.cores = workers - 1L, mc.preschedule = FALSE, mc.set.seed = FALSE, mc.cleanup = TRUE)
        if (!all(vapply(finished, isTRUE, logical(1)))) stop("One or more Functional comparisons failed.")
        TRUE
      }, mc.set.seed = FALSE)
    } else invisible(lapply(seq_along(labels)[-1L], run_secondary))
    write_tsv(do.call(rbind, manifest), file.path(out_dir, "comparison_manifest.tsv"))
    write_json_file(lapply(manifest, function(row) as.list(row[1L, ])), file.path(out_dir, "Intermediate files", "Comparisons", "index.json"))
    result_df <- primary
    cfg <- primary_config
  }
}
result_df <- standardize_gene_column(result_df, cfg$result_gene_column)
if (tolower(tools::file_ext(cfg$mapping_file)) == "zip" && as_flag(cfg$mesh_download_enabled) && tolower(cfg$annotation_source) == "mesh") {
  mapping <- import_downloaded_mesh(cfg, result_df, out_dir)
} else if (tolower(tools::file_ext(cfg$mapping_file)) == "gmt") {
  lines <- readLines(cfg$mapping_file, warn = FALSE)
  pieces <- strsplit(lines[nzchar(lines)], "\t", fixed = FALSE)
  rows <- lapply(pieces, function(x) {
    if (length(x) < 3L) return(NULL)
    data.frame(gene_id = x[-c(1, 2)], term_id = x[1], term_name = x[2],
               source = as.character(cfg$annotation_source), stringsAsFactors = FALSE)
  })
  mapping <- do.call(rbind, rows)
  if (is.null(mapping)) stop("The GMT file did not contain any valid gene sets.")
} else {
  mapping_columns <- vapply(list(cfg$mapping_gene_column, cfg$mapping_term_column),
                            function(column) if (is.null(column)) "" else as.character(column), character(1))
  mapping_raw <- read_table_auto(cfg$mapping_file, colClasses = "character",
                                 identifier_column = mapping_columns, identifier_fallback = c(1L, 2L))
  if (ncol(mapping_raw) < 2L) stop("The gene-to-term mapping must contain at least two columns.")
  rule_columns <- intersect(names(mapping_raw), c("mapping_rule", "mapping_source", "source", "rule"))
  if (any(vapply(mapping_raw[rule_columns], function(value) any(grepl("refseq-rs-to-kegg-legacy", value, fixed = TRUE)), logical(1)))) {
    stop("Inferred numeric-suffix KEGG mappings are forbidden in statistical analysis.")
  }
  map_gene_col <- if (!is.null(cfg$mapping_gene_column) && cfg$mapping_gene_column %in% colnames(mapping_raw)) cfg$mapping_gene_column else colnames(mapping_raw)[1]
  map_term_col <- if (!is.null(cfg$mapping_term_column) && cfg$mapping_term_column %in% colnames(mapping_raw)) cfg$mapping_term_column else colnames(mapping_raw)[2]
  map_name_col <- if (!is.null(cfg$mapping_name_column) && nzchar(cfg$mapping_name_column) && cfg$mapping_name_column %in% colnames(mapping_raw)) cfg$mapping_name_column else NULL
  map_source_col <- if (!is.null(cfg$mapping_source_column) && nzchar(cfg$mapping_source_column) && cfg$mapping_source_column %in% colnames(mapping_raw)) cfg$mapping_source_column else NULL
  mapping <- data.frame(
    gene_id = as.character(mapping_raw[[map_gene_col]]),
    term_id = as.character(mapping_raw[[map_term_col]]),
    term_name = if (is.null(map_name_col)) as.character(mapping_raw[[map_term_col]]) else as.character(mapping_raw[[map_name_col]]),
    source = if (is.null(map_source_col)) as.character(cfg$annotation_source) else as.character(mapping_raw[[map_source_col]]),
    stringsAsFactors = FALSE
  )
}
mesh_unavailable <- attr(mapping, "mesh_unavailable")
if (!is.null(mesh_unavailable)) {
  message("MeSH unavailable: ", mesh_unavailable)
  write_json_file(list(status = "unavailable", reason = mesh_unavailable),
                  file.path(out_dir, "mesh_provenance.json"))
}
mapping$source[is.na(mapping$source)] <- ""
mapping$term_name[is.na(mapping$term_name) | !nzchar(mapping$term_name)] <- mapping$term_id[is.na(mapping$term_name) | !nzchar(mapping$term_name)]
mapping <- unique(mapping[nzchar(mapping$gene_id) & nzchar(mapping$term_id), c("gene_id", "term_id", "term_name", "source")])

requested_source <- if (!is.null(cfg$annotation_source)) trimws(as.character(cfg$annotation_source)) else "Custom"
if (nzchar(requested_source) && tolower(requested_source) != "custom" && any(nzchar(mapping$source), na.rm = TRUE)) {
  source_match <- tolower(trimws(mapping$source)) == tolower(requested_source)
  if (!any(source_match)) stop("No mapping rows match the selected annotation source: ", requested_source, ". Choose Custom to use all rows.")
  mapping <- mapping[source_match, , drop = FALSE]
}
if (!nrow(mapping) && is.null(mesh_unavailable)) stop("No valid gene-to-term mappings were found.")
if (tolower(requested_source) == "mesh" && is.null(mesh_unavailable)) {
  if (!as_flag(cfg$mesh_mapping_confirmed)) stop("MeSH requires a species-appropriate mapping in the DE gene namespace, with source and release documented. Human mappings are not substituted for bacterial annotations.")
  if (!all(grepl("^[DC][0-9]{6,9}$", mapping$term_id))) stop("MeSH term IDs must be descriptor/supplementary IDs such as D000001 or C000001.")
  if (any(mapping$term_name == mapping$term_id) || is.null(cfg$biological_mapping_provenance) || !nzchar(trimws(cfg$biological_mapping_provenance))) stop("MeSH requires term descriptions and recorded species/taxon, annotation source and release. Literature-derived enrichment describes annotation associations, not pathway activation.")
  if (method %in% c("topgo", "go-topology")) stop("MeSH mappings cannot use the GO-specific topGO algorithm. Choose ORA, GSEA or NSEA.")
  write_json_file(list(status = if (!is.null(cfg$mesh_orthology_provenance)) "inferred_orthology_mapping" else "validated_user_mapping", orthology_transfer = cfg$mesh_orthology_provenance, knowledge_base = "MeSH", source = cfg$biological_mapping_provenance,
    engine = method, mapping_policy = if (!is.null(cfg$mesh_orthology_provenance)) "Sequence-validated donor literature annotations projected into input gene IDs; inferred associations, not direct publications about the input organism" else "Explicit user-supplied bacterial gene-to-MeSH mapping; no implicit orthology or human fallback",
    mapping_md5 = unname(tools::md5sum(cfg$mapping_file))), file.path(out_dir, "mesh_provenance.json"))
}
direct_mapping <- mapping

padj_col <- if (!is.null(cfg$padj_column) && cfg$padj_column %in% colnames(result_df)) cfg$padj_column else {
  candidates <- c("padj", "FDR", "adj.P.Val", "p.adjust")
  candidates[candidates %in% colnames(result_df)][1]
}
lfc_col <- if (!is.null(cfg$lfc_column) && cfg$lfc_column %in% colnames(result_df)) cfg$lfc_column else {
  candidates <- c("log2FoldChange", "logFC", "log2fc")
  candidates[candidates %in% colnames(result_df)][1]
}
rank_col <- if (!is.null(cfg$rank_column) && nzchar(as.character(cfg$rank_column))) cfg$rank_column else {
  candidates <- c("stat", "WaldStatistic", "t", "log2FoldChange", "logFC")
  candidates[candidates %in% colnames(result_df)][1]
}
if (isTRUE(cfg$gsea_companion)) {
  requested_rank <- cfg$rank_column
  if (length(requested_rank) != 1L || is.na(requested_rank) || !requested_rank %in% colnames(result_df)) {
    stop("GSEA alongside ORA requires the specified signed rank column in the full DE table: ", requested_rank)
  }
  if (identical(requested_rank, padj_col) ||
      tolower(gsub("[^[:alnum:]]", "", requested_rank)) %in% c("p", "pval", "pvalue", "padj", "padjust", "fdr", "qval", "qvalue", "adjpval", "adjustedpvalue")) {
    stop("GSEA alongside ORA requires a signed statistic, such as stat. P-values cannot be used.")
  }
  contrast_column <- names(result_df)[tolower(names(result_df)) %in% c("contrast", "comparison", "contrast_name")][1]
  if (!is.na(contrast_column)) {
    declared <- trimws(as.character(result_df[[contrast_column]]))
    if (length(unique(declared[!is.na(declared) & nzchar(declared)])) > 1L) {
      stop("GSEA alongside ORA requires a single DE contrast. Choose that contrast's complete result table.")
    }
  }
}
if (is.na(padj_col) || is.null(padj_col)) stop("An adjusted p-value column was not found in the result table.")
if (is.na(lfc_col) || is.null(lfc_col)) stop("A log2-fold-change column was not found in the result table.")
result_df[[padj_col]] <- safe_numeric(result_df[[padj_col]], padj_col)
result_df[[lfc_col]] <- safe_numeric(result_df[[lfc_col]], lfc_col)
if (any(!is.na(result_df[[padj_col]]) & (!is.finite(result_df[[padj_col]]) | result_df[[padj_col]] < 0 | result_df[[padj_col]] > 1))) {
  stop("Adjusted p-values must be missing or finite numbers between 0 and 1.")
}

universe <- unique(result_df$gene_id)
if (!is.null(cfg$universe_file) && nzchar(cfg$universe_file)) {
  universe_df <- read_table_auto(cfg$universe_file, identifier_column = "")
  universe <- unique(as.character(universe_df[[1]]))
}
universe <- intersect(universe, unique(mapping$gene_id))
if (length(universe) < 2L && is.null(mesh_unavailable)) stop("Too few tested genes map to the annotation file. Check gene identifiers and the universe.")

# For genuine GO mappings, retain the ontology structure used only for visualization
# and interpretation.  The enrichment statistics below are unchanged.  GO.db is a
# dependency of topGO/clusterProfiler in the shared downstream environment, so no
# extra online database or per-run download is required.
go_nodes <- data.frame(GO_ID = character(), term = character(), ontology = character(), stringsAsFactors = FALSE)
go_edges <- data.frame(parent_id = character(), child_id = character(), relationship = character(), ontology = character(), stringsAsFactors = FALSE)
go_seed_ids <- unique(mapping$term_id[grepl("^GO:[0-9]{7}$", mapping$term_id)])
if (length(go_seed_ids) && requireNamespace("GO.db", quietly = TRUE) && requireNamespace("AnnotationDbi", quietly = TRUE)) {
  seed_meta <- tryCatch(
    suppressMessages(AnnotationDbi::select(GO.db::GO.db, keys = go_seed_ids, columns = c("TERM", "ONTOLOGY"), keytype = "GOID")),
    error = function(e) {
      message("GO ontology metadata lookup warning: ", conditionMessage(e))
      data.frame(GOID = character(), TERM = character(), ONTOLOGY = character(), stringsAsFactors = FALSE)
    }
  )
  seed_meta <- seed_meta[!duplicated(seed_meta$GOID), , drop = FALSE]
  branch_map <- setNames(as.character(seed_meta$ONTOLOGY), as.character(seed_meta$GOID))
  queue_ids <- as.character(seed_meta$GOID[seed_meta$ONTOLOGY %in% c("BP", "MF", "CC")])
  seen_ids <- character()
  edge_rows <- list()
  edge_index <- 0L
  parent_env <- function(branch) {
    if (identical(branch, "BP")) return(GO.db::GOBPPARENTS)
    if (identical(branch, "MF")) return(GO.db::GOMFPARENTS)
    if (identical(branch, "CC")) return(GO.db::GOCCPARENTS)
    NULL
  }
  while (length(queue_ids)) {
    child <- queue_ids[[1]]
    queue_ids <- queue_ids[-1]
    if (child %in% seen_ids) next
    seen_ids <- c(seen_ids, child)
    branch <- unname(branch_map[[child]])
    if (is.null(branch) || is.na(branch) || !branch %in% c("BP", "MF", "CC")) next
    env <- parent_env(branch)
    parents_raw <- tryCatch(env[[child]], error = function(e) character())
    parents <- as.character(parents_raw)
    relations <- names(parents_raw)
    if (is.null(relations) || length(relations) != length(parents)) relations <- rep("parent", length(parents))
    keep <- grepl("^GO:[0-9]{7}$", parents)
    parents <- parents[keep]
    relations <- relations[keep]
    if (!length(parents)) next
    for (j in seq_along(parents)) {
      parent <- parents[[j]]
      edge_index <- edge_index + 1L
      edge_rows[[edge_index]] <- data.frame(parent_id = parent, child_id = child, relationship = as.character(relations[[j]]), ontology = branch, stringsAsFactors = FALSE)
      if (is.na(unname(branch_map[parent]))) branch_map[parent] <- branch
      if (!parent %in% seen_ids) queue_ids <- c(queue_ids, parent)
    }
  }
  all_go_ids <- unique(c(as.character(seed_meta$GOID), names(branch_map), unlist(lapply(edge_rows, function(x) c(x$parent_id, x$child_id)), use.names = FALSE)))
  all_go_ids <- all_go_ids[grepl("^GO:[0-9]{7}$", all_go_ids)]
  if (length(all_go_ids)) {
    node_meta <- suppressMessages(AnnotationDbi::select(GO.db::GO.db, keys = all_go_ids, columns = c("TERM", "ONTOLOGY"), keytype = "GOID"))
    node_meta <- node_meta[!duplicated(node_meta$GOID), , drop = FALSE]
    go_nodes <- data.frame(
      GO_ID = as.character(node_meta$GOID),
      term = as.character(node_meta$TERM),
      ontology = as.character(node_meta$ONTOLOGY),
      stringsAsFactors = FALSE
    )
    missing_term <- is.na(go_nodes$term) | !nzchar(go_nodes$term)
    go_nodes$term[missing_term] <- go_nodes$GO_ID[missing_term]
    missing_branch <- is.na(go_nodes$ontology) | !go_nodes$ontology %in% c("BP", "MF", "CC")
    go_nodes$ontology[missing_branch] <- unname(branch_map[go_nodes$GO_ID[missing_branch]])
  }
  if (length(edge_rows)) go_edges <- unique(do.call(rbind, edge_rows))
  write_tsv(go_nodes, file.path(out_dir, "go_ontology_nodes.tsv"))
  write_tsv(go_edges, file.path(out_dir, "go_ontology_edges.tsv"))
  message("GO ontology visualization support: ", nrow(go_nodes), " nodes; ", nrow(go_edges), " parent-child edges.")
} else if (length(go_seed_ids)) {
  message("GO ontology visualization support was skipped because GO.db/AnnotationDbi was unavailable. Enrichment statistics are unaffected.")
}

# Propagate custom bacterial direct GO evidence to ancestors for the analysis
# set, while keeping the user's original mapping and its evidence unchanged.
propagated_mapping <- mapping[FALSE, , drop = FALSE]
go_propagation_status <- "not_attempted"
go_propagation_reason <- if (!length(go_seed_ids)) "No GO seed annotations were available." else "clusterProfiler was unavailable."
if (length(go_seed_ids) && requireNamespace("clusterProfiler", quietly = TRUE)) {
  go_direct <- unique(mapping[grepl("^GO:[0-9]{7}$", mapping$term_id), c("term_id", "gene_id"), drop = FALSE])
  propagated <- tryCatch(clusterProfiler::buildGOmap(setNames(go_direct, c("GO", "gene"))),
                         error = function(e) { go_propagation_status <<- "failed"; go_propagation_reason <<- conditionMessage(e); message("GO ancestor propagation unavailable: ", conditionMessage(e)); NULL })
  if (!is.null(propagated)) { go_propagation_status <- "completed"; go_propagation_reason <- "GO ancestor propagation completed; direct evidence remains separate." }
  if (!is.null(propagated) && nrow(propagated)) {
    new_pairs <- data.frame(term_id = as.character(propagated[[1]]), gene_id = as.character(propagated[[2]]), stringsAsFactors = FALSE)
    direct_keys <- paste(go_direct$term_id, go_direct$gene_id, sep = "\t")
    new_pairs <- unique(new_pairs[!paste(new_pairs$term_id, new_pairs$gene_id, sep = "\t") %in% direct_keys, , drop = FALSE])
    if (nrow(new_pairs)) {
      names_by_go <- setNames(go_nodes$term, go_nodes$GO_ID)
      propagated_mapping <- data.frame(gene_id = new_pairs$gene_id, term_id = new_pairs$term_id,
                                       term_name = unname(names_by_go[new_pairs$term_id]), source = rep("GO propagated", nrow(new_pairs)),
                                       stringsAsFactors = FALSE)
      missing_name <- is.na(propagated_mapping$term_name) | !nzchar(propagated_mapping$term_name)
      propagated_mapping$term_name[missing_name] <- propagated_mapping$term_id[missing_name]
      mapping <- unique(rbind(mapping, propagated_mapping))
    }
  }
}
write_tsv(propagated_mapping, file.path(out_dir, "go_propagated_annotations.tsv"))
write_json_file(list(status = go_propagation_status, reason = go_propagation_reason,
                     direct_mappings = nrow(direct_mapping), propagated_mappings = nrow(propagated_mapping),
                     source = cfg$mapping_file, ontology = cfg$go_ontology, engine = "clusterProfiler::buildGOmap",
                     timestamp = format(Sys.time(), tz = "UTC", usetz = TRUE)),
                file.path(out_dir, "go_mapping_provenance.json"))

padj_cutoff <- as.numeric(cfg$padj_cutoff)
lfc_cutoff <- as.numeric(cfg$lfc_cutoff)
direction <- tolower(cfg$direction)
effects <- result_df[[lfc_col]]
infinite_effects <- sum(is.infinite(effects))
if (infinite_effects) warning(infinite_effects, " gene(s) with infinite log2 fold change excluded from fold-change selection.", call. = FALSE)
base_selected_flag <- !is.na(result_df[[padj_col]]) & result_df[[padj_col]] <= padj_cutoff & is.finite(effects) & abs(effects) >= lfc_cutoff
selected_flag <- base_selected_flag
if (direction == "up") selected_flag <- selected_flag & result_df[[lfc_col]] > 0
if (direction == "down") selected_flag <- selected_flag & result_df[[lfc_col]] < 0
selected <- intersect(unique(result_df$gene_id[selected_flag]), universe)
min_size <- as.integer(cfg$min_gene_set_size)
max_size <- as.integer(cfg$max_gene_set_size)
if (method %in% c("fgsea", "ranked", "gsea", "clusterprofiler_gsea")) {
  ranked_bounds <- effective_ranked_bounds(cfg, method)
  min_size <- ranked_bounds$minimum
  max_size <- ranked_bounds$maximum
}
p_adjust <- if (!is.null(cfg$p_adjust_method) && nzchar(cfg$p_adjust_method)) cfg$p_adjust_method else "BH"
term2gene <- unique(mapping[, c("term_id", "gene_id")])
term2name <- unique(mapping[, c("term_id", "term_name")])
colnames(term2gene) <- c("term", "gene")
colnames(term2name) <- c("term", "name")

# Freeze both the direct source mapping and the effective (possibly
# ancestor-propagated) analysis mapping.  Snapshot creation is additive and
# non-fatal so an unavailable serializer never invalidates valid enrichment.
snapshot_gson <- NULL
gson_snapshot_rows <- list()
write_gson_snapshot <- function(frame, names, stem, label) {
  if (!requireNamespace("gson", quietly = TRUE) || !nrow(frame)) return(NULL)
  tryCatch({
    pairs <- unique(data.frame(gsid = as.character(frame[[1]]), gene = as.character(frame[[2]]), stringsAsFactors = FALSE))
    term_names <- unique(data.frame(gsid = as.character(names[[1]]), name = as.character(names[[2]]), stringsAsFactors = FALSE))
    snapshot <- gson::gson(gsid2gene = pairs, gsid2name = term_names,
                           species = as.character(if (!is.null(cfg$organism_name)) cfg$organism_name else "Bacterial RNA-seq sample"),
                           gsname = label, version = format(Sys.Date()), accessed_date = as.character(Sys.Date()),
                           keytype = "USER_GENE_ID", info = paste("Source:", cfg$mapping_file))
    path <- file.path(out_dir, paste0(stem, ".gson"))
    gson::write.gson(snapshot, path)
    restored <- gson::read.gson(path)
    if (!methods::is(restored, "GSON")) stop("GSON round-trip did not return a GSON object")
    checksum <- unname(tools::md5sum(path))
    gson_snapshot_rows[[length(gson_snapshot_rows) + 1L]] <<- data.frame(
      snapshot = basename(path), source = as.character(cfg$mapping_file), name = label,
      version = as.character(utils::packageVersion("gson")), accessed_date = as.character(Sys.Date()),
      key_type = "USER_GENE_ID", mapping_count = nrow(pairs), term_count = length(unique(pairs$gsid)),
      checksum_algorithm = "MD5", checksum = checksum, status = "complete", stringsAsFactors = FALSE)
    restored
  }, error = function(e) {
    message("GSON snapshot warning (", label, "): ", conditionMessage(e))
    NULL
  })
}
direct_term2gene <- unique(data.frame(term = direct_mapping$term_id, gene = direct_mapping$gene_id, stringsAsFactors = FALSE))
direct_term2name <- unique(data.frame(term = direct_mapping$term_id, name = direct_mapping$term_name, stringsAsFactors = FALSE))
invisible(write_gson_snapshot(direct_term2gene, direct_term2name, "custom_mapping_snapshot", "Direct custom mapping"))
snapshot_gson <- write_gson_snapshot(term2gene, term2name, "analysis_mapping_snapshot", "Effective analysis mapping")
if (length(gson_snapshot_rows)) write_tsv(do.call(rbind, gson_snapshot_rows), file.path(out_dir, "gson_snapshot_provenance.tsv"))

if (!is.null(cfg$mesh_orthology_provenance)) message("MeSH evidence: inferred sequence-validated donor literature associations")
message("Method: ", method)
message("Functional task: ", cfg$contrast, " | Running ", method, " enrichment")
message("Universe genes with annotation: ", length(universe))
message("Selected genes with annotation: ", length(selected))

output <- NULL
if (!is.null(mesh_unavailable)) {
  output <- data.frame(ID = character(), Description = character(), pvalue = numeric(), p.adjust = numeric())
} else if (method %in% c("ora", "clusterprofiler", "enricher")) {
  # Direct GO evidence defines the primary ORA family; propagated memberships remain available for descriptive views.
  ora <- directional_ora(result_df, direct_mapping, universe, cfg, padj_col, lfc_col)
  output <- ora$results
  universe <- ora$universe
  mapping <- direct_mapping
  write_tsv(ora$coverage, file.path(out_dir, "ora_annotation_coverage.tsv"))
  for (direction_name in unique(output$direction)) {
    write_tsv(output[output$direction == direction_name, , drop = FALSE],
              file.path(out_dir, paste0("enrichment_", direction_name, ".tsv")))
  }
  write_json_file(list(schema = 1, method = "Directional hypergeometric ORA + BH",
    contrast = if (!is.null(cfg$contrast)) cfg$contrast else basename(cfg$result_file),
    positive_effect = "Higher in the supplied DE numerator/test condition than its denominator/reference",
    direction = cfg$direction, padj_cutoff = padj_cutoff, padj_operator = "<",
    lfc_cutoff = lfc_cutoff, coverage = ora$coverage,
    mapping_policy = "Direct selected-source annotations; ancestor propagation is excluded from the inferential ORA family",
    input_md5 = as.list(tools::md5sum(c(cfg$result_file, cfg$mapping_file)))),
    file.path(out_dir, "ora_method_provenance.json"))
} else if (method == "nsea") {
  # NSEA keeps diffusion inside the permutation null; ordinary GSEA of smoothed scores is not equivalent.
  enrichment_library <- file.path(dirname(dirname(R.home())), "bra-enrichment-library",
                                  paste(R.version$major, strsplit(R.version$minor, ".", fixed = TRUE)[[1]][1], sep = "."))
  if (dir.exists(enrichment_library)) .libPaths(c(enrichment_library, .libPaths()))
  if (!requireNamespace("enrichit", quietly = TRUE) || utils::packageVersion("enrichit") < "0.2.7") {
    stop("Network-aware enrichment requires enrichit >= 0.2.7 in the analysis R environment. Install/qualify that dependency before selecting NSEA; no ordinary GSEA fallback is used.")
  }
  required_api <- c("geneList", "network", "gene_sets", "mode", "significance", "nPerm", "seed")
  if (!all(required_api %in% names(formals(enrichit::nsea)))) stop("The installed enrichit::nsea API does not support the calibrated whole-pipeline route.")
  # Match the existing DE input handoff: archive literal table text, never evaluate it or infer host paths.
  if (!is.null(cfg$nsea_network_tsv) && length(cfg$nsea_network_tsv) == 1L && nzchar(cfg$nsea_network_tsv)) {
    extension <- if (identical(cfg$nsea_network_format, "csv")) ".csv" else ".tsv"
    cfg$nsea_network_file <- file.path(out_dir, "Intermediate files", "NSEA", paste0("network_input", extension))
    dir.create(dirname(cfg$nsea_network_file), recursive = TRUE, showWarnings = FALSE)
    writeLines(cfg$nsea_network_tsv, cfg$nsea_network_file, useBytes = TRUE)
  }
  if (!as_flag(cfg$nsea_background_confirmed) || is.null(cfg$nsea_network_file) || !file.exists(cfg$nsea_network_file)) stop("NSEA requires a supplied full-background bacterial network and confirmation that its IDs match the DE/mapping IDs. Do not supply a DEG-only subnetwork.")
  if (is.null(cfg$biological_mapping_provenance) || !nzchar(trimws(cfg$biological_mapping_provenance))) stop("Record the bacterial species/taxon, network source and release in the optional-route provenance field.")
  if (is.null(rank_col) || is.na(rank_col) || !rank_col %in% names(result_df) || grepl("^(p|pvalue|pval|padj|fdr|qvalue)$", tolower(rank_col))) stop("NSEA signed mode requires a signed DE statistic, such as stat, not a p-value.")
  net <- read_table_auto(cfg$nsea_network_file, colClasses = "character", identifier_column = c("from", "to"))
  if (!all(c("from", "to") %in% names(net))) stop("Network columns must be from, to and optionally weight, using the same gene IDs as the DE table.")
  net$from <- trimws(as.character(net$from)); net$to <- trimws(as.character(net$to))
  if (anyNA(net$from) || anyNA(net$to) || any(!nzchar(net$from)) || any(!nzchar(net$to))) stop("Network endpoint IDs must be nonempty.")
  net$weight <- if ("weight" %in% names(net)) suppressWarnings(as.numeric(net$weight)) else rep(1, nrow(net))
  if (any(!is.finite(net$weight) | net$weight <= 0)) stop("NSEA edge weights must be finite and positive; signed co-expression correlations cannot be used as edge weights.")
  input_edges <- nrow(net); input_nodes <- unique(c(net$from, net$to))
  net <- map_downloaded_network_ids(net, result_df, cfg, out_dir)
  full_background <- unique(result_df$gene_id)
  if (!is.null(cfg$universe_file) && nzchar(cfg$universe_file)) full_background <- intersect(full_background, as.character(universe_df[[1]]))
  net <- net[net$from %in% full_background & net$to %in% full_background & net$from != net$to, c("from", "to", "weight"), drop = FALSE]
  if (!nrow(net)) stop("No non-self network edges match the tested-gene background. Check organism and identifier namespace.")
  # One undirected edge per pair; repeated evidence does not multiply an interaction's weight.
  swap <- net$from > net$to;tmp <- net$from[swap];net$from[swap] <- net$to[swap];net$to[swap] <- tmp
  net <- stats::aggregate(weight ~ from + to, net, max)
  if (!nrow(net)) stop("No non-self network edges match the tested-gene background. Check organism, namespace and whether the network contains only selected genes.")
  nodes <- unique(c(net$from, net$to));ranks <- strict_gsea_ranks(result_df, rank_col, intersect(full_background, nodes))
  if (length(ranks) < 2L || !any(ranks != 0)) stop("Too few finite, nonzero signed scores overlap the network.")
  pathways <- lapply(split(direct_term2gene$gene, direct_term2gene$term), function(genes) intersect(unique(genes), names(ranks)))
  sizes <- lengths(pathways);pathways <- pathways[sizes >= min_size & sizes <= max_size]
  if (!length(pathways)) stop("No gene sets pass the size limits after intersection with the scored network background.")
  permutations <- suppressWarnings(as.numeric(cfg$nsea_permutations))
  if (length(permutations) != 1L || !is.finite(permutations) || permutations != floor(permutations) || permutations < 100L || permutations > 1000000L) stop("NSEA permutations must be an integer between 100 and 1000000.")
  permutations <- as.integer(permutations)
  seed <- gsea_seed_value(cfg)
  nsea_result <- enrichit::nsea(geneList = ranks, network = net, gene_sets = pathways,
    mode = "signed", significance = "whole_pipeline", nPerm = permutations, seed = seed,
    minGSSize = min_size, maxGSSize = max_size, p = 0.5, verbose = TRUE)
  output <- as.data.frame(nsea_result)
  if (!all(c("ID", "pvalue", "p.adjust") %in% names(output))) stop("Unexpected NSEA result schema.")
  labels <- setNames(direct_term2name$name, direct_term2name$term)
  output$Description <- unname(labels[as.character(output$ID)])
  output$Description[is.na(output$Description)] <- as.character(output$ID[is.na(output$Description)])
  if (!"core_enrichment" %in% names(output)) output$core_enrichment <- rep("", nrow(output))
  output$geneID <- as.character(output$core_enrichment)
  output$leadingEdge <- output$geneID
  output$Count <- vapply(strsplit(output$geneID, "/", fixed = TRUE), function(x) sum(nzchar(x)), integer(1))
  output$method <- rep("NSEA signed / whole-pipeline permutation", nrow(output))
  if (!is.null(cfg$nsea_orthology_provenance)) output$method <- paste0(output$method, " / inferred orthology network")
  universe <- names(ranks)
  mapping <- direct_mapping[direct_mapping$gene_id %in% universe, , drop = FALSE]
  selected <- intersect(selected, universe)
  saveRDS(nsea_result, file.path(out_dir, "nsea_result.rds"))
  write_tsv(net, file.path(out_dir, "nsea_network_used.tsv"))
  write_tsv(data.frame(gene_id = names(ranks), signed_score = unname(ranks)), file.path(out_dir, "nsea_input_scores.tsv"))
  write_json_file(list(status = "completed", engine = "enrichit::nsea", version = as.character(utils::packageVersion("enrichit")),
    mode = "signed", significance = "whole_pipeline", permutations = permutations, minimum_pvalue = 1 / (permutations + 1), seed = seed,
    source = cfg$biological_mapping_provenance, input_edges = input_edges, retained_edges = nrow(net),
    orthology_transfer = cfg$nsea_orthology_provenance,
    input_nodes = length(input_nodes), retained_nodes = length(nodes), scored_nodes = length(ranks),
    tested_genes_without_network_edges = length(setdiff(full_background, nodes)), eligible_sets = length(pathways),
    below_minimum = sum(sizes < min_size), above_maximum = sum(sizes > max_size),
    mapping_policy = if (!is.null(cfg$nsea_orthology_provenance)) "Direct input-organism gene sets; donor network transferred by validated reciprocal protein matches and intersected with the scored input-gene background" else "Direct supplied annotations, intersected with the scored network background; no inferred identifier translation",
    input_md5 = as.list(tools::md5sum(c(cfg$result_file, cfg$mapping_file, cfg$nsea_network_file)))), file.path(out_dir, "nsea_provenance.json"))
} else if (method %in% c("fgsea", "ranked", "gsea", "clusterprofiler_gsea")) {
  check_packages(if (method == "clusterprofiler_gsea") c("clusterProfiler") else c("fgsea"))
  if (is.na(rank_col) || is.null(rank_col)) stop("A numeric ranking column is required for ranked enrichment.")
  ranks <- strict_gsea_ranks(result_df, rank_col, universe)
  gsea_seed <- gsea_seed_value(cfg)
  pathways <- split(term2gene$gene, term2gene$term)
  pathways <- lapply(pathways, unique)
  pathways <- lapply(pathways, intersect, y = names(ranks))
  pathways <- pathways[lengths(pathways) >= min_size & lengths(pathways) <= max_size]
  if (!length(pathways)) stop("No gene sets remain after applying the size filters and identifier mapping.")
  if (method == "clusterprofiler_gsea") {
    gsea_arguments <- list(geneList = ranks, minGSSize = min_size, maxGSSize = max_size,
                           pvalueCutoff = 1, pAdjustMethod = p_adjust, eps = 0, verbose = FALSE)
    if (!is.null(snapshot_gson)) gsea_arguments$gson <- snapshot_gson else {
      gsea_arguments$TERM2GENE <- term2gene; gsea_arguments$TERM2NAME <- term2name
    }
    gsea_options <- advanced_package_options(cfg, "clusterprofiler_gsea")
    if (isTRUE(gsea_options$seed)) stop("Use the GSEA seed field; clusterProfiler's boolean seed mode replaces that seed internally.")
    gsea_arguments$seed <- FALSE
    set.seed(gsea_seed)
    gsea <- call_with_advanced_options(
      clusterProfiler::GSEA,
      gsea_arguments,
      cfg, "clusterprofiler_gsea", "clusterProfiler::GSEA",
      protected = c("geneList", "gson", "TERM2GENE", "TERM2NAME")
    )
    output <- as.data.frame(gsea)
    if (nrow(output)) {
      output <- correct_clusterprofiler_leading_edges(output, gsea@geneList, gsea@geneSets)
      output$leadingEdge <- gsub("/", ",", as.character(output$core_enrichment), fixed = TRUE)
      output$method <- rep("clusterProfiler GSEA", nrow(output))
      output <- output[order(output$p.adjust, -abs(output$NES), na.last = TRUE), , drop = FALSE]
    } else {
      output <- data.frame(ID = character(), Description = character(), enrichmentScore = numeric(), NES = numeric(),
                           pvalue = numeric(), p.adjust = numeric(), qvalue = numeric(), leadingEdge = character(),
                           setSize = integer(), method = character())
    }
  } else {
  set.seed(gsea_seed)
  write_json_file(list(schema = 1, status = "prepared", engine = "fgsea::fgseaMultilevel"), file.path(out_dir, "gsea rng provenance.json"))
  saveRDS(get(".Random.seed", envir = .GlobalEnv, inherits = FALSE), file.path(out_dir, "gsea rng before.rds"), version = 2)
  gsea_rng_kind <- RNGkind()
  message("Functional task: ", cfg$contrast, " | fgsea multilevel ranked enrichment")
  fg <- call_with_advanced_options(
    fgsea::fgseaMultilevel,
    list(pathways = pathways, stats = ranks, minSize = min_size, maxSize = max_size,
         eps = 0, scoreType = "std"),
    cfg, "fgsea_multilevel", "fgsea::fgseaMultilevel",
    protected = c("pathways", "stats")
  )
  saveRDS(get(".Random.seed", envir = .GlobalEnv, inherits = FALSE), file.path(out_dir, "gsea rng after.rds"), version = 2)
  write_json_file(list(schema = 1, status = "complete", engine = "fgsea::fgseaMultilevel",
    seed = gsea_seed, randomness = "Explicitly seeded; reproducibility also requires identical inputs and runtime context",
    before_state_file = "gsea rng before.rds", after_state_file = "gsea rng after.rds",
    rng_kind = gsea_rng_kind, r_version = R.version.string,
    package_version = as.character(utils::packageVersion("fgsea")),
    replay_requires = "Restore the before state with identical code, inputs, options, R/RNG and runtime context"),
    file.path(out_dir, "gsea rng provenance.json"))
  fg <- as.data.frame(fg)
  if (nrow(fg)) {
    fg$leadingEdge <- vapply(fg$leadingEdge, paste, collapse = ",", FUN.VALUE = character(1))
    desc_map <- setNames(term2name$name, term2name$term)
    fg$Description <- unname(desc_map[fg$pathway])
    fg$Description[is.na(fg$Description)] <- fg$pathway[is.na(fg$Description)]
    output <- data.frame(
      ID = fg$pathway,
      Description = fg$Description,
      enrichmentScore = fg$ES,
      NES = fg$NES,
      pvalue = fg$pval,
      p.adjust = fg$padj,
      qvalue = fg$padj,
      leadingEdge = fg$leadingEdge,
      setSize = fg$size,
      method = "fgsea ranked enrichment",
      check.names = FALSE
    )
    output <- output[order(output$p.adjust, -abs(output$NES), na.last = TRUE), , drop = FALSE]
  } else {
    output <- data.frame(ID = character(), Description = character(), enrichmentScore = numeric(), NES = numeric(),
                         pvalue = numeric(), p.adjust = numeric(), qvalue = numeric(), leadingEdge = character(),
                         setSize = integer(), method = character())
  }
  }
  write_json_file(gsea_run_provenance(cfg, ranks, pathways, gsea_seed,
    if (method == "clusterprofiler_gsea") "clusterProfiler::GSEA" else "fgsea::fgseaMultilevel"),
    file.path(out_dir, "gsea_method_provenance.json"))
  # Preserve the actual native vector, filtered memberships and applied weight.
  signed_metric <- rank_col %in% c("stat", "WaldStatistic", "t", "log2FoldChange", "logFC", "log2fc", "rank_score") || as_flag(cfg$rank_metric_signed, FALSE)
  tryCatch(if (method == "clusterprofiler_gsea") {
    native_options <- advanced_package_options(cfg, "clusterprofiler_gsea")
    if (is.null(gsea) || !methods::is(gsea, "gseaResult")) stop("No successful native GSEA object is available")
    exponent <- if (!is.null(gsea@params$exponent)) gsea@params$exponent else if (!is.null(native_options$exponent)) native_options$exponent else 1
    score_type <- if (!is.null(gsea@params$scoreType)) gsea@params$scoreType else if (!is.null(native_options$scoreType)) native_options$scoreType else "std"
    export_gsea_display_inputs(gsea@geneList, gsea@geneSets, output, out_dir, rank_col, exponent, score_type, "clusterProfiler", signed_metric)
  } else {
    native_options <- advanced_package_options(cfg, "fgsea_multilevel")
    exponent <- if (!is.null(native_options$gseaParam)) native_options$gseaParam else 1
    score_type <- if (!is.null(native_options$scoreType)) native_options$scoreType else "std"
    export_gsea_display_inputs(ranks, pathways, output, out_dir, rank_col, exponent, score_type, "fgsea", signed_metric)
  }, error = function(e) {
    message("GSEA display export unavailable: ", conditionMessage(e))
    write_json_file(list(schema = 1, status = "unavailable", reason = conditionMessage(e)), file.path(out_dir, "gsea_display_provenance.json"))
  })
} else if (method %in% c("topgo", "go-topology")) {
  check_packages(c("topGO"))
  if (length(selected) < 1L) stop("No genes passed the selected thresholds for topGO.")
  if (!all(grepl("^GO:[0-9]+$", mapping$term_id))) stop("topGO requires GO identifiers in the form GO:0000000. Use ORA or fgsea for KEGG, COG, eggNOG, BioCyc, or custom terms.")
  # topGO creates its ontology lookup tables in .onAttach, not requireNamespace().
  suppressPackageStartupMessages(library(topGO))

  ontology_raw <- cfg$go_ontology
  if (is.null(ontology_raw) || length(ontology_raw) < 1L || is.na(ontology_raw[1]) || !nzchar(trimws(as.character(ontology_raw[1])))) {
    ontology_raw <- "All (BP + MF + CC)"
  }
  ontology_request <- toupper(trimws(as.character(ontology_raw)[1]))
  all_ontology_labels <- c("ALL", "ALL (BP + MF + CC)", "BP + MF + CC", "BP+MF+CC")
  ontologies <- if (ontology_request %in% all_ontology_labels) c("BP", "MF", "CC") else ontology_request
  if (!all(ontologies %in% c("BP", "MF", "CC"))) ontologies <- "BP"
  run_all_ontologies <- length(ontologies) > 1L

  gene2go <- split(mapping$term_id, mapping$gene_id)
  gene2go <- lapply(gene2go, unique)
  all_genes <- factor(as.integer(universe %in% selected))
  names(all_genes) <- universe

  topgo_data_options <- advanced_package_options(cfg, "topgo_data")
  classic_options <- advanced_package_options(cfg, "topgo_classic_test")
  weight_options <- advanced_package_options(cfg, "topgo_weight_test")
  classic_algorithm <- if (!is.null(classic_options$algorithm)) as.character(classic_options$algorithm)[1] else "classic"
  classic_statistic <- if (!is.null(classic_options$statistic)) as.character(classic_options$statistic)[1] else "fisher"
  weight_algorithm <- if (!is.null(weight_options$algorithm)) as.character(weight_options$algorithm)[1] else "weight01"
  weight_statistic <- if (!is.null(weight_options$statistic)) as.character(weight_options$statistic)[1] else "fisher"
  parse_p <- function(x) suppressWarnings(as.numeric(sub("^<\\s*", "", as.character(x))))

  # topGO constructs one ontology graph at a time.  "All" therefore runs BP,
  # MF, and CC independently and then combines the term tables into one result.
  # If an advanced topGOdata ontology override is present, retain it for a
  # single-ontology run but ignore only that override in All mode so each graph
  # is actually tested once.
  topgo_config_for_branch <- function(branch) {
    branch_cfg <- cfg
    if (run_all_ontologies && !is.null(topgo_data_options$ontology)) {
      overrides <- topgo_data_options
      overrides$ontology <- NULL
      if (is.null(branch_cfg$advanced_package_options)) branch_cfg$advanced_package_options <- list()
      branch_cfg$advanced_package_options$topgo_data <- if (length(overrides)) {
        as.character(jsonlite::toJSON(overrides, auto_unbox = TRUE, null = "null", na = "null"))
      } else {
        "{}"
      }
    }
    branch_cfg
  }

  run_topgo_branch <- function(branch) {
    branch_cfg <- topgo_config_for_branch(branch)
    branch_options <- advanced_package_options(branch_cfg, "topgo_data")
    effective_ontology <- if (!is.null(branch_options$ontology)) toupper(as.character(branch_options$ontology)[1]) else branch
    if (!effective_ontology %in% c("BP", "MF", "CC")) effective_ontology <- branch

    message("topGO ontology branch: ", branch)
    go_data <- call_with_advanced_options(
      methods::new,
      list(Class = "topGOdata", ontology = branch, allGenes = all_genes,
           geneSel = function(x) x == 1L, annot = topGO::annFUN.gene2GO,
           gene2GO = gene2go, nodeSize = min_size),
      branch_cfg, "topgo_data", paste0("methods::new [topGOdata ", branch, "]"),
      protected = c("Class", "allGenes", "geneSel", "annot", "gene2GO")
    )

    used_go <- topGO::usedGO(go_data)
    if (!length(used_go)) {
      message("topGO ", branch, ": no terms remain after ontology and node-size filtering; branch skipped.")
      return(NULL)
    }

    classic <- call_with_advanced_options(
      topGO::runTest,
      list(object = go_data, algorithm = "classic", statistic = "fisher"),
      cfg, "topgo_classic_test", paste0("topGO::runTest [secondary test ", branch, "]"), protected = "object"
    )
    weight <- call_with_advanced_options(
      topGO::runTest,
      list(object = go_data, algorithm = "weight01", statistic = "fisher"),
      cfg, "topgo_weight_test", paste0("topGO::runTest [primary test ", branch, "]"), protected = "object"
    )
    tab <- call_with_advanced_options(
      topGO::GenTable,
      list(object = go_data, secondaryResult = classic, primaryResult = weight,
           topNodes = length(used_go)),
      cfg, "topgo_gen_table", paste0("topGO::GenTable [", branch, "]"),
      protected = c("object", "secondaryResult", "primaryResult")
    )
    if (!nrow(tab)) return(NULL)

    pval <- parse_p(tab$primaryResult)
    data.frame(
      ID = tab$GO.ID,
      Description = tab$Term,
      ontology = rep(branch, nrow(tab)),
      Annotated = as.integer(tab$Annotated),
      Significant = as.integer(tab$Significant),
      Expected = as.numeric(tab$Expected),
      secondaryPvalue = parse_p(tab$secondaryResult),
      pvalue = pval,
      geneID = vapply(tab$GO.ID, function(go) paste(intersect(selected, names(Filter(function(x) go %in% x, gene2go))), collapse = "/"), character(1)),
      Count = as.integer(tab$Significant),
      secondary_test = paste(classic_algorithm, classic_statistic, sep = "/"),
      primary_test = paste(weight_algorithm, weight_statistic, sep = "/"),
      method = paste0("topGO ", weight_algorithm, " ", weight_statistic, " ", effective_ontology),
      check.names = FALSE
    )
  }

  branch_results <- lapply(ontologies, run_topgo_branch)
  branch_results <- Filter(function(x) !is.null(x) && nrow(x) > 0L, branch_results)
  if (!length(branch_results)) {
    output <- data.frame(
      ID = character(), Description = character(), ontology = character(), Annotated = integer(),
      Significant = integer(), Expected = numeric(), secondaryPvalue = numeric(), pvalue = numeric(),
      p.adjust = numeric(), qvalue = numeric(), geneID = character(), Count = integer(),
      secondary_test = character(), primary_test = character(), method = character(),
      check.names = FALSE
    )
  } else {
    output <- do.call(rbind, branch_results)
    # When All is selected, control FDR across the combined BP + MF + CC table.
    # With one branch this is identical to the previous within-branch correction.
    output$p.adjust <- p.adjust(output$pvalue, method = p_adjust)
    output$qvalue <- output$p.adjust
    output <- output[order(output$p.adjust, output$pvalue, output$ontology, na.last = TRUE), , drop = FALSE]
    rownames(output) <- NULL
  }

} else {
  stop("Unknown enrichment method: ", method)
}

if (!"source" %in% colnames(output)) output$source <- rep(as.character(cfg$annotation_source), nrow(output))

# A comparison is meaningful only when the input itself declares at least two
# contrasts.  Never synthesize groups from a single DE result.
multi_contrast <- data.frame(Cluster = character(), ID = character(), Description = character(),
                             GeneRatio = character(), BgRatio = character(), pvalue = numeric(),
                             p.adjust = numeric(), qvalue = numeric(), geneID = character(), Count = integer(),
                             stringsAsFactors = FALSE)
contrast_col <- colnames(result_df)[tolower(colnames(result_df)) %in% c("contrast", "comparison", "contrast_name")][1]
if (!is.na(contrast_col) && !is.null(contrast_col)) {
  contrast_values <- trimws(as.character(result_df[[contrast_col]]))
  declared <- unique(contrast_values[nzchar(contrast_values) & !is.na(contrast_values)])
  if (length(declared) >= 2L && requireNamespace("clusterProfiler", quietly = TRUE)) {
    gene_clusters <- lapply(declared, function(label) intersect(unique(result_df$gene_id[selected_flag & contrast_values == label]), universe))
    names(gene_clusters) <- declared
    gene_clusters <- gene_clusters[lengths(gene_clusters) > 0L]
    if (length(gene_clusters) >= 2L) {
      compared <- tryCatch(clusterProfiler::compareCluster(
        geneCluster = gene_clusters, fun = clusterProfiler::enricher, universe = universe,
        TERM2GENE = term2gene, TERM2NAME = term2name, pAdjustMethod = p_adjust,
        pvalueCutoff = 1, qvalueCutoff = 1, minGSSize = min_size, maxGSSize = max_size
      ), error = function(e) { message("compareCluster warning: ", conditionMessage(e)); NULL })
      if (!is.null(compared)) multi_contrast <- as.data.frame(compared)
    }
  }
}

# Optional KEGG statistics are gated by an explicit validated-ID column.  Raw
# locus tags are never sent to KEGG wrappers.  Network/cache failures remain
# non-fatal because the native KEGG map workflow is independent.
kegg_wrapper_results <- data.frame(ID = character(), Description = character(), engine = character(), organism = character(),
                                   key_type = character(), validated_kegg_ids = character(), original_rnaseq_ids = character(),
                                   stringsAsFactors = FALSE)
validated_col <- colnames(result_df)[tolower(colnames(result_df)) %in% c("validated_kegg_gene_id", "accepted_kegg_gene_id")][1]
kegg_organism <- tolower(trimws(sub("[|·].*$", "", as.character(if (!is.null(cfg$integrated_kegg_organism)) cfg$integrated_kegg_organism else ""))))
kegg_ids_validated <- !is.na(validated_col) && !is.null(validated_col) && grepl("^[a-z][a-z0-9]{1,5}$", kegg_organism)
if (kegg_ids_validated && !isTRUE(cfg$kegg_ids_source_validated)) {
  warning("KEGG wrapper inference skipped because validated_kegg_gene_id lacks a documented direct crosswalk. Use the direct-mapping pathway workflow.", call. = FALSE)
  kegg_ids_validated <- FALSE
}
if (kegg_ids_validated) {
  accepted <- trimws(as.character(result_df[[validated_col]]))
  valid <- grepl(paste0("^", kegg_organism, ":[^:[:space:]]+$"), accepted)
  kegg_ids_validated <- any(valid)
  if (kegg_ids_validated) {
    bare <- sub(paste0("^", kegg_organism, ":"), "", accepted)
    reverse_ids <- split(as.character(result_df$gene_id[valid]), bare[valid])
    append_kegg <- function(value, engine) {
      if (is.null(value)) return()
      table <- as.data.frame(value)
      if (!nrow(table)) return()
      gene_column <- if ("geneID" %in% colnames(table)) "geneID" else if ("core_enrichment" %in% colnames(table)) "core_enrichment" else NULL
      table$engine <- engine; table$organism <- kegg_organism; table$key_type <- "validated KEGG gene ID"
      table$validated_kegg_ids <- if (!is.null(gene_column)) as.character(table[[gene_column]]) else ""
      table$original_rnaseq_ids <- if (!is.null(gene_column)) vapply(strsplit(as.character(table[[gene_column]]), "/", fixed = TRUE), function(ids) paste(unique(unlist(reverse_ids[ids], use.names = FALSE)), collapse = "/"), character(1)) else ""
      kegg_wrapper_results <<- if (nrow(kegg_wrapper_results)) rbind(kegg_wrapper_results, table) else table
    }
    tryCatch({
      selected_kegg <- unique(bare[valid & selected_flag])
      if (length(selected_kegg)) {
        append_kegg(clusterProfiler::enrichKEGG(gene = selected_kegg, organism = kegg_organism, keyType = "kegg", pvalueCutoff = 1, pAdjustMethod = p_adjust, minGSSize = min_size, maxGSSize = max_size), "clusterProfiler::enrichKEGG")
        append_kegg(clusterProfiler::enrichMKEGG(gene = selected_kegg, organism = kegg_organism, keyType = "kegg", pvalueCutoff = 1, pAdjustMethod = p_adjust, minGSSize = min_size, maxGSSize = max_size), "clusterProfiler::enrichMKEGG")
      }
      if (method %in% c("fgsea", "ranked", "gsea", "clusterprofiler_gsea") && !is.na(rank_col) && !is.null(rank_col)) {
        values <- suppressWarnings(as.numeric(result_df[[rank_col]]))[valid]
        names(values) <- bare[valid]
        values <- values[is.finite(values)]
        if (anyDuplicated(names(values))) values <- vapply(split(values, names(values)), function(x) x[which.max(abs(x))], numeric(1))
        values <- sort(values, decreasing = TRUE)
        if (length(values) >= 2L) {
          append_kegg(clusterProfiler::gseKEGG(geneList = values, organism = kegg_organism, keyType = "kegg", pvalueCutoff = 1, pAdjustMethod = p_adjust, minGSSize = min_size, maxGSSize = max_size, eps = 0, verbose = FALSE), "clusterProfiler::gseKEGG")
          append_kegg(clusterProfiler::gseMKEGG(geneList = values, organism = kegg_organism, keyType = "kegg", pvalueCutoff = 1, pAdjustMethod = p_adjust, minGSSize = min_size, maxGSSize = max_size, eps = 0, verbose = FALSE), "clusterProfiler::gseMKEGG")
        }
      }
    }, error = function(e) message("Validated KEGG wrapper warning: ", conditionMessage(e)))
  }
}
write_tsv(kegg_wrapper_results, file.path(out_dir, "kegg_clusterprofiler_results.tsv"))

# Add transparent per-term summaries used by rich-factor, circular enrichment,
# DAG, and compartment visualizations.  These are descriptive columns only and
# never feed back into the statistical test.
up_genes <- unique(result_df$gene_id[base_selected_flag & result_df[[lfc_col]] > 0])
down_genes <- unique(result_df$gene_id[base_selected_flag & result_df[[lfc_col]] < 0])
map_universe <- mapping[mapping$gene_id %in% universe, c("gene_id", "term_id"), drop = FALSE]
term_genes <- split(map_universe$gene_id, map_universe$term_id)
term_genes <- lapply(term_genes, unique)
count_term_genes <- function(ids, genes) {
  vapply(ids, function(id) {
    values <- term_genes[[as.character(id)]]
    if (is.null(values)) return(0L)
    as.integer(sum(values %in% genes))
  }, integer(1))
}
if (nrow(output) && "ID" %in% colnames(output)) {
  ids <- as.character(output$ID)
  output$GeneSetSize <- vapply(ids, function(id) length(term_genes[[id]]), integer(1))
  output$SignificantGenes <- count_term_genes(ids, selected)
  output$UpregulatedGenes <- count_term_genes(ids, up_genes)
  output$DownregulatedGenes <- count_term_genes(ids, down_genes)
  if (method %in% c("fgsea", "ranked", "gsea", "clusterprofiler_gsea", "nsea")) {
    leading_n <- if ("leadingEdge" %in% colnames(output)) vapply(output$leadingEdge, function(x) {
      x <- trimws(as.character(x)); if (!nzchar(x)) return(0L); length(unique(strsplit(x, "[,;/|]", perl = TRUE)[[1]][nzchar(trimws(strsplit(x, "[,;/|]", perl = TRUE)[[1]]))]))
    }, integer(1)) else rep(0L, nrow(output))
    denom <- if ("setSize" %in% colnames(output)) suppressWarnings(as.numeric(output$setSize)) else as.numeric(output$GeneSetSize)
    output$RichFactor <- ifelse(is.finite(denom) & denom > 0, leading_n / denom, NA_real_)
    output$RichFactorDefinition <- rep("leading-edge genes / ranked gene-set size", nrow(output))
  } else {
    denom <- as.numeric(output$GeneSetSize)
    output$RichFactor <- ifelse(denom > 0, as.numeric(output$SignificantGenes) / denom, NA_real_)
    output$RichFactorDefinition <- rep("selected significant genes / annotated universe genes", nrow(output))
  }
  if (nrow(go_nodes)) {
    node_branch <- setNames(as.character(go_nodes$ontology), as.character(go_nodes$GO_ID))
    if (!"ontology" %in% colnames(output)) output$ontology <- unname(node_branch[ids])
    else {
      missing <- is.na(output$ontology) | !nzchar(as.character(output$ontology))
      output$ontology[missing] <- unname(node_branch[ids[missing]])
    }
  }
}

# Align a GOSemSim result to the requested GO-term universe.  GOSemSim may
# omit terms it cannot score or return a full matrix without dimnames; neither
# case should abort the other ontologies or semantic methods.
align_semantic_matrix <- function(value, requested_terms) {
  requested_terms <- unique(as.character(requested_terms))
  requested_terms <- requested_terms[!is.na(requested_terms) & nzchar(requested_terms)]
  aligned <- matrix(NA_real_, nrow = length(requested_terms), ncol = length(requested_terms),
                    dimnames = list(requested_terms, requested_terms))
  if (!length(requested_terms)) {
    attr(aligned, "missing_terms") <- character()
    return(aligned)
  }

  returned <- as.matrix(value)
  if (!length(returned)) {
    attr(aligned, "missing_terms") <- requested_terms
    return(aligned)
  }
  storage.mode(returned) <- "double"
  valid_names <- function(ids, expected_length) {
    !is.null(ids) && length(ids) == expected_length &&
      all(!is.na(ids) & nzchar(as.character(ids))) && !anyDuplicated(as.character(ids))
  }
  row_ids <- rownames(returned)
  column_ids <- colnames(returned)
  rows_named <- valid_names(row_ids, nrow(returned))
  columns_named <- valid_names(column_ids, ncol(returned))

  # A square semantic matrix uses the same ordered terms on both axes, so one
  # intact set of names can safely restore the other.  When both are absent
  # only an exact-size result can be mapped, using documented input order.
  if (!rows_named && columns_named && nrow(returned) == ncol(returned)) {
    row_ids <- as.character(column_ids)
    rows_named <- TRUE
  }
  if (!columns_named && rows_named && nrow(returned) == ncol(returned)) {
    column_ids <- as.character(row_ids)
    columns_named <- TRUE
  }
  if (!rows_named && !columns_named &&
      identical(dim(returned), c(length(requested_terms), length(requested_terms)))) {
    row_ids <- requested_terms
    column_ids <- requested_terms
    rows_named <- TRUE
    columns_named <- TRUE
  }

  returned_terms <- character()
  if (rows_named && columns_named) {
    row_positions <- match(requested_terms, as.character(row_ids))
    column_positions <- match(requested_terms, as.character(column_ids))
    present <- !is.na(row_positions) & !is.na(column_positions)
    returned_terms <- requested_terms[present]
    if (length(returned_terms)) {
      aligned[returned_terms, returned_terms] <- returned[
        row_positions[present], column_positions[present], drop = FALSE
      ]
    }
  }
  attr(aligned, "missing_terms") <- setdiff(requested_terms, returned_terms)
  aligned
}

semantic_branch_terms <- function(semantic_terms, ontology_by_go, branch) {
  ontology <- unname(ontology_by_go[semantic_terms])
  semantic_terms[!is.na(semantic_terms) & ontology %in% branch]
}

# GOSemSim is the primary semantic engine for custom bacterial GO mappings.
# It accepts GENE/GO/ONTOLOGY data, so no species OrgDb is required. Missing
# annotations are recorded as unavailable without invalidating enrichment.
semantic_methods <- c("Lin", "Wang", "Resnik", "Rel", "Jiang")
semantic_provenance <- list(engine = "GOSemSim", status = "not_applicable", method = "Lin", requested_methods = semantic_methods,
                            package_version = if (requireNamespace("GOSemSim", quietly = TRUE)) as.character(utils::packageVersion("GOSemSim")) else NULL,
                            mapping_source = cfg$mapping_file, ontology = NULL, methods = list(), message = NULL)
if (isTRUE(cfg$gsea_companion) || isTRUE(cfg$optional_enrichment_companion)) {
  semantic_provenance$status <- "not_requested"
  semantic_provenance$message <- "The companion report is scoped to ranked enrichment. See the primary ORA report for GO semantic similarity."
} else if (length(go_seed_ids) && "ID" %in% colnames(output) && nrow(output)) {
  # Legacy configurations may still contain go_semantic_method. It is accepted
  # for compatibility but no longer restricts calculation to one metric.
  if (!requireNamespace("GOSemSim", quietly = TRUE)) {
    semantic_provenance$status <- "unavailable"
    semantic_provenance$message <- "Install the declared GOSemSim dependency to calculate semantic similarity."
    semantic_provenance$methods <- setNames(lapply(semantic_methods, function(method) list(status = "unavailable", error = semantic_provenance$message)), semantic_methods)
  } else {
    ontology_by_go <- setNames(as.character(go_nodes$ontology), as.character(go_nodes$GO_ID))
    semantic_annotation <- data.frame(GENE = as.character(direct_mapping$gene_id), GO = as.character(direct_mapping$term_id),
                                      ONTOLOGY = unname(ontology_by_go[as.character(direct_mapping$term_id)]), stringsAsFactors = FALSE)
    semantic_annotation <- unique(semantic_annotation[semantic_annotation$ONTOLOGY %in% c("BP", "MF", "CC"), , drop = FALSE])
    # Direct gene-to-GO evidence builds the semantic information model, but the
    # terms being compared come from the enriched ontology universe.  Propagated
    # ancestors are valid enriched terms even when they are not direct leaf
    # annotations, so restricting this set to semantic_annotation$GO made later
    # GOSemSim matrices incomplete for the interactive top-term selection.
    semantic_terms <- unique(as.character(output$ID[as.character(output$ID) %in% names(ontology_by_go)]))
    semantic_matrices <- setNames(lapply(semantic_methods, function(method) matrix(NA_real_, nrow = length(semantic_terms), ncol = length(semantic_terms), dimnames = list(semantic_terms, semantic_terms))), semantic_methods)
    semantic_errors <- setNames(vector("list", length(semantic_methods)), semantic_methods); gene_similarity_rows <- list(); cluster_similarity_rows <- list()
    semantic_term_ontology <- unname(ontology_by_go[semantic_terms])
    unclassified_semantic_terms <- semantic_terms[is.na(semantic_term_ontology) | !(semantic_term_ontology %in% c("BP", "MF", "CC"))]
    if (length(unclassified_semantic_terms)) {
      for (semantic_method in semantic_methods) {
        semantic_errors[[semantic_method]] <- paste0(
          "GO terms without a BP/MF/CC ontology were retained as NA: ",
          paste(unclassified_semantic_terms, collapse = ", ")
        )
      }
    }
    semantic_gene_limit <- if (!is.null(cfg$go_semantic_gene_limit) && is.finite(as.numeric(cfg$go_semantic_gene_limit))) max(2L, min(100L, as.integer(cfg$go_semantic_gene_limit))) else 30L
    # Preparing information-content data is the expensive part. Build it once
    # for each ontology and reuse it across all five semantic metrics.
    semantic_branch_data <- setNames(vector("list", 3L), c("BP", "MF", "CC"))
    semantic_branch_errors <- setNames(vector("list", 3L), c("BP", "MF", "CC"))
    for (branch in c("BP", "MF", "CC")) {
      branch_terms <- semantic_branch_terms(semantic_terms, ontology_by_go, branch)
      if (!length(branch_terms)) next
      branch_annotation <- semantic_annotation[semantic_annotation$ONTOLOGY == branch, , drop = FALSE]
      message("Functional task: ", cfg$contrast, " | Preparing GO information content | ", branch)
      semantic_branch_data[[branch]] <- tryCatch(
        comparison_cached_value(cfg, list("GO information content", branch_annotation, branch,
          as.character(utils::packageVersion("GOSemSim")), as.character(utils::packageVersion("GO.db"))),
          function() GOSemSim::godata(annoDb = branch_annotation, ont = branch, computeIC = TRUE)),
        error = function(e) {
          semantic_branch_errors[[branch]] <<- conditionMessage(e)
          tryCatch(GOSemSim::godata(annoDb = branch_annotation, ont = branch, computeIC = FALSE), error = function(...) NULL)
        }
      )
    }
    semantic_model_keys <- lapply(semantic_branch_data, function(data) {
      if (is.null(data) || !requireNamespace("digest", quietly = TRUE)) return(NULL)
      digest::digest(list(data, as.character(utils::packageVersion("GOSemSim")),
        as.character(utils::packageVersion("GO.db"))), algo = "sha256")
    })
    run_semantic_method <- function(semantic_method) {
      semantic_matrices <- setNames(list(matrix(NA_real_, nrow = length(semantic_terms), ncol = length(semantic_terms),
        dimnames = list(semantic_terms, semantic_terms))), semantic_method)
      semantic_errors <- setNames(list(semantic_errors[[semantic_method]]), semantic_method)
      gene_similarity_rows <- list()
      cluster_similarity_rows <- list()
      missing_evidence_reported <- FALSE

      for (branch in c("BP", "MF", "CC")) {
        branch_terms <- semantic_branch_terms(semantic_terms, ontology_by_go, branch)
        if (!length(branch_terms)) next
        branch_annotation <- semantic_annotation[semantic_annotation$ONTOLOGY == branch, , drop = FALSE]
        sem_data <- semantic_branch_data[[branch]]
        if (is.null(sem_data) || (semantic_method != "Wang" && length(semantic_branch_errors[[branch]]))) {
          branch_error <- semantic_branch_errors[[branch]]
          if (is.null(branch_error) || !length(branch_error) || !nzchar(as.character(branch_error))) branch_error <- "semantic data unavailable"
          semantic_errors[[semantic_method]] <- c(semantic_errors[[semantic_method]], paste(branch, branch_error))
          next
        }
        branch_matrix <- tryCatch(withCallingHandlers({
          message("Functional task: ", cfg$contrast, " | GO term similarity | ", semantic_method, " | ", branch, " | ", length(branch_terms), " terms")
          value <- comparison_cached_value(cfg,
            list("GO term similarity", semantic_model_keys[[branch]], semantic_method, sort(branch_terms)),
            function() GOSemSim::mgoSim(branch_terms, branch_terms, semData = sem_data, measure = semantic_method, combine = NULL))
          branch_genes <- head(unique(branch_annotation$GENE[branch_annotation$GENE %in% selected]), semantic_gene_limit)
          if (length(branch_genes) >= 2L) tryCatch({
            message("Functional task: ", cfg$contrast, " | Gene similarity | ", semantic_method, " | ", branch)
            gene_values <- comparison_cached_value(cfg,
              list("GO gene similarity", semantic_model_keys[[branch]], semantic_method, branch_genes),
              function() semantic_group_similarity(GOSemSim::mgeneSim, branch_genes, semData = sem_data, measure = semantic_method, combine = "BMA", verbose = FALSE))
            # GOSemSim removes all-NA genes; an empty matrix has no rows to export.
            if (length(gene_values)) {
              gene_long <- as.data.frame(as.table(gene_values), stringsAsFactors = FALSE); colnames(gene_long) <- c("gene_1", "gene_2", "similarity")
              gene_long$ontology <- branch; gene_long$method <- semantic_method; gene_similarity_rows[[length(gene_similarity_rows) + 1L]] <- gene_long
            }
          }, error = function(e) {
            semantic_errors[[semantic_method]] <<- c(semantic_errors[[semantic_method]],
              paste(branch, "gene similarity:", conditionMessage(e)))
            NULL
          })
          clusters <- lapply(split(branch_annotation$GENE[branch_annotation$GO %in% branch_terms], branch_annotation$GO[branch_annotation$GO %in% branch_terms]), unique)
          if (length(clusters) >= 2L) tryCatch({
            message("Functional task: ", cfg$contrast, " | Gene-set similarity | ", semantic_method, " | ", branch, " | ", length(clusters), " gene sets")
            cluster_values <- comparison_cached_value(cfg,
              list("GO cluster similarity", semantic_model_keys[[branch]], semantic_method, clusters),
              function() semantic_group_similarity(GOSemSim::mclusterSim, clusters, semData = sem_data, measure = semantic_method, combine = "BMA"))
            if (length(cluster_values)) {
              cluster_long <- as.data.frame(as.table(cluster_values), stringsAsFactors = FALSE); colnames(cluster_long) <- c("cluster_1", "cluster_2", "similarity")
              cluster_long$ontology <- branch; cluster_long$method <- semantic_method; cluster_similarity_rows[[length(cluster_similarity_rows) + 1L]] <- cluster_long
            }
          }, error = function(e) {
            semantic_errors[[semantic_method]] <<- c(semantic_errors[[semantic_method]],
              paste(branch, "gene-set similarity:", conditionMessage(e)))
            NULL
          })
          # Ancillary gene/group failures must not discard a valid term matrix.
          align_semantic_matrix(value, branch_terms)
        }, warning = function(w) {
          if (!identical(conditionMessage(w), "Evidence codes not found, 'drop' parameter will be ignored...")) return()
          missing_evidence_reported <<- TRUE
          tryInvokeRestart("muffleWarning")
        }), error = function(e) { semantic_errors[[semantic_method]] <<- c(semantic_errors[[semantic_method]], paste(branch, conditionMessage(e))); NULL })
        if (!is.null(branch_matrix)) {
          expected_dimensions <- c(length(branch_terms), length(branch_terms))
          if (!identical(dim(branch_matrix), expected_dimensions)) {
            semantic_errors[[semantic_method]] <- c(
              semantic_errors[[semantic_method]],
              paste(branch, "semantic matrix alignment returned", paste(dim(branch_matrix), collapse = "x"),
                    "instead of", paste(expected_dimensions, collapse = "x"))
            )
            next
          }
          missing_terms <- attr(branch_matrix, "missing_terms")
          if (length(missing_terms)) {
            semantic_errors[[semantic_method]] <- c(
              semantic_errors[[semantic_method]],
              paste0(branch, " omitted GO terms: ", paste(missing_terms, collapse = ", "))
            )
          }
          semantic_matrices[[semantic_method]][branch_terms, branch_terms] <- branch_matrix
        }
      }
      list(matrix = semantic_matrices[[semantic_method]], errors = semantic_errors[[semantic_method]],
           genes = gene_similarity_rows, clusters = cluster_similarity_rows, missing_evidence = missing_evidence_reported)
    }
    cpus <- suppressWarnings(as.integer(cfg$comparison_execution$cpus))
    comparisons <- suppressWarnings(as.integer(cfg$comparison_execution$workers))
    semantic_workers <- if (length(cpus) && length(comparisons) && is.finite(cpus) && is.finite(comparisons))
      max(1L, min(length(semantic_methods), cpus %/% max(1L, comparisons))) else 1L
    memory_budget <- suppressWarnings(as.numeric(cfg$comparison_execution$memory_per_worker_bytes))
    if (length(memory_budget) && is.finite(memory_budget)) {
      # Reserve the controller plus several dense GO-matrix working buffers.
      task_bytes <- 512 * 1024^2 + 32 * length(unique(semantic_annotation$GO))^2
      memory_workers <- max(1L, floor((memory_budget - 512 * 1024^2) / task_bytes))
      semantic_workers <- min(semantic_workers, memory_workers)
    }
    if (.Platform$OS.type == "windows") semantic_workers <- 1L
    message("GO semantic methods: up to ", semantic_workers, " at once within the shared CPU budget.")
    if (semantic_workers > 1L) {
      # Fresh R processes avoid inherited locks in compiled GO similarity routines.
      cluster <- parallel::makePSOCKcluster(semantic_workers, outfile = "")
      method_results <- tryCatch({
        parallel::clusterCall(cluster, comparison_inner_threads)
        parallel::clusterEvalQ(cluster, {
          loadNamespace("Rcpp")
          suppressPackageStartupMessages(library(GOSemSim))
        })
        parallel::clusterExport(cluster, c("semantic_terms", "semantic_errors", "semantic_branch_data",
          "semantic_branch_errors", "semantic_model_keys", "semantic_annotation", "ontology_by_go",
          "selected", "semantic_gene_limit", "cfg", "comparison_cached_value",
          "semantic_branch_terms", "align_semantic_matrix", "semantic_group_similarity", "semantic_bma_scores"), envir = environment())
        parallel::parLapply(cluster, semantic_methods, run_semantic_method)
      }, finally = parallel::stopCluster(cluster))
    } else method_results <- lapply(semantic_methods, run_semantic_method)
    if (any(vapply(method_results, function(value) inherits(value, "try-error") || !is.list(value), logical(1))))
      stop("A GO semantic worker failed; comparison results were not finalized.")
    missing_evidence_reported <- FALSE
    for (i in seq_along(semantic_methods)) {
      semantic_matrices[[semantic_methods[[i]]]] <- method_results[[i]]$matrix
      semantic_errors[[semantic_methods[[i]]]] <- method_results[[i]]$errors
      gene_similarity_rows <- c(gene_similarity_rows, method_results[[i]]$genes)
      cluster_similarity_rows <- c(cluster_similarity_rows, method_results[[i]]$clusters)
      missing_evidence_reported <- missing_evidence_reported || method_results[[i]]$missing_evidence
    }
    if (missing_evidence_reported) warning("Evidence codes not found, 'drop' parameter will be ignored...", call. = FALSE)
    method_status <- list()
    for (semantic_method in semantic_methods) {
      semantic_matrix <- semantic_matrices[[semantic_method]]
      complete <- length(semantic_terms) && any(is.finite(semantic_matrix))
      method_status[[semantic_method]] <- list(status = if (!complete) "failed" else if (length(semantic_errors[[semantic_method]])) "partial" else "complete", error = paste(semantic_errors[[semantic_method]], collapse = "; "))
      if (length(semantic_terms)) write_tsv(data.frame(term_id = rownames(semantic_matrix), semantic_matrix, check.names = FALSE), file.path(out_dir, paste0("go_gosemsim_matrix_", semantic_method, ".tsv")))
    }
    semantic_provenance$methods <- method_status
    if (missing_evidence_reported) {
      semantic_provenance$evidence_code_filter <- "Unavailable because the GO mapping supplied to GOSemSim has no evidence codes."
    }
    semantic_matrix <- semantic_matrices[["Lin"]]
    if (length(semantic_terms) && any(is.finite(semantic_matrix))) {
      write_tsv(data.frame(term_id = rownames(semantic_matrix), semantic_matrix, check.names = FALSE), file.path(out_dir, "go_gosemsim_matrix.tsv"))
      if (length(gene_similarity_rows)) write_tsv(do.call(rbind, gene_similarity_rows), file.path(out_dir, "go_gene_semantic_similarity.tsv"))
      if (length(cluster_similarity_rows)) write_tsv(do.call(rbind, cluster_similarity_rows), file.path(out_dir, "go_gene_cluster_similarity.tsv"))
      semantic_provenance$status <- if (all(vapply(method_status, function(item) identical(item$status, "complete"), logical(1)))) "complete" else "partial"
      semantic_provenance$ontology <- paste(sort(unique(semantic_annotation$ONTOLOGY)), collapse = ",")
      semantic_provenance$terms <- length(semantic_terms)
      semantic_provenance$message <- paste(unlist(lapply(names(semantic_errors), function(method) if (length(semantic_errors[[method]])) paste0(method, ": ", paste(semantic_errors[[method]], collapse = "; ")) else character())), collapse = " | ")
      simplify_cutoff <- if (!is.null(cfg$go_simplify_cutoff) && is.finite(as.numeric(cfg$go_simplify_cutoff))) as.numeric(cfg$go_simplify_cutoff) else 0.7
      simplify_cutoff <- min(1, max(0, simplify_cutoff))
      ranked_terms <- as.character(output$ID[order(output$p.adjust, output$pvalue, na.last = TRUE)])
      ranked_terms <- ranked_terms[ranked_terms %in% semantic_terms]
      representatives <- character()
      representative_for <- setNames(rep(NA_character_, length(ranked_terms)), ranked_terms)
      for (term in ranked_terms) {
        redundant_with <- representatives[is.finite(semantic_matrix[term, representatives]) & semantic_matrix[term, representatives] >= simplify_cutoff]
        if (length(redundant_with)) representative_for[[term]] <- redundant_with[[1]] else { representatives <- c(representatives, term); representative_for[[term]] <- term }
      }
      simplified <- output[match(representatives, as.character(output$ID)), , drop = FALSE]
      simplified$semantic_method <- "Lin"
      simplified$similarity_cutoff <- simplify_cutoff
      write_tsv(simplified, file.path(out_dir, "go_simplified_enrichment.tsv"))
      redundancy <- data.frame(term_id = names(representative_for), representative_term_id = unname(representative_for),
                               retained = names(representative_for) == unname(representative_for), semantic_method = "Lin",
                               similarity_cutoff = simplify_cutoff, stringsAsFactors = FALSE)
      write_tsv(redundancy, file.path(out_dir, "go_redundancy_map.tsv"))
    } else {
      semantic_provenance$status <- "insufficient_annotation"
      semantic_provenance$message <- paste(c("No finite Lin semantic similarities could be calculated from the supplied GO annotations.", unlist(semantic_errors)), collapse = " ")
    }
  }
}
message("Functional task: ", cfg$contrast, " | GO similarity complete; writing result exports")
write_json_file(semantic_provenance, file.path(out_dir, "go_semantic_provenance.json"))

if ("direction" %in% names(output) && "overlap_count" %in% names(output)) {
  output$GeneSetSize <- output$term_size_in_universe
  output$SignificantGenes <- output$overlap_count
  output$UpregulatedGenes <- ifelse(output$direction == "higher", output$overlap_count, 0L)
  output$DownregulatedGenes <- ifelse(output$direction == "lower", output$overlap_count, 0L)
  output$RichFactor <- output$overlap_count / output$term_size_in_universe
  output$RichFactorDefinition <- "Directional selected genes / direct annotated term genes in the tested universe"
}
if (!is.null(cfg$mesh_orthology_provenance) && nrow(output)) output$EvidenceBasis <- "Inferred: sequence-validated donor literature associations"
write_tsv(output, file.path(out_dir, "enrichment_results.tsv"))
if (comparison_parent) run_ranked_comparison(cfg)
if (!is.null(comparison_job)) {
  finished <- parallel::mccollect(comparison_job)
  comparison_job <- NULL
  if (!length(finished) || !all(vapply(finished, isTRUE, logical(1)))) stop("One or more Functional comparisons failed; no combined result was published.")
}
# Combine only finalized schemas; child exports already include ontology and counts.
comparison_index <- file.path(out_dir, "comparison_manifest.tsv")
if (comparison_parent && file.exists(comparison_index)) {
  comparisons <- read_table_auto(comparison_index, colClasses = "character")
  compared <- lapply(seq_len(nrow(comparisons)), function(i) {
    part <- if (comparisons$directory[[i]] == ".") output else read_table_auto(file.path(out_dir, comparisons$directory[[i]], "enrichment_results.tsv"))
    if ("direction" %in% names(part)) part <- part[part$direction == "pooled", , drop = FALSE]
    part$Cluster <- rep(comparisons$contrast[[i]], nrow(part))
    part
  })
  compared <- Filter(function(part) nrow(part) > 0L, compared)
  if (length(compared)) multi_contrast <- do.call(rbind, compared)
}
write_tsv(multi_contrast, file.path(out_dir, "multi_contrast_enrichment.tsv"))

write_tsv(direct_mapping, file.path(out_dir, "annotation_mapping_direct.tsv"))
write_tsv(mapping, file.path(out_dir, "annotation_mapping_used.tsv"))
write_tsv(data.frame(gene_id = universe), file.path(out_dir, "gene_universe_used.tsv"))
write_tsv(data.frame(gene_id = selected), file.path(out_dir, "selected_genes_used.tsv"))
full_higher <- unique(result_df$gene_id[base_selected_flag & result_df[[lfc_col]] > 0 & result_df[[lfc_col]] >= lfc_cutoff])
full_lower <- unique(result_df$gene_id[base_selected_flag & result_df[[lfc_col]] < 0 & result_df[[lfc_col]] <= -lfc_cutoff])
write_tsv(data.frame(gene_id = unique(result_df$gene_id)), file.path(out_dir, "de_tested_genes.tsv"))
write_tsv(data.frame(gene_id = full_higher), file.path(out_dir, "de_higher_genes.tsv"))
write_tsv(data.frame(gene_id = union(full_higher, full_lower)), file.path(out_dir, "de_pooled_genes.tsv"))
write_tsv(data.frame(gene_id = full_lower), file.path(out_dir, "de_lower_genes.tsv"))
write_tsv(data.frame(gene_id = union(full_higher, full_lower)), file.path(out_dir, "de_selected_genes.tsv"))
write_tsv(data.frame(gene_id = setdiff(unique(result_df$gene_id), universe), status = rep("unmapped_or_outside_selected_universe", length(setdiff(unique(result_df$gene_id), universe)))),
          file.path(out_dir, "ora_unmapped_genes.tsv"))
write_tsv(data.frame(database = c("User annotation mapping", "GO.db", "clusterProfiler", "GOSemSim", "gson"),
                     source = c(as.character(cfg$mapping_file), "Bioconductor installed snapshot", "Bioconductor installed package", "Bioconductor installed package", "CRAN installed package"),
                     version = c(NA_character_, if (requireNamespace("GO.db", quietly = TRUE)) as.character(utils::packageVersion("GO.db")) else NA_character_,
                                 as.character(utils::packageVersion("clusterProfiler")), if (requireNamespace("GOSemSim", quietly = TRUE)) as.character(utils::packageVersion("GOSemSim")) else NA_character_,
                                 if (requireNamespace("gson", quietly = TRUE)) as.character(utils::packageVersion("gson")) else NA_character_),
                     access_mode = c("user-supplied", "local", "local", "local", "local"), stringsAsFactors = FALSE),
          file.path(out_dir, "database_provenance.tsv"))
cluster_namespace <- asNamespace("clusterProfiler")
has_cluster_function <- function(name) is.function(tryCatch(getExportedValue("clusterProfiler", name), error = function(e) NULL))
has_enrichit <- requireNamespace("enrichit", quietly = TRUE)
has_gson <- requireNamespace("gson", quietly = TRUE)
has_multiple_contrasts <- nrow(multi_contrast) > 0L
has_kegg_wrapper_results <- nrow(kegg_wrapper_results) > 0L
capabilities <- data.frame(
  feature = c("Custom TERM2GENE ORA", "fgsea ranked enrichment", "clusterProfiler custom GSEA", "Custom bacterial GO semantic similarity",
              "GO ancestor propagation", "GO redundancy reduction", "KEGG ORA/GSEA wrappers", "Multi-contrast compareCluster",
              "Frozen GSON knowledge-base snapshots", "Network/topology-aware enrichment", "MeSH enrichment", "Weighted enrichment", "Bayesian enrichment",
              "Multi-omics aggregation", "External AI interpretation"),
  status = c("available", "available", "available", if (requireNamespace("GOSemSim", quietly = TRUE)) "available" else "unavailable",
             go_propagation_status, "available",
             if (has_kegg_wrapper_results) "available" else if (all(vapply(c("enrichKEGG", "gseKEGG", "enrichMKEGG", "gseMKEGG"), has_cluster_function, logical(1)))) "conditional" else "unavailable",
             if (has_multiple_contrasts) "available" else if (has_cluster_function("compareCluster")) "conditional" else "unavailable", if (has_gson && !is.null(snapshot_gson)) "available" else "unavailable",
             if (method == "nsea") "completed" else if (has_enrichit && utils::packageVersion("enrichit") >= "0.2.7") "conditional" else "missing_dependency", if (!is.null(mesh_unavailable)) "unavailable" else if (tolower(requested_source) == "mesh") "completed" else "conditional", if (has_enrichit) "conditional" else "unavailable",
             if (has_enrichit && exists("bayes_enrich", envir = asNamespace("enrichit"), mode = "function", inherits = FALSE)) "conditional" else "unavailable",
             if (has_enrichit) "conditional" else "unavailable", "disabled"),
  reason = c("Uses the supplied bacterial mapping and tested-gene universe.", "Uses the complete signed ranking.", "Uses clusterProfiler::GSEA with custom TERM2GENE.",
             "Uses GOSemSim custom GENE/GO/ONTOLOGY data.", go_propagation_reason,
             "Uses GOSemSim similarity with a recorded cutoff and representative map.",
             if (has_kegg_wrapper_results) "Ran clusterProfiler KEGG wrappers with explicit validated KEGG IDs; original RNA-seq IDs were retained separately." else if (kegg_ids_validated) "Validated KEGG IDs were present, but no wrapper result was available (for example because the online KEGG annotation request failed)." else "Requires an explicit validated_kegg_gene_id/accepted_kegg_gene_id column and valid KEGG organism; raw locus tags are rejected.",
             if (has_multiple_contrasts) "Ran compareCluster on explicit contrast labels." else "Requires an explicit contrast column with at least two contrasts; a single result never invents groups.",
             if (has_gson && !is.null(snapshot_gson)) "Frozen direct and effective mapping snapshots were written and round-trip validated." else "The lowercase gson package or a valid snapshot is unavailable.", "Select NSEA with enrichit >= 0.2.7 and a supplied full-background bacterial network in the tested-gene namespace; whole-pipeline permutation is required.",
             if (!is.null(mesh_unavailable)) mesh_unavailable else "Use a species-appropriate MeSH mapping with documented source and release.",
             "enrichit is not installed; weights are never invented.", "enrichit::bayes_enrich is not installed; ordinary FDR results remain authoritative.",
             "enrichit is not installed and no additional omics layers were supplied.", "Private by default; no provider/credential/data-release workflow is configured."),
  stringsAsFactors = FALSE
)
write_tsv(capabilities, file.path(out_dir, "knowledge_mining_capabilities.tsv"))

significant_terms <- if ("p.adjust" %in% colnames(output)) sum(!is.na(output$p.adjust) & output$p.adjust <= as.numeric(cfg$term_padj_cutoff)) else 0L
summary_obj <- list(
  module = "enrichment",
  method = method,
  annotation_source = cfg$annotation_source,
  unavailable_reason = mesh_unavailable,
  go_ontology = if (method %in% c("topgo", "go-topology")) as.character(cfg$go_ontology) else NULL,
  universe_genes = length(universe),
  selected_genes = length(selected),
  mapped_terms = length(unique(mapping$term_id)),
  reported_terms = nrow(output),
  significant_terms = significant_terms,
  direction = direction,
  padj_cutoff = padj_cutoff,
  lfc_cutoff = lfc_cutoff,
  gene_set_size = list(minimum = min_size, maximum = max_size),
  advanced_package_options = if (is.null(cfg$advanced_package_options)) list() else cfg$advanced_package_options
)
write_json_file(summary_obj, file.path(out_dir, "enrichment_summary.json"))
writeLines(session_lines(), file.path(out_dir, "R_session_info.txt"))
message("Enrichment complete. Reported terms: ", nrow(output), "; significant: ", significant_terms)
message("Functional task: ", cfg$contrast, " | Completed ", method, " enrichment")
}, error = function(error) {
  if (exists("comparison_job") && !is.null(comparison_job)) try(tools::pskill(comparison_job$pid, 15L), silent = TRUE)
}, warning = function(warning) {
  cat("Functional GO warning: ", encodeString(conditionMessage(warning), quote = '"'),
      "\n", sep = "", file = stdout())
  flush(stdout())
})
