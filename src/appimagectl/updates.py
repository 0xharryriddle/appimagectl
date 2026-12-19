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
from pathlib import Path

from . import __version__
from .core import (
    OperationError,
    _check_binary_owner,
    _inspect_appimage,
    _integration,
    _owned_binary,
    _owned_paths,
    _regular,
    _replacement_trash,
    _require,
    _store_target,
    human_size,
    mutation,
)
from .manifest import Manifest
from .update_source import GitHubUpdateSource, source_from_manifest

_MAX_API_RESPONSE = 4 * 1024 * 1024
_MAX_DOWNLOAD = 2 * 1024**3
_VERSION = re.compile(r"v?(\d{1,9}(?:\.\d{1,9}){1,3})(?:-(?P<pre>[\w.-]+))?(?:\+[^\s]+)?")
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


_ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}


def _https_host(url: str) -> str | None:
    if any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.fragment:
        return None
    # Compare the entire authority (not just hostname): no credentials or ports.
    return parsed.netloc.lower()


def _allowed_response_url(initial: str, candidate: str) -> bool:
    origin = _https_host(initial)
    host = _https_host(candidate)
    if origin not in {"github.com", "api.github.com"}:
        return False
    return candidate == initial or (origin == "github.com" and host in _ASSET_HOSTS)


class _GitHubRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, initial: str):
        self.initial = initial

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed_response_url(self.initial, newurl):
            fp.close()
            raise OperationError("GitHub redirect leaves the selected update source; refusing")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _request(url: str, timeout: int):
    if not _allowed_response_url(url, url):
        raise OperationError("not an HTTPS GitHub update URL")
    req = urllib.request.Request(url, headers={"User-Agent": f"appimagectl/{__version__}"})
    opener = urllib.request.build_opener(_GitHubRedirect(url))
    response = opener.open(req, timeout=timeout)
    if not _allowed_response_url(url, response.geturl()):
        response.close()
        raise OperationError("GitHub response leaves the selected update source; refusing")
    return response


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


def _safe_asset_url(asset: dict, source: GitHubUpdateSource, tag: str) -> str:
    name, url = asset.get("name"), asset.get("browser_download_url")
    if not isinstance(name, str) or not isinstance(url, str) or not isinstance(tag, str):
        raise OperationError("malformed GitHub asset or release tag")
    error = "download URL does not name an asset from the selected GitHub repository and tag"
    if _https_host(url) != "github.com":
        raise OperationError(error)
    parsed = urllib.parse.urlsplit(url)
    try:
        path = urllib.parse.unquote(parsed.path, errors="strict")
    except UnicodeError as exc:
        raise OperationError(error) from exc
    start = f"/{source.owner}/{source.repo}/releases/download/"
    if (
        not path.lower().startswith(start.lower())
        or path[len(start) :] != f"{tag}/{name}"
        or not name.lower().endswith(".appimage")
        or "/" in name
        or any(part in {"", ".", ".."} for part in path[1:].split("/"))
        or any(c in path for c in "\\;%?#")
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
        or parsed.query
    ):
        raise OperationError(error)
    return url


def op_check_update(app_id: str, *, timeout: int = 30) -> dict:
    return _check_update(_require(app_id), timeout)


def _check_update(manifest: Manifest, timeout: int) -> dict:
    missing = not Path(manifest.appimage_path).is_file()
    base = {
        "ok": True,
        "action": "check-update",
        "app_id": manifest.app_id,
        "current_version": manifest.version,
        "binary_missing": missing,
    }
    source = source_from_manifest(manifest)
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
    url = _safe_asset_url(asset, source, tag)
    # Filenames are not version authority: a numeric fragment can discard a
    # prerelease qualifier or refer to something other than the app version.
    version = tag.removeprefix("v") if isinstance(tag, str) and _version_key(tag) else None
    current = manifest.version
    latest, installed = _version_key(version), _version_key(current)
    # GitHub may mark a release prerelease even when its tag looks stable.
    if latest is not None and latest[1] and release.get("prerelease"):
        version, latest = None, None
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
            if not _allowed_response_url(check["asset_url"], response.geturl()):
                raise OperationError("download did not resolve to the selected GitHub asset")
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
    target = _store_target(check["asset_name"])
    _owned_paths(manifest)
    old, _ = _owned_binary(manifest)
    _check_binary_owner(old, manifest.app_id)
    _check_binary_owner(target, manifest.app_id)
    if _regular(target, target.parent) and target.resolve() != old.resolve():
        raise OperationError(f"{target} already exists; use an explicit replacement file instead")
    trash = _replacement_trash(old, target, manifest.sha256, check["asset_sha256"])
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
    check = _check_update(manifest, timeout=30)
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
