"""Shared install, replacement, recovery and inventory operations for CLI/GUI."""

from __future__ import annotations

import functools
import os
import platform
import re
import shutil
import stat
import tempfile
from pathlib import Path

from . import desktop as dsk
from .appimage import (
    AppImageInfo,
    NotAnAppImage,
    elf_machine,
    extract_icons,
    inspect,
    read_magic,
    sha256_file,
)
from .fileops import Rollback, move_binary, present, writer
from .manifest import SCHEMA_VERSION, Manifest, now_iso
from .paths import (
    APPLICATIONS_DIR,
    ICONS_DIR,
    MANIFEST_DIR,
    STORE_DIR,
    TRASH_DIR,
    unique_destination,
    validate_app_id,
)
from .update_source import GitHubUpdateSource, source_from_manifest, source_from_metadata


class OperationError(Exception):
    """A refusal or failure with a message meant for the user."""


def mutation(fn):
    """One writer across cooperating CLI and GUI instances; normalize I/O errors."""

    @functools.wraps(fn)
    def dispatch(*args, **kwargs):
        try:
            with writer(kwargs.get("dry_run", False)):
                return fn(*args, **kwargs)
        except BlockingIOError as exc:
            raise OperationError("another appimagectl mutation is in progress") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise OperationError(str(exc)) from exc

    return dispatch


def _check_app_id(app_id: str) -> str:
    try:
        return validate_app_id(app_id)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc


def _regular(path: Path, root: Path | None = None) -> bool:
    """Refuse symlinked/nonregular files and paths escaping the configured root."""
    if root is not None and not path.resolve(strict=False).is_relative_to(root.resolve()):
        raise OperationError(f"{path} is outside {root}; refusing")
    if not present(path):
        return False
    if path.is_symlink() or not path.is_file():
        raise OperationError(f"{path} is not a regular, non-symlink file; refusing")
    return True


def _load(app_id: str) -> Manifest | None:
    _check_app_id(app_id)
    path = Manifest.path_for(app_id)
    manifest = Manifest.load(app_id)
    if manifest is None and present(path):
        raise OperationError(f"invalid manifest for '{app_id}'; refusing to overwrite it")
    return manifest


def _require(app_id: str) -> Manifest:
    manifest = _load(app_id)
    if manifest is None:
        raise OperationError(f"unknown app_id '{app_id}'")
    return manifest


def _owned_paths(manifest: Manifest) -> list[Path]:
    desktop = dsk.desktop_path_for(manifest.app_id)
    if Path(manifest.desktop_file) != desktop:
        raise OperationError("manifest desktop_file does not match expected launcher; refusing")
    if _regular(desktop, APPLICATIONS_DIR):
        if not dsk.is_managed(desktop):
            raise OperationError(
                f"{desktop} lost its managed marker; refusing. "
                f"Use 'appimagectl adopt {manifest.app_id} --dry-run' to check recovery."
            )
        if not dsk.launcher_matches(desktop, manifest, check_sha=False):
            raise OperationError("launcher disagrees with the manifest (Exec or app ID); refusing")
    result = [desktop]
    shared = {
        Path(icon).resolve()
        for other in Manifest.all()
        if other.app_id != manifest.app_id
        for icon in other.icon_files
    }
    for raw in manifest.icon_files:
        path = Path(raw)
        _regular(path, ICONS_DIR)
        if path.resolve() in shared:
            raise OperationError(f"icon is recorded by another app: {path}; refusing")
        if path.suffix.lower() not in {".png", ".svg", ".xpm"} or path.parent.name != "apps":
            raise OperationError(f"manifest contains a non-theme icon path {path}; refusing")
        result.append(path)
    return list(dict.fromkeys(result))


def _owned_binary(manifest: Manifest) -> tuple[Path, bool]:
    binary = Path(manifest.appimage_path)
    exists = _regular(binary)
    if exists:
        try:
            read_magic(binary)
        except NotAnAppImage as exc:
            raise OperationError(f"recorded binary is not an AppImage: {exc}") from exc
        if sha256_file(binary) != manifest.sha256:
            raise OperationError(
                f"{binary} no longer matches the recorded hash; "
                "use an explicit replacement file to reconcile it"
            )
    return binary, exists


