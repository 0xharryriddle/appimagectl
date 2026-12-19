#!/usr/bin/env python3
"""Create an isolated demo with real, tiny type-2 AppImages and test data.

The ELF stub supplies the container layout, not an AppImage runtime. These
fixtures are for passive inspection and integration tests, not GUI launch.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import struct
import subprocess
import zlib
from pathlib import Path


def _chunk(tag: bytes, data: bytes) -> bytes:
    payload = tag + data
    return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload))


def _icon(rgb: bytes) -> bytes:
    size = 64
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    scanline = b"\0" + rgb * size
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(scanline * size))
        + _chunk(b"IEND", b"")
    )


def make_image(root: Path, name: str, version: str, color: bytes, *, symlink: bool) -> Path:
    app_id = name.lower()
    archive_tree = root / f"{app_id}-{version}.AppDir"
    archive_tree.mkdir()
    entry = archive_tree / f"{app_id}.desktop"
    if symlink:
        target = Path("usr/share/applications") / entry.name
        entry.symlink_to(target)
        entry = archive_tree / target
        entry.parent.mkdir(parents=True)
    entry.write_text(
        f"[Desktop Entry]\nName={name}\nType=Application\nExec=AppRun %U\nIcon={app_id}\n"
        f"Comment=Fictional app for the AppImageCtl demo\nCategories=Utility;\n"
        f"X-AppImage-Version={version}\n",
        encoding="utf-8",
    )
    icon = archive_tree / f"usr/share/icons/hicolor/64x64/apps/{app_id}.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(_icon(color))
    resources = archive_tree / "resources"
    resources.mkdir()
    (resources / "app-update.yml").write_text(
        "provider: github\nowner: example\nrepo: demo-app\n", encoding="utf-8"
    )
    squash = root / f"{app_id}-{version}.sqfs"
    subprocess.run(
        [
            "mksquashfs",
            str(archive_tree),
            str(squash),
            "-quiet",
            "-no-progress",
            "-processors",
            "1",
            "-noappend",
            "-no-xattrs",
            "-mkfs-time",
            "0",
            "-all-time",
            "0",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    if platform.machine() not in {"x86_64", "aarch64"}:
        raise RuntimeError("demo builder expects a 64-bit x86 or Arm host")
    executable = bytearray(Path(shutil.which("true", path=os.defpath) or "/bin/true").read_bytes())
    if executable[:6] != b"\x7fELF\x02\x01":
        raise RuntimeError("demo builder needs a little-endian ELF64 /bin/true")
    section_table = struct.unpack_from("<Q", executable, 40)[0]
    width, count = struct.unpack_from("<HH", executable, 58)
    offset = section_table + width * count
    if not 64 < offset <= len(executable):
        raise RuntimeError("unexpected demo ELF layout")
    executable[8:11] = b"AI\x02"
    candidate = root / f"{name}-{version}.AppImage"
    candidate.write_bytes(executable[:offset] + squash.read_bytes())
    return candidate


def _build(root: Path) -> None:
    if root.exists() or root.is_symlink():
        raise SystemExit(f"Refusing to reuse an existing directory: {root}")
    root.mkdir(mode=0o700)
    downloads = root / "Downloads"
    downloads.mkdir()
    timeline = make_image(downloads, "Timeline", "3.14.2", b"\x36\x70\x89", symlink=True)
    old_notes = make_image(downloads, "Notesync", "1.8.0", b"\x3d\x6e\x4c", symlink=False)
    new_notes = make_image(downloads, "Notesync", "1.9.0", b"\x43\x71\x53", symlink=True)
    make_image(downloads, "Orbit", "2.4.0", b"\x53\x66\x80", symlink=True)
    os.environ.update(
        {
            "HOME": str(root),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "APPIMAGECTL_STORE": str(root / "Applications"),
        }
    )
    from appimagectl.core import op_install
    from appimagectl.manifest import Manifest

    for source in (timeline, old_notes):
        report = op_install(source)
        assert report["app"]["metadata_available"] and report["installed"]["icon_count"] == 1
        manifest = Manifest.load(report["app_id"])
        assert manifest is not None
        manifest.installed_at = "2025-01-01T12:00:00+00:00"
        manifest.save()
    old_binary = root / "Applications" / old_notes.name
    old_binary.rename(old_binary.with_name(new_notes.name))
    with old_binary.with_name(new_notes.name).open("wb") as stream:
        stream.write(new_notes.read_bytes())
    print("Demo: 2 managed apps; Notesync has a relocated 1.9.0 file")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--fixture-only", action="store_true", help="write only Smoke-1.0.0.AppImage"
    )
    args = parser.parse_args()
    root = args.root.absolute()
    if args.fixture_only:
        root.mkdir(mode=0o700)
        print(make_image(root, "Smoke", "1.0.0", b"\x36\x70\x89", symlink=True))
    else:
        _build(root)


if __name__ == "__main__":
    main()
