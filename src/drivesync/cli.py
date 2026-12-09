"""Command line entry point."""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass
import os
import sys
from pathlib import Path
from typing import List, Optional, TextIO

from drivesync import __version__
from drivesync.config import Config, default_config_path
from drivesync.drives import DEFAULT_VOLUMES_DIR, UuidLookup, discover_drives, macos_volume_uuid
from drivesync.mapping import FolderMap, StartupError, startup
from drivesync.catalog import Catalog
from drivesync.plan import CHECKSUM, QUICK, Plan
from drivesync.run import Paused, compute_hashes, estimate_checksum, make_plans, scan
from drivesync.apply import APPLIED_KINDS, TRASH_DAYS, DriveGone, ExpiredTrash, Progress, apply_plan, expired_trash

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_STARTUP = 2
EXIT_PAUSED = 130

DETAIL_LIMIT = 10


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


def human_duration(seconds: float) -> str:
    if seconds < 1:
        return "under a second"
    if seconds < 60:
        return f"about {max(1, round(seconds))} s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"about {minutes} min"
    return f"about {minutes // 60} h {minutes % 60:02d} min"


def ask_mode(scanned, est, primary_name: str, out: TextIO, inp: TextIO) -> str:
    total = est.total_bytes()
    speeds = ", ".join(
        f"{name} {human_bytes(int(v))}/s" for name, v in est.speeds.items() if v
    )
    out.write("\nHow should files be compared?\n")
    out.write(
        f"  1) Quick (size and date)   no extra time (the scan just took {human_duration(scanned.seconds).replace('about ', '')})\n"
    )
    if total:
        out.write(
            f"  2) Checksum                reads {human_bytes(total)}, {human_duration(est.seconds(primary_name))}"
            + (f" ({speeds})" if speeds else "")
            + (" (assuming 100 MB/s where speed could not be measured)" if est.assumed(primary_name) else "")
            + "\n"
        )
    else:
        out.write("  2) Checksum                no extra time; all checksums are cached\n")
    out.write("Choose 1 or 2 [1]: ")
    out.flush()
    answer = inp.readline().strip()
    return CHECKSUM if answer == "2" else QUICK


def print_plan(plan: Plan, details: bool, out: TextIO, dry_run: bool = True) -> None:
    note = ", dry run: nothing was changed" if dry_run else ""
    out.write(f"\nBackup {plan.backup_name}  ({plan.mode} mode{note})\n")
    labels = [
        ("copy", "Copy (new on the primary)"),
        ("update", "Update (changed on the primary)"),
        ("move", "Move (renamed or moved on the primary)"),
        ("trash", "Move to trash (not on the primary)"),
    ]
    width = max(len(l) for _, l in labels)
    for kind, label in labels:
        acts = plan.of(kind)
        size = sum(a.size for a in acts)
        size_txt = f"  {human_bytes(size)}" if kind in ("copy", "update", "trash") and acts else ""
        noun = "file " if len(acts) == 1 else "files"
        out.write(f"  {label.ljust(width)}  {len(acts):>7} {noun}{size_txt}\n")
    if plan.trash_roots:
        out.write(
            "  Root folders not on the primary, going to trash whole: " + ", ".join(plan.trash_roots) + "\n"
        )
    if not plan.actions:
        if not plan.trash_roots:
            out.write("  Already in sync.\n")
        return
    out.write(
        f"  Space: {human_bytes(plan.free_bytes)} free, sync needs {human_bytes(plan.bytes_needed)}"
        + ("" if plan.fits else "  NOT ENOUGH SPACE")
        + "\n"
    )
    if plan.mass_change:
        out.write(
            "  Warning: this would update or trash more than 10% of the files on this backup."
            " Check the right drives are connected.\n"
        )
    for kind, label in labels:
        acts = plan.of(kind)
        if not acts:
            continue
        out.write(f"\n  {label}:\n")
        shown = acts if details else acts[:DETAIL_LIMIT]
        for a in shown:
            if kind == "move":
                out.write(f"    {a.from_path} -> {a.backup_path}\n")
            elif kind == "trash" or (kind == "update" and a.keep_old):
                out.write(f"    {a.backup_path}  ({a.reason})\n")
            else:
                out.write(f"    {a.backup_path}\n")
        if len(acts) > len(shown):
            out.write(f"    ... and {len(acts) - len(shown)} more (use --details to list all)\n")


@dataclass
class Prepared:
    catalog: Catalog
    scanned: object
    mode: str
    plans: List[Plan]