def _check_binary_owner(path: Path, app_id: str) -> None:
    for other in Manifest.all():
        if other.app_id != app_id and Path(other.appimage_path).resolve() == path.resolve():
            raise OperationError(f"{path} is already recorded by '{other.app_id}'")


def _store_target(name: str) -> Path:
    if not name or name in {".", ".."} or any(c in name for c in "/\\\r\n\x00"):
        raise OperationError("invalid target filename")
    target = STORE_DIR / name
    # GIO looks up the executable before expanding Exec field codes.
    if "%" in str(target):
        raise OperationError("percent in installed executable path; rename the file or store")
    return target


def _replacement_trash(
    old: Path, target: Path, old_sha: str, new_sha: str, *, source: Path | None = None
) -> Path | None:
    """Keep the previous binary unless it is absent or the install reuses it."""
    if not old.is_file():
        return None
    current = old.resolve()
    if current == source or (current == target.resolve() and old_sha == new_sha):
        return None
    return unique_destination(TRASH_DIR, old.name)


def _check_replacement_identity(
    info: AppImageInfo,
    previous: Manifest,
    old_source: GitHubUpdateSource | None,
    new_source: GitHubUpdateSource | None,
) -> None:
    if old_source and new_source and old_source.publisher != new_source.publisher:
        raise OperationError("replacement declares a different publisher; refusing")
    old_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", previous.name).lower().strip("._-")
    if (
        info.slug not in {previous.app_id, old_slug}
        and info.display_name.casefold() != previous.name.casefold()
    ):
        raise OperationError(f"replacement identity does not match '{previous.app_id}'")


def human_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if val < 1024 or unit == "GiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{val:.1f} GiB"


def _info_dict(info: AppImageInfo) -> dict:
    return {
        "path": str(info.path),
        "name": info.display_name,
        "app_id": info.slug,
        "size_bytes": info.size_bytes,
        "size_human": human_size(info.size_bytes),
        "appimage_type": info.appimage_type,
        "sha256": info.sha256,
        "executable": info.is_executable,
        "runtime_version": info.runtime_version,
        "internal_version": info.desktop.version,
        "comment": info.desktop.comment,
        "categories": info.desktop.categories,
        "mime_types": info.desktop.mime_types,
        "startup_wm_class": info.desktop.startup_wm_class,
        "icon_name": info.desktop.icon,
        "icon_files_in_payload": info.icon_files,
        "update_information": info.update_information,
        "update_source": info.update_source,
        "updatable": bool(info.update_information or info.update_source),
        "metadata_available": info.metadata_available,
        "metadata_note": info.metadata_note,
    }


def _inspect_appimage(path: str | Path, *, deep: bool = True) -> AppImageInfo:
    raw = Path(path).expanduser()
    try:
        source = raw.resolve()
    except (OSError, RuntimeError) as exc:
        raise OperationError(f"invalid AppImage path {raw}: {exc}") from exc
    if not source.is_file():
        if source.exists():
            raise OperationError(f"not a regular file: {source}")
        if raw.is_symlink():
            raise OperationError(f"invalid AppImage path {raw}: broken or cyclic symlink")
        raise OperationError(f"file not found: {source}")
    try:
        return inspect(source, deep=deep)
    except NotAnAppImage as exc:
        raise OperationError(str(exc)) from exc
    except (OSError, UnicodeError) as exc:
        raise OperationError(f"failed to inspect AppImage {source}: {exc}") from exc


def op_inspect(path: str | Path, *, deep: bool = True) -> dict:
    return {"ok": True, "action": "inspect", "app": _info_dict(_inspect_appimage(path, deep=deep))}


