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
