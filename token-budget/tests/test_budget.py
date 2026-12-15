"""Run: python3 -m unittest discover -s token-budget/tests"""
import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp()
os.environ["TOKEN_BUDGET_STATE"] = str(Path(TMP) / "state.json")
os.environ["TOKEN_BUDGET_SETTINGS"] = str(Path(TMP) / "settings.json")
spec = importlib.util.spec_from_file_location("budget", ROOT / "scripts" / "budget.py")
budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget)

CFG = json.loads((ROOT / "config.json").read_text())
CFG["desktop_notify"] = False
BKK = ZoneInfo("Asia/Bangkok")
RESET = dt.datetime(2026, 12, 17, 15, 59, tzinfo=BKK)  # Thursday


def ts(y, mo, d, h=12, mi=0):
    return dt.datetime(y, mo, d, h, mi, tzinfo=BKK).timestamp()


def run(now, used, day_start=None):
    return budget.compute(now, used, RESET.timestamp(),
                          used if day_start is None else day_start, CFG)


class Policy(unittest.TestCase):
    def test_fifty_percent_switches_to_cheaper(self):
        r = run(ts(2026, 12, 16, 9), 50)
        self.assertEqual(r["tier"], "yellow")
        self.assertEqual(CFG["models"]["yellow"]["main"], "sonnet")

    def test_below_fifty_on_pace_is_green(self):
        # Tuesday noon: expected ≈ 85 * 116h/152h ≈ 65%, so 40% is well on pace
        r = run(ts(2026, 12, 15, 12), 40, day_start=38)
        self.assertEqual(r["tier"], "green")

    def test_thresholds(self):
        self.assertEqual(run(ts(2026, 12, 16, 23), 76)["tier"], "orange")
        self.assertEqual(run(ts(2026, 12, 17, 10), 91)["tier"], "red")

    def test_ahead_of_pace_early_week(self):
        # Friday noon, one day in: expected ~ 85*(20h/152h) ≈ 11%
        r = run(ts(2026, 12, 11, 12), 30, day_start=25)
        self.assertIn(r["tier"], ("yellow", "orange"))

    def test_daily_quota_split_over_days_before_thursday(self):
        # Monday: days Mon,Tue,Wed left -> (100-15-40)/3 = 15
        r = run(ts(2026, 12, 14, 8), 40)
        self.assertEqual(r["days_left"], 3)
        self.assertAlmostEqual(r["daily_quota"], 15.0)

    def test_over_daily_quota_is_orange(self):
        r = run(ts(2026, 12, 14, 20), 45, day_start=28)  # quota 19, used 17 → ok
        self.assertNotEqual(r["tier"], "orange")
        r = run(ts(2026, 12, 14, 20), 49, day_start=28)  # used 21 > 19
        self.assertEqual(r["tier"], "orange")

    def test_thursday_reserve_protected(self):
        r = run(ts(2026, 12, 16, 15), 88)  # Wed, 12% left < 15% reserve
        self.assertEqual(r["tier"], "red")
        self.assertIn("กินโควต้าสำรองวันพฤหัส", r["reasons"])

    def test_thursday_releases_reserve(self):
        r = run(ts(2026, 12, 17, 9), 80, day_start=78)
        self.assertTrue(r["in_final_day"])
        self.assertEqual(r["tier"], "orange")  # by the 75% rule only, no reserve lock
        self.assertAlmostEqual(r["daily_quota"], 22.0)
        self.assertAlmostEqual(r["hours_to_reset"], 6 + 59 / 60, places=2)

    def test_fallback_reset_from_config(self):
        now = dt.datetime(2026, 12, 15, 10, tzinfo=BKK)
        self.assertEqual(budget.next_reset(now, CFG), RESET)
        after = dt.datetime(2026, 12, 17, 16, tzinfo=BKK)
        self.assertEqual(budget.next_reset(after, CFG), RESET + dt.timedelta(days=7))


class Integration(unittest.TestCase):
    def setUp(self):
        for p in (budget.STATE_PATH, budget.SETTINGS_PATH):
            if p.exists():
                p.unlink()
        budget.SETTINGS_PATH.write_text(json.dumps({"model": "opus", "theme": "dark"}))

    def payload(self, used):
        return {"session_id": "s1", "model": {"id": "claude-opus-5-5"},
                "rate_limits": {"seven_day": {"used_percentage": used,
                                              "resets_at": RESET.timestamp()}}}

    def test_refresh_applies_cheaper_model_and_alerts_once(self):
        budget.refresh(self.payload(52), CFG, ts(2026, 12, 15, 10))
        s = json.loads(budget.SETTINGS_PATH.read_text())
        self.assertEqual(s["model"], "sonnet")
        self.assertEqual(s["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "haiku")
        self.assertEqual(s["theme"], "dark")  # other keys kept

        state, res = budget.load_json(budget.STATE_PATH, {}), None
        res = budget.compute(ts(2026, 12, 15, 10), 52, RESET.timestamp(), 52, CFG)
        alerts = budget.pending_alerts(res, state, CFG)
        self.assertTrue(any(k == "pct50" for k, _ in alerts))
        state["alerted"] = [k for k, _ in alerts]
        self.assertEqual(budget.pending_alerts(res, state, CFG), [])

    def test_new_week_restores_opus(self):
        budget.refresh(self.payload(60), CFG, ts(2026, 12, 15, 10))
        nxt = self.payload(2)
        nxt["rate_limits"]["seven_day"]["resets_at"] = (RESET + dt.timedelta(days=7)).timestamp()
        state, res = budget.refresh(nxt, CFG, ts(2026, 12, 17, 17))
        self.assertEqual(res["tier"], "green")
        self.assertEqual(state["alerted"], [])
        self.assertEqual(json.loads(budget.SETTINGS_PATH.read_text())["model"], "opus")

    def test_payload_without_rate_limits_keeps_state(self):
        budget.refresh(self.payload(55), CFG, ts(2026, 12, 15, 10))
        state, res = budget.refresh({"session_id": "s1"}, CFG, ts(2026, 12, 15, 11))
        self.assertEqual(res["used"], 55)


if __name__ == "__main__":
    unittest.main()
