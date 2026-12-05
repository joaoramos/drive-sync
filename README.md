# drivesync

Keeps several backup drives in sync with one primary drive, root folder by root folder.
Each root folder on a backup is synced with the root folder of the same name on the primary.
To put a folder on a backup, create an empty folder with that name at the backup's root.

Runs on macOS. The primary drive is never written to.

## Status

Milestone 4. The tool checks the connected drives, maps root folders, keeps a file index, shows
a dry-run plan, and syncs backups: it copies new and changed files, moves renamed or moved files,
and sends files deleted from the primary to a trash folder that is emptied after 90 days.

## Install

```sh
python3 -m pip install --user -e .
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
| Update | Changed on the primary |
| Move | Moved on the primary. Quick mode detects moves by the same name, size and date; checksum mode also detects renames. |
| Move to trash | Deleted from the primary since the tool last saw it |
| Conflict | Newer on the backup, or only ever on the backup. Left alone. |

On the first run the tool has no history yet, so a file that is only on a backup counts as a
conflict, never as a deletion. The plan also checks free space. It warns when more than 10% of a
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
3. Moves files deleted from the primary into `.drivesync/trash/<date>/` on the backup, keeping
   their folder layout. Folders left empty are removed.
4. Empties trash folders older than 90 days. This is the only permanent deletion, and the plan
   shows it before you confirm.

Conflicts and files that only ever existed on a backup are never touched. A file is only sent to
trash if the tool saw it on the primary before. Each file is copied the same way:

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

## Tests

```sh
python3 -m pip install -e '.[dev]'
pytest
```
