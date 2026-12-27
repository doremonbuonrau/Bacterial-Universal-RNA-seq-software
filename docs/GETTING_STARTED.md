# Download and first-time setup (Windows)

These steps are for the Portable Core release **BRA-Portable-20261227-73803abe14f3**. Your own inputs, results and databases are not part of the download.

## 1. Check your computer

- Use an Intel/AMD **64-bit Windows 10 or Windows 11** computer. This bundle contains x86-64 runtime programs; Windows on ARM and macOS/Linux hosts have not been qualified.
- Choose a writable folder on a local **NTFS** drive, for example `D:\Bacterial RNA Analysis`. Avoid `Program Files`, read-only locations and cloud-synced/network folders for the first setup.
- Keep about **15 GB free just to download, join and extract** the Core. Runtime checks and analyses need additional working space; follow the application's disk/RAM estimate for your inputs. Large RNA-seq datasets can require hundreds of GB.
- Hardware virtualization must be enabled in the computer's BIOS/UEFI. In Windows, search for **Turn Windows features on or off**, select **Windows Hypervisor Platform**, and restart if Windows requests it. Administrator permission may be needed for that Windows change; the program does not enable it automatically. This package uses WHPX and does not provide a slow emulation fallback.
- The bundled runtime supplies the scientific Python/R/Linux tools for supported workflows. You do not need to install a separate WSL distribution, Conda or R to follow this Portable setup. Optional tools and online database coverage depend on the selected analysis.

Reference: [QEMU's Windows Hypervisor Platform setup](https://www.qemu.org/docs/master/system/whpx.html), [Microsoft virtualization guidance](https://support.microsoft.com/en-us/windows/experience/enable-virtualization-on-windows).

## 2. Open the correct download page

Open the [Portable Core release](https://github.com/doremonbuonrau/Bacterial-Universal-RNA-seq-software/releases/tag/portable-20261227-73803abe14f3) and expand **Assets** if necessary.

Use the named release files below. GitHub's automatic **Source code (zip)** / **Source code (tar.gz)** and the repository's **Code → Download ZIP** are source checkouts; they do not contain the full runnable runtime.

## 3. Download these thirteen files into ONE folder

1. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.001`
2. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.002`
3. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.003`
4. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.004`
5. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.005`
6. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.006`
7. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.007`
8. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.008`
9. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.009`
10. `Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip.010`
11. `Portable-manifest.json`
12. `Join-Portable.ps1`
13. `Prepare-Portable.cmd`

`SHA256SUMS.txt` is an optional extra checksum reference. Keep original filenames and extensions. If a browser adds `(1)` to a filename, use the correct original copy. Wait until all downloads finish; `.partial`/`.crdownload` files are incomplete. In File Explorer, show **File name extensions** if names are unclear.

## 4. Verify and join

Double-click **Prepare-Portable.cmd**. Its PowerShell helper checks all ten parts and creates:

`Bacterial-RNA-Analysis-Portable-20261227-73803abe14f3.zip`

Progress appears in the command window. Wait for **Verified ZIP ready** before closing it. This can take several minutes on a slow drive. The helper does not start the application, install anything or download more files. It retains the original parts and refuses to overwrite a different existing ZIP.

Do not try to extract `.001` by itself. If verification reports a missing part or checksum mismatch, redownload the named file from the same release and retry. Do not mix versions.

## 5. Extract the complete ZIP

Right-click the joined `.zip`, choose **Extract All…**, and select a new writable folder. Wait until extraction finishes. Open the extracted folder containing:

```text
Bacterial RNA Analysis.exe
Software Core/
```

Those two items must remain together. Open the extracted EXE, not an EXE inside the ZIP preview. A shortcut to the EXE is fine; moving the EXE away from Software Core is not.

The separate [matching-source download](https://github.com/doremonbuonrau/Bacterial-Universal-RNA-seq-software/releases/tag/portable-sources-20261227-73803abe14f3) is available for source/build material and redistribution obligations; it is not required for normal execution.

## 6. Start and check the runtime

1. Open **Bacterial RNA Analysis.exe**. The module chooser should appear. A new **User Data** folder is created beside Software Core; do not copy another person's User Data.
2. Open **Differential expression** or **Functional enrichment and biological networks** from the chooser, then open that module's workspace.
3. Click **Check bundled runtime** before your first analysis. For RNA-seq processing, use the runtime/environment check in the **Environment** step. Opening a module alone does not boot Linux.
4. Wait for the final check result. Initial image verification and private runtime setup can take a few minutes. A successful check verifies dependencies; it is not a completed biological analysis.
5. Open that module's **Instructions**, supply your own input files and choose a new result folder. Review the input summary and resource/disk estimate before starting.

Databases are downloaded on demand and cached under **User Data**. Internet access is required for uncached online resources. An organism can lack sufficient NSEA/MeSH coverage even when setup is correct; inspect that analysis's availability message.

## Startup fixes in this build

The launcher now isolates Windows PowerShell's module discovery from inherited development environments. Legacy settings migration recognizes its own verified parent launcher while still refusing migration if another application or native worker is active. Existing profiles are copied with verification, not deleted.

The full downloaded package was retested on the development computer. A first launch that needs legacy migration still requires other virtual machines and application workers to be closed safely. A separate clean Windows account/PC and every browser/security policy are not certified; see the [validation limits](DOWNLOAD_VALIDATION.md).

## Updating the software later

Use **Update from GitHub**, beside **Update from ZIP** in the main module chooser or RNA-processing header. Click **Check GitHub**, review the available release, then **Download update**. After all files are verified, save work and close the main application normally before clicking **Install verified update** in the separate updater window.

The update includes the publisher-qualified bundled scientific packages, keeps User Data/results, and retains verified backups and rollback information. If optional matching sources are installed, their matching release is updated too. A locally activated package generation may need rollback through **Package updates** before a replacement base runtime can be installed. Do not interrupt installation.

Existing older builds without this button need the complete current Portable download first. Keep your original installation and User Data until the new copy is verified; do not overwrite another person's User Data. **Package updates** remains the separate tool for supported optional package maintenance.

## 7. If first launch fails

| Message or symptom | What to check |
| --- | --- |
| Missing part / checksum mismatch | All thirteen required files are in one folder, with exact names, from this release. Redownload the named part. |
| Existing ZIP differs | Choose a fresh download folder or move that ZIP aside. The helper intentionally does not overwrite it. |
| EXE cannot find its files | Finish extracting the complete ZIP; keep the EXE beside the entire Software Core folder. |
| Windows Hypervisor Platform unavailable | Enable BIOS/UEFI virtualization and the **Windows Hypervisor Platform** feature, then restart. On a managed PC, ask its administrator. |
| Access denied / disk-space error | Use a writable local NTFS folder and provide the space requested by the application. |
| Runtime or launcher error | Read `User Data/Logs/launcher.log` and `gui-startup.log` when present; retain the specific runtime/job log path shown in the error. Share the error and relevant log after checking it for private paths/data. |
| Windows security or organization policy blocks the program/scripts | Review the message with the PC owner/administrator. Do not disable antivirus, integrity checks or organization policy. Unsigned software can receive reputation warnings. |

Keep the extracted Software Core intact. Close analyses before moving the installation. User Data contains saved settings and caches, so deleting it is a reset, not merely removing downloads. Existing result folders should be kept together with their report assets.

## Verification scope

See the [download validation note](DOWNLOAD_VALIDATION.md) for the actual download, extraction, runtime-check results and limits. Passing on the development computer does not certify every other Windows computer, optional workflow or dataset. There is no automatic upload of your existing results/databases as part of this distribution.
