lib <- commandArgs(TRUE)[1]
options(repos=c(CRAN='https://cloud.r-project.org'),timeout=600)
.libPaths(c(lib,.libPaths()))
if(!requireNamespace('enrichit',quietly=TRUE) || as.character(packageVersion('enrichit'))!='0.2.7') {
  for (pkg in c('Matrix','Rcpp','RcppEigen','rlang','S4Vectors','SummarizedExperiment')) {
    if (!requireNamespace(pkg,quietly=TRUE)) {
      if (pkg %in% c('S4Vectors','SummarizedExperiment')) stop('Prepare the complete shared Bioconductor environment before installing enrichit.')
      install.packages(pkg,lib=lib,Ncpus=2)
    }
  }
  if (!requireNamespace('yulab.utils',quietly=TRUE) || packageVersion('yulab.utils') <= '0.2.1') install.packages('yulab.utils',lib=lib)
  archive <- tempfile(fileext='.tar.gz')
  tryCatch(download.file('https://cran.r-project.org/src/contrib/enrichit_0.2.7.tar.gz',archive,mode='wb'),
    error=function(e) download.file('https://cran.r-project.org/src/contrib/Archive/enrichit/enrichit_0.2.7.tar.gz',archive,mode='wb'))
  install.packages(archive,lib=lib,repos=NULL,type='source')
  unlink(archive)
}
stopifnot(as.character(packageVersion('enrichit'))=='0.2.7')
genes <- paste0('g',1:40)
scores <- setNames(seq(3,-3,length.out=40),genes)
network <- data.frame(from=genes,to=c(genes[-1],genes[1]),weight=1)
sets <- list(positive=genes[1:12],negative=genes[29:40])
x <- enrichit::nsea(geneList=scores,network=network,gene_sets=sets,mode='signed',significance='whole_pipeline',nPerm=100,seed=42,minGSSize=5,maxGSSize=30,p=.5,verbose=TRUE)
d <- as.data.frame(x)
stopifnot(nrow(d)==2,all(c('ID','pvalue','p.adjust')%in%names(d)),all(is.finite(d$pvalue)))
print(d)
cat('ENRICHIT_SYNTHETIC_NSEA_PASS\n')