def prepare(args, uuid_lookup: UuidLookup, out: TextIO, err: TextIO, inp: TextIO):
    """Startup check, scan, mode question and plans. Returns Prepared or an exit code."""
    cfg = Config.load(args.config)
    drives = discover_drives(args.volumes_dir, uuid_lookup)
    try:
        fmap = startup(drives, cfg.primary_uuid)
    except StartupError as e:
        err.write(f"Cannot continue: {e}\n")
        return EXIT_STARTUP

    in_use = [d for d in fmap.backups if any(bf.drive is d for w in fmap.copies.values() for bf in w)]
    if args.backups:
        wanted = {n.casefold() for n in args.backups}
        unknown = wanted - {d.name.casefold() for d in fmap.backups}
        if unknown:
            err.write("Not a connected backup: " + ", ".join(sorted(unknown)) + "\n")
            return EXIT_USAGE
        in_use = [d for d in in_use if d.name.casefold() in wanted]
    if not in_use:
        err.write("No connected backup shares a root folder with the primary; nothing to do.\n")
        return EXIT_OK

    catalog = Catalog(args.catalog)
    try:
        scanned = scan(catalog, fmap, in_use, progress=lambda m: err.write(m + "\n"))
        mode = args.mode
        if mode is None:
            if inp.isatty():
                est = estimate_checksum(scanned)
                mode = ask_mode(scanned, est, fmap.primary.name, out, inp)
            else:
                mode = QUICK
        if mode == CHECKSUM:
            est = estimate_checksum(scanned, measure=False)
            total = est.total_bytes()
            if total:
                err.write(f"Computing checksums for {human_bytes(total)} (Ctrl-C pauses; progress is kept)\n")
                compute_hashes(catalog, scanned, est)
        plans = make_plans(scanned, mode)
    except (Paused, KeyboardInterrupt):
        catalog.close()
        err.write("\nPaused. Checksums finished so far are saved; run the same command to resume.\n")
        return EXIT_PAUSED
    except BaseException:
        catalog.close()
        raise
    return Prepared(catalog, scanned, mode, plans)


def print_expired(expired: ExpiredTrash, out: TextIO) -> None:
    if expired.files or expired.folders:
        out.write(
            f"  Trash older than {TRASH_DAYS} days to empty: {expired.files} files, {human_bytes(expired.bytes)}"
            " (deleted for good)\n"
        )


def cmd_plan(args, uuid_lookup: UuidLookup, out: TextIO, err: TextIO, inp: TextIO) -> int:
    prep = prepare(args, uuid_lookup, out, err, inp)
    if isinstance(prep, int):
        return prep
    drives = {d.name: d for d in prep.scanned.backups}
    try:
        for plan in prep.plans:
            print_plan(plan, args.details, out)
            print_expired(expired_trash(drives[plan.backup_name]), out)
    finally:
        prep.catalog.close()
    return EXIT_OK


def confirm(question: str, out: TextIO, inp: TextIO, expect: str = "y") -> bool:
    out.write(question)
    out.flush()
    return inp.readline().strip().lower() == expect


def progress_printer(err: TextIO):
    tty = err.isatty()
    last = [0.0]

    def show(p: Progress) -> None:
        now = time.monotonic()
        if now - last[0] < (0.5 if tty else 30):
            return
        last[0] = now
        line = (
            f"  {p.files_done}/{p.files_total} files, {human_bytes(p.bytes_done)} of"
            f" {human_bytes(p.bytes_total)}  {p.current[-60:]}"
        )
        err.write(("\r" + line[:120].ljust(120)) if tty else line + "\n")
        err.flush()

    return show


