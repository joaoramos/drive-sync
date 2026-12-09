"""Carrying out the copy and update part of a plan on one backup.

Every file is written the same way, so a pause, a crash or an unplugged cable
never leaves a half-written file where a good one should be:

1. Copy the primary file into `.drivesync/tmp/` on the backup, hashing the
   bytes as they are read.
2. Check the primary file did not change while it was being read.
3. Reread the temporary copy from the drive and check its checksum matches.
4. Give it the primary file's modified date, then rename it into place. A
   rename on the same drive is all-or-nothing.

Moves are a rename on the backup. Files deleted from the primary are moved
into `.drivesync/trash/<date>/` on the backup, keeping their folder layout, and
that day's folder is removed once it is older than the retention period.

The primary is only ever read.

Order within a run: moves, then copies and updates, then trash, so a pause
part-way never removes a backup copy before the new data is in place.
"""

from __future__ import annotations

import os
import shutil
import uuid
from datetime import date, timedelta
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
TRASH_DIR = f"{WORK_DIR}/trash"
TRASH_DAYS = 90
APPLIED_KINDS = ("move", "copy", "update", "trash")
KIND_ORDER = {"move": 0, "copy": 1, "update": 1, "trash": 2}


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
    moved: int = 0
    trashed: int = 0
    purged_files: int = 0
    purged_bytes: int = 0
    bytes_written: int = 0
    skipped: List[Tuple[str, str]] = field(default_factory=list)  # (path, reason)

    @property
    def done(self) -> int:
        return self.copied + self.updated + self.moved + self.trashed


@dataclass
class ExpiredTrash:
    folders: List[Path]
    files: int
    bytes: int


def expired_trash(backup: Drive, days: int = TRASH_DAYS, today: Optional[date] = None) -> ExpiredTrash:
    """Trash day-folders on a backup that are older than `days`."""
    today = today or date.today()
    cutoff = today - timedelta(days=days)
    root = backup.path / TRASH_DIR
    out = ExpiredTrash([], 0, 0)
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        try:
            day = date.fromisoformat(d.name)
        except ValueError:
            continue  # not a folder this tool made; leave it alone
        if not d.is_dir() or d.is_symlink() or day >= cutoff:
            continue
        out.folders.append(d)
        for f in d.rglob("*"):
            if f.is_file() and not f.is_symlink():
                out.files += 1
                out.bytes += f.stat().st_size
    return out


def purge_trash(backup: Drive, expired: ExpiredTrash) -> None:
    trash_root = (backup.path / TRASH_DIR).resolve()
    for d in expired.folders:
        if d.resolve().parent != trash_root:  # only ever inside this backup's trash
            raise RuntimeError(f"Refusing to delete {d}")
        shutil.rmtree(d)


def _prune_empty_dirs(backup_root: Path, rel_path: str) -> None:
    """Remove folders left empty by a move or trash, stopping at the root folder."""
    parts = rel_path.split("/")[:-1]
    while len(parts) > 1:
        d = backup_root.joinpath(*parts)
        try:
            leftovers = [e for e in os.listdir(d) if e not in (".DS_Store",)]
            if leftovers:
                return
            ds = d / ".DS_Store"
            if ds.exists():
                ds.unlink()
            os.rmdir(d)
        except OSError:
            return
        parts.pop()


def _remove_if_empty_tree(folder: Path) -> None:
    """Remove a folder whose files have all gone to trash (empty sub-folders
    and Finder's .DS_Store files included). Leaves it if anything else remains."""
    if folder.is_symlink() or not folder.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(folder, topdown=False):
        d = Path(dirpath)
        for f in filenames:
            if f == ".DS_Store":
                try:
                    (d / f).unlink()
                except OSError:
                    pass
        try:
            os.rmdir(d)
        except OSError:
            pass  # not empty: something was skipped, so leave it


