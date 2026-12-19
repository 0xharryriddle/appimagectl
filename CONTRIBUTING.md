# Contributing to AppImageCtl

AppImageCtl has one integration core for the CLI and GTK UI. Keep fixes
reproducible, write tests under an isolated HOME/XDG tree and prefer a clear
refusal over guessing what to overwrite or delete.

## Development setup

Install the system dependencies from the [user guide](docs/usage.md). The
verification gate also needs `mksquashfs` (from `squashfs-tools`). For graphical
checks on Ubuntu, install `xvfb`, `xauth`, `x11-apps`, `ffmpeg`, and `dbus-x11`.

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e '.[dev]'
./verify.sh
```

On a successful run, the isolated CLI smoke includes:

```text
inspect: Smoke 1.0.0 metadata read without executing the file
install: launcher valid; copy SHA-256 matches source
verify smoke: OK
```

The final line is `ALL GATES GREEN`. The fixture is made from a small ELF stub
and a real SquashFS volume; no third-party app has to be downloaded. This
command does not inspect or modify your actual application inventory.

## Test the behavior

- Check both the dry run and execution for file mutations. Compare bytes at
  the affected paths, including a previously occupied trash destination.
- Test failures before and after writes. A successful response must be backed
  by the actual manifest and filesystem, not a mock of the operation being tested.
- Use the sandbox's reloaded `sandbox["core"].OperationError` in pytest:
  importing the class before the fixture runs captures a different class.
- GLib caches XDG directories in a process. Filesystem tests use an unknown
  shell-registration result; the Xvfb tests check real GTK/GIO behavior.
- Match the existing Python style (Ruff, line length 100). GTK labels for
  metadata and paths render plain text. UI workers use the same core API as CLI.

## GTK screenshots

Regenerate from the real GUI with an isolated demo. Use a fresh directory;
`make_demo_env.py` refuses to wipe or reuse an existing demo root. Choose a
short scratch path without a private username if you plan to publish the PNGs.
For example, in an environment with a public-safe scratch root:

```sh
work=$(mktemp -d "${TMPDIR:-/tmp}/appimagectl-demo.XXXXXXXX")
.venv/bin/python scripts/make_demo_env.py "$work/demo"
env -u WAYLAND_DISPLAY xvfb-run -a -s '-screen 0 1440x1040x24' \
  dbus-run-session -- .venv/bin/python scripts/shot_gui.py \
  "$work/demo" "$work/screenshots" --exercise
```

The script outputs `appimagectl-main.png`, `appimagectl-install.png`,
`appimagectl-recovery.png` and `appimagectl-update.png`, then prints separate
PASS lines for the update and install interactions. The fixtures are fictional
but the metadata inspection and mutations are real. Read the pixels before
copying the PNGs into `docs/screenshots/`: reject personal paths, broken
layouts, empty frames and the wrong dialog state. Never use real home data or
hand-edit a release screenshot.

## Release

[Verify and build](https://github.com/0xharryriddle/appimagectl/actions/workflows/ci.yml)
runs the isolated CLI gate across supported Python versions, the native GTK
smoke on Ubuntu 24.04, and builds the wheel and source distribution. It installs
both packages into separate clean virtual environments, checks package metadata
and uploads them with `SHA256SUMS`. The tagged build checks that the tag equals
the package version. Maintainers publish the assets from that green run; the
workflow does not publish on its own. Never replace a published tag or asset
with different bytes; cut a follow-up release if a shipped build is faulty.

See [architecture and limits](docs/architecture.md) for the mutation model and
[SECURITY.md](SECURITY.md) for private reporting.
