"""Working out what a sync would do, without changing anything.

For each root folder a backup shares with the primary, every file falls into
one bucket:

- copy      new on the primary
- update    changed on the primary
- move      renamed or moved on the primary; moved on the backup instead of recopied
- trash     not on the primary (deleted there, or only ever on the backup);
            moved to the backup's trash folder, emptied after 90 days

Backups are an exact copy of the primary's root folders. A file that is newer
on the backup is still replaced by the primary's version, but its old copy is
kept in the trash first (`keep_old`), so nothing is lost for 90 days.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from drivesync.catalog import FileRow

QUICK = "quick"
CHECKSUM = "checksum"

# Timestamps closer than this count as equal. Mac OS Extended stores whole
# seconds, so a copy can round by up to a second.
MTIME_TOLERANCE_NS = 2_000_000_000

# A plan that would update or trash more than this share of a backup's files
# is flagged, in case the wrong drive or a half-empty primary is connected.
MASS_CHANGE_SHARE = 0.10
# ...but small batches are never flagged, so a nearly empty backup can be filled.
MASS_CHANGE_MIN_FILES = 20


@dataclass
class Action:
    kind: str  # copy | update | move | trash
    backup_path: str  # path on the backup (destination for copy/update/move)
    primary_path: Optional[str] = None
    from_path: Optional[str] = None  # for move: the current path on the backup
    size: int = 0
    reason: str = ""
    keep_old: bool = False  # update: put the backup's current copy in the trash first


@dataclass
class FolderSide:
    """One root folder as seen on the primary and on one backup."""

    primary_name: str
    backup_name: str
    primary: Dict[str, FileRow]  # current and deleted rows, by key
    backup: Dict[str, FileRow]  # current rows, by key
    unmatched: bool = False  # a backup root folder the primary does not have


@dataclass
class Plan:
    backup_name: str
    mode: str
    actions: List[Action] = field(default_factory=list)
    backup_file_count: int = 0
    free_bytes: int = 0
    trash_roots: List[str] = field(default_factory=list)  # whole root folders going to trash

    def of(self, kind: str) -> List[Action]:
        return [a for a in self.actions if a.kind == kind]

    @property
    def bytes_needed(self) -> int:
        """Space the sync needs on the backup.

        Updates are written to a temporary file before replacing the old copy,
        so each needs its full size. Trashed files keep their space until the
        trash is purged, so they free nothing.
        """
        return sum(a.size for a in self.actions if a.kind in ("copy", "update"))

    @property
    def fits(self) -> bool:
        return self.bytes_needed <= self.free_bytes

    @property
    def mass_change(self) -> bool:
        if not self.backup_file_count:
            return False
        changed = len(self.of("update")) + len(self.of("trash"))
        return changed >= MASS_CHANGE_MIN_FILES and changed / self.backup_file_count > MASS_CHANGE_SHARE


def _same_time(a: FileRow, b: FileRow) -> bool:
    return abs(a.mtime_ns - b.mtime_ns) <= MTIME_TOLERANCE_NS


def same_content(p: FileRow, b: FileRow, mode: str) -> bool:
    if p.size != b.size:
        return False
    if mode == CHECKSUM and p.valid_hash and b.valid_hash:
        return p.valid_hash == b.valid_hash
    return _same_time(p, b)


def same_for_move(p: FileRow, b: FileRow, mode: str) -> bool:
    """Stricter than same_content, since a wrong match would lose a file's place.

    Checksum mode: equal checksums. Quick mode: same name, size and date, so a
    file moved to another folder is found, but a renamed file is only found in
    checksum mode.
    """
    if p.size != b.size:
        return False
    if mode == CHECKSUM:
        return bool(p.valid_hash) and p.valid_hash == b.valid_hash
    return p.key.rsplit("/", 1)[-1] == b.key.rsplit("/", 1)[-1] and _same_time(p, b)


def _to_backup_path(side: FolderSide, primary_rel: str) -> str:
    """The primary's path, under the backup's spelling of the root folder."""
    return side.backup_name + primary_rel[len(side.primary_name):]


def _current(rows: Dict[str, FileRow]) -> Dict[str, FileRow]:
    return {k: r for k, r in rows.items() if r.deleted_at is None}


def hash_work(sides: Iterable[FolderSide]) -> Tuple[List[FileRow], List[FileRow]]:
    """Files whose checksum must be (re)computed for a checksum-mode plan.

    Returns (primary rows, backup rows). Only files that could be equal need
    hashing: pairs at the same path with the same size, and same-size
    candidates for rename detection. Cached checksums are reused.
    """
    need_p: Dict[str, FileRow] = {}
    need_b: Dict[str, FileRow] = {}
    for side in sides:
        p_cur = _current(side.primary)
        new_by_size: Dict[int, List[FileRow]] = {}
        for key, p in p_cur.items():
            b = side.backup.get(key)
            if b is None:
                new_by_size.setdefault(p.size, []).append(p)
            elif b.size == p.size:
                need_p[p.key] = p
                need_b[b.key] = b
        for key, b in side.backup.items():
            if key in p_cur:
                continue
            for p in new_by_size.get(b.size, []):
                need_p[p.key] = p
                need_b[b.key] = b
    return (
        [r for r in need_p.values() if not r.valid_hash],
        [r for r in need_b.values() if not r.valid_hash],
    )


def build_plan(
    backup_name: str,
    sides: Iterable[FolderSide],
    mode: str,
    free_bytes: int,
) -> Plan:
    plan = Plan(backup_name=backup_name, mode=mode, free_bytes=free_bytes)
    for side in sides:
        p_cur = _current(side.primary)
        plan.backup_file_count += len(side.backup)
        if side.unmatched:
            plan.trash_roots.append(side.backup_name)
            for key, b in sorted(side.backup.items()):
                plan.actions.append(Action("trash", b.rel_path, size=b.size, reason="root folder not on the primary"))
            continue
        new: Dict[str, FileRow] = {}

        for key, p in sorted(p_cur.items()):
            b = side.backup.get(key)
            if b is None:
                new[key] = p
            elif b.bad:
                plan.actions.append(
                    Action("update", b.rel_path, p.rel_path, size=p.size, reason="damaged on the backup (found by verify)")
                )
            elif same_content(p, b, mode):
                continue
            elif b.mtime_ns > p.mtime_ns + MTIME_TOLERANCE_NS:
                plan.actions.append(
                    Action(
                        "update", b.rel_path, p.rel_path, size=p.size,
                        reason="newer on the backup; its copy goes to trash", keep_old=True,
                    )
                )
            else:
                plan.actions.append(Action("update", b.rel_path, p.rel_path, size=p.size, reason="changed on the primary"))

        # Rename detection: a backup-only file with the same content as a
        # primary-only file is moved rather than trashed and recopied.
        new_by_size: Dict[int, List[FileRow]] = {}
        for p in new.values():
            new_by_size.setdefault(p.size, []).append(p)

        for key, b in sorted(side.backup.items()):
            if key in p_cur:
                continue
            match = next((p for p in new_by_size.get(b.size, []) if same_for_move(p, b, mode)), None)
            if match is not None:
                new_by_size[b.size].remove(match)
                del new[match.key]
                plan.actions.append(
                    Action(
                        "move",
                        _to_backup_path(side, match.rel_path),
                        match.rel_path,
                        from_path=b.rel_path,
                        size=b.size,
                        reason="renamed or moved on the primary",
                    )
                )
            elif key in side.primary:  # known to the catalog, now deleted
                plan.actions.append(Action("trash", b.rel_path, size=b.size, reason="deleted from the primary"))
            else:
                plan.actions.append(Action("trash", b.rel_path, size=b.size, reason="not on the primary"))

        for key, p in sorted(new.items()):
            plan.actions.append(
                Action("copy", _to_backup_path(side, p.rel_path), p.rel_path, size=p.size, reason="new on the primary")
            )
    return plan
