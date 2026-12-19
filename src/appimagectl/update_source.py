"""Shared GitHub source validation for inspection-derived updates and replacement."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .appimage import NotAnAppImage, github_identity, inspect, read_update_source, sha256_file
from .manifest import Manifest


@dataclass(frozen=True)
class GitHubUpdateSource:
    owner: str
    repo: str
    tag: str = "latest"
    pattern: str = "*.AppImage"
    update_information: str | None = None

    @property
    def kind(self) -> str:
        return "electron" if self.update_information is None else "zsync"

    @property
    def publisher(self) -> tuple[str, str]:
        return self.owner.lower(), self.repo.lower()

    def manifest_fields(self) -> tuple[str | None, dict | None]:
        if self.update_information is not None:
            return self.update_information, None
        return None, {"provider": "github", "owner": self.owner, "repo": self.repo}


def _zsync_source(raw: str | None) -> GitHubUpdateSource | None:
    if not raw:
        return None
    parts = raw.split("|")
    if len(parts) != 5 or parts[0] != "gh-releases-zsync":
        return None
    _, owner, repo, tag, pattern = parts
    if (
        not github_identity(owner, repo)
        or not re.fullmatch(r"[\w./-]{1,200}", tag)
        or any(part in {"", ".", ".."} for part in tag.split("/"))
    ):
        return None
    if pattern.lower().endswith(".zsync"):
        pattern = pattern[:-6]
    if not pattern.lower().endswith(".appimage") or any(c in pattern for c in "/\\\r\n\x00"):
        return None
    return GitHubUpdateSource(owner, repo, tag, pattern, raw)


def source_from_metadata(raw: str | None, meta: dict | None) -> GitHubUpdateSource | None:
    """Prefer supported AppImage update information, otherwise valid Electron metadata."""
    if source := _zsync_source(raw):
        return source
    if meta and meta.get("provider") == "github":
        owner, repo = meta.get("owner"), meta.get("repo")
        if isinstance(owner, str) and isinstance(repo, str) and github_identity(owner, repo):
            return GitHubUpdateSource(owner, repo)
    return None


def source_from_manifest(manifest: Manifest) -> GitHubUpdateSource | None:
    if source := source_from_metadata(manifest.update_information, manifest.update_source):
        return source
    binary = Path(manifest.appimage_path)
    # Legacy manifests may lack metadata or carry a corrupt ELF section read.
    if binary.is_symlink() or not binary.is_file() or sha256_file(binary) != manifest.sha256:
        return None
    try:
        info = inspect(binary, deep=False, compute_sha=False)
    except NotAnAppImage:
        return None
    return _zsync_source(info.update_information) or source_from_metadata(
        None, read_update_source(binary)
    )
