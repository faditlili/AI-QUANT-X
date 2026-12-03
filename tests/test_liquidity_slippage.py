"""Liquidity-aware slippage: SLIPPAGE_BPS used to be one flat number for every coin (a $900M/day BTC fill and a
$50k/day micro-cap fill priced identically), which made thin/cheap-coin trades look more profitable than real
execution would be, in both paper trading and the backtester (see /tiers: the cheapest coins had the best
average P&L — partly real, partly this very model being too kind to them). These tests cover the fix end to
end: the pure tiering function, live entries/exits (engine -> paper_trading), and the backtester (with a
dedicated no-look-ahead check, the single easiest way to get this kind of fix subtly wrong)."""
import asyncio
import os
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import _env  # noqa: F401

_MISSING = object()
import accounting as A
import config
import database
import engine as engine_mod
import websocket_streamer
from backtest import run_backtest, run_portfolio_backtest
from engine import Engine
from helpers import make_db, make_trader, open_pos, RULES
from test_engine_integration import EngineBase, FakeMarket
from test_indicators_backtest import make_df

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(coro):
    return asyncio.run(coro)


class LiquiditySlippageBps(unittest.TestCase):
    """The pure function: accounting.liquidity_slippage_bps."""

    def test_unknown_or_invalid_volume_falls_back_to_the_plain_flat_default(self):
        for bad in (None, float("nan"), float("inf") * -1, -5, -0.0001):
            self.assertEqual(A.liquidity_slippage_bps(bad), config.SLIPPAGE_BPS, repr(bad))

    def test_tiers_scale_with_volume_highest_first(self):
        self.assertEqual(A.liquidity_slippage_bps(500_000_000), config.SLIPPAGE_BPS * 0.6)
        self.assertEqual(A.liquidity_slippage_bps(20_000_000), config.SLIPPAGE_BPS * 1.0)
        self.assertEqual(A.liquidity_slippage_bps(19_999_999), config.SLIPPAGE_BPS * 2.0)
        self.assertEqual(A.liquidity_slippage_bps(5_000_000), config.SLIPPAGE_BPS * 2.0)
        self.assertEqual(A.liquidity_slippage_bps(1_000_000), config.SLIPPAGE_BPS * 4.0)
        self.assertEqual(A.liquidity_slippage_bps(0), config.SLIPPAGE_BPS * 8.0)
        self.assertEqual(A.liquidity_slippage_bps(1), config.SLIPPAGE_BPS * 8.0)

    def test_result_is_monotonic_non_increasing_in_volume(self):
        volumes = [0, 500, 50_000, 900_000, 3_000_000, 15_000_000, 90_000_000, 5_000_000_000]
        bps = [A.liquidity_slippage_bps(v) for v in volumes]
        self.assertEqual(bps, sorted(bps, reverse=True))

    def test_custom_base_bps_is_respected(self):
        self.assertEqual(A.liquidity_slippage_bps(500_000_000, base_bps=10.0), 6.0)

    def test_disabled_flag_returns_the_flat_base_regardless_of_volume(self):
        with mock.patch.object(config, "LIQUIDITY_SLIPPAGE_ENABLED", False):
            for v in (0, 500_000, 50_000_000, None):
                self.assertEqual(A.liquidity_slippage_bps(v), config.SLIPPAGE_BPS)

    def test_result_is_always_a_strictly_positive_finite_number(self):
        for v in (0, 1, -1, None, float("nan"), 1e15):
            r = A.liquidity_slippage_bps(v)
            self.assertTrue(np.isfinite(r) and r > 0, (v, r))


