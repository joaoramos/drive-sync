"""The file index ("catalog"), kept in SQLite on the Mac.

One row per file per drive. A row remembers the file's size and modified time
and, once computed, its checksum together with the size and modified time the
checksum was taken at. A checksum is reused only while both still match, so
unchanged files are never reread.

Rows for files that disappear are kept with `deleted_at` set. That history is
how the planner tells "deleted on the primary" (move the backup copy to trash)
from "only ever existed on the backup" (a conflict, left alone).
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    drive_uuid     TEXT NOT NULL,
    key            TEXT NOT NULL,   -- normalised, case-folded relative path
    rel_path       TEXT NOT NULL,   -- relative path as spelled on the drive
    size           INTEGER NOT NULL,
    mtime_ns       INTEGER NOT NULL,
    hash           TEXT,
    hash_size      INTEGER,
    hash_mtime_ns  INTEGER,
    seen_at        TEXT NOT NULL,
    deleted_at     TEXT,
    PRIMARY KEY (drive_uuid, key)
);
CREATE TABLE IF NOT EXISTS verify_runs (
    drive_uuid   TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT
);
"""

MIGRATIONS = [
    "ALTER TABLE files ADD COLUMN verified_at TEXT",
    # set when verify finds the backup copy damaged; cleared when rewritten or verified good
    "ALTER TABLE files ADD COLUMN bad INTEGER NOT NULL DEFAULT 0",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_precise() -> str:
    """Microsecond timestamps, for ordering verify runs and checks."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class FileRow:
    key: str
    rel_path: str
    size: int
    mtime_ns: int
    hash: Optional[str] = None
    hash_size: Optional[int] = None
    hash_mtime_ns: Optional[int] = None
    deleted_at: Optional[str] = None
    bad: int = 0

    @property
    def valid_hash(self) -> Optional[str]:
        """The cached checksum, if the file has not changed since it was taken."""
        if self.hash and self.hash_size == self.size and self.hash_mtime_ns == self.mtime_ns:
            return self.hash
        return None


class Catalog:
    def __init__(self, path: Path):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        for sql in MIGRATIONS:
            try:
                self.db.execute(sql)
            except sqlite3.OperationalError:
                pass  # already applied

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def load(self, drive_uuid: str, key_prefix: str) -> Dict[str, FileRow]:
        """All rows (current and deleted) under one root folder of a drive."""
        cur = self.db.execute(
            "SELECT key, rel_path, size, mtime_ns, hash, hash_size, hash_mtime_ns, deleted_at, bad"
            " FROM files WHERE drive_uuid = ? AND (key = ? OR substr(key, 1, ?) = ?)",
            (drive_uuid, key_prefix, len(key_prefix) + 1, key_prefix + "/"),
        )
        return {r[0]: FileRow(*r) for r in cur}

    def record_scan(
        self,
        drive_uuid: str,
        key_prefix: str,
        seen: Iterable[FileRow],
    ) -> None:
        """Store a fresh scan of one root folder; mark missing files deleted."""
        # Unique per scan, so files missing from this scan are told apart even
        # when two scans happen within the same second.
        stamp = f"{now_iso()}#{time.monotonic_ns()}"
        seen = list(seen)
        with self.db:
            self.db.executemany(
                "INSERT INTO files (drive_uuid, key, rel_path, size, mtime_ns, seen_at, deleted_at)"
                " VALUES (?, ?, ?, ?, ?, ?, NULL)"
                " ON CONFLICT(drive_uuid, key) DO UPDATE SET"
                "  rel_path = excluded.rel_path, size = excluded.size,"
                "  mtime_ns = excluded.mtime_ns, seen_at = excluded.seen_at, deleted_at = NULL",
                [(drive_uuid, r.key, r.rel_path, r.size, r.mtime_ns, stamp) for r in seen],
            )
            self.db.execute(
                "UPDATE files SET deleted_at = ? WHERE drive_uuid = ? AND deleted_at IS NULL"
                " AND (key = ? OR substr(key, 1, ?) = ?) AND seen_at <> ?",
                (now_iso(), drive_uuid, key_prefix, len(key_prefix) + 1, key_prefix + "/", stamp),
            )

    def store_hash(self, drive_uuid: str, row: FileRow, digest: str) -> None:
        """Save a checksum. Committed in batches by `commit()`."""
        self.db.execute(
            "UPDATE files SET hash = ?, hash_size = ?, hash_mtime_ns = ?"
            " WHERE drive_uuid = ? AND key = ?",
            (digest, row.size, row.mtime_ns, drive_uuid, row.key),
        )
        row.hash, row.hash_size, row.hash_mtime_ns = digest, row.size, row.mtime_ns

    def record_file(self, drive_uuid: str, row: FileRow, digest: Optional[str]) -> None:
        """Store one file just written by a sync, with its checksum."""
        self.db.execute(
            "INSERT INTO files (drive_uuid, key, rel_path, size, mtime_ns, hash, hash_size,"
            " hash_mtime_ns, seen_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)"
            " ON CONFLICT(drive_uuid, key) DO UPDATE SET rel_path = excluded.rel_path,"
            "  size = excluded.size, mtime_ns = excluded.mtime_ns, hash = excluded.hash,"
            "  hash_size = excluded.hash_size, hash_mtime_ns = excluded.hash_mtime_ns,"
            "  seen_at = excluded.seen_at, deleted_at = NULL, bad = 0",
            (
                drive_uuid, row.key, row.rel_path, row.size, row.mtime_ns,
                digest, row.size if digest else None, row.mtime_ns if digest else None, now_iso(),
            ),
        )

    def mark_deleted(self, drive_uuid: str, key: str) -> None:
        self.db.execute(
            "UPDATE files SET deleted_at = ? WHERE drive_uuid = ? AND key = ?",
            (now_iso(), drive_uuid, key),
        )

    # --- verification -------------------------------------------------

    def open_verify_run(self, drive_uuid: str) -> str:
        """Start a verify run, or continue the last one if it never finished.

        Returns the run's start time; files verified since then are skipped.
        """
        row = self.db.execute(
            "SELECT rowid, started_at, finished_at FROM verify_runs WHERE drive_uuid = ?"
            " ORDER BY rowid DESC LIMIT 1",
            (drive_uuid,),
        ).fetchone()
        if row and row[2] is None:
            return row[1]
        started = now_precise()
        with self.db:
            self.db.execute("INSERT INTO verify_runs (drive_uuid, started_at) VALUES (?, ?)", (drive_uuid, started))
        return started

    def finish_verify_run(self, drive_uuid: str, started_at: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE verify_runs SET finished_at = ? WHERE drive_uuid = ? AND started_at = ?",
                (now_iso(), drive_uuid, started_at),
            )

    def last_verified(self, drive_uuid: str) -> Optional[str]:
        row = self.db.execute(
            "SELECT finished_at FROM verify_runs WHERE drive_uuid = ? AND finished_at IS NOT NULL"
            " ORDER BY rowid DESC LIMIT 1",
            (drive_uuid,),
        ).fetchone()
        return row[0] if row else None

    def verified_since(self, drive_uuid: str, since: str) -> set:
        cur = self.db.execute(
            "SELECT key FROM files WHERE drive_uuid = ? AND verified_at >= ? AND deleted_at IS NULL",
            (drive_uuid, since),
        )
        return {r[0] for r in cur}

    def mark_verified(self, drive_uuid: str, key: str) -> None:
        self.db.execute(
            "UPDATE files SET verified_at = ?, bad = 0 WHERE drive_uuid = ? AND key = ?",
            (now_precise(), drive_uuid, key),
        )

    def mark_bad(self, drive_uuid: str, key: str) -> None:
        self.db.execute("UPDATE files SET bad = 1 WHERE drive_uuid = ? AND key = ?", (drive_uuid, key))

    def commit(self) -> None:
        self.db.commit()
