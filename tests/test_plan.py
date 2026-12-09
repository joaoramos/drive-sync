import io
import os
from pathlib import Path

import pytest

from drivesync.catalog import Catalog
from drivesync.cli import EXIT_OK, main
from drivesync.drives import discover_drives
from drivesync.mapping import startup
from drivesync.plan import CHECKSUM, QUICK
from drivesync.run import Paused, compute_hashes, estimate_checksum, make_plans, scan

T0 = 1_700_000_000  # a fixed modification time, in seconds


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
    main_drive = volumes / "Main"
    backup = volumes / "Old"
    main_drive.mkdir(parents=True)
    backup.mkdir()
    return tmp_path, volumes, main_drive, backup


def plan_for(volumes, catalog_path, mode=QUICK):
    drives = discover_drives(volumes, fake_uuid)
    fmap = startup(drives, "uuid-Main")
    catalog = Catalog(catalog_path)
    try:
        scanned = scan(catalog, fmap, fmap.backups)
        if mode == CHECKSUM:
            compute_hashes(catalog, scanned, estimate_checksum(scanned, measure=False))
        (plan,) = make_plans(scanned, mode)
    finally:
        catalog.close()
    return plan


def paths(plan, kind):
    acts = plan.of(kind)
    if kind == "move":
        return sorted((a.from_path, a.backup_path) for a in acts)
    return sorted(a.backup_path for a in acts)


def test_first_run_buckets(env):
    tmp, volumes, primary, backup = env
    put(primary, "Photos/same.jpg", "a")
    put(primary, "Photos/new.jpg", "brand new")
    put(primary, "Photos/changed.jpg", "longer content now")
    put(backup, "Photos/same.jpg", "a")
    put(backup, "Photos/changed.jpg", "old")
    put(backup, "Photos/stray.jpg", "only here")
    put(backup, "Photos/.DS_Store", "junk")
    put(primary, "Music/song.mp3", "not on this backup")  # folder not on the backup

    plan = plan_for(volumes, tmp / "c.db")
    assert paths(plan, "copy") == ["Photos/new.jpg"]
    assert paths(plan, "update") == ["Photos/changed.jpg"]
    # never on the primary: still trashed, so the backup matches the primary
    assert paths(plan, "trash") == ["Photos/stray.jpg"]
    assert plan.of("trash")[0].reason == "not on the primary"
    assert all("Music" not in a.backup_path for a in plan.actions)


def test_deleted_on_primary_goes_to_trash(env):
    tmp, volumes, primary, backup = env
    gone = put(primary, "Photos/old.jpg", "x")
    put(backup, "Photos/old.jpg", "x")
    assert plan_for(volumes, tmp / "c.db").actions == []

    gone.unlink()
    plan = plan_for(volumes, tmp / "c.db")
    assert paths(plan, "trash") == ["Photos/old.jpg"]
    assert plan.of("trash")[0].reason == "deleted from the primary"


def test_moved_on_primary_is_a_move(env):
    tmp, volumes, primary, backup = env
    put(primary, "Photos/2024/trip.jpg", "same bytes")
    put(backup, "Photos/trip.jpg", "same bytes")
    plan = plan_for(volumes, tmp / "c.db")
    assert paths(plan, "move") == [("Photos/trip.jpg", "Photos/2024/trip.jpg")]
    assert paths(plan, "copy") == []


def test_renamed_file_is_a_move_only_in_checksum_mode(env):
    tmp, volumes, primary, backup = env
    put(primary, "Photos/beach.jpg", "same bytes")
    put(backup, "Photos/IMG_001.jpg", "same bytes")
    quick = plan_for(volumes, tmp / "c.db", QUICK)
    assert paths(quick, "move") == []
    assert paths(quick, "copy") == ["Photos/beach.jpg"]
    full = plan_for(volumes, tmp / "c.db", CHECKSUM)
    assert paths(full, "move") == [("Photos/IMG_001.jpg", "Photos/beach.jpg")]


def test_same_size_and_date_but_different_files_are_not_moves(env):
    tmp, volumes, primary, backup = env
    put(primary, "Photos/a.jpg", "AAAA")
    put(backup, "Photos/b.jpg", "BBBB")
    plan = plan_for(volumes, tmp / "c.db", CHECKSUM)
    assert paths(plan, "move") == []
    assert paths(plan, "copy") == ["Photos/a.jpg"]
    assert paths(plan, "trash") == ["Photos/b.jpg"]


def test_newer_on_backup_is_replaced_keeping_old_copy(env):
    tmp, volumes, primary, backup = env
    put(primary, "Docs/a.txt", "v1", mtime=T0)
    put(backup, "Docs/a.txt", "v2 edited", mtime=T0 + 3600)
    plan = plan_for(volumes, tmp / "c.db")
    assert paths(plan, "update") == ["Docs/a.txt"]
    assert plan.of("update")[0].keep_old is True


