"""Rereading a backup to catch files that have silently gone bad.

For each file in the root folders a backup shares with the primary:

- If the catalog holds a checksum taken when the file had its current size
  and date (for example, from when `sync` copied it), the file is reread and
  compared with that checksum. A difference means the bytes changed without
  the size or date changing: corruption on the backup.
- Otherwise, if the primary has the same file (same path and size), both are
  hashed and compared. A difference means one copy is bad; the backup is
  reported, since the primary is the reference.
- Files that are only on the backup, or differ in size from the primary,
  are not checked here; `plan` already reports them.

Bad files are flagged in the catalog, so the next `sync` replaces them from
the primary. `--repair` (in the CLI) does that straight away, recopying bad files from the primary with the same
verified copy that `sync` uses.

A run can be paused with Ctrl-C. The next run continues where it stopped,
skipping files already verified in the unfinished run.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from drivesync.catalog import Catalog, FileRow
from drivesync.drives import Drive
from drivesync.run import ASSUMED_SPEED, Paused, Scanned
from drivesync.scan import hash_file, measure_read_speed

OK = "ok"
CORRUPT = "corrupt"  # changed since its checksum was taken, size and date unchanged
DIFFERS = "differs"  # same size as the primary's copy, different bytes


@dataclass
class VerifyJob:
    backup_row: FileRow
    primary_row: Optional[FileRow]  # None when checked against the stored checksum
    primary_path: Optional[str] = None

    @property
    def bytes_to_read(self) -> int:
        n = self.backup_row.size
        if self.primary_row is not None and not self.primary_row.valid_hash:
            n += self.primary_row.size
        return n


@dataclass
class VerifyWork:
    backup: Drive
    run_started: str
    jobs: List[VerifyJob]
    already_done: int
    not_checkable: int
    backup_speed: Optional[float] = None
    primary_speed: Optional[float] = None

    @property
    def total_bytes(self) -> int:
        return sum(j.bytes_to_read for j in self.jobs)

    def seconds(self) -> float:
        b = sum(j.backup_row.size for j in self.jobs)
        p = self.total_bytes - b
        return b / (self.backup_speed or ASSUMED_SPEED) + p / (self.primary_speed or ASSUMED_SPEED)


@dataclass
class VerifyResult:
    backup_name: str
    checked: int = 0
    bytes_read: int = 0
    problems: List[Tuple[str, str]] = field(default_factory=list)  # (backup path, CORRUPT|DIFFERS)
    unreadable: List[Tuple[str, str]] = field(default_factory=list)  # (backup path, error)
    seconds: float = 0.0


def plan_verify(catalog: Catalog, scanned: Scanned, backup: Drive, measure: bool = True) -> VerifyWork:
    primary = scanned.fmap.primary
    run_started = catalog.open_verify_run(backup.uuid)
    done = catalog.verified_since(backup.uuid, run_started)
    jobs: List[VerifyJob] = []
    skipped_done = 0
    not_checkable = 0
    for side in scanned.sides[backup.name]:
        p_current: Dict[str, FileRow] = {k: r for k, r in side.primary.items() if r.deleted_at is None}
        for key, b in sorted(side.backup.items()):
            if key in done:
                skipped_done += 1
                continue
            p = p_current.get(key)
            if b.valid_hash:
                jobs.append(VerifyJob(b, None))
            elif p is not None and p.size == b.size:
                jobs.append(VerifyJob(b, p, p.rel_path))
            else:
                not_checkable += 1
    work = VerifyWork(backup, run_started, jobs, skipped_done, not_checkable)
    if measure and jobs:
        work.backup_speed = measure_read_speed(backup.path, [j.backup_row for j in jobs])
        p_rows = [j.primary_row for j in jobs if j.primary_row is not None and not j.primary_row.valid_hash]
        if p_rows:
            work.primary_speed = measure_read_speed(primary.path, p_rows)
    return work


def run_verify(
    catalog: Catalog,
    scanned: Scanned,
    work: VerifyWork,
    on_progress: Optional[Callable[[int, int, int, int, str], None]] = None,
) -> VerifyResult:
    """Reread every job. Ctrl-C raises Paused(result); finished files are kept."""
    primary = scanned.fmap.primary
    backup = work.backup
    result = VerifyResult(backup.name)
    total = work.total_bytes
    start = time.monotonic()
    last_commit = start

    def tick(n: int, current: str) -> None:
        result.bytes_read += n
        if on_progress:
            on_progress(result.checked, len(work.jobs), result.bytes_read, total, current)

    try:
        for job in work.jobs:
            b = job.backup_row
            try:
                b_hash = hash_file(backup.path / b.rel_path, lambda n, c=b.rel_path: tick(n, c))
            except OSError as e:
                if not backup.path.exists():
                    raise
                result.unreadable.append((b.rel_path, e.strerror or str(e)))
                result.checked += 1
                continue

            if job.primary_row is None:
                good = b_hash == b.hash
                verdict = OK if good else CORRUPT
            else:
                p = job.primary_row
                p_hash = p.valid_hash
                if p_hash is None:
                    try:
                        p_hash = hash_file(primary.path / p.rel_path, lambda n, c=b.rel_path: tick(n, c))
                    except OSError as e:
                        if not primary.path.exists():
                            raise
                        result.unreadable.append((b.rel_path, f"primary copy: {e.strerror or e}"))
                        result.checked += 1
                        continue
                    catalog.store_hash(primary.uuid, p, p_hash)
                verdict = OK if b_hash == p_hash else DIFFERS

            if verdict == OK:
                if not b.valid_hash:
                    catalog.store_hash(backup.uuid, b, b_hash)
                catalog.mark_verified(backup.uuid, b.key)
            else:
                # Flagged so the next sync replaces it from the primary.
                catalog.mark_bad(backup.uuid, b.key)
                result.problems.append((b.rel_path, verdict))
            result.checked += 1
            if time.monotonic() - last_commit > 5:
                catalog.commit()
                last_commit = time.monotonic()
    except KeyboardInterrupt:
        catalog.commit()
        result.seconds = time.monotonic() - start
        raise Paused(result)
    catalog.commit()
    catalog.finish_verify_run(backup.uuid, work.run_started)
    result.seconds = time.monotonic() - start
    return result


def repair(
    catalog: Catalog,
    scanned: Scanned,
    backup: Drive,
    bad_paths: List[str],
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Recopy bad backup files from the primary. Returns (repaired, failed)."""
    import os

    from drivesync.apply import CopyProblem, _clean_tmp, copy_verified
    from drivesync.scan import path_key

    primary = scanned.fmap.primary
    if backup.uuid == primary.uuid or backup.path.resolve() == primary.path.resolve():
        raise RuntimeError("Refusing to write to the primary drive.")
    folder_names = {side.backup_name: side for side in scanned.sides[backup.name]}
    tmp_dir = _clean_tmp(backup)
    repaired: List[str] = []
    failed: List[Tuple[str, str]] = []
    try:
        for rel in bad_paths:
            top, _, rest = rel.partition("/")
            side = folder_names.get(top)
            p_rel = f"{side.primary_name}/{rest}" if side else None
            p_row = side.primary.get(path_key(p_rel)) if side else None
            if p_row is None or p_row.deleted_at is not None or not (primary.path / p_rel).is_file():
                failed.append((rel, "no copy on the primary to repair from"))
                continue
            try:
                digest = copy_verified(primary.path / p_rel, backup.path / rel, tmp_dir, p_row.valid_hash)
            except (CopyProblem, OSError) as e:
                failed.append((rel, str(e)))
                continue
            st = os.stat(backup.path / rel)
            catalog.record_file(
                backup.uuid, FileRow(path_key(rel), rel, st.st_size, st.st_mtime_ns), digest
            )
            catalog.mark_verified(backup.uuid, path_key(rel))
            catalog.commit()
            repaired.append(rel)
    except KeyboardInterrupt:
        catalog.commit()
        raise Paused(None)
    return repaired, failed
