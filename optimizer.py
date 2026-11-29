"""Auto-Tune: grid search on the first part of the history, validated on the unseen last part.

Everything heavy runs in one worker thread. Experimental RSI/EMA values are applied through a
thread-local override, so the live engine never sees them during the search itself.

ADVISORY BY DEFAULT: run_auto_tune() only searches and reports a recommendation; it never touches the live
config unless the caller explicitly passes apply=True. The search uses a single symbol (BTCUSDT by default)
and a single validation split, so even a recommendation that clears every quality bar is one data point, not
proof it holds across the ~50 symbols the live engine actually trades. A human should look at the numbers
before committing the live bot to a single strategy. revert_auto_tune() undoes a previous apply.
"""
import asyncio
import logging

import config
from backtest import run_backtest
from indicators import param_override

# Snapshot of the configured defaults, taken once at import time (before anything can have applied an
# Auto-Tune result yet), so a later revert always restores what the operator actually configured.
_DEFAULT_STRATEGIES = config.STRATEGIES
_DEFAULT_RSI_PERIOD = config.RSI_PERIOD
_DEFAULT_EMA_FAST = config.EMA_FAST

log = logging.getLogger(__name__)

STRATEGIES_TO_TEST = ("trend", "mean_reversion", "breakout", "dip_buyer")
RSI_VALUES = (10, 14, 21, 28)
EMA_VALUES = (7, 9, 13, 21)
MIN_HISTORY = 700
VALIDATE_TOP = 3

_running = False


def _pf(report):
    value = report.get("profit_factor")
    return 5.0 if value is None else min(float(value), 5.0)


def _run(df, strat, rsi, ema):
    with param_override(rsi=rsi, ema_fast=ema):
        return run_backtest(df, [strat], "futures")


def _sweep(train_df, test_df):
    stats = {"tested": 0, "errors": 0, "no_trades": 0, "too_few_trades": 0, "poor_quality": 0,
             "failed_validation": 0}
    candidates = []
    last_error = ""
    for strat in STRATEGIES_TO_TEST:
        for rsi in RSI_VALUES:
            for ema in EMA_VALUES:
                stats["tested"] += 1
                try:
                    report = _run(train_df, strat, rsi, ema)
                except Exception as exc:
                    stats["errors"] += 1
                    last_error = "%s: %s" % (type(exc).__name__, exc)
                    log.warning("Auto-Tune backtest failed (%s RSI=%s EMA=%s): %s", strat, rsi, ema, last_error)
                    continue
                trades = report.get("trades", 0)
                ret = report.get("return_pct", 0)
                dd = report.get("max_drawdown_pct", 0)
                pf = _pf(report)
                if trades < 1:
                    stats["no_trades"] += 1
                    continue
                if trades < config.AUTOTUNE_MIN_TRADES:
                    stats["too_few_trades"] += 1
                    continue
                if pf < config.AUTOTUNE_MIN_PROFIT_FACTOR or ret <= 0 or dd > config.AUTOTUNE_MAX_DRAWDOWN_PCT:
                    stats["poor_quality"] += 1
                    continue
                score = ret + pf * 10 + report.get("win_rate", 0) / 2 - dd * 0.5
                candidates.append((score, {"strategy": strat, "RSI": rsi, "EMA": ema}, report))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for score, params, train_report in candidates[:VALIDATE_TOP]:
        try:
            test_report = _run(test_df, params["strategy"], params["RSI"], params["EMA"])
        except Exception as exc:
            stats["errors"] += 1
            last_error = "%s: %s" % (type(exc).__name__, exc)
            continue
        if (test_report.get("trades", 0) >= config.AUTOTUNE_TEST_MIN_TRADES
                and test_report.get("return_pct", 0) > 0
                and _pf(test_report) >= config.AUTOTUNE_TEST_MIN_PROFIT_FACTOR):
            return {"params": params, "train": train_report, "test": test_report, "stats": stats}
        stats["failed_validation"] += 1
    return {"params": None, "stats": stats, "last_error": last_error, "candidates": len(candidates)}


