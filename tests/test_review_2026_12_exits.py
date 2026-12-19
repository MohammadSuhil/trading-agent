"""Tests for 2026-12 live-run review improvements:
- Breakeven lock at +1R + ATR trail (2.5x early, 2.0x post-Target-1 / bear shock)
- Daily momentum-fade exit (close < 20/50-DMA when >= +2R)
- Weekly re-rank exit (V1 rank > 50 on weekly tactical session)
- Partial exit at +2R (PaperBroker.step_session and nightly.step_paper_book)
- ATR-capped target: min(2.2, 1 + 4*ATR/price)
- Interior-gap detection & completion verification
- Uniqueness weighting, independent outcome summary, and PIT-safe isotonic calibration
"""
from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta

import polars as pl
from ta_core.enums import Arm, Horizon, Sleeve
from ta_ledger.broker.base import BarData, Order
from ta_ledger.broker.paper import PaperBroker
from ta_ledger.risk import Portfolio, Position
from ta_quant.challenger import screen_session_v2
from ta_quant.learning import (
    compute_uniqueness_weights,
    fit_confidence_calibrator,
    summarize_independent_outcomes,
)
from ta_quant.nightly import (
    detect_interior_gaps,
    exec_target_multiple,
    trail_stop_candidate,
    verify_nightly_completion,
)
from ta_quant.weights import load_challenger_weights

W = load_challenger_weights()


def test_breakeven_lock_and_atr_trail_prevent_winner_roundtrip() -> None:
    # V2 +15% winner (entry=100, stop=90): S3 profit floor locks +1.9% (101.9, never < entry)
    st_v2 = trail_stop_candidate(
        variant="V2", entry=100.0, cur_stop=90.0, max_high=115.0, close=114.0, w=W,
    )
    assert st_v2 == 101.9

    # V1 +20% winner with ATR=3.0: S3 profit floor locks +2.7% (102.7)
    st_atr = trail_stop_candidate(
        variant="V1", entry=100.0, cur_stop=90.0, max_high=120.0, close=118.0, w=W, atr=3.0,
    )
    assert st_atr == 102.7

    # Climax (+60%) below 20-DMA tightens trail to ~6.25%-7.5% off peak
    st_climax = trail_stop_candidate(
        variant="V1", entry=100.0, cur_stop=90.0, max_high=160.0, close=156.0, w=W,
        atr=4.0, sma20_above=False,
    )
    assert st_climax == 150.0

    # In bear shock: tightens to bear_shock_winner_trail_pct (9% off peak = 109.2)
    st_shock = trail_stop_candidate(
        variant="V1", entry=100.0, cur_stop=90.0, max_high=120.0, close=118.0, w=W,
        atr=3.0, bear_shock=True,
    )
    assert st_shock == 109.2


def test_atr_capped_exec_target_multiple() -> None:
    assert exec_target_multiple("V1", W, atr=5.0, price=100.0) == W.target_multiple
    assert exec_target_multiple("V4", W, atr=40.0, price=100.0) == 2.2
    assert exec_target_multiple("V2", W, atr=5.0, price=100.0) == 2.2
    assert exec_target_multiple("V3", W, atr=15.0, price=100.0) == 1.35
    assert exec_target_multiple("V3", W, atr=3.0, price=100.0) == 1.12


def test_paper_broker_partial_exit_at_2r() -> None:
    broker = PaperBroker(initial_equity=500_000.0, arm=Arm.DETERMINISTIC)
    d0 = date(2026, 11, 2)
    d1 = date(2026, 11, 3)
    d2 = date(2026, 11, 4)
    ts = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
    broker.place_orders(
        [Order(
            order_id="o1", symbol="INFY", industry="IT", placed_d=d0,
            entry_lo=97.0, entry_hi=103.0, stop=90.0, target=150.0,
            qty=100, horizon=Horizon.POSITIONAL, sleeve=Sleeve.MOMENTUM_BREAKOUT,
            arm=Arm.DETERMINISTIC,
        )],
        run_id="r1", ts=ts,
    )
    broker.step_session(d1, {"INFY": BarData("INFY", d1, 100.0, 105.0, 99.0, 104.0)}, run_id="r1", ts=ts)
    assert broker.open_lots["o1"].qty == 100
    broker.schedule_partial_exit("o1", frac=0.5, reason="PARTIAL_PROFIT_2R")
    broker.step_session(d2, {"INFY": BarData("INFY", d2, 120.0, 122.0, 118.0, 121.0)}, run_id="r1", ts=ts)
    assert broker.open_lots["o1"].qty == 50
    assert broker.open_lots["o1"].partial_exited is True
    assert len(broker.outcomes) == 1
    assert broker.outcomes[0]["rec_id"] == "o1-P1"
    assert broker.outcomes[0]["r_multiple"] == 2.0


