#!/usr/bin/env python3
"""Check an Uptime Kuma v2 SQLite database for daily statistics lost in the v1 to v2 upgrade.

Background: https://github.com/louislam/uptime-kuma/issues/8217
The tool only reads files. It repairs nothing, uses no network, and prints monitor IDs only.

Exit codes: 0 = nothing found by these checks, 1 = missing or suspected, 2 = could not check.
"""

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

DAY = 86400
HOUR = 3600
ISSUE = "https://github.com/louislam/uptime-kuma/issues/8217"

# Limits for the pattern check. It can only suspect, so they lean towards staying quiet.
MIN_STRETCH_DAYS = 7
MIN_KEPT_HOURS = 0.9  # A one-hour offset to the east keeps 1 hour of each day.
# v1 waited a full interval after each check ended, so slow monitors have up to about this much less
# without any loss. The price: UTC-1, which keeps 23 hours, is not suspected.
MAX_KEPT_HOURS = 22.5
FULL_HOURS = (23.5, 24.5)
MIN_CHECKS_A_DAY = 24  # With fewer checks, one check more or less changes the picture.

COPY_HELP = (
    "Stop Uptime Kuma, copy kuma.db and kuma.db-wal to another folder, merge the two copies as "
    "shown in the README, and run this tool on the merged copy."
)
SUMMARIES = {
    "missing": "Missing records found",
    "suspected": "Missing records suspected, not proven",
    "not_found": "No missing records found by these checks",
}
EXIT_CODES = {"not_found": 0, "missing": 1, "suspected": 1, "error": 2}


READ_TABLES = ("setting", "monitor", "heartbeat", "stat_daily", "stat_hourly", "knex_migrations")


class CheckError(Exception):
    """A problem that stops the check, with a message for the user."""


# --- Reading files ---------------------------------------------------------


def fingerprint(path, label):
    """Make sure the main file is complete by itself, and return a value that changes with it."""
    try:
        info = os.stat(path)
        if not os.path.isfile(path):
            raise CheckError(f"{label} is a folder or a special file, not a database file.")
        with open(path, "rb") as file:
            header = file.read(16)
    except FileNotFoundError:
        raise CheckError(f"Could not find {label}. Check the path.") from None
    except OSError:
        raise CheckError(f"No permission to read {label}. Copy it to a folder you own.") from None
    if not header:
        raise CheckError(f"{label} is empty (0 bytes).")
    if header != b"SQLite format 3\0":
        raise CheckError(f"{label} is not a SQLite database. MariaDB is not supported.")
    for suffix in ("-wal", "-journal"):
        try:
            pending = os.path.getsize(path + suffix)
        except OSError:
            pending = 0
        if pending:
            raise CheckError(
                f"{label} has recent changes in a separate {suffix} file. Uptime Kuma may be "
                f"running, or it did not stop cleanly. {COPY_HELP}"
            )
    return info.st_ino, info.st_size, info.st_mtime_ns


def missing_wal_note(path, label):
    """Uptime Kuma can leave changes in the -wal file even after it stops. A copy may lack it."""
    with open(path, "rb") as file:
        uses_wal = file.read(19)[18:] == b"\x02"
    if uses_wal and not os.path.exists(path + "-wal"):
        return (
            f"There is no -wal file next to {label}. If you copied only the main file, the newest "
            "records may be missing from this check. See the README."
        )
    return None


def open_read_only(path):
    # Uptime Kuma uses WAL mode. With mode=ro alone, SQLite may create -shm and -wal files next to
    # the database, or refuse to open it. immutable=1 creates nothing, but it ignores the -wal
    # file and all locks. That is only correct because fingerprint() stops when the -wal file has
    # content, and runs again after the checks to catch a change made in the meantime.
    con = sqlite3.connect(Path(path).as_uri() + "?mode=ro&immutable=1", uri=True)
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA trusted_schema = OFF")
    con.execute("PRAGMA temp_store = MEMORY")
    return con


def table_names(con):
    """Return the names of real tables. Views and virtual tables have no root page."""
    real = {}
    for name, is_real in con.execute("SELECT name, type = 'table' AND rootpage > 0 FROM sqlite_master"):
        real[name] = is_real
    if not all(real.get(name, True) for name in READ_TABLES):
        raise CheckError("A table in the file is not a normal table, so the file was not read.")
    return {name for name, is_real in real.items() if is_real}