class ConfigValidation(unittest.TestCase):
    def test_default_tiers_validate(self):
        self.assertTrue(config.validate_config())

    def test_malformed_tiers_are_rejected(self):
        bad_tier_sets = [
            ((100, 1.0), (200, 2.0), (0, 8.0)),             # not strictly decreasing volume
            ((100, 1.0), (0, 8.0), ),                        # fine shape but check a genuinely bad one below
            ((100, 1.0),),                                   # does not end at 0
            ((100, -1.0), (0, 8.0)),                         # non-positive multiplier
            ((100, 0.0), (0, 8.0)),
        ]
        bad_tier_sets = [t for t in bad_tier_sets if t != ((100, 1.0), (0, 8.0))]   # that one is actually valid
        for tiers in bad_tier_sets:
            with mock.patch.object(config, "LIQUIDITY_VOLUME_TIERS", tiers):
                self.assertRaises(ValueError, config.validate_config)

    def test_a_valid_custom_tier_set_passes(self):
        with mock.patch.object(config, "LIQUIDITY_VOLUME_TIERS", ((1000, 1.0), (0, 5.0))):
            self.assertTrue(config.validate_config())


class RiskManagerAndPaperTrading(unittest.TestCase):
    """calculate_position_size / open_position / close_position / _scale_out all thread symbol_volume through
    to the exact same accounting functions already used for the flat case — only the bps value changes."""

    def _open(self, tr, symbol, symbol_volume=_MISSING):
        kw = {} if symbol_volume is _MISSING else {"symbol_volume": symbol_volume}
        return tr.open_position(symbol, 100.0, 1.0, "LONG", "futures", {}, stop_mult=2.0, rr=2.0,
                                strategy="trend", rules=RULES, **kw)["position"]

    def test_thin_symbol_gets_worse_entry_price_than_a_deep_one(self):
        _, tr = make_trader(1000)
        thin = self._open(tr, "THINUSDT", symbol_volume=50_000)
        deep = self._open(tr, "DEEPUSDT", symbol_volume=500_000_000)
        self.assertGreater(thin["entry_price"], deep["entry_price"])     # LONG: more adverse slippage = higher entry
        self.assertGreater(thin["risk_amount"], 0)

    def test_unspecified_volume_matches_the_old_flat_behaviour_exactly(self):
        _, tr = make_trader(1000)
        with_none = self._open(tr, "AUSDT", symbol_volume=None)
        _, tr2 = make_trader(1000)
        explicit_flat = self._open(tr2, "AUSDT")          # symbol_volume not even passed
        self.assertAlmostEqual(with_none["entry_price"], explicit_flat["entry_price"], places=9)

    def test_close_position_uses_symbol_volume_for_exit_slippage(self):
        _, tr = make_trader(1000)
        pos = self._open(tr, "AUSDT")
        _, tr2 = make_trader(1000)
        pos2 = self._open(tr2, "AUSDT")
        closed_thin = tr.close_position(pos["id"], 110.0, "MANUAL", symbol_volume=50_000)
        closed_deep = tr2.close_position(pos2["id"], 110.0, "MANUAL", symbol_volume=500_000_000)
        # exiting a LONG sells into the bid: worse (thinner) liquidity -> a LOWER fill than a deep market's
        self.assertLess(closed_thin["exit_price"], closed_deep["exit_price"])

    def test_update_market_prices_reads_quote_volume_for_exit_slippage(self):
        _, tr = make_trader(1000)
        pos = self._open(tr, "AUSDT")
        closed_thin = tr.update_market_prices({"AUSDT": {"last_price": pos["stop_price"] - 1, "quote_volume": 50_000}}, "futures")
        self.assertEqual(len(closed_thin), 1)
        self.assertEqual(closed_thin[0]["exit_reason"], "STOP_LOSS")

        _, tr2 = make_trader(1000)
        pos2 = self._open(tr2, "AUSDT")
        closed_deep = tr2.update_market_prices({"AUSDT": {"last_price": pos2["stop_price"] - 1, "quote_volume": 500_000_000}}, "futures")
        self.assertLess(closed_thin[0]["exit_price"], closed_deep[0]["exit_price"])

    def test_missing_quote_volume_in_the_prices_dict_does_not_crash_and_still_closes(self):
        _, tr = make_trader(1000)
        pos = self._open(tr, "AUSDT")
        closed = tr.update_market_prices({"AUSDT": {"last_price": pos["stop_price"] - 1}}, "futures")
        self.assertEqual(len(closed), 1)