def _integration(
    info: AppImageInfo,
    aid: str,
    previous: Manifest | None,
    *,
    dry_run: bool,
    extra_args: str = "",
    keep_source: bool = True,
    expected_sha: str | None = None,
    source_path: str | None = None,
    preserve_icons: bool = False,
    expected_plan: dict | None = None,
    reconcile_previous: bool = False,
) -> dict:
    """Stage, validate, then commit an install or replacement through one path.

    The caller holds the writer lock for mutations. No user data is touched.
    Each integration file has an ordinary-exception rollback step; a retained
    binary or an explicit replacement can recover an interrupted operation.
    """
    src = info.path
    sha = info.sha256
    if sha is None or (expected_sha is not None and sha != expected_sha):
        raise OperationError("source SHA-256 does not match the expected digest")
    target = _store_target(src.name)
    target_exists = _regular(target, STORE_DIR)
    _check_binary_owner(target, aid)
    launcher = dsk.desktop_path_for(aid)
    launcher_exists = _regular(launcher, APPLICATIONS_DIR)
    if launcher_exists and not dsk.is_managed(launcher):
        raise OperationError(f"{launcher} is NOT managed; refusing to overwrite a foreign launcher")
    old = Path(previous.appimage_path) if previous else None
    old_exists = old is not None and _regular(old)
    # Inspection resolves symlinks. Compare directory entries through the same
    # view, but keep configured paths in the plan, launcher and manifest.
    old_resolved = old.resolve() if old is not None else None
    target_resolved = target.resolve()
    in_place = target_resolved == src
    replaces_old = target_resolved == old_resolved
    new_source = source_from_metadata(info.update_information, info.update_source)
    old_source = None
    old_move_sha = previous.sha256 if previous else ""
    if previous:
        previous_paths = _owned_paths(previous)
        old_source = source_from_manifest(previous)
        _check_replacement_identity(info, previous, old_source, new_source)
        if old is not None:
            _check_binary_owner(old, aid)
        if old_exists and old_resolved != src:
            if reconcile_previous:
                old_move_sha = sha256_file(old)
            else:
                _owned_binary(previous)
    else:
        previous_paths = []
        if launcher_exists:
            raise OperationError("manifest missing for managed launcher; adopt it first")

    if target_exists and not in_place and not replaces_old:
        raise OperationError(f"{target} already exists and is not this app's binary; refusing")
    if old_exists and old_resolved == src and not in_place:
        raise OperationError("replacement source is the current binary but has a different target")
    known_machine = {
        "x86_64": 62,
        "amd64": 62,
        "aarch64": 183,
        "arm64": 183,
        "i686": 3,
        "armv7l": 40,
    }.get(platform.machine().lower())
    machine = elf_machine(src)
    if known_machine is not None and machine != known_machine:
        raise OperationError("AppImage ELF architecture does not match this machine")

    trash = (
        _replacement_trash(old, target, old_move_sha, sha, source=src)
        if previous and old is not None
        else None
    )
    if old_resolved is not None and launcher_exists:
        with launcher.open(encoding="utf-8", newline="") as stream:
            initial_text = stream.read()
        text = dsk.update_managed_desktop(
            initial_text, aid, target, sha, info.desktop.version, previous_binary=old_resolved
        )
    else:
        text = dsk.render_desktop(info, aid, target, extra_args=extra_args)

    update_info, update_meta = info.update_information, info.update_source
    if feed := new_source or old_source:
        update_info, update_meta = feed.manifest_fields()
    manifest_path = Manifest.path_for(aid)
    with tempfile.TemporaryDirectory(prefix="appimagectl-integration-") as td:
        tmp = Path(td)
        icons = (
            {} if preserve_icons else extract_icons(src, tmp / "icons", icon_name=info.desktop.icon)
        )
        icon_map = dsk.icon_targets(icons, aid)
        owned_icons = set(previous_paths[1:])
        # A repository update does not change icons; a local replacement can refresh them.
        final_icons = sorted(icon_map or owned_icons)
        stale_icons = sorted(owned_icons - set(final_icons))
        for icon in icon_map:
            if _regular(icon, ICONS_DIR) and icon not in owned_icons:
                raise OperationError(f"{icon} is not recorded by this app; refusing to overwrite")
        probe = tmp / f"{aid}.desktop"
        probe.write_text(text, encoding="utf-8")
        valid, validator_note = dsk.validate_desktop(probe)
        if not valid:
            raise OperationError(f"generated .desktop failed validation: {validator_note}")
        source_trash = (
            unique_destination(TRASH_DIR, src.name) if not keep_source and not in_place else None
        )
        if source_trash is not None and source_trash == trash:
            raise OperationError("source trash destination collides with the old binary")
        if source_trash is not None:
            _check_binary_owner(src, aid)
        plan = {
            "copy": {"from": str(src), "to": str(target)},
            "reuse_in_place": in_place or (target_exists and trash is None),
            "desktop_file": str(launcher),
            "icons": [str(p) for p in icon_map],
            "kept_icons": [str(p) for p in final_icons if p not in icon_map],
            "remove_icons": [str(p) for p in stale_icons],
            "manifest": str(manifest_path),
            "trash_old": str(trash) if trash else None,
            "trash_source": str(source_trash) if source_trash else None,
            "from_version": previous.version if previous else None,
            "to_version": info.desktop.version,
        }
        base = {
            "ok": True,
            "action": "update" if previous else "install",
            "app_id": aid,
            "app": _info_dict(info),
        }
        if dry_run:
            return {
                **base,
                "dry_run": True,
                "plan": plan,
                "prior_sha256": previous.sha256 if previous else None,
            }
        if expected_plan is not None and expected_plan != plan:
            raise OperationError("files or destinations changed after preview; review a new plan")

        STORE_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=STORE_DIR, prefix=".appimagectl-stage-") as stage:
            staged = Path(stage) / "binary"
            reuse = plan["reuse_in_place"]
            if not reuse:
                shutil.copyfile(src, staged)
                staged.chmod(0o755)
                if sha256_file(staged) != sha:
                    raise OperationError("copy verification failed; no installed binary changed")
            elif sha256_file(target) != sha:
                raise OperationError("source changed during install; refusing")
            with Rollback() as rollback:
                rollback.snapshot(manifest_path)
                rollback.snapshot(launcher)
                for icon in set(icon_map) | set(stale_icons):
                    rollback.snapshot(icon)
                if trash is not None and old is not None and previous is not None:
                    move_binary(old, trash, old_move_sha)
                    rollback.remember(move_binary, trash, old, old_move_sha)
                if not reuse:
                    os.link(staged, target)
                    rollback.remember(target.unlink)
                else:
                    rollback.remember(target.chmod, stat.S_IMODE(target.stat().st_mode))
                    target.chmod(target.stat().st_mode | 0o111)
                if sha256_file(target) != sha:
                    raise OperationError("installed binary failed SHA-256 verification")
                dsk.install_icons(icons, aid)
                dsk.write_desktop(text, aid)
                for icon in stale_icons:
                    icon.unlink(missing_ok=True)
                manifest = Manifest(
                    SCHEMA_VERSION,
                    aid,
                    info.display_name,
                    str(target),
                    sha,
                    info.desktop.version,
                    now_iso(),
                    str(launcher),
                    [str(p) for p in sorted(final_icons)],
                    previous.mime_types
                    if previous and launcher_exists
                    else info.desktop.mime_types,
                    source_path or str(src),
                    update_info,
                    update_meta,
                )
                manifest.save()
                if source_trash is not None:
                    move_binary(src, source_trash, sha)
                    rollback.remember(move_binary, source_trash, src, sha)
    notes = dsk.refresh_caches()
    warnings = [] if final_icons else ["no icons found in payload"]
    if info.metadata_note:
        warnings.append(info.metadata_note)
    return {
        **base,
        "binary": str(target),
        "desktop_file": str(launcher),
        "sha256": sha,
        "installed": {
            "binary": str(target),
            "desktop_file": str(launcher),
            "icons": [str(p) for p in sorted(final_icons)],
            "icon_count": len(final_icons),
            "manifest": str(manifest_path),
            "sha256_verified": True,
        },
        "old_binary_trashed": str(trash) if trash else None,
        "source_trashed": str(source_trash) if source_trash else None,
        "from_version": previous.version if previous else None,
        "to_version": info.desktop.version,
        "validator": validator_note,
        "registered_in_shell": dsk.registered_in_shell(aid),
        "notes": notes,
        "warnings": warnings,
    }


