"""Maintenance operations: data cleanup, trash management, integrity verify.

Every destructive step obeys the project rule: nothing is hard-deleted while it
could be restored. `clean` MOVES app data into our trash dir; `trash empty` is
the only place real deletion happens, and even it requires --yes.

Data-dir discovery deliberately uses name variants (exact Name=, lowercased,
app_id) so both `~/.config/ZCode` and `~/.zcode` style apps are found, but only
under the user-writable XDG dirs - never system paths.
"""

from __future__ import annotations

import contextlib
import shutil
from pathlib import Path

from . import desktop as dsk
from .appimage import NotAnAppImage, read_magic, sha256_file
from .core import OperationError, _regular, _require, human_size, mutation
from .fileops import Rollback, move_binary, present
from .manifest import Manifest
from .paths import (
    APPLICATIONS_DIR,
    HOME,
    ICONS_DIR,
    MANIFEST_DIR,
    STATE_DIR,
    STORE_DIR,
    TRASH_DIR,
    XDG_CACHE_HOME,
    XDG_CONFIG_HOME,
    XDG_DATA_HOME,
    XDG_STATE_HOME,
    unique_destination,
    validate_app_id,
)

# Where clean() parks moved app data. Kept separate from binary trash so
# `trash list` never mixes 180 MB binaries with user data.
DATA_TRASH = TRASH_DIR / "data"

CANDIDATE_KINDS = ()  # kinds are derived from the dir tree, not this constant


def _check_app_id(app_id: str) -> str:
    try:
        return validate_app_id(app_id)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc


def _name_variants(manifest: Manifest) -> set[str]:
    out = {manifest.app_id.replace("-", "").replace("_", "")}
    if manifest.name:
        out.add(manifest.name)
        out.add(manifest.name.lower())
    out.add(manifest.app_id)
    return {v for v in out if v}


def _dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        if p.is_file() and not p.is_symlink():
            with contextlib.suppress(OSError):
                total += p.stat().st_size
    return total


def _entry_size(path: Path) -> int:
    if path.is_symlink():
        with contextlib.suppress(OSError):
            return path.lstat().st_size
        return 0
    if path.is_dir():
        return _dir_size(path)
    with contextlib.suppress(OSError):
        return path.stat().st_size
    return 0


def _protected_roots() -> set[Path]:
    return {
        p.resolve(strict=False)
        for p in (
            HOME,
            XDG_CONFIG_HOME,
            XDG_CACHE_HOME,
            XDG_DATA_HOME,
            XDG_STATE_HOME,
            STORE_DIR,
            APPLICATIONS_DIR,
            ICONS_DIR,
            STATE_DIR,
            MANIFEST_DIR,
            TRASH_DIR,
        )
    }


