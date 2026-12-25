suppressPackageStartupMessages({
  library(jsonlite)
})

read_config <- function() {
  args <- commandArgs(trailingOnly = TRUE)
  if (length(args) < 1L) stop("A JSON configuration file is required.")
  path <- args[[1]]
  if (!file.exists(path) && file.exists(paste0(path, ".gz"))) path <- paste0(path, ".gz")
  if (grepl("\\.gz$", path)) {
    stream <- gzfile(path, "rt")
    on.exit(close(stream), add = TRUE)
    fromJSON(paste(readLines(stream, warn = FALSE), collapse = "\n"), simplifyVector = TRUE)
  } else fromJSON(path, simplifyVector = TRUE)
}

read_table_auto <- function(path, check.names = FALSE, identifier_column = NULL, colClasses = NA, identifier_fallback = NULL) {
  if (!file.exists(path)) stop("Input file not found: ", path)
  ext <- tolower(tools::file_ext(path))
  sep <- if (ext == "csv") "," else "\t"
  col_types <- colClasses
  selected <- character()
  if (!is.null(identifier_column)) {
    headers <- names(read.delim(path, sep = sep, nrows = 0, quote = "\"", comment.char = "",
                               check.names = check.names, stringsAsFactors = FALSE))
    requested <- as.character(identifier_column)
    fallback <- if (is.null(identifier_fallback)) rep(1L, length(requested)) else identifier_fallback
    selected <- unique(vapply(seq_along(requested), function(i) {
      if (requested[i] %in% headers) requested[i] else headers[fallback[i]]
    }, character(1)))
    selected <- selected[!is.na(selected)]
    if (!identical(colClasses, "character")) {
      col_types <- setNames(rep("character", length(selected)), selected)
    }
  }
  out <- read.delim(path, sep = sep, header = TRUE, quote = "\"", comment.char = "", check.names = check.names,
                    stringsAsFactors = FALSE, colClasses = col_types)
  if (length(selected)) {
    # Keep R's original missing-value handling for numeric and other data columns.
    identifier_types <- ifelse(names(out) %in% selected, "character", "NULL")
    identifiers <- read.delim(path, sep = sep, header = TRUE, quote = "\"", comment.char = "",
                              check.names = check.names, stringsAsFactors = FALSE,
                              colClasses = identifier_types, na.strings = NULL)
    out[selected] <- identifiers[selected]
  }
  if (ncol(out) < 1L) stop("No columns were found in: ", path)
  out
}

write_tsv <- function(x, path) {
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  write.table(x, path, sep = "\t", row.names = FALSE, quote = FALSE, na = "")
}

write_json_file <- function(x, path) {
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  jsonlite::write_json(x, path, auto_unbox = TRUE, pretty = TRUE, null = "null", na = "null")
}

as_flag <- function(x, default = FALSE) {
  if (is.null(x) || length(x) == 0L || is.na(x)) return(default)
  isTRUE(x) || identical(tolower(as.character(x)), "true") || identical(as.character(x), "1")
}

safe_numeric <- function(x, name) {
  out <- suppressWarnings(as.numeric(x))
  if (any(is.na(out) & !is.na(x))) stop("Column '", name, "' contains non-numeric values.")
  out
}

standardize_gene_column <- function(df, requested = NULL) {
  gene_col <- requested
  if (is.null(gene_col) || !nzchar(gene_col) || !gene_col %in% colnames(df)) gene_col <- colnames(df)[1]
  colnames(df)[match(gene_col, colnames(df))] <- "gene_id"
  if (sum(colnames(df) == "gene_id") != 1L) stop("Gene identifier column is ambiguous; remove duplicate or conflicting gene_id columns.")
  df$gene_id <- as.character(df$gene_id)
  if (anyNA(df$gene_id) || any(!nzchar(df$gene_id)) || anyDuplicated(df$gene_id)) stop("Gene identifiers must be non-empty and unique.")
  df
}

standardize_sample_column <- function(df, requested = NULL) {
  sample_col <- requested
  if (is.null(sample_col) || !nzchar(sample_col) || !sample_col %in% colnames(df)) sample_col <- colnames(df)[1]
  colnames(df)[match(sample_col, colnames(df))] <- "sample_id"
  if (anyDuplicated(colnames(df))) stop("Sample-metadata column names must be unique; remove duplicate or conflicting identifier columns.")
  df$sample_id <- as.character(df$sample_id)
  if (anyNA(df$sample_id) || any(!nzchar(df$sample_id)) || anyDuplicated(df$sample_id)) stop("Sample identifiers must be non-empty and unique.")
  df
}