def count_value(value):
    """Return a whole number from the file, or stop. The bad value itself is never shown."""
    if type(value) is not int or value < 0:
        raise CheckError("The file has a value that is not a normal number, so the check stopped.")
    return value


def check_is_v2(con):
    tables = table_names(con)
    if not {"monitor", "heartbeat", "setting"} <= tables:
        raise CheckError("The database does not look like an Uptime Kuma database.")
    if not {"stat_daily", "stat_hourly"} <= tables:
        raise CheckError(
            "This looks like a v1 database. It has no statistics tables, so there is nothing to "
            "check yet. Give the v2 database first, and this file with --v1-backup. If you did "
            "upgrade, kuma.db may have been copied without its kuma.db-wal file."
        )
    row = con.execute("SELECT value FROM setting WHERE key = 'migrateAggregateTableState'").fetchone()
    if row and "migrating" in str(row[0]):
        raise CheckError(
            "The file says that the move from v1 to v2 is not finished. Often this only means that "
            "kuma.db was copied without its kuma.db-wal file. Copy both again as shown in the README. "
            "If the message stays, Uptime Kuma may still be moving the data. Let it finish first."
        )
    if not con.execute("SELECT 1 FROM stat_daily LIMIT 1").fetchone():
        raise CheckError(
            "The database has no daily statistics, so there is nothing to check. If Uptime Kuma shows "
            "statistics, kuma.db may have been copied without its kuma.db-wal file."
        )


def read_stats(con, table):
    """Return {monitor_id: {timestamp: (up, down, maintenance)}}."""
    stats = defaultdict(dict)
    for monitor, timestamp, up, down, extras in con.execute(
        f"SELECT monitor_id, timestamp, up, down, extras FROM {table}"
    ):
        try:
            maintenance = json.loads(extras).get("maintenance", 0) if extras else 0
        except (ValueError, TypeError, AttributeError):
            maintenance = None  # count_value() stops here.
        counts = (count_value(up), count_value(down), count_value(maintenance))
        stats[count_value(monitor)][count_value(timestamp)] = counts
    return stats


def read_upgrade_day(con):
    """Return the UTC day v2 first opened this database, or None. v2 stamps its first migration."""
    if "knex_migrations" not in table_names(con):
        return None
    row = con.execute(
        "SELECT migration_time FROM knex_migrations WHERE name = '2023-08-16-0000-create-uptime.js'"
    ).fetchone()
    if not row or not isinstance(row[0], (int, float)):
        return None
    return int(row[0]) // 1000 // DAY * DAY


def read_monitors(con):
    """Return {monitor_id: (type, interval)}. An interval of 0 means unknown."""
    rows = con.execute("SELECT id, type, interval FROM monitor")
    return {count_value(i): (kind, count_value(interval or 0)) for i, kind, interval in rows}


def read_created_dates(con):
    return dict(con.execute("SELECT id, created_date FROM monitor"))


def read_backup(con):
    """Count v1 records per monitor and UTC date, the same way v2 counts each status."""
    tables = table_names(con)
    if "heartbeat" not in tables or "monitor" not in tables:
        raise CheckError("The --v1-backup file does not look like an Uptime Kuma database.")
    if "stat_daily" in tables:
        raise CheckError("The --v1-backup file is already a v2 database. Use one made before the upgrade.")
    # UptimeCalculator.update() in 2.5.13: UP counts as up, DOWN and PENDING count as down, and
    # MAINTENANCE is not added to up. It has its own counter in the "extras" column.
    slot = {1: 0, 0: 1, 2: 1, 3: 2}
    counts = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    for monitor, date, status in con.execute("SELECT monitor_id, DATE(time), status FROM heartbeat"):
        if count_value(status) not in slot:
            raise CheckError("The --v1-backup file has a record with an unknown status.")
        if date is not None:
            counts[count_value(monitor)][date][slot[status]] += 1
    if not counts:
        raise CheckError("The --v1-backup file has no records to compare with.")
    return {
        monitor: {date_to_timestamp(date): tuple(count) for date, count in days.items()}
        for monitor, days in counts.items()
    }


# --- Checks ----------------------------------------------------------------


def date_to_timestamp(date):
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def to_date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")


def shortfall(expected, stored):
    return sum(max(0, e - s) for e, s in zip(expected, stored))


