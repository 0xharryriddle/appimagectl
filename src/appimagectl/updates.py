"""Resolve GitHub releases and verify downloads before desktop integration."""

from __future__ import annotations

import fnmatch
import hashlib
import http.client
import json
import platform
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .appimage import github_identity, read_update_source, sha256_file
from .core import (
    OperationError,
    _check_binary_owner,
    _inspect_appimage,
    _integration,
    _owned_binary,
    _owned_paths,
    _regular,
    _require,
    human_size,
    mutation,
)
from .manifest import Manifest
from .paths import STORE_DIR, TRASH_DIR, unique_destination

_MAX_API_RESPONSE = 4 * 1024 * 1024
_MAX_DOWNLOAD = 2 * 1024**3
_VERSION = re.compile(r"v?(\d{1,9}(?:\.\d{1,9}){1,3})(?:-(?P<pre>[\w.-]+))?(?:\+[^\s]+)?")
_NAME_VERSION = re.compile(r"(?<![\d.])v?(\d{1,9}(?:\.\d{1,9}){1,3})(?=$|[-_. ])")
_ARCH_GROUPS = (
    frozenset({"x86_64", "x86-64", "amd64", "x64"}),
    frozenset({"aarch64", "arm64"}),
    frozenset({"armv7l", "armv7", "armhf"}),
    frozenset({"i386", "i686", "x86"}),
)
_ARCH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:x86[_-]64|amd64|x64|aarch64|arm64|armv7l?|armhf|i[36]86|x86)"
    r"(?![A-Za-z0-9])",
    re.I,
)


@dataclass(frozen=True)
class GitHubUpdateSource:
    owner: str
    repo: str
    tag: str = "latest"
    pattern: str = "*.AppImage"
    kind: str = "electron"


def parse_update_info(raw: str | None) -> GitHubUpdateSource | None:
    if not raw:
        return None
    parts = raw.split("|")
    if len(parts) != 5 or parts[0] != "gh-releases-zsync":
        return None
    _, owner, repo, tag, pattern = parts
    if not github_identity(owner, repo) or not re.fullmatch(r"[\w./-]{1,200}", tag):
        return None
    if pattern.lower().endswith(".zsync"):
        pattern = pattern[:-6]
    if not pattern.lower().endswith(".appimage") or any(c in pattern for c in "/\\\r\n\x00"):
        return None
    return GitHubUpdateSource(owner, repo, tag, pattern, "zsync")


def _source_from_manifest(manifest: Manifest) -> GitHubUpdateSource | None:
    if source := parse_update_info(manifest.update_information):
        return source
    meta = manifest.update_source
    if meta is None:
        binary = Path(manifest.appimage_path)
        try:
            # Older manifests had neither Electron metadata nor a correct ELF parser.
            if (
                not binary.is_symlink()
                and binary.is_file()
                and sha256_file(binary) == manifest.sha256
            ):
                info = _inspect_appimage(binary, deep=False)
                if source := parse_update_info(info.update_information):
                    return source
                meta = read_update_source(binary)
        except OSError as exc:
            raise OperationError(f"could not read update metadata: {exc}") from exc
    if meta and meta.get("provider") == "github":
        owner, repo = meta.get("owner"), meta.get("repo")
        if isinstance(owner, str) and isinstance(repo, str) and github_identity(owner, repo):
            return GitHubUpdateSource(owner, repo)
    return None


def _request(url: str, timeout: int):
    req = urllib.request.Request(url, headers={"User-Agent": f"appimagectl/{__version__}"})
    return urllib.request.urlopen(req, timeout=timeout)


def _api_json(url: str, timeout: int):
    try:
        with _request(url, timeout) as response:
            body = response.read(_MAX_API_RESPONSE + 1)
        if len(body) > _MAX_API_RESPONSE:
            raise OperationError("GitHub release metadata is too large")
        return json.loads(body)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise OperationError(f"could not read GitHub release metadata: {exc}") from exc


def _release(source: GitHubUpdateSource, timeout: int) -> dict:
    base = f"https://api.github.com/repos/{source.owner}/{source.repo}/releases"
    if source.tag == "latest-pre":
        candidates = _api_json(f"{base}?per_page=20", timeout=timeout)
        if not isinstance(candidates, list):
            raise OperationError("unexpected GitHub releases response")
        release = next((r for r in candidates if isinstance(r, dict) and not r.get("draft")), None)
    elif source.tag == "latest":
        release = _api_json(f"{base}/latest", timeout=timeout)
    else:
        tag = urllib.parse.quote(source.tag, safe="")
        release = _api_json(f"{base}/tags/{tag}", timeout=timeout)
    if (
        not isinstance(release, dict)
        or release.get("draft")
        or not isinstance(release.get("assets"), list)
    ):
        raise OperationError("no usable GitHub release response")
    if source.tag == "latest" and release.get("prerelease"):
        raise OperationError("expected a stable release, but GitHub returned a prerelease")
    return release


