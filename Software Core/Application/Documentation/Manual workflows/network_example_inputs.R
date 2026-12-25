#!/usr/bin/env Rscript
# Fictional teaching expression:240 genes,24 samples; not experimental observations.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 1L || file.exists(args[[1]])) stop("Usage: Rscript network_example_inputs.R NEW_FOLDER")
set.seed(20261012)
samples <- sprintf("sample_%02d", seq_len(24L))
genes <- sprintf("network_gene_%03d", seq_len(240L))
patterns <- matrix(rnorm(3L * length(samples)), nrow = 3L)
logged <- matrix(0, nrow = length(genes), ncol = length(samples))
for (index in seq_along(genes)) {
  logged[index, ] <- 7 + patterns[(index - 1L) %% 3L + 1L, ] + rnorm(length(samples), sd = .25)
}
expression <- 2^logged - 1
colnames(expression) <- samples
metadata <- data.frame(sample_id = samples, condition = rep(c("Control", "Treatment"), each = 12L))
if (!dir.create(args[[1]], recursive = TRUE)) stop("Cannot create NEW folder")
write.table(data.frame(gene_id = genes, expression, check.names = FALSE),
  file.path(args[[1]], "normalized_expression.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
write.table(metadata, file.path(args[[1]], "sample_metadata.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
message("Fictional network teaching inputs created; genes240/samples24; no inference")
