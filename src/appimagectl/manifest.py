"""Install manifests: the record of every file we created for an app.

Uninstall uses the recorded paths. A missing or malformed manifest refuses
mutation rather than guessing which files belong to the app.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .fileops import atomic_bytes
from .paths import MANIFEST_DIR, validate_app_id

SCHEMA_VERSION = 1


@dataclass
class Manifest:
    schema_version: int
    app_id: str  # slug, also the .desktop basename without suffix
    name: str
    appimage_path: str
    sha256: str
    version: str | None
    installed_at: str
    desktop_file: str
    icon_files: list[str] = field(default_factory=list)
    mime_types: list[str] = field(default_factory=list)
    source_path: str | None = None  # where it was installed from
    update_information: str | None = None  # embedded .upd_info (if any)
    update_source: dict | None = None  # parsed payload metadata, e.g. Electron app-update.yml

    @staticmethod
    def path_for(app_id: str) -> Path:
        return MANIFEST_DIR / f"{validate_app_id(app_id)}.json"

    def save(self) -> Path:
        target = self.path_for(self.app_id)
        atomic_bytes(target, (json.dumps(asdict(self), indent=2) + "\n").encode(), 0o600)
        return target

    @classmethod
    def load(cls, app_id: str) -> Manifest | None:
        try:
            p = cls.path_for(app_id)
        except ValueError:
            return None
        if p.is_symlink() or not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeError):
            return None
        if not isinstance(data, dict) or data.get("app_id") != app_id:
            return None
        known = {f for f in cls.__dataclass_fields__}
        try:
            manifest = cls(**{k: v for k, v in data.items() if k in known})
        except TypeError:
            return None
        if type(manifest.schema_version) is not int or manifest.schema_version != SCHEMA_VERSION:
            return None
        if not isinstance(manifest.name, str) or not isinstance(manifest.installed_at, str):
            return None
        if not isinstance(manifest.sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", manifest.sha256
        ):
            return None
        if not isinstance(manifest.icon_files, list) or not isinstance(manifest.mime_types, list):
            return None
        if not all(isinstance(value, str) for value in manifest.mime_types):
            return None
        for path in (manifest.appimage_path, manifest.desktop_file, *manifest.icon_files):
            if not isinstance(path, str) or "\x00" in path or not Path(path).is_absolute():
                return None
        for value in (manifest.version, manifest.source_path, manifest.update_information):
            if value is not None and not isinstance(value, str):
                return None
        if manifest.update_source is not None and not isinstance(manifest.update_source, dict):
            return None
        return manifest

    @classmethod
    def all(cls) -> list[Manifest]:
        if not MANIFEST_DIR.is_dir():
            return []
        out = []
        for p in sorted(MANIFEST_DIR.glob("*.json")):
            m = cls.load(p.stem)
            if m:
                out.append(m)
        return out

    def delete(self) -> None:
        self.path_for(self.app_id).unlink(missing_ok=True)

    def missing_files(self) -> list[str]:
        """Files this manifest claims exist but do not. A non-empty result means
        the install is damaged - reported, never silently repaired."""
        candidates = [self.appimage_path, self.desktop_file, *self.icon_files]
        return [c for c in candidates if not Path(c).is_file() or Path(c).is_symlink()]


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