def _is_protected_candidate(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    for protected in _protected_roots():
        if resolved == protected or protected.is_relative_to(resolved):
            return True
    return False


def data_candidates(app_id: str) -> list[dict]:
    """Enumerate plausible user-data locations for an app. Read-only.

    Returns entries with kind/path/exists/size so callers can show a plan and
    let the user (or --yes) decide. Nothing here is ever touched.
    """
    app_id = _check_app_id(app_id)
    manifest = Manifest.load(app_id)
    if manifest is None:
        raise OperationError(f"unknown app_id '{app_id}'")

    roots = (
        (XDG_CONFIG_HOME, "config"),
        (XDG_CACHE_HOME, "cache"),
        (XDG_DATA_HOME, "data"),
        (XDG_STATE_HOME, "state"),
    )
    seen: set[Path] = set()
    candidates: list[dict] = []
    for variant in sorted(_name_variants(manifest), key=len, reverse=True):
        if not variant or any(char in variant for char in "/\\\x00") or variant in {".", ".."}:
            continue
        for root, kind in roots:
            p = root / variant
            if p in seen or p.is_symlink() or not p.is_dir() or _is_protected_candidate(p):
                continue
            seen.add(p)
            size = _entry_size(p)
            candidates.append(
                {
                    "kind": kind,
                    "path": str(p),
                    "exists": True,
                    "size_bytes": size,
                    "size_human": human_size(size),
                }
            )
        d = HOME / f".{variant}"
        if d in seen or d.is_symlink() or not d.is_dir() or _is_protected_candidate(d):
            continue
        seen.add(d)
        size = _entry_size(d)
        candidates.append(
            {
                "kind": "dot",
                "path": str(d),
                "exists": True,
                "size_bytes": size,
                "size_human": human_size(size),
            }
        )
    return candidates


def _running_pids(manifest: Manifest) -> list[int]:
    """Find processes whose command line contains the app binary's basename."""
    base = Path(manifest.appimage_path).stem.lower().split("-")[0]
    pids: list[int] = []
    try:
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmd = (proc / "cmdline").read_bytes().split(b"\x00")
            except OSError:
                continue
            text = " ".join(c.decode(errors="ignore") for c in cmd).lower()
            if base in text and "appimagectl" not in text:
                pids.append(int(proc.name))
    except OSError:
        pass
    return pids


def op_clean(
    app_id: str, *, yes: bool = False, dry_run: bool = False, expected_plan: list | None = None
) -> dict:
    return _clean(app_id, dry_run=dry_run or not yes, expected_plan=expected_plan)


@mutation
def _clean(app_id: str, *, dry_run: bool = True, expected_plan: list | None = None) -> dict:
    """Move an app's user data (config/cache/data/state/dotdirs) to our trash.

    Refuses without --yes (uninstall also refuses without confirmation). Data
    is MOVED, never unlinked, so a mistaken clean is recoverable via
    `trash list` + manual restore.
    """
    app_id = _check_app_id(app_id)
    manifest = Manifest.load(app_id)
    if manifest is None:
        raise OperationError(f"unknown app_id '{app_id}'")

    candidates = data_candidates(app_id)
    dest_dir = DATA_TRASH / app_id
    _safe_trash_path(dest_dir)
    occupied: set[Path] = set()
    plan = []
    for item in candidates:
        dest = unique_destination(dest_dir, Path(item["path"]).name, reserved=occupied)
        occupied.add(dest)
        plan.append({**item, "to": str(dest)})
    if expected_plan is not None and plan != expected_plan:
        raise OperationError("data locations changed after preview; review a new plan")
    pids = _running_pids(manifest)
    base = {
        "ok": True,
        "action": "clean",
        "app_id": app_id,
        "found": len(plan),
        "running_pids": pids,
    }
    if dry_run:
        return {**base, "dry_run": True, "plan": plan}
    moved = []
    if plan:
        dest_dir.mkdir(parents=True, exist_ok=True)
    with Rollback() as rollback:
        for item in plan:
            src, dest = Path(item["path"]), Path(item["to"])
            shutil.move(str(src), str(dest))
            rollback.remember(shutil.move, str(dest), str(src))
            moved.append(
                {
                    "from": str(src),
                    "to": str(dest),
                    "kind": item["kind"],
                    "size_human": item["size_human"],
                }
            )
    return {**base, "moved_to_trash": moved}


def op_verify(app_id: str) -> dict:
    """Compare bytes, launcher target and provenance; report unavailable shell checks."""
    manifest = _require(app_id)
    binary, desktop = Path(manifest.appimage_path), Path(manifest.desktop_file)
    binary_present = binary.is_file() and not binary.is_symlink()
    missing_icons = [
        p for p in manifest.icon_files if not Path(p).is_file() or Path(p).is_symlink()
    ]
    checks = [
        {
            "check": "binary_sha256",
            "ok": binary_present and sha256_file(binary) == manifest.sha256,
            "missing": not binary_present,
        },
        {"check": "desktop_managed", "ok": dsk.is_managed(desktop)},
        {
            "check": "desktop_target_and_provenance",
            "ok": desktop == dsk.desktop_path_for(app_id)
            and dsk.launcher_matches(desktop, manifest),
        },
        {"check": "icons", "ok": not missing_icons, "missing": missing_icons or None},
        {"check": "shell_registration", "ok": dsk.registered_in_shell(app_id)},
    ]
    return {
        "ok": all(c["ok"] is not False for c in checks),
        "action": "verify",
        "app_id": app_id,
        "checks": checks,
        "missing": manifest.missing_files(),
    }


def op_scan(dirs: list[str] | None = None) -> dict:
    """Find AppImage files under the given directories (recursive, sizes only).

    Defaults to the *small, likely* locations so nothing outside ~/Applications
    is silently missed without paying for a full-home walk: Downloads, Desktop,
    and ~/.local/bin. Pass a directory explicitly (e.g. `appimagectl scan ~`)
    for a whole-tree sweep.
    """
    roots = dirs or [
        str(Path.home() / "Downloads"),
        str(Path.home() / "Desktop"),
        str(Path.home() / ".local" / "bin"),
    ]
    found: list[dict] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for raw in roots:
        d = Path(raw).expanduser()
        if not d.is_dir():
            continue
        candidates = sorted(d.rglob("*.AppImage")) + sorted(d.rglob("*.appimage"))
        for p in candidates:
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            if not p.is_file():
                continue
            try:
                read_magic(p)
                size = p.stat().st_size
            except NotAnAppImage:
                skipped.append(key)
                continue
            except OSError:
                skipped.append(key)
                continue
            found.append(
                {
                    "path": key,
                    "name": p.name,
                    "size_bytes": size,
                    "size_human": human_size(size),
                }
            )
    return {"ok": True, "action": "scan", "found": found, "skipped": skipped}


def _safe_trash_path(path: Path) -> None:
    if any(
        p.is_symlink() or (p.exists() and not p.is_dir())
        for p in (TRASH_DIR, *path.parents)
        if p.is_relative_to(TRASH_DIR)
    ):
        raise OperationError("trash directory contains a symlink or non-directory; refusing")
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise OperationError("trash directory is not a real directory; refusing")


def _trash_entries() -> dict:
    """Enumerate the exact entries trash-empty may remove. Read-only."""
    _safe_trash_path(TRASH_DIR)
    binaries: list[dict] = []
    data_dirs: list[dict] = []
    other_entries: list[dict] = []
    if not TRASH_DIR.is_dir():
        return {
            "binaries": binaries,
            "data_dirs": data_dirs,
            "other_entries": other_entries,
        }
    for p in sorted(TRASH_DIR.iterdir()):
        if p.name == "data":
            continue
        is_binary = not p.is_symlink() and p.is_file() and p.name.lower().endswith(".appimage")
        if is_binary:
            binaries.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "size_human": human_size(p.stat().st_size),
                }
            )
        else:
            other_entries.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "kind": "symlink" if p.is_symlink() else ("dir" if p.is_dir() else "file"),
                    "size_human": human_size(_entry_size(p)),
                }
            )
    data_root = TRASH_DIR / "data"
    if data_root.is_symlink():
        other_entries.append(
            {
                "name": "data",
                "path": str(data_root),
                "kind": "symlink",
                "size_human": human_size(_entry_size(data_root)),
            }
        )
    elif data_root.is_file():
        other_entries.append(
            {
                "name": "data",
                "path": str(data_root),
                "kind": "file",
                "size_human": human_size(_entry_size(data_root)),
            }
        )
    elif data_root.is_dir():
        for app in sorted(data_root.iterdir()):
            if app.is_dir() and not app.is_symlink():
                data_dirs.append(
                    {
                        "app_id": app.name,
                        "path": str(app),
                        "size_human": human_size(_dir_size(app)),
                    }
                )
            else:
                other_entries.append(
                    {
                        "name": app.name,
                        "path": str(app),
                        "kind": "symlink" if app.is_symlink() else "file",
                        "size_human": human_size(_entry_size(app)),
                    }
                )
    return {
        "binaries": binaries,
        "data_dirs": data_dirs,
        "other_entries": other_entries,
    }


