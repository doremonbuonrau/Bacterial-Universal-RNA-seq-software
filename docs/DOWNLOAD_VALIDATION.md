# Download validation — 27 December 2026

Tested release: **BRA-Portable-20261225-5203312bc48d**.

## What passed

- Downloaded all eleven Core assets without a GitHub sign-in; verified every published size and SHA256 digest. Seven archive parts total 4,866,437,803 bytes; the other assets are manifests/helpers.
- Ran the actual downloaded **Prepare-Portable.cmd** on Windows. It joined and verified the whole ZIP. Clean extraction produced 751 files; all matched their manifest size and SHA256.
- Used the downloaded launcher/Core, without supplied User Data/databases or Software Sources. Scientific tools were not borrowed from an installed WSL distribution.
- Ran the package's actual **short-read RNA**, **DE**, and **Functional** native readiness jobs sequentially. All three succeeded and stopped their own runtime cleanly, with admission/integrity checks enabled. Readiness verifies dependencies, not a completed biological analysis.

## What failed

**Legacy-settings startup:** the downloaded EXE with standard Windows PowerShell module discovery stopped before the chooser: “Close the other application/runtime before importing legacy settings.” Older OpDetect/operon profile directories exist on this account. The active-process guard includes its own Portable launcher. This migration bug remains unresolved in this release. Do not delete settings or bypass checks as a workaround.

**Inherited development environment:** the first launch inherited Codex's PowerShell 7 module paths; Windows PowerShell could not autoload `Get-FileHash`. A child-process control with ordinary Windows PowerShell discovery passed that command and progressed to the separate migration issue. No global environment setting was changed. This does not establish that an ordinary File Explorer launch on a clean PC will have the same module-loading failure.

## Limits and verdict

Download, joining, completeness and three native readiness routes passed on the development PC at a new installation path. **Complete ordinary first launch on a separate clean Windows computer remains unverified**. The reproduced existing-profile migration failure prevents an unconditional new-user-ready claim.

Browser/SmartScreen reputation, organization policies, other Windows/hardware configurations, optional tools and complete scientific workflows were not newly qualified. No installed application, existing results/settings/User Data, release archive, checksum or integrity gate was modified. Only public instructions were updated. Follow [the setup guide](GETTING_STARTED.md) and retain the specific log message if startup fails.