def _version_key(value: str | None):
    if not value or not (match := _VERSION.fullmatch(value)):
        return None
    nums = tuple(map(int, match[1].split(".")))
    core = nums + (0,) * (4 - len(nums))
    pre = match["pre"]
    qualifiers = (
        ()
        if pre is None
        else tuple(
            (0, int(part)) if part.isascii() and part.isdigit() and len(part) <= 9 else (1, part)
            for part in pre.split(".")
        )
    )
    return core, pre is None, qualifiers


def _asset_is_for_host(name: str) -> bool | None:
    found = {a.lower() for a in _ARCH_PATTERN.findall(name)}
    if not found:
        return None
    machine = platform.machine().lower()
    host = next((group for group in _ARCH_GROUPS if machine in group), {machine})
    return found <= host


def _select_asset(source: GitHubUpdateSource, assets: list) -> dict | None:
    native, generic = [], []
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance((name := asset.get("name")), str):
            continue
        if not name.lower().endswith(".appimage") or not fnmatch.fnmatchcase(
            name.lower(), source.pattern.lower()
        ):
            continue
        match = _asset_is_for_host(name)
        if match is True:
            native.append(asset)
        elif match is None:
            generic.append(asset)
    choices = native or generic
    if len(choices) > 1:
        raise OperationError(
            "several GitHub AppImage assets match; select a trusted file explicitly"
        )
    return choices[0] if choices else None


def _safe_asset_url(asset: dict, source: GitHubUpdateSource) -> str:
    name, url = asset.get("name"), asset.get("browser_download_url")
    if not isinstance(name, str) or not isinstance(url, str):
        raise OperationError("malformed GitHub asset")
    parsed = urllib.parse.urlparse(url)
    path = urllib.parse.unquote(parsed.path)
    start = f"/{source.owner}/{source.repo}/releases/download/"
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or not path.lower().startswith(start.lower())
        or path.rsplit("/", 1)[-1] != name
        or any(c in name for c in "/\\\x00\r\n")
        or parsed.query
        or parsed.fragment
    ):
        raise OperationError(
            "download URL does not name an asset from the selected GitHub repository"
        )
    return url


def op_check_update(app_id: str, *, timeout: int = 30) -> dict:
    manifest = _require(app_id)
    missing = not Path(manifest.appimage_path).is_file()
    base = {
        "ok": True,
        "action": "check-update",
        "app_id": app_id,
        "current_version": manifest.version,
        "binary_missing": missing,
    }
    source = _source_from_manifest(manifest)
    if source is None:
        return {
            **base,
            "updatable": False,
            "current": manifest.version,
            "reason": (
                "no usable update information; use update --from-file with a trusted release"
                if not missing
                else "binary missing and no recorded source; use update --from-file"
            ),
        }
    release = _release(source, timeout)
    tag = release.get("tag_name")
    asset = _select_asset(source, release["assets"])
    if asset is None:
        return {
            **base,
            "updatable": True,
            "found": False,
            "reason": (f"release {tag} has no matching AppImage for {platform.machine()}"),
        }
    url = _safe_asset_url(asset, source)
    version = tag.removeprefix("v") if isinstance(tag, str) and _version_key(tag) else None
    if version is None and (match := _NAME_VERSION.search(asset["name"])):
        version = match[1]
    current = manifest.version
    # Adopted and legacy manifests may have no version; the file name is a useful fallback.
    if current is None and (match := _NAME_VERSION.search(Path(manifest.appimage_path).name)):
        current = match[1]
    latest, installed = _version_key(version), _version_key(current)
    comparable = latest is not None and installed is not None
    available = comparable and (latest > installed or (missing and latest == installed))
    digest = asset.get("digest")
    checksum = (
        digest[7:]
        if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
        else None
    )
    size = asset.get("size")
    size = size if type(size) is int and 0 < size <= _MAX_DOWNLOAD else None
    return {
        **base,
        "current_version": current,
        "updatable": True,
        "found": True,
        "available": available,
        "comparable": comparable,
        "latest_version": version,
        "release_tag": tag,
        "release_url": release.get("html_url"),
        "asset_url": url,
        "asset_name": asset["name"],
        "asset_size_bytes": size,
        "asset_size_human": human_size(size) if size else "unknown",
        "asset_sha256": checksum,
        "source_kind": source.kind,
    }


