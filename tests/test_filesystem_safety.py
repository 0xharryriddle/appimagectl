"""Regression tests for ownership, preview and failed writes in a private XDG tree."""

import contextlib
from pathlib import Path

import pytest


def test_uninstall_does_not_overwrite_prior_trash(sandbox, fake_appimage):
    core, paths = sandbox["core"], sandbox["paths"]
    result = core.op_install(fake_appimage)
    binary = Path(result["installed"]["binary"])
    paths.TRASH_DIR.mkdir()
    earlier = paths.TRASH_DIR / binary.name
    earlier.write_bytes(b"previously retained")
    planned = core.op_uninstall(result["app_id"], dry_run=True)["plan"]
    assert planned["trash"]["to"] != str(earlier)
    receipt = core.op_uninstall(result["app_id"], expected_plan=planned)
    assert Path(receipt["trashed_binary"]).read_bytes() == fake_appimage.read_bytes()
    assert earlier.read_bytes() == b"previously retained"


def test_replaced_binary_requires_explicit_reconciliation(sandbox, fake_appimage):
    core = sandbox["core"]
    installed = core.op_install(fake_appimage)
    aid = installed["app_id"]
    binary = Path(installed["installed"]["binary"])
    binary.write_bytes(binary.read_bytes() + b"publisher rebuilt in place")
    with pytest.raises(core.OperationError, match="recorded hash"):
        core.op_uninstall(aid, dry_run=True)
    with pytest.raises(core.OperationError, match="recorded hash"):
        core.op_uninstall(aid)
    assert binary.is_file()
    core.op_replace(aid, binary)
    from appimagectl.maintenance import op_verify

    assert op_verify(aid)["ok"]


def test_refuses_second_mutation_while_writer_lock_is_held(sandbox, fake_appimage):
    from appimagectl import fileops

    core = sandbox["core"]
    with fileops.writer(False):
        assert core.op_install(fake_appimage, dry_run=True)["dry_run"]
        with pytest.raises(core.OperationError, match="mutation is in progress"):
            core.op_install(fake_appimage)
    assert not list(sandbox["store"].iterdir())
    assert core.op_install(fake_appimage)["ok"]


def test_invalid_manifest_never_becomes_a_fresh_install(sandbox, fake_appimage):
    core, manifests = sandbox["core"], sandbox["manifest"]
    path = manifests.Manifest.path_for("demo")
    path.parent.mkdir()
    path.write_bytes(b'{"app_id":"demo","icon_files":{}}')
    with pytest.raises(core.OperationError, match="invalid manifest"):
        core.op_install(fake_appimage, app_id="demo", force=True)
    assert path.read_bytes() == b'{"app_id":"demo","icon_files":{}}'
    assert core.op_list()["invalid_manifests"] == ["demo"]


def test_install_rechecks_sha_after_confirmation(sandbox, fake_appimage):
    core = sandbox["core"]
    prepared = core.op_install(fake_appimage, dry_run=True)
    fake_appimage.write_bytes(fake_appimage.read_bytes() + b"different release")
    with pytest.raises(core.OperationError, match="expected digest"):
        core.op_install(
            fake_appimage, expected_sha=prepared["app"]["sha256"], expected_plan=prepared["plan"]
        )
    assert not list(sandbox["store"].iterdir())


def test_trash_empty_displays_exact_inventory_before_deleting(sandbox, fake_appimage):
    from appimagectl import cli, maintenance

    core, paths = sandbox["core"], sandbox["paths"]
    installed = core.op_install(fake_appimage, keep_source=False)
    binary = Path(installed["source_trashed"])
    canary = paths.TRASH_DIR / "extra.txt"
    canary.write_bytes(b"known entry")
    events = []

    class Capture:
        def write(self, text):
            events.append((text, binary.exists(), canary.exists()))

        def flush(self):
            pass

    with contextlib.redirect_stderr(Capture()):
        assert cli.main(["--json", "trash", "empty", "--yes"]) == 0
    assert any(str(binary) in text and b and c for text, b, c in events)
    assert any(str(canary) in text and b and c for text, b, c in events)
    assert not binary.exists() and not canary.exists()
    assert maintenance.op_trash_list()["binaries_total"] == 0


def test_stale_launcher_target_fails_verification(sandbox, fake_appimage):
    from appimagectl import maintenance

    result = sandbox["core"].op_install(fake_appimage)
    desktop = Path(result["installed"]["desktop_file"])
    content = desktop.read_text()
    desktop.write_text(content.replace(result["installed"]["binary"], "/bin/true"))
    check = maintenance.op_verify(result["app_id"])
    assert check["ok"] is False
    assert not next(
        c["ok"] for c in check["checks"] if c["check"] == "desktop_target_and_provenance"
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_uninstall_refuses_manifest_binary_disagreeing_with_launcher(
    sandbox, fake_appimage, dry_run
):
    core, manifests = sandbox["core"], sandbox["manifest"]
    installed = core.op_install(fake_appimage)
    manifest = manifests.Manifest.load(installed["app_id"])
    manifest.appimage_path = str(fake_appimage)
    manifest_file = manifest.save()
    original_binary = Path(installed["binary"])
    launcher = Path(installed["desktop_file"])
    paths = (manifest_file, original_binary, launcher, fake_appimage)
    before = [p.read_bytes() for p in paths]

    with pytest.raises(core.OperationError, match="launcher disagrees"):
        core.op_uninstall(installed["app_id"], dry_run=dry_run)

    assert [p.read_bytes() for p in paths] == before
    assert not sandbox["paths"].TRASH_DIR.exists()


def test_clean_only_moves_directory_candidates(sandbox, fake_appimage):
    from appimagectl import maintenance

    core, paths = sandbox["core"], sandbox["paths"]
    result = core.op_install(fake_appimage, app_id="notes")
    path = paths.XDG_CONFIG_HOME / "notes"
    path.write_text("an unrelated user file named notes")
    appdata = paths.XDG_STATE_HOME / "notes"
    appdata.mkdir(parents=True)
    seed = appdata / "preferences"
    seed.write_text("fresh state")
    preview = maintenance.op_clean(result["app_id"])
    assert [p["path"] for p in preview["plan"]] == [str(appdata)]
    assert path.is_file() and seed.is_file()
    executed = maintenance.op_clean(result["app_id"], yes=True, expected_plan=preview["plan"])
    assert executed["moved_to_trash"][0]["to"] == preview["plan"][0]["to"]
    assert path.read_text() == "an unrelated user file named notes"
    assert not appdata.exists()
