"""Command line entry point."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional, TextIO

from drivesync import __version__
from drivesync.config import Config, default_config_path
from drivesync.drives import DEFAULT_VOLUMES_DIR, UuidLookup, discover_drives, macos_volume_uuid
from drivesync.mapping import FolderMap, StartupError, startup

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_STARTUP = 2


def human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.2f} {unit}"
        size /= 1000
    return f"{n} B"  # unreachable


def print_map(fmap: FolderMap, out: TextIO) -> None:
    p = fmap.primary
    out.write(f"Drives connected: {1 + len(fmap.backups)}\n")
    out.write(
        f"  Primary  {p.name}  ({human_bytes(p.used_bytes)} used of {human_bytes(p.total_bytes)})\n"
    )
    for d in fmap.backups:
        out.write(
            f"  Backup   {d.name}  ({human_bytes(d.used_bytes)} used of {human_bytes(d.total_bytes)})\n"
        )

    out.write("\nPrimary root folders and where they are backed up\n")
    if not fmap.copies:
        out.write("  (the primary has no root folders)\n")
    width = max((len(n) for n in fmap.copies), default=0)
    for name, where in fmap.copies.items():
        if where:
            places = ", ".join(
                f"{bf.drive.name}" + (f" (as \"{bf.name}\")" if bf.name_differs else "")
                for bf in where
            )
        else:
            places = "NO BACKUP"
        out.write(f"  {name.ljust(width)}  {places}\n")

    if fmap.unmatched:
        out.write("\nBackup folders with no matching folder on the primary (will not be synced)\n")
        for bf in fmap.unmatched:
            out.write(f"  {bf.drive.name}/{bf.name}\n")

    idle = [d.name for d in fmap.backups if not any(
        bf.drive is d for where in fmap.copies.values() for bf in where
    )]
    if idle:
        out.write("\nDrives with no folders matching the primary: " + ", ".join(idle) + "\n")

    unbacked = fmap.unbacked
    total = len(fmap.copies)
    out.write(
        f"\nSummary: {total - len(unbacked)} of {total} primary root folders have at least one backup"
        + (f"; {len(unbacked)} have none." if unbacked else ".")
        + "\n"
    )


def cmd_status(args: argparse.Namespace, uuid_lookup: UuidLookup, out: TextIO, err: TextIO) -> int:
    cfg = Config.load(args.config)
    drives = discover_drives(args.volumes_dir, uuid_lookup)
    try:
        fmap = startup(drives, cfg.primary_uuid)
    except StartupError as e:
        err.write(f"Cannot continue: {e}\n")
        return EXIT_STARTUP
    print_map(fmap, out)
    return EXIT_OK


def cmd_set_primary(args: argparse.Namespace, uuid_lookup: UuidLookup, out: TextIO, err: TextIO) -> int:
    target = Path(args.path)
    drives = discover_drives(args.volumes_dir, uuid_lookup)
    match = next((d for d in drives if d.path.resolve() == target.resolve()), None)
    if match is None:
        err.write(
            f"{target} is not a connected drive. Connected: "
            + (", ".join(str(d.path) for d in drives) or "none")
            + "\n"
        )
        return EXIT_USAGE
    if not match.uuid:
        err.write(f"Could not read the volume UUID of {target}.\n")
        return EXIT_USAGE
    cfg = Config.load(args.config)
    cfg.primary_uuid = match.uuid
    cfg.primary_name = match.name
    cfg.save(args.config)
    out.write(f"Primary drive set to {match.name} ({match.uuid}). Nothing was written to the drive.\n")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drivesync",
        description="Keep backup drives in sync with one primary drive, root folder by root folder.",
    )
    parser.add_argument("--version", action="version", version=f"drivesync {__version__}")
    parser.add_argument(
        "--config", type=Path, default=default_config_path(), help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--volumes-dir",
        type=Path,
        default=Path(os.environ.get("DRIVESYNC_VOLUMES_DIR", DEFAULT_VOLUMES_DIR)),
        help=argparse.SUPPRESS,
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser(
        "status",
        help="Check the connected drives and show which root folders are on which backups (read-only).",
    )
    sp = sub.add_parser("set-primary", help="Remember which connected drive is the primary.")
    sp.add_argument("path", help="The primary drive, for example /Volumes/Main")
    return parser


def main(
    argv: Optional[List[str]] = None,
    uuid_lookup: UuidLookup = macos_volume_uuid,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "set-primary":
        return cmd_set_primary(args, uuid_lookup, out, err)
    return cmd_status(args, uuid_lookup, out, err)
