"""XDG paths and constants. Every path is resolved once, here."""

from __future__ import annotations

import os
import re
from pathlib import Path

APP_NAME = "appimagectl"

_APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Marker keys written into managed .desktop files. Uninstall refuses to touch
# any .desktop file that does not carry MANAGED_KEY, so we can never delete a
# launcher created by a distro package or by the user.
MANAGED_KEY = "X-AppImageCtl-Managed"
MANAGED_VALUE = "true"
APP_ID_KEY = "X-AppImageCtl-Id"
SHA_KEY = "X-AppImageCtl-Sha256"
VERSION_KEY = "X-AppImageCtl-Version"


def validate_app_id(app_id: str) -> str:
    """Return a safe app_id or raise ValueError.

    app_id is used as a filename stem for manifests and desktop entries, so a
    path or a dot-only component must never reach Path /.
    """
    if not isinstance(app_id, str) or not _APP_ID_RE.fullmatch(app_id):
        raise ValueError(f"invalid app_id {app_id!r}: use 1-128 letters, digits, '.', '_' or '-'")
    return app_id


def unique_destination(directory: Path, name: str, *, reserved: set[Path] | None = None) -> Path:
    """Return a non-existing path in directory without changing the extension.

    Used for trash moves so an existing trashed file is never unlinked or
    overwritten. Keeping the final suffix means a renamed AppImage still shows
    up in ``trash list``.
    """
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise OSError(f"trash destination {directory} is not a real directory")
    reserved = reserved or set()
    candidate = directory / name
    if candidate not in reserved and not candidate.exists() and not candidate.is_symlink():
        return candidate
    lower = name.lower()
    if lower.endswith(".appimage"):
        stem, suffix = name[:-9], name[-9:]
    else:
        base = Path(name)
        stem, suffix = base.stem, base.suffix
    for i in range(1, 10_000):
        candidate = directory / f"{stem}-{i}{suffix}"
        if candidate not in reserved and not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise OSError(f"cannot find a free trash name for {name} in {directory}")


def _env_path(var: str, default: Path) -> Path:
    raw = os.environ.get(var)
    if not raw:
        return default
    path = Path(raw).expanduser()
    return (
        path.absolute() if var == "APPIMAGECTL_STORE" else (path if path.is_absolute() else default)
    )


HOME = Path.home()
XDG_DATA_HOME = _env_path("XDG_DATA_HOME", HOME / ".local" / "share")
XDG_CONFIG_HOME = _env_path("XDG_CONFIG_HOME", HOME / ".config")
XDG_CACHE_HOME = _env_path("XDG_CACHE_HOME", HOME / ".cache")
XDG_STATE_HOME = _env_path("XDG_STATE_HOME", HOME / ".local" / "state")

APPLICATIONS_DIR = XDG_DATA_HOME / "applications"
ICONS_DIR = XDG_DATA_HOME / "icons" / "hicolor"
MIMEAPPS = XDG_CONFIG_HOME / "mimeapps.list"

# Where integrated AppImage binaries live.
STORE_DIR = _env_path("APPIMAGECTL_STORE", HOME / "Applications")

# Our own state: one manifest per installed app, listing every file we created.
STATE_DIR = XDG_DATA_HOME / APP_NAME
MANIFEST_DIR = STATE_DIR / "apps"
TRASH_DIR = STATE_DIR / "trash"

ICON_SIZES = (16, 22, 24, 32, 48, 64, 128, 256, 512, 1024)


def ensure_dirs() -> None:
    for d in (APPLICATIONS_DIR, ICONS_DIR, STORE_DIR, MANIFEST_DIR):
        d.mkdir(parents=True, exist_ok=True)
