condition_coefficient <- function(design, test_level, engine) {
  index <- match(paste0(".condition", test_level), colnames(design))
  if (!is.na(index)) return(index)
  candidates <- grep("^\\.condition", colnames(design))
  matched <- candidates[grepl(make.names(test_level), colnames(design)[candidates], fixed = TRUE)]
  if (length(matched) != 1L) stop("Could not identify the ", engine, " contrast coefficient for '",
                                  test_level, "'. Design columns: ", paste(colnames(design), collapse = ", "))
  matched
}

make_de_design <- function(metadata, batch_col, specification, reference, tests) {
  terms <- c(if (!is.null(batch_col)) ".batch", ".condition")
  if (is.null(specification)) {
    formula <- if (is.null(batch_col)) ~ .condition else ~ .batch + .condition
    matrix <- model.matrix(formula, metadata)
    return(list(metadata = metadata, formula = formula, matrix = matrix, contrasts = NULL))
  }
  allowed <- c("factors", "numeric", "interactions", "at", "against")
  if (!is.list(specification) || is.null(names(specification)) || anyDuplicated(names(specification)) ||
      any(!names(specification) %in% allowed)) stop("Invalid advanced design. Allowed fields: ", paste(allowed, collapse = ", "), ".")
  factors <- unlist(specification$factors, use.names = FALSE)
  numeric <- unlist(specification$numeric, use.names = FALSE)
  variables <- c(factors, numeric)
  if (length(variables) && (!is.character(variables) || any(!nzchar(variables)) ||
      anyDuplicated(variables) || any(!variables %in% names(metadata)))) {
    stop("Advanced design fields must be distinct existing metadata column names.")
  }
  if (length(variables) > 12L) stop("At most 12 additional metadata fields can be modeled.")
  if (!is.null(batch_col) && batch_col %in% variables) stop("A field selected for Batch cannot also be an advanced factor.")
  aliases <- c(condition = ".condition", setNames(paste0(".factor", seq_along(variables)), variables))
  if (anyDuplicated(names(aliases))) stop("Use 'condition' only for the selected biological condition, not an additional factor.")
  for (field in variables) {
    x <- as.character(metadata[[field]])
    if (any(is.na(x) | !nzchar(trimws(x)))) stop("Missing design values in ", field, ".")
    if (field %in% numeric) {
      x <- suppressWarnings(as.numeric(x))
      if (any(!is.finite(x))) stop("Numeric design field ", field, " contains a non-numeric value.")
    } else {
      x <- factor(x)
    }
    if (length(unique(x)) < 2L) stop("Design field ", field, " has fewer than two values.")
    metadata[[aliases[[field]]]] <- x
  }
  terms <- c(terms, unname(aliases[variables]))
  for (interaction in specification$interactions) {
    fields <- unlist(interaction, use.names = FALSE)
    if (length(fields) < 2L || !is.character(fields) || anyDuplicated(fields) ||
        any(!fields %in% names(aliases))) stop("Each interaction must name two or more distinct model fields.")
    terms <- c(terms, paste(unname(aliases[fields]), collapse = ":"))
  }
  formula <- reformulate(unique(terms))
  matrix <- model.matrix(formula, metadata)
  if (qr(matrix)$rank < ncol(matrix) || nrow(matrix) <= ncol(matrix)) {
    stop("Advanced design is confounded, rank deficient, or has no residual degrees of freedom.")
  }
  profile <- function(level, at) {
    if (!is.null(at) && (!is.list(at) || is.null(names(at)) || anyDuplicated(names(at)) ||
        any(!names(at) %in% variables))) stop("Contrast profiles must name fitted metadata fields.")
    observed <- metadata[metadata$.condition == level, , drop = FALSE]
    for (field in names(at)) {
      value <- at[[field]]
      if (length(value) != 1L || !is.atomic(value) || is.na(value)) stop("Missing or invalid contrast profile value for ", field, ".")
      name <- aliases[[field]]
      x <- metadata[[name]]
      if (is.factor(x)) {
        value <- as.character(value)
        if (!value %in% levels(x)) stop("Unrecognized level for ", field, ": ", value, ".")
        observed <- observed[observed[[name]] == value, , drop = FALSE]
      } else {
        value <- suppressWarnings(as.numeric(value))
        if (!is.finite(value) || value < min(x) || value > max(x)) stop("Contrast value outside the observed numeric range for ", field, ".")
      }
    }
    if (nrow(observed) < 3L) stop("Each categorical contrast profile needs three samples in condition ", level, ".")
    # Use the same nuisance profile for test and reference so additive terms cancel.
    row <- metadata[1L, , drop = FALSE]
    row$.condition[1L] <- level
    for (field in variables) {
      name <- aliases[[field]]
      x <- metadata[[name]]
      value <- at[[field]]
      if (field %in% numeric && !is.null(value)) {
        value <- as.numeric(value)
        support <- observed[[name]]
        if (value < min(support) || value > max(support)) stop("Contrast would extrapolate ", field, " in condition ", level, ".")
      }
      row[[name]][1L] <- if (!is.null(value)) value else if (is.factor(x)) levels(x)[1L] else mean(x)
    }
    as.numeric(model.matrix(formula, row, contrasts.arg = attr(matrix, "contrasts"))[1L, ])
  }
  effect <- function(test, at) profile(test, at) - profile(reference, at)
  interacting <- setdiff(unique(unlist(specification$interactions, use.names = FALSE)), "condition")
  if (any(!interacting %in% names(specification$at)) ||
      (!is.null(specification$against) && any(!interacting %in% names(specification$against)))) {
    stop("Provide explicit values in each contrast profile for every interacting metadata field.")
  }
  contrasts <- setNames(lapply(tests, function(test) {
    weights <- effect(test, specification$at)
    if (!is.null(specification$against)) weights <- weights - effect(test, specification$against)
    if (all(abs(weights) < 1e-10)) stop("Advanced contrast is zero. Check its two profiles.")
    setNames(weights, colnames(matrix))
  }), tests)
  list(metadata = metadata, formula = formula, matrix = matrix, contrasts = contrasts,
       aliases = aliases)
}
