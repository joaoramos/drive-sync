"""The startup check and the root folder map.

Each root folder on a backup syncs with the root folder of the same name on
the primary. Mac OS Extended is case-insensitive and stores names in a
decomposed Unicode form, so names are compared after Unicode normalisation and
case folding; a match that differs only in case or accents is reported.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from drivesync.drives import Drive

# Folders macOS, Windows or this tool create at a volume root. Never synced.
IGNORED_ROOT_NAMES = {
    "$RECYCLE.BIN",
    "System Volume Information",
    "lost+found",
}


class StartupError(Exception):
    """The drives connected right now do not allow a run."""


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def root_folders(drive_path: Path) -> List[str]:
    """Names of the folders at the top level of a drive, hidden ones skipped."""
    names = []
    for entry in drive_path.iterdir():
        if entry.name.startswith(".") or entry.name in IGNORED_ROOT_NAMES:
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        names.append(entry.name)
    return sorted(names, key=name_key)


@dataclass
class BackupFolder:
    drive: Drive
    name: str  # the folder's name on the backup
    name_differs: bool = False  # matched, but spelled differently (case or accents)


@dataclass
class FolderMap:
    primary: Drive
    backups: List[Drive]
    # primary root folder name -> where it is backed up
    copies: Dict[str, List[BackupFolder]] = field(default_factory=dict)
    # backup root folders with no folder of the same name on the primary
    unmatched: List[BackupFolder] = field(default_factory=list)

    @property
    def unbacked(self) -> List[str]:
        return [name for name, where in self.copies.items() if not where]


def find_primary(drives: List[Drive], primary_uuid: Optional[str]) -> Drive:
    if len(drives) < 2:
        raise StartupError(
            f"At least two drives must be connected; found {len(drives)}."
            + (f" ({', '.join(d.name for d in drives)})" if drives else "")
        )
    if not primary_uuid:
        raise StartupError(
            "No primary drive is set up yet. Run: drivesync set-primary /Volumes/<name>"
        )
    for drive in drives:
        if drive.uuid and drive.uuid == primary_uuid:
            return drive
    raise StartupError(
        "The primary drive is not connected. Connected: "
        + ", ".join(d.name for d in drives)
    )


def build_map(primary: Drive, others: List[Drive]) -> FolderMap:
    primary_names = root_folders(primary.path)
    by_key = {name_key(n): n for n in primary_names}
    fmap = FolderMap(primary=primary, backups=others, copies={n: [] for n in primary_names})
    for drive in others:
        for name in root_folders(drive.path):
            match = by_key.get(name_key(name))
            if match is None:
                fmap.unmatched.append(BackupFolder(drive=drive, name=name))
            else:
                fmap.copies[match].append(
                    BackupFolder(drive=drive, name=name, name_differs=(name != match))
                )
    return fmap


def startup(drives: List[Drive], primary_uuid: Optional[str]) -> FolderMap:
    """Run the startup check, then map root folders. Raises StartupError."""
    primary = find_primary(drives, primary_uuid)
    others = [d for d in drives if d is not primary]
    return build_map(primary, others)