check_packages <- function(packages) {
  missing <- packages[!vapply(packages, requireNamespace, logical(1), quietly = TRUE)]
  if (length(missing)) stop("Missing R packages: ", paste(missing, collapse = ", "), ". Run the downstream environment installer.")
}

session_lines <- function() capture.output(sessionInfo())

advanced_package_options <- function(config, key) {
  collection <- config$advanced_package_options
  if (is.null(collection) || is.null(collection[[key]])) return(list())
  encoded <- trimws(as.character(collection[[key]])[1])
  if (!nzchar(encoded) || identical(encoded, "{}")) return(list())
  parsed <- tryCatch(
    jsonlite::fromJSON(encoded, simplifyVector = TRUE),
    error = function(error) stop("Invalid advanced package options for '", key, "': ", conditionMessage(error))
  )
  if (!is.list(parsed) || is.null(names(parsed)) || any(!nzchar(names(parsed)))) {
    stop("Advanced package options for '", key, "' must be a JSON object with named arguments.")
  }
  parsed
}

summarize_call_value <- function(value) {
  if (is.null(value)) return("NULL")
  if (inherits(value, "formula")) return(paste(deparse(value), collapse = " "))
  if (is.function(value)) return("<function>")
  if (is.atomic(value) && length(value) <= 12L) {
    if (is.numeric(value) && any(!is.finite(value))) return(paste(deparse(value), collapse = " "))
    encoded <- tryCatch(
      jsonlite::toJSON(value, auto_unbox = length(value) == 1L, null = "null", na = "null"),
      error = function(error) NULL
    )
    if (!is.null(encoded)) return(as.character(encoded))
  }
  dimensions <- dim(value)
  if (!is.null(dimensions)) {
    return(paste0("<", paste(class(value), collapse = "/"), " ", paste(dimensions, collapse = "x"), ">"))
  }
  paste0("<", paste(class(value), collapse = "/"), " length=", length(value), ">")
}

call_with_advanced_options <- function(fun, base_args, config, key, display_name = key,
                                       protected = character()) {
  if (!is.function(fun)) stop("Internal error: '", display_name, "' is not callable.")
  if (!is.list(base_args) || is.null(names(base_args)) || any(!nzchar(names(base_args)))) {
    stop("Internal error: base arguments for '", display_name, "' must be a named list.")
  }
  overrides <- advanced_package_options(config, key)
  conflicts <- intersect(names(overrides), protected)
  if (length(conflicts)) {
    stop("Advanced options for ", display_name, " cannot replace pipeline-protected arguments: ",
         paste(conflicts, collapse = ", "), ".")
  }
  formal_names <- names(formals(fun))
  if (!is.null(formal_names) && !"..." %in% formal_names) {
    unknown <- setdiff(names(overrides), formal_names)
    if (length(unknown)) {
      stop("Unknown advanced option(s) for ", display_name, ": ", paste(unknown, collapse = ", "),
           ". These names are not supported by the installed package version.")
    }
  }
  effective <- base_args
  for (name in names(overrides)) effective[name] <- list(overrides[[name]])
  rendered <- vapply(names(effective), function(name) {
    paste0(name, " = ", summarize_call_value(effective[[name]]))
  }, character(1))
  message("THIRD-PARTY FUNCTION CALL | ", display_name, "(", paste(rendered, collapse = ", "), ")")
  if (length(overrides)) {
    message("ADVANCED OVERRIDES | ", display_name, " | ",
            jsonlite::toJSON(overrides, auto_unbox = TRUE, null = "null", na = "null"))
  } else {
    message("ADVANCED OVERRIDES | ", display_name, " | {} (package/pipeline defaults)")
  }
  do.call(fun, effective)
}

# Separate workers never share result writers; collect in the original comparison order.
comparison_worker_count <- function(cfg, tasks) {
  workers <- suppressWarnings(as.integer(cfg$comparison_execution$workers))
  if (!length(workers) || !is.finite(workers) || workers < 1L) workers <- 1L
  if (.Platform$OS.type == "windows") workers <- 1L
  max(1L, min(as.integer(tasks), workers))
}

comparison_inner_threads <- function() {
  Sys.setenv(OMP_NUM_THREADS = "1", OPENBLAS_NUM_THREADS = "1", MKL_NUM_THREADS = "1", VECLIB_MAXIMUM_THREADS = "1")
  if (requireNamespace("BiocParallel", quietly = TRUE)) BiocParallel::register(BiocParallel::SerialParam())
}

