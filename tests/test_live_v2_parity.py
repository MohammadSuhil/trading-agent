"""Live `screen_session_v2` must apply the reference backtest's entry/exit-card rules.

`_run_metavoter_4tier_backtest` is the specification. Each test here pins one rule
where the live screener used to diverge from it: calendar cadence (V1 monthly,
tactical weekly, V3 every third week), per-variant notional floors, per-variant risk
caps, and variant-aware rebalance exits.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest
from ta_ledger.risk import Portfolio, Position
from ta_quant import challenger as ch
from ta_quant.challenger import screen_session_v2
from ta_quant.weights import load_challenger_weights

W = load_challenger_weights()

MON = date(2026, 11, 16)          # first session of ISO week; cadence_week_index % 3 == 1
PREV_FRI = date(2026, 11, 13)
WED = date(2026, 11, 18)          # mid-week, not tactical
PREV_TUE = date(2026, 11, 17)
V3_MON = date(2026, 11, 30)       # cadence_week_index % 3 == 0
V3_PREV = date(2026, 11, 27)


def _row(sym: str, d: date, **over: object) -> dict:
    """A liquid, strict-prod-eligible stage-2 name (V1-shaped and V2-shaped)."""
    row = {
        "symbol": sym, "d": d, "close": 1000.0, "high": 1010.0, "low": 990.0,
        "sma20": 980.0, "sma50": 950.0, "sma200": 850.0, "atr14": 20.0,
        "series": "EQ", "adtv_20": 9e8, "adtv_126": 9e8, "n_trades": 50_000,
        "bars_seen": 400, "mom_12_1": 0.40, "ret_126d": 0.25, "dvol_252": 0.15,
        "dist_52w_high": -0.02, "er_63": 0.40, "t_drift_63": 2.0, "ret_63d": 0.15,
        "realised_vol_63d": 0.20, "ret_z_20": 0.2, "close_in_range": 0.7,
        "up_down_vol_ratio_20": 1.0, "overnight_ret_21d": 0.0, "intraday_ret_21d": 0.0,
        "ret_1d": 0.005, "industry": "Information Technology", "company_name": sym,
    }
    row.update(over)
    return row


def _empty_pf(cash: float = 500_000.0) -> Portfolio:
    return Portfolio(equity=500_000.0, cash=cash, watermark=500_000.0)


def _screen(rows: list[dict], d: date, *, pf: Portfolio | None = None, rebal: bool, prev: date | None) -> pl.DataFrame:
    return screen_session_v2(
        pl.DataFrame(rows), d=d, portfolio=pf or _empty_pf(),
        is_rebalance_day=rebal, prev_session=prev, weights=W,
    )


def _card(recs: pl.DataFrame, sym: str) -> dict:
    return recs.filter(pl.col("symbol") == sym).row(0, named=True)


# --------------------------------------------------------------------------- cadence


def test_tactical_entries_only_on_first_session_of_the_week() -> None:
    """Backtest acts only on rebalance or tactical sessions; mid-week is WATCH only."""
    mon = _card(_screen([_row("AAA", MON)], MON, rebal=False, prev=PREV_FRI), "AAA")
    assert mon["action"] == "BUY" and mon["reasons"][1].startswith("V2_")

    wed = _card(_screen([_row("AAA", WED)], WED, rebal=False, prev=PREV_TUE), "AAA")
    assert wed["action"] == "WATCH"
    assert wed["qty"] == 0 and wed["notional"] == 0.0          # I-16: WATCH carries no size
    assert "not an entry session" in wed["afford_note"]


def test_v1_buys_only_on_the_monthly_rebalance() -> None:
    rebal = _card(_screen([_row("AAA", WED)], WED, rebal=True, prev=PREV_TUE), "AAA")
    assert rebal["action"] == "BUY" and "V1_SORTINO_MOM" in rebal["reasons"]
    # Same name on a tactical, non-rebalance Monday is never a V1 entry.
    mon = _card(_screen([_row("AAA", MON)], MON, rebal=False, prev=PREV_FRI), "AAA")
    assert "V1_SORTINO_MOM" not in mon["reasons"]


def _v3_row(sym: str, d: date) -> dict:
    # Oversold inside an uptrend; fails V2 (t_drift) and V5 (ret_1d <= 0).
    return _row(sym, d, ret_z_20=-1.4, t_drift_63=0.5, er_63=0.25, close_in_range=0.6,
                ret_1d=-0.01, sma50=1050.0)


def test_v3_enters_only_on_its_three_week_sub_cadence() -> None:
    assert ch.cadence_week_index(MON) % ch.V3_CADENCE_WEEKS != 0
    assert ch.cadence_week_index(V3_MON) % ch.V3_CADENCE_WEEKS == 0
    on = _card(_screen([_v3_row("MRV", V3_MON)], V3_MON, rebal=False, prev=V3_PREV), "MRV")
    assert on["action"] == "BUY" and "V3_OU_EQUILIBRIUM" in on["reasons"]
    off = _screen([_v3_row("MRV", MON)], MON, rebal=False, prev=PREV_FRI)
    assert off.is_empty() or "V3_OU_EQUILIBRIUM" not in _card(off, "MRV")["reasons"]


def test_missing_prev_session_counts_as_tactical_like_the_backtest_first_day() -> None:
    assert _card(_screen([_row("AAA", WED)], WED, rebal=False, prev=None), "AAA")["action"] == "BUY"


# ---------------------------------------------------------------- notional floors


def test_tactical_floor_is_20k_not_the_50k_cfg_floor() -> None:
    """Rs 23k deployable: V2 clears its Rs 20k floor, where cfg.min_notional (50k) refused."""
    pf = _empty_pf(cash=500_000.0 * 0.06 + 23_500.0)   # avail = cash - 6% cash floor
    card = _card(_screen([_row("AAA", MON)], MON, pf=pf, rebal=False, prev=PREV_FRI), "AAA")
    assert card["action"] == "BUY"
    assert ch.TACTICAL_MIN_NOTIONAL <= card["notional"] < 25_000.0


def test_v1_floor_is_25k_and_rejects_rather_than_rounding_up() -> None:
    """Same Rs 23k on a rebalance: the V1 lot is below its Rs 25k floor -> WATCH (I-11)."""
    pf = _empty_pf(cash=500_000.0 * 0.06 + 23_500.0)
    card = _card(_screen([_row("AAA", WED)], WED, pf=pf, rebal=True, prev=PREV_TUE), "AAA")
    assert card["action"] == "WATCH" and card["qty"] == 0
    assert "25,000 V1 floor" in card["afford_note"]


# -------------------------------------------------------------------- risk caps


def test_v1_risk_cap_is_0_98pct_of_equity() -> None:
    """NATR 4% -> 11.2% stop; 0.98% risk budget sizes the lot to ~Rs 43.75k, under the slot."""
    card = _card(_screen([_row("AAA", WED, atr14=40.0)], WED, rebal=True, prev=PREV_TUE), "AAA")
    assert card["action"] == "BUY"
    budget = ch.V1_MAX_TRADE_RISK_PCT * 500_000.0 / ch.v1_stop_pct(0.04)
    assert budget - 1000.0 < card["notional"] <= budget
    assert card["risk_rupees"] <= ch.V1_MAX_TRADE_RISK_PCT * 500_000.0 + 1.0


def test_shared_constants_carry_the_backtest_values() -> None:
    assert ch.V1_MAX_TRADE_RISK_PCT == 0.0098
    assert ch.TACTICAL_MAX_TRADE_RISK_PCT == 0.0075
    assert ch.min_entry_notional("V1") == 25_000.0
    assert ch.min_entry_notional("V4") == 20_000.0
    assert ch.max_slot_notional("V1", 100_000.0) == ch.V1_SLOT_NOTIONAL_FLOOR == 35_000.0


def test_backtest_and_live_no_longer_carry_their_own_sizing_literals() -> None:
    """Drift guard: the old hand-copied literals must not reappear in either path."""
    src = Path(ch.__file__).read_text()
    body = src.split("def screen_session_v2(", 1)[1].split("def _build_v2_panel(", 1)[0]
    bt = src.split("def _run_metavoter_4tier_backtest(", 1)[1].split("def run_backtest_v2(", 1)[0]
    for lit in ("0.0098", "0.0085", "0.0075", "20_000.0", "35_000.0", "* 1.02", "/ 1.02"):
        assert lit not in body, f"live screener re-hardcodes {lit}"
        assert lit not in bt, f"backtest re-hardcodes {lit}"


# ----------------------------------------------------------------- exit cards


def _held(sym: str, *, variant: str, sleeve: str = "", entry: float = 1000.0, stop: float = 900.0,
          horizon: str = "POSITIONAL", opened: date = date(2026, 10, 1)) -> Portfolio:
    pos = Position(symbol=sym, industry="Healthcare", qty=40, entry=entry, last=entry, stop=stop,
                   opened=opened, target=entry * 5.0, horizon=horizon, sleeve=sleeve, variant=variant)
    return Portfolio(equity=500_000.0, cash=450_000.0, positions=(pos,), watermark=500_000.0)


def test_v1_rank_buffer_exit_on_rebalance_only() -> None:
    row = _row("HELD", WED, n_trades=0)   # unscoreable -> no rank -> outside the buffer
    sell = _card(_screen([row], WED, pf=_held("HELD", variant="V1"), rebal=True, prev=PREV_TUE), "HELD")
    assert sell["action"] == "SELL" and "RANK_BUFFER_EXIT" in sell["afford_note"]
    assert sell["afford_note"].startswith("ROTATE")       # nightly maps ROTATE -> barrier_hit
    hold = _card(_screen([row], WED, pf=_held("HELD", variant="V1"), rebal=False, prev=PREV_TUE), "HELD")
    assert hold["action"] == "HOLD"


def test_v1_dma_break_is_a_rebalance_decision() -> None:
    row = _row("HELD", WED, close=840.0, low=835.0, high=850.0)   # below 200-DMA (850)
    pf = _held("HELD", variant="V1", stop=780.0)
    assert _card(_screen([row], WED, pf=pf, rebal=False, prev=PREV_TUE), "HELD")["action"] == "HOLD"
    sell = _card(_screen([row], WED, pf=pf, rebal=True, prev=PREV_TUE), "HELD")
    assert sell["action"] == "SELL" and "SMA200_BREAK" in sell["afford_note"]


@pytest.mark.parametrize("variant,sleeve", [("V4", "SECTOR_ROTATION"), ("", "SECTOR_ROTATION"), ("V2", "")])
def test_v24_trend_break_below_50dma_under_entry(variant: str, sleeve: str) -> None:
    """Above 200-DMA but below 50-DMA and under entry: V2/V4 exit; a V1 lot would hold."""
    row = _row("HELD", WED, close=930.0, low=925.0, high=940.0)   # sma50 950, sma200 850
    pf = _held("HELD", variant=variant, sleeve=sleeve, stop=860.0)
    sell = _card(_screen([row], WED, pf=pf, rebal=True, prev=PREV_TUE), "HELD")
    assert sell["action"] == "SELL" and "V24_TREND_BREAK" in sell["afford_note"]
    assert _card(_screen([row], WED, pf=pf, rebal=False, prev=PREV_TUE), "HELD")["action"] == "HOLD"


def test_v3_ou_exit_needs_the_ou_stat_and_four_sessions() -> None:
    pf = _held("HELD", variant="V3", sleeve="MEAN_REVERSION", horizon="SWING",
               stop=940.0, opened=date(2026, 11, 11))
    row = _row("HELD", WED, ou_s=0.6, close=1005.0, low=1000.0)
    sell = _card(_screen([row], WED, pf=pf, rebal=False, prev=PREV_TUE), "HELD")
    assert sell["action"] == "SELL" and sell["afford_note"].startswith("OU_EXIT")
    # Opened yesterday: under OU_EXIT_MIN_SESSIONS -> hold.
    young = _held("HELD", variant="V3", sleeve="MEAN_REVERSION", horizon="SWING",
                  stop=940.0, opened=PREV_TUE)
    assert _card(_screen([row], WED, pf=young, rebal=False, prev=PREV_TUE), "HELD")["action"] == "HOLD"


def test_sell_and_hold_cards_only_for_owned_names() -> None:
    """I-16 across a mixed session: candidates are BUY/WATCH, only the held name SELL/HOLD."""
    rows = [_row("HELD", WED, n_trades=0), _row("AAA", WED), _row("BBB", WED, industry="Energy")]
    recs = _screen(rows, WED, pf=_held("HELD", variant="V1"), rebal=True, prev=PREV_TUE)
    owned = {"HELD"}
    for r in recs.iter_rows(named=True):
        if r["action"] in ("SELL", "HOLD"):
            assert r["symbol"] in owned
        else:
            assert r["symbol"] not in owned
