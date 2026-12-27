# Bacterial RNA Analysis — Portable Polished

Windows desktop software for bacterial RNA-seq processing, differential expression, functional enrichment, co-expression/networks and operon/transcription-unit analysis.

**Portable release: BRA-Portable-20261225-5203312bc48d**

**First time here? Follow the numbered [download and setup guide](docs/GETTING_STARTED.md).**

**Known startup issue:** a new extraction on a Windows account with older OpDetect/operon profiles can stop during legacy-settings migration. See the [validation note](docs/DOWNLOAD_VALIDATION.md) before relying on this release for a new installation. Download integrity is verified; separate-computer acceptance remains untested.

## Download the application

Use the [Portable Core release](https://github.com/doremonbuonrau/Bacterial-Universal-RNA-seq-software/releases/tag/portable-20261225-5203312bc48d). **Code → Download ZIP** contains maintainable code and manuals, not the bundled scientific runtime.

The 4.87 GB Core download is split into seven parts to meet GitHub's per-asset size limit. Put all these files in one folder:

- Bacterial-RNA-Analysis-Portable-20261225.zip.001
- Bacterial-RNA-Analysis-Portable-20261225.zip.002
- Bacterial-RNA-Analysis-Portable-20261225.zip.003
- Bacterial-RNA-Analysis-Portable-20261225.zip.004
- Bacterial-RNA-Analysis-Portable-20261225.zip.005
- Bacterial-RNA-Analysis-Portable-20261225.zip.006
- Bacterial-RNA-Analysis-Portable-20261225.zip.007
- Portable-manifest.json
- Join-Portable.ps1
- Prepare-Portable.cmd

Double-click **Prepare-Portable.cmd** to verify and join the parts. You can inspect the script first: it hashes and joins local files only, never downloads anything or starts the application. It refuses to overwrite a different existing ZIP.

Extract the entire joined ZIP into a new writable folder. Allow roughly 15 GB for the parts, joined ZIP and extracted Core together, plus space for your own data/results. Keep **Bacterial RNA Analysis.exe** beside **Software Core**.

Start the EXE. The application creates its own **User Data** locally. No existing user's database, settings, logs, inputs or results are distributed.

The full download includes the bundled native scientific runtime. Follow **Instructions** and **Check bundled runtime** in the application; the old WSL-only setup instructions have been superseded. Windows virtualization, optional GPU tools and available RAM/disk requirements depend on the workflow; consult the included runtime guide.

## Workflows and manuals

- [User guide](Software%20Core/Application/Documentation/User%20Guide.html)
- [RNA-seq processing guide](Software%20Core/Application/Documentation/RNA-seq%20Processing%20Guide.html)
- [Portable runtime guide](Software%20Core/Application/Documentation/Portable%20Runtime%20Guide.html)

Open HTML guides locally after extracting, or use each module's **Instructions** button. The guides cover required inputs, experimental groups, references, output folders and running analyses.

RNA processing provides QC, cleaning, alignment, counts and coverage. DE compares replicated conditions from raw counts. Functional combines ORA/GSEA, optional NSEA/MeSH, pathway and network analyses. Online biological databases are downloaded on demand and cached locally for the new user. Mapping coverage varies by organism; skipped analyses do not imply absence of biological effects.

Tables, logs and interactive HTML reports are saved in the selected result folder. Independent comparisons use bounded resources; heavy RNA stages and samples remain sequential.

## Repository and release contents

Git retains the current application code, manuals and licenses under **Software Core**. Multi-gigabyte **Application/Runtime/Assets** are distributed through Release downloads. A source checkout alone cannot run the bundled runtime.

The manifest under **release/** records the exact download members and checksums. The download excludes **User Data**, downloaded biological databases, personal settings/logs/results, development artifacts and disposable Python bytecode. Synthetic practice examples and runtime files shipped in Core remain included.

## Source and third-party notices

The existing [LICENSE](LICENSE) is preserved. Third-party components retain their own terms/notices under **Software Core/Licenses**; the repository license does not replace those terms.

Matching-source/build material is provided as a [separate source download](https://github.com/doremonbuonrau/Bacterial-Universal-RNA-seq-software/releases/tag/portable-sources-20261225-5203312bc48d). Normal application use requires only the Core download. The source download has thirteen parts plus its Sources-manifest.json, Join-Sources.ps1 and Prepare-Sources.cmd helpers; extract it beside Software Core to restore Software Sources. Keep required source and notices available when redistributing, according to each component license. Both downloads are available from their linked GitHub Releases. The source set preserves the supplied source/build files and original component notices; no third-party component is relicensed.

## Validation scope

Packaging preserves the installed launcher/Core bytes and does not change scientific settings, calculations or report generation. Every included file and the reconstructed ZIP are verified against the installed release.

Recent development tests confirmed exact saved DE regional/multigroup statistics and packed payloads, tested workbook/table identity, startup safeguards and preservation. These bounded checks do not certify every method/organism/hardware configuration. Historical gene-body differences without the old BAMs remain unresolved; no universal historical byte-equality or speedup guarantee is claimed.

Research software: review QC, organism/identifier coverage, experimental design and statistical assumptions before interpreting results.