@mutation
def op_install(
    path: str | Path,
    *,
    app_id: str | None = None,
    extra_args: str = "",
    keep_source: bool = True,
    force: bool = False,
    dry_run: bool = False,
    expected_sha: str | None = None,
    expected_plan: dict | None = None,
) -> dict:
    info = _inspect_appimage(path)
    aid = _check_app_id(app_id if app_id is not None else info.slug)
    existing = _load(aid)
    if existing and not force:
        raise OperationError(f"app_id '{aid}' already installed; use update --from-file or --force")
    result = _integration(
        info,
        aid,
        existing,
        dry_run=dry_run,
        extra_args=extra_args,
        keep_source=keep_source,
        expected_sha=expected_sha,
        expected_plan=expected_plan,
    )
    return {**result, "action": "install"}


@mutation
def op_replace(
    app_id: str,
    path: str | Path,
    *,
    dry_run: bool = False,
    expected_sha: str | None = None,
    expected_plan: dict | None = None,
    prior_sha256: str | None = None,
) -> dict:
    """Explicitly reconcile a missing/renamed or upgraded managed AppImage."""
    manifest = _require(app_id)
    if prior_sha256 is not None and manifest.sha256 != prior_sha256:
        raise OperationError("installation changed after preview; review a new plan")
    return _integration(
        _inspect_appimage(path),
        app_id,
        manifest,
        dry_run=dry_run,
        expected_sha=expected_sha,
        expected_plan=expected_plan,
        reconcile_previous=True,
    )