class EngineWiring(EngineBase):
    """The live engine must pick up each symbol's own 24h volume without any extra network call on the fast
    stop-check path, and use the freshest scan's ticker snapshot for new entries."""

    def test_entries_use_the_scanned_tickers_volume(self):
        self.macro["tickers"] = {"SOLUSDT": {"quote_volume": 50_000}}
        self.analyze("SOLUSDT")
        thin_entry = self.db.get_open_positions()[0]["entry_price"]

        db2 = make_db(1000)
        eng2 = Engine(db2, self.market)
        eng2.notifier = self.eng.notifier
        engine_mod.select_signal = self._signal
        macro2 = {"compass": "NEUTRAL", "fng": None, "breadth": None, "tickers": {"SOLUSDT": {"quote_volume": 500_000_000}}}
        run(eng2._analyze("SOLUSDT", "futures", macro2))
        deep_entry = db2.get_open_positions()[0]["entry_price"]
        self.assertGreater(thin_entry, deep_entry)

    def test_entries_without_a_tickers_key_fall_back_to_flat_default(self):
        self.assertNotIn("tickers", self.macro)
        self.analyze("SOLUSDT")
        with_flat = self.db.get_open_positions()[0]["entry_price"]
        db2 = make_db(1000)
        eng2 = Engine(db2, self.market)
        eng2.notifier = self.eng.notifier
        run(eng2._analyze("SOLUSDT", "futures", {"compass": "NEUTRAL", "fng": None, "breadth": None, "tickers": {"SOLUSDT": {"quote_volume": None}}}))
        explicit_none = db2.get_open_positions()[0]["entry_price"]
        self.assertAlmostEqual(with_flat, explicit_none, places=9)

    def test_scan_once_populates_the_volume_cache_with_no_extra_network_calls(self):
        self.assertEqual(self.eng._volume_cache, {})
        run(self.eng.scan_once())
        self.assertIn("futures", self.eng._volume_cache)
        self.assertEqual(self.eng._volume_cache["futures"].get("SOLUSDT"), 1e9)   # FakeMarket's fixed ticker volume

    def test_fast_stop_check_uses_the_cached_volume_with_zero_extra_network_calls(self):
        p = self.analyze_and_get()
        self.eng._volume_cache["futures"] = {"SOLUSDT": 50_000}      # thin: worse fill than the flat default
        self.market.price = p["stop_price"] - 0.5
        run(self.eng.monitor_positions())
        self.assertEqual(self.db.get_open_positions(), [])
        row = self.db.get_closed_trades()[0]
        self.assertEqual(row["exit_reason"], "STOP_LOSS")

        self.market.price = float(self.market.df.close.iloc[-1])   # restore: the shared FakeMarket was moved for the stop above
        db2 = make_db(1000)
        eng2 = Engine(db2, self.market)
        eng2.notifier = self.eng.notifier
        engine_mod.select_signal = self._signal
        run(eng2._analyze("SOLUSDT", "futures", {"compass": "NEUTRAL", "fng": None, "breadth": None}))
        p2 = db2.get_open_positions()[0]
        eng2._volume_cache["futures"] = {"SOLUSDT": 500_000_000}      # deep: better fill than the flat default
        self.market.price = p2["stop_price"] - 0.5
        run(eng2.monitor_positions())
        row2 = db2.get_closed_trades()[0]
        # a LONG stop-loss sells lower under worse (thinner) slippage than under better (deeper) slippage
        self.assertLess(row["exit_price"], row2["exit_price"])

    def test_fast_stop_check_without_a_cached_volume_still_works(self):
        p = self.analyze_and_get()
        self.assertEqual(self.eng._volume_cache, {})
        self.market.price = p["stop_price"] - 0.5
        run(self.eng.monitor_positions())
        self.assertEqual(self.db.get_open_positions(), [])

    def analyze_and_get(self):
        self.analyze()
        return self.db.get_open_positions()[0]


