"""Tests for kuma_stats_check.py. Run: python3 -m unittest -v

The databases are small and temporary. migrate() below repeats the logic of the
v1 to v2 migration in Uptime Kuma 2.5.13, including the time zone problem.
"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time as clock
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True
import kuma_stats_check as tool

DAY = 86400
UP, DOWN, PENDING, MAINTENANCE = 1, 0, 2, 3
SECRET = "secret-name-or-token"
UPGRADE = datetime(2026, 12, 20, 12, 0)

V1_SCHEMA = """
CREATE TABLE monitor (id INTEGER PRIMARY KEY, name TEXT, url TEXT, type TEXT,
                      interval INTEGER, push_token TEXT, created_date DATETIME);
CREATE TABLE setting (id INTEGER PRIMARY KEY, key TEXT, value TEXT);
CREATE TABLE heartbeat (id INTEGER PRIMARY KEY, important BOOLEAN, monitor_id INTEGER,
                        status SMALLINT, msg TEXT, time DATETIME, ping INTEGER);
"""
STAT = """CREATE TABLE %s (id INTEGER PRIMARY KEY, monitor_id INTEGER, timestamp INTEGER,
                           ping FLOAT, up INTEGER, down INTEGER, extras TEXT);"""
V2_SCHEMA = (V1_SCHEMA + STAT % "stat_daily" + STAT % "stat_hourly" + STAT % "stat_minutely"
             + "CREATE TABLE knex_migrations (id INTEGER PRIMARY KEY, name TEXT, batch INTEGER,"
               " migration_time DATETIME);")


def unix(naive):
    return int(naive.replace(tzinfo=timezone.utc).timestamp())


def beats(start, end, step=600, status=lambda i: DOWN if i % 10 == 0 else UP):
    out, i = [], 0
    while start < end:
        out.append((start, status(i)))
        start += timedelta(seconds=step)
        i += 1
    return out


def migrate(rows, tz, now=UPGRADE):
    """One fresh counter per UTC date, times read as local time, rows overwritten."""
    zone, daily, hourly = ZoneInfo(tz), {}, {}
    by_date = defaultdict(list)
    for time, status in rows:
        by_date[time.date()].append((time, status))
    for date in sorted(by_date):
        d_mem, h_mem = defaultdict(Counter), defaultdict(Counter)
        before = dict(daily)
        for time, status in by_date[date]:
            local = datetime.fromtimestamp(time.replace(tzinfo=zone).timestamp(), zone)
            ts = int(local.timestamp())
            day, hour = ts - ts % DAY, ts - local.minute * 60 - local.second
            d_mem[day][status] += 1
            h_mem[hour][status] += 1
            daily[day] = d_mem[day]
            if ts > unix(now) - 30 * DAY:
                hourly[hour] = h_mem[hour]
        # v2 writes the "extras" column only when there is something to write, so an
        # overwritten row can keep the maintenance count of the row it replaced.
        for day, counts in d_mem.items():
            if not counts[MAINTENANCE] and day in before:
                counts[MAINTENANCE] = before[day][MAINTENANCE]
    return daily, hourly


def add_runtime(daily, hourly, rows, now):
    """What a running v2 does: it adds to the stored rows and drops old hours."""
    for time, status in rows:
        ts = unix(time)
        daily.setdefault(ts - ts % DAY, Counter())[status] += 1
        hourly.setdefault(ts - ts % 3600, Counter())[status] += 1
    for hour in [h for h in hourly if h < unix(now) - 30 * DAY]:
        del hourly[hour]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "data #1 100%"
        self.dir.mkdir()

    def make(self, name, schema, monitors=(), state=None, upgraded=None):
        path = self.dir / name
        con = sqlite3.connect(str(path))
        con.executescript(schema)
        for mid, interval, kind in monitors:
            con.execute("INSERT INTO monitor VALUES (?,?,?,?,?,?,?)",
                        (mid, SECRET, "http://" + SECRET, kind, interval, SECRET,
                         "2026-01-01 00:00:%02d" % mid))
        if state:
            con.execute("INSERT INTO setting (key,value) VALUES (?,?)",
                        ("migrateAggregateTableState", json.dumps(state)))
        if upgraded:
            con.execute("INSERT INTO knex_migrations (name,batch,migration_time) VALUES (?,1,?)",
                        ("2023-08-16-0000-create-uptime.js", unix(upgraded) * 1000))
        con.commit()
        self.addCleanup(con.close)
        return path, con

    def v1(self, data, name="v1.db"):
        """data: {monitor_id: (interval, type, beats)}"""
        path, con = self.make(name, V1_SCHEMA, [(m, d[0], d[1]) for m, d in data.items()])
        for mid, (_, _, rows) in data.items():
            con.executemany("INSERT INTO heartbeat (monitor_id,status,time) VALUES (?,?,?)",
                            [(mid, s, t.strftime("%Y-%m-%d %H:%M:%S.000")) for t, s in rows])
        con.commit()
        con.close()
        return path

    def v2(self, data, tz, after=None, now=UPGRADE, upgraded=UPGRADE, name="kuma.db",
           state="migrated"):
        path, con = self.make(name, V2_SCHEMA, [(m, d[0], d[1]) for m, d in data.items()],
                              state, upgraded)
        for mid, (_, _, rows) in data.items():
            daily, hourly = migrate(rows, tz)
            add_runtime(daily, hourly, (after or {}).get(mid, []), now)
            for table, stats in (("stat_daily", daily), ("stat_hourly", hourly)):
                for ts, c in stats.items():
                    extras = json.dumps({"maintenance": c[3]}) if c[3] else None
                    con.execute("INSERT INTO %s (monitor_id,timestamp,ping,up,down,extras)"
                                " VALUES (?,?,1,?,?,?)" % table,
                                (mid, ts, c[UP], c[DOWN] + c[PENDING], extras))
        con.commit()
        con.close()
        return path

    def sql(self, path, *statements):
        con = sqlite3.connect(str(path))
        for statement in statements:
            con.execute(statement)
        con.commit()
        con.close()

    def one(self, days, end=UPGRADE, step=600, **kw):
        start = datetime(end.year, end.month, end.day) - timedelta(days=days)
        return {1: (step, "http", beats(start, end, step, **kw))}

    def text(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main([str(a) for a in args])
        return code, out.getvalue() + err.getvalue()

    def check(self, *args):
        code, out = self.text(*args, "--json")
        self.assertNotIn(SECRET, out)
        return code, json.loads(out)

    def assertResult(self, wanted, *args):
        code, data = self.check(*args)
        self.assertEqual(data["result"], wanted, data)
        self.assertEqual(code, {"not_found": 0, "missing": 1, "suspected": 1, "error": 2}[wanted])
        return data


class BackupCheck(Base):
    def test_utc_matches_backup(self):
        data = self.one(60)
        r = self.assertResult("not_found", self.v2(data, "UTC"), "--v1-backup", self.v1(data))
        self.assertEqual(r["checks"]["backup"]["days_compared"], 60)

    def test_affected_zones(self):
        data = self.one(60)
        backup = self.v1(data)
        for tz in ("America/New_York", "Asia/Seoul", "Europe/Rome", "Asia/Kolkata"):
            with self.subTest(tz):
                db = self.v2(data, tz, name=tz.replace("/", "-") + ".db")
                r = self.assertResult("missing", db, "--v1-backup", backup)
                self.assertGreaterEqual(r["checks"]["backup"]["days_short"], 59)

    def test_exact_counts_for_seoul(self):
        data = self.one(10, status=lambda i: UP)
        r = self.assertResult("missing", self.v2(data, "Asia/Seoul"), "--v1-backup", self.v1(data))
        day = r["checks"]["backup"]["short_days"][3]
        self.assertEqual((day["expected"], day["stored"]), (144, 54))

    def test_all_four_statuses_in_utc(self):
        data = self.one(10, status=lambda i: i % 4)
        self.assertResult("not_found", self.v2(data, "UTC"), "--v1-backup", self.v1(data))

    def test_backup_older_than_upgrade(self):
        data = self.one(60)
        rows = data[1][2]
        backup = self.v1({1: (600, "http", rows[:-700])})
        self.assertResult("not_found", self.v2(data, "UTC"), "--v1-backup", backup)

    def test_old_days_removed_by_retention(self):
        data = self.one(60)
        rows = data[1][2]
        # v1 kept running after the backup and deleted old records in the middle of a day.
        db = self.v2({1: (600, "http", rows[1000:])}, "UTC")
        self.assertResult("not_found", db, "--v1-backup", self.v1(data))

    def test_backup_of_another_install(self):
        data = self.one(10)
        other = self.v1({7: data[1]})
        self.assertResult("error", self.v2(data, "UTC"), "--v1-backup", other)

    def test_same_id_but_created_at_another_time(self):
        data = self.one(10)
        backup = self.v1(data)
        self.sql(backup, "UPDATE monitor SET created_date = '2020-01-01 00:00:00'")
        self.assertResult("error", self.v2(data, "UTC"), "--v1-backup", backup)

    def test_pending_counts_as_down(self):
        data = self.one(10, status=lambda i: PENDING)
        backup, db = self.v1(data), self.v2(data, "UTC")
        self.assertResult("not_found", db, "--v1-backup", backup)
        self.sql(db, "UPDATE stat_daily SET up = down, down = 0")
        self.sql(db, "DELETE FROM stat_hourly")
        self.assertResult("missing", db, "--v1-backup", backup)

    def test_whole_daily_row_is_gone(self):
        data = self.one(10)
        db = self.v2(data, "UTC")
        self.sql(db, "DELETE FROM stat_daily WHERE timestamp = %d" % unix(datetime(2026, 12, 14)))
        r = self.assertResult("missing", db, "--v1-backup", self.v1(data))
        self.assertEqual([(d["date"], d["stored"]) for d in r["checks"]["backup"]["short_days"]],
                         [("2026-12-14", 0)])

    def test_backup_newer_than_the_upgrade(self):
        rows = self.one(10, end=UPGRADE + timedelta(days=5))[1][2]
        moved = [b for b in rows if b[0] < UPGRADE]
        db = self.v2({1: (600, "http", moved)}, "UTC")
        self.assertResult("not_found", db, "--v1-backup", self.v1({1: (600, "http", rows)}))

    def test_dates_do_not_depend_on_the_computer_time_zone(self):
        data = self.one(10)
        db, backup, old = self.v2(data, "Asia/Seoul"), self.v1(data), os.environ.get("TZ")

        def restore():
            os.environ.pop("TZ", None) if old is None else os.environ.update(TZ=old)
            clock.tzset()

        self.addCleanup(restore)
        for tz in ("America/New_York", "Asia/Seoul"):
            os.environ["TZ"] = tz
            clock.tzset()
            r = self.assertResult("missing", db, "--v1-backup", backup)
            self.assertEqual([d["date"] for d in r["checks"]["backup"]["short_days"]],
                             ["2026-12-%d" % d for d in range(10, 20)])

    def test_v2_file_as_backup(self):
        db = self.v2(self.one(10), "UTC")
        r = self.assertResult("error", db, "--v1-backup", db)
        self.assertIn("v1", r["message"])

    def test_empty_backup(self):
        data = self.one(10)
        empty = self.v1({1: (600, "http", [])})
        self.assertResult("error", self.v2(data, "UTC"), "--v1-backup", empty)


class HourlyCheck(Base):
    def test_utc(self):
        r = self.assertResult("not_found", self.v2(self.one(60), "UTC"))
        # The 30-day limit cuts 2026-11-20 in half, so that day is left to the pattern check.
        self.assertEqual(r["checks"]["hourly"]["days_matching"], 30)
        self.assertEqual(r["checks"]["pattern"]["days_looked_at"], 31)

    def test_affected_zones(self):
        for tz in ("America/New_York", "Asia/Seoul", "Europe/Rome", "Asia/Kolkata",
                   "Asia/Kathmandu"):
            with self.subTest(tz):
                db = self.v2(self.one(60), tz, name=tz.replace("/", "-") + ".db")
                r = self.assertResult("missing", db)
                self.assertGreaterEqual(r["checks"]["hourly"]["days_short"], 28)

    def test_half_hour_zone_without_loss(self):
        # Each day is moved alone, so nothing can be overwritten, but the hourly rows
        # still start at :30 and cross midnight.
        rows = [b for b in self.one(20)[1][2] if b[0].day % 2]
        now = UPGRADE + timedelta(days=3)
        db = self.v2({1: (600, "http", rows)}, "Asia/Kolkata", {1: beats(UPGRADE, now)}, now)
        self.assertResult("not_found", db)

    def test_after_running_v2_in_utc(self):
        for days in (1, 10, 29, 31, 45):
            with self.subTest(days):
                now = UPGRADE + timedelta(days=days, hours=5, minutes=20)
                db = self.v2(self.one(60), "UTC", {1: beats(UPGRADE, now)}, now,
                             name="%d.db" % days)
                self.assertResult("not_found", db)

    def test_after_running_v2_for_ten_days_in_new_york(self):
        now = UPGRADE + timedelta(days=10)
        db = self.v2(self.one(60), "America/New_York", {1: beats(UPGRADE, now)}, now)
        r = self.assertResult("missing", db)
        self.assertTrue(all(d["date"] <= "2026-12-20" for d in r["checks"]["hourly"]["short_days"]))

    def test_daily_retention_shorter_than_hourly(self):
        db = self.v2(self.one(60), "UTC")
        con = sqlite3.connect(str(db))
        con.execute("DELETE FROM stat_daily WHERE timestamp < ?", (unix(UPGRADE) - 7 * DAY,))
        con.commit()
        con.close()
        self.assertResult("not_found", db)

    def test_new_v2_install(self):
        now = UPGRADE + timedelta(days=50)
        data = {1: (600, "http", [])}
        db = self.v2(data, "Asia/Seoul", {1: beats(UPGRADE, now)}, now)
        r = self.assertResult("not_found", db)
        self.assertFalse(r["has_days_before_v2"])


class PatternCheck(Base):
    """The upgrade is more than 30 days ago, so no hourly rows are left for moved days."""

    def late(self, data, tz, days=40, **kw):
        now = UPGRADE + timedelta(days=days)
        after = {m: beats(UPGRADE, now, d[0]) for m, d in data.items()}
        return self.v2(data, tz, after, now, **kw)

    def test_utc(self):
        self.assertResult("not_found", self.late(self.one(90), "UTC"))

    def test_affected_zones(self):
        for tz in ("America/New_York", "Asia/Seoul", "Europe/Rome", "Asia/Kolkata"):
            with self.subTest(tz):
                db = self.late(self.one(90), tz, name=tz.replace("/", "-") + ".db")
                r = self.assertResult("suspected", db)
                self.assertGreater(r["checks"]["pattern"]["days_suspected"], 60)

    def test_daylight_saving_only(self):
        # London matches UTC in winter, so only the summer days are damaged.
        summer = self.one(150)
        for db in (self.v2(summer, "Europe/London"),
                   self.late(summer, "Europe/London", name="late.db")):
            r = self.assertResult("suspected", db)
            self.assertTrue(all(s["to"] <= "2026-10-25" for s in r["checks"]["pattern"]["stretches"]))

    def test_new_york_across_daylight_saving(self):
        r = self.assertResult("suspected", self.late(self.one(150), "America/New_York"))
        self.assertEqual({s["hours_per_day"] for s in r["checks"]["pattern"]["stretches"]},
                         {19.0, 20.0})

    def test_maintenance_count_left_in_overwritten_rows(self):
        data = self.one(90, step=300, status=lambda i: MAINTENANCE if i % 60 in (6, 7) else UP)
        r = self.assertResult("suspected", self.late(data, "Europe/Rome"))
        self.assertGreater(r["checks"]["pattern"]["days_suspected"], 80)

    def test_daily_maintenance_window(self):
        data = self.one(90, status=lambda i: MAINTENANCE if i % 144 < 18 else UP)
        self.assertResult("not_found", self.late(data, "UTC"))

    def test_paused_monitor(self):
        rows = [b for b in self.one(90)[1][2] if not datetime(2026, 10, 10, 7) < b[0] < datetime(2026, 10, 30, 9)]
        self.assertResult("not_found", self.late({1: (600, "http", rows)}, "UTC"))

    def test_computer_off_at_irregular_hours(self):
        rows = [b for b in self.one(90)[1][2] if b[0].hour < 14 + b[0].day * 7 % 9]
        self.assertResult("not_found", self.late({1: (600, "http", rows)}, "UTC"))

    def test_changed_interval_on_one_of_two_monitors(self):
        start = UPGRADE - timedelta(days=90)
        data = {1: (600, "http", beats(start, UPGRADE, 1800)),
                2: (600, "http", beats(start, UPGRADE, 600))}
        self.assertResult("not_found", self.late(data, "UTC"))

    def test_changed_interval_on_the_only_monitor_is_never_called_missing(self):
        data = {1: (600, "http", beats(UPGRADE - timedelta(days=90), UPGRADE, 1800))}
        self.assertResult("suspected", self.late(data, "UTC"))

    def test_push_monitor_is_left_out(self):
        data = {1: (600, "push", beats(UPGRADE - timedelta(days=90), UPGRADE, 1800))}
        self.assertResult("not_found", self.late(data, "UTC"))
        # With no days on v2 either, there is nothing the tool can say.
        self.assertResult("error", self.v2(data, "UTC", now=UPGRADE + timedelta(days=40), name="b.db"))

    def test_short_history_is_not_judged(self):
        r = self.assertResult("not_found", self.late(self.one(5), "Asia/Seoul"))
        self.assertGreater(r["checks"]["pattern"]["days_not_judged"], 0)

    def test_rarely_checked_monitor_does_not_hide_the_others(self):
        for tz in ("Asia/Seoul", "Europe/Rome", "America/New_York"):
            for step in (86400, 43200, 21600):
                with self.subTest(tz=tz, step=step):
                    data = self.one(60)
                    start = data[1][2][0][0] + timedelta(hours=5)
                    data[2] = (step, "http", beats(start, UPGRADE, step, lambda i: UP))
                    r = self.assertResult(
                        "suspected", self.late(data, tz, name="%s%d.db" % (tz[:3], step)))
                    self.assertEqual({s["monitor_id"] for s in r["checks"]["pattern"]["stretches"]}, {1})

    def test_monitor_with_a_shorter_old_interval_does_not_hide_the_others(self):
        data = self.one(60)
        data[2] = (600, "http", beats(data[1][2][0][0], UPGRADE, 240))
        r = self.assertResult("suspected", self.late(data, "America/New_York"))
        self.assertEqual({s["monitor_id"] for s in r["checks"]["pattern"]["stretches"]}, {1})

    def test_withdrawn_suspicion_counts_as_not_judged(self):
        start = datetime(2026, 9, 21)
        data = {1: (600, "http", beats(start, UPGRADE, 1800)),
                2: (600, "http", beats(start, UPGRADE, 600))}
        r = self.assertResult("not_found", self.late(data, "UTC"))
        self.assertEqual(r["checks"]["pattern"]["days_not_judged"], 90)
        self.assertIn("older days could not be judged (90)", r["summary"])

    def test_slow_checks_on_v1(self):
        # v1 waited a full interval after each check ended, so slow monitors have fewer records.
        rows = beats(UPGRADE - timedelta(days=90), UPGRADE, 624)
        r = self.assertResult("not_found", self.late({1: (600, "http", rows)}, "UTC"))
        self.assertGreater(r["checks"]["pattern"]["days_not_judged"], 80)
        rows = [(t, MAINTENANCE if t.hour < 3 else s) for t, s in rows]
        self.assertResult("not_found", self.late({1: (600, "http", rows)}, "UTC", name="b.db"))

    def test_offsets_next_to_the_limit(self):
        # UTC-1 keeps 23 of 24 hours, which looks like slow checks. UTC-2 keeps 22.
        self.assertResult("not_found", self.late(self.one(90), "Etc/GMT+1"))
        self.assertResult("suspected", self.late(self.one(90), "Etc/GMT+2", name="b.db"))

    def low_days(self, wanted):
        """A normal monitor that ran for only 8 hours on the given days before the upgrade."""
        rows = [b for b in self.one(60)[1][2]
                if b[0].hour < 8 or (UPGRADE.date() - b[0].date()).days not in wanted]
        return {1: (600, "http", rows)}

    def test_seven_days_in_a_row_are_needed(self):
        self.assertResult("not_found", self.late(self.low_days(range(20, 26)), "UTC"))
        self.assertResult("suspected", self.late(self.low_days(range(20, 27)), "UTC", name="b.db"))

    def test_low_days_with_gaps_between_them(self):
        rows = [b for b in self.one(60)[1][2] if b[0].hour < 8 and b[0].toordinal() % 2]
        self.assertResult("not_found", self.late({1: (600, "http", rows)}, "UTC"))

    def test_own_days_on_v2_are_the_guide(self):
        # The setting says 600 seconds, but this monitor always needed 1200.
        data = {1: (600, "http", beats(UPGRADE - timedelta(days=90), UPGRADE, 1200))}
        now = UPGRADE + timedelta(days=40)
        self.assertResult(
            "not_found", self.v2(data, "UTC", {1: beats(UPGRADE, now, 1200)}, now))

    def test_low_days_after_the_upgrade_are_ignored(self):
        middle, now = UPGRADE + timedelta(days=20), UPGRADE + timedelta(days=70)
        after = beats(UPGRADE, middle, 1800) + beats(middle, now, 600)
        self.assertResult("not_found", self.v2(self.one(60), "UTC", {1: after}, now))

    def test_unknown_upgrade_date(self):
        self.assertResult("suspected", self.late(self.one(90), "Asia/Seoul", upgraded=None))


class Files(Base):
    def snapshot(self):
        return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in self.dir.iterdir()}

    def wal_mode(self, path):
        con = sqlite3.connect(str(path))
        con.execute("PRAGMA journal_mode=WAL")
        con.close()

    def test_nothing_changes_on_disk(self):
        data = self.one(60)
        db, backup = self.v2(data, "Asia/Seoul"), self.v1(data)
        for path in (db, backup):
            self.wal_mode(path)
        before = self.snapshot()
        self.assertEqual(set(before), {"kuma.db", "v1.db"})
        self.assertResult("missing", db, "--v1-backup", backup)
        self.assertEqual(self.snapshot(), before)

    def test_live_wal_stops_the_check(self):
        db = self.v2(self.one(10), "UTC")
        con = sqlite3.connect(str(db))
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("UPDATE stat_daily SET up = 0")
        con.commit()
        before = self.snapshot()
        self.assertIn("kuma.db-wal", before)
        r = self.assertResult("error", db)
        self.assertIn("copy", r["message"].lower())
        self.assertEqual(self.snapshot(), before)

    def test_empty_wal_left_by_a_clean_stop_is_fine(self):
        db = self.v2(self.one(10), "UTC")
        self.wal_mode(db)
        (self.dir / "kuma.db-wal").touch()
        (self.dir / "kuma.db-shm").write_bytes(b"\0" * 32768)
        before = self.snapshot()
        self.assertResult("not_found", db)
        self.assertEqual(self.snapshot(), before)

    def test_note_when_only_the_main_file_was_copied(self):
        db = self.v2(self.one(10), "UTC")
        self.assertEqual(self.assertResult("not_found", db)["notes"], [])
        self.wal_mode(db)
        self.assertIn("-wal", self.assertResult("not_found", db)["notes"][0])
        self.assertIn("Note: ", self.text(db)[1])
        (self.dir / "kuma.db-wal").touch()
        self.assertEqual(self.assertResult("not_found", db)["notes"], [])

    def test_note_for_the_backup_too(self):
        data = self.one(10)
        db, backup = self.v2(data, "UTC"), self.v1(data)
        self.wal_mode(backup)
        notes = self.assertResult("not_found", db, "--v1-backup", backup)["notes"]
        self.assertEqual(len(notes), 1)
        self.assertIn("--v1-backup", notes[0])

    def test_unfinished_move_names_the_missing_wal_file_first(self):
        db = self.v2(self.one(10), "UTC", state="migrating")
        message = self.assertResult("error", db)["message"]
        self.assertLess(message.index("kuma.db-wal"), message.index("still be moving"))
        self.assertNotIn("backup", message.lower())

    def test_merged_copy_from_the_readme_can_be_checked(self):
        db = self.v2(self.one(10), "UTC")
        con = sqlite3.connect(str(db))
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("UPDATE stat_daily SET up = 0")
        con.commit()
        folder = self.dir / "check"
        folder.mkdir()
        for name in ("kuma.db", "kuma.db-wal"):
            (folder / name).write_bytes((self.dir / name).read_bytes())
        merge = sqlite3.connect(str(folder / "kuma.db"))
        merge.execute("PRAGMA journal_mode=DELETE")
        merge.close()
        self.assertFalse((folder / "kuma.db-wal").exists())
        self.assertEqual(self.assertResult("missing", folder / "kuma.db")["notes"], [])

    def test_unfinished_rollback_journal_stops_the_check(self):
        db = self.v2(self.one(10), "UTC")
        (self.dir / "kuma.db-journal").write_bytes(b"x")
        self.assertResult("error", db)

    def test_change_during_the_check_stops_it(self):
        db = self.v2(self.one(10), "UTC")
        real = tool.check_pattern

        def touch(*args):
            os.utime(str(db), (1, 1))
            return real(*args)

        tool.check_pattern = touch
        self.addCleanup(setattr, tool, "check_pattern", real)
        self.assertResult("error", db)

    def test_bad_files(self):
        (self.dir / "text.db").write_text("hello " * 50)
        (self.dir / "zero.db").touch()
        (self.dir / "broken.db").write_bytes(b"SQLite format 3\0" + b"\xff" * 5000)
        self.make("other.db", "CREATE TABLE a (b);")
        self.make("nostat.db", V2_SCHEMA)
        self.make("migrating.db", V2_SCHEMA, state="migrating")
        self.v1(self.one(3))
        for name, word in (("nofile.db", "find"), ("", "folder"), ("text.db", "SQLite"),
                           ("zero.db", "empty"), ("broken.db", "read"), ("other.db", "Uptime Kuma"),
                           ("nostat.db", "no daily statistics"), ("migrating.db", "not finished"),
                           ("v1.db", "v1")):
            with self.subTest(name):
                r = self.assertResult("error", self.dir / name)
                self.assertIn(word, r["message"])
                code, text = self.text(self.dir / name)
                self.assertEqual(code, 2)
                self.assertNotIn("Traceback", text)

    def test_unexpected_error_is_not_reported_as_found(self):
        db = self.v2(self.one(3), "UTC")
        real = tool.check_hourly
        tool.check_hourly = lambda *a: 1 / 0
        self.addCleanup(setattr, tool, "check_hourly", real)
        self.assertResult("error", db)


class HostileFiles(Base):
    def test_wrong_types_are_not_printed(self):
        data = self.one(60)
        bad = ["UPDATE stat_daily SET monitor_id = '%s'", "UPDATE stat_daily SET timestamp = '%s'",
               "UPDATE stat_daily SET up = '%s'", "UPDATE stat_daily SET down = 1.5",
               "UPDATE stat_daily SET up = -1", "UPDATE stat_hourly SET monitor_id = '%s'",
               "UPDATE stat_hourly SET down = NULL", "UPDATE stat_daily SET extras = '%s'",
               "UPDATE stat_daily SET extras = '[1]'", "UPDATE stat_daily SET timestamp = 1e15",
               "UPDATE stat_daily SET extras = '{\"maintenance\": \"%s\"}'",
               "UPDATE stat_daily SET extras = '{\"maintenance\": Infinity}'",
               "UPDATE monitor SET interval = '%s'"]
        for i, statement in enumerate(bad):
            with self.subTest(statement):
                db = self.v2(data, "Asia/Seoul", name="%d.db" % i)
                self.sql(db, statement.replace("%s", SECRET))
                self.assertResult("error", db)
                self.assertNotIn(SECRET, self.text(db)[1])

    def test_wrong_types_in_the_backup(self):
        data = self.one(10)
        db = self.v2(data, "UTC")
        for i, statement in enumerate(("UPDATE heartbeat SET monitor_id = '%s'" % SECRET,
                                       "UPDATE heartbeat SET status = '%s'" % SECRET,
                                       "UPDATE heartbeat SET status = 9")):
            with self.subTest(statement):
                backup = self.v1(data, name="b%d.db" % i)
                self.sql(backup, statement)
                r = self.assertResult("error", db, "--v1-backup", backup)
                self.assertRegex(r["message"], "not a normal number|unknown status")
                self.assertNotIn(SECRET, self.text(db, "--v1-backup", backup)[1])

    def test_views_and_virtual_tables_are_refused(self):
        for name in ("setting", "monitor", "heartbeat", "stat_daily", "stat_hourly", "knex_migrations"):
            with self.subTest(name):
                db = self.v2(self.one(10), "UTC", name=name + ".db")
                self.sql(db, "ALTER TABLE %s RENAME TO x" % name,
                         "CREATE VIEW %s AS SELECT * FROM x" % name)
                self.assertResult("error", db)
        db = self.v2(self.one(10), "UTC", name="virtual.db")
        self.sql(db, "DROP TABLE setting", "CREATE VIRTUAL TABLE setting USING fts5(key, value)")
        self.assertResult("error", db)

    def test_schema_is_not_trusted(self):
        con = tool.open_read_only(str(self.v2(self.one(1), "UTC")))
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA trusted_schema").fetchone(), (0,))


class Output(Base):
    def test_failure_while_writing_the_report(self):
        db = self.v2(self.one(10), "UTC")
        real = tool.report_text
        self.addCleanup(setattr, tool, "report_text", real)
        for error in (ValueError, KeyboardInterrupt, RecursionError):
            def fail(*args):
                raise error()
            tool.report_text = fail
            code, text = self.text(db)
            self.assertEqual(code, 2)
            self.assertNotIn("Result", text)

    def test_closed_pipe(self):
        db = self.v2(self.one(10), "UTC")
        read, write = os.pipe()
        os.close(read)
        done = subprocess.run([sys.executable, "-B", tool.__file__, str(db)],
                              stdout=write, stderr=subprocess.PIPE)
        os.close(write)
        self.assertEqual((done.returncode, done.stderr), (2, b""))

    def test_days_that_could_not_be_judged_are_in_the_result_line(self):
        db = self.v2(self.one(33), "UTC")
        r = self.assertResult("not_found", db)
        self.assertIn("older days could not be judged (4)", r["summary"])
        self.assertIn("Result: " + r["summary"], self.text(db)[1])

    def test_text_is_careful_and_private(self):
        data = self.one(60)
        backup = self.v1(data)
        for tz, wanted in (("UTC", "No missing records found by these checks"),
                           ("Asia/Seoul", "Missing records found")):
            code, text = self.text(self.v2(data, tz, name=tz[:3] + ".db"), "--v1-backup", backup)
            self.assertIn(wanted, text)
            self.assertNotIn(SECRET, text)
            self.assertNotRegex(text.lower(), r"\bsafe\b|all good|healthy")


if __name__ == "__main__":
    unittest.main()