@mutation
def op_uninstall(app_id: str, *, dry_run: bool = False, expected_plan: dict | None = None) -> dict:
    manifest = _load(app_id)
    if manifest is None:
        if dsk.is_managed(dsk.desktop_path_for(app_id)):
            raise OperationError(f"manifest missing for '{app_id}'; adopt it first")
        raise OperationError(f"no manifest for '{app_id}'; refusing to guess which files to delete")
    paths = _owned_paths(manifest)
    binary, exists = _owned_binary(manifest)
    _check_binary_owner(binary, app_id)
    trash = unique_destination(TRASH_DIR, binary.name) if exists else None
    plan = {
        "delete": [str(p) for p in paths],
        "trash": {"from": str(binary), "to": str(trash) if trash else None},
        "manifest": str(Manifest.path_for(app_id)),
    }
    plan["sha256"] = manifest.sha256
    if expected_plan is not None and plan != expected_plan:
        raise OperationError("installation changed after preview; review a new plan")
    base = {"ok": True, "action": "uninstall", "app_id": app_id}
    if dry_run:
        return {**base, "dry_run": True, "plan": plan}
    removed, skipped = [], []
    with Rollback() as rollback:
        if trash is not None:
            move_binary(binary, trash, manifest.sha256)
            rollback.remember(move_binary, trash, binary, manifest.sha256)
        for path in paths:
            if path.is_file():
                rollback.snapshot(path)
                path.unlink()
                removed.append(str(path))
            else:
                skipped.append(str(path))
        rollback.snapshot(Manifest.path_for(app_id))
        manifest.delete()
    return {
        **base,
        "removed": removed,
        "already_absent": skipped,
        "trashed_binary": str(trash) if trash else None,
        "notes": dsk.refresh_caches(),
        "still_registered_in_shell": dsk.registered_in_shell(app_id),
    }


