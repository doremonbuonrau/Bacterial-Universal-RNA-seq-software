# Portable software updates

**Update from GitHub** is beside **Update from ZIP** in the main module chooser and RNA-processing header. It uses:
https://github.com/doremonbuonrau/Bacterial-Universal-RNA-seq-software/releases

1. Save your work and finish or stop analyses normally.
2. Open **Update from GitHub**, then **Check GitHub**.
3. Review the version, download size and required space. Choose **Download update**.
4. Wait for all parts and release members to be verified. Cancellation before installation leaves installed software unchanged.
5. Close the main application normally. Click **Install verified update**.
6. Wait for verified completion, close the updater and reopen **Bacterial RNA Analysis.exe**.

The update includes the complete publisher-qualified Software Core, launcher and bundled scientific packages. It does not independently upgrade scientific libraries to untested upstream versions. If **Software Sources** is installed, its matching source release is also updated. Source archives remain optional for normal execution.

The fixed project repository is contacted over HTTPS. Release-file SHA256 digests, installed base files, downloaded parts, joined archives and every member are verified. The existing journaled installer keeps verified backups and rollback. Only changed files are installed; unchanged images are not duplicated in rollback copies.

User Data, cached databases, saved settings and external results are never update payloads. Modified managed files stop an update. A new payload cannot overwrite untracked files. If a locally activated package generation would be incompatible with a new base runtime, the updater asks you to roll it back through **Package updates** first; it does not discard that generation.

No request is made until **Check GitHub** is clicked. No GitHub sign-in or Git installation is needed. If GitHub limits anonymous checks or the network fails, wait and retry; integrity checks are not bypassed. Older installations without update metadata need the complete current download.

## Offline ZIP updates and recovery

**Update from ZIP** remains available for publisher-supplied update ZIPs containing **UPDATE-MANIFEST.json**, with a separately published SHA256. A normal split Core download is for fresh extraction; do not manually merge patch contents over an installation.

Use a writable local NTFS folder. The installer refuses active app/analysis processes, uses the exclusive update lock and never kills an analysis. Backups/journals stay in **User Data/RuntimeData/updates**.

After interruption, keep the application closed. The trusted local updater restores an interrupted transaction before accepting another update. Explicit rollback uses the exact recorded journal:

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "Software Core\Application\Tools\Updater\Install-Update.ps1" -RecoverJournal "FULL-PATH-TO-update-journal.json"

Rollback verifies backups and refuses to overwrite later edits. Retain a conflicting journal/backup for support.

## Publishing future updates

Publish a normal, non-draft, non-prerelease Portable Core release as GitHub's latest release, with the matching source release available first. Keep the supplied **Portable-manifest.json** / **Sources-manifest.json**, exact SHA256 metadata and split parts. A source-code commit or GitHub's automatic source ZIP is not a runnable update.

Tags are portable-YYYYMMDD-12hex and portable-sources-YYYYMMDD-12hex. The Core includes **Application/Runtime/portable-release.json** inside Software Core, recording package ID, tag and build time. It contains no credentials, private settings or downloaded databases.
