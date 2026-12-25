#!/usr/bin/env bash
# Same R runtime, isolated renderer dependencies; never replace its base library.
export PATH="$ENV_PREFIX/bin:$PATH"
renderer_r_series=$("$ENV_PREFIX/bin/Rscript" -e 'cat(paste(R.version$major, strsplit(R.version$minor, ".", fixed=TRUE)[[1]][1], sep="."))')
export BRA_GO_RENDERER_LIBRARY="$ENV_PREFIX/bra-go-renderer-library/$renderer_r_series"
case ":${R_LIBS_USER:-}:" in
  *":$BRA_GO_RENDERER_LIBRARY:"*) ;;
  *) export R_LIBS_USER="$BRA_GO_RENDERER_LIBRARY${R_LIBS_USER:+:$R_LIBS_USER}" ;;
esac

# Additive enrichment engines use the same R version without replacing base packages.
export BRA_ENRICHMENT_LIBRARY="$ENV_PREFIX/bra-enrichment-library/$renderer_r_series"
export R_LIBS_USER="$BRA_ENRICHMENT_LIBRARY:$R_LIBS_USER"