@mutation
def op_adopt(app_id: str, binary: str | Path | None = None, *, dry_run: bool = False) -> dict:
    """Explicitly claim a manual launcher or restore its marker against an intact manifest."""
    aid = _check_app_id(app_id)
    launcher = dsk.desktop_path_for(aid)
    if launcher.is_symlink():
        raise OperationError(f"{launcher} is a symlink; refusing to adopt")
    if not _regular(launcher, APPLICATIONS_DIR):
        raise OperationError(f"no desktop entry at {launcher}; use 'install' instead of 'adopt'")
    previous = _load(aid)
    if dsk.is_managed(launcher) and previous:
        raise OperationError(f"'{aid}' is already managed by appimagectl")
    exec_path = dsk.launcher_binary(launcher)
    if exec_path is None:
        raise OperationError(f"{launcher} has no unambiguous absolute AppImage Exec=; refusing")
    if previous:
        if launcher != Path(previous.desktop_file):
            raise OperationError("manifest desktop_file does not match; refusing launcher recovery")
        if exec_path != Path(previous.appimage_path).resolve():
            raise OperationError("Exec= does not name the recorded binary; refusing recovery")
    if binary is not None and exec_path != Path(binary).expanduser().resolve():
        raise OperationError(f"Exec= points at {exec_path}, not {binary}; refusing to adopt")
    _check_binary_owner(exec_path, aid)
    if not _regular(exec_path):
        raise OperationError(f"Exec= binary missing: {exec_path}")
    if previous:
        old, _ = _owned_binary(previous)
        sha = previous.sha256
        appimage_type = read_magic(old)
        info = None
    else:
        info = _inspect_appimage(exec_path)
        sha, appimage_type = info.sha256, info.appimage_type
    if sha is None:
        raise OperationError("binary hash could not be computed")
    with launcher.open(encoding="utf-8", newline="") as stream:
        text = dsk.with_provenance(stream.read(), aid, sha)
    plan = {
        "desktop_file": str(launcher),
        "binary": str(exec_path),
        "add_keys": [f"{dsk.MANAGED_KEY}=true", f"{dsk.APP_ID_KEY}={aid}", f"{dsk.SHA_KEY}={sha}"],
    }
    if dry_run:
        return {"ok": True, "action": "adopt", "dry_run": True, "app_id": aid, "plan": plan}
    with Rollback() as rollback:
        rollback.snapshot(launcher)
        dsk.write_desktop(text, aid)
        if previous is None and info is not None:
            icon = dsk.read_desktop_key(launcher, "Icon") or aid
            icon_files = []
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", icon):
                icon_files = sorted(
                    str(p)
                    for p in ICONS_DIR.rglob(f"{icon}.*")
                    if p.parent.name == "apps"
                    and p.is_file()
                    and p.suffix.lower() in {".png", ".svg", ".xpm"}
                    and not p.is_symlink()
                    and p.resolve().is_relative_to(ICONS_DIR.resolve())
                )
            shared = {Path(icon).resolve() for other in Manifest.all() for icon in other.icon_files}
            icon_files = [path for path in icon_files if Path(path).resolve() not in shared]
            manifest = Manifest(
                SCHEMA_VERSION,
                aid,
                dsk.read_desktop_key(launcher, "Name") or info.display_name,
                str(exec_path),
                sha,
                dsk.read_desktop_key(launcher, "X-AppImage-Version") or info.desktop.version,
                now_iso(),
                str(launcher),
                icon_files,
                info.desktop.mime_types,
                None,
                info.update_information,
                info.update_source,
            )
            rollback.snapshot(Manifest.path_for(aid))
            manifest.save()
    size = exec_path.stat().st_size
    return {
        "ok": True,
        "action": "adopt",
        "app_id": aid,
        "binary": str(exec_path),
        "size_bytes": size,
        "size_human": human_size(size),
        "appimage_type": appimage_type,
        "sha256": sha,
        "desktop_file": str(launcher),
        "registered_in_shell": dsk.registered_in_shell(aid),
    }


