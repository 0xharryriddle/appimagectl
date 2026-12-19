"""Remote release selection and download verification at the HTTP boundary."""

import hashlib
import io
from pathlib import Path

import pytest


@pytest.fixture
def release(sandbox, fake_appimage, monkeypatch):
    from appimagectl import appimage, updates

    original = fake_appimage.read_bytes()
    new = original + b"new build"
    asset_name = "Sample-2.0.0-x86_64.AppImage"
    download_url = f"https://github.com/example/sample/releases/download/v2.0.0/{asset_name}"
    metadata = {
        "tag_name": "v2.0.0",
        "assets": [
            {"name": "Sample-2.0.0-arm64.AppImage"},
            {"name": f"{asset_name}.zsync"},
            {
                "name": asset_name,
                "browser_download_url": download_url,
                "size": len(new),
                "digest": "sha256:" + hashlib.sha256(new).hexdigest(),
            },
        ],
    }

    def extract(path, pattern, dest):
        if pattern != "*.desktop":
            return False
        root = dest / "squashfs-root"
        root.mkdir()
        version = "2.0.0" if path.read_bytes() == new else "1.0.0"
        (root / "sample.desktop").write_text(
            f"[Desktop Entry]\nName=Sample\nIcon=sample\nX-AppImage-Version={version}\n"
        )
        return True

    monkeypatch.setattr(appimage, "_extract", extract)
    installed = sandbox["core"].op_install(fake_appimage)
    manifest = sandbox["manifest"].Manifest.load("sample")
    manifest.update_information = "gh-releases-zsync|example|sample|latest|Sample-*.AppImage.zsync"
    manifest.save()

    def api(url, *, timeout):
        assert url == "https://api.github.com/repos/example/sample/releases/latest"
        return metadata

    monkeypatch.setattr(updates, "_api_json", api)
    monkeypatch.setattr(updates.platform, "machine", lambda: "x86_64")
    return updates, metadata, installed, original, new


@pytest.mark.parametrize("mode", ["complete", "truncated", "wrong_digest"])
def test_verified_update_cannot_swap_wrong_download(sandbox, release, monkeypatch, mode):
    updates, metadata, old_install, old_content, new = release
    asset = metadata["assets"][-1]
    old = Path(old_install["installed"]["binary"])
    launcher = Path(old_install["installed"]["desktop_file"])
    manifest = Path(old_install["installed"]["manifest"])
    before = old.read_bytes(), launcher.read_bytes(), manifest.read_bytes()

    class Reply(io.BytesIO):
        def geturl(self):
            return "https://release-assets.githubusercontent.com/example"

    def download(url, timeout):
        assert url == asset["browser_download_url"]
        if mode == "truncated":
            return Reply(new[:-1])
        if mode == "wrong_digest":
            return Reply(new[:-1] + b"!")
        return Reply(new)

    monkeypatch.setattr(updates, "_request", download)
    plan = updates.op_update("sample", dry_run=True)
    assert plan["latest_version"] == "2.0.0"
    assert plan["asset_name"] == "Sample-2.0.0-x86_64.AppImage"
    assert (old.read_bytes(), launcher.read_bytes(), manifest.read_bytes()) == before
    if mode != "complete":
        with pytest.raises(sandbox["core"].OperationError, match="SHA-256"):
            updates.op_update("sample", approval=plan)
        assert (old.read_bytes(), launcher.read_bytes(), manifest.read_bytes()) == before
        assert not sandbox["paths"].TRASH_DIR.exists()
        return

    result = updates.op_update("sample", approval=plan)
    assert result["digest_verified"] is True
    assert not old.exists()
    assert Path(result["binary"]).read_bytes() == new
    assert Path(result["old_binary_trashed"]).read_bytes() == old_content
    assert sandbox["manifest"].Manifest.load("sample").version == "2.0.0"


def test_update_refuses_downgrade_and_release_changed_after_preview(sandbox, release):
    updates, metadata, _, _, _ = release
    preview = updates.op_update("sample", dry_run=True)
    metadata["tag_name"] = "v0.9.0"
    asset = metadata["assets"][-1]
    asset["browser_download_url"] = asset["browser_download_url"].replace("/v2.0.0/", "/v0.9.0/")
    assert not updates.op_check_update("sample")["available"]
    with pytest.raises(sandbox["core"].OperationError, match="changed after preview"):
        updates.op_update("sample", approval=preview)
    assert len(list(sandbox["store"].iterdir())) == 1


