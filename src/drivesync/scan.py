"""Walking a root folder and hashing files."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Callable, List, Optional

from drivesync.catalog import FileRow
from drivesync.mapping import name_key

# Files macOS creates on its own; never synced or compared.
IGNORED_FILE_NAMES = {".DS_Store", ".localized", "Icon\r", ".com.apple.timemachine.donotpresent"}
IGNORED_PREFIXES = ("._",)  # AppleDouble files

CHUNK = 1024 * 1024
F_NOCACHE = 48  # macOS fcntl: read past the OS cache, so speed tests are honest


def is_ignored(name: str) -> bool:
    return name in IGNORED_FILE_NAMES or name.startswith(IGNORED_PREFIXES)


def path_key(rel_path: str) -> str:
    return "/".join(name_key(part) for part in rel_path.split("/"))


def scan_folder(
    drive_root: Path,
    folder_name: str,
    progress: Optional[Callable[[int], None]] = None,
) -> List[FileRow]:
    """Every regular file under drive_root/folder_name. Symlinks are skipped."""
    rows: List[FileRow] = []
    stack = [folder_name]
    while stack:
        rel_dir = stack.pop()
        try:
            entries = list(os.scandir(drive_root / rel_dir))
        except OSError:
            continue
        for e in entries:
            if is_ignored(e.name) or e.is_symlink():
                continue
            rel = f"{rel_dir}/{e.name}"
            if e.is_dir(follow_symlinks=False):
                stack.append(rel)
            elif e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                rows.append(FileRow(key=path_key(rel), rel_path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns))
                if progress and len(rows) % 5000 == 0:
                    progress(len(rows))
    return rows


def _open_uncached(path: Path):
    f = open(path, "rb", buffering=0)
    try:
        import fcntl

        fcntl.fcntl(f.fileno(), F_NOCACHE, 1)
    except (ImportError, OSError, ValueError):
        pass
    return f


def hash_file(path: Path, on_bytes: Optional[Callable[[int], None]] = None) -> str:
    h = hashlib.blake2b(digest_size=32)
    with _open_uncached(path) as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
            if on_bytes:
                on_bytes(len(chunk))
    return h.hexdigest()


def measure_read_speed(
    drive_root: Path,
    candidates: List[FileRow],
    max_bytes: int = 256 * CHUNK,
    max_seconds: float = 3.0,
) -> Optional[float]:
    """Bytes per second read from this drive, sampled from its largest files."""
    read = 0
    start = time.monotonic()
    for row in sorted(candidates, key=lambda r: r.size, reverse=True)[:8]:
        try:
            with _open_uncached(drive_root / row.rel_path) as f:
                while read < max_bytes and time.monotonic() - start < max_seconds:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    read += len(chunk)
        except OSError:
            continue
        if read >= max_bytes or time.monotonic() - start >= max_seconds:
            break
    elapsed = time.monotonic() - start
    if read < CHUNK or elapsed <= 0:
        return None
    return read / elapsed