def test_checksum_mode_catches_same_size_same_date_change(env):
    tmp, volumes, primary, backup = env
    put(primary, "Docs/a.txt", "AAAA")
    put(backup, "Docs/a.txt", "BBBB")  # same size, same date, different bytes
    assert plan_for(volumes, tmp / "c.db", QUICK).actions == []
    plan = plan_for(volumes, tmp / "c.db", CHECKSUM)
    assert paths(plan, "update") == ["Docs/a.txt"]


def test_checksums_are_cached_between_runs(env):
    tmp, volumes, primary, backup = env
    put(primary, "Docs/a.txt", "same")
    put(backup, "Docs/a.txt", "same")
    plan_for(volumes, tmp / "c.db", CHECKSUM)

    drives = discover_drives(volumes, fake_uuid)
    fmap = startup(drives, "uuid-Main")
    catalog = Catalog(tmp / "c.db")
    scanned = scan(catalog, fmap, fmap.backups)
    est = estimate_checksum(scanned, measure=False)
    catalog.close()
    assert est.total_bytes() == 0


def test_folder_name_case_differs(env):
    tmp, volumes, primary, backup = env
    put(primary, "Photos/new.jpg", "n")
    (backup / "photos").mkdir()
    plan = plan_for(volumes, tmp / "c.db")
    assert paths(plan, "copy") == ["photos/new.jpg"]


def test_space_and_mass_change_flags(env):
    tmp, volumes, primary, backup = env
    for i in range(25):
        put(primary, f"Docs/{i}.txt", f"new content {i}")
        put(backup, f"Docs/{i}.txt", "old")
    plan = plan_for(volumes, tmp / "c.db")
    assert len(plan.of("update")) == 25
    assert plan.mass_change is True
    plan.free_bytes = 10
    assert plan.fits is False


def test_pause_keeps_finished_checksums(env, monkeypatch):
    tmp, volumes, primary, backup = env
    for name in ("a", "b", "c"):
        put(primary, f"Docs/{name}.txt", name * 10)
        put(backup, f"Docs/{name}.txt", name * 10)

    import drivesync.run as run_mod

    real_hash = run_mod.hash_file
    calls = {"n": 0}

    def flaky_hash(path, on_bytes=None):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return real_hash(path, on_bytes)

    monkeypatch.setattr(run_mod, "hash_file", flaky_hash)
    drives = discover_drives(volumes, fake_uuid)
    fmap = startup(drives, "uuid-Main")
    catalog = Catalog(tmp / "c.db")
    scanned = scan(catalog, fmap, fmap.backups)
    est = estimate_checksum(scanned, measure=False)
    assert len(est.primary_rows) + sum(len(r) for r in est.backup_rows.values()) == 6
    with pytest.raises(Paused):
        compute_hashes(catalog, scanned, est)
    catalog.close()

    # Resume: only the files not yet hashed are left.
    catalog = Catalog(tmp / "c.db")
    scanned = scan(catalog, fmap, fmap.backups)
    est = estimate_checksum(scanned, measure=False)
    catalog.close()
    assert len(est.primary_rows) + sum(len(r) for r in est.backup_rows.values()) == 4


def test_cli_plan_dry_run(env):
    tmp, volumes, primary, backup = env
    put(primary, "Photos/new.jpg", "n")
    put(backup, "Photos/stray.jpg", "s")
    base = ["--volumes-dir", str(volumes), "--config", str(tmp / "config.json")]
    assert main(base + ["set-primary", str(primary)], uuid_lookup=fake_uuid, out=io.StringIO()) == EXIT_OK

    out, err = io.StringIO(), io.StringIO()
    # stdin is not a terminal, so no question is asked and quick mode is used
    code = main(base + ["plan"], uuid_lookup=fake_uuid, out=out, err=err, inp=io.StringIO())
    text = out.getvalue()
    assert code == EXIT_OK
    assert "Backup Old  (quick mode, dry run: nothing was changed)" in text
    assert "Photos/new.jpg" in text
    assert "Photos/stray.jpg  (not on the primary)" in text
    assert not (backup / "Photos" / "new.jpg").exists()


def test_cli_asks_for_mode_on_a_terminal(env):
    tmp, volumes, primary, backup = env
    put(primary, "Docs/a.txt", "AAAA")
    put(backup, "Docs/a.txt", "BBBB")
    base = ["--volumes-dir", str(volumes), "--config", str(tmp / "config.json")]
    main(base + ["set-primary", str(primary)], uuid_lookup=fake_uuid, out=io.StringIO())

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    out = io.StringIO()
    code = main(base + ["plan"], uuid_lookup=fake_uuid, out=out, err=io.StringIO(), inp=Terminal("2\n"))
    text = out.getvalue()
    assert code == EXIT_OK
    assert "1) Quick (size and date)" in text
    assert "2) Checksum                reads 8 B" in text
    assert "(checksum mode" in text
    assert "Docs/a.txt" in text
