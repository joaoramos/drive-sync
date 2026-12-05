import io
from pathlib import Path

import pytest

from drivesync.cli import EXIT_OK, EXIT_STARTUP, EXIT_USAGE, main
from drivesync.drives import discover_drives
from drivesync.mapping import StartupError, startup


def fake_uuid(path: Path):
    # Each fake drive's UUID is derived from its folder name.
    return f"uuid-{path.name}"


def make_drive(volumes: Path, name: str, folders=(), files=()):
    root = volumes / name
    root.mkdir(parents=True)
    for f in folders:
        (root / f).mkdir()
    for f in files:
        (root / f).write_text("x")
    return root


@pytest.fixture
def volumes(tmp_path):
    v = tmp_path / "Volumes"
    v.mkdir()
    return v


def run(volumes, tmp_path, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["--volumes-dir", str(volumes), "--config", str(tmp_path / "config.json"), *argv],
        uuid_lookup=fake_uuid,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_needs_at_least_two_drives(volumes):
    make_drive(volumes, "Main", ["Photos"])
    drives = discover_drives(volumes, fake_uuid)
    with pytest.raises(StartupError, match="At least two drives"):
        startup(drives, "uuid-Main")


def test_primary_must_be_connected(volumes):
    make_drive(volumes, "Old1", ["Photos"])
    make_drive(volumes, "Old2", ["Music"])
    drives = discover_drives(volumes, fake_uuid)
    with pytest.raises(StartupError, match="primary drive is not connected"):
        startup(drives, "uuid-Main")


def test_primary_must_be_set_up(volumes):
    make_drive(volumes, "Main", ["Photos"])
    make_drive(volumes, "Old1", ["Photos"])
    drives = discover_drives(volumes, fake_uuid)
    with pytest.raises(StartupError, match="No primary drive is set up"):
        startup(drives, None)


def test_maps_root_folders_by_name(volumes):
    make_drive(volumes, "Main", ["Photos", "Music", "Projects", ".Spotlight-V100"], ["notes.txt"])
    make_drive(volumes, "Old1", ["Photos", "Music", ".Trashes"])
    make_drive(volumes, "Old2", ["Photos", "Temp"])
    drives = discover_drives(volumes, fake_uuid)
    fmap = startup(drives, "uuid-Main")

    assert fmap.primary.name == "Main"
    assert list(fmap.copies) == ["Music", "Photos", "Projects"]
    assert [b.drive.name for b in fmap.copies["Photos"]] == ["Old1", "Old2"]
    assert [b.drive.name for b in fmap.copies["Music"]] == ["Old1"]
    assert fmap.unbacked == ["Projects"]
    assert [(b.drive.name, b.name) for b in fmap.unmatched] == [("Old2", "Temp")]


def test_case_and_unicode_differences_still_match(volumes):
    make_drive(volumes, "Main", ["Fotografias", "Música"])
    # decomposed "u + combining acute", as Mac OS Extended stores it, and a case change
    make_drive(volumes, "Old1", ["fotografias", "Música"])
    fmap = startup(discover_drives(volumes, fake_uuid), "uuid-Main")
    assert fmap.unbacked == []
    assert fmap.copies["Fotografias"][0].name_differs is True
    assert fmap.copies["Música"][0].name_differs is True


def test_symlinks_are_not_drives(volumes):
    make_drive(volumes, "Main", ["Photos"])
    make_drive(volumes, "Old1", ["Photos"])
    (volumes / "Macintosh HD").symlink_to("/")
    names = [d.name for d in discover_drives(volumes, fake_uuid)]
    assert names == ["Main", "Old1"]


def test_cli_set_primary_then_status(volumes, tmp_path):
    make_drive(volumes, "Main", ["Photos", "Music", "Projects"])
    make_drive(volumes, "Old1", ["Photos", "Temp"])

    code, out, err = run(volumes, tmp_path, "status")
    assert code == EXIT_STARTUP
    assert "No primary drive is set up" in err

    code, out, _ = run(volumes, tmp_path, "set-primary", str(volumes / "Main"))
    assert code == EXIT_OK
    assert "Nothing was written to the drive" in out
    assert not (volumes / "Main" / ".drivesync").exists()

    code, out, _ = run(volumes, tmp_path, "status")
    assert code == EXIT_OK
    assert "Primary  Main" in out
    assert "Backup   Old1" in out
    assert "Projects  NO BACKUP" in out
    assert "Old1/Temp" in out
    assert "1 of 3 primary root folders have at least one backup; 2 have none." in out


def test_cli_status_with_one_drive(volumes, tmp_path):
    make_drive(volumes, "Main", ["Photos"])
    run(volumes, tmp_path, "set-primary", str(volumes / "Main"))
    code, _, err = run(volumes, tmp_path)
    assert code == EXIT_STARTUP
    assert "At least two drives must be connected; found 1" in err


def test_cli_set_primary_rejects_unknown_path(volumes, tmp_path):
    make_drive(volumes, "Main")
    code, _, err = run(volumes, tmp_path, "set-primary", str(volumes / "Nope"))
    assert code == EXIT_USAGE
    assert "is not a connected drive" in err


def test_system_volumes_are_not_drives(volumes):
    make_drive(volumes, "Main", ["Photos"])
    make_drive(volumes, "Old1", ["Photos"])
    make_drive(volumes, "Recovery", ["staging"])
    from drivesync.drives import macos_is_system_volume

    names = [d.name for d in discover_drives(volumes, fake_uuid, is_system=lambda p: p.name == "Recovery")]
    assert names == ["Main", "Old1"]
    assert macos_is_system_volume(volumes / "Recovery") is True
