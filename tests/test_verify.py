import io
import os
from pathlib import Path

import pytest

import drivesync.verify as verify_mod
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


def corrupt(path: Path, content: str) -> None:
    """Change the bytes but keep the size and date, like bit rot."""
    st = path.stat()
    assert len(content) == st.st_size
    path.write_text(content)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


@pytest.fixture
def env(tmp_path):
    volumes = tmp_path / "Volumes"
    primary = volumes / "Main"
    backup = volumes / "Old"
    primary.mkdir(parents=True)
    (backup / "Photos").mkdir(parents=True)
    base = ["--volumes-dir", str(volumes), "--config", str(tmp_path / "config.json")]
    main(base + ["set-primary", str(primary)], uuid_lookup=fake_uuid, out=io.StringIO())
    return base, primary, backup


def run(base, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(base + list(argv), uuid_lookup=fake_uuid, out=out, err=err, inp=io.StringIO())
    return code, out.getvalue(), err.getvalue()


def test_clean_backup_verifies(env):
    base, primary, backup = env
    for i in range(3):
        put(primary, f"Photos/{i}.jpg", f"photo {i}")
    run(base, "sync", "--yes")
    code, out, _ = run(base, "verify", "--yes")
    assert code == EXIT_OK, out
    assert "Checked 3 files" in out and "3 good, 0 bad" in out
    assert "Last full verify: never" in out
    code, out, _ = run(base, "verify", "--yes")
    assert "Last full verify: 20" in out  # a date


def test_detects_bit_rot_and_repairs(env):
    base, primary, backup = env
    put(primary, "Photos/a.jpg", "good bytes")
    put(primary, "Photos/b.jpg", "fine")
    run(base, "sync", "--yes")
    corrupt(backup / "Photos/a.jpg", "bad! bytes")

    code, out, _ = run(base, "verify", "--yes")
    assert code == EXIT_USAGE
    assert "1 good, 1 bad" in out
    assert "BAD  Photos/a.jpg  (changed since it was copied" in out
    assert "--repair" in out
    assert (backup / "Photos/a.jpg").read_text() == "bad! bytes"

    # Still reported on the next verify, until it is fixed.
    code, out, _ = run(base, "verify", "--yes")
    assert "BAD  Photos/a.jpg" in out

    code, out, _ = run(base, "verify", "--yes", "--repair")
    assert "Repaired 1 files" in out
    assert code == EXIT_OK
    assert (backup / "Photos/a.jpg").read_text() == "good bytes"
    assert (primary / "Photos/a.jpg").read_text() == "good bytes"


def test_files_from_before_the_tool_are_compared_with_primary(env):
    base, primary, backup = env
    put(primary, "Photos/same.jpg", "identical")
    put(backup, "Photos/same.jpg", "identical")
    put(primary, "Photos/diff.jpg", "AAAA")
    put(backup, "Photos/diff.jpg", "BBBB")  # same size and date
    put(backup, "Photos/extra.jpg", "only here")
    code, out, _ = run(base, "verify", "--yes")
    assert "1 good, 1 bad" in out
    assert "BAD  Photos/diff.jpg  (different from the primary's copy)" in out
    assert "1 files have no copy of the same size on the primary" in out


def test_bad_copy_found_by_verify_is_fixed_by_next_sync(env):
    base, primary, backup = env
    put(primary, "Photos/a.jpg", "good bytes")
    run(base, "sync", "--yes")
    corrupt(backup / "Photos/a.jpg", "bad! bytes")
    run(base, "verify", "--yes")
    code, out, _ = run(base, "sync", "--yes")  # quick mode is enough: the file is flagged
    assert "updated 1" in out
    assert (backup / "Photos/a.jpg").read_text() == "good bytes"


def test_pause_and_resume(env, monkeypatch):
    base, primary, backup = env
    for i in range(5):
        put(primary, f"Photos/{i}.jpg", f"photo {i}")
    run(base, "sync", "--yes")

    real = verify_mod.hash_file
    calls = {"n": 0}

    def interrupt_fourth(path, on_bytes=None):
        calls["n"] += 1
        if calls["n"] == 4:
            raise KeyboardInterrupt
        return real(path, on_bytes)

    monkeypatch.setattr(verify_mod, "hash_file", interrupt_fourth)
    code, _, err = run(base, "verify", "--yes")
    assert code == EXIT_PAUSED
    assert "Paused" in err

    monkeypatch.setattr(verify_mod, "hash_file", real)
    code, out, _ = run(base, "verify", "--yes")
    assert "Resuming: 3 files were already checked" in out
    assert "Checked 2 files" in out

    # Once finished, the next run checks everything again.
    code, out, _ = run(base, "verify", "--yes")
    assert "Checked 5 files" in out


def test_repair_needs_yes_without_a_terminal(env):
    base, primary, backup = env
    code, _, err = run(base, "verify", "--repair")
    assert code == EXIT_USAGE
    assert "--yes" in err
