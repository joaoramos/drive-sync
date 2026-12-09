import io
import os
from pathlib import Path

import pytest

import drivesync.apply as apply_mod
from drivesync.apply import TMP_DIR, CopyProblem, copy_verified
from drivesync.cli import EXIT_OK, EXIT_PAUSED, EXIT_USAGE, main

T0 = 1_700_000_000


def fake_uuid(path: Path):
    return f"uuid-{path.name}"


def put(root: Path, rel: str, content: str = "data", mtime: int = T0) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    os.utime(p, (mtime, mtime))
    return p


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def env(tmp_path):
    volumes = tmp_path / "Volumes"
    primary = volumes / "Main"
    backup = volumes / "Old"
    primary.mkdir(parents=True)
    backup.mkdir()
    base = ["--volumes-dir", str(volumes), "--config", str(tmp_path / "config.json")]
    main(base + ["set-primary", str(primary)], uuid_lookup=fake_uuid, out=io.StringIO())
    return base, primary, backup


def sync(base, *argv, answers="1\ny\n", tty=True):
    out, err = io.StringIO(), io.StringIO()
    inp = Terminal(answers) if tty else io.StringIO(answers)
    code = main(base + ["sync", *argv], uuid_lookup=fake_uuid, out=out, err=err, inp=inp)
    return code, out.getvalue(), err.getvalue()


def snapshot(root: Path):
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_copies_and_updates_with_dates_kept(env):
    base, primary, backup = env
    put(primary, "Photos/new.jpg", "new photo", mtime=T0 + 10)
    put(primary, "Photos/a/b/deep.jpg", "deep")
    put(primary, "Photos/changed.jpg", "version two", mtime=T0 + 100)
    put(backup, "Photos/changed.jpg", "v1", mtime=T0)
    before = snapshot(primary)

    code, out, _ = sync(base)
    assert code == EXIT_OK, out
    assert "copied 2, updated 1" in out
    assert (backup / "Photos/new.jpg").read_text() == "new photo"
    assert (backup / "Photos/a/b/deep.jpg").read_text() == "deep"
    assert (backup / "Photos/changed.jpg").read_text() == "version two"
    assert (backup / "Photos/new.jpg").stat().st_mtime == T0 + 10
    assert snapshot(primary) == before  # primary untouched
    assert list((backup / TMP_DIR).iterdir()) == []

    # A second run finds nothing to do.
    code, out, _ = sync(base)
    assert "Nothing to change on this backup" in out


def test_answering_no_changes_nothing(env):
    base, primary, backup = env
    put(primary, "Photos/new.jpg")
    (backup / "Photos").mkdir()
    code, out, _ = sync(base, answers="1\nn\n")
    assert "Nothing was changed" in out
    assert not (backup / "Photos/new.jpg").exists()


def test_needs_yes_without_a_terminal(env):
    base, primary, backup = env
    put(primary, "Photos/new.jpg")
    (backup / "Photos").mkdir()
    code, _, err = sync(base, tty=False)
    assert code == EXIT_USAGE
    assert "--yes" in err
    code, out, _ = sync(base, "--yes", tty=False)
    assert code == EXIT_OK
    assert (backup / "Photos/new.jpg").exists()


def test_backup_ends_up_identical_to_primary(env):
    base, primary, backup = env
    put(primary, "Docs/a.txt", "old", mtime=T0)
    put(backup, "Docs/a.txt", "edited on backup", mtime=T0 + 3600)
    put(backup, "Docs/mine.txt", "only here")
    put(primary, "Docs/new.txt", "new")
    sync(base, "--yes")
    files = lambda root: sorted(
        str(p.relative_to(root)) for p in (root / "Docs").rglob("*") if p.is_file()
    )
    assert files(backup) == files(primary) == ["Docs/a.txt", "Docs/new.txt"]
    assert (backup / "Docs/a.txt").read_text() == "old"


def test_pause_and_resume(env, monkeypatch):
    base, primary, backup = env
    for i in range(5):
        put(primary, f"Photos/{i}.jpg", f"photo {i}")
    (backup / "Photos").mkdir()

    real = apply_mod.copy_verified
    calls = {"n": 0}

    def interrupt_third(*a, **k):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return real(*a, **k)

    monkeypatch.setattr(apply_mod, "copy_verified", interrupt_third)
    code, _, err = sync(base, "--yes")
    assert code == EXIT_PAUSED
    assert "Paused after 2 files" in err
    assert len(list((backup / "Photos").iterdir())) == 2

    monkeypatch.setattr(apply_mod, "copy_verified", real)
    code, out, _ = sync(base, "--yes")
    assert code == EXIT_OK
    assert "copied 3, updated 0" in out
    assert sorted(p.name for p in (backup / "Photos").iterdir()) == [f"{i}.jpg" for i in range(5)]


def test_leftover_temp_files_are_cleaned(env):
    base, primary, backup = env
    put(primary, "Photos/new.jpg")
    (backup / "Photos").mkdir()
    put(backup, f"{TMP_DIR}/dead.part", "half a file")
    sync(base, "--yes")
    assert list((backup / TMP_DIR).iterdir()) == []


def test_bad_copy_is_not_put_in_place(env, tmp_path, monkeypatch):
    _, primary, backup = env
    src = put(primary, "Photos/a.jpg", "good bytes")
    dst = backup / "Photos/a.jpg"
    tmp = backup / TMP_DIR
    tmp.mkdir(parents=True)
    monkeypatch.setattr(apply_mod, "hash_file", lambda p, on_bytes=None: "corrupt")
    with pytest.raises(CopyProblem, match="did not match"):
        copy_verified(src, dst, tmp)
    assert not dst.exists()
    assert list(tmp.iterdir()) == []


def test_wrong_stored_checksum_is_refused(env):
    _, primary, backup = env
    src = put(primary, "Photos/a.jpg", "bytes")
    tmp = backup / TMP_DIR
    tmp.mkdir(parents=True)
    with pytest.raises(CopyProblem, match="stored checksum"):
        copy_verified(src, backup / "Photos/a.jpg", tmp, expected_hash="0" * 64)
    assert not (backup / "Photos/a.jpg").exists()


def test_checksum_mode_sync(env):
    base, primary, backup = env
    put(primary, "Docs/a.txt", "AAAA")
    put(backup, "Docs/a.txt", "BBBB")  # same size and date, different bytes
    code, out, _ = sync(base, answers="2\ny\n")
    assert code == EXIT_OK
    assert "updated 1" in out
    assert (backup / "Docs/a.txt").read_text() == "AAAA"


def test_mass_change_needs_confirmation(env):
    base, primary, backup = env
    for i in range(25):
        put(primary, f"Docs/{i}.txt", f"new content {i}", mtime=T0 + 60)
        put(backup, f"Docs/{i}.txt", "old", mtime=T0)
    code, out, _ = sync(base, "--yes")
    assert "Use --allow-mass-change" in out
    assert (backup / "Docs/0.txt").read_text() == "old"
    code, out, _ = sync(base, "--yes", "--allow-mass-change")
    assert (backup / "Docs/0.txt").read_text() == "new content 0"