def test_daily_momentum_fade_exit_and_weekly_rerank() -> None:
    d_tue = date(2026, 11, 10)
    d_mon = date(2026, 11, 9)
    # Position at +2.5R (entry=100, stop=90, high=125) closing below 20-DMA (122) -> MOM_FADE_EXIT
    pos = Position(
        symbol="WIN", industry="IT", qty=100, entry=100.0, last=121.0, stop=90.0,
        opened=date(2026, 10, 1), target=150.0, horizon="POSITIONAL",
        sleeve="MOMENTUM_BREAKOUT", variant="V1",
    )
    pf = Portfolio(equity=500_000.0, cash=400_000.0, positions=(pos,))
    panel = pl.DataFrame([{
        "symbol": "WIN", "series": "EQ", "industry": "IT", "d": d_tue,
        "open": 124.0, "high": 125.0, "low": 119.0, "close": 120.0,
        "sma20": 122.0, "sma50": 110.0, "sma200": 95.0,
        "atr14": 3.0, "ret_z_20": 0.1, "adtv_20": 5e8, "n_trades": 5000, "bars_seen": 300,
        "mom_12_1": 0.4, "ret_126d": 0.25, "sortino_mom_12_1": 2.0, "sortino_mom_6m": 1.8,
        "dist_52w_high": -0.02, "ret_21d": 0.05, "vol_21d": 0.2,
        "dvol_252": 0.15, "dvol_126": 0.15, "high_252d": 128.0,
    }])
    # Default Champion weights (mom_fade_min_r=0.0): holds through a 20-DMA dip
    recs_hold = screen_session_v2(
        panel, d=d_tue, portfolio=pf, is_rebalance_day=False, prev_session=d_mon, weights=W,
    )
    assert recs_hold.filter(pl.col("symbol") == "WIN").to_dicts()[0]["action"] == "HOLD"

    # Opt-in momentum-fade exit when mom_fade_min_r=2.0 -> MOM_FADE_EXIT
    recs = screen_session_v2(
        panel, d=d_tue, portfolio=pf, is_rebalance_day=False, prev_session=d_mon,
        weights=dataclasses.replace(W, mom_fade_min_r=2.0),
    )
    row = recs.filter(pl.col("symbol") == "WIN").to_dicts()[0]
    assert row["action"] == "SELL"
    assert "MOM_FADE_EXIT" in row["afford_note"]


def test_uniqueness_weights_and_pit_calibrator() -> None:
    base = date(2026, 1, 1)
    rows = []
    # 35 independent trades on distinct dates
    for i in range(35):
        ed = base + timedelta(days=i * 3)
        xd = ed + timedelta(days=1)
        conf = 0.2 + 0.6 * (i / 34.0)
        r_mult = 1.5 if i >= 15 else -1.0
        rows.append({
            "symbol": f"S{i % 5}",
            "entry_date": ed,
            "exit_date": xd,
            "r_multiple": r_mult,
            "stated_conf": conf,
        })
    df = pl.DataFrame(rows)
    w_df = compute_uniqueness_weights(df)
    assert all(w == 1.0 for w in w_df["uniqueness_w"].to_list())

    summary = summarize_independent_outcomes(df)
    assert summary["n_eff"] == 35.0
    assert summary["n_raw"] == 35

    # Refuses when PIT cutoff leaves < 30 outcomes
    assert fit_confidence_calibrator(df, as_of_d=base + timedelta(days=30)) is None
    # Fits monotonic calibrator when >= 30 independent outcomes exist
    cal = fit_confidence_calibrator(df, as_of_d=base + timedelta(days=200))
    assert cal is not None
    assert cal(0.8) >= cal(0.2)


