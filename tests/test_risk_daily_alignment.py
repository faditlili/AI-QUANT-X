"""Regression tests for aligning Kelly's per-trade risk ceiling with DAILY_LOSS_LIMIT_PCT.

Before this fix, a single stop-loss could alone use well over 100% of the daily loss limit (observed in
production: 119%, then 144%), because Kelly's ceiling (up to RISK_PER_TRADE_PCT*1.75, capped at 3.5%) had no
relationship at all to DAILY_LOSS_LIMIT_PCT (default 3%). Now max_risk_pct() ties them together dynamically.
"""
import os
import subprocess
import sys
import unittest
from unittest import mock

import _env  # noqa: F401
import config
from brain import kelly_risk_pct, max_risk_pct

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class MaxRiskPct(unittest.TestCase):
    def test_default_config_caps_at_half_the_daily_limit(self):
        self.assertAlmostEqual(max_risk_pct(), config.DAILY_LOSS_LIMIT_PCT / 2)
        self.assertLess(max_risk_pct(), 3.5, "the old hardcoded 3.5% ceiling must no longer be reachable by default")

    def test_a_single_max_risk_trade_can_never_exceed_half_the_daily_limit(self):
        with mock.patch.object(config, "DAILY_LOSS_LIMIT_PCT", 5.0), mock.patch.object(config, "RISK_PER_TRADE_PCT", 10.0):
            self.assertAlmostEqual(max_risk_pct(), 2.5)
            self.assertLessEqual(max_risk_pct(), config.DAILY_LOSS_LIMIT_PCT / 2 + 1e-9)

    def test_recomputed_live_if_daily_limit_or_per_trade_risk_change(self):
        with mock.patch.object(config, "DAILY_LOSS_LIMIT_PCT", 10.0):
            self.assertAlmostEqual(max_risk_pct(), 3.5)          # the 3.5 absolute ceiling binds here, not the daily term
        with mock.patch.object(config, "DAILY_LOSS_LIMIT_PCT", 1.0):
            self.assertAlmostEqual(max_risk_pct(), 0.5)

    def test_tight_daily_limit_does_not_push_the_floor_above_the_cap(self):
        with mock.patch.object(config, "DAILY_LOSS_LIMIT_PCT", 0.4):      # cap would be 0.2, below the usual 0.5 floor
            self.assertAlmostEqual(max_risk_pct(), 0.2)
            self.assertLessEqual(kelly_risk_pct([-1.0] * 40), max_risk_pct() + 1e-9, "floor must never exceed the cap")


class KellyRespectsTheCap(unittest.TestCase):
    def test_every_branch_is_bounded_by_max_risk_pct(self):
        cap = max_risk_pct()
        scenarios = {
            "no history": [],
            "too few trades": [1.0, -1.0] * 3,
            "only wins": [1.0] * 40,
            "only losses": [-1.0] * 40,
            "winning streak (used to hit the old 3.5% ceiling)": [2.0] * 21 + [-1.0] * 14,
            "losing streak": [1.0] * 12 + [-1.0] * 23,
        }
        for name, history in scenarios.items():
            risk = kelly_risk_pct(history)
            self.assertLessEqual(risk, cap + 1e-9, name)
            self.assertGreaterEqual(risk, 0, name)

    def test_the_known_production_incident_no_longer_reproduces(self):
        """A winning streak used to push Kelly to 3.5%, i.e. ~117% of the default 3% daily limit in one trade."""
        good_streak = [2.0] * 21 + [-1.0] * 14
        risk = kelly_risk_pct(good_streak)
        self.assertLessEqual(risk, config.DAILY_LOSS_LIMIT_PCT / 2 + 1e-9)
        self.assertLess(risk / config.DAILY_LOSS_LIMIT_PCT, 0.51, "one trade must use well under the whole daily budget")

    def test_backtester_and_live_risk_manager_both_import_the_same_function(self):
        with open(os.path.join(ROOT, "backtest.py"), encoding="utf-8") as handle:
            backtest_src = handle.read()
        with open(os.path.join(ROOT, "brain.py"), encoding="utf-8") as handle:
            brain_src = handle.read()
        self.assertIn("from brain import kelly_risk_pct", backtest_src)
        self.assertIn("kelly_risk_pct(", brain_src)              # risk_manager's Brain wraps it (same source of truth)


class ConfigIsStillValidAtTheDefaults(unittest.TestCase):
    def test_default_config_still_validates(self):
        self.assertTrue(config.validate_config())

    def test_a_very_tight_daily_limit_still_validates_but_yields_a_tiny_cap(self):
        """validate_config()'s own bound (DAILY_LOSS_LIMIT_PCT in [0.1, 100]) allows values far below 1%; the cap
        formula must degrade gracefully (never negative, never above the configured daily limit itself) rather
        than raising, since this is a legitimate (if extreme) operator choice."""
        with mock.patch.object(config, "DAILY_LOSS_LIMIT_PCT", 0.1):
            cap = max_risk_pct()
            self.assertGreater(cap, 0)
            self.assertLessEqual(cap, 0.1)


class UiAndTelegramShowTheRealNumber(unittest.TestCase):
    """Before this fix, the dashboard and /risk always showed the nominal RISK_PER_TRADE_PCT even when the
    actually-enforced ceiling was lower — silently misleading about the real per-trade risk in force."""

    def read(self, name):
        with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
            return handle.read()

    def test_dashboard_system_endpoint_exposes_the_effective_cap(self):
        ui = self.read("ui.py")
        self.assertIn('"per_trade_cap": round(brain.max_risk_pct()', ui)
        self.assertIn("import brain", ui)

    def test_dashboard_pro_shows_the_cap_when_it_differs_from_the_nominal_value(self):
        for name in ("pro_more.js", "pro_tools.js"):
            js = self.read(name)
            self.assertIn("rk.per_trade_cap", js)
            self.assertIn("per_trade_cap", js)

    def test_telegram_risk_command_mentions_the_effective_cap(self):
        tg = self.read("telegram_bot.py")
        self.assertIn("max_risk_pct()", tg)
        self.assertIn("from brain import max_risk_pct", tg)

    def test_i18n_has_the_new_label_in_both_languages(self):
        import re
        i18n = self.read("pro_i18n.js")
        en = re.search(r'en:\s*\{(.*?)\n\s*\},\s*ar:', i18n, re.S).group(1)
        ar = re.search(r'ar:\s*\{(.*?)\n\s*\}\s*\};', i18n, re.S).group(1)
        self.assertIn('"per_trade_cap"', en)
        self.assertIn('"per_trade_cap"', ar)


if __name__ == "__main__":
    unittest.main()
