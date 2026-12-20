"""A publisher can replace the file without updating the desktop integration."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def managed_versions(sandbox, fake_appimage, monkeypatch, tmp_path):
    from appimagectl import appimage

    def extract(path, pattern, destination):
        root = destination / "squashfs-root"
        if pattern == "resources/app-update.yml":
            (root / "resources").mkdir(parents=True, exist_ok=True)
            (root / pattern).write_text("provider: github\nowner: publisher\nrepo: example\n")
            return True
        if pattern != "*.desktop":
            return False
        root.mkdir(exist_ok=True)
        version = "0.7.0" if path.read_bytes().endswith(b"new version") else "0.6.0"
        (root / "example.desktop").write_text(
            f"[Desktop Entry]\nName=Example\nIcon=example\nX-AppImage-Version={version}\n"
        )
        return True

    monkeypatch.setattr(appimage, "_extract", extract)
    old = sandbox["core"].op_install(fake_appimage, extra_args="--custom")
    staged = tmp_path / "Example-0.7.0-x86_64.AppImage"
    staged.write_bytes(fake_appimage.read_bytes() + b"new version")
    return Path(old["installed"]["binary"]), staged


def test_replace_repairs_after_external_rename(sandbox, managed_versions, capsys):
    from appimagectl import cli

    old, source = managed_versions
    new = sandbox["store"] / source.name
    source.rename(new)
    old.unlink()  # external updater removed the recorded file
    launcher = sandbox["desktop"].desktop_path_for("example")
    extra = "[Desktop Action More]\nName=More\nExec=/bin/true\n"
    launcher.write_text(launcher.read_text() + "Actions=More;\n\n" + extra)
    manifest = sandbox["manifest"].Manifest.path_for("example")
    before = launcher.read_bytes(), manifest.read_bytes(), new.read_bytes()
    command = ["update", "example", "--from-file", str(new)]

    assert cli.main(["--json", *command, "--dry-run"]) == 0
    assert '"dry_run": true' in capsys.readouterr().out
    assert (launcher.read_bytes(), manifest.read_bytes(), new.read_bytes()) == before
    assert cli.main(command) == 0
    updated = sandbox["manifest"].Manifest.load("example")
    assert updated.version == "0.7.0"
    assert updated.appimage_path == str(new)
    assert f'Exec="{new}" "--custom" %U\n' in launcher.read_text()
    assert launcher.read_text().endswith(extra)
    assert cli.main(["verify", "example"]) == 0


def test_replace_keeps_old_binary_and_existing_trash(sandbox, managed_versions):
    old, source = managed_versions
    original = old.read_bytes()
    trash = sandbox["paths"].TRASH_DIR
    trash.mkdir()
    previous = trash / old.name
    previous.write_bytes(b"older retained file")

    result = sandbox["core"].op_replace("example", source)

    assert previous.read_bytes() == b"older retained file"
    assert Path(result["old_binary_trashed"]).read_bytes() == original
    assert not old.exists()
    assert Path(result["binary"]).read_bytes() == source.read_bytes()


def test_replace_reconciles_stale_manifest_with_same_rebuilt_file(
    sandbox, fake_appimage, tmp_path
):
    from appimagectl import maintenance

    core, manifests = sandbox["core"], sandbox["manifest"]
    installed = core.op_install(fake_appimage)
    aid = installed["app_id"]
    binary = Path(installed["installed"]["binary"])
    rebuilt = binary.read_bytes() + b"rebuilt"
    binary.write_bytes(rebuilt)
    stale = manifests.Manifest.load(aid)
    stale.update_information = "0xharryriddlelatest"
    stale.save()
    source = tmp_path / binary.name
    source.write_bytes(rebuilt)

    preview = core.op_replace(aid, source, dry_run=True)
    assert preview["plan"]["reuse_in_place"] is True
    assert preview["plan"]["trash_old"] is None
    result = core.op_replace(aid, source, expected_plan=preview["plan"])

    assert result["old_binary_trashed"] is None
    assert binary.read_bytes() == rebuilt
    updated = manifests.Manifest.load(aid)
    assert updated.sha256 == hashlib.sha256(rebuilt).hexdigest()
    assert updated.update_information is None
    assert maintenance.op_verify(aid)["ok"] is True


def test_replace_moves_changed_old_binary_using_its_actual_digest(
    sandbox, fake_appimage, tmp_path
):
    from appimagectl import maintenance

    core = sandbox["core"]
    installed = core.op_install(fake_appimage)
    aid = installed["app_id"]
    binary = Path(installed["installed"]["binary"])
    changed = binary.read_bytes() + b"partial"
    binary.write_bytes(changed)
    fixed = binary.read_bytes() + b"fixed"
    source = tmp_path / binary.name
    source.write_bytes(fixed)

    preview = core.op_replace(aid, source, dry_run=True)
    assert preview["plan"]["reuse_in_place"] is False
    assert preview["plan"]["trash_old"] is not None
    result = core.op_replace(aid, source, expected_plan=preview["plan"])

    assert Path(result["old_binary_trashed"]).read_bytes() == changed
    assert binary.read_bytes() == fixed
    assert sandbox["manifest"].Manifest.load(aid).sha256 == hashlib.sha256(fixed).hexdigest()
    assert maintenance.op_verify(aid)["ok"] is True


def test_replace_rolls_back_on_manifest_io_error(sandbox, managed_versions, monkeypatch):
    old, source = managed_versions
    manifest_class = sandbox["manifest"].Manifest
    manifest = manifest_class.path_for("example")
    launcher = sandbox["desktop"].desktop_path_for("example")
    before = old.read_bytes(), launcher.read_bytes(), manifest.read_bytes()

    def cannot_save(_):
        raise OSError("simulated write failure")

    monkeypatch.setattr(manifest_class, "save", cannot_save)
    core = sandbox["core"]
    with pytest.raises(core.OperationError, match="simulated write failure"):
        core.op_replace("example", source)
    assert (old.read_bytes(), launcher.read_bytes(), manifest.read_bytes()) == before
    assert sorted(sandbox["store"].iterdir()) == [old]


def test_replace_refuses_a_different_publisher(sandbox, managed_versions, monkeypatch):
    from appimagectl import appimage

    old, source = managed_versions
    extract = appimage._extract

    def metadata(path, pattern, destination):
        result = extract(path, pattern, destination)
        if result and pattern == "resources/app-update.yml":
            (destination / "squashfs-root" / pattern).write_text(
                "provider: github\nowner: another-publisher\nrepo: example\n"
            )
        return result

    monkeypatch.setattr(appimage, "_extract", metadata)
    core = sandbox["core"]
    with pytest.raises(core.OperationError, match="publisher"):
        core.op_replace("example", source)
    assert old.is_file()
    assert sorted(sandbox["store"].iterdir()) == [old]


def test_uptodate_download_plan_can_repair_missing_binary(sandbox, managed_versions, monkeypatch):
    from appimagectl import updates

    old, _ = managed_versions
    old.unlink()
    name = "Example-0.6.0-x86_64.AppImage"
    url = f"https://github.com/publisher/example/releases/download/v0.6.0/{name}"

    def latest(url, *, timeout):
        assert url == "https://api.github.com/repos/publisher/example/releases/latest"
        return {
            "tag_name": "v0.6.0",
            "assets": [
                {
                    "name": name,
                    "browser_download_url": asset_url,
                    "size": 4160,
                    "digest": "sha256:" + "a" * 64,
                }
            ],
        }

    asset_url = url
    monkeypatch.setattr(updates, "_api_json", latest)
    monkeypatch.setattr(updates.platform, "machine", lambda: "x86_64")
    preview = updates.op_update("example", dry_run=True)
    assert preview["plan"]["download"] == url
    assert preview["plan"]["trash_old"] is None
    assert not list(sandbox["store"].iterdir())


@pytest.mark.parametrize("dry_run", [True, False])
def test_force_refuses_foreign_launcher(sandbox, fake_appimage, dry_run):
    core, desktop = sandbox["core"], sandbox["desktop"]
    foreign = desktop.desktop_path_for("example")
    foreign.parent.mkdir(parents=True)
    original = "[Desktop Entry]\nName=Other tool\nExec=/bin/true\nType=Application\n"
    foreign.write_text(original)
    with pytest.raises(core.OperationError, match="NOT managed"):
        core.op_install(fake_appimage, app_id="example", force=True, dry_run=dry_run)
    assert foreign.read_text() == original
    assert not list(sandbox["store"].iterdir())


def _symlink_store(sandbox):
    store = sandbox["store"]
    real = sandbox["home"] / "real-applications"
    store.rename(real)
    store.symlink_to(real, target_is_directory=True)
    return real


def test_replace_reconciles_external_change_in_symlinked_store(sandbox, fake_appimage):
    from appimagectl import maintenance

    real = _symlink_store(sandbox)
    core = sandbox["core"]
    installed = core.op_install(fake_appimage)
    aid = installed["app_id"]
    binary = Path(installed["binary"])
    assert binary.resolve() == real / fake_appimage.name
    new_bytes = binary.read_bytes() + b"external update"
    binary.write_bytes(new_bytes)

    preview = core.op_replace(aid, binary, dry_run=True)
    assert preview["plan"]["reuse_in_place"] is True
    assert preview["plan"]["trash_old"] is None
    result = core.op_replace(aid, binary, expected_plan=preview["plan"])
    assert result["old_binary_trashed"] is None
    assert binary.read_bytes() == new_bytes
    assert maintenance.op_verify(aid)["ok"] is True


def test_force_reinstall_in_symlinked_store_with_move_keeps_binary(sandbox, fake_appimage):
    from appimagectl import maintenance

    _symlink_store(sandbox)
    core = sandbox["core"]
    installed = core.op_install(fake_appimage)
    binary = Path(installed["binary"])
    aid = installed["app_id"]

    preview = core.op_install(binary, app_id=aid, force=True, keep_source=False, dry_run=True)
    result = core.op_install(
        binary, app_id=aid, force=True, keep_source=False, expected_plan=preview["plan"]
    )
    assert result["installed"]["sha256_verified"] is True
    assert result["source_trashed"] is None
    assert preview["plan"]["trash_source"] is None
    assert binary.read_bytes() == fake_appimage.read_bytes()
    assert maintenance.op_verify(aid)["ok"] is True


@pytest.mark.parametrize("tryexec_mode", ["previous", "alias", "path_lookup", "custom"])
def test_replace_refreshes_only_previous_managed_tryexec(
    sandbox, build_appimage, tryexec_mode, monkeypatch
):
    from appimagectl import maintenance

    core, dsk = sandbox["core"], sandbox["desktop"]
    old_binary = build_appimage("Orbit", "1.0.0")
    old_binary.chmod(0o755)
    launcher = dsk.desktop_path_for("orbit")
    launcher.parent.mkdir(parents=True)
    alias = old_binary.with_name("orbit-alias")
    alias.symlink_to(old_binary)
    monkeypatch.setenv("PATH", str(old_binary.parent), prepend=":")
    old_tryexec = {
        "previous": old_binary,
        "alias": alias,
        "path_lookup": old_binary.name,
        "custom": Path("/usr/bin/true"),
    }
    action = "[Desktop Action Tools]\nName=Tools\nExec=/usr/bin/true\n"
    launcher.write_text(
        f'[Desktop Entry]\nName=Orbit\nExec="{old_binary}" %U\n'
        f"TryExec={old_tryexec[tryexec_mode]}\nType=Application\nActions=Tools;\n\n{action}"
    )

    def shell_registration():
        # Query GIO in a fresh process: it caches XDG directories in each process.
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json; from appimagectl.desktop import registered_in_shell; "
                "print(json.dumps(registered_in_shell('orbit')))",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    assert core.op_adopt("orbit")["ok"] is True
    assert maintenance.op_verify("orbit")["ok"] is True
    registered_before = shell_registration()
    assert registered_before in (True, None)

    staged = build_appimage("Orbit", "2.0.0")
    result = core.op_replace("orbit", staged)
    target = sandbox["store"] / staged.name
    assert result["binary"] == str(target)
    expected_tryexec = "/usr/bin/true" if tryexec_mode == "custom" else str(target)
    assert dsk.read_desktop_key(launcher, "TryExec") == expected_tryexec
    assert launcher.read_text().endswith(action)
    assert not old_binary.exists()
    assert maintenance.op_verify("orbit")["ok"] is True
    assert shell_registration() == registered_before


def test_update_info_matches_real_binutils_layout(fake_appimage, tmp_path):
    import shutil
    import subprocess

    from appimagectl import appimage

    if not shutil.which("objcopy") or not shutil.which("readelf"):
        pytest.skip("GNU binutils not installed")
    section = tmp_path / "update-info"
    expected = "gh-releases-zsync|example|desktop.app|latest|Example-*.AppImage.zsync"
    section.write_bytes(expected.encode() + b"\x00" * 19)
    # objcopy needs an ELF with section headers, not the magic-only test fixture.
    executable = tmp_path / "with-info"
    subprocess.run(
        ["objcopy", "--add-section", f".upd_info={section}", "/usr/bin/true", executable],
        check=True,
    )
    with executable.open("r+b") as stream:
        stream.seek(8)
        stream.write(fake_appimage.read_bytes()[8:11])
    assert appimage.inspect(executable, deep=False).update_information == expected