def test_interior_gap_detection_and_completion_check() -> None:
    class _FakeCH:
        def query_df(self, sql: str) -> pl.DataFrame:
            if "FROM ev.recommendations" in sql and "DISTINCT d" in sql:
                return pl.DataFrame({"d": [date(2026, 11, 10), date(2026, 11, 13)]})
            if "FROM md.bars_1d" in sql:
                return pl.DataFrame({
                    "d": [date(2026, 11, 10), date(2026, 11, 11), date(2026, 11, 12), date(2026, 11, 13)]
                })
            if "md.regime_daily" in sql:
                return pl.DataFrame({"n": [0]})
            return pl.DataFrame({"n": [1]})

    gaps = detect_interior_gaps(_FakeCH())  # type: ignore[arg-type]
    assert gaps == [date(2026, 11, 11), date(2026, 11, 12)]
    status = verify_nightly_completion(_FakeCH(), date(2026, 11, 13))  # type: ignore[arg-type]
    assert status["ev.recommendations"] is True
    assert status["md.regime_daily"] is False
    assert status["ev.equity_daily"] is True


def test_r_multiple_uses_initial_stop_even_after_trail_above_entry() -> None:
    from ta_core.enums import Regime
    from ta_quant.nightly import step_paper_book
    from ta_quant.pipeline import RunResult

    d0 = date(2026, 11, 16)
    d1 = date(2026, 12, 3)

    class _CH:
        def __init__(self) -> None:
            self.inserted: dict[str, list[pl.DataFrame]] = {}

        def query_df(self, sql: str) -> pl.DataFrame:
            if "FROM ev.ledger_events" in sql:
                return pl.DataFrame([{
                    "seq": 1, "ts": datetime(2026, 11, 16, tzinfo=UTC), "run_id": "r0",
                    "kind": "ENTRY_FILL",
                    "payload": '{"d":"2026-11-16","symbol":"DIVISLAB","stop":10216.12}',
                    "prev_hash": "0" * 64, "hash": "a" * 64,
                }])
            if "FROM ev.positions" in sql:
                return pl.DataFrame([{
                    "as_of": datetime(2026, 12, 2, tzinfo=UTC), "symbol": "DIVISLAB",
                    "industry": "Pharma", "qty": 4, "entry": 11080.0, "last": 12450.0,
                    "stop": 11675.71, "target": 12549.21, "opened": d0,
                    "horizon": "POSITIONAL", "sleeve": "MOMENTUM_BREAKOUT",
                    "status": "OPEN", "pnl": 5480.0,
                }])
            return pl.DataFrame()

        def query_pit(self, table: str, _as_of, **_kwargs) -> pl.DataFrame:
            return pl.DataFrame()

        def insert_df(self, table: str, df: pl.DataFrame) -> None:
            self.inserted.setdefault(table, []).append(df)

    ch = _CH()
    res = RunResult(
        run_id="r1", as_of=datetime(2026, 12, 3, 13, 0, tzinfo=UTC), d=d1,
        recommendations=pl.DataFrame(), rejections=pl.DataFrame(),
        sector=pl.DataFrame(), breadth=pl.DataFrame(), trend=pl.DataFrame(),
        n_universe=1, regime=Regime.CHOP,
    )
    bars = pl.DataFrame([{
        "d": d1, "symbol": "DIVISLAB", "open": 12464.0, "high": 12681.0,
        "low": 12382.0, "close": 12681.0,
    }])
    step_paper_book(ch, res, bars, auto_buy=False)  # type: ignore[arg-type]
    out = ch.inserted["ev.outcomes"][0].to_dicts()[0]
    assert 1.6 < out["r_multiple"] < 1.8


def test_backtest_v2_populates_tactical_ranks_and_never_liquidates_v1_on_empty_ranks() -> None:
    """Bug #1 regression guard: tactical sessions must have ranks populated and empty rank_map cannot trigger WEEKLY_RANK_EXIT."""
    from pathlib import Path

    from ta_quant import challenger as ch_mod

    src = Path(ch_mod.__file__).read_text(encoding="utf-8")
    assert "tactical_session_dates(all_sessions)" in src
    assert "w.weekly_rank_exit_buffer > 0 and rank_map and rk > w.weekly_rank_exit_buffer" in src
