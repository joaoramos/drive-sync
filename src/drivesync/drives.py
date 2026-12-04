"""Finding connected drives and telling which one is the primary.

Drives are identified by the volume UUID macOS assigns to each volume, so the
tool never has to write anything to the primary to recognise it.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

DEFAULT_VOLUMES_DIR = Path("/Volumes")


@dataclass(frozen=True)
class Drive:
    name: str
    path: Path
    uuid: Optional[str]
    total_bytes: int
    used_bytes: int


UuidLookup = Callable[[Path], Optional[str]]


def macos_volume_uuid(path: Path) -> Optional[str]:
    """Return the volume UUID for a mounted volume, using `diskutil`."""
    try:
        out = subprocess.run(
            ["diskutil", "info", "-plist", str(path)],
            check=True,
            capture_output=True,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        info = plistlib.loads(out)
    except Exception:
        return None
    uuid = info.get("VolumeUUID")
    return str(uuid) if uuid else None


def discover_drives(
    volumes_dir: Path = DEFAULT_VOLUMES_DIR,
    uuid_lookup: UuidLookup = macos_volume_uuid,
    require_mount_point: Optional[bool] = None,
) -> List[Drive]:
    """List the drives mounted under `volumes_dir`.

    On a real Mac, `/Volumes` also holds a symlink to the startup disk
    ("Macintosh HD" -> /); symlinks and anything that is not a mount point are
    skipped. Tests point `volumes_dir` at a temporary folder, where every
    sub-folder stands in for a drive.
    """
    if require_mount_point is None:
        require_mount_point = Path(volumes_dir) == DEFAULT_VOLUMES_DIR
    drives: List[Drive] = []
    if not Path(volumes_dir).is_dir():
        return drives
    for entry in sorted(Path(volumes_dir).iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        if require_mount_point and not os.path.ismount(entry):
            continue
        try:
            usage = shutil.disk_usage(entry)
            total, used = usage.total, usage.used
        except OSError:
            total = used = 0
        drives.append(
            Drive(
                name=entry.name,
                path=entry,
                uuid=uuid_lookup(entry),
                total_bytes=total,
                used_bytes=used,
            )
        )
    return drives
