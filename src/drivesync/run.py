"""Steps of a run, independent of the command line (so an app can reuse them)."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from drivesync.catalog import Catalog, FileRow
from drivesync.drives import Drive
from drivesync.mapping import FolderMap, name_key
from drivesync.plan import FolderSide, Plan, build_plan, hash_work
from drivesync.scan import hash_file, measure_read_speed, scan_folder


# Used when a drive's speed could not be measured (for example when there is
# too little to read for a fair sample). Typical for an older spinning drive.
ASSUMED_SPEED = 100_000_000


class Paused(Exception):
    """The run was interrupted; finished work is saved."""


@dataclass
class Scanned:
    """Everything a set of plans needs, after the metadata scan."""

    fmap: FolderMap
    backups: List[Drive]
    sides: Dict[str, List[FolderSide]]  # backup drive name -> its folders
    primary_files: Dict[str, Dict[str, FileRow]] = field(default_factory=dict)  # folder -> rows
    seconds: float = 0.0


@dataclass
class HashEstimate:
    primary_rows: List[FileRow]
    backup_rows: Dict[str, List[FileRow]]  # backup name -> rows
    speeds: Dict[str, Optional[float]]  # drive name -> bytes/s

    def bytes_for(self, drive_name: str, primary_name: str) -> int:
        rows = self.primary_rows if drive_name == primary_name else self.backup_rows.get(drive_name, [])
        return sum(r.size for r in rows)

    def total_bytes(self) -> int:
        return sum(r.size for r in self.primary_rows) + sum(
            r.size for rows in self.backup_rows.values() for r in rows
        )

    def assumed(self, primary_name: str) -> bool:
        """True if any drive with work to do had no measured speed."""
        return any(
            self.bytes_for(name, primary_name) and not self.speeds.get(name)
            for name in [primary_name, *self.backup_rows]
        )

    def seconds(self, primary_name: str) -> float:
        total = 0.0
        for name in [primary_name, *self.backup_rows]:
            n = self.bytes_for(name, primary_name)
            if n:
                total += n / (self.speeds.get(name) or ASSUMED_SPEED)
        return total


def _require_uuid(drive: Drive) -> str:
    if not drive.uuid:
        raise RuntimeError(f"Could not read the volume UUID of {drive.name}.")
    return drive.uuid


def scan(
    catalog: Catalog,
    fmap: FolderMap,
    backups: List[Drive],
    progress: Optional[Callable[[str], None]] = None,
) -> Scanned:
    """Read file names, sizes and dates for every shared root folder."""
    start = time.monotonic()
    say = progress or (lambda _msg: None)
    out = Scanned(fmap=fmap, backups=backups, sides={})
    primary = fmap.primary
    p_uuid = _require_uuid(primary)

    needed = sorted(
        {name for name, where in fmap.copies.items() if any(bf.drive in backups for bf in where)},
        key=name_key,
    )
    for folder in needed:
        say(f"Scanning {primary.name}/{folder}")
        rows = scan_folder(primary.path, folder)
        catalog.record_scan(p_uuid, name_key(folder), rows)
        out.primary_files[folder] = catalog.load(p_uuid, name_key(folder))

    for drive in backups:
        b_uuid = _require_uuid(drive)
        sides: List[FolderSide] = []
        for folder in needed:
            for bf in fmap.copies[folder]:
                if bf.drive is not drive:
                    continue
                say(f"Scanning {drive.name}/{bf.name}")
                rows = scan_folder(drive.path, bf.name)
                catalog.record_scan(b_uuid, name_key(bf.name), rows)
                current = {
                    k: r for k, r in catalog.load(b_uuid, name_key(bf.name)).items() if r.deleted_at is None
                }
                sides.append(
                    FolderSide(
                        primary_name=folder,
                        backup_name=bf.name,
                        primary=out.primary_files[folder],
                        backup=current,
                    )
                )
        # Root folders on this backup that the primary does not have. Only on
        # drives that share at least one folder with the primary, so a drive
        # that is not a backup at all is never touched.
        if sides:
            for bf in fmap.unmatched:
                if bf.drive is not drive:
                    continue
                say(f"Scanning {drive.name}/{bf.name} (not on the primary)")
                rows = scan_folder(drive.path, bf.name)
                catalog.record_scan(b_uuid, name_key(bf.name), rows)
                current = {
                    k: r for k, r in catalog.load(b_uuid, name_key(bf.name)).items() if r.deleted_at is None
                }
                sides.append(FolderSide(bf.name, bf.name, {}, current, unmatched=True))
        out.sides[drive.name] = sides
    out.seconds = time.monotonic() - start
    return out


def estimate_checksum(scanned: Scanned, measure: bool = True) -> HashEstimate:
    primary = scanned.fmap.primary
    p_rows: Dict[str, FileRow] = {}
    b_rows: Dict[str, List[FileRow]] = {}
    for drive in scanned.backups:
        need_p, need_b = hash_work(scanned.sides[drive.name])
        for r in need_p:
            p_rows[r.key] = r
        b_rows[drive.name] = need_b
    est = HashEstimate(primary_rows=list(p_rows.values()), backup_rows=b_rows, speeds={})
    if measure:
        if est.primary_rows:
            est.speeds[primary.name] = measure_read_speed(primary.path, est.primary_rows)
        for drive in scanned.backups:
            if b_rows[drive.name]:
                est.speeds[drive.name] = measure_read_speed(drive.path, b_rows[drive.name])
    return est


def compute_hashes(
    catalog: Catalog,
    scanned: Scanned,
    est: HashEstimate,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> None:
    """Hash everything the estimate listed. Ctrl-C pauses; done work is kept."""
    primary = scanned.fmap.primary
    jobs = [(primary, r) for r in est.primary_rows]
    by_name = {d.name: d for d in scanned.backups}
    for name, rows in est.backup_rows.items():
        jobs += [(by_name[name], r) for r in rows]
    last_commit = time.monotonic()
    try:
        for drive, row in jobs:
            try:
                digest = hash_file(drive.path / row.rel_path, on_bytes)
            except OSError:
                continue  # unreadable file: compared by size and date instead
            catalog.store_hash(_require_uuid(drive), row, digest)
            if time.monotonic() - last_commit > 5:
                catalog.commit()
                last_commit = time.monotonic()
    except KeyboardInterrupt:
        catalog.commit()
        raise Paused()
    catalog.commit()


def make_plans(scanned: Scanned, mode: str) -> List[Plan]:
    plans = []
    for drive in scanned.backups:
        try:
            free = shutil.disk_usage(drive.path).free
        except OSError:
            free = 0
        plans.append(build_plan(drive.name, scanned.sides[drive.name], mode, free))
    return plans
