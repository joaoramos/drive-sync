# drivesync

Keeps several backup drives in sync with one primary drive, root folder by root folder.
Each root folder on a backup is synced with the root folder of the same name on the primary.
To put a folder on a backup, create an empty folder with that name at the backup's root.

Runs on macOS. The primary drive is never written to.

## Status

Milestone 5. The tool checks the connected drives, maps root folders, keeps a file index, shows
a dry-run plan, and syncs backups: it copies new and changed files, moves renamed or moved files,
and sends files deleted from the primary to a trash folder that is emptied after 90 days. It can
also reread a backup to find files that have silently gone bad.

## Install

Needs Python 3.9 or newer; the `python3` that comes with Apple's Command Line Tools works.
Editable installs need pip 21.3 or newer, so update pip first:

```sh
python3 -m pip install --user --upgrade pip
python3 -m pip install --user -e .
```

The `drivesync` command lands in `~/Library/Python/3.9/bin`, which is not on the PATH by
default. Either run it as `python3 -m drivesync ...`, or add that folder to your PATH:

```sh
echo 'export PATH="$HOME/Library/Python/3.9/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc
```

## Use

Tell the tool once which drive is the primary. It remembers the drive's volume UUID in
`~/Library/Application Support/drivesync/config.json` and writes nothing to the drive.

```sh
drivesync set-primary /Volumes/Main
```

Then, with the primary and at least one backup plugged in:

```sh
drivesync status
```

`status` stops with a message if fewer than two drives are connected, or if the primary is not
one of them. Otherwise it prints each primary root folder and the backups that hold it. It also
lists folders with no backup and folders on a backup with no match on the primary.
Names are matched the way Mac OS Extended compares them, so `Photos` and `photos` match.

## Dry run

```sh
drivesync plan              # every connected backup
drivesync plan Old2TB       # one backup
drivesync plan --details    # list every file, not just the first 10 per group
```

The tool first reads file names, sizes and dates. It then asks how to compare files and shows an
estimated time for each option:

- **Quick** compares size and date. It takes no extra time.
- **Checksum** reads file contents. Its estimate comes from a short read-speed test on each drive.
  Checksums are cached, so unchanged files are never read twice. Press Ctrl-C to pause. Run the
  same command again to resume, and finished checksums are kept.

Pass `--mode quick` or `--mode checksum` to skip the question.

Each backup's plan sorts files into these groups:

| Group | Meaning |
| --- | --- |
| Copy | New on the primary |
| Update | Changed on the primary, or newer on the backup. The primary's version always wins; a newer backup copy is kept in trash first. |
| Move | Moved on the primary. Quick mode detects moves by the same name, size and date; checksum mode also detects renames. |
| Move to trash | Not on the primary: deleted there, or only ever on the backup |

Each root folder on a backup ends up an exact copy of the same folder on the primary. Nothing is
deleted outright: anything removed or replaced goes to the backup's trash first. Hidden system
files (`.DS_Store`, `.Spotlight-V100` and the like) are left alone. Root folders on a backup that
the primary doesn't have go to the trash whole, so renaming a root folder on the primary sends the
old one to trash on every backup that has it. A drive that shares no root folder with the primary
is never touched. The plan also checks free space. It warns when more than 10% of a
backup's files would be updated or trashed, in case the wrong drive is connected.

## Sync

```sh
drivesync sync              # every connected backup, one at a time
drivesync sync Old2TB       # one backup
```

`sync` scans, asks quick or checksum like `plan`, then shows each backup's plan and asks
before writing. In this order, it:

1. Moves files that were moved or renamed on the primary (a rename on the backup, no copying).
2. Copies files that are new on the primary and updates files that changed.
3. Moves files that are not on the primary into `.drivesync/trash/<date>/` on the backup,
   keeping their folder layout. Folders left empty are removed.
4. Empties trash folders older than 90 days. This is the only permanent deletion, and the plan
   shows it before you confirm.

When a backup's copy is newer than the primary's, the backup's copy is kept in that same trash
folder before the primary's version replaces it. Each file is copied the same way:

1. It is written to `.drivesync/tmp/` on the backup.
2. The tool checks the primary file did not change during the copy.
3. The copy is read back from the backup and its checksum compared with the original.
4. The copy gets the original's modified date and is renamed into place.

A pause, crash or unplugged drive never leaves a half-written file in place. Press Ctrl-C to
pause. Run `drivesync sync` again to resume; finished files are not copied again.

It skips a backup that lacks free space. When at least 20 files and more than 10% of a backup's
files would change, it asks you to type `yes`; `--allow-mass-change` skips that question. Use
`--yes` to skip the other confirmations, for example in a script.

The index lives in `~/Library/Application Support/drivesync/catalog.db`.

## Verify

```sh
drivesync verify                    # every connected backup
drivesync verify Old2TB             # one backup
drivesync verify Old2TB --repair    # also recopy bad files from the primary
```

Old drives can lose data without any error, so the size and date stay the same while the
contents change. `verify` rereads every file in the root folders a backup shares with the
primary:

- **Files copied by `sync`** are compared with the checksum taken when they were copied.
- **Files from before the tool** are compared with the primary's copy, if it has the same size.
- **Files only on the backup**, or a different size from the primary's copy, are not checked.
  `plan` already reports them.

Before reading, it shows how many files and bytes it will read and an estimated time. Ctrl-C
pauses, and the next `verify` resumes where it stopped. A bad file is flagged, so the next
`sync` replaces it from the primary, even in quick mode. `--repair` replaces it straight away,
using the same verified copy.

## Tests

```sh
python3 -m pip install -e '.[dev]'
pytest
```