def _free_trash_path(backup_root: Path, day: date, rel_path: str) -> Path:
    dst = backup_root / TRASH_DIR / day.isoformat() / rel_path
    n = 2
    while os.path.lexists(dst):
        base = backup_root / TRASH_DIR / day.isoformat() / rel_path
        dst = base.with_name(f"{base.stem} ({n}){base.suffix}")
        n += 1
    return dst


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
    purge: Optional[ExpiredTrash] = None,
    today: Optional[date] = None,
) -> ApplyResult:
    today = today or date.today()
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
    folder_names = {side.backup_name: side.primary_name for side in scanned.sides[backup.name]}
    for side in scanned.sides[backup.name]:
        for r in side.backup.values():
            backup_rows[r.rel_path] = r

    actions: List[Action] = sorted(
        (a for a in plan.actions if a.kind in APPLIED_KINDS), key=lambda a: KIND_ORDER[a.kind]
    )
    result = ApplyResult(backup_name=backup.name)
    total_bytes = sum(a.size for a in actions if a.kind in ("copy", "update"))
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
            if a.kind in ("move", "trash"):
                _move_or_trash(a, catalog, primary, backup, primary_rows, backup_rows, folder_names, result, today)
                if on_progress:
                    on_progress(Progress(result.done, len(actions), done_bytes, total_bytes, a.backup_path))
                continue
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
                if a.keep_old:
                    # Keep the backup's own version in the trash before it is replaced.
                    # A hard link costs no space and no copying; the old bytes stay
                    # in the trash after the rename below replaces the file.
                    keep = _free_trash_path(backup.path, today, a.backup_path)
                    try:
                        keep.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            os.link(dst, keep)
                        except OSError:
                            shutil.copy2(dst, keep)
                    except OSError as e:
                        if not backup.path.exists():
                            raise DriveGone() from e
                        result.skipped.append((a.backup_path, f"could not keep its copy in trash: {e.strerror or e}"))
                        continue
                    result.trashed += 1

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
        for root in plan.trash_roots:
            _remove_if_empty_tree(backup.path / root)
        if purge and purge.folders:
            purge_trash(backup, purge)
            result.purged_files, result.purged_bytes = purge.files, purge.bytes
    except KeyboardInterrupt:
        catalog.commit()
        raise Paused(result)
    return result


def _move_or_trash(a, catalog, primary, backup, primary_rows, backup_rows, folder_names, result, today) -> None:
    src_rel = a.from_path if a.kind == "move" else a.backup_path
    src = backup.path / src_rel
    b_row = backup_rows.get(src_rel)
    try:
        st = os.stat(src)
    except FileNotFoundError:
        st = None
    if b_row is None or st is None or (st.st_size, st.st_mtime_ns) != (b_row.size, b_row.mtime_ns):
        result.skipped.append((src_rel, "changed on the backup after the scan"))
        return

    if a.kind == "move":
        # The primary must still have the file at its new place, unchanged.
        p_row = primary_rows.get(a.primary_path)
        try:
            p_st = os.stat(primary.path / a.primary_path)
        except FileNotFoundError:
            p_st = None
        if p_row is None or p_st is None or (p_st.st_size, p_st.st_mtime_ns) != (p_row.size, p_row.mtime_ns):
            result.skipped.append((src_rel, "changed on the primary after the scan; run again"))
            return
        dst = backup.path / a.backup_path
        if os.path.lexists(dst):
            result.skipped.append((src_rel, f"{a.backup_path} already exists on the backup"))
            return
        new_rel = a.backup_path
    else:
        # Never trash a file the primary has again (for example, restored since the scan).
        top, _, rest = a.backup_path.partition("/")
        p_top = folder_names.get(top, top)
        if os.path.lexists(primary.path / p_top / rest):
            result.skipped.append((src_rel, "back on the primary since the scan; run again"))
            return
        dst = _free_trash_path(backup.path, today, a.backup_path)
        new_rel = None

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
    except OSError as e:
        if not backup.path.exists():
            raise DriveGone() from e
        result.skipped.append((src_rel, e.strerror or str(e)))
        return

    catalog.mark_deleted(backup.uuid, b_row.key)
    if new_rel is not None:
        n_st = os.stat(dst)
        catalog.record_file(
            backup.uuid,
            FileRow(key=path_key(new_rel), rel_path=new_rel, size=n_st.st_size, mtime_ns=n_st.st_mtime_ns),
            b_row.hash if (b_row.hash_size, b_row.hash_mtime_ns) == (n_st.st_size, n_st.st_mtime_ns) else None,
        )
        result.moved += 1
    else:
        result.trashed += 1
    catalog.commit()
    _prune_empty_dirs(backup.path, src_rel)