def _download(check: dict, target: Path, timeout: int) -> None:
    count, digest = 0, hashlib.sha256()
    try:
        with _request(check["asset_url"], timeout) as response, target.open("xb") as out:
            final = urllib.parse.urlparse(response.geturl())
            if final.scheme != "https" or final.hostname not in {
                "github.com",
                "release-assets.githubusercontent.com",
                "objects.githubusercontent.com",
            }:
                raise OperationError("download did not resolve to a GitHub asset host")
            while block := response.read(1 << 20):
                count += len(block)
                if count > check["asset_size_bytes"]:
                    raise OperationError("download exceeded the declared asset size")
                digest.update(block)
                out.write(block)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise OperationError(f"download failed: {exc}") from exc
    if count != check["asset_size_bytes"] or digest.hexdigest() != check["asset_sha256"]:
        raise OperationError("download size or SHA-256 does not match the release asset")


@mutation
def _apply_download(manifest: Manifest, path: Path, check: dict) -> dict:
    if manifest != _require(manifest.app_id):
        raise OperationError("installation changed during the download; retry the update")
    if _remote_plan(manifest, check) != check["plan"]:
        raise OperationError("files changed during the download; review a new plan")
    info = _inspect_appimage(path)
    if not info.metadata_available:
        raise OperationError("cannot confirm the identity of the downloaded AppImage")
    if info.desktop.version and _version_key(info.desktop.version) != _version_key(
        check["latest_version"]
    ):
        raise OperationError("downloaded version disagrees with release metadata")
    info.desktop.version = check["latest_version"]
    return _integration(
        info,
        manifest.app_id,
        manifest,
        dry_run=False,
        expected_sha=check["asset_sha256"],
        source_path=check["asset_url"],
        preserve_icons=True,
    )


def _remote_plan(manifest: Manifest, check: dict) -> dict:
    old = Path(manifest.appimage_path)
    target = STORE_DIR / check["asset_name"]
    _owned_paths(manifest)
    _owned_binary(manifest)
    _check_binary_owner(target, manifest.app_id)
    if _regular(target, STORE_DIR) and target != old:
        raise OperationError(f"{target} already exists; use an explicit replacement file instead")
    trash = unique_destination(TRASH_DIR, old.name) if old.is_file() else None
    return {
        "download": check["asset_url"],
        "replace": str(target),
        "trash_old": str(trash) if trash else None,
        "manifest": str(Manifest.path_for(manifest.app_id)),
        "desktop_file": manifest.desktop_file,
        "icons": [],
        "kept_icons": sorted(manifest.icon_files),
    }


def op_update(
    app_id: str, *, dry_run: bool = False, timeout: int = 300, approval: dict | None = None
) -> dict:
    manifest = _require(app_id)
    check = op_check_update(app_id)
    base = {**check, "action": "update", "downloaded": False}
    if not check.get("available"):
        if approval is not None:
            raise OperationError("release changed after preview; check again")
        return base
    if not check["asset_sha256"] or not check["asset_size_bytes"]:
        raise OperationError("release asset has no usable SHA-256/size; use a verified local file")
    plan = _remote_plan(manifest, check)
    snapshot = {
        "plan": plan,
        "prior_sha256": manifest.sha256,
        "asset_sha256": check["asset_sha256"],
        "latest_version": check["latest_version"],
    }
    if approval is not None and any(approval.get(k) != v for k, v in snapshot.items()):
        raise OperationError("release or installation changed after preview; check again")
    if dry_run:
        return {**base, "dry_run": True, **snapshot}
    check["plan"] = plan
    with tempfile.TemporaryDirectory(prefix="appimagectl-download-") as tmp:
        path = Path(tmp) / check["asset_name"]
        _download(check, path, timeout)
        result = _apply_download(manifest, path, check)
    return {
        **check,
        **result,
        "downloaded": True,
        "asset": check["asset_name"],
        "download_size_human": check["asset_size_human"],
        "sha256_verified": result["sha256"],
        "digest_verified": True,
        "verified_against": ["GitHub release asset SHA-256"],
    }