async def run_auto_tune(db, market, symbol="BTCUSDT"):
    # `db` is accepted but unused: it is kept only so call sites (dashboard.py) do not need to change
    # between the old and new signature. It may be used later for per-run logging/audit if that is wanted.
    del db
    global _running
    if _running:
        return {"success": False, "error": "Auto-Tune is already running, please wait"}
    _running = True
    try:
        df = await market.fetch_history(symbol, "1h", "futures", config.BACKTEST_CANDLES)
        if df is None or df.empty:
            return {"success": False, "error": "No data"}
        if len(df) < MIN_HISTORY:
            return {"success": False, "error": "Not enough history (%d candles, need %d)" % (len(df), MIN_HISTORY)}

        cut = int(len(df) * (1.0 - config.AUTOTUNE_TEST_FRACTION))
        train_df = df.iloc[:cut].reset_index(drop=True)
        test_df = df.iloc[cut:].reset_index(drop=True)
        result = await asyncio.to_thread(_sweep, train_df, test_df)
    except Exception as exc:
        log.exception("Auto-Tune failed")
        return {"success": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    finally:
        _running = False

    stats = result["stats"]
    if not result["params"]:
        detail = ("tested %d: %d had no trades, %d had under %d trades, %d failed quality, "
                  "%d failed out-of-sample validation, %d errors") % (
            stats["tested"], stats["no_trades"], stats["too_few_trades"], config.AUTOTUNE_MIN_TRADES,
            stats["poor_quality"], stats["failed_validation"], stats["errors"])
        if result.get("last_error"):
            detail += " (last error: %s)" % result["last_error"][:80]
        log.warning("Auto-Tune found nothing: %s", detail)
        return {"success": False, "error": "No reliable combination found - " + detail, "diagnostics": stats}

    best = result["params"]
    test = result["test"]
    train = result["train"]
    log.info("Auto-Tune recommends (not applied yet): %s", best)
    note = ("Numbers are out-of-sample (unseen last %d%% of the history) for the best of %d tested combinations on "
            "%s only; selection among many candidates still carries multiple-testing risk, and one symbol is not "
            "evidence it holds on the others this bot trades, so treat it as a hint, not proof. "
            "Nothing has been changed yet: call apply_auto_tune() with these exact params to switch the live "
            "engine to them." % (int(config.AUTOTUNE_TEST_FRACTION * 100), stats["tested"], symbol))
    return {
        "success": True,
        "applied": False,
        "best_params": best,
        "return_pct": test.get("return_pct", 0),
        "win_rate": test.get("win_rate", 0),
        "trades": test.get("trades", 0),
        "train_return_pct": train.get("return_pct", 0),
        "train_trades": train.get("trades", 0),
        "note": note,
    }


def apply_auto_tune(db, strategy, rsi, ema):
    """Commits a recommendation the caller already has (normally run_auto_tune()'s own best_params, shown to and
    confirmed by a human) to the live engine. Takes the exact values rather than re-running the search, so what
    gets applied is exactly what was reviewed — a second search moments later could in principle land on a
    different combination. Persisted in the database so it survives a restart (see Engine.start())."""
    strategy = str(strategy).strip()
    if strategy not in STRATEGIES_TO_TEST:
        return {"success": False, "error": "Unknown strategy '%s'" % strategy}
    try:
        rsi, ema = int(rsi), int(ema)
    except (TypeError, ValueError):
        return {"success": False, "error": "RSI and EMA must be whole numbers"}
    if rsi not in RSI_VALUES or ema not in EMA_VALUES:
        return {"success": False, "error": "RSI/EMA must be one of the values Auto-Tune actually searches"}
    config.RSI_PERIOD = rsi
    config.EMA_FAST = ema
    config.STRATEGIES = (strategy,)
    db.set_state("auto_rsi", rsi)
    db.set_state("auto_ema", ema)
    db.set_state("auto_strategy", strategy)
    log.info("Auto-Tune applied: strategy=%s RSI=%s EMA=%s", strategy, rsi, ema)
    return {"success": True, "strategy": strategy, "rsi": rsi, "ema": ema}


def revert_auto_tune(db):
    """Undo a previously applied Auto-Tune result: restore the configured default RSI/EMA/strategy set and clear
    the saved state, so a restart no longer re-applies the old recommendation (see Engine.start())."""
    was_active = db.get_state("auto_strategy") is not None
    config.RSI_PERIOD = _DEFAULT_RSI_PERIOD
    config.EMA_FAST = _DEFAULT_EMA_FAST
    config.STRATEGIES = _DEFAULT_STRATEGIES
    for key in ("auto_rsi", "auto_ema", "auto_strategy"):
        db.delete_state(key)   # NOT set_state(key, None): that would store the literal string "None" (truthy)
    log.info("Auto-Tune reverted to defaults: RSI=%s EMA=%s STRATEGIES=%s", _DEFAULT_RSI_PERIOD, _DEFAULT_EMA_FAST, _DEFAULT_STRATEGIES)
    return {"success": True, "was_active": was_active, "strategies": list(_DEFAULT_STRATEGIES),
            "rsi": _DEFAULT_RSI_PERIOD, "ema": _DEFAULT_EMA_FAST}
