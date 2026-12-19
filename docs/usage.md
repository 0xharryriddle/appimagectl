# Installation, updates and recovery

## Install AppImageCtl

The CLI requires Linux and Python 3.11+. Deep metadata reads require
`unsquashfs` and `readelf`; validating launchers uses
`desktop-file-validate`. The cache refresh tools are `update-desktop-database`
and `gtk-update-icon-cache`. GTK mode also needs GTK 4.12+, libadwaita 1.4+
and PyGObject built for your Python interpreter. For Ubuntu, see the dependency
list in the [README](../README.md). Some AppImages have their own FUSE or other
runtime requirements, independent of the manager.

From a clean checkout, create the virtual environment with the distro's
`python3` and `--system-site-packages` if you want GTK. A downloaded release
wheel installs into that same environment with `pip install PATH_TO_WHEEL`.
Verify its checksum against the `SHA256SUMS` from the same
[GitHub release](https://github.com/0xharryriddle/appimagectl/releases/latest)
before installing. Neither the wheel nor an editable checkout bundles GTK.

## Understand what a check says

- `list` checks presence and launcher metadata without hashing every binary.
- `verify APP_ID` re-hashes one managed binary and checks the main launcher
  target, provenance and icons. Without GIO the shell-registration result is
  unknown, not a successful registration. With GIO it measures that process's
  application inventory, not every desktop environment's visual app menu.
- `doctor` reports missing system tools, malformed manifests and integration
  problems. On an existing desktop it can fail for an unrelated unmanaged
  change; the contributor gate runs in an isolated home.
- `inspect --shallow PATH` reads the header, hash and ELF update information.
  `inspect PATH` can also read Electron update metadata and payload desktop
  metadata. Type-1 and nonstandard layouts may lack readable metadata.

Run `appimagectl update --help` to see the controls for local files:

```text
  --from-file APPIMAGE  use a trusted local replacement
  --sha256 SHA256       expected SHA-256 for --from-file
  --dry-run
```

## Upgrade or repair an existing installation

1. Close the app. Find its ID in the inventory and check its current state.
2. For a normal GitHub update, use `appimagectl update APP_ID --dry-run`
   before `appimagectl update APP_ID`. This checks the release and plans paths;
   it does not download the binary. The application validates release size,
   SHA-256, ELF architecture, version and identity before swapping the file.
   It preserves recorded icons; a publisher may ship changed icon artwork
   that you can refresh with an explicit local replacement instead.
3. If the app updated itself, point `appimagectl update APP_ID --from-file PATH
   --dry-run` at the exact, trusted replacement. Do not change the AppImage
   manifest by hand or delete the old launcher. Pass `--sha256` if you can
   verify a publisher-provided hash. An explicit file permits reconciling the
   same pathname and is also how you choose a rollback or a specific version.
4. Inspect the plan, then repeat without `--dry-run`, or use **Update → From
   file…** in GTK. Verify the installed app. The tool does not change its
   data profile or settings.

GitHub sources are intentionally limited: AppImage `.upd_info` using
`gh-releases-zsync` (the `.AppImage` asset is fetched, not `.zsync`), and
Electron `resources/app-update.yml` with `provider: github`. `latest` means
GitHub's latest stable release; an explicit publisher tag or `latest-pre`
may opt into different release selection. Version comparison uses the release
tag and the recorded installed version, not numbers embedded in filenames.
If either version cannot be compared, select a trusted file explicitly. The
same applies to ambiguous assets, missing hashes and private feeds. AppImageCtl
can recover legacy manifests with empty or unreadable update fields when the
original binary still matches the recorded SHA-256; otherwise supply a file.

## Recover a launcher or a previous binary

- If only the marker is missing, use `adopt APP_ID --dry-run`, then `adopt APP_ID`
  after review. The repair requires the existing manifest's path and checksum
  and only restores provenance. GTK offers **Repair launcher** in this state.
- If the file has been renamed or its bytes changed, use explicit replacement
  rather than marker-only repair. If a different launcher now occupies the
  expected path, resolve that ownership conflict first; do not force it.
- For a failed upgrade, keep the current manifest and inspect `trash list`.
  Use the retained AppImage path as an explicit replacement with `--dry-run`.
  `trash restore NAME` moves a binary back without restoring integration and
  refuses any destination collision. Preview with `--dry-run` first.
- `uninstall` removes integration, not app user data. `clean` only proposes
  directory candidates by default; `--yes` moves the displayed candidates.
  Review closely: directory names can be shared by unrelated programs. Never
  empty trash before checking the files you intend to keep.

## Paths

`APPIMAGECTL_STORE` defaults to `~/Applications`. Under `XDG_DATA_HOME`
(default `~/.local/share`), the manager keeps `applications/`, `icons/hicolor/`,
`appimagectl/apps/` and `appimagectl/trash/`. Data cleanup looks at the user's
XDG configuration, cache, data and state directories and dot-directories in
HOME. Rename an incoming file or change the configured store if its intended
executable path contains `%`: GIO can omit such launchers even when the file
passes desktop-entry validation. Manage integrations as your regular user;
do not run the manager with `sudo`.