def cmd_sync(args, uuid_lookup: UuidLookup, out: TextIO, err: TextIO, inp: TextIO) -> int:
    if not args.yes and not inp.isatty():
        err.write("Not running in a terminal, so I can't ask before changing drives. Add --yes to go ahead.\n")
        return EXIT_USAGE
    prep = prepare(args, uuid_lookup, out, err, inp)
    if isinstance(prep, int):
        return prep
    drives = {d.name: d for d in prep.scanned.backups}
    code = EXIT_OK
    try:
        for plan in prep.plans:
            print_plan(plan, args.details, out, dry_run=False)
            todo = [a for a in plan.actions if a.kind in APPLIED_KINDS]
            expired = expired_trash(drives[plan.backup_name])
            print_expired(expired, out)
            if not todo and not expired.folders and not plan.trash_roots:
                out.write("  Nothing to change on this backup.\n")
                continue
            if todo and not plan.fits:
                out.write(f"  Skipping {plan.backup_name}: not enough free space.\n")
                code = EXIT_USAGE
                continue
            if plan.mass_change and not args.allow_mass_change:
                if args.yes or not confirm(
                    "\n  This changes more than 10% of the files on this backup. Type yes to continue: ",
                    out, inp, expect="yes",
                ):
                    out.write(f"  Skipped {plan.backup_name}. Use --allow-mass-change if this is expected.\n")
                    code = EXIT_USAGE
                    continue
            parts = []
            counts = {k: len(plan.of(k)) for k in ("copy", "update", "move", "trash")}
            if counts["copy"] or counts["update"]:
                parts.append(f"copy or update {counts['copy'] + counts['update']} ({human_bytes(plan.bytes_needed)})")
            if counts["move"]:
                parts.append(f"move {counts['move']}")
            if counts["trash"]:
                parts.append(f"send {counts['trash']} to trash")
            if expired.folders:
                parts.append(f"empty {expired.files} files from old trash")
            if not args.yes and not confirm(
                f"\nOn {plan.backup_name}: " + ", ".join(parts) + ". Go ahead? [y/N] ",
                out, inp,
            ):
                out.write(f"  Skipped {plan.backup_name}. Nothing was changed.\n")
                continue

            err.write(f"Writing to {plan.backup_name} (Ctrl-C pauses; finished files are kept)\n")
            try:
                result = apply_plan(
                    prep.catalog, prep.scanned, drives[plan.backup_name], plan, progress_printer(err), purge=expired
                )
            except Paused as p:
                done = p.args[0].done if p.args else 0
                err.write(
                    f"\nPaused after {done} files. Nothing is half-written. Run drivesync sync again to resume.\n"
                )
                return EXIT_PAUSED
            except DriveGone:
                err.write(
                    "\nA drive was disconnected. Files finished before that are safe."
                    " Reconnect it and run drivesync sync again to resume.\n"
                )
                return EXIT_PAUSED
            if err.isatty():
                err.write("\n")
            out.write(
                f"\n{plan.backup_name}: copied {result.copied}, updated {result.updated}"
                f" ({human_bytes(result.bytes_written)}, every copy verified by checksum),"
                f" moved {result.moved}, sent {result.trashed} to trash"
                + (f", emptied {result.purged_files} old trash files ({human_bytes(result.purged_bytes)})" if result.purged_files else "")
                + ".\n"
            )
            if result.skipped:
                code = EXIT_USAGE
                out.write(f"  {len(result.skipped)} files were skipped:\n")
                for path, reason in result.skipped[:DETAIL_LIMIT] if not args.details else result.skipped:
                    out.write(f"    {path}  ({reason})\n")
                if len(result.skipped) > DETAIL_LIMIT and not args.details:
                    out.write(f"    ... and {len(result.skipped) - DETAIL_LIMIT} more (use --details)\n")
    finally:
        prep.catalog.close()
    return code


