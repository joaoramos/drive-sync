import io
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from drivesync.apply import TRASH_DIR, expired_trash, purge_trash
from drivesync.cli import EXIT_OK, main
from drivesync.drives import Drive

T0 = 1_700_000_000


def fake_uuid(path: Path):
    return f"uuid-{path.name}"


def put(root: Path, rel: str, content: str = "data", mtime: int = T0) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    os.utime(p, (mtime, mtime))
    return p


@pytest.fixture
def env(tmp_path):
    volumes = tmp_path / "Volumes"
    primary = volumes / "Main"
    backup = volumes / "Old"
    primary.mkdir(parents=True)
    backup.mkdir()
    # A backup holds the root folders that exist on it.
    (backup / "Photos").mkdir()
    (backup / "Docs").mkdir()
    base = ["--volumes-dir", str(volumes), "--config", str(tmp_path / "config.json")]
    main(base + ["set-primary", str(primary)], uuid_lookup=fake_uuid, out=io.StringIO())
    return base, primary, backup


def sync(base, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(base + ["sync", "--yes", *argv], uuid_lookup=fake_uuid, out=out, err=err, inp=io.StringIO())
    return code, out.getvalue()


def trash_today(backup: Path) -> Path:
    return backup / TRASH_DIR / date.today().isoformat()


def test_deleted_on_primary_goes_to_trash(env):
    base, primary, backup = env
    put(primary, "Photos/keep.jpg", "k")
    gone = put(primary, "Photos/2019/old.jpg", "old photo")
    sync(base)  # first run copies both and records history
    assert (backup / "Photos/2019/old.jpg").exists()

    gone.unlink()
    code, out = sync(base)
    assert code == EXIT_OK, out
    assert "sent 1 to trash" in out
    assert not (backup / "Photos/2019/old.jpg").exists()
    assert not (backup / "Photos/2019").exists()  # empty folder removed
    assert (trash_today(backup) / "Photos/2019/old.jpg").read_text() == "old photo"
    assert (backup / "Photos/keep.jpg").exists()

    code, out = sync(base)
    assert "Nothing to change" in out


def test_trash_keeps_both_when_same_name_twice(env):
    base, primary, backup = env
    p = put(primary, "Docs/a.txt", "first")
    sync(base)
    p.unlink()
    sync(base)
    put(primary, "Docs/a.txt", "second", mtime=T0 + 50)
    sync(base)
    (primary / "Docs/a.txt").unlink()
    sync(base)
    names = sorted(f.name for f in (trash_today(backup) / "Docs").iterdir())
    assert names == ["a (2).txt", "a.txt"]


def test_move_on_primary_moves_on_backup(env):
    base, primary, backup = env
    put(primary, "Photos/trip.jpg", "same bytes")
    sync(base)
    (primary / "Photos/2024").mkdir()
    os.rename(primary / "Photos/trip.jpg", primary / "Photos/2024/trip.jpg")

    code, out = sync(base)
    assert "moved 1" in out and "copied 0" in out
    assert (backup / "Photos/2024/trip.jpg").read_text() == "same bytes"
    assert not (backup / "Photos/trip.jpg").exists()
    assert not trash_today(backup).exists()


def test_rename_detected_in_checksum_mode(env):
    base, primary, backup = env
    put(primary, "Photos/IMG_1.jpg", "same bytes")
    sync(base)
    os.rename(primary / "Photos/IMG_1.jpg", primary / "Photos/beach.jpg")
    code, out = sync(base, "--mode", "checksum")
    assert "moved 1" in out
    assert (backup / "Photos/beach.jpg").exists()
    assert not (backup / "Photos/IMG_1.jpg").exists()


def test_backup_only_files_go_to_trash(env):
    base, primary, backup = env
    put(primary, "Photos/a.jpg", "a")
    put(backup, "Photos/mine.jpg", "only on backup")
    put(backup, "Photos/old/x.jpg", "x")
    code, out = sync(base)
    assert "sent 2 to trash" in out
    assert not (backup / "Photos/mine.jpg").exists()
    assert not (backup / "Photos/old").exists()
    assert (trash_today(backup) / "Photos/mine.jpg").read_text() == "only on backup"
    assert (trash_today(backup) / "Photos/old/x.jpg").read_text() == "x"
    # The backup's root folder holds exactly what the primary's does.
    assert sorted(p.name for p in (backup / "Photos").iterdir()) == ["a.jpg"]


def test_newer_on_backup_is_replaced_and_kept_in_trash(env):
    base, primary, backup = env
    put(primary, "Docs/a.txt", "primary version", mtime=T0)
    put(backup, "Docs/a.txt", "edited on the backup", mtime=T0 + 3600)
    code, out = sync(base)
    assert code == EXIT_OK, out
    assert "updated 1" in out and "sent 1 to trash" in out
    assert (backup / "Docs/a.txt").read_text() == "primary version"
    assert (trash_today(backup) / "Docs/a.txt").read_text() == "edited on the backup"
    assert (primary / "Docs/a.txt").read_text() == "primary version"


def test_hidden_tool_and_system_folders_are_kept(env):
    base, primary, backup = env
    put(primary, "Photos/a.jpg", "a")
    put(backup, "Photos/.DS_Store", "finder")
    put(backup, ".Spotlight-V100/store", "index")
    sync(base)
    assert (backup / "Photos/.DS_Store").exists()
    assert (backup / ".Spotlight-V100/store").exists()


def test_expired_trash_is_emptied(env):
    base, primary, backup = env
    old_day = (date.today() - timedelta(days=91)).isoformat()
    recent_day = (date.today() - timedelta(days=89)).isoformat()
    put(backup, f"{TRASH_DIR}/{old_day}/Photos/x.jpg", "x" * 100)
    put(backup, f"{TRASH_DIR}/{recent_day}/Photos/y.jpg", "y")
    put(backup, f"{TRASH_DIR}/not-a-date/z.jpg", "z")
    put(primary, "Photos/a.jpg")

    out = io.StringIO()
    main(base + ["plan"], uuid_lookup=fake_uuid, out=out, err=io.StringIO(), inp=io.StringIO())
    assert "Trash older than 90 days to empty: 1 files, 100 B" in out.getvalue()
    assert (backup / TRASH_DIR / old_day).exists()  # plan changes nothing

    code, text = sync(base)
    assert "emptied 1 old trash files" in text
    assert not (backup / TRASH_DIR / old_day).exists()
    assert (backup / TRASH_DIR / recent_day / "Photos/y.jpg").exists()
    assert (backup / TRASH_DIR / "not-a-date/z.jpg").exists()


def test_purge_refuses_paths_outside_trash(tmp_path):
    drive = Drive("Old", tmp_path, "u", 0, 0)
    elsewhere = tmp_path / "Photos"
    elsewhere.mkdir()
    exp = expired_trash(drive)
    exp.folders.append(elsewhere)
    with pytest.raises(RuntimeError):
        purge_trash(drive, exp)
    assert elsewhere.exists()


def test_primary_never_changes(env):
    base, primary, backup = env
    put(primary, "Photos/a.jpg", "a")
    put(primary, "Photos/b.jpg", "b")
    sync(base)
    (primary / "Photos/b.jpg").unlink()
    before = sorted((p.relative_to(primary), p.stat().st_mtime_ns) for p in primary.rglob("*"))
    sync(base)
    after = sorted((p.relative_to(primary), p.stat().st_mtime_ns) for p in primary.rglob("*"))
    assert before == after
    assert not (primary / ".drivesync").exists()


def test_root_folders_not_on_primary_go_to_trash(env):
    base, primary, backup = env
    put(primary, "Photos/a.jpg", "a")
    put(backup, "Old Stuff/deep/x.txt", "x")
    put(backup, "Old Stuff/.DS_Store", "finder")
    (backup / "Empty Folder" / "sub").mkdir(parents=True)

    out = io.StringIO()
    main(base + ["plan"], uuid_lookup=fake_uuid, out=out, err=io.StringIO(), inp=io.StringIO())
    text = out.getvalue()
    # The fixture's backup also has an empty Docs folder the primary lacks.
    assert "going to trash whole: Docs, Empty Folder, Old Stuff" in text
    assert "Old Stuff/deep/x.txt  (root folder not on the primary)" in text
    assert (backup / "Old Stuff/deep/x.txt").exists()  # plan changes nothing

    code, out_text = sync(base)
    assert code == EXIT_OK, out_text
    assert not (backup / "Old Stuff").exists()
    assert not (backup / "Empty Folder").exists()
    assert (trash_today(backup) / "Old Stuff/deep/x.txt").read_text() == "x"
    # Only the primary's root folders (plus the tool's own folder) remain.
    assert sorted(p.name for p in backup.iterdir()) == [".drivesync", "Photos"]


def test_drive_sharing_no_folder_with_primary_is_untouched(tmp_path):
    volumes = tmp_path / "Volumes"
    primary = volumes / "Main"
    other = volumes / "Camera Card"
    put(primary, "Photos/a.jpg", "a")
    put(other, "DCIM/img.jpg", "photo")
    base = ["--volumes-dir", str(volumes), "--config", str(tmp_path / "config.json")]
    main(base + ["set-primary", str(primary)], uuid_lookup=fake_uuid, out=io.StringIO())
    code, text = sync(base)
    assert (other / "DCIM/img.jpg").exists()
    assert not (other / ".drivesync").exists()
