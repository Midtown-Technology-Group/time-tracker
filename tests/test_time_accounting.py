"""Exercise the CLI against a fresh JSONL store on every command."""
import csv
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from time_tracker import cli
from time_tracker.models import EntryStatus, TimeEntry
from time_tracker.storage import TimeStore


class TimeAccountingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.runner = CliRunner()
        self.now = datetime(2026, 1, 1, 9)
        directory = patch("time_tracker.storage.user_data_dir", return_value=str(self.directory))
        directory.start()
        self.addCleanup(directory.stop)
        for module in ("models", "tracker", "storage"):
            clock = patch(f"time_tracker.{module}.datetime", wraps=datetime)
            clock.start().now.side_effect = lambda tz=None: self.now.astimezone(tz) if tz else self.now
            self.addCleanup(clock.stop)

    def invoke(self, *args):
        result = self.runner.invoke(cli.app, args)
        self.assertEqual(result.exit_code, 0, result.exception or result.output)
        return result.output

    def export_day(self, day):
        output = self.directory / "synthetic.csv"
        self.invoke("export", str(output), "-s", day, "-e", day)
        with output.open(newline="", encoding="utf-8") as stream:
            return list(csv.DictReader(stream))

    def check_timer(self, steps):
        start = self.now
        day = start.date().isoformat()
        rate = 120
        self.invoke("start", "Synthetic", "-b", "--rate", str(rate))
        # Independent model: sum only intervals spent running, including fractions.
        running = True
        worked = timedelta()
        for interval, action in steps:
            self.now += interval
            if running:
                worked += interval
            seconds = int(worked.total_seconds())
            duration = str(timedelta(seconds=seconds)).zfill(8)
            expected_value = seconds * rate / 3600
            status = self.invoke("status")
            self.assertIn("RUNNING" if running else "PAUSED", status)
            self.assertIn(duration, status)

            result = self.invoke(action)
            if action in ("pause", "stop"):
                self.assertIn(duration, result)
            if action == "stop":
                self.assertIn(f"${expected_value:.2f}", result)
            running = action == "resume"

            store = TimeStore(self.directory)
            entry, = store.load_all_entries()
            self.assertEqual(entry.start_time, start)
            self.assertEqual(entry.duration_seconds, seconds)
            self.assertAlmostEqual(entry.value, expected_value)
            summary = store.get_daily_summary(day)
            self.assertEqual(summary.total_seconds, seconds)
            self.assertEqual(summary.billable_seconds, seconds)
            self.assertEqual(summary.by_task, {"Synthetic": seconds})
            row, = self.export_day(day)
            self.assertEqual((row["Date"], row["Duration"], row["Billable"]), (day, duration, "Yes"))

        self.assertEqual(entry.status, EntryStatus.COMPLETED)
        self.assertEqual(entry.end_time, self.now)
        self.assertIsNone(store.get_active_entry())

    def test_resume_bills_both_work_intervals(self):
        self.check_timer([(timedelta(minutes=30), "pause"), (timedelta(minutes=10), "resume"),
                          (timedelta(minutes=15), "stop")])

    def test_stop_while_paused(self):
        self.check_timer([(timedelta(minutes=30), "pause"), (timedelta(hours=1), "stop")])

    def test_repeated_pauses_across_midnight(self):
        self.now = datetime(2025, 12, 31, 23, 55)
        self.check_timer([(timedelta(minutes=4), "pause"), (timedelta(minutes=3), "resume"),
                          (timedelta(minutes=6), "pause"), (timedelta(minutes=8), "resume"),
                          (timedelta(minutes=7), "stop")])

    def test_fractional_pauses_do_not_accumulate_billable_seconds(self):
        self.check_timer([(timedelta(milliseconds=600), "pause"), (timedelta(milliseconds=850), "resume"),
                          (timedelta(milliseconds=400), "pause"), (timedelta(milliseconds=850), "stop")])

    def test_completed_duration_survives_an_older_client_rewrite(self):
        self.check_timer([(timedelta(milliseconds=1600), "pause"), (timedelta(milliseconds=600), "stop")])
        row = json.loads(TimeStore(self.directory).entries_file.read_text(encoding="utf-8"))
        # Older clients retain only the whole-second deduction on rewrite.
        self.assertNotIn("paused_at", row)
        self.assertNotIn("paused_microseconds", row)
        self.assertEqual(row["paused_duration"], 1)

    def test_stop_when_local_clock_falls_back_during_pause(self):
        # The break lasts 10m 0.5s, but the local clock rolls back an hour
        # between the pause at 01:50 and the stop at 01:00:00.500.
        self.now = datetime(2026, 11, 1, 1, 20)
        self.check_timer([(timedelta(minutes=30), "pause"),
                          (timedelta(minutes=-50, milliseconds=500), "stop")])

    def test_aware_pause_spans_repeated_hour(self):
        zone = ZoneInfo("America/New_York")
        store = TimeStore(self.directory)
        store.save_entry(TimeEntry(task="Synthetic", start_time=datetime(2026, 11, 1, 1, tzinfo=zone)))
        self.now = datetime(2026, 11, 1, 1, 30, tzinfo=zone)
        self.invoke("pause")
        self.now = self.now.replace(fold=1)
        self.invoke("resume")
        self.now = self.now.replace(minute=45)
        self.assertIn("00:45:00", self.invoke("stop"))
        entry, = store.load_all_entries()
        self.assertEqual(entry.paused_duration, 3600)

    def test_legacy_completed_entry_keeps_its_duration_and_json(self):
        # Shape written by the original CLI, without any new pause fields.
        old = {"id": "old", "task": "Synthetic", "category": None, "tags": [],
               "start_time": "2025-12-31T08:00:00", "end_time": "2025-12-31T09:00:00",
               "paused_duration": 600, "status": "completed", "notes": None,
               "hourly_rate": 12.0, "billable": True}
        store = TimeStore(self.directory)
        store.entries_file.write_text(json.dumps(old) + "\n", encoding="utf-8")
        self.invoke("start", "New")
        self.invoke("pause")
        self.invoke("cancel", "--force")
        self.assertEqual(json.loads(store.entries_file.read_text(encoding="utf-8")), old)
        entry, = store.load_all_entries()
        self.assertEqual(entry.duration_seconds, 3000)
        self.assertEqual(entry.value, 10)

    def test_legacy_paused_entry_keeps_saved_work_on_resume(self):
        store = TimeStore(self.directory)
        store.save_entry(TimeEntry(task="Synthetic", start_time=self.now - timedelta(hours=1),
                                   status=EntryStatus.PAUSED, paused_duration=1800))
        self.assertIn("00:30:00", self.invoke("status"))
        self.invoke("resume")
        self.now += timedelta(minutes=15)
        self.assertIn("00:45:00", self.invoke("stop"))

    def test_legacy_pause_with_lost_start_does_not_overwrite_history(self):
        store = TimeStore(self.directory)
        store.save_entry(TimeEntry(task="Synthetic", start_time=self.now - timedelta(minutes=5),
                                   status=EntryStatus.PAUSED, paused_duration=1800))
        before = store.entries_file.read_bytes()
        for action in ("resume", "stop"):
            result = self.runner.invoke(cli.app, [action])
            self.assertEqual(result.exit_code, 1)
            self.assertIn("Cannot reconcile", result.output)
            self.assertEqual(store.entries_file.read_bytes(), before)

    def test_explicit_date_controls_summary_and_single_day_export(self):
        day = "2026-01-01"
        added = self.invoke("add", "Synthetic", "2h30m", "-d", day, "-b")
        self.assertIn(day, added)
        store = TimeStore(self.directory)
        self.assertEqual(store.get_daily_summary("2025-12-31").total_seconds, 0)
        self.assertEqual(store.get_daily_summary(day).billable_seconds, 9000)
        row, = self.export_day(day)
        self.assertEqual((row["Date"], row["Duration"]), (day, "02:30:00"))

    def test_undated_add_still_ends_now(self):
        self.invoke("add", "Synthetic", "45m")
        entry, = TimeStore(self.directory).load_all_entries()
        self.assertEqual(entry.start_time, self.now - timedelta(minutes=45))
        self.assertEqual(entry.end_time, self.now)
