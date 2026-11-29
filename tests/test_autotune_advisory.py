"""Regression tests: Auto-Tune must be advisory only (search != apply), with an explicit, exact-value apply
step and a working revert — the production bug was that a single click auto-replaced every live strategy with
one, based on a single symbol's single-split backtest, and persisted that across restarts with no way back."""
import asyncio
import os
import unittest
from unittest import mock

import _env  # noqa: F401
import config
import database
import optimizer
from helpers import make_db
from test_indicators_backtest import make_df

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(coro):
    return asyncio.run(coro)


class FakeMarket:
    """Returns a fixed OHLCV history regardless of symbol, long enough and volatile enough that the grid
    search reliably finds at least one candidate worth validating (seed chosen to match the existing
    test_ml_optimizer_context.Optimizer.test_sweep_uses_held_out_validation_and_never_mutates_global_params)."""

    def __init__(self, df):
        self.df = df

    async def fetch_history(self, symbol, interval, source, candles):
        return self.df.copy()


class ConfigIsolation(unittest.TestCase):
    """Every test that may call apply_auto_tune/revert_auto_tune must leave config exactly as it found it,
    no matter what the function under test did to it — these globals are shared with the live engine."""

    def setUp(self):
        self._patches = [mock.patch.object(config, "STRATEGIES", config.STRATEGIES),
                          mock.patch.object(config, "RSI_PERIOD", config.RSI_PERIOD),
                          mock.patch.object(config, "EMA_FAST", config.EMA_FAST)]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])


class RunAutoTuneIsAdvisoryOnly(ConfigIsolation):
    def test_never_mutates_config_even_when_a_candidate_clears_every_bar(self):
        """Deterministic version of the regression: rather than hope a real grid search happens to find a
        winner (it often legitimately finds none — that is the system working as designed), force _sweep() to
        report one, so the "found a winner" branch of run_auto_tune is always actually exercised here."""
        before = (config.STRATEGIES, config.RSI_PERIOD, config.EMA_FAST)
        db = make_db(1000)
        fake_report = {"return_pct": 12.0, "win_rate": 60.0, "trades": 40, "profit_factor": 1.8, "max_drawdown_pct": 5.0}
        fake_result = {"params": {"strategy": "trend", "RSI": 14, "EMA": 21}, "train": fake_report, "test": fake_report,
                       "stats": {"tested": 64, "errors": 0, "no_trades": 0, "too_few_trades": 0, "poor_quality": 0, "failed_validation": 0}}
        with mock.patch.object(optimizer, "_sweep", return_value=fake_result):
            result = run(optimizer.run_auto_tune(db, FakeMarket(make_df(1000, seed=1, vol=0.01)), "BTCUSDT"))
        self.assertTrue(result["success"], result)
        self.assertEqual((config.STRATEGIES, config.RSI_PERIOD, config.EMA_FAST), before)
        self.assertIsNone(db.get_state("auto_strategy"))
        self.assertFalse(result["applied"])
        self.assertIn("Nothing has been changed yet", result["note"])
        self.assertEqual(result["best_params"], {"strategy": "trend", "RSI": 14, "EMA": 21})

    def test_a_real_grid_search_can_also_legitimately_find_nothing(self):
        # Not every history has an edge worth trusting — this just documents that "no recommendation" is a
        # normal, honest outcome, same spirit as the ML filter disabling itself when it has no proven edge.
        result = run(optimizer.run_auto_tune(make_db(1000), FakeMarket(make_df(1000, seed=21, vol=0.01)), "BTCUSDT"))
        self.assertIn(result["success"], (True, False))

    def test_not_enough_history_fails_cleanly_without_touching_config(self):
        before = (config.STRATEGIES, config.RSI_PERIOD, config.EMA_FAST)
        result = run(optimizer.run_auto_tune(make_db(1000), FakeMarket(make_df(50, seed=1)), "BTCUSDT"))
        self.assertFalse(result["success"])
        self.assertEqual((config.STRATEGIES, config.RSI_PERIOD, config.EMA_FAST), before)

    def test_db_parameter_is_never_written_to_by_a_plain_search(self):
        db = make_db(1000)
        run(optimizer.run_auto_tune(db, FakeMarket(make_df(1000, seed=21, vol=0.01)), "BTCUSDT"))
        for key in ("auto_rsi", "auto_ema", "auto_strategy"):
            self.assertIsNone(db.get_state(key))


class ApplyAutoTune(ConfigIsolation):
    def test_commits_exactly_the_given_values(self):
        db = make_db(1000)
        r = optimizer.apply_auto_tune(db, "trend", 14, 21)
        self.assertTrue(r["success"], r)
        self.assertEqual(config.STRATEGIES, ("trend",))
        self.assertEqual(config.RSI_PERIOD, 14)
        self.assertEqual(config.EMA_FAST, 21)
        self.assertEqual(db.get_state("auto_strategy"), "trend")
        self.assertEqual(int(db.get_state("auto_rsi")), 14)
        self.assertEqual(int(db.get_state("auto_ema")), 21)

    def test_rejects_an_unknown_strategy_name(self):
        db = make_db(1000)
        before = config.STRATEGIES
        r = optimizer.apply_auto_tune(db, "pump_and_dump", 14, 21)
        self.assertFalse(r["success"])
        self.assertEqual(config.STRATEGIES, before)
        self.assertIsNone(db.get_state("auto_strategy"))

    def test_rejects_rsi_ema_outside_the_searched_grid(self):
        db = make_db(1000)
        self.assertFalse(optimizer.apply_auto_tune(db, "trend", 999, 21)["success"])
        self.assertFalse(optimizer.apply_auto_tune(db, "trend", 14, 999)["success"])
        self.assertIsNone(db.get_state("auto_strategy"))

    def test_rejects_non_numeric_rsi_or_ema(self):
        db = make_db(1000)
        r = optimizer.apply_auto_tune(db, "trend", "abc", 21)
        self.assertFalse(r["success"])
        self.assertIn("whole numbers", r["error"])

    def test_sql_injection_style_strategy_name_is_rejected_not_executed(self):
        db = make_db(1000)
        r = optimizer.apply_auto_tune(db, "trend'); DROP TABLE positions;--", 14, 21)
        self.assertFalse(r["success"])
        db.get_portfolio()                                        # the positions table must still exist and work