def short_day(monitor, day, expected, stored):
    return {
        "monitor_id": monitor,
        "date": to_date(day),
        "expected": sum(expected),
        "stored": sum(stored),
        "short": shortfall(expected, stored),
    }


def check_backup(backup, daily, upgrade_day):
    """Compare each UTC day in the v1 backup with stat_daily."""
    settled, short = set(), []
    for monitor, days in sorted(backup.items()):
        stored = daily.get(monitor)
        if not stored:
            continue
        first = min(stored)
        # The backup may have been made before or after the upgrade, so the upgrade day is left out.
        end = upgrade_day if upgrade_day is not None else max(stored)
        for day, expected in sorted(days.items()):
            # Old records may have been deleted after the backup, up to the middle of a day.
            if day < first or day >= end or (day == first and min(days) < first):
                continue
            settled.add((monitor, day))
            if shortfall(expected, stored.get(day, (0, 0, 0))):
                short.append(short_day(monitor, day, expected, stored.get(day, (0, 0, 0))))
    return settled, short


def check_hourly(hourly, daily):
    """Compare the hourly rows that are left with stat_daily.

    v2 adds every record to both tables, so a daily row can never be smaller than the hourly rows
    inside that day. It can be larger, because hourly rows are deleted after 30 days. Only a
    smaller daily row is reported, so a day with some hours already deleted gives no false alarm.
    """
    settled, short, matching = set(), [], 0
    for monitor, hours in sorted(hourly.items()):
        sums = defaultdict(lambda: [0, 0, 0])
        for start, counts in hours.items():
            day = start // DAY * DAY
            if start + HOUR > day + DAY:
                # Moved rows from zones like India start at :30, so one row covers two UTC days.
                continue
            for i, count in enumerate(counts):
                sums[day][i] += count
        for day, expected in sorted(sums.items()):
            stored = daily.get(monitor, {}).get(day)
            if stored is None:
                continue  # stat_daily may be set to keep fewer days than stat_hourly.
            if shortfall(expected, stored):
                settled.add((monitor, day))
                short.append(short_day(monitor, day, expected, stored))
            elif sum(stored) == sum(expected):
                settled.add((monitor, day))
                matching += 1
    return settled, short, matching


def steady_stretches(days):
    """Return lists of consecutive days that all have nearly the same number of records."""
    ordered, stretches, i = sorted(days), [], 0
    while i < len(ordered):
        low = high = days[ordered[i]]
        j = i + 1
        while j < len(ordered) and ordered[j] - ordered[j - 1] == DAY:
            low, high = min(low, days[ordered[j]]), max(high, days[ordered[j]])
            if high - low > max(2, high * 0.03):
                break
            j += 1
        if j - i >= MIN_STRETCH_DAYS:
            stretches.append(ordered[i:j])
            i = j
        else:
            i += 1
    return stretches


def check_pattern(daily, monitors, settled, upgrade_day):
    """Look for long stretches of moved days that are all short by about the same amount."""
    # An overwritten row can keep the maintenance count of the row it replaced, because v2 writes
    # "extras" only when it has something to store. So stretches are found with up and down only.
    # Maintenance is added back before a day is called short, or a daily window would look like loss.
    old_days, full_day = {}, {}
    total = 0
    for monitor, days in sorted(daily.items()):
        counts = {day: sum(c) for day, c in days.items()}  # with maintenance
        old = {
            day: count
            for day, count in counts.items()
            if (upgrade_day is None or day < upgrade_day) and (monitor, day) not in settled
        }
        total += len(old)
        kind, interval = monitors.get(monitor, (None, None))
        if not old or kind == "push":
            continue  # Push records arrive on the sender's schedule, not on the interval.
        # The monitor's own full days on v2 are a better guide than the interval setting.
        after = [c for d, c in counts.items() if upgrade_day is not None and upgrade_day < d < max(counts)]
        if len(after) >= 3:
            full_day[monitor] = median(after)
        elif interval:
            full_day[monitor] = DAY / interval
        else:
            continue
        if full_day[monitor] >= MIN_CHECKS_A_DAY:
            old_days[monitor] = old

    def kept_hours(monitor, count):
        return 24 * count / full_day[monitor]

    judged, found = 0, []
    for monitor, days in old_days.items():
        checked = {day: daily[monitor][day][0] + daily[monitor][day][1] for day in days}
        for stretch in steady_stretches(checked):
            typical = median(checked[day] for day in stretch)
            with_maintenance = median(days[day] for day in stretch)
            if FULL_HOURS[0] <= kept_hours(monitor, with_maintenance) <= FULL_HOURS[1]:
                judged += len(stretch)
                continue
            if kept_hours(monitor, typical) < MIN_KEPT_HOURS or kept_hours(monitor, with_maintenance) > MAX_KEPT_HOURS:
                continue
            # The time zone problem hits every monitor. If another monitor is not short on most of
            # the same days, there is a better explanation, and the stretch stays "not judged".
            if any(
                2 * sum(MAX_KEPT_HOURS < kept_hours(other, other_days.get(day, 0)) <= FULL_HOURS[1] for day in stretch)
                >= len(stretch)
                for other, other_days in old_days.items()
                if other != monitor
            ):
                continue
            judged += len(stretch)
            found.append(
                {
                    "monitor_id": monitor,
                    "from": to_date(stretch[0]),
                    "to": to_date(stretch[-1]),
                    "days": len(stretch),
                    "records_per_day": round(typical),
                    "full_day": round(full_day[monitor]),
                    "hours_per_day": round(kept_hours(monitor, typical), 1),
                }
            )
    return found, total, total - judged