def op_list(*, check: bool = True) -> dict:
    manifests = Manifest.all()
    known = {Path(m.appimage_path) for m in manifests}
    apps = []
    for m in manifests:
        entry = {
            "app_id": m.app_id,
            "name": m.name,
            "version": m.version,
            "binary": m.appimage_path,
            "desktop_file": m.desktop_file,
            "icon_count": len(m.icon_files),
            "installed_at": m.installed_at,
            "sha256": m.sha256,
            "source_path": m.source_path,
            "update_information": m.update_information,
            "update_source": m.update_source,
            "updatable": bool(m.update_information or m.update_source),
        }
        if check:
            missing = m.missing_files()
            launcher = Path(m.desktop_file)
            managed = dsk.is_managed(launcher) and not launcher.is_symlink()
            matches = dsk.launcher_matches(launcher, m)
            entry.update(
                healthy=not missing and managed and matches,
                missing_files=missing,
                desktop_managed=managed,
                launcher_matches=matches,
                registered_in_shell=dsk.registered_in_shell(m.app_id),
            )
        apps.append(entry)
    unmanaged = []
    if STORE_DIR.is_dir():
        for path in sorted(STORE_DIR.rglob("*")):
            if path.suffix.lower() == ".appimage" and path.is_file() and path not in known:
                unmanaged.append({"path": str(path), "size_human": human_size(path.stat().st_size)})
    manifest_dir = MANIFEST_DIR
    invalid = [p.stem for p in sorted(manifest_dir.glob("*.json")) if Manifest.load(p.stem) is None]
    return {
        "ok": True,
        "action": "list",
        "schema_version": SCHEMA_VERSION,
        "store_dir": str(STORE_DIR),
        "count": len(apps),
        "apps": apps,
        "unmanaged_in_store": unmanaged,
        "invalid_manifests": invalid,
    }


def op_doctor() -> dict:
    tools = {
        name: shutil.which(name)
        for name in (
            "desktop-file-validate",
            "update-desktop-database",
            "gtk-update-icon-cache",
            "readelf",
            "unsquashfs",
            "xdg-mime",
        )
    }
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        pygobject = True
    except (ImportError, ValueError):
        pygobject = False
    listing = op_list()
    problems = [f"{aid}: invalid manifest" for aid in listing["invalid_manifests"]]
    for app in listing["apps"]:
        if app["missing_files"]:
            problems.append(f"{app['app_id']}: missing {app['missing_files']}")
        if not app["desktop_managed"]:
            problems.append(f"{app['app_id']}: .desktop lost its managed marker")
        if not app["launcher_matches"]:
            problems.append(f"{app['app_id']}: launcher disagrees with manifest")
        if app["registered_in_shell"] is False:
            problems.append(f"{app['app_id']}: not visible to the desktop shell")
    problems.extend(f"missing tool: {name}" for name, path in tools.items() if not path)
    return {
        "ok": not problems,
        "action": "doctor",
        "tools": tools,
        "pygobject": pygobject,
        "store_dir": str(STORE_DIR),
        "managed_apps": listing["count"],
        "unmanaged_in_store": listing["unmanaged_in_store"],
        "problems": problems,
    }


def op_run(app_id: str) -> dict:
    import subprocess

    manifest = _require(app_id)
    binary = Path(manifest.appimage_path)
    if not _regular(binary):
        raise OperationError(
            f"binary missing: {binary}; use update {app_id} --from-file <AppImage>"
        )
    launcher = Path(manifest.desktop_file)
    if not dsk.launcher_matches(launcher, manifest):
        raise OperationError("launcher disagrees with manifest; repair it before launching")
    if sha256_file(binary) != manifest.sha256:
        raise OperationError(
            "binary hash differs from manifest; explicitly reconcile it before launch"
        )
    try:
        args = dsk.exec_args(dsk.read_desktop_key(launcher, "Exec") or "")
        proc = subprocess.Popen(
            [str(binary), *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        raise OperationError(f"failed to launch {app_id}: {exc}") from exc
    return {"ok": True, "action": "run", "app_id": app_id, "pid": proc.pid, "binary": str(binary)}
