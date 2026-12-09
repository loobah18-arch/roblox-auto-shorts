#!/usr/bin/env python3
"""
Tests for the fixed daily upload slot (8:00 PM America/New_York ± 20 min),
including DST transitions, the 20h minimum gap in slot mode, and the
fresh-run dispatch cap.
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import anime_youtube_uploader as up  # noqa: E402

NY = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def utc(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


class TestComputeUploadSlot(unittest.TestCase):
    def test_winter_slot_is_0100_utc_and_0630_ist(self):
        # Cron fires 23:00 UTC on Dec 3 -> 18:00 EST; slot is 20:00 EST = 01:00 UTC Dec 4.
        slot = up.compute_upload_slot(utc(2026, 12, 3, 23))
        self.assertEqual(slot, utc(2026, 12, 4, 1))
        self.assertEqual(slot.astimezone(NY).hour, 20)
        ist = slot.astimezone(IST)
        self.assertEqual((ist.hour, ist.minute), (6, 30))

    def test_summer_slot_is_0000_utc(self):
        slot = up.compute_upload_slot(utc(2026, 7, 15, 23))
        self.assertEqual(slot, utc(2026, 7, 16, 0))
        self.assertEqual(slot.astimezone(NY).hour, 20)

    def test_spring_forward_day(self):
        # DST starts Sun 2026-03-08 02:00 local. Day before: EST slot 01:00 UTC; that day: EDT slot 00:00 UTC.
        before = up.compute_upload_slot(utc(2026, 3, 7, 23))
        on_day = up.compute_upload_slot(utc(2026, 3, 8, 23))
        self.assertEqual(before, utc(2026, 3, 8, 1))
        self.assertEqual(on_day, utc(2026, 3, 9, 0))
        for s in (before, on_day):
            local = s.astimezone(NY)
            self.assertEqual((local.hour, local.minute), (20, 0))
        self.assertEqual(on_day - before, timedelta(hours=23))

    def test_fall_back_day(self):
        # DST ends Sun 2026-11-01 02:00 local. Gap between consecutive slots is 25h.
        before = up.compute_upload_slot(utc(2026, 10, 31, 23))
        on_day = up.compute_upload_slot(utc(2026, 11, 1, 23))
        self.assertEqual(before, utc(2026, 11, 1, 0))
        self.assertEqual(on_day, utc(2026, 11, 2, 1))
        self.assertEqual(on_day - before, timedelta(hours=25))

    def test_inside_window_returns_todays_slot(self):
        slot = up.compute_upload_slot(utc(2026, 12, 4, 1, 15))  # 20:15 EST
        self.assertEqual(slot, utc(2026, 12, 4, 1))

    def test_after_window_returns_next_day(self):
        slot = up.compute_upload_slot(utc(2026, 12, 4, 1, 21))  # 20:21 EST, window closed
        self.assertEqual(slot, utc(2026, 12, 5, 1))


class TestWaitForUploadSlot(unittest.TestCase):
    def test_waits_until_slot_winter(self):
        sleeps = []
        ok, slot, waited = up.wait_for_upload_slot(
            now=utc(2026, 12, 3, 23, 30), max_wait_minutes=150, tolerance_minutes=20, sleep_fn=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(slot, utc(2026, 12, 4, 1))
        self.assertAlmostEqual(sum(sleeps), 90 * 60)
        self.assertEqual(waited, 90 * 60)

    def test_waits_until_slot_summer(self):
        sleeps = []
        ok, slot, _ = up.wait_for_upload_slot(
            now=utc(2026, 7, 15, 23, 25), max_wait_minutes=150, tolerance_minutes=20, sleep_fn=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(slot, utc(2026, 7, 16, 0))
        self.assertAlmostEqual(sum(sleeps), 35 * 60)

    def test_cron_start_wait_fits_max_wait_across_dst(self):
        # The 23:00 UTC cron start must reach the slot within max wait every day of the year.
        day = datetime(2026, 1, 1, 23, tzinfo=UTC)
        while day.year == 2026:
            ok, slot, waited = up.wait_for_upload_slot(
                now=day, max_wait_minutes=150, tolerance_minutes=20, sleep_fn=lambda s: None)
            self.assertTrue(ok, day)
            local = slot.astimezone(NY)
            self.assertEqual((local.hour, local.minute), (20, 0), day)
            self.assertIn(waited, (3600.0, 7200.0), day)
            day += timedelta(days=1)

    def test_inside_window_no_sleep(self):
        sleeps = []
        ok, _, _ = up.wait_for_upload_slot(
            now=utc(2026, 12, 4, 1, 10), max_wait_minutes=150, tolerance_minutes=20, sleep_fn=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(sleeps, [])

    def test_missed_window_still_catches_up(self):
        # GitHub delivers these crons hours late; a late run must not lose the day.
        sleeps = []
        ok, slot, rem = up.wait_for_upload_slot(
            now=utc(2026, 12, 4, 1, 45), max_wait_minutes=150, tolerance_minutes=20, sleep_fn=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(slot, utc(2026, 12, 4, 1))
        self.assertEqual(sleeps, [])
        self.assertEqual(rem, 0.0)

    def test_on_time_window_still_defers_after_tolerance(self):
        # Explicit small late grace reproduces the original ±20-min on-time window.
        sleeps = []
        ok, slot, rem = up.wait_for_upload_slot(
            now=utc(2026, 12, 4, 1, 45), max_wait_minutes=150, tolerance_minutes=20,
            late_grace_minutes=20, sleep_fn=sleeps.append)
        self.assertFalse(ok)
        self.assertEqual(slot, utc(2026, 12, 5, 1))
        self.assertEqual(sleeps, [])

    def test_late_run_beyond_grace_defers(self):
        # 09:00 ET the next day is past the 12h catch-up window.
        ok, slot, _ = up.wait_for_upload_slot(
            now=utc(2026, 12, 4, 14), max_wait_minutes=150, tolerance_minutes=20, sleep_fn=lambda s: None)
        self.assertFalse(ok)
        self.assertEqual(slot, utc(2026, 12, 5, 1))

    def test_too_early_defers(self):
        # 13:00 ET: past the previous slot's catch-up grace and hours before today's slot.
        ok, _, rem = up.wait_for_upload_slot(
            now=utc(2026, 12, 3, 18), max_wait_minutes=150, tolerance_minutes=20, sleep_fn=lambda s: None)
        self.assertFalse(ok)
        self.assertGreater(rem, 150 * 60)


class TestSlotCadence(unittest.TestCase):
    def test_relaxes_only_over_23h(self):
        self.assertEqual(up.slot_cadence_hours(24.0), 20.0)
        self.assertEqual(up.slot_cadence_hours(23.5), 20.0)
        self.assertEqual(up.slot_cadence_hours(12.0), 12.0)

    def _hist(self, last):
        return {"uploaded_parts": [{"part": 1, "uploaded_at": last.strftime("%Y-%m-%dT%H:%M:%SZ")}]}

    def test_spring_forward_23h_gap_allowed_in_slot_mode(self):
        prev_slot = utc(2026, 3, 8, 1, 5)    # uploaded 20:05 EST Mar 7
        next_slot = utc(2026, 3, 9, 0)       # 20:00 EDT Mar 8 (23h later in UTC)
        ok_strict, _, _ = up.ensure_upload_cadence(self._hist(prev_slot), 24.0, max_wait_seconds=0, now=next_slot, is_full=False)
        ok_slot, _, _ = up.ensure_upload_cadence(self._hist(prev_slot), up.slot_cadence_hours(24.0), max_wait_seconds=0, now=next_slot, is_full=False)
        self.assertFalse(ok_strict)
        self.assertTrue(ok_slot)

    def test_two_uploads_within_20h_still_blocked(self):
        last = utc(2026, 12, 3, 10)          # an off-slot upload
        slot = utc(2026, 12, 4, 1)           # 15h later
        ok, _, rem = up.ensure_upload_cadence(self._hist(last), up.slot_cadence_hours(24.0), max_wait_seconds=0, now=slot, is_full=False)
        self.assertFalse(ok)
        self.assertAlmostEqual(rem, 5 * 3600)


class TestPackageSlotGate(unittest.TestCase):
    def _summary(self, td):
        return {
            "status": "success", "episode_key": "ep-x", "mode": "cinema", "action": "short",
            "video_to_upload": {"video_path": str(Path(td) / "v.mp4"), "title": "T #shorts", "description": "d", "hashtags": []},
        }

    def test_package_defers_outside_slot_without_uploading(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pipeline_summary.json").write_text(json.dumps(self._summary(td)))
            with patch.dict("os.environ", {"ALLOW_CADENCE_OVERRIDE": "false"}), \
                 patch("anime_youtube_uploader.load_history", return_value={}), \
                 patch("anime_youtube_uploader.get_youtube_service") as yt, \
                 patch("anime_youtube_uploader.upload_video_file") as upl:
                res = up.upload_episode_package(td, live=True, use_upload_slot=True, now=utc(2026, 12, 3, 18))
            self.assertEqual(res["status"], "deferred_upload_slot")
            upl.assert_not_called()
            yt.assert_not_called()

    def test_package_blocked_by_20h_gap_defers_before_waiting(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pipeline_summary.json").write_text(json.dumps(self._summary(td)))
            hist = {"uploaded_parts": [{"part": 1, "uploaded_at": "2026-12-03T10:00:00Z"}]}
            with patch.dict("os.environ", {"ALLOW_CADENCE_OVERRIDE": "false"}), \
                 patch("anime_youtube_uploader.load_history", return_value=hist), \
                 patch("anime_youtube_uploader.wait_for_upload_slot") as wait, \
                 patch("anime_youtube_uploader.upload_video_file") as upl:
                res = up.upload_episode_package(td, live=True, use_upload_slot=True, now=utc(2026, 12, 3, 23))
            self.assertEqual(res["status"], "deferred_cadence")
            wait.assert_not_called()
            upl.assert_not_called()


class TestFreshRunCap(unittest.TestCase):
    def setUp(self):
        up._fresh_run_dispatched_this_process = False

    def tearDown(self):
        up._fresh_run_dispatched_this_process = False

    def test_refuses_when_already_a_fresh_run(self):
        with patch.dict("os.environ", {"FRESH_RUN_DEPTH": "1"}), patch("anime_youtube_uploader.subprocess.run") as run:
            self.assertFalse(up.trigger_fresh_workflow_run(history={}))
            run.assert_not_called()

    def test_one_dispatch_per_process_and_depth_passed(self):
        hist = {}
        with patch.dict("os.environ", {"FRESH_RUN_DEPTH": "0"}), \
             patch("anime_youtube_uploader.save_history"), \
             patch("anime_youtube_uploader.subprocess.run", return_value=MagicMock(returncode=0)) as run:
            self.assertTrue(up.trigger_fresh_workflow_run(history=hist))
            self.assertFalse(up.trigger_fresh_workflow_run(history=hist))
            self.assertEqual(run.call_count, 1)
            self.assertIn("fresh_run_depth=1", run.call_args[0][0])
        self.assertEqual(len(hist["fresh_run_dispatches"]), 1)

    def test_daily_cap_from_history(self):
        now = utc(2026, 12, 3, 12)
        hist = {"fresh_run_dispatches": ["2026-12-03T01:00:00Z", "2026-12-03T05:00:00Z"]}
        with patch.dict("os.environ", {"FRESH_RUN_DEPTH": "0"}), patch("anime_youtube_uploader.subprocess.run") as run:
            self.assertFalse(up.trigger_fresh_workflow_run(history=hist, now=now))
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
