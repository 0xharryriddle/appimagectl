# Changelog

## [0.3.1] - 2026-12-20

### Fixed

- `update APP_ID --from-file PATH` can reconcile an installation whose manifest
  hash is stale even when the replacement comes from another path. If the
  installed target already matches the replacement bytes, it is verified and
  reused in place; otherwise the old file is moved to trash using its actual
  digest. This fixes the documented recovery path for rebuilt AppImages whose
  launcher was updated but whose manifest was not.

All notable changes to appimagectl are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-19

### Added

- Replace or reconcile a managed installation with `update --from-file`, with
  a local dry run and optional expected SHA-256.
- GTK install and update previews, including an explicit path for recovery
  after an app renames its own binary. Regenerated screenshots use the real UI.
- GitHub Actions verification, GTK smoke, and builds of wheel, sdist and
  `SHA256SUMS`.

### Fixed

- Read `.upd_info` from the ELF string section without corrupting delimiters;
  recognize Electron GitHub metadata and recover legacy manifests' update
  sources from their verified binaries when possible.
- Repository updates select a matching AppImage, reject downgrades and check
  release size/SHA-256 before publishing the replacement. Launcher Exec and
  recorded provenance now agree after update.
- Require matching app identity independently of the GitHub repository;
  validate asset URLs and redirects, and never infer versions from filenames.
- Reconcile binaries under symlinked stores without sending the active file to
  trash, and refresh an adopted launcher's `TryExec` when it names the old file.
- Refuse foreign launchers even with `install --force`. Refuse uninstall when
  the existing launcher and manifest disagree on the binary. Preserve existing
  trash entries and reject unrelated files at a destination.
- Stage install/replacement writes and roll back on ordinary failures. Keep
  application data separate and preview cleanup and trash operations.
- Run `verify.sh` with an isolated store and real SquashFS metadata, instead
  of relying on a user's live installations to be healthy.

### Changed

- Inspect type-2 payloads with `unsquashfs` without executing the AppImage.
  Deep reads need `squashfs-tools`; other layouts may report header-only data.
- `install --move` moves the source to recoverable trash. New launchers no
  longer add `--no-sandbox` by default; existing custom arguments are preserved.

## [0.2.2] - 2026-11-16

### Added

- Full open-source packaging: MIT `LICENSE`, `CONTRIBUTING.md`, `SECURITY.md`,
  generated GUI screenshots for the README.
- Regression coverage for symlink-backed desktop entries, unsafe/dangling
  payload symlinks, invalid source paths and release-version reporting.

### Fixed

- Inspect and install now resolve internal symlink-backed AppImage desktop
  entries safely and no longer report payload read failures as missing source
  files.

## [0.2.1] - 2026-10-14

### Added

- GUI **Repair launcher** action: preview and confirm recovery on worker
  threads, then re-enable ordinary uninstall after the marker is restored.

### Fixed

- Re-adopting a launcher with a lost marker now verifies the recorded launcher,
  binary path and SHA-256 and preserves the existing manifest byte-for-byte.
  Custom launcher fields and desktop actions remain intact; provenance keys
  are restored atomically in the main Desktop Entry group.
- Adoption rejects symlinked launchers and malformed or ambiguous Exec entries.
  Desktop ownership checks no longer accept markers in desktop action groups.
- Uninstall dry-run now applies the same lost-marker guard as execution and
  points to explicit adoption recovery instead of offering an unusable plan.

## [0.2.0] - 2026-08-30

### Added

- `clean <app-id>`: move an app's user data (config/cache/data/state and
  dot-dirs like `~/.zcode`) to trash. Refuses without `--yes`; warns when the
  app is still running.
- `verify <app-id>`: full integrity check — re-hashes the installed binary
  against the manifest, checks launcher marker, icons, and shell registration.
- `trash list | restore <name> | empty`: manage trashed binaries and cleaned
  data. `restore` refuses on filename collision; `empty` is the only operation
  that permanently deletes, and requires `--yes`.
- `check-update <app-id>` / `update <app-id>`: query embedded update
  information (`gh-releases-zsync|owner|repo|...`) against the GitHub releases
  API, download and swap the newer binary. The old binary goes to trash; the
  download is magic-verified before swap.
- `scan [dirs...]`: find AppImage files in common locations (Downloads,
  Desktop, `~/.local/bin`) so nothing outside the store is silently missed.
- GUI: Verify, Check update and Clean data actions per app; Trash viewer in
  the app menu.

### Fixed

- `list` now finds AppImages in store subdirectories (was top-level glob).
- `adopt` no longer crashes on absolute-path `Icon=` values.
- `adopt` recovers orphaned installs (marker present, manifest missing) by
  re-adopting instead of refusing.

## [0.1.0] - 2026-08-30

### Added

- `install`: integrate an AppImage into the desktop — magic-byte validation,
  payload `.desktop`/icon extraction, SHA-256 verified copy into the store,
  managed `.desktop` entry (provenance keys), validator gate with rollback,
  cache refresh, manifest record.
- `inspect`: read an AppImage's metadata without touching the system; reports
  upd_info honestly (Electron-built AppImages ship an empty one).
- `adopt`: claim an existing manual install into management without moving or
  rewriting its launcher beyond adding provenance keys.
- `uninstall`: remove exactly the manifest-listed files; move the binary to
  trash; refuse anything not proven ours.
- `list`, `doctor`, `run`, `gui`: inventory + health, environment doctor,
  detached launch, GTK4/libadwaita front end.
- `--json` on every command for machine-readable output; `--dry-run` on every
  destructive command.