# kuma-stats-check

Uptime Kuma can lose part of its daily statistics when it is upgraded from v1 to v2 on a system
whose time zone is not UTC ([issue #8217](https://github.com/louislam/uptime-kuma/issues/8217)).
There is no error message. This tool looks for that loss in your `kuma.db`.

The tool only reads. It does not repair anything, it does not use the network, and it shows monitor
IDs but no names, URLs, or tokens. The merge command below changes the copy, never the original.

The official Docker image runs in UTC unless you set `TZ`, so a default Docker setup is not
expected to have this problem.

![Flow chart. 1: Copy kuma.db. 2: Run the tool on the copy. 3: Read the result. If none is found, that is not proof that nothing is missing. If records are missing or suspected, look for a v1 backup. With a backup, check with it and then decide on a repair. Without one, there is no repair that we know of.](check-and-decide.svg)

## Use it on a copy

The commands are for Linux and macOS. You need Python 3.9 or newer and nothing else.

> **The copy is private.** `kuma.db` holds password hashes, notification tokens, and internal
> addresses. Do not share it or attach it to an issue. Delete it when you are done (step 4).

**1. Get the tool.** Put `kuma_stats_check.py` in a new folder and open a terminal in that folder.

**2. Copy and check.** Recent changes can sit in a separate `kuma.db-wal` file, sometimes even after
Uptime Kuma has stopped. These commands copy both files, merge the two copies into one file, and run
the check. Uptime Kuma is stopped for a few seconds.

With Docker, find the container name with `docker ps`. If it is not `uptime-kuma`, change the first
line:

```bash
KUMA=uptime-kuma
mkdir -m 700 check && {
  docker stop "${KUMA}"
  docker cp "${KUMA}:/app/data/kuma.db" check/
  docker cp "${KUMA}:/app/data/kuma.db-wal" check/
  docker start "${KUMA}"
} &&
python3 -c "import sqlite3; sqlite3.connect('file:check/kuma.db?mode=rw', uri=True).execute('PRAGMA journal_mode=DELETE')" &&
python3 kuma_stats_check.py check/kuma.db
```

Without Docker, the file is `data/kuma.db` in the Uptime Kuma folder. Stop Uptime Kuma, change the
first line, run this, and start Uptime Kuma again:

```bash
DATA=/path/to/uptime-kuma/data
mkdir -m 700 check && {
  cp "${DATA}/kuma.db-wal" check/
  cp "${DATA}/kuma.db" check/
} &&
python3 -c "import sqlite3; sqlite3.connect('file:check/kuma.db?mode=rw', uri=True).execute('PRAGMA journal_mode=DELETE')" &&
python3 kuma_stats_check.py check/kuma.db
```

An error about a missing `kuma.db-wal` is fine. It means that there was nothing to merge. If the
`check` folder already exists, nothing runs. Delete it first (step 4), because an old `-wal` file
next to a new copy gives wrong results.

**3. Add a v1 backup, if you have one.** This is the only exact check. Use the `kuma.db` from before
the upgrade, and its `kuma.db-wal` file if there is one. Change the first line to the backup folder:

```bash
BACKUP=/path/to/v1-backup
mkdir -m 700 check-v1 && {
  cp "${BACKUP}/kuma.db-wal" check-v1/
  cp "${BACKUP}/kuma.db" check-v1/
} &&
python3 -c "import sqlite3; sqlite3.connect('file:check-v1/kuma.db?mode=rw', uri=True).execute('PRAGMA journal_mode=DELETE')" &&
python3 kuma_stats_check.py check/kuma.db --v1-backup check-v1/kuma.db
```

**4. Delete the copies.** Keep your original v1 backup.

```bash
rm -rf check check-v1
```

Add `--json` for output that a script can read.

## What it checks

1. **v1 backup (exact).** Counts the old records per UTC day and compares them with the daily rows.
   The day of the upgrade is left out.
2. **Hourly rows (reliable, about the last 30 days).** A daily row should never hold less than the
   hourly rows of the same day.
3. **Pattern (a hint only).** v2 deletes hourly rows after 30 days. For older days, the tool looks
   for 7 or more days in a row that are all short by about the same amount.

## What the result means

| Result | Exit code | Meaning |
| --- | --- | --- |
| Missing records found | 1 | Check 1 or 2 found daily rows with too few records. |
| Missing records suspected | 1 | Only the pattern check found something. It is not proof. |
| No missing records found by these checks | 0 | Nothing was found. This is not proof that nothing is missing. |
| Could not check | 2 | Wrong file, unfinished upgrade, no statistics, or a file that is in use. |

If the result line ends with "older days could not be judged (N)", the tool cannot say anything about
those N days. Days are counted per monitor, so 3 monitors over 10 days are 30 days. All dates are in UTC.

## Limits

- SQLite only. MariaDB is not supported.
- The pattern check can be wrong. A check interval that was changed later, checks that were
  very slow or often ran into a long timeout, or a computer that was off at the same hours every day can look the same.
- The pattern check does not suspect days that are short by about 1.5 hours or less, because slow
  checks on v1 cause that too. So zones one hour behind UTC (UTC-1, such as Cape Verde) can only be
  found with a v1 backup or the hourly rows. Zones ahead of UTC, such as London in summer, lose much
  more than an hour and are not affected by this limit.
- It can also miss real loss: fewer than 7 similar days in a row, monitors whose number of checks
  changes a lot from day to day, push monitors, monitors with fewer than 24 checks a day,
  monitors that were always in maintenance, or an interval that was changed
  before or after the upgrade.
- If you copied `kuma.db` while Uptime Kuma was running, the tool cannot always tell.
- It compares the number of records. It does not check ping times, and it does not report hourly
  rows that were moved to a different hour.
- The checks follow the code of Uptime Kuma 2.5.13. Other versions may behave differently.

## Tests

```bash
python3 -m unittest -v
```

The tests build small temporary databases that imitate the upgrade. The tool was also run on test
data that was upgraded from 1.23.17 to 2.5.13 with the official Docker images. It has not been
tested on a large real installation.

## About

How we tested the upgrade, how to avoid the loss, and how to repair it from a v1 backup:
[Uptime Kuma v1 to v2: Why Daily Stats Go Missing](https://nightbuildlab.com/blog/upgrade-uptime-kuma-v1-to-v2).

This tool is not affiliated with or endorsed by the
Uptime Kuma project. MIT license, see [LICENSE](LICENSE).