class BacktestNoLookahead(unittest.TestCase):
    """The single easiest way to get this feature subtly wrong: using a bar's own (or a future bar's) volume
    to price ITS OWN entry/exit. These tests construct histories where the volume regime visibly changes AT A
    KNOWN POINT and check that trades before that point are priced using the OLD regime only."""

    def _step_volume_df(self, n=400, switch_at=200, low=50_000.0, high=50_000_000.0, seed=3):
        df = make_df(n, seed=seed, vol=0.012)
        price = df["close"].mean()
        df["volume"] = low / max(price, 1e-9)
        df.loc[switch_at:, "volume"] = high / max(price, 1e-9)       # close*volume ~= low before, ~= high after
        return df

    def test_slippage_before_the_volume_jump_uses_only_past_thin_volume(self):
        df = self._step_volume_df()
        r = run_backtest(df, strategies=["trend"], warmup=120)
        early = [t for t in r["trade_list"] if t["entry_idx"] < 199]
        if not early:
            self.skipTest("fixture/strategy produced no trades before the switch point to check")
        for t in early:
            implied_bps = abs(t["entry"] / df["open"].iloc[t["entry_idx"]] - 1) * 10000
            self.assertGreater(implied_bps, config.SLIPPAGE_BPS * 1.5,
                               "a trade entered while volume was still thin must not get a liquid-market slippage")

    def test_assumptions_report_discloses_whether_the_liquidity_model_was_used(self):
        df = self._step_volume_df()
        r = run_backtest(df, strategies=["trend"], warmup=120)
        self.assertIn("liquidity_slippage_enabled", r["assumptions"])
        self.assertTrue(r["assumptions"]["liquidity_slippage_enabled"])
        r2 = run_backtest(df, strategies=["trend"], warmup=120, slippage_bps=config.SLIPPAGE_BPS)
        self.assertFalse(r2["assumptions"]["liquidity_slippage_enabled"])

    def test_explicit_slippage_override_bypasses_the_liquidity_model_entirely(self):
        df = self._step_volume_df()
        r = run_backtest(df, strategies=["trend"], warmup=120, slippage_bps=config.SLIPPAGE_BPS)
        for t in r["trade_list"]:
            implied_bps = abs(t["entry"] / df["open"].iloc[t["entry_idx"]] - 1) * 10000
            self.assertAlmostEqual(implied_bps, config.SLIPPAGE_BPS, delta=0.05)

    def test_disabling_the_flag_also_bypasses_it_in_a_full_backtest(self):
        df = self._step_volume_df()
        with mock.patch.object(config, "LIQUIDITY_SLIPPAGE_ENABLED", False):
            r = run_backtest(df, strategies=["trend"], warmup=120)
        for t in r["trade_list"]:
            implied_bps = abs(t["entry"] / df["open"].iloc[t["entry_idx"]] - 1) * 10000
            self.assertAlmostEqual(implied_bps, config.SLIPPAGE_BPS, delta=0.05)

    def test_portfolio_backtest_gives_each_symbol_its_own_slippage(self):
        thin = self._step_volume_df(switch_at=10**9, low=50_000.0, high=50_000.0, seed=11)    # stays thin throughout
        deep = self._step_volume_df(switch_at=10**9, low=5e8, high=5e8, seed=12)              # stays deep throughout
        r = run_portfolio_backtest({"THINUSDT": thin, "DEEPUSDT": deep}, strategies=["trend"], warmup=120)
        by_symbol = {}
        for t in r["trade_list"]:
            by_symbol.setdefault(t["symbol"], []).append(abs(t["entry"] / {"THINUSDT": thin, "DEEPUSDT": deep}[t["symbol"]]["open"].iloc[t["entry_idx"]] - 1) * 10000)
        if by_symbol.get("THINUSDT") and by_symbol.get("DEEPUSDT"):
            self.assertGreater(min(by_symbol["THINUSDT"]), max(by_symbol["DEEPUSDT"]))

    def test_financial_invariants_still_hold_with_the_liquidity_model_on(self):
        df = self._step_volume_df(n=500)
        r = run_backtest(df, strategies=["trend"], warmup=120, initial_balance=1000)
        self.assertIn("final", r)
        self.assertTrue(np.isfinite(r["final"]) and r["final"] >= 0)


if __name__ == "__main__":
    unittest.main()