def run(db_path, backup_path):
    files = [(os.path.realpath(db_path), "the database file")]
    if backup_path:
        files.append((os.path.realpath(backup_path), "the --v1-backup file"))
    before = [fingerprint(path, label) for path, label in files]
    notes = [note for note in (missing_wal_note(path, label) for path, label in files) if note]
    connections = []
    try:
        for path, _ in files:
            connections.append(open_read_only(path))
        con = connections[0]
        check_is_v2(con)
        daily, hourly = read_stats(con, "stat_daily"), read_stats(con, "stat_hourly")
        upgrade_day = read_upgrade_day(con)
        monitors = read_monitors(con)
        checks, settled, short_days = {}, set(), []

        if backup_path:
            backup = read_backup(connections[1])
            # The same ID can mean another monitor in another install, so the created date must match.
            created, old_created = read_created_dates(con), read_created_dates(connections[1])
            same = {i for i in created if i in old_created and created[i] == old_created[i]}
            backup = {monitor: days for monitor, days in backup.items() if monitor in same}
            done, short_days = check_backup(backup, daily, upgrade_day)
            if not done:
                raise CheckError(
                    "The --v1-backup file and the database have no days in common. "
                    "Check that both are from the same Uptime Kuma."
                )
            settled |= done
            checks["backup"] = {"days_compared": len(done), "days_short": len(short_days), "short_days": short_days}

        done, short, matching = check_hourly(hourly, daily)
        settled |= done
        short_days = short_days + short
        checks["hourly"] = {"days_matching": matching, "days_short": len(short), "short_days": short}

        found, total, not_judged = check_pattern(daily, monitors, settled, upgrade_day)
        checks["pattern"] = {
            "days_looked_at": total,
            "days_suspected": sum(s["days"] for s in found),
            "days_not_judged": not_judged,
            "stretches": found,
        }
    except sqlite3.Error:
        raise CheckError(
            "SQLite could not read the file. It may be damaged, or copied while Uptime Kuma was "
            f"running. {COPY_HELP}"
        ) from None
    finally:
        for connection in connections:
            connection.close()

    if [fingerprint(path, label) for path, label in files] != before:
        raise CheckError(f"The file changed during the check, so the result was thrown away. {COPY_HELP}")
    if not settled and total == not_judged:
        raise CheckError("Nothing in this file could be judged. There are too few days, or no monitor with a regular count.")

    result = "missing" if short_days else "suspected" if found else "not_found"
    summary = SUMMARIES[result]
    if not_judged:
        summary += f"; older days could not be judged ({not_judged})"
    return {
        "result": result,
        "summary": summary + ".",
        "has_days_before_v2": None if upgrade_day is None else any(min(d) < upgrade_day for d in daily.values()),
        "notes": notes,
        "checks": checks,
    }


# --- Output ----------------------------------------------------------------


