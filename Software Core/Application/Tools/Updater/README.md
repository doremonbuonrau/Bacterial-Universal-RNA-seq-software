# Verified local ZIP and patch updates

On the RNA processing screen, Portable's **Update from ZIP** button opens this updater after the app closes normally. Save any unsaved project first. Choose the existing Portable folder, a release/patch ZIP and its SHA-256 from the separately supplied release receipt. No network or package update is performed. Keep the source companion and license notices with the installation.

The first patch accepts the exact managed release488 base only. Modified managed files are refused; user settings, cached last-result pointers, logs and unlisted custom files are preserved. A new payload never overwrites an untracked file. Full ZIPs also work for new installations by normal extraction, and can update only the base named in their update manifest. Do not merge/extract a patch over the application.

The updater requires a local NTFS drive. For exFAT, FAT32 or network storage, extract the complete release into a separate new folder instead of updating in place.

Large runtime hashes take time. Close all Portable windows, workers and owned VMs normally first. The updater never kills processes. It verifies the archive, base files, staged changes, backups and final target. Changed files retain their access permissions. Backups and a durable journal are retained beside the installed folder; unchanged runtime images are not duplicated by a patch.

## release488 bootstrap

release488 predates the built-in button. Download the patch plus the separately supplied `Install-Update.ps1` bootstrap script and check both published hashes. Run the trusted bootstrap script with Windows PowerShell. Select the Portable folder and patch ZIP, then paste the separately published ZIP SHA-256. Do not run a script from an unrecognized sender. No administrator account is required for a user-writable Portable folder.

## Recovery or rollback

Keep the installation closed if power fails during an update. Run the same trusted updater again: it restores an interrupted transaction before accepting another update. For explicit rollback, use Windows PowerShell with the recorded exact journal path:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "Install-Update.ps1" -RecoverJournal "E:\Your Portable folder.update-TIMESTAMP-ID\update-journal.json"
```

Rollback checks all backups and refuses to overwrite a later edit. The journal and backups remain available. A failed preflight/staging leaves installed files unchanged; a failed commit attempts verified rollback. If recovery reports a conflicting edit, retain the folder and journal for support rather than deleting anything. The updater does not delete backup directories automatically.

SHA-256 verifies the selected trusted download; a hash embedded inside an untrusted ZIP does not establish its publisher. The separate Package updates screen checks official managed-package versions and prepares compatible maintenance updates with activation/rollback. Scientific/model upgrades remain held for separate qualification. See Application/Documentation/Package Updates.html. This local ZIP updater itself makes no network request.
