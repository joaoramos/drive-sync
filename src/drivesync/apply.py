"""Carrying out the copy and update part of a plan on one backup.

Every file is written the same way, so a pause, a crash or an unplugged cable
never leaves a half-written file where a good one should be:

1. Copy the primary file into `.drivesync/tmp/` on the backup, hashing the
   bytes as they are read.
2. Check the primary file did not change while it was being read.
3. Reread the temporary copy from the drive and check its checksum matches.
4. Give it the primary file's modified date, then rename it into place. A
   rename on the same drive is all-or-nothing.

The primary is only ever read. Moves and deletions (trash) are listed in the
plan but are not carried out yet.
"""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from drivesync.catalog import Catalog, FileRow
from drivesync.drives import Drive
from drivesync.plan import Action, Plan
from drivesync.run import Paused, Scanned
from drivesync.scan import hash_file, path_key, _open_uncached, CHUNK

WORK_DIR = ".drivesync"
TMP_DIR = f"{WORK_DIR}/tmp"
APPLIED_KINDS = ("copy", "update")


class DriveGone(Exception):
    """A drive disappeared in the middle of a run (for example, unplugged)."""


class CopyProblem(Exception):
    """One file could not be copied safely; the run carries on with the rest."""


@dataclass
class Progress:
    files_done: int
    files_total: int
    bytes_done: int
    bytes_total: int
    current: str


@dataclass
class ApplyResult:
    backup_name: str
    copied: int = 0
    updated: int = 0
    bytes_written: int = 0
    skipped: List[Tuple[str, str]] = field(default_factory=list)  # (path, reason)

    @property
    def done(self) -> int:
        return self.copied + self.updated


def _clean_tmp(backup: Drive) -> Path:
    tmp = backup.path / TMP_DIR
    tmp.mkdir(parents=True, exist_ok=True)
    for leftover in tmp.glob("*.part"):
        try:
            leftover.unlink()
        except OSError:
            pass
    return tmp


def copy_verified(
    src: Path,
    dst: Path,
    tmp_dir: Path,
    expected_hash: Optional[str] = None,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> str:
    """Copy src to dst as described in the module docstring. Returns the checksum."""
    import hashlib

    before = os.stat(src)
    part = tmp_dir / f"{uuid.uuid4().hex}.part"
    h = hashlib.blake2b(digest_size=32)
    try:
        with _open_uncached(src) as fin, open(part, "wb") as fout:
            while True:
                chunk = fin.read(CHUNK)
                if not chunk:
                    break
                h.update(chunk)
                fout.write(chunk)
                if on_bytes:
                    on_bytes(len(chunk))
            fout.flush()
            os.fsync(fout.fileno())
        digest = h.hexdigest()

        after = os.stat(src)
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise CopyProblem("changed on the primary while it was being copied")
        if expected_hash and digest != expected_hash:
            raise CopyProblem("read differently from its stored checksum; check the primary drive")
        if hash_file(part) != digest:
            raise CopyProblem("the copy did not match the original when read back")

        try:
            shutil.copystat(src, part)
        except OSError:
            os.utime(part, ns=(before.st_atime_ns, before.st_mtime_ns))
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, dst)
        return digest
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def apply_plan(
    catalog: Catalog,
    scanned: Scanned,
    backup: Drive,
    plan: Plan,
    on_progress: Optional[Callable[[Progress], None]] = None,
) -> ApplyResult:
    primary = scanned.fmap.primary
    if backup.path.resolve() == primary.path.resolve() or (backup.uuid and backup.uuid == primary.uuid):
        raise RuntimeError("Refusing to write to the primary drive.")
    if not backup.uuid or not primary.uuid:
        raise RuntimeError("Drive UUIDs are needed to record what was copied.")

    primary_rows: Dict[str, FileRow] = {}
    for rows in scanned.primary_files.values():
        for r in rows.values():
            if r.deleted_at is None:
                primary_rows[r.rel_path] = r
    backup_rows: Dict[str, FileRow] = {}
    for side in scanned.sides[backup.name]:
        for r in side.backup.values():
            backup_rows[r.rel_path] = r

    actions: List[Action] = [a for a in plan.actions if a.kind in APPLIED_KINDS]
    result = ApplyResult(backup_name=backup.name)
    total_bytes = sum(a.size for a in actions)
    done_bytes = 0

    def tick(n: int, current: str) -> None:
        nonlocal done_bytes
        done_bytes += n
        if on_progress:
            on_progress(Progress(result.done, len(actions), done_bytes, total_bytes, current))

    tmp_dir = _clean_tmp(backup)
    try:
        for a in actions:
            if not backup.path.exists() or not primary.path.exists():
                raise DriveGone()
            src = primary.path / a.primary_path
            dst = backup.path / a.backup_path
            p_row = primary_rows.get(a.primary_path)

            # Both drives must still look the way they did when the plan was made.
            try:
                src_st = os.stat(src)
            except FileNotFoundError:
                src_st = None
            if p_row is None or src_st is None or (src_st.st_size, src_st.st_mtime_ns) != (p_row.size, p_row.mtime_ns):
                result.skipped.append((a.backup_path, "changed on the primary after the scan; run again"))
                continue
            if a.kind == "copy" and os.path.lexists(dst):
                result.skipped.append((a.backup_path, "appeared on the backup after the scan"))
                continue
            if a.kind == "update":
                b_row = backup_rows.get(a.backup_path)
                try:
                    st = os.stat(dst)
                except FileNotFoundError:
                    st = None
                if b_row is None or st is None or (st.st_size, st.st_mtime_ns) != (b_row.size, b_row.mtime_ns):
                    result.skipped.append((a.backup_path, "changed on the backup after the scan"))
                    continue

            try:
                digest = copy_verified(
                    src,
                    dst,
                    tmp_dir,
                    expected_hash=p_row.valid_hash if p_row else None,
                    on_bytes=lambda n, cur=a.backup_path: tick(n, cur),
                )
            except CopyProblem as e:
                result.skipped.append((a.backup_path, str(e)))
                continue
            except OSError as e:
                if not backup.path.exists() or not primary.path.exists():
                    raise DriveGone() from e
                result.skipped.append((a.backup_path, e.strerror or str(e)))
                continue

            st = os.stat(dst)
            catalog.record_file(
                backup.uuid,
                FileRow(key=path_key(a.backup_path), rel_path=a.backup_path, size=st.st_size, mtime_ns=st.st_mtime_ns),
                digest,
            )
            if p_row is not None and not p_row.valid_hash:
                catalog.store_hash(primary.uuid, p_row, digest)
            catalog.commit()
            result.bytes_written += a.size
            if a.kind == "copy":
                result.copied += 1
            else:
                result.updated += 1
    except KeyboardInterrupt:
        catalog.commit()
        raise Paused(result)
    return result