def cmd_verify(args, uuid_lookup: UuidLookup, out: TextIO, err: TextIO, inp: TextIO) -> int:
    from drivesync.verify import CORRUPT, plan_verify, repair, run_verify

    if args.repair and not args.yes and not inp.isatty():
        err.write("Not running in a terminal, so I can't ask before repairing. Add --yes to go ahead.\n")
        return EXIT_USAGE
    args.mode = QUICK  # verify reads contents itself; the comparison question does not apply
    prep = prepare(args, uuid_lookup, out, err, inp)
    if isinstance(prep, int):
        return prep
    code = EXIT_OK
    try:
        for backup in prep.scanned.backups:
            work = plan_verify(prep.catalog, prep.scanned, backup, measure=True)
            out.write(f"\nVerify {backup.name}\n")
            last = prep.catalog.last_verified(backup.uuid)
            out.write(f"  Last full verify: {last[:10] if last else 'never'}\n")
            if work.already_done:
                out.write(f"  Resuming: {work.already_done} files were already checked in the unfinished run.\n")
            if work.not_checkable:
                out.write(
                    f"  {work.not_checkable} files have no copy of the same size on the primary to compare with"
                    " (see drivesync plan).\n"
                )
            if not work.jobs:
                prep.catalog.finish_verify_run(backup.uuid, work.run_started)
                out.write("  Nothing left to check.\n")
                continue
            out.write(
                f"  To check: {len(work.jobs)} files, reading {human_bytes(work.total_bytes)},"
                f" {human_duration(work.seconds())}\n"
            )
            if not args.yes and inp.isatty():
                out.write("  Start? [Y/n] ")
                out.flush()
                if inp.readline().strip().lower() not in ("", "y", "yes"):
                    out.write("  Skipped. Run drivesync verify again to start.\n")
                    continue

            def show(done, total, b_done, b_total, cur, _p=progress_printer(err)):
                _p(Progress(done, total, b_done, b_total, cur))

            try:
                result = run_verify(prep.catalog, prep.scanned, work, show)
            except Paused:
                err.write("\nPaused. Files checked so far are saved; run drivesync verify again to resume.\n")
                return EXIT_PAUSED
            except OSError:
                err.write("\nA drive was disconnected. Reconnect it and run drivesync verify again to resume.\n")
                return EXIT_PAUSED
            if err.isatty():
                err.write("\n")
            bad = [p for p, _ in result.problems]
            out.write(
                f"  Checked {result.checked} files ({human_bytes(result.bytes_read)} read):"
                f" {result.checked - len(bad) - len(result.unreadable)} good, {len(bad)} bad,"
                f" {len(result.unreadable)} unreadable.\n"
            )
            for path, verdict in result.problems:
                why = (
                    "changed since it was copied, though its size and date did not"
                    if verdict == CORRUPT
                    else "different from the primary's copy"
                )
                out.write(f"    BAD  {path}  ({why})\n")
            for path, msg in result.unreadable:
                out.write(f"    UNREADABLE  {path}  ({msg})\n")
            if result.unreadable:
                code = EXIT_USAGE
            if not bad:
                continue
            code = EXIT_USAGE
            if not args.repair:
                out.write(f"  Run drivesync verify {backup.name} --repair to recopy them from the primary.\n")
                continue
            if not args.yes and not confirm(
                f"  Recopy {len(bad)} files from the primary to {backup.name}? [y/N] ", out, inp
            ):
                continue
            try:
                fixed, failed = repair(prep.catalog, prep.scanned, backup, bad)
            except Paused:
                err.write("\nPaused. Run drivesync verify again to continue.\n")
                return EXIT_PAUSED
            out.write(f"  Repaired {len(fixed)} files, each copy verified by checksum.\n")
            for path, msg in failed:
                out.write(f"    NOT REPAIRED  {path}  ({msg})\n")
            if not failed and not result.unreadable:
                code = EXIT_OK
    finally:
        prep.catalog.close()
    return code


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
    parser.add_argument("--catalog", type=Path, default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser(
        "status",
        help="Check the connected drives and show which root folders are on which backups (read-only).",
    )
    pp = sub.add_parser(
        "plan",
        help="Dry run: show what a sync would copy, update, move or trash on each backup.",
    )
    pp.add_argument("backups", nargs="*", help="Backup drive names (default: every connected backup)")
    pp.add_argument("--mode", choices=[QUICK, CHECKSUM], help="Skip the question and use this mode")
    pp.add_argument("--details", action="store_true", help="List every file, not just the first few")
    sy = sub.add_parser(
        "sync",
        help="Show the plan, ask, then copy new and changed files to each backup (verified, pausable).",
    )
    sy.add_argument("backups", nargs="*", help="Backup drive names (default: every connected backup)")
    sy.add_argument("--mode", choices=[QUICK, CHECKSUM], help="Skip the question and use this mode")
    sy.add_argument("--details", action="store_true", help="List every file, not just the first few")
    sy.add_argument("--yes", action="store_true", help="Don't ask before writing")
    sy.add_argument(
        "--allow-mass-change", action="store_true", help="Go ahead even if over 10%% of a backup's files change"
    )
    vf = sub.add_parser(
        "verify",
        help="Reread backup files and check them against their checksums, to catch silent corruption.",
    )
    vf.add_argument("backups", nargs="*", help="Backup drive names (default: every connected backup)")
    vf.add_argument("--repair", action="store_true", help="Recopy bad files from the primary")
    vf.add_argument("--yes", action="store_true", help="Don't ask before starting or repairing")
    sp = sub.add_parser("set-primary", help="Remember which connected drive is the primary.")
    sp.add_argument("path", help="The primary drive, for example /Volumes/Main")
    return parser


def main(
    argv: Optional[List[str]] = None,
    uuid_lookup: UuidLookup = macos_volume_uuid,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    inp: TextIO = sys.stdin,
) -> int:
    args = build_parser().parse_args(argv)
    if args.catalog is None:
        args.catalog = args.config.parent / "catalog.db"
    if args.command == "plan":
        return cmd_plan(args, uuid_lookup, out, err, inp)
    if args.command == "verify":
        return cmd_verify(args, uuid_lookup, out, err, inp)
    if args.command == "sync":
        return cmd_sync(args, uuid_lookup, out, err, inp)
    if args.command == "set-primary":
        return cmd_set_primary(args, uuid_lookup, out, err)
    return cmd_status(args, uuid_lookup, out, err)
