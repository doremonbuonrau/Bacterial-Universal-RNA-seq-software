# Guided command-line tool options

The **Guided tool options...** dialog exposes documented, validated controls for the processing tools used by Bacterial RNA Analysis. The user chooses a tool on the left and can enable supported options with checkboxes, drop-downs, and validated fields.

## Offline manuals

Every tool page has **Open offline manual**. The bundled pages in `Documentation/Offline manuals/RNA-seq processing` are **application-written quick references**, not the original full vendor manuals. They record tool roles, protected workflow arguments, GUI options/defaults/choices and official online references. [Official documentation availability](Official%20documentation%20availability.html) records the distinction between these summaries, installed upstream help/man pages and actual vendor manuals in the product.

## Bowtie2

Bowtie2 preset and alignment mode are configured directly inside the **Bowtie2 alignment** page, together with its other options. They are no longer separate controls above the tool list.

The application defaults remain **sensitive** and **end-to-end**. Available presets are `default`, `very-fast`, `fast`, `sensitive`, and `very-sensitive`. Available modes are `end-to-end` and `local`.

## Reproducibility and safety

Free-form custom command arguments are intentionally not exposed. Only options listed in the guided table can change a command. Input files, output paths, threads, read groups, pipes, required counting settings, and other workflow-owned values remain protected.

Every effective command is still written to the run log so the complete executed command line can be audited after the run.

## GUI ↔ manual command route

In the GUI, select the read mode and method, then change only the named guided options. In the [Processing handbook](RNA-seq%20Processing%20Guide.html#commands), expand the corresponding stage to see the actual fastp/Bowtie2/SAMtools/featureCounts/coverage flags and saved-config invocation. Input/output paths, pairedness, read groups and counting policy remain workflow-owned even in an advanced dialog.

The [synthetic input recipe](Manual%20workflows/processing_example.py) creates a separate six-sample teaching project. Validate it and inspect a dry-run command plan first. That verifies configuration/command construction, not successful alignment/counting. Long-read/POD5 examples are conditional on compatible installed tools/models and matching input; they are not demonstrated by a short-read dry run.

Source: [pipeline.py](../App/backend/rnaseq_suite/pipeline.py) stage command constructors and [run_pipeline.py](../App/backend/scripts/run_pipeline.py). For an existing run, reproduce its recorded effective command in a new output directory; do not append free-form flags that defeat the suite's protections. Upstream `--help` syntax alone does not prove a scientifically equivalent workflow.