comparison_apply <- function(keys, fun, cfg) {
  workers <- comparison_worker_count(cfg, length(keys))
  message("DE comparisons: ", length(keys), "; running up to ", workers, " at once after one shared model fit.")
  # Load the inner backend once before forking, instead of in every child.
  if (workers > 1L) comparison_inner_threads()
  run <- function(i) {
    comparison_inner_threads()
    set.seed(42L + i)
    fun(keys[[i]])
  }
  parts <- if (workers == 1L) lapply(seq_along(keys), run) else
    parallel::mclapply(seq_along(keys), run, mc.cores = workers, mc.preschedule = FALSE,
                      mc.set.seed = FALSE, mc.cleanup = TRUE)
  failed <- which(vapply(parts, function(part) inherits(part, "try-error") || is.null(part), logical(1)))
  if (length(failed)) stop("DE comparison failed: ", paste(keys[failed], collapse = ", "))
  setNames(parts, keys)
}

# Keep the native GOSemSim functions and rounding; accelerate their BMA maxima.
semantic_bma_scores <- function(scores, combine) {
  native <- function() get("combineScores", asNamespace("GOSemSim"))(scores, combine)
  if (!identical(combine, "BMA") || !is.matrix(scores) || !is.numeric(scores) ||
      any(dim(scores) <= 1L)) return(native())
  if (anyNA(scores)) return(native())
  round(sum(matrixStats::rowMaxs(scores), matrixStats::colMaxs(scores)) / sum(dim(scores)), digits = 3)
}

semantic_group_similarity <- function(fun, ...) {
  if (requireNamespace("matrixStats", quietly = TRUE) &&
      identical(as.character(utils::packageVersion("GOSemSim")), "2.32.0")) {
    # A private function environment leaves the package namespace unchanged.
    environment(fun) <- list2env(list(combineScores = semantic_bma_scores), parent = environment(fun))
  }
  fun(...)
}

# Only the comparison parent's private, temporary cache is shared between workers.
comparison_cached_value <- function(cfg, inputs, calculate) {
  root <- cfg$comparison_cache_dir
  if (is.null(root) || !dir.exists(root) || !requireNamespace("digest", quietly = TRUE)) return(calculate())
  key <- digest::digest(list(schema = 1L, R = as.character(getRversion()), inputs = inputs), algo = "sha256")
  path <- file.path(root, paste0(key, ".rds"))
  receipt <- paste0(path, ".sha256")
  lock <- paste0(path, ".lock")
  read_cached <- function() {
    tryCatch({
      if (!file.exists(path) || !file.exists(receipt)) return(NULL)
      if (!identical(digest::digest(file = path, algo = "sha256"), readLines(receipt, warn = FALSE))) return(NULL)
      item <- readRDS(path)
      if (!identical(item$key, key)) return(NULL)
      item
    }, error = function(e) NULL)
  }
  deliver <- function(item) {
    for (text in unique(item$warnings)) warning(text, call. = FALSE)
    item$value
  }
  started <- Sys.time()
  repeat {
    cached <- read_cached()
    if (!is.null(cached)) return(deliver(cached))
    if (dir.create(lock, showWarnings = FALSE)) break
    if (!dir.exists(lock)) return(calculate())
    owner <- file.path(lock, "owner")
    if (file.exists(owner)) {
      # A releasing worker may remove its owner file after the existence check.
      # Missing/incomplete owner records mean retry, never a scientific failure.
      pid <- tryCatch(suppressWarnings(as.integer(readLines(owner, warn = FALSE))),
                      error = function(e) integer())
      if (length(pid) == 1L && is.finite(pid) && pid > 0L &&
          !isTRUE(tryCatch(tools::pskill(pid, 0L), error = function(e) FALSE))) return(calculate())
    } else if (as.numeric(difftime(Sys.time(), started, units = "secs")) > 5) return(calculate())
    if (as.numeric(difftime(Sys.time(), started, units = "secs")) > 1800) return(calculate())
    Sys.sleep(0.1)
  }
  on.exit(unlink(lock, recursive = TRUE), add = TRUE)
  writeLines(as.character(Sys.getpid()), file.path(lock, "owner"))
  warnings <- character()
  value <- withCallingHandlers(calculate(), warning = function(w) {
    text <- conditionMessage(w)
    if (!text %in% warnings) warnings <<- c(warnings, text)
    tryInvokeRestart("muffleWarning")
  })
  item <- list(key = key, value = value, warnings = warnings)
  tryCatch({
    temporary <- tempfile("value-", tmpdir = root)
    on.exit(unlink(c(temporary, paste0(temporary, ".sha256"))), add = TRUE)
    saveRDS(item, temporary, compress = FALSE)
    writeLines(digest::digest(file = temporary, algo = "sha256"), paste0(temporary, ".sha256"))
    if (!file.rename(temporary, path) || !file.rename(paste0(temporary, ".sha256"), receipt)) stop("Cache commit failed")
  }, error = function(e) message("Comparison cache unavailable: ", conditionMessage(e)))
  deliver(item)
}