def op_trash_list() -> dict:
    entries = _trash_entries()
    return {
        "ok": True,
        "action": "trash-list",
        "binaries": entries["binaries"],
        "data_dirs": entries["data_dirs"],
        "other_entries": entries["other_entries"],
        "binaries_total": len(entries["binaries"]),
        "data_total": len(entries["data_dirs"]),
    }


@mutation
def op_trash_restore(name: str, *, dry_run: bool = False) -> dict:
    """Move a trashed binary back to the store. Refuses on name collision so a
    restore can never silently overwrite a newer install."""
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or Path(name).name != name
    ):
        raise OperationError("trash restore expects a single file name (no path separators)")
    _safe_trash_path(TRASH_DIR)
    src = TRASH_DIR / name
    if src.is_symlink():
        raise OperationError(f"trashed entry '{name}' is a symlink; refusing to restore")
    if not src.is_file():
        raise OperationError(f"no trashed binary named '{name}'")
    try:
        read_magic(src)
    except NotAnAppImage as exc:
        raise OperationError(f"trashed file '{name}' is not an AppImage: {exc}") from exc
    except OSError as exc:
        raise OperationError(f"cannot read trashed file '{name}': {exc}") from exc
    dest = STORE_DIR / name
    if present(dest):
        raise OperationError(f"{dest} already exists; refusing to overwrite")
    _regular(dest, STORE_DIR)
    base = {"ok": True, "action": "trash-restore", "name": name}
    if dry_run:
        return {**base, "dry_run": True, "plan": {"from": str(src), "to": str(dest)}}
    sha = sha256_file(src)
    with Rollback() as rollback:
        move_binary(src, dest, sha)
        rollback.remember(move_binary, dest, src, sha)
        dest.chmod(dest.stat().st_mode | 0o111)
    return {**base, "restored_to": str(dest), "size_human": human_size(dest.stat().st_size)}


def op_trash_empty(yes: bool = False, *, dry_run: bool = False, preview=None) -> dict:
    return _empty_trash(dry_run=dry_run or not yes, preview=preview)


@mutation
def _empty_trash(*, dry_run: bool, preview) -> dict:
    entries = _trash_entries()
    if dry_run:
        return {
            "ok": True,
            "action": "trash-empty",
            "dry_run": True,
            "binaries": entries["binaries"],
            "data_dirs": entries["data_dirs"],
            "other_entries": entries["other_entries"],
            "note": "add --yes to permanently delete",
        }
    if preview is not None:
        preview(entries)
    removed: list[str] = []
    for item in entries["binaries"]:
        p = Path(item["path"])
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
            removed.append(str(p))
    for item in entries["data_dirs"]:
        p = Path(item["path"])
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
            removed.append(str(p))
    for item in entries["other_entries"]:
        p = Path(item["path"])
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
            removed.append(str(p))
        elif p.is_dir():
            shutil.rmtree(p)
            removed.append(str(p))
    data_root = TRASH_DIR / "data"
    if data_root.is_dir() and not data_root.is_symlink():
        with contextlib.suppress(OSError):
            data_root.rmdir()  # only succeeds when empty
    return {
        "ok": True,
        "action": "trash-empty",
        "permanently_deleted": removed,
    }
