#!/usr/bin/env Rscript
# Optional maintenance only; use this runtime's overlay, never Conda's R library.
args <- commandArgs(trailingOnly = TRUE)
mode <- if (length(args)) args[[1]] else "check"
series <- paste(R.version$major, strsplit(R.version$minor, ".", fixed = TRUE)[[1]][1], sep = ".")
overlay <- Sys.getenv("BRA_GO_RENDERER_LIBRARY", file.path(dirname(dirname(R.home())), "bra-go-renderer-library", series))
base_libs <- .libPaths()[normalizePath(.libPaths(), mustWork = FALSE) != normalizePath(overlay, mustWork = FALSE)]
renderer <- c("simplifyEnrichment", "ComplexHeatmap", "circlize")
protected <- c("DESeq2", "edgeR", "limma", "clusterProfiler", "GOSemSim", "fgsea")
core_snapshot <- function() {
  versions <- vapply(protected, function(p) {
    path <- find.package(p, lib.loc = base_libs, quiet = TRUE)
    if (!length(path)) return("MISSING")
    paste(as.character(packageVersion(p, lib.loc = base_libs)), normalizePath(path))
  }, character(1))
  c(R = as.character(getRversion()), versions)
}
if (dir.exists(overlay)) .libPaths(c(overlay, base_libs))
usable <- function(p) isTRUE(tryCatch(requireNamespace(p, quietly = TRUE), error = function(e) FALSE))
report <- function() {
  cat("Optional renderer runtime:", normalizePath(file.path(R.home("bin"), "Rscript")), R.version.string, "\n")
  cat("Optional renderer libraries:", paste(.libPaths(), collapse = "; "), "\n")
  for (p in renderer) cat("OPTIONAL GO binary-cut", p,
    if (usable(p)) paste(as.character(packageVersion(p)), find.package(p)) else "UNAVAILABLE; optional companion skipped; use Environment > Install or update", "\n")
}
release <- function() {
  bioc <- if (usable("BiocManager")) as.character(BiocManager::version()) else if (usable("BiocVersion")) {
    paste(head(strsplit(as.character(packageVersion("BiocVersion")), ".", fixed = TRUE)[[1]], 2), collapse = ".")
  } else NA_character_
  de <- if (length(find.package("DESeq2", quiet = TRUE))) as.character(packageVersion("DESeq2")) else ""
  inferred <- if (grepl("^1\\.46\\.", de)) "3.20" else if (grepl("^1\\.44\\.", de)) "3.19" else NA_character_
  if (is.na(bioc)) bioc <- inferred
  if (series != "4.4" || !bioc %in% c("3.19", "3.20") || (!is.na(inferred) && bioc != inferred)) {
    stop(paste("No verified renderer release for R", series, "/ Bioconductor", bioc, "/ DESeq2", de, "— no migration attempted."))
  }
  bioc
}
install_renderer <- function() {
  before <- core_snapshot()
  if (any(dir.exists(file.path(overlay, protected)))) stop("Protected core package found in renderer overlay; refusing to shadow base packages.")
  if (all(vapply(renderer, usable, logical(1)))) { report(); cat("Optional renderer already usable; no installation.\n"); return(invisible(NULL)) }
  target <- release()
  dir.create(overlay, recursive = TRUE, showWarnings = FALSE)
  .libPaths(c(overlay, base_libs))
  cat("Protected overlay fallback: Bioconductor", target, "; R/core packages will not be updated.\n")
  options(repos = c(CRAN = "https://cloud.r-project.org"), timeout = max(300, getOption("timeout")))
  if (!usable("BiocManager")) install.packages("BiocManager", lib = overlay, dependencies = FALSE)
  if (!usable("BiocManager")) stop("BiocManager download/install failed; base R environment unchanged. Retry from Environment.")
  if (as.character(BiocManager::version()) != target) stop("Installed Bioconductor release does not match the protected package set; no forced compatibility override.")
  repositories <- BiocManager::repositories(version = target)
  db <- available.packages(repos = repositories)
  missing <- renderer[!vapply(renderer, usable, logical(1))]
  if (!all(missing %in% rownames(db))) stop(paste("Renderer packages unavailable in compatible repositories:", paste(setdiff(missing, rownames(db)), collapse = ", ")))
  needed <- unique(c(missing, unlist(tools::package_dependencies(missing, db = db, which = c("Depends", "Imports", "LinkingTo"), recursive = TRUE))))
  needed <- setdiff(needed, "R")
  todo <- needed[!vapply(needed, usable, logical(1))]
  # Resolve versioned dependencies explicitly, so automatic installation cannot shadow a core package.
  declarations <- unlist(strsplit(paste(db[intersect(needed, rownames(db)), c("Depends", "Imports", "LinkingTo")], collapse = ","), ","))
  for (declaration in declarations) {
    match <- regmatches(trimws(declaration), regexec("^([[:alnum:].]+) *\\((>=|<=|==|>|<) *([^ )]+)\\)", trimws(declaration)))[[1]]
    if (length(match) != 4 || match[[2]] == "R" || !usable(match[[2]])) next
    comparison <- utils::compareVersion(as.character(packageVersion(match[[2]])), match[[4]])
    satisfied <- switch(match[[3]], ">=" = comparison >= 0, "<=" = comparison <= 0, "==" = comparison == 0, ">" = comparison > 0, "<" = comparison < 0)
    if (!satisfied) {
      if (match[[2]] %in% protected) stop(paste("Renderer needs incompatible protected dependency:", declaration, "— core package not replaced."))
      todo <- unique(c(todo, match[[2]]))
    }
  }
  if (length(intersect(todo, protected))) stop(paste("Missing protected core packages; repair core first:", paste(intersect(todo, protected), collapse = ", ")))
  if (length(todo)) BiocManager::install(todo, version = target, lib = overlay, dependencies = FALSE, ask = FALSE, update = FALSE, Ncpus = 2)
  if (!identical(before, core_snapshot()) || any(dir.exists(file.path(overlay, protected)))) stop("Core preservation audit failed; no further installation attempted.")
  report()
  remaining <- renderer[!vapply(renderer, usable, logical(1))]
  if (length(remaining)) stop(paste("Partial optional overlay; still unavailable:", paste(remaining, collapse = ", "), "— base analysis remains usable; safe retry from Environment."))
  cat("Bioconductor:", as.character(BiocManager::version()), "\nCore R/package versions and base paths unchanged.\n")
  sessionInfo()
}
tryCatch({
  if (mode == "core") { cat(paste(names(core_snapshot()), core_snapshot(), collapse = "\n"), "\n") }
  else if (mode == "release") cat(release())
  else if (mode == "install") install_renderer()
  else if (mode == "ready") quit(status = if (all(vapply(renderer, usable, logical(1)))) 0 else 1)
  else if (mode == "missing") cat(renderer[!vapply(renderer, usable, logical(1))], sep = " ")
  else if (mode == "build-packages") {
    if (!usable("xml2") && !file.exists(file.path(dirname(dirname(R.home())), "include/libxml2/libxml/tree.h"))) cat("libxml2-devel pkg-config")
  }
  else if (mode == "check") report()
  else stop("Expected check, core, release or install.")
}, error = function(e) {
  cat("OPTIONAL RENDERER UNAVAILABLE:", conditionMessage(e), "\n", file = stderr())
  quit(status = 2)
})