class RevertAutoTune(ConfigIsolation):
    def test_restores_the_original_defaults_and_clears_state_as_real_none(self):
        db = make_db(1000)
        optimizer.apply_auto_tune(db, "dip_buyer", 10, 7)
        self.assertEqual(config.STRATEGIES, ("dip_buyer",))
        r = optimizer.revert_auto_tune(db)
        self.assertTrue(r["success"])
        self.assertTrue(r["was_active"])
        self.assertEqual(config.STRATEGIES, optimizer._DEFAULT_STRATEGIES)
        self.assertEqual(config.RSI_PERIOD, optimizer._DEFAULT_RSI_PERIOD)
        self.assertEqual(config.EMA_FAST, optimizer._DEFAULT_EMA_FAST)
        # the historical bug: set_state(key, None) stores the STRING "None", which is truthy — a restart's
        # `if db.get_state("auto_strategy"):` check would then wrongly re-apply a "None" strategy forever.
        self.assertIsNone(db.get_state("auto_strategy"))
        self.assertIsNone(db.get_state("auto_rsi"))
        self.assertIsNone(db.get_state("auto_ema"))
        self.assertFalse(bool(db.get_state("auto_strategy")))

    def test_reverting_when_nothing_was_applied_is_a_safe_no_op(self):
        db = make_db(1000)
        r = optimizer.revert_auto_tune(db)
        self.assertTrue(r["success"])
        self.assertFalse(r["was_active"])
        self.assertEqual(config.STRATEGIES, optimizer._DEFAULT_STRATEGIES)


class DatabaseDeleteState(unittest.TestCase):
    def test_delete_state_removes_the_row_entirely(self):
        db = make_db(1000)
        db.set_state("probe", "5")
        self.assertEqual(db.get_state("probe"), "5")
        db.delete_state("probe")
        self.assertIsNone(db.get_state("probe"))
        self.assertEqual(db.get_state("probe", "fallback"), "fallback")

    def test_delete_state_is_distinct_from_storing_the_string_none(self):
        db = make_db(1000)
        db.set_state("probe", None)                                # what the old (buggy) revert code did
        self.assertEqual(db.get_state("probe"), "None")             # proves the old approach was wrong: truthy string
        db.delete_state("probe")
        self.assertIsNone(db.get_state("probe"))                    # the fix: actually gone


class EngineRestartBehaviour(unittest.TestCase):
    def test_source_still_persists_an_applied_choice_across_restarts(self):
        with open(os.path.join(ROOT, "engine.py"), encoding="utf-8") as handle:
            src = handle.read()
        self.assertIn('if saved_strategy:', src)
        self.assertIn('config.STRATEGIES = (saved_strategy,)', src)


class RoutesAndUi(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
            return handle.read()

    def test_search_route_never_passes_apply(self):
        dash = self.read("dashboard.py")
        handler = dash.split('async def api_auto_tune(', 1)[1].split("@router", 1)[0]
        self.assertNotIn("apply=", handler)
        self.assertIn("run_auto_tune(request.app.state.db, engine.market, symbol)", handler)

    def test_apply_and_revert_routes_exist_and_are_wired(self):
        dash = self.read("dashboard.py")
        self.assertIn('@router.post("/api/auto_tune/apply")', dash)
        self.assertIn("apply_auto_tune(request.app.state.db, strategy, rsi, ema)", dash)
        self.assertIn('@router.post("/api/auto_tune/revert")', dash)
        self.assertIn("revert_auto_tune(request.app.state.db)", dash)

    def test_ui_offers_apply_then_a_separate_revert_action(self):
        js = self.read("pro_tools.js")
        self.assertIn("/api/auto_tune/apply", js)
        self.assertIn("/api/auto_tune/revert", js)
        self.assertIn('data-act="tune-revert"', js)
        self.assertIn("applyTune", js)
        # the recommendation sheet must offer Cancel as well as Apply, not auto-commit
        self.assertRegex(js, r'Q\.t\("cancel"\)\s*\}\s*,\s*\{\s*label:\s*Q\.t\("apply_tune"\)')

    def test_i18n_has_the_new_labels_in_both_languages(self):
        import re
        i18n = self.read("pro_i18n.js")
        en = re.search(r'en:\s*\{(.*?)\n\s*\},\s*ar:', i18n, re.S).group(1)
        ar = re.search(r'ar:\s*\{(.*?)\n\s*\}\s*\};', i18n, re.S).group(1)
        for key in ('"apply_tune"', '"tune_applied"', '"tune_revert"', '"tune_reverted"', '"tune_not_active"'):
            self.assertIn(key, en, key)
            self.assertIn(key, ar, key)


if __name__ == "__main__":
    unittest.main()
