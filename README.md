# drivesync

Keeps several backup drives in sync with one primary drive, root folder by root folder.
Each root folder on a backup is synced with the root folder of the same name on the primary.
To put a folder on a backup, create an empty folder with that name at the backup's root.

Runs on macOS. The primary drive is never written to.

## Status

Milestone 1, read-only. The tool checks the connected drives and maps root folders.
Copying is not built yet.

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

## Tests

```sh
python3 -m pip install -e '.[dev]'
pytest
```
