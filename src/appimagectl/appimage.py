"""Passive inspection of AppImages: never execute the file to read its metadata."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .paths import validate_app_id

_MAGIC_OFFSET = 8
_MAX_METADATA = 256 * 1024
_MAX_ICON = 16 * 1024 * 1024


class NotAnAppImage(Exception):
    """The file does not have a supported AppImage signature."""


@dataclass
class DesktopMeta:
    name: str | None = None
    comment: str | None = None
    icon: str | None = None
    categories: str | None = None
    mime_types: list[str] = field(default_factory=list)
    startup_wm_class: str | None = None
    exec_line: str | None = None
    version: str | None = None
    raw: dict[str, str] = field(default_factory=dict)


@dataclass
class AppImageInfo:
    path: Path
    size_bytes: int
    appimage_type: int
    sha256: str | None = None
    desktop: DesktopMeta = field(default_factory=DesktopMeta)
    icon_files: list[str] = field(default_factory=list)
    update_information: str | None = None
    runtime_version: str | None = None
    is_executable: bool = False
    update_source: dict | None = None
    metadata_available: bool = False
    metadata_note: str | None = None

    @property
    def display_name(self) -> str:
        return self.desktop.name or self.path.stem

    @property
    def slug(self) -> str:
        base = self.desktop.icon or self.desktop.name or self.path.stem
        if "/" in base:
            base = Path(base).stem
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", base).strip("-._").lower()
        try:
            return validate_app_id(slug[:128].rstrip("-._"))
        except ValueError:
            return "appimage"


def read_magic(path: Path) -> int:
    with path.open("rb") as stream:
        head = stream.read(_MAGIC_OFFSET + 3)
    if len(head) < _MAGIC_OFFSET + 3:
        raise NotAnAppImage(f"{path}: too small to be an AppImage")
    if not head.startswith(b"\x7fELF"):
        raise NotAnAppImage(f"{path}: not an ELF binary")
    magic = head[_MAGIC_OFFSET : _MAGIC_OFFSET + 3]
    if magic[:2] != b"AI":
        raise NotAnAppImage(f"{path}: missing AppImage magic at offset 8 (found {magic!r})")
    if magic[2] not in (1, 2):
        raise NotAnAppImage(f"{path}: unsupported AppImage type {magic[2]}")
    return magic[2]


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(chunk):
            h.update(block)
    return h.hexdigest()


def elf_machine(path: Path) -> int | None:
    """Read e_machine without starting the ELF runtime."""
    with path.open("rb") as stream:
        head = stream.read(20)
    if len(head) < 20 or head[:4] != b"\x7fELF" or head[5] not in (1, 2):
        return None
    return int.from_bytes(head[18:20], "little" if head[5] == 1 else "big")


def _squashfs_offset(path: Path) -> int | None:
    """Type-2 runtime layout: SquashFS starts at the end of the ELF section table.

    Accept neither an arbitrary magic search nor an offset returned by executing
    the candidate. Check the table bounds and the SquashFS superblock magic.
    """
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) < 64 or header[8:11] != b"AI\x02" or header[5] not in (1, 2):
            return None
        endian = "<" if header[5] == 1 else ">"
        if header[4] == 2:
            offset = struct.unpack_from(endian + "Q", header, 40)[0]
            size, count = struct.unpack_from(endian + "HH", header, 58)
            expected = 64
        elif header[4] == 1:
            offset = struct.unpack_from(endian + "I", header, 32)[0]
            size, count = struct.unpack_from(endian + "HH", header, 46)
            expected = 40
        else:
            return None
        end = offset + size * count
        if offset < 52 or size != expected or not count or end + 96 > path.stat().st_size:
            return None
        stream.seek(end)
        return end if stream.read(4) == b"hsqs" else None


def _parse_desktop_text(text: str) -> DesktopMeta:
    """Read only the unique main desktop group; ambiguous keys are not trusted."""
    meta = DesktopMeta()
    in_group = False
    groups = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_group = line == "[Desktop Entry]"
            groups += int(in_group)
            continue
        if not in_group or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key in meta.raw:
            return DesktopMeta()
        meta.raw[key] = value
    if groups != 1:
        return DesktopMeta()
    r = meta.raw
    meta.name = r.get("Name")
    meta.comment = r.get("Comment")
    meta.icon = r.get("Icon")
    meta.categories = r.get("Categories")
    meta.startup_wm_class = r.get("StartupWMClass")
    meta.exec_line = r.get("Exec")
    meta.version = r.get("X-AppImage-Version")
    meta.mime_types = [m for m in (s.strip() for s in r.get("MimeType", "").split(";")) if m]
    return meta


def _read_updinfo(path: Path) -> str | None:
    if not shutil.which("readelf"):
        return None
    try:
        proc = subprocess.run(
            ["readelf", "-p", ".upd_info", str(path)],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=15,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # GNU readelf prints one line per NUL-terminated string, retaining dots and pipes.
    values = [
        m.group(1)
        for line in proc.stdout.splitlines()
        if (m := re.fullmatch(r"\s*\[\s*0\]\s+(.+)", line))
    ]
    if proc.returncode == 0 and len(values) == 1:
        return values[0].strip() or None
    return None


def github_identity(owner: str, repo: str) -> bool:
    return (
        bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner))
        and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo))
        and repo not in {".", ".."}
    )


def _flat_yaml(text: str, keys: set[str]) -> dict[str, str] | None:
    """Accept only the required top-level plain/quoted scalar subset, not arbitrary YAML."""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line[0].isspace() or line.startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep or key not in keys:
            continue
        if key in fields:
            return None
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if not value or any(c in value for c in "\x00\r\n"):
            return None
        fields[key] = value
    return fields


def _parse_app_update_yml(text: str) -> dict | None:
    fields = _flat_yaml(text, {"provider", "owner", "repo"})
    if fields is None or fields.get("provider") != "github":
        return None
    owner, repo = fields.get("owner", ""), fields.get("repo", "")
    if not github_identity(owner, repo):
        return None
    return {"provider": "github", "owner": owner, "repo": repo}


def _extract(path: Path, pattern: str, dest: Path) -> bool:
    """Use the system SquashFS reader, not --appimage-extract on untrusted code."""
    offset = _squashfs_offset(path)
    tool = shutil.which("unsquashfs")
    if offset is None or tool is None:
        return False
    try:
        proc = subprocess.run(
            [
                tool,
                "-quiet",
                "-no-progress",
                "-no-xattrs",
                "-strict-errors",
                "-processors",
                "1",
                "-dest",
                str(dest / "squashfs-root"),
                "-offset",
                str(offset),
                str(path),
                pattern,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and (dest / "squashfs-root").is_dir()


def _inside_file(entry: Path, root: Path, limit: int) -> Path | None:
    try:
        candidate = entry.resolve(strict=True)
        if (
            not root.is_symlink()
            and candidate.is_relative_to(root.resolve())
            and candidate.is_file()
            and candidate.stat().st_size <= limit
        ):
            return candidate
    except (OSError, RuntimeError):
        pass
    return None


def _desktop_entry_target(entry: Path, root: Path, runner: Path, workdir: Path) -> Path | None:
    candidate = _inside_file(entry, root, _MAX_METADATA)
    if candidate is not None or not entry.is_symlink():
        return candidate
    try:
        target = entry.readlink()
        if target.is_absolute():
            return None
        resolved = (entry.parent / target).resolve(strict=False)
        relative = resolved.relative_to(root.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    if not relative.endswith(".desktop") or any(c in relative for c in "*?["):
        return None
    if not _extract(runner, relative, workdir):
        return None
    return _inside_file(root / relative, root, _MAX_METADATA)


def _read_update_source_in(workdir: Path, path: Path) -> dict | None:
    if not _extract(path, "resources/app-update.yml", workdir):
        return None
    root = workdir / "squashfs-root"
    candidate = _inside_file(root / "resources/app-update.yml", root, _MAX_METADATA)
    if candidate is None:
        return None
    return _parse_app_update_yml(candidate.read_text(encoding="utf-8", errors="replace"))


def read_update_source(path: Path) -> dict | None:
    with tempfile.TemporaryDirectory(prefix="appimagectl-updsrc-") as td:
        return _read_update_source_in(Path(td), path)


def inspect(path: Path, *, compute_sha: bool = True, deep: bool = True) -> AppImageInfo:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    info = AppImageInfo(
        path, path.stat().st_size, read_magic(path), is_executable=bool(path.stat().st_mode & 0o111)
    )
    info.update_information = _read_updinfo(path)
    if compute_sha:
        info.sha256 = sha256_file(path)
    if not deep:
        info.metadata_note = "shallow inspection; payload not read"
        return info
    if info.appimage_type != 2:
        info.metadata_note = "type-1 payload metadata is not supported"
        return info
    with tempfile.TemporaryDirectory(prefix="appimagectl-inspect-") as td:
        tmp = Path(td)
        work = tmp / "desktop"
        work.mkdir()
        if _extract(path, "*.desktop", work):
            root = work / "squashfs-root"
            entries = sorted(root.glob("*.desktop"))
            if len(entries) == 1:
                entry = _desktop_entry_target(entries[0], root, path, work)
                if entry is not None:
                    info.desktop = _parse_desktop_text(entry.read_text(encoding="utf-8"))
                    info.metadata_available = bool(info.desktop.name)
        work = tmp / "icons"
        work.mkdir()
        if _extract(path, "usr/share/icons/hicolor/*", work):
            root = work / "squashfs-root"
            info.icon_files = sorted(
                p.relative_to(root).as_posix()
                for p in root.rglob("*")
                if p.suffix.lower() in {".png", ".svg", ".xpm"}
                and _inside_file(p, root, _MAX_ICON) is not None
            )
        work = tmp / "update"
        work.mkdir()
        info.update_source = _read_update_source_in(work, path)
    if not info.metadata_available:
        info.metadata_note = "no readable, unambiguous desktop metadata (needs unsquashfs)"
    return info


def extract_icons(path: Path, dest: Path, *, icon_name: str | None = None) -> dict[int, Path]:
    """Copy contained, size-bounded icons, preferring the declared application icon."""
    dest.mkdir(parents=True, exist_ok=True)
    if icon_name and ("/" in icon_name or icon_name.lower().endswith(".png")):
        icon_name = Path(icon_name).stem
    found: dict[int, Path] = {}
    with tempfile.TemporaryDirectory(prefix="appimagectl-icons-") as td:
        work = Path(td)
        if _extract(path, "usr/share/icons/hicolor/*", work):
            root = work / "squashfs-root"
            ranked = []
            for png in root.rglob("*.png"):
                if _inside_file(png, root, _MAX_ICON) is None:
                    continue
                m = re.search(r"/(\d{1,4})x\1/", png.relative_to(root).as_posix())
                if m and int(m.group(1)) > 0:
                    rank = 0 if png.stem == icon_name else (1 if png.parent.name == "apps" else 2)
                    ranked.append((int(m.group(1)), rank, png))
            for size, _, png in sorted(ranked):
                if size not in found:
                    target = dest / f"{size}.png"
                    shutil.copyfile(png, target)
                    found[size] = target
        if not found:
            fallback = work / "fallback"
            fallback.mkdir()
            if _extract(path, ".DirIcon", fallback):
                root = fallback / "squashfs-root"
                icon = _inside_file(root / ".DirIcon", root, _MAX_ICON)
                if icon is not None:
                    with icon.open("rb") as stream:
                        head = stream.read(8)
                    if head == b"\x89PNG\r\n\x1a\n":
                        target = dest / "0.png"
                        shutil.copyfile(icon, target)
                        found[0] = target
    return found