def short_day_lines(short_days):
    by_monitor = defaultdict(list)
    for day in short_days:
        by_monitor[day["monitor_id"]].append(day)
    return [
        f"   Monitor {monitor}: {len(days)} day(s) short, {days[0]['date']} to {days[-1]['date']}, "
        f"stored {sum(d['stored'] for d in days)} of at least {sum(d['expected'] for d in days)} records"
        for monitor, days in by_monitor.items()
    ]


def report_text(report):
    checks = report["checks"]
    lines = ["Uptime Kuma daily statistics check (read-only, all dates in UTC)", ""]

    lines.append("1. v1 backup against daily statistics (exact)")
    if "backup" in checks:
        backup = checks["backup"]
        lines.append(f"   {backup['days_compared']} day(s) compared, {backup['days_short']} short.")
        lines += short_day_lines(backup["short_days"])
    else:
        lines.append("   Not run. Add --v1-backup if you still have the old kuma.db.")

    hourly = checks["hourly"]
    lines += ["", "2. Hourly against daily statistics (about the last 30 days)"]
    lines.append(f"   {hourly['days_matching']} day(s) match, {hourly['days_short']} short.")
    lines += short_day_lines(hourly["short_days"])

    pattern = checks["pattern"]
    lines += ["", "3. Pattern in older days (a hint, not proof)"]
    if report["has_days_before_v2"] is False:
        lines.append("   Not needed. The statistics start when v2 was first started, so no v1 days were moved.")
    else:
        lines.append(
            f"   {pattern['days_looked_at']} day(s) looked at, {pattern['days_suspected']} suspicious, "
            f"{pattern['days_not_judged']} could not be judged."
        )
    for s in pattern["stretches"]:
        lines.append(
            f"   Monitor {s['monitor_id']}: {s['from']} to {s['to']}, about {s['records_per_day']} records a day "
            f"where a full day has {s['full_day']} (like {s['hours_per_day']:g} of 24 hours)."
        )
        lines.append(f"      This is also normal if it was checked every {round(DAY / s['records_per_day'])} seconds then.")

    for note in report["notes"]:
        lines += ["", f"Note: {note}"]

    lines += ["", f"Result: {report['summary']}"]
    if report["result"] == "missing":
        lines.append("Some daily rows hold fewer records than they should.")
        if pattern["days_looked_at"]:
            lines.append("Older days moved in the same upgrade may be affected too.")
    elif report["result"] == "suspected":
        lines.append("Many older days are short by about the same amount. A changed check interval, slow checks,")
        lines.append("long timeouts, or a computer that was off at the same hours every day can")
        lines.append("look the same.")
        if "backup" not in checks:
            lines.append("Only a v1 backup can settle this. Use --v1-backup if you have one.")
    else:
        lines.append("This does not prove that nothing is missing. See the limits in the README.")
    if report["result"] != "not_found":
        lines.append(f"This tool does not repair anything. Keep your v1 backup. Details: {ISSUE}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check an Uptime Kuma v2 kuma.db for daily statistics lost in the v1 to v2 upgrade. Read-only.",
        epilog="Exit codes: 0 = nothing found by these checks, 1 = missing or suspected, 2 = could not check.",
    )
    parser.add_argument("database", help="path to a copy of the v2 kuma.db")
    parser.add_argument("--v1-backup", metavar="FILE", help="path to the old v1 kuma.db, for an exact check")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    # Python would end with 1 after an error, but here 1 means "found". So everything that can fail
    # happens before the one print at the end.
    try:
        report = run(args.database, args.v1_backup)
        text = json.dumps(report, indent=2) if args.json else report_text(report)
        code = EXIT_CODES[report["result"]]
    except (Exception, KeyboardInterrupt) as error:
        if isinstance(error, CheckError):
            message = str(error)[0].upper() + str(error)[1:]
        else:
            message = f"The check stopped because of an unexpected problem ({type(error).__name__})."
        text = json.dumps({"result": "error", "message": message}, indent=2) if args.json else f"Could not check: {message}"
        code = EXIT_CODES["error"]

    stream = sys.stderr if code == EXIT_CODES["error"] and not args.json else sys.stdout
    try:
        print(text, file=stream, flush=True)
    except (Exception, KeyboardInterrupt):
        # The reader is gone, for example a closed pipe. Keep Python from trying again at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
        return EXIT_CODES["error"]
    return code


if __name__ == "__main__":
    sys.exit(main())