def test_update_requires_digest_before_any_download(sandbox, release):
    updates, metadata, _, _, _ = release
    del metadata["assets"][-1]["digest"]
    with pytest.raises(sandbox["core"].OperationError, match="no usable SHA-256/size"):
        updates.op_update("sample")
    assert len(list(sandbox["store"].iterdir())) == 1


def test_uncomparable_version_is_not_reported_as_an_update(sandbox, release):
    updates, _, _, _, _ = release
    manifest = sandbox["manifest"].Manifest.load("sample")
    manifest.version = "rolling-build"
    manifest.save()
    status = updates.op_check_update("sample")
    assert not status["available"]
    assert not status["comparable"]


def _mock_github_release(monkeypatch, asset, tag, *, release_path=None, prerelease=False):
    from appimagectl import updates

    repo = "example/demo-app"
    payload = asset.read_bytes()
    url = f"https://github.com/{repo}/releases/download/{release_path or tag}/{asset.name}"
    release = {
        "tag_name": tag,
        "prerelease": prerelease,
        "assets": [{
            "name": asset.name,
            "browser_download_url": url,
            "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
            "size": len(payload),
        }],
    }
    downloads = []

    class Reply(io.BytesIO):
        def geturl(self):
            return url

    def api(actual_url, *, timeout):
        base = f"https://api.github.com/repos/{repo}/releases"
        if actual_url == f"{base}?per_page=20":
            return [release]
        assert actual_url == f"{base}/latest"
        return release

    def download(actual_url, timeout):
        assert actual_url == url
        downloads.append(actual_url)
        return Reply(payload)

    monkeypatch.setattr(updates, "_api_json", api)
    monkeypatch.setattr(updates, "_request", download)
    return updates, downloads


def test_update_refuses_a_different_app_in_the_same_repo(sandbox, build_appimage, monkeypatch):
    core = sandbox["core"]
    installed = core.op_install(build_appimage("Timeline", "1.0.0"))["installed"]
    asset = build_appimage("Notesync", "2.0.0")
    updates, downloads = _mock_github_release(monkeypatch, asset, "v2.0.0")
    paths = [Path(installed[key]) for key in ("binary", "desktop_file", "manifest")]
    before = [path.read_bytes() for path in paths]

    preview = updates.op_update("timeline", dry_run=True)
    assert preview["asset_name"] == asset.name
    with pytest.raises(core.OperationError, match="identity"):
        updates.op_update("timeline", approval=preview)

    assert len(downloads) == 1
    assert [path.read_bytes() for path in paths] == before
    assert not sandbox["paths"].TRASH_DIR.exists()
    assert not (sandbox["store"] / asset.name).exists()


@pytest.mark.parametrize("unknown", ["release_tag", "installed_version"])
def test_unknown_versions_do_not_turn_filename_fragments_into_updates(
    sandbox, build_appimage, monkeypatch, unknown
):
    old = build_appimage("Orbit", "1.2.3-beta.4")
    sandbox["core"].op_install(old)
    asset = build_appimage("Orbit", "1.2.3-beta.3" if unknown == "release_tag" else "2.0.0")
    if unknown == "installed_version":
        manifest = sandbox["manifest"].Manifest.load("orbit")
        manifest.version = None
        manifest.save()
    tag = "beta" if unknown == "release_tag" else "v2.0.0"
    updates, downloads = _mock_github_release(monkeypatch, asset, tag)

    preview = updates.op_update("orbit", dry_run=True)
    assert preview["available"] is False
    assert preview["comparable"] is False
    assert updates.op_update("orbit")["downloaded"] is False
    assert not downloads
    assert (sandbox["store"] / old.name).is_file()
    assert not sandbox["paths"].TRASH_DIR.exists()


