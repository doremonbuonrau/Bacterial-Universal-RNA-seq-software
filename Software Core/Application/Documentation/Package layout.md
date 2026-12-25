# Package layout

Open **Bacterial RNA Analysis.exe** from the outer folder. This page describes the self-contained **Portable** edition.

The **Software Core** folder contains Application, the bundled runtime, manuals, licenses and corresponding source, and must remain beside the launcher. **User Data** holds databases, settings, logs, imported inputs and recovery files. Results stay in the selected output folders. Routine users do not need to edit Software Core. Deleting all User Data is a full local reset: back it up and close every job first.

Maintenance utilities are in `Software Core/Application/Maintenance`:

- `Install or Repair.bat`
- `Check Environment.bat`
- `Open Linux Terminal.bat`
- `Debug Bacterial RNA Analysis.bat`
- `Uninstall Bacterial RNA Analysis.bat`

The Portable edition owns its bundled runtime and private state; it does not require a separately installed WSL distribution. The maintenance utilities can check readiness, repair the bundled package, open the supported runtime terminal, debug startup, or uninstall the Portable installation. Uninstall and repair are destructive maintenance actions: keep completed result folders and a backup before using them.


## Guides

- [User Guide](User%20Guide.html) opens from the first analysis-module page.
- [RNA-seq Processing Guide](RNA-seq%20Processing%20Guide.html) opens from the five-page processing workflow.
- Each downstream and operon module retains its own instructions inside its module folder.

## GUI ↔ manual: inspect the extracted package

This edition uses the bundled Portable runtime. Open a module's instructions and use its status panel for environment checks. Equivalent read-only PowerShell inspection:

**PowerShell 5.1**

```powershell
$packagePath = 'C:\path\to\Bacterial RNA Analysis - Portable Polished'
Get-Item -LiteralPath "$packagePath\Bacterial RNA Analysis.exe", "$packagePath\Software Core\Application"
Get-ChildItem -LiteralPath "$packagePath\Software Core\Application\Maintenance" -File
```

Replace the example path. These commands do not install, repair or uninstall. **Check Environment** verifies the bundled Portable runtime; **Install or Repair** applies a compatible package repair. Never use uninstall as a diagnostic, and do not remove `User Data` while a job or update is active.

[Portable current workflows](Portable%20current%20workflows.md) summarizes the current cache, parallel-comparison, companion-database, report, and output behavior. [Manual workflows](Manual%20workflows/README.html) provides analytical counterparts. The [workflow map](Software%20Workflow%20Map.html) links real entry points. The [documentation audit](Official%20documentation%20availability.html) distinguishes authored references from official originals. Use the module readiness checks before starting work on a different computer.
