# AppImageCtl

[![Verify and build](https://github.com/0xharryriddle/appimagectl/actions/workflows/ci.yml/badge.svg)](https://github.com/0xharryriddle/appimagectl/actions/workflows/ci.yml)
[![GitHub release](https://img.shields.io/github/v/release/0xharryriddle/appimagectl)](https://github.com/0xharryriddle/appimagectl/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Keep your AppImages integrated, even when an update changes the filename.**

AppImageCtl is a local Linux AppImage manager with a GTK4/libadwaita interface
and a scriptable Python CLI. It records each app's integration files and
binary checksum so you can inspect, repair, upgrade and remove apps without
losing track of their paths.

<p align="center">
  <img src="docs/screenshots/appimagectl-main.png" alt="AppImageCtl inventory, integration state and update actions" width="860"/>
</p>

## Get started

Requirements: Linux, Python 3.11+, and the SquashFS and desktop utilities.
For Ubuntu/Debian-family systems with GTK 4.12+ and libadwaita 1.4+ (e.g.
Ubuntu 24.04), install the system dependencies using your package manager:

```sh
sudo apt install python3-venv python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
  squashfs-tools binutils desktop-file-utils libgtk-3-bin xdg-utils
```

Download the wheel and `SHA256SUMS` from the [latest GitHub release](https://github.com/0xharryriddle/appimagectl/releases/latest).
Verify the wheel against the checksum in the release, then install into a
virtual environment with access to the system PyGObject packages. You can
also install from source; no PyPI publication is required.

```sh
git clone https://github.com/0xharryriddle/appimagectl.git
cd appimagectl
python3 -m venv --system-site-packages .venv
.venv/bin/pip install .
.venv/bin/appimagectl --version
```

For the 0.3.1 release, the version command returns `appimagectl 0.3.1`.
See [installation and troubleshooting](docs/usage.md) for dependency details,
wheel installation, and compatibility with older manifests. A Python-only
installation can use the CLI without the GTK packages. Install AppImages from
publishers you trust; some applications need additional FUSE packages to run.

## What it does

- **Integrate:** inspect the metadata of type-2 AppImages without executing
  their runtime, copy binaries into a configurable store, verify the copy's
  SHA-256, and create a desktop launcher and PNG icons.
- **Repair and replace:** explicitly select a trusted file when a publisher's
  updater has renamed or replaced your managed binary. Update the manifest,
  launcher target and checksum together; preserve custom main Exec arguments.
- **Check for updates:** read GitHub release sources declared in `.upd_info`
  or Electron's `resources/app-update.yml`. Compare recognizable versions,
  select an AppImage for the host architecture, and check GitHub's asset size
  and SHA-256 before replacement. Keep the old binary in trash.
- **Verify and diagnose:** distinguish missing files, mismatched hashes,
  broken launcher provenance and unavailable desktop registration checks.
- **Remove:** uninstall manifest-listed integration files and move the binary
  to trash. Clean user data separately with explicit confirmation.
- **Automate:** JSON output for CLI operations, exact local mutation previews,
  a non-overwriting trash, and an explicit confirmation before permanent
  deletion.

## Repair a broken update

A common failure is an app updating itself from a versioned filename to a new
one, while the old launcher still points to the removed file. The inventory
flags the installation and lets you explicitly select the replacement:

<p align="center">
  <img src="docs/screenshots/appimagectl-recovery.png" alt="Notesync with a missing binary and a replacement action" width="860"/>
</p>
<p align="center">
  <img src="docs/screenshots/appimagectl-update.png" alt="Replacement preview with versions, file path, digest and integration writes" width="510"/>
</p>

Use **Update → From file…** and review the plan. On the CLI that workflow is
`appimagectl update APP_ID --from-file PATH --dry-run`, followed by the same
command without `--dry-run`. If the publisher provides a trusted SHA-256, pass
it as `--sha256`. A missing managed marker is a different problem: use the
explicit **Repair launcher** workflow (`adopt`) when the recorded binary and
launcher still match.

## Inspect before integrating

<p align="center">
  <img src="docs/screenshots/appimagectl-install.png" alt="Real GTK inspection dialog for a fictional Orbit AppImage" width="520"/>
</p>

All four screenshots are captures of the actual GTK app with fictional files
and isolated XDG paths. The AppImages in the demo have real ELF/SquashFS
container metadata, not a runnable application payload. See the [contributor
instructions](CONTRIBUTING.md) to regenerate the captures and exercise the
same update/install confirmation paths.

## CLI at a glance

| Command | Purpose |
| --- | --- |
| `inspect PATH` | Metadata, hash and detected update source |
| `install PATH` | Integrate a trusted local AppImage |
| `list` / `scan [DIRS...]` | Managed inventory / discover files |
| `verify APP_ID` / `doctor` | Integrity / environment and launcher health |
| `check-update APP_ID` | Inspect upstream releases without a download |
| `update APP_ID` | Download and integrate a verified release |
| `update APP_ID --from-file PATH` | Explicit local replacement or reconciliation |
| `adopt APP_ID` | Adopt or repair an existing launcher |
| `run APP_ID` / `gui` | Launch an app / open the GTK interface |
| `uninstall APP_ID` / `clean APP_ID` | Remove integration / preview user-data moves |
| `trash list`, `trash restore NAME`, `trash empty` | Inspect or manage recoverable files |

Use `--json` before or after data-returning commands for automation. `--dry-run` reports
local mutations; network-update previews preserve existing icon paths and
bookkeeping. See [the user guide](docs/usage.md) for the actual operation
boundaries and examples.

## Safety and limitations

- Uninstall requires a valid per-app manifest and refuses a foreign launcher
  even when `install --force` is requested. An unexpected existing binary
  or mismatched checksum requires explicit reconciliation.
- Binary copies are checked against the source. Release downloads require a
  usable GitHub SHA-256 digest and size. This is integrity verification, not
  independent publisher signature verification or malware detection.
- Uninstalled/replaced binaries and explicitly cleaned user-data directories
  move to unique trash paths; only `trash empty --yes` permanently deletes
  the listed trash contents. `install --move` also retains the source in trash.
- CLI and GUI mutations cooperate on a writer lock and roll back completed
  changes on ordinary I/O failures. This is not a complete crash-recovery
  journal or protection against other processes changing the same files.
- Passive type-2 inspection uses system `unsquashfs` and `readelf`. Unsupported
  container metadata is reported honestly. The manager does not sandbox an
  app when you choose to launch it. New installations do not disable Electron
  sandboxing by default.
- Application-owned auto-updaters are independent of AppImageCtl. Use the
  replacement workflow after an external update, or let AppImageCtl manage
  the updates for apps with a supported source. There is no automatic
  background application monitoring.

Details: [architecture](docs/architecture.md) · [security policy](SECURITY.md) ·
[roadmap](docs/roadmap.md).

## Contributing

Run `./verify.sh` from an editable development install. The gate uses an
isolated synthetic type-2 AppImage and checks the CLI, desktop integration,
checksum verification and trash round trip. See [CONTRIBUTING.md](CONTRIBUTING.md)
for the full verification and GUI capture procedure.

Issues and reproducible failure reports are welcome. See [CHANGELOG.md](CHANGELOG.md)
for release changes. Licensed under [MIT](LICENSE).
