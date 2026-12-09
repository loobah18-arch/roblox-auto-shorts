#!/usr/bin/env python3
"""
Tests for slot-mode dispatches (workflow_dispatch input `slot_run`) and the
hardened cron schedule:

- a slot_run dispatch behaves exactly like the scheduled run (slot gate, slot
  cadence, velocity gate, history) and ignores cadence overrides;
- manual runs without slot_run keep their old behavior;
- a cron run and a slot_run dispatch on the same day never upload twice;
- every cron trigger lands within the 150-min max wait of the 8 PM New York
  slot in both EST and EDT, and none fires at :00;
- the slot precheck and the ET dispatch window that still lands on the slot.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is optional for the uploader itself
    yaml = None

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import anime_youtube_uploader as up  # noqa: E402

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
WORKFLOW = ROOT / ".github" / "workflows" / "bhaloo_anime_engine.yml"


def utc(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


def ny(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=NY).astimezone(UTC)


def load_workflow():
    if yaml is None:
        raise unittest.SkipTest("PyYAML not installed")
    with open(WORKFLOW, encoding="utf-8") as fh:
        wf = yaml.safe_load(fh)
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    wf["on"] = wf.pop(True, wf.get("on"))
    return wf


def _short_summary(td):
    return {
        "status": "success", "episode_key": "ep-x", "mode": "cinema", "action": "short",
        "video_to_upload": {"video_path": str(Path(td) / "v.mp4"), "title": "T #shorts", "description": "d", "hashtags": []},
    }


def _arc_summary(td):
    return {
        "status": "success", "episode_key": "arc-x", "arc_key": "arc-x", "mode": "arc", "is_arc": True,
        "video_to_upload": {"video_path": str(Path(td) / "v.mp4"), "title": "Arc", "description": "d",
                            "hashtags": [], "is_arc": True, "part": 1, "total_parts": 3},
    }


class TestSlotRunFlag(unittest.TestCase):
    def test_env_parsing(self):
        for val, want in (("true", True), ("TRUE", True), (" true ", True), ("false", False), ("", False)):
            with patch.dict(os.environ, {"SLOT_RUN": val}):
                self.assertEqual(up.slot_run_requested(), want, val)
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(up.slot_run_requested())

    def test_env_override_ignored_in_slot_run(self):
        hist = {"uploaded_parts": [{"part": 1, "uploaded_at": "2026-12-03T01:00:00Z"}]}
        now = utc(2026, 12, 3, 12)
        with patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "true", "SLOT_RUN": "false"}):
            self.assertTrue(up.ensure_upload_cadence(hist, cadence_hours=20, max_wait_seconds=0, now=now)[0])
        with patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "true", "SLOT_RUN": "true"}):
            self.assertFalse(up.ensure_upload_cadence(hist, cadence_hours=20, max_wait_seconds=0, now=now)[0])

    def test_slot_run_env_restored_after_package(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pipeline_summary.json").write_text(json.dumps(_short_summary(td)))
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SLOT_RUN", None)
                with patch("anime_youtube_uploader.load_history", return_value={}):
                    up.upload_episode_package(td, live=True, slot_run=True, now=utc(2026, 12, 3, 12))
                self.assertNotIn("SLOT_RUN", os.environ)


class TestSlotRunPackage(unittest.TestCase):
    """slot_run forces the scheduled semantics; without it manual runs are unchanged."""

    def _run(self, td, summary, now, **kw):
        (Path(td) / "pipeline_summary.json").write_text(json.dumps(summary))
        return up.upload_episode_package(td, live=True, now=now, **kw)

    def test_slot_run_ignores_cadence_override_and_slot_disable(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "true", "UPLOAD_SLOT_DISABLED": "true"}), \
             patch("anime_youtube_uploader.load_history", return_value={}), \
             patch("anime_youtube_uploader.get_youtube_service") as yt, \
             patch("anime_youtube_uploader.upload_video_file") as upl:
            # 13:00 ET: far from the slot and past the previous slot's catch-up grace.
            res = self._run(td, _short_summary(td), utc(2026, 12, 3, 18), slot_run=True,
                            allow_cadence_override=True, use_upload_slot=False)
        self.assertEqual(res["status"], "deferred_upload_slot")
        upl.assert_not_called()
        yt.assert_not_called()

    def test_slot_run_via_env_matches_flag(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ, {"SLOT_RUN": "true", "ALLOW_CADENCE_OVERRIDE": "true"}), \
             patch("anime_youtube_uploader.load_history", return_value={}), \
             patch("anime_youtube_uploader.upload_video_file") as upl:
            res = self._run(td, _short_summary(td), utc(2026, 12, 3, 18), allow_cadence_override=True)
        self.assertEqual(res["status"], "deferred_upload_slot")
        upl.assert_not_called()

    def test_slot_run_applies_velocity_gate_without_override(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "false"}), \
             patch("anime_youtube_uploader.load_history", return_value={}), \
             patch("anime_youtube_uploader.get_youtube_service", return_value=MagicMock()), \
             patch("anime_youtube_uploader.evaluate_view_velocity_gate", return_value=(False, "viral", {})) as vel, \
             patch("anime_youtube_uploader.upload_video_file") as upl:
            res = self._run(td, _short_summary(td), ny(2026, 12, 3, 20, 5), slot_run=True, allow_cadence_override=True)
        self.assertEqual(res["status"], "deferred_velocity_gate")
        self.assertFalse(vel.call_args.kwargs["allow_override"])
        upl.assert_not_called()

    def test_manual_run_with_override_unchanged(self):
        # Without slot_run, a manual override run still bypasses the slot gate (old behavior).
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "false", "SLOT_RUN": "false"}), \
             patch("anime_youtube_uploader.load_history", return_value={}), \
             patch("anime_youtube_uploader.get_youtube_service", return_value=MagicMock()), \
             patch("anime_youtube_uploader.evaluate_view_velocity_gate", return_value=(False, "stop", {})) as vel, \
             patch("anime_youtube_uploader.wait_for_upload_slot") as wait:
            res = self._run(td, _short_summary(td), utc(2026, 12, 3, 12), allow_cadence_override=True)
        self.assertEqual(res["status"], "deferred_velocity_gate")
        wait.assert_not_called()
        self.assertTrue(vel.call_args.kwargs["allow_override"])

    def test_manual_run_default_unchanged(self):
        # Without slot_run and without override, the slot gate applied before and still does.
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "false", "SLOT_RUN": "false"}), \
             patch("anime_youtube_uploader.load_history", return_value={}), \
             patch("anime_youtube_uploader.upload_video_file") as upl:
            res = self._run(td, _short_summary(td), utc(2026, 12, 3, 18))
        self.assertEqual(res["status"], "deferred_upload_slot")
        upl.assert_not_called()


class TestNoDoubleUploadSameDay(unittest.TestCase):
    """A cron run and a slot_run dispatch on the same day upload once.

    History is a shared store: what the first run saves is what the second run loads
    (the workflow serialises slot runs and fast-forwards the tracker before each one).
    """

    def _simulate(self, summary_fn, first_now, second_now, second_kwargs):
        store = {"h": {}}

        def load():
            return json.loads(json.dumps(store["h"]))

        def save(h):
            store["h"] = json.loads(json.dumps(h))

        results, uploads = [], []
        for now, kwargs in ((first_now, {"slot_run": True}), (second_now, second_kwargs)):
            with tempfile.TemporaryDirectory() as td:
                (Path(td) / "pipeline_summary.json").write_text(json.dumps(summary_fn(td)))
                vid = f"vid{len(uploads) + 1}"
                with patch.dict(os.environ, {"ALLOW_CADENCE_OVERRIDE": "false", "SLOT_RUN": "false"}), \
                     patch("anime_youtube_uploader.load_history", side_effect=load), \
                     patch("anime_youtube_uploader.save_history", side_effect=save), \
                     patch("anime_catalog.save_history", side_effect=save), \
                     patch("anime_youtube_uploader.get_youtube_service", return_value=MagicMock()), \
                     patch("anime_youtube_uploader.evaluate_view_velocity_gate", return_value=(True, "ok", {})), \
                     patch("anime_youtube_uploader.time.gmtime", return_value=now.utctimetuple()), \
                     patch("anime_youtube_uploader.upload_video_file",
                           return_value={"status": "uploaded", "video_id": vid, "url": f"https://youtu.be/{vid}"}) as upl:
                    results.append(up.upload_episode_package(td, live=True, now=now, **kwargs))
                    uploads.extend([vid] * upl.call_count)
        return results, uploads, store["h"]

    def test_cron_then_slot_dispatch_short(self):
        slot = ny(2026, 12, 4, 20)
        res, uploads, hist = self._simulate(_short_summary, slot + timedelta(minutes=2),
                                            slot + timedelta(minutes=12), {"slot_run": True})
        self.assertEqual(len(uploads), 1)
        self.assertNotIn(res[0]["status"], ("deferred_cadence", "deferred_upload_slot"))
        self.assertEqual(res[1]["status"], "deferred_cadence")
        self.assertEqual(len(hist["uploaded_parts"]), 1)

    def test_slot_dispatch_then_cron_arc(self):
        slot = ny(2026, 12, 4, 20)
        res, uploads, hist = self._simulate(_arc_summary, slot + timedelta(minutes=1),
                                            slot + timedelta(minutes=18), {"slot_run": True})
        self.assertEqual(len(uploads), 1)
        self.assertEqual(res[1]["status"], "deferred_cadence")

    def test_slot_dispatch_then_cron_summer(self):
        slot = ny(2026, 7, 15, 20)
        res, uploads, _ = self._simulate(_short_summary, slot + timedelta(minutes=3),
                                         slot + timedelta(minutes=19), {"slot_run": True})
        self.assertEqual(len(uploads), 1)
        self.assertEqual(res[1]["status"], "deferred_cadence")

    def test_late_second_run_skips_at_slot_gate(self):
        # The first run uploaded; the second run 28 min later is blocked by the 20h gap.
        slot = ny(2026, 12, 4, 20)
        res, uploads, _ = self._simulate(_short_summary, slot + timedelta(minutes=2),
                                         slot + timedelta(minutes=30), {"slot_run": True})
        self.assertEqual(len(uploads), 1)
        self.assertIn(res[1]["status"], ("deferred_cadence", "deferred_upload_slot"))

    def test_late_cron_still_uploads_same_day(self):
        # GitHub delivered the cron ~3h late (the Dec 7/8 failure mode). It must still
        # upload that day's video instead of skipping to tomorrow.
        slot = ny(2026, 12, 4, 20)
        res, uploads, hist = self._simulate(_short_summary, slot + timedelta(hours=3),
                                            slot + timedelta(hours=3, minutes=10), {"slot_run": True})
        self.assertEqual(len(uploads), 1)
        self.assertNotIn(res[0]["status"], ("deferred_cadence", "deferred_upload_slot"))
        self.assertEqual(res[1]["status"], "deferred_cadence")
        self.assertEqual(len(hist["uploaded_parts"]), 1)

    def test_next_day_slot_still_uploads(self):
        slot = ny(2026, 12, 4, 20)
        res, uploads, _ = self._simulate(_short_summary, slot + timedelta(minutes=2),
                                         ny(2026, 12, 5, 20, 1), {"slot_run": True})
        self.assertEqual(len(uploads), 2)


class TestSlotPrecheck(unittest.TestCase):
    def test_every_cron_is_a_quick_check_and_some_land_in_lead_window(self):
        # Most crons are far from the slot and exit in seconds; at least some must
        # land inside the lead window in both EST and EDT (on-time delivery case).
        for day in (datetime(2026, 12, 4), datetime(2026, 7, 15)):
            any_ok = False
            for cron in load_workflow()["on"]["schedule"]:
                minute_field, hour_field = cron["cron"].split()[:2]
                hours = [int(hour_field)] if ',' not in hour_field else [int(x) for x in hour_field.split(',')]
                minutes = [int(x) for x in minute_field.split(',')]
                for hour in hours:
                    for minute in minutes:
                        start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)
                        ok, slot, rem, _ = up.slot_run_precheck(now=start)
                        if ok:
                            any_ok = True
                            # when it proceeds on time it must be within the lead window
                            self.assertLessEqual(rem, up.UPLOAD_SLOT_MAX_WAIT_MIN * 60,
                                                 f"proceed but too early on {day.date()} {hour}:{minute}")
            self.assertTrue(any_ok, f"no cron lands in lead window on {day.date()}")

    def test_dispatch_window_est(self):
        d = (2026, 12, 4)
        self.assertFalse(up.slot_run_precheck(now=ny(*d, 17, 29))[0])  # > 90 min early
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 18, 31))[0])   # inside 90-min lead
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 19, 30))[0])   # inside lead
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 20, 0))[0])    # at slot
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 20, 20))[0])   # just after slot
        # A delayed GitHub delivery still catches up instead of losing the day.
        ok, slot, rem, _ = up.slot_run_precheck(now=ny(*d, 20, 21))
        self.assertTrue(ok)
        self.assertEqual(slot, ny(2026, 12, 4, 20))
        self.assertLess(rem, 0)
        ok, slot, _, _ = up.slot_run_precheck(now=ny(2026, 12, 5, 3, 0))   # 7h late
        self.assertTrue(ok)
        self.assertEqual(slot, ny(2026, 12, 4, 20))
        ok, slot, _, _ = up.slot_run_precheck(now=ny(2026, 12, 5, 7, 59))  # 11h59m late
        self.assertTrue(ok)
        # Past the 12h grace the next day's slot is the target again.
        ok, slot, _, _ = up.slot_run_precheck(now=ny(2026, 12, 5, 8, 1))
        self.assertFalse(ok)
        self.assertEqual(slot, ny(2026, 12, 5, 20))

    def test_dispatch_window_edt(self):
        d = (2026, 7, 15)
        self.assertFalse(up.slot_run_precheck(now=ny(*d, 17, 29))[0])  # > 90 min early
        self.assertFalse(up.slot_run_precheck(now=ny(*d, 18, 29))[0])  # 91 min early
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 18, 31))[0])   # 89 min early
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 19, 30))[0])
        self.assertTrue(up.slot_run_precheck(now=ny(*d, 20, 20))[0])
        ok, slot, rem, _ = up.slot_run_precheck(now=ny(*d, 20, 21))
        self.assertTrue(ok)
        self.assertEqual(slot.astimezone(NY).hour, 20)
        ok, slot, _, _ = up.slot_run_precheck(now=ny(2026, 7, 16, 7, 59))
        self.assertTrue(ok)
        ok, slot, _, _ = up.slot_run_precheck(now=ny(2026, 7, 16, 8, 1))
        self.assertFalse(ok)
        self.assertEqual(slot, ny(2026, 7, 16, 20))

    def test_cli_writes_github_output(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            # Keep the tracked tracker/next_upload_plan.json untouched by the test.
            env = dict(os.environ, GITHUB_OUTPUT=str(out),
                       NEXT_UPLOAD_PLAN_PATH=str(Path(td) / "plan.json"))
            r = subprocess.run([sys.executable, str(ROOT / "scripts" / "anime_youtube_uploader.py"), "--slot-precheck"],
                               capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            text = out.read_text()
            self.assertRegex(text, r"(?m)^proceed=(true|false)$")
            self.assertIn("slot_utc=", text)


class TestWorkflowSchedule(unittest.TestCase):
    RENDER_BUDGET_MIN = 30  # recent runs took 15-31 min end to end

    def test_crons_cover_slot_window_both_dst_states(self):
        crons = [c["cron"] for c in load_workflow()["on"]["schedule"]]
        self.assertGreaterEqual(len(crons), 3)
        for expr in crons:
            minute, hour, dom, mon, dow = expr.split()
            self.assertEqual((dom, mon, dow), ("*", "*", "*"))
        # Frequent crons (every 10 min) must include runs that land inside the 90-min
        # lead window for both EST and EDT slot times (on-time GitHub delivery case).
        def has_lead_window_run(y, mo, d):
            for cron in load_workflow()["on"]["schedule"]:
                # expand simple "a,b,c" minute lists
                minute_field, hour_field = cron["cron"].split()[:2]
                hours = [int(hour_field)] if ',' not in hour_field else [int(x) for x in hour_field.split(',')]
                minutes = [int(x) for x in minute_field.split(',')]
                for h in hours:
                    for m in minutes:
                        start = datetime(y, mo, d, h, m, tzinfo=UTC)
                        ok, slot, rem, _ = up.slot_run_precheck(now=start)
                        if ok and rem >= 0:
                            return True
            return False
        self.assertTrue(has_lead_window_run(2026, 12, 4))  # EST
        self.assertTrue(has_lead_window_run(2026, 7, 15))  # EDT

    def test_job_timeout_reasonable_for_quick_check(self):
        job = load_workflow()["jobs"]["produce_anime_episode"]
        # Long enough for the 90-min lead hold + render/upload, not a 6h nap.
        self.assertGreaterEqual(job["timeout-minutes"], 120)
        self.assertLessEqual(job["timeout-minutes"], 240)


class TestWorkflowSlotRunInput(unittest.TestCase):
    def setUp(self):
        self.wf = load_workflow()
        self.job = self.wf["jobs"]["produce_anime_episode"]
        self.steps = {s.get("name", ""): s for s in self.job["steps"]}
        self.raw = WORKFLOW.read_text(encoding="utf-8")

    def _step(self, needle):
        for name, s in self.steps.items():
            if needle in name:
                return s
        self.fail(f"step {needle!r} missing")

    def test_input_declared(self):
        inp = self.wf["on"]["workflow_dispatch"]["inputs"]["slot_run"]
        self.assertEqual(inp["type"], "boolean")
        self.assertIs(inp["default"], False)
        self.assertFalse(inp["required"])

    def test_slot_run_env_covers_schedule_and_dispatch(self):
        expr = self.job["env"]["SLOT_RUN"]
        self.assertIn("github.event_name == 'schedule'", expr)
        self.assertIn("inputs.slot_run", expr)

    def test_concurrency_serialises_slot_runs_only(self):
        conc = self.wf["concurrency"]
        self.assertFalse(conc["cancel-in-progress"])
        self.assertIn("github.event_name == 'schedule'", conc["group"])
        self.assertIn("inputs.slot_run", conc["group"])
        self.assertIn("upload-slot", conc["group"])
        self.assertIn("github.run_id", conc["group"])  # other manual runs keep their own group

    def test_tracker_synced_before_render(self):
        names = [s.get("name", "") for s in self.job["steps"]]
        sync = next(i for i, n in enumerate(names) if "Sync tracker" in n)
        render = next(i for i, n in enumerate(names) if "Run Anime Explanation Pipeline" in n)
        self.assertLess(sync, render)
        self.assertIn("--ff-only", self.job["steps"][sync]["run"])
        self.assertIn("SLOT_RUN", self.job["steps"][sync]["if"])

    def test_precheck_gates_render_and_upload(self):
        pre = self._step("Slot precheck")
        self.assertEqual(pre["id"], "slot_precheck")
        self.assertIn("--slot-precheck", pre["run"])
        for needle in ("Run Anime Explanation Pipeline", "Visual Alignment", "Anti-Copyright", "Upload to YouTube"):
            self.assertIn("steps.slot_precheck.outputs.proceed != 'false'", self._step(needle)["if"], needle)

    def test_upload_step_slot_run_args(self):
        upl = self._step("Upload to YouTube")
        self.assertIn("env.SLOT_RUN == 'true'", upl["if"])
        self.assertIn("--slot-run", upl["run"])
        self.assertIn("env.SLOT_RUN != 'true'", upl["env"]["ALLOW_CADENCE_OVERRIDE"])
        self.assertIn("env.SLOT_RUN != 'true'", upl["env"]["PRIVACY_STATUS"])
        self.assertEqual(upl["env"]["UPLOAD_SLOT_TOLERANCE_MIN"], "20")
        self.assertEqual(upl["env"]["UPLOAD_SLOT_MAX_WAIT_MIN"], "90")
        self.assertEqual(upl["env"]["UPLOAD_SLOT_LATE_GRACE_MIN"], "720")
        self.assertIn("inputs.fresh_run_depth", upl["env"]["FRESH_RUN_DEPTH"])

    def test_pipeline_inputs_forced_to_schedule_defaults(self):
        env = self._step("Run Anime Explanation Pipeline")["env"]
        for k in ("INPUT_MODE", "INPUT_ARC", "INPUT_EPISODE", "INPUT_SERIES"):
            self.assertIn("env.SLOT_RUN != 'true'", env[k], k)
        self.assertTrue(env["INPUT_MODE"].strip().endswith("'arc' }}"))

    def test_history_commit_still_always(self):
        self.assertEqual(self._step("Commit Updated Anime History")["if"], "always()")


class TestDelayedCronCoverage(unittest.TestCase):
    """GitHub can deliver scheduled runs hours late; every ET day still needs an upload.

    Reproduces the Dec 7/8 failure mode: the 8 PM slot passed before the run arrived.
    """

    DELAYS_MIN = (0, 60, 180, 300, 480, 660)  # 0h to 11h late
    RENDER_BUFFER_MIN = 20

    def _configured_cron_minutes(self):
        out = []
        for entry in load_workflow()["on"]["schedule"]:
            minute_field, hour_field = entry["cron"].split()[:2]
            hours = [int(hour_field)] if ',' not in hour_field else [int(x) for x in hour_field.split(',')]
            minutes = [int(x) for x in minute_field.split(',')]
            out.extend(h * 60 + m for h in hours for m in minutes)
        return sorted(out)

    def test_every_day_has_an_accepted_run_for_0_to_11h_delays(self):
        cron_minutes = self._configured_cron_minutes()
        day = datetime(2026, 1, 1, tzinfo=UTC)
        checked = 0
        while day.year == 2026:
            slot = datetime(day.year, day.month, day.day, up.UPLOAD_SLOT_HOUR, up.UPLOAD_SLOT_MINUTE,
                            tzinfo=NY).astimezone(UTC)
            # Cron triggers anchored on the UTC day of/around the slot.
            base = slot.replace(hour=0, minute=0)  # slot's UTC midnight (winter) or local-day midnight
            triggers = []
            for anchor in (base - timedelta(days=1), base):
                triggers.extend(anchor + timedelta(minutes=m) for m in cron_minutes)
            for delay in self.DELAYS_MIN:
                ok_any = False
                for trig in triggers:
                    delivered = trig + timedelta(minutes=delay)
                    ok, target, _, _ = up.slot_run_precheck(now=delivered)
                    if ok and target == slot:
                        finished_render = delivered + timedelta(minutes=self.RENDER_BUFFER_MIN)
                        gate_ok, _, _ = up.wait_for_upload_slot(
                            now=finished_render, sleep_fn=lambda s: None)
                        if gate_ok:
                            ok_any = True
                            break
                self.assertTrue(
                    ok_any,
                    f"no accepted run for ET day {day.date()} with {delay} min GitHub delay",
                )
            checked += 1
            day += timedelta(days=1)
        self.assertEqual(checked, 365)


if __name__ == "__main__":
    unittest.main()
