"""Unit and ledger-parity tests for V2 Challenger Strategy (ADR-0007)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import polars as pl
import pytest
from ta_core.enums import Arm, Regime
from ta_ledger.rebuild import rebuild_from_ledger
from ta_ledger.risk import DEFAULT, Portfolio
from ta_quant.challenger import (
    monthly_rebalance_dates,
    run_backtest_v2,
    score_universe_v2,
    screen_session_v2,
)
from ta_quant.regime import EntryBlock
from ta_quant.weights import load_challenger_weights


def test_monthly_rebalance_dates_selects_first_session_per_month() -> None:
    sessions = [
        date(2026, 1, 5),
        date(2026, 1, 6),
        date(2026, 2, 2),
        date(2026, 2, 3),
        date(2026, 3, 1),
    ]
    assert monthly_rebalance_dates(sessions) == {
        date(2026, 1, 5),
        date(2026, 2, 2),
        date(2026, 3, 1),
    }
    assert monthly_rebalance_dates([]) == set()


def test_score_universe_v2_filters_and_ranks_sortino_momentum() -> None:
    w = load_challenger_weights()
    df = pl.DataFrame([
        {
            "symbol": "SMOOTH", "d": date(2026, 1, 5), "close": 1500.0,
            "series": "EQ", "adtv_20": 8e7, "adtv_126": 8e7, "n_trades": 20_000,
            "bars_seen": 260, "mom_12_1": 0.30, "ret_126d": 0.22,
            "dvol_252": 0.11, "dist_52w_high": -0.02, "company_name": "Smooth Ltd",
        },
        {
            "symbol": "NOISY", "d": date(2026, 1, 5), "close": 1500.0,
            "series": "EQ", "adtv_20": 8e7, "adtv_126": 8e7, "n_trades": 20_000,
            "bars_seen": 260, "mom_12_1": 0.15, "ret_126d": 0.10,
            "dvol_252": 0.35, "dist_52w_high": -0.15, "company_name": "Noisy Ltd",
        },
        {
            "symbol": "PENNY", "d": date(2026, 1, 5), "close": 12.0,
            "series": "EQ", "adtv_20": 8e7, "adtv_126": 8e7, "n_trades": 20_000,
            "bars_seen": 260, "mom_12_1": 0.50, "ret_126d": 0.40,
            "dvol_252": 0.10, "dist_52w_high": -0.01, "company_name": "Penny Ltd",
        },
    ])
    scored = score_universe_v2(df, tradeable={"SMOOTH", "NOISY", "PENNY"}, cfg=DEFAULT, weights=w)
    assert scored["symbol"].to_list() == ["SMOOTH", "NOISY"]
    assert scored["rank"].to_list() == [1, 2]


def test_screen_session_v2_watch_cards_carry_zero_size() -> None:
    w = load_challenger_weights()
    day_panel = pl.DataFrame([{
        "symbol": "INFY", "d": date(2026, 1, 5), "close": 1500.0,
        "sma50": 1400.0, "sma200": 1300.0, "atr14": 25.0,
        "series": "EQ", "adtv_20": 9e7, "adtv_126": 9e7, "n_trades": 25_000,
        "bars_seen": 300, "mom_12_1": 0.25, "ret_126d": 0.18,
        "dvol_252": 0.14, "dist_52w_high": -0.02,
        "industry": "Information Technology", "company_name": "Infosys",
    }])
    pf = Portfolio(equity=500_000.0, cash=500_000.0, watermark=500_000.0)
    recs = screen_session_v2(
        day_panel, d=date(2026, 1, 5), portfolio=pf,
        is_rebalance_day=True, entries_blocked=True, block_note="forced bear", weights=w,
    )
    assert recs.height == 1
    row = recs.row(0, named=True)
    assert row["action"] == "WATCH"
    assert row["qty"] == 0 and row["notional"] == 0.0
    assert "ENTRY-BLOCK" in row["barrier_reason"]


def test_run_backtest_v2_ledger_rebuild_parity_and_entry_block() -> None:
    """Invariant P-01 & P-03: v2 backtest rebuilds identically from hash-chained ledger."""
    dates: list[date] = []
    cur = date(2026, 1, 1)
    while len(dates) < 55:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += timedelta(days=1)

    rows = []
    for sym, mult in (("INFY", 1.004), ("TCS", 1.003), ("RELIANCE", 1.002)):
        px = 500.0
        for d in dates:
            px = round(px * mult, 2)
            rows.append({
                "symbol": sym, "d": d,
                "open": round(px * 0.998, 2), "high": round(px * 1.01, 2),
                "low": round(px * 0.99, 2), "close": px,
                "volume": 500_000, "turnover": 500_000.0 * px,
                "n_trades": 15_000, "series": "EQ",
            })
    bars = pl.DataFrame(rows)
    members = pl.DataFrame([
        {"symbol": "INFY", "industry": "Information Technology", "company_name": "Infosys", "index_name": "NIFTY500"},
        {"symbol": "TCS", "industry": "Information Technology", "company_name": "TCS", "index_name": "NIFTY500"},
        {"symbol": "RELIANCE", "industry": "Oil Gas & Consumable Fuels", "company_name": "Reliance", "index_name": "NIFTY500"},
    ])
    cfg = replace(DEFAULT, min_listed_sessions=15, min_adtv_rupees=1e6, min_trades_per_day=100)

    # 1. Blocked run places 0 trades
    all_block = EntryBlock("BREADTH", frozenset(Regime), "block all regimes")
    blocked = run_backtest_v2(bars, members, cfg=cfg, warmup_sessions=25, entry_block=all_block, use_pit_liquidity=False)
    assert len(blocked.outcomes) == 0
    assert blocked.final_equity == pytest.approx(500_000.0)

    # 2. Active run satisfies full hash-chain verification + rebuild_from_ledger parity + no duplicate lots
    res = run_backtest_v2(bars, members, cfg=cfg, warmup_sessions=25, use_pit_liquidity=False)
    proj = rebuild_from_ledger(res.events, initial_equity=500_000.0, arm=Arm.DETERMINISTIC.value)
    assert res.final_equity == pytest.approx(proj.portfolio.equity, abs=1e-6)
    assert res.outcomes == proj.outcomes
    assert len(res.regimes) == len(res.equity_curve)
    for ev in res.events:
        if ev.kind.value == "EQUITY_MARKED":
            open_syms = [lot["symbol"] for lot in ev.payload["open_lots"]]
            assert len(open_syms) == len(set(open_syms))


def _held_panel(**over: object) -> pl.DataFrame:
    row = {
        "symbol": "HELD", "d": date(2026, 1, 20), "close": 2338.0, "low": 2214.8,
        "sma50": 2200.0, "sma200": 2000.0, "atr14": 40.0, "ret_z_20": 0.0,
        "series": "EQ", "adtv_20": 9e7, "adtv_126": 9e7, "n_trades": 25_000,
        "bars_seen": 300, "mom_12_1": 0.25, "ret_126d": 0.18,
        "dvol_252": 0.14, "dist_52w_high": -0.02,
        "industry": "Healthcare", "company_name": "Held Ltd",
    }
    row.update(over)
    return pl.DataFrame([row])


def _held_portfolio(*, entry: float, stop: float, horizon: str) -> Portfolio:
    from ta_ledger.risk import Position
    pos = Position(
        symbol="HELD", industry="Healthcare", qty=21, entry=entry, last=entry,
        stop=stop, opened=date(2026, 1, 15), target=entry * 5.0, horizon=horizon,
    )
    return Portfolio(equity=500_000.0, cash=450_000.0, positions=(pos,), watermark=500_000.0)


def test_screen_session_v2_sells_when_intraday_low_breaches_stop_despite_close_above() -> None:
    """The card must agree with the paper book, which fills stops on the low (I-14)."""
    recs = screen_session_v2(
        _held_panel(), d=date(2026, 1, 20),
        portfolio=_held_portfolio(entry=2424.0, stop=2249.16, horizon="POSITIONAL"),
        is_rebalance_day=False, weights=load_challenger_weights(),
    )
    row = recs.filter(pl.col("symbol") == "HELD").row(0, named=True)
    assert row["action"] == "SELL"
    assert row["afford_note"].startswith("STOP_DISCIPLINE")


def test_screen_session_v2_swing_profit_take_is_not_called_target_reached() -> None:
    recs = screen_session_v2(
        _held_panel(close=450.6, low=429.9, sma50=420.0, sma200=400.0, ret_z_20=0.9),
        d=date(2026, 1, 20),
        portfolio=_held_portfolio(entry=426.8, stop=400.95, horizon="SWING"),
        is_rebalance_day=False, weights=load_challenger_weights(),
    )
    row = recs.filter(pl.col("symbol") == "HELD").row(0, named=True)
    assert row["action"] == "SELL"
    assert row["afford_note"].startswith("PROFIT_TAKE")


def test_screen_session_v2_shifts_from_200dma_to_50dma_and_20dma_after_targets() -> None:
    """Early trade ignores a 50-DMA dip while above 200-DMA; post-Target-1 (+27%)
    sells on a 50-DMA break; climax (+60%) sells on a 20-DMA break. DMA exits are
    rebalance decisions, as in the backtest (see test_live_v2_parity)."""
    w = load_challenger_weights()
    # 1. Early (+10% gain, entry=1000, close=1100 < sma50=1120, but > sma200=950) -> HOLD
    early = screen_session_v2(
        _held_panel(close=1100.0, high=1110.0, low=1080.0, sma20=1130.0, sma50=1120.0, sma200=950.0),
        d=date(2026, 1, 20),
        portfolio=_held_portfolio(entry=1000.0, stop=900.0, horizon="POSITIONAL"),
        is_rebalance_day=False, weights=w,
    ).row(0, named=True)
    assert early["action"] == "HOLD"

    # 2. Post-Target-1 (entry=1000, stop already ratcheted to 1120 after +27% move; close=1220 < sma50=1240, > sma200=1020) -> SELL on 50-DMA
    stage2 = screen_session_v2(
        _held_panel(close=1220.0, high=1235.0, low=1210.0, sma20=1250.0, sma50=1240.0, sma200=1020.0),
        d=date(2026, 1, 20),
        portfolio=_held_portfolio(entry=1000.0, stop=1120.0, horizon="POSITIONAL"),
        is_rebalance_day=True, weights=w,
    ).row(0, named=True)
    assert stage2["action"] == "SELL"
    assert "50-DMA" in stage2["afford_note"]

    # 3. Climax (+60% -> close=1620 < sma20=1650, > sma50=1500, > sma200=1200) -> SELL on 20-DMA
    stage3 = screen_session_v2(
        _held_panel(close=1620.0, high=1640.0, low=1600.0, sma20=1650.0, sma50=1500.0, sma200=1200.0),
        d=date(2026, 1, 20),
        portfolio=_held_portfolio(entry=1000.0, stop=1410.0, horizon="POSITIONAL"),
        is_rebalance_day=True, weights=w,
    ).row(0, named=True)
    assert stage3["action"] == "SELL"
    assert "20-DMA" in stage3["afford_note"]
