#!/usr/bin/env Rscript
# Reproducible teaching inputs, not biological observations or a power benchmark.
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 1L) stop("Usage: Rscript de_example_inputs.R NEW_INPUT_FOLDER")
if (file.exists(args[[1]])) stop("Folder already exists")
if (!dir.create(args[[1]], recursive = TRUE)) stop("Cannot create NEW input folder")
set.seed(20261012)
samples <- c(paste0("control_", 1:3), paste0("treatment_", 1:3))
means <- runif(600, 30, 300)
mu <- matrix(rep(means, 6), ncol = 6)
mu[1:60, 4:6] <- mu[1:60, 4:6]*4
mu[61:120, 4:6] <- mu[61:120, 4:6]/4
counts <- matrix(rnbinom(length(mu), mu = as.vector(mu), size = 15), ncol = 6)
counts[581:600, ] <- 0
colnames(counts) <- samples
write.table(data.frame(gene_id = sprintf("gene_%03d", 1:600), counts, check.names = FALSE), file.path(args[[1]], "counts.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
write.table(data.frame(sample_id = samples, condition = rep(c("Control", "Treatment"), each = 3), replicate = rep(1:3, 2)), file.path(args[[1]], "metadata.tsv"), sep = "\t", quote = FALSE, row.names = FALSE)
capture.output(sessionInfo(), file = file.path(args[[1]], "input_R_session_info.txt"))
message("Created600 synthetic genes and6 biological-labelled teaching samples")