@pytest.mark.parametrize("new_version,available", [("1.2.3-beta.3", False), ("1.2.3-beta.5", True)])
def test_explicit_prerelease_tag_compares_full_version(
    sandbox, build_appimage, monkeypatch, new_version, available
):
    sandbox["core"].op_install(build_appimage("Orbit", "1.2.3-beta.4"))
    manifest = sandbox["manifest"].Manifest.load("orbit")
    manifest.update_information = "gh-releases-zsync|example|demo-app|latest-pre|*.AppImage.zsync"
    manifest.save()
    asset = build_appimage("Orbit", new_version)
    updates, _ = _mock_github_release(monkeypatch, asset, f"v{new_version}", prerelease=True)
    status = updates.op_check_update("orbit")
    assert status["latest_version"] == new_version
    assert status["comparable"] is True
    assert status["available"] is available
    result = updates.op_update("orbit")
    assert result["downloaded"] is available
    if available:
        assert result["digest_verified"] is True
        assert result["to_version"] == new_version
        assert sandbox["manifest"].Manifest.load("orbit").version == new_version


def test_prerelease_flag_with_stable_tag_is_not_a_comparable_version(
    sandbox, build_appimage, monkeypatch
):
    sandbox["core"].op_install(build_appimage("Orbit", "1.2.3-beta.4"))
    manifest = sandbox["manifest"].Manifest.load("orbit")
    manifest.update_information = "gh-releases-zsync|example|demo-app|latest-pre|*.AppImage.zsync"
    manifest.save()
    asset = build_appimage("Orbit", "1.2.3-beta.3")
    updates, downloads = _mock_github_release(monkeypatch, asset, "v1.2.3", prerelease=True)
    assert updates.op_check_update("orbit")["comparable"] is False
    assert updates.op_update("orbit")["downloaded"] is False
    assert not downloads


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("asset_declares_source", [False, True])
def test_discovery_and_apply_agree_on_validated_publisher(
    sandbox, build_appimage, monkeypatch, legacy, asset_declares_source
):
    from appimagectl import appimage

    unsupported = "gh-releases-zsync|other|repository|latest|*.zip.zsync"
    old = build_appimage("Orbit", "1.0.0")
    monkeypatch.setattr(
        appimage, "_read_updinfo", lambda p: unsupported if p.name == old.name else None
    )
    sandbox["core"].op_install(old)
    manifest = sandbox["manifest"].Manifest.load("orbit")
    manifest.update_information = unsupported
    if legacy:
        manifest.update_information = "gh-releases-zsync|wrong owner|repo|latest|*.AppImage.zsync"
        manifest.update_source = None
    manifest.save()
    asset = build_appimage("Orbit", "2.0.0")
    extract = appimage._extract

    def extract_with_optional_source(path, pattern, destination):
        if (
            not asset_declares_source
            and path.name == asset.name
            and pattern == "resources/app-update.yml"
        ):
            return False
        return extract(path, pattern, destination)

    monkeypatch.setattr(appimage, "_extract", extract_with_optional_source)
    updates, _ = _mock_github_release(monkeypatch, asset, "v2.0.0")

    preview = updates.op_update("orbit", dry_run=True)
    assert preview["source_kind"] == "electron"
    assert updates.op_update("orbit", approval=preview)["digest_verified"] is True
    manifest = sandbox["manifest"].Manifest.load("orbit")
    assert manifest.update_source == {"provider": "github", "owner": "example", "repo": "demo-app"}
    assert updates.op_check_update("orbit")["source_kind"] == "electron"


def test_adopted_binary_under_symlinked_store_can_update_without_renaming(
    sandbox, build_appimage, monkeypatch, tmp_path
):
    store = sandbox["store"]
    real = tmp_path / "real-store"
    store.rename(real)
    store.symlink_to(real, target_is_directory=True)
    old = build_appimage("Orbit", "1.0.0")
    binary = real / "Orbit.AppImage"
    old.rename(binary)
    binary.chmod(0o755)
    old_bytes = binary.read_bytes()
    dsk, core = sandbox["desktop"], sandbox["core"]
    launcher = dsk.desktop_path_for("orbit")
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        f'[Desktop Entry]\nName=Orbit\nExec="{store / binary.name}" %U\nType=Application\n'
    )
    assert core.op_adopt("orbit")["binary"] == str(binary)
    asset = build_appimage("Orbit", "2.0.0")
    asset = asset.rename(asset.with_name(binary.name))
    updates, _ = _mock_github_release(monkeypatch, asset, "v2.0.0")

    preview = updates.op_update("orbit", dry_run=True)
    result = updates.op_update("orbit", approval=preview)
    assert result["old_binary_trashed"] == preview["plan"]["trash_old"]
    assert Path(result["old_binary_trashed"]).read_bytes() == old_bytes
    assert binary.read_bytes() == asset.read_bytes()


def test_remote_preview_does_not_plan_trashing_reused_bytes(
    sandbox, build_appimage, monkeypatch
):
    asset = build_appimage("Orbit", "2.0.0")
    core = sandbox["core"]
    installed = core.op_install(asset)
    manifest = sandbox["manifest"].Manifest.load("orbit")
    manifest.version = "1.0.0"
    manifest.save()
    updates, _ = _mock_github_release(monkeypatch, asset, "v2.0.0")

    preview = updates.op_update("orbit", dry_run=True)
    assert preview["plan"]["trash_old"] is None
    result = updates.op_update("orbit", approval=preview)
    assert result["old_binary_trashed"] is None
    assert Path(installed["binary"]).read_bytes() == asset.read_bytes()
    assert sandbox["manifest"].Manifest.load("orbit").version == "2.0.0"


@pytest.mark.parametrize("release_path", [
    "v2.0.0/extra",
    "v2.0.0;parameter",
    "v2.0.0/./",
    "v2.0.0/%2e/",
    "../../../../other/repo/releases/download/v2.0.0",
    "%2e%2e/%2e%2e/other/repo",
    "v2.0.0/%252e%252e",
])
def test_update_url_must_name_the_exact_release(sandbox, build_appimage, monkeypatch, release_path):
    sandbox["core"].op_install(build_appimage("Orbit", "1.0.0"))
    asset = build_appimage("Orbit", "2.0.0")
    updates, downloads = _mock_github_release(
        monkeypatch, asset, "v2.0.0", release_path=release_path
    )

    with pytest.raises(sandbox["core"].OperationError, match="selected GitHub repository"):
        updates.op_update("orbit")
    assert not downloads


@pytest.mark.parametrize("url_suffix", [";evil", "%3bevil", "?query=1", "#fragment"])
def test_asset_url_rejects_extra_path_or_query(sandbox, url_suffix):
    from appimagectl import updates

    source = updates.GitHubUpdateSource("example", "demo-app")
    name = "Orbit.AppImage"
    url = f"https://github.com/example/demo-app/releases/download/v2.0.0/{name}"
    with pytest.raises(sandbox["core"].OperationError):
        updates._safe_asset_url(
            {"name": name, "browser_download_url": url + url_suffix}, source, "v2.0.0"
        )


@pytest.mark.parametrize("location,allowed", [
    ("https://release-assets.githubusercontent.com/blob?signature=example", True),
    ("https://objects.githubusercontent.com/blob", True),
    ("http://release-assets.githubusercontent.com/blob", False),
    ("https://example.org/blob", False),
    ("https://github.com/other/repo/releases/download/v1/Orbit.AppImage", False),
    ("https://release-assets.githubusercontent.com@evil.example/blob", False),
])
def test_asset_redirect_is_authorized_before_request(sandbox, monkeypatch, location, allowed):
    import urllib.request
    from email.message import Message
    from urllib.response import addinfourl

    from appimagectl import updates

    class Reply(addinfourl):
        msg: str

    url = "https://github.com/example/demo-app/releases/download/v2.0.0/Orbit.AppImage"
    seen = []

    def open_url(self, request):
        seen.append(request.full_url)
        headers = Message()
        if len(seen) == 1:
            headers["Location"] = location
        response = Reply(
            io.BytesIO(b"payload"), headers, request.full_url, 302 if len(seen) == 1 else 200
        )
        response.msg = "Found" if len(seen) == 1 else "OK"
        return response

    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", open_url)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", open_url)
    if allowed:
        with updates._request(url, 1) as response:
            assert response.read() == b"payload"
        assert seen == [url, location]
    else:
        with pytest.raises((OSError, sandbox["core"].OperationError)):
            updates._request(url, 1)
        assert seen == [url]
