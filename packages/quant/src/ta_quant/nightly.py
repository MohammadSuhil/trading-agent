"""Database I/O for the nightly run. The pipeline itself stays pure.

Separated on purpose: `pipeline.run_nightly` takes frames and returns frames,
so it is testable without a database, and every read here goes through the PIT
guard with an explicit as-of rather than `now()`.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import polars as pl
from ta_core.asof import AsOf, build_pit_query
from ta_core.costs import compute_costs
from ta_core.enums import Arm, ProductType
from ta_core.timefmt import IST
from ta_datafeed.adjust import apply_adjustments, infer_corporate_actions
from ta_datafeed.sources.surveillance import load_surveillance_symbols
from ta_datafeed.store import GuardedClient
from ta_ledger.broker.paper import stop_exit_price
from ta_ledger.events import GENESIS_HASH, EventKind, LedgerEvent, events_to_df
from ta_ledger.risk import (
    DEFAULT,
    TIERED_DEFAULT,
    Portfolio,
    Position,
)

from .challenger import (
    ENTRY_CASH_BUFFER,
    TACTICAL_VARIANTS,
    min_entry_notional,
    runner_stage_rules,
    variant_of,
)
from .features_store import materialize_features_1d
from .learning import (
    compute_uniqueness_weights,
    fit_confidence_calibrator,
    sync_benchmark_1d,
    update_attribution_and_posteriors,
)
from .pipeline import RunResult, build_panel, run_nightly
from .regime import MacroRegime, classify_macro_regime_panel
from .strategies import run_parallel_research_strategies
from .weights import ChallengerWeights, load_challenger_weights

log = logging.getLogger(__name__)

__all__ = [
    "as_of_for",
    "current_portfolio",
    "detect_interior_gaps",
    "execute_backtest",
    "execute_nightly",
    "latest_session",
    "load_panel_inputs",
    "persist",
    "resolve_past_recommendations",
    "step_paper_book",
    "verify_nightly_completion",
]

#: The bhavcopy lands ~18:30 IST. Any as-of earlier than this on the same day
#: cannot legitimately see that day's bar.
PUBLISH_IST = time(18, 30)

#: How much history the factor stack needs before its longest window (252)
#: produces anything. Two years of sessions comfortably covers it.
LOOKBACK_SESSIONS = 420


def as_of_for(d: date) -> AsOf:
    """The decision instant for a REPLAY of session `d`: 18:30 IST, in UTC.

    >>> as_of_for(date(2026, 10, 30)).sql()
    "'2026-10-30 13:00:00'"

    Note what this is NOT. For a live run the decision instant is *now*, not
    the session's publish time: deciding on Monday evening from Friday's close
    legitimately sees everything learned over the weekend, including an index
    membership snapshot taken this morning. Conflating the two was the first
    bug this separation caught -- a live run found zero index members, because
    today's snapshot is correctly invisible to Friday's as-of.
    """
    return AsOf(datetime.combine(d, PUBLISH_IST, tzinfo=IST).astimezone(UTC))


def latest_session(ch: GuardedClient) -> date:
    """Most recent session present in the store."""
    df = ch.query_df("SELECT max(d) AS d FROM md.bars_1d WHERE knowledge_time <= '2099-01-01 00:00:00'")
    if not df.height or df["d"][0] is None or df["d"][0] <= date(1970, 1, 2):
        raise RuntimeError("no market data ingested in md.bars_1d")
    return df["d"][0]


def anchor_load_start(start: date) -> date:
    """Floor the first loaded bar to the first day of its calendar quarter.

    A "last N sessions" load slides its first bar forward one session per day. Some
    state is seeded from that first bar -- Wilder ATR, 200/252-row rolling windows of
    thinly traded names, the barrier path library, breadth -- and the portfolio
    path amplifies those tiny seed differences: on 2026-11-17 data, lookback 1569 vs
    1570 (same backtest window) returned +188.7% vs +215.8%. Anchoring the seed to
    the quarter makes every run within a quarter share it bit-for-bit, so results
    move only when the backtest window itself moves. It only ever loads *more*
    history, never less.

    >>> from datetime import date
    >>> anchor_load_start(date(2020, 7, 24)), anchor_load_start(date(2020, 9, 30))
    (datetime.date(2020, 7, 1), datetime.date(2020, 7, 1))
    """
    return date(start.year, 3 * ((start.month - 1) // 3) + 1, 1)


def load_panel_inputs(
    ch: GuardedClient, d: date, *, a: AsOf, lookback: int = LOOKBACK_SESSIONS
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Bars and dated index membership, both PIT-bounded at `a`.

    `d` bounds the BAR DATE; `a` bounds what was KNOWABLE. They are different
    axes and the plan is emphatic about it: knowledge_time != event date.
    """
    start = ch.query_df(
        f"SELECT min(d) AS d FROM (SELECT DISTINCT d FROM md.bars_1d "
        f"WHERE knowledge_time <= {a.sql()} ORDER BY d DESC LIMIT {lookback})",
        a,
    )["d"][0]
    start = anchor_load_start(start)

    bars = ch.query_pit(
        "md.bars_1d", a,
        columns="d, symbol, series, open, high, low, close, prev_close, "
                "volume, turnover, n_trades",
        where=f"d >= '{start}' AND d <= '{d}'",
        order_by="symbol, d",
    )
    # ReplacingMergeTree collapses duplicates only on a background merge whose
    # timing is not guaranteed, so re-ingesting a session leaves two rows for
    # (symbol, d) until then. That is not a cosmetic problem here: a duplicated
    # bar shifts every trailing window by one, so SMA20 silently becomes a
    # 20-row average of 19 distinct sessions and the whole factor stack is
    # quietly wrong. Dedupe on read rather than trusting the engine's timing.
    before = bars.height
    bars = bars.unique(subset=["symbol", "d"], keep="last").sort(["symbol", "d"])
    if bars.height != before:
        log.warning("dropped %d duplicate bar rows (unmerged ReplacingMergeTree parts)",
                    before - bars.height)

    # Infer corporate actions and merge stored corporate actions at `a`
    inferred_actions = infer_corporate_actions(bars)
    try:
        stored_actions = ch.query_pit(
            "md.corporate_actions", a,
            columns=("symbol, ex_date, action_type, ratio_from, ratio_to, dividend, "
                     "adj_factor, announce_date, knowledge_time"),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("md.corporate_actions read failed (%s); using inferred only", e)
        stored_actions = pl.DataFrame()

    if not stored_actions.is_empty():
        if not inferred_actions.is_empty():
            # Align by name, not position: the inferred frame and the stored
            # read only matched while md.corporate_actions was empty; a
            # positional concat raised ShapeError the first time it was not.
            actions = pl.concat(
                [inferred_actions, stored_actions], how="diagonal_relaxed"
            ).unique(
                subset=["symbol", "ex_date"], keep="last"
            )
        else:
            actions = stored_actions
    else:
        actions = inferred_actions

    if not actions.is_empty():
        bars = apply_adjustments(bars, actions, as_of=a)

    members = ch.query_pit(
        "md.index_members", a,
        columns="index_name, symbol, company_name, industry, snapshot_date",
    )
    # Keep only the latest snapshot at or before `d` for each (index, symbol):
    # this is what makes membership DATED rather than current.
    if members.height:
        members = (
            members.sort("snapshot_date")
            .group_by(["index_name", "symbol"])
            .last()
        )
    return bars, members


def _as_date(v: Any) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()


def load_entry_reasons(
    ch: GuardedClient, a: AsOf, keys: Iterable[tuple[str, date]]
) -> dict[tuple[str, date], list[str]]:
    """Reason codes of the BUY card that opened each `(symbol, opened)` lot.

    `ev.positions` persists the sleeve but not the MetaVoter variant, and V1/V2 share
    MOMENTUM_BREAKOUT -- yet they have different holding limits (252 vs 42 sessions)
    and exit targets. The card that bought the lot carries `V2_*` codes, so it is the
    only record that can tell them apart. Read through the PIT guard bounded at the
    run's own as-of (I-01/I-02) and filtered to the held symbols and their open dates,
    so it is a few rows, never a history scan. Any failure degrades to `{}` and the
    caller falls back to the sleeve-only mapping (V1 for MOMENTUM_BREAKOUT -- the
    strictest exit set, so an unknown lot is never held under looser rules).
    """
    keys = {(str(s), _as_date(d)) for s, d in keys}
    if not keys:
        return {}
    syms = sorted({s for s, _ in keys})
    days = sorted({d for _, d in keys})
    sym_sql = ", ".join("'" + s.replace("'", "''") + "'" for s in syms)
    day_sql = ", ".join(f"'{d.isoformat()}'" for d in days)
    try:
        df = ch.query_df(
            build_pit_query(
                "ev.recommendations", a, columns="d, symbol, reasons",
                where=f"action = 'BUY' AND symbol IN ({sym_sql}) AND d IN ({day_sql})",
            ),
            a,
        )
    except Exception as e:  # noqa: BLE001 - variant falls back to sleeve-only
        log.debug("entry reasons unavailable (%s); sleeve-only variants", e)
        return {}
    out: dict[tuple[str, date], list[str]] = {}
    if df is None or df.is_empty() or not {"d", "symbol", "reasons"} <= set(df.columns):
        return out
    for r in df.iter_rows(named=True):
        k = (str(r["symbol"]), _as_date(r["d"]))
        if k not in keys:
            continue
        reasons = [str(x) for x in (r["reasons"] or [])]
        # A re-run can leave several BUY cards for the same (symbol, d); prefer the
        # one that names its variant over a legacy card that does not.
        if k not in out or (variant_of("", reasons) != "V1" and variant_of("", out[k]) == "V1"):
            out[k] = reasons
    return out


def current_portfolio(
    ch: GuardedClient, *, equity: float = 500_000.0, as_of: AsOf | None = None
) -> Portfolio:
    """Rebuild the open book. Empty on a fresh install, which is the honest
    starting state -- not a simulated history.

    Each `Position` carries its `sleeve` (from `ev.positions`) and its MetaVoter
    `variant`, because exits, trailing and holding limits are variant-specific and a
    book that cannot say which rules a lot was bought under will manage it with the
    wrong ones. The variant needs the entry card's reason codes; those are read only
    when the caller supplies the run's `as_of` (the PIT bound). Without one the
    variant is sleeve-only -- never an unbounded read to fill the gap.
    """
    try:
        pos_df = ch.query_df(
            "SELECT as_of, symbol, industry, qty, entry, last, stop, target, opened, horizon, sleeve, status, pnl "
            "FROM ev.positions"
        )
        if not pos_df.is_empty():
            pos_df = (
                pos_df.sort("as_of")
                .unique(subset=["symbol", "opened"], keep="last")
                .filter(pl.col("status") == "OPEN")
            )
    except Exception as e:  # noqa: BLE001 - a missing table must not kill the run
        log.warning("positions unavailable (%s); starting flat", e)
        pos_df = pl.DataFrame()

    realised_pnl = 0.0
    try:
        out_df = ch.query_df(
            "SELECT coalesce(sum(pnl_rupees), 0.0) AS realised FROM ev.outcomes "
            "WHERE arm = 'DETERMINISTIC' AND knowledge_time <= '2099-01-01 00:00:00'"
        )
        if not out_df.is_empty():
            realised_pnl = float(out_df["realised"][0] or 0.0)
    except Exception as e:  # noqa: BLE001
        log.debug("outcomes query unavailable: %s", e)

    rows = list(pos_df.iter_rows(named=True)) if not pos_df.is_empty() else []
    reasons_by_lot = (
        load_entry_reasons(ch, as_of, ((r["symbol"], r["opened"]) for r in rows))
        if as_of is not None and rows
        else {}
    )
    items = tuple(
        Position(
            symbol=str(r["symbol"]),
            industry=str(r["industry"]),
            qty=int(r["qty"]),
            entry=float(r["entry"]),
            last=float(r["last"]),
            stop=float(r["stop"]),
            opened=r["opened"],
            target=float(r.get("target") or 0.0),
            horizon=str(r.get("horizon") or "SWING"),
            sleeve=str(r.get("sleeve") or ""),
            variant=variant_of(
                str(r.get("sleeve") or ""),
                reasons_by_lot.get((str(r["symbol"]), _as_date(r["opened"]))),
            ),
        )
        for r in rows
    )

    cost_basis = sum(p.entry * p.qty for p in items)
    deployed = sum(p.last * p.qty for p in items)
    cash = (equity + realised_pnl) - cost_basis
    total_equity = cash + deployed
    return Portfolio(
        equity=total_equity,
        cash=cash,
        positions=items,
        watermark=max(equity, total_equity),
    )


# ---------------------------------------------------------------------------
# Open-position management rules shared by the EOD paper book (`step_paper_book`)
# and the 15-minute monitor (`intraday.step_intraday_book`).
#
# Source of truth: `challenger._run_metavoter_4tier_backtest` and the PaperBroker it
# drives. Every literal below is a copy of a literal there, named so a reviewer can
# diff the two. The point of extracting them into pure functions is that EOD and
# intraday call the SAME code: two hand-copied trailing rules drift (the intraday
# monitor used to trail V3/V5 swing lots with the 17% runner trail), and a book
# managed differently from the backtest that justified it is evaluating a strategy
# nobody tested.
# ---------------------------------------------------------------------------

TACTICAL_TRAIL_ACTIVATE_GAIN = 0.04
"""V3/V5 trail arms once the lot's max high exceeds entry by 4%."""
TACTICAL_TRAIL_PCT = 0.06
"""V3/V5 trail sits 6% under the max high ..."""
TACTICAL_BREAKEVEN_MULT = 1.002
"""... but never below entry + 0.2% (costs) once armed: a 4% winner never becomes a loser."""
TRAIL_CLOSE_GUARD = 0.998
"""A trailed stop must sit >= 0.2% under the close it was computed on, else it would
trigger on the next tick and turn a trail into a market sell at the close."""
BEAR_SHOCK_MAX_BREADTH = 0.35
"""Bear-shock tightening needs BEAR_HIGH_VOL_SHOCK *and* breadth_50 below this."""
V1_MAX_SESSIONS = 252
"""Backtest `Order.max_sessions` for a V1 lot (one trading year)."""
TACTICAL_MAX_SESSIONS = 20
"""Backtest `Order.max_sessions` for a V3/V5 lot. V2/V4 use `w.v24_max_sessions`."""
TACTICAL_TARGET_MULT = 1.35
"""Backtest execution target for V3/V5 (entry x 1.35)."""
V24_TARGET_MULT = 2.2
"""Backtest execution target for V2/V4 (entry x 2.2). V1 uses `w.target_multiple`."""
HEAT_RATCHET_TRIGGER_PCT = 0.0694
"""TIER-04 ratchet fires when open principal risk exceeds 6.94% of equity ..."""
HEAT_RATCHET_TARGET_PCT = 0.0690
"""... and scales every lot's risk so the book lands on 6.90%."""
HEAT_RATCHET_CLOSE_GUARD = 0.995
"""A ratcheted stop must sit >= 0.5% under the close, or the lot is left alone."""


def is_bear_shock(macro_regime: str | None, breadth_50: float | None) -> bool:
    """True when runner trails tighten to `w.bear_shock_winner_trail_pct`.

    Unknown inputs answer False: the tightening is an *extra* exit, so a missing
    macro read leaves the ordinary stage trail in force rather than inventing a shock.

    >>> is_bear_shock("BEAR_HIGH_VOL_SHOCK", 0.30), is_bear_shock("BEAR_HIGH_VOL_SHOCK", 0.40)
    (True, False)
    >>> is_bear_shock("SIDEWAYS_CHOP", 0.10), is_bear_shock(None, None)
    (False, False)
    """
    return (
        macro_regime == MacroRegime.BEAR_HIGH_VOL_SHOCK.value
        and breadth_50 is not None
        and breadth_50 < BEAR_SHOCK_MAX_BREADTH
    )


def trail_stop_candidate(
    *,
    variant: str,
    entry: float,
    cur_stop: float,
    max_high: float,
    close: float,
    w: ChallengerWeights,
    bear_shock: bool = False,
    atr: float = 0.0,
    initial_stop: float | None = None,
) -> float | None:
    """The raised stop for one lot, or None -- the backtest's daily trail, verbatim.

    Tactical (V3/V5): once `max_high > entry * 1.04`, stop = max(entry * 1.002,
    max_high * 0.94).

    Runners (V1/V2/V4):
      1. Breakeven lock at `+1R` (`w.breakeven_lock_r`): once `max_high >= entry + 1R`,
         the stop floor is at least `entry * 1.002` so a +1R winner never round-trips
         into a loss.
      2. ATR trail (`w.trail_atr_mult` = 2.5x ATR early, tightening to
         `w.profit_lock_atr_mult` = 2.0x ATR post-Target-1 or in bear shock) whenever
         `atr > 0`. Falls back to stage percentage trail (`runner_stage_rules` /
         `bear_shock_winner_trail_pct`) when `atr <= 0`.

    Two guards prevent a trail from becoming an exit: the candidate must be strictly
    above `cur_stop` (stops only ever rise), and below `close * 0.998`.

    >>> from ta_quant.weights import load_challenger_weights
    >>> w = load_challenger_weights()
    >>> trail_stop_candidate(variant="V3", entry=100.0, cur_stop=94.0, max_high=110.0, close=108.0, w=w)
    103.4
    >>> trail_stop_candidate(variant="V5", entry=100.0, cur_stop=94.0, max_high=105.0, close=104.0, w=w)
    100.2
    >>> trail_stop_candidate(variant="V3", entry=100.0, cur_stop=94.0, max_high=103.9, close=103.0, w=w) is None
    True
    >>> trail_stop_candidate(variant="V1", entry=100.0, cur_stop=92.0, max_high=120.0, close=118.0, w=w)
    100.2
    >>> trail_stop_candidate(variant="V1", entry=100.0, cur_stop=92.0, max_high=120.0, close=118.0, w=w, atr=3.0)
    112.5
    >>> trail_stop_candidate(variant="V1", entry=100.0, cur_stop=92.0, max_high=120.0, close=118.0, w=w, bear_shock=True)
    109.2
    >>> trail_stop_candidate(variant="V1", entry=100.0, cur_stop=92.0, max_high=120.0, close=109.3, w=w, bear_shock=True) is None
    True
    """
    if entry <= 0 or max_high <= 0:
        return None
    if variant in TACTICAL_VARIANTS:
        if max_high <= entry * (1.0 + TACTICAL_TRAIL_ACTIVATE_GAIN):
            return None
        cs = max(round(entry * TACTICAL_BREAKEVEN_MULT, 2), round(max_high * (1.0 - TACTICAL_TRAIL_PCT), 2))
    else:
        base_stop = initial_stop if (initial_stop is not None and entry > initial_stop) else cur_stop
        risk_r = (entry - base_stop) if entry > base_stop else (entry * w.initial_stop_pct)
        at_breakeven = risk_r > 0 and max_high >= entry + w.breakeven_lock_r * risk_r
        armed = at_breakeven or (max_high > entry * (1.0 + w.trail_activate_gain_pct))
        if not armed:
            return None
        be_floor = round(entry * TACTICAL_BREAKEVEN_MULT, 2) if at_breakeven else 0.0
        stage_tr, active_dma = runner_stage_rules(entry, cur_stop, max_high, w)
        if atr > 0:
            atr_mult = (
                w.profit_lock_atr_mult
                if (bear_shock or active_dma < w.sma_exit_window)
                else w.trail_atr_mult
            )
            trail_px = round(max_high - atr_mult * atr, 2)
        else:
            eff = min(stage_tr, w.bear_shock_winner_trail_pct) if bear_shock else stage_tr
            trail_px = round(max_high * (1.0 - eff), 2)
        cs = max(be_floor, trail_px)
    if cs > cur_stop and cs < close * TRAIL_CLOSE_GUARD:
        return cs
    return None


def max_hold_sessions(variant: str, w: ChallengerWeights) -> int:
    """The backtest's `Order.max_sessions` for a lot of `variant`.

    Counted in the symbol's own sessions, not calendar days: the PaperBroker time stop
    fires on the bar where sessions held reaches this (filled at that bar's close).

    >>> from ta_quant.weights import load_challenger_weights
    >>> w = load_challenger_weights()
    >>> max_hold_sessions("V1", w), max_hold_sessions("V3", w), max_hold_sessions("V5", w)
    (252, 20, 20)
    >>> max_hold_sessions("V2", w) == max_hold_sessions("V4", w) == w.v24_max_sessions
    True
    """
    if variant in TACTICAL_VARIANTS:
        return TACTICAL_MAX_SESSIONS
    if variant in ("V2", "V4"):
        return int(w.v24_max_sessions)
    return V1_MAX_SESSIONS


def exec_target_multiple(
    variant: str,
    w: ChallengerWeights,
    *,
    atr: float = 0.0,
    price: float = 0.0,
) -> float:
    """Execution-target multiple of entry, per variant.

    Tactical (`V3`/`V5`) targets are ATR-capped (`min(1.35, 1 + 4*ATR/price)`) so swing
    mean-reversion exits are reachable. Positional runners (`V1`/`V2`/`V4`) keep their
    runner ceiling (`2.2x` for V2/V4, `w.target_multiple` for V1) and take profits via
    `+2R` 50% partial exit + ATR trailing stop rather than full-exit/re-buy churn.

    >>> from ta_quant.weights import load_challenger_weights
    >>> w = load_challenger_weights()
    >>> exec_target_multiple("V3", w), exec_target_multiple("V4", w), exec_target_multiple("V1", w) == w.target_multiple
    (1.35, 2.2, True)
    >>> exec_target_multiple("V1", w, atr=5.0, price=100.0) == w.target_multiple
    True
    >>> exec_target_multiple("V4", w, atr=40.0, price=100.0)
    2.2
    >>> exec_target_multiple("V3", w, atr=3.0, price=100.0)
    1.12
    """
    if variant in TACTICAL_VARIANTS:
        if atr > 0 and price > 0:
            atr_cap = 1.0 + w.target_atr_cap_mult * (atr / price)
            return round(min(TACTICAL_TARGET_MULT, max(1.06, atr_cap)), 4)
        return TACTICAL_TARGET_MULT
    if variant in ("V2", "V4"):
        return V24_TARGET_MULT
    return float(w.target_multiple)


def effective_exec_target(
    *, variant: str, horizon: str, entry: float, stored_target: float, w: ChallengerWeights
) -> float:
    """The target a held lot is actually exited at, identically at EOD and intraday.

    Respects stored ATR-capped targets (`stored_target > 0`); only fills in a default
    when `stored_target <= 0`.

    >>> from ta_quant.weights import load_challenger_weights
    >>> w = load_challenger_weights()
    >>> effective_exec_target(variant="V1", horizon="POSITIONAL", entry=100.0, stored_target=130.0, w=w)
    130.0
    >>> effective_exec_target(variant="V1", horizon="POSITIONAL", entry=100.0, stored_target=0.0, w=w)
    220.0
    >>> effective_exec_target(variant="V3", horizon="SWING", entry=100.0, stored_target=135.0, w=w)
    135.0
    """
    if stored_target > 0:
        return stored_target
    if entry > 0:
        mult = TACTICAL_TARGET_MULT if variant in TACTICAL_VARIANTS else V24_TARGET_MULT
        return round(entry * mult, 2)
    return stored_target


def heat_ratchet_stops(
    positions: Sequence[Position], equity: float
) -> dict[str, float]:
    """TIER-04 principal-heat ratchet: `{symbol: new_stop}` for lots it tightens.

    The backtest's block, verbatim: open principal risk is `max(0, min(entry, close)
    - stop) * qty`; if it exceeds 6.94% of equity every lot's stop distance (from
    `min(entry, close)`) is scaled so the book lands on 6.90%. A lot is skipped when
    the scaled stop would not rise or would sit within 0.5% of the close -- the
    ratchet trims risk, it must not liquidate the book. The trigger is a hair above
    the target so a book already at the target does not ratchet every night on
    rounding. `Position.last` must be the session close (Step 1 marks it so).

    >>> from datetime import date
    >>> p = lambda s, e, l, st: Position(symbol=s, industry="X", qty=100, entry=e, last=l, stop=st, opened=date(2026, 1, 1))
    >>> heat_ratchet_stops([p("A", 100.0, 100.0, 80.0), p("B", 100.0, 110.0, 85.0)], 40_000.0)
    {'A': 84.23, 'B': 88.17}
    >>> heat_ratchet_stops([p("A", 100.0, 100.0, 95.0)], 50_000.0)
    {}
    """
    if equity <= 0 or not positions:
        return {}
    open_risk = sum(max(0.0, min(p.entry, p.last) - p.stop) * p.qty for p in positions)
    if open_risk <= HEAT_RATCHET_TRIGGER_PCT * equity:
        return {}
    scale = (HEAT_RATCHET_TARGET_PCT * equity) / open_risk
    out: dict[str, float] = {}
    for p in positions:
        ref_p = min(p.entry, p.last)
        if ref_p <= p.stop:
            continue
        ns = round(ref_p - (ref_p - p.stop) * scale, 2)
        if ns > p.stop and ns < p.last * HEAT_RATCHET_CLOSE_GUARD:
            out[p.symbol] = ns
    return out


def live_macro_state(
    ch: GuardedClient, a: AsOf, d: date, bars: pl.DataFrame
) -> tuple[str | None, float | None]:
    """`(macro_regime, breadth_50)` on session `d`, built the way the backtest builds it.

    Index (Nifty 500) and India VIX bars are read through the PIT guard at the run's
    as-of; breadth is the share of liquid EQ names (max 20d turnover >= Rs 3 cr, the
    backtest's eligibility screen) with a 21-day return whose close is above their
    50-day mean on `d`. Any failure answers `(None, None)`, which `is_bear_shock`
    treats as "no shock" -- the bear tightening is withheld, never guessed.

    Known gap: the backtest's breadth panel also admits index members below the
    turnover screen; `step_paper_book` is not handed the membership frame, so live
    breadth is over the turnover-eligible names only.
    """
    try:
        idx = ch.query_df(build_pit_query(
            "md.index_1d", a, columns="d, index_name, open, high, low, close",
            where=f"index_name = '{BENCHMARK_INDEX}' AND d <= '{d}'", order_by="d",
        ), a)
        if idx is None or idx.is_empty():
            return None, None
        try:
            vix = ch.query_df(build_pit_query(
                "md.index_1d", a, columns="d, index_name, close",
                where=f"index_name = 'India VIX' AND d <= '{d}'", order_by="d",
            ), a)
        except Exception:  # noqa: BLE001 - VIX percentile defaults to 50 without it
            vix = None
        breadth = _breadth_50(bars, d)
        mdf = classify_macro_regime_panel(
            idx, vix, breadth_by_date={d: breadth} if breadth is not None else None,
            index_name=BENCHMARK_INDEX,
        )
        row = mdf.filter(pl.col("d") == d)
        if row.is_empty():
            return None, None
        return str(row["macro_regime"][0]), breadth
    except Exception as e:  # noqa: BLE001
        log.warning("macro regime unavailable (%s); bear-shock trail tightening withheld", e)
        return None, None


def _breadth_50(bars: pl.DataFrame, d: date) -> float | None:
    need = {"d", "symbol", "close"}
    if bars is None or bars.is_empty() or not need <= set(bars.columns):
        return None
    b = bars.filter(pl.col("d") <= d)
    if "series" in b.columns:
        b = b.filter(pl.col("series") == "EQ")
    if "turnover" in b.columns:
        b = b.with_columns(pl.col("turnover").rolling_mean(20).over("symbol").alias("_adtv20"))
        liquid = b.group_by("symbol").agg(pl.col("_adtv20").max().alias("_m")).filter(pl.col("_m") >= 3e7)
        b = b.filter(pl.col("symbol").is_in(liquid["symbol"].to_list()))
    b = b.sort(["symbol", "d"]).with_columns(
        pl.col("close").rolling_mean(50).over("symbol").alias("_sma50"),
        (pl.col("close") / pl.col("close").shift(21).over("symbol") - 1.0).alias("_ret21"),
    )
    today = b.filter((pl.col("d") == d) & pl.col("_sma50").is_not_null() & pl.col("_ret21").is_not_null())
    if today.is_empty():
        return None
    return float((today["close"] > today["_sma50"]).mean())


def _stop_paths(
    events_df: pl.DataFrame, lots: Mapping[str, date]
) -> dict[str, tuple[float | None, list[tuple[date, float]]]]:
    """Per held symbol: `(entry_stop, [(d_raised, new_stop), ...])` from the ledger.

    Step 1 replays every bar since the lot opened, every night. Testing all of them
    against TODAY's stop is a look-back stop-out: a stop trailed up to 105 tonight
    would "hit" on a bar from last week whose low was 100 when the stop was 90 --
    an exit the book could never have had, dated in the past. The backtest checks
    each bar once, against the stop resting at that time. The ledger already holds
    that history (ENTRY_FILL.stop, STOP_TRAILED.new_stop with the session `d` it was
    raised on), so it is reconstructed here instead of adding a column.
    """
    out: dict[str, tuple[float | None, list[tuple[date, float]]]] = {}
    if events_df is None or events_df.is_empty() or not lots:
        return out
    kinds = {EventKind.ENTRY_FILL.value, EventKind.STOP_TRAILED.value}
    for r in events_df.filter(pl.col("kind").is_in(list(kinds))).iter_rows(named=True):
        try:
            pl_ = r["payload"]
            p = json.loads(pl_) if isinstance(pl_, str) else dict(pl_)
            sym = str(p.get("symbol") or "")
            if sym not in lots or not p.get("d"):
                continue
            ev_d = _as_date(p["d"])
            opened = lots[sym]
            if ev_d < opened:
                continue  # a previous holding of the same name
            entry_stop, raises = out.get(sym, (None, []))
            if r["kind"] == EventKind.ENTRY_FILL.value:
                if ev_d == opened and p.get("stop") is not None:
                    entry_stop = float(p["stop"])
            elif p.get("new_stop") is not None:
                raises = [*raises, (ev_d, float(p["new_stop"]))]
            out[sym] = (entry_stop, raises)
        except Exception as e:  # noqa: BLE001 - a malformed payload just loses history
            log.debug("skipping unreadable ledger payload in stop history: %s", e)
            continue
    return out


def _stop_in_force(
    bar_d: date, cur_stop: float, path: tuple[float | None, list[tuple[date, float]]] | None
) -> float:
    """The stop resting during session `bar_d`: entry stop plus every raise made on an
    earlier session, never above the current stop. No ledger history -> current stop
    (the old behaviour, so a book with no events is never managed more loosely).

    >>> from datetime import date
    >>> path = (90.0, [(date(2026, 1, 5), 95.0), (date(2026, 1, 7), 99.0)])
    >>> [_stop_in_force(date(2026, 1, n), 99.0, path) for n in (5, 6, 7, 8)]
    [90.0, 95.0, 95.0, 99.0]
    >>> _stop_in_force(date(2026, 1, 6), 99.0, None)
    99.0
    """
    if path is None or path[0] is None:
        return cur_stop
    entry_stop, raises = path
    s = max([entry_stop, *(ns for rd, ns in raises if rd < bar_d)])
    return min(s, cur_stop)


#: ADR-0004: the index regime + REG-01 bear block was tested out of sample
#: (2021-02 .. 2025-07) and in sample (2025-07 .. 2026-11) and was WORSE in
#: both (Sharpe 0.04 vs 0.09 OOS; -1.38 vs -0.97 IS). The death-cross BEAR
#: state fires after the fall, so it blocks recovery entries. So the live arm
#: keeps the breadth regime for gating; the index regime is computed and
#: recorded nightly as INFORMATION only. Flip this only with a new ADR and a
#: rule that beats the control out of sample.
REG01_ENABLED = False  # superseded by LIVE_ENTRY_BLOCK; kept so old references read clearly

#: ADR-0007: v2 Sortino-Momentum Monthly Rank-Buffer with Stage-2 self-gating.
#: Beats both FROZEN_CONTROL and Nifty 500 across all 6 windows and 5/5 shifted starts.
#: Supersedes ADR-0006's INDEX_BEAR_SIDEWAYS block.
LIVE_STRATEGY_VERSION = "v2"

#: The live arm's entry block (regime.EntryBlock), or None. Set ONLY from a
#: pre-registered test that beats the frozen control out of sample.
#: v2 uses internal Stage-2 self-gating instead of regime-based blocking.
LIVE_ENTRY_BLOCK = None


#: ADR-0005: every strategy -- the frozen control, the live arm, and any model
#: added later -- is judged against this index as well as against the control.
#: Nifty 500 because it IS the universe traded; price index because the free
#: daily archive publishes no total-return series (dividends ~1.2%/yr missing,
#: so beating it narrowly is a tie).
BENCHMARK_INDEX = "Nifty 500"


def benchmark_return(ch: GuardedClient, a: AsOf, start: date, end: date) -> float | None:
    """Benchmark return over a backtest's dates, measured like the strategy's.

    The strategy's total return runs from starting capital BEFORE its first
    session to the last mark, so the index runs from the close of the session
    before `start` to the close of `end`. None if the index is missing there.
    """
    try:
        idx = ch.query_pit(
            "md.index_1d", a, columns="d, close, knowledge_time",
            where=f"index_name = '{BENCHMARK_INDEX}' AND d <= '{end}'", order_by="d",
        )
    except Exception as e:  # noqa: BLE001
        log.warning("could not load benchmark: %s", e)
        return None
    if idx.is_empty():
        return None
    idx = idx.sort("knowledge_time").unique(subset=["d"], keep="last").sort("d")
    before = idx.filter(pl.col("d") < start).tail(1)
    first = before if not before.is_empty() else idx.filter(pl.col("d") >= start).head(1)
    last = idx.filter(pl.col("d") <= end).tail(1)
    if first.is_empty() or last.is_empty() or float(first["close"][0]) <= 0:
        return None
    return float(last["close"][0]) / float(first["close"][0]) - 1.0


def load_index_regime(ch: GuardedClient, d: date, a: AsOf) -> pl.DataFrame:
    """Regime series for the live arm, from index bars knowable at `a` (PIT).

    Empty when md.index_1d has no rows yet; `regime_on` then answers UNKNOWN,
    whose caps are the conservative TREND_DOWN ones -- an unmeasured market is
    treated as a dangerous one, but REG-01's hard block needs an actual BEAR.
    """
    from .regime import REGIME_INDEX, regime_series

    try:
        idx = ch.query_pit(
            "md.index_1d", a, columns="d, index_name, open, high, low, close",
            where=f"index_name = '{REGIME_INDEX}' AND d <= '{d}'", order_by="d",
        )
    except Exception as e:  # noqa: BLE001
        log.warning("could not load index bars for regime: %s", e)
        return regime_series(pl.DataFrame())
    return regime_series(idx) if not idx.is_empty() else regime_series(pl.DataFrame())


def _persist_regime(ch: GuardedClient, series: pl.DataFrame, d: date, a: AsOf) -> None:
    from .regime import REGIME_INDEX

    row = series.filter(pl.col("d") == d)
    if row.is_empty():
        return
    try:
        ch.insert_df("md.regime_daily", row.select(
            "d", pl.lit("INDEX_RULES_V1").alias("model"), pl.lit(REGIME_INDEX).alias("index_name"),
            "regime", "raw_regime", "note", "sma50", "sma200", "vol20", "natr14",
            pl.lit(a.ts).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time"),
        ))
    except Exception as e:  # noqa: BLE001
        log.warning("could not persist regime: %s", e)


def _execute_single_session(
    ch: GuardedClient,
    day: date,
    *,
    equity: float = 500_000.0,
    replay: bool = False,
) -> RunResult:
    a = as_of_for(day) if replay else AsOf(datetime.now(UTC))
    bars, members = load_panel_inputs(ch, day, a=a)
    log.info("as_of=%s bars=%d members=%d session=%s",
             a.sql(), bars.height, members.height, day)
    pf = current_portfolio(ch, equity=equity, as_of=a)
    surv_syms, _ = load_surveillance_symbols(ch, day, a)
    n_sessions = int(bars["d"].n_unique()) if not bars.is_empty() else 0
    cfg = (
        replace(DEFAULT, min_listed_sessions=max(20, int(n_sessions * 0.9)))
        if 0 < n_sessions < DEFAULT.min_listed_sessions
        else DEFAULT
    )
    index_regime = load_index_regime(ch, day, a)
    res = run_nightly(
        bars,
        members,
        d=day,
        portfolio=pf,
        cfg=cfg,
        as_of=a.ts,
        surveillance_symbols=surv_syms,
        index_regime=index_regime,
        entry_block=LIVE_ENTRY_BLOCK,
        strategy_version=LIVE_STRATEGY_VERSION if not replay else "v1",
    )
    persist(ch, res)
    if not replay:
        _persist_regime(ch, index_regime, day, a)
    try:
        step_paper_book(ch, res, bars, auto_buy=True)
    except Exception as e:  # noqa: BLE001
        log.error("step_paper_book failed: %s", e)
    if not replay:
        try:
            n_bm = sync_benchmark_1d(ch, a)
            if n_bm:
                log.info("synced %d benchmark_1d rows", n_bm)
        except Exception as e:  # noqa: BLE001
            log.warning("sync_benchmark_1d failed: %s", e)
        try:
            n_attr, n_post = update_attribution_and_posteriors(ch, day, a)
            if n_attr or n_post:
                log.info("updated learning loop: %d attribution, %d posteriors", n_attr, n_post)
        except Exception as e:  # noqa: BLE001
            log.warning("update_attribution_and_posteriors failed: %s", e)
        try:
            panel = build_panel(bars, members)
            n_feat = materialize_features_1d(ch, panel, day, a)
            if n_feat:
                log.info("materialized %d md.features_1d rows", n_feat)
            par_res = run_parallel_research_strategies(
                ch, panel, bars, members, d=day, as_of=a, index_regime=index_regime,
            )
            log.info(
                "parallel research strategies: %s",
                ", ".join(f"{r['strategy_id']}:{r['status']}" for r in par_res),
            )
        except Exception as e:  # noqa: BLE001
            log.warning("parallel research strategies failed: %s", e)
        status = verify_nightly_completion(ch, day)
        missing_tables = [k for k, ok in status.items() if not ok]
        if missing_tables:
            log.error("nightly completion check FAILED for %s: missing %s", day, missing_tables)
    return res


def detect_interior_gaps(ch: GuardedClient, lookback_days: int = 60) -> list[date]:
    """Return ingested trading sessions between `min(d)` and `max(d)` of `ev.recommendations`
    that have no recommendation rows (interior gaps).

    Does NOT backfill them out-of-order (a late backfill would violate PIT `knowledge_time`),
    but surfaces them clearly so missed cron runs are caught immediately.
    """
    try:
        rec_df = ch.query_df(
            "SELECT DISTINCT d FROM ev.recommendations "
            "WHERE knowledge_time <= '2099-01-01 00:00:00' ORDER BY d ASC"
        )
        if rec_df.is_empty() or rec_df.height < 2:
            return []
        rec_dates = sorted(rec_df["d"].to_list())
        hi = rec_dates[-1]
        lo = max(rec_dates[0], hi - timedelta(days=lookback_days))
        rec_set = set(rec_dates)
        bar_df = ch.query_df(
            f"SELECT DISTINCT d FROM md.bars_1d "
            f"WHERE d >= '{lo}' AND d <= '{hi}' "
            f"AND knowledge_time <= '2099-01-01 00:00:00' ORDER BY d ASC"
        )
        if bar_df.is_empty():
            return []
        return [d_val for d_val in sorted(bar_df["d"].to_list()) if d_val not in rec_set]
    except Exception as e:  # noqa: BLE001
        log.warning("interior gap detection failed: %s", e)
        return []


def verify_nightly_completion(ch: GuardedClient, d: date) -> dict[str, bool]:
    """Verify that `ev.recommendations`, `md.regime_daily`, and `ev.equity_daily` have rows for `d`."""
    checks = {
        "ev.recommendations": (
            f"SELECT count() AS n FROM ev.recommendations "
            f"WHERE d = '{d}' AND knowledge_time <= '2099-01-01 00:00:00'"
        ),
        "md.regime_daily": (
            f"SELECT count() AS n FROM md.regime_daily "
            f"WHERE d = '{d}' AND knowledge_time <= '2099-01-01 00:00:00'"
        ),
        "ev.equity_daily": (
            f"SELECT count() AS n FROM ev.equity_daily "
            f"WHERE d = '{d}' AND arm = 'DETERMINISTIC'"
        ),
    }
    out: dict[str, bool] = {}
    for tbl, sql in checks.items():
        try:
            df = ch.query_df(sql)
            out[tbl] = (not df.is_empty()) and int(df["n"][0]) > 0
        except Exception:  # noqa: BLE001
            out[tbl] = False
    return out


def pending_sessions(ch: GuardedClient, latest_d: date) -> list[date]:
    """Return ingested market sessions after the last completed nightly run up to `latest_d`.

    Only catches up sessions chronologically forward from `max(d)` in
    `ev.recommendations` (`max_d < d <= latest_d`, or `[latest_d]` when `latest_d`
    already ran) so historical gaps earlier than already-opened live positions
    are never executed out-of-order against today's book.
    """
    try:
        rec_span_df = ch.query_df(
            "SELECT min(d) AS min_d, max(d) AS max_d FROM ev.recommendations "
            "WHERE knowledge_time <= '2099-01-01 00:00:00'"
        )
        has_recs = (
            not rec_span_df.is_empty()
            and rec_span_df["max_d"][0] is not None
            and rec_span_df["max_d"][0] > date(1970, 1, 2)
        )
        if not has_recs:
            return [latest_d]

        max_rec_d = rec_span_df["max_d"][0]
        if max_rec_d >= latest_d:
            return [latest_d]

        floor_d = max(max_rec_d, latest_d - timedelta(days=30))
        bar_dates_df = ch.query_df(
            f"SELECT DISTINCT d FROM md.bars_1d "
            f"WHERE d > '{floor_d}' AND d <= '{latest_d}' "
            f"AND knowledge_time <= '2099-01-01 00:00:00' ORDER BY d ASC"
        )
        todo = sorted(bar_dates_df["d"].to_list()) if not bar_dates_df.is_empty() else [latest_d]
        if latest_d not in todo:
            todo.append(latest_d)
        return todo
    except Exception as e:  # noqa: BLE001
        log.warning("could not determine pending sessions (%s); running %s only", e, latest_d)
        return [latest_d]


def execute_nightly(
    d: date | None = None, *, equity: float = 500_000.0, replay: bool = False
) -> RunResult:
    """Run tonight's screen (and backfill any prior missed/failed sessions first).

    `replay=True` pins the decision instant to the session's own 18:30 IST, so
    a past day is reconstructed with only what was knowable then. The default
    is a LIVE run, whose decision instant is now. When `d is None` and not
    replaying, any ingested sessions before the latest session that have no
    recorded run are executed first in chronological order.
    """
    with GuardedClient() as ch:
        target_day = d or latest_session(ch)
        if not replay:
            gaps = detect_interior_gaps(ch)
            if gaps:
                log.warning(
                    "detected %d interior missed nightly session(s): %s "
                    "(not auto-backfilled to preserve PIT knowledge_time)",
                    len(gaps),
                    ", ".join(str(g) for g in gaps),
                )
        sessions_to_run = (
            [target_day]
            if (d is not None or replay)
            else pending_sessions(ch, target_day)
        )
        res: RunResult | None = None
        for session_d in sessions_to_run:
            if session_d != target_day:
                log.info("backfilling missed nightly session %s before %s", session_d, target_day)
            res = _execute_single_session(ch, session_d, equity=equity, replay=replay)
        assert res is not None
        return res


def resolve_past_recommendations(
    ch: GuardedClient, bars: pl.DataFrame, d: date, as_of: datetime
) -> int:
    """Evaluate past BUY and WATCH recommendations against historical paths to record outcomes.

    Enables tracking of all recommendations (including unexecuted BUYs and WATCH candidates)
    for model calibration and learning feedback loop.
    """
    try:
        recs_df = ch.query_df(
            f"SELECT as_of, rec_id, d, symbol, arm, action, horizon, entry_lo, entry_hi, stop, target, qty, would_qty, p_up "
            f"FROM ev.recommendations "
            f"WHERE d < '{d}' AND action IN ('BUY', 'WATCH') AND knowledge_time <= '2099-01-01 00:00:00'"
        )
    except Exception as e:  # noqa: BLE001
        log.warning("could not query ev.recommendations: %s", e)
        return 0

    if recs_df.is_empty():
        return 0

    recs_df = recs_df.sort("as_of").unique(subset=["rec_id"], keep="last")

    try:
        resolved_df = ch.query_df("SELECT rec_id FROM ev.outcomes WHERE knowledge_time <= '2099-01-01 00:00:00'")
        resolved_ids = set(resolved_df["rec_id"].to_list()) if not resolved_df.is_empty() else set()
    except Exception as e:  # noqa: BLE001
        log.warning("could not query ev.outcomes: %s", e)
        resolved_ids = set()

    unresolved_recs = [
        r for r in recs_df.iter_rows(named=True)
        if r["rec_id"] not in resolved_ids
    ]
    if not unresolved_recs:
        return 0

    outcomes_to_insert: list[dict[str, Any]] = []
    kt = as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC)

    for rec in unresolved_recs:
        rec_d = rec["d"] if isinstance(rec["d"], date) else datetime.strptime(str(rec["d"]), "%Y-%m-%d").date()
        sub_bars = (
            bars.filter(
                (pl.col("symbol") == rec["symbol"])
                & (pl.col("d") > rec_d)
                & (pl.col("d") <= d)
            )
            .sort("d")
        )
        if sub_bars.is_empty():
            continue

        entry_price = round((float(rec["entry_lo"]) + float(rec["entry_hi"])) / 2.0, 2)
        stop = float(rec["stop"])
        target = float(rec.get("target") or 0.0)
        horizon_str = str(rec.get("horizon") or "SWING")
        max_sessions = 60 if horizon_str == "POSITIONAL" else (1 if horizon_str == "INTRADAY" else 10)

        min_low = float("inf")
        max_high = float("-inf")
        resolved = False
        barrier_hit = ""
        exit_price = 0.0
        exit_date = None
        holding_days = 0

        for idx, b in enumerate(sub_bars.iter_rows(named=True), 1):
            low_b = float(b["low"])
            high_b = float(b["high"])
            close_b = float(b["close"])
            min_low = min(min_low, low_b)
            max_high = max(max_high, high_b)

            if low_b <= stop:
                barrier_hit = "DOWN"
                exit_price = stop
                exit_date = b["d"]
                holding_days = idx
                resolved = True
                break
            elif target > 0 and high_b >= target:
                barrier_hit = "UP"
                exit_price = target
                exit_date = b["d"]
                holding_days = idx
                resolved = True
                break
            elif idx >= max_sessions:
                barrier_hit = "VERTICAL"
                exit_price = close_b
                exit_date = b["d"]
                holding_days = idx
                resolved = True
                break

        if resolved and exit_date is not None:
            risk_unit = max(entry_price - stop, 0.01)
            r_multiple = round((exit_price - entry_price) / risk_unit, 4)
            mae_r = round((min_low - entry_price) / risk_unit, 4)
            mfe_r = round((max_high - entry_price) / risk_unit, 4)
            eval_qty = int(rec.get("qty") or rec.get("would_qty") or 1)
            costs = compute_costs(entry_price * eval_qty, exit_price * eval_qty, ProductType.DELIVERY).total
            pnl_rupees = round((exit_price - entry_price) * eval_qty - costs, 2)
            arm = Arm.SHADOW_BUY.value if rec.get("action") == "BUY" else Arm.SHADOW_WATCH.value
            p_up = float(rec.get("p_up") or 0.0)
            exit_d = exit_date if isinstance(exit_date, date) else datetime.strptime(str(exit_date), "%Y-%m-%d").date()

            outcomes_to_insert.append({
                "rec_id": str(rec["rec_id"]),
                "symbol": str(rec["symbol"]),
                "arm": arm,
                "horizon": horizon_str,
                "entry_date": rec_d,
                "entry_price": entry_price,
                "exit_date": exit_d,
                "exit_price": exit_price,
                "barrier_hit": barrier_hit,
                "r_multiple": r_multiple,
                "pnl_rupees": pnl_rupees,
                "mae_r": mae_r,
                "mfe_r": mfe_r,
                "holding_days": max(0, holding_days),
                "benchmark_ret": 0.0,
                "stated_conf": p_up,
                "calibrated_p": p_up,
                "uniqueness_w": 1.0,
                "regime": "NORMAL",
                "degraded_mode": 0,
                "knowledge_time": kt,
            })

    if outcomes_to_insert:
        out_df = pl.DataFrame(outcomes_to_insert, schema={
            "rec_id": pl.Utf8,
            "symbol": pl.Utf8,
            "arm": pl.Utf8,
            "horizon": pl.Utf8,
            "entry_date": pl.Date,
            "entry_price": pl.Float64,
            "exit_date": pl.Date,
            "exit_price": pl.Float64,
            "barrier_hit": pl.Utf8,
            "r_multiple": pl.Float32,
            "pnl_rupees": pl.Float64,
            "mae_r": pl.Float32,
            "mfe_r": pl.Float32,
            "holding_days": pl.UInt16,
            "benchmark_ret": pl.Float32,
            "stated_conf": pl.Float32,
            "calibrated_p": pl.Float32,
            "uniqueness_w": pl.Float32,
            "regime": pl.Utf8,
            "degraded_mode": pl.UInt8,
            "knowledge_time": pl.Datetime("ms", "UTC"),
        })
        out_df = compute_uniqueness_weights(out_df)
        try:
            a_cal = AsOf(as_of)
            past_out = ch.query_pit(
                "ev.outcomes",
                a_cal,
                columns="symbol, entry_date, exit_date, r_multiple, stated_conf",
                where=f"exit_date <= '{d.isoformat()}' AND arm IN ('DETERMINISTIC', 'SHADOW_BUY', 'SHADOW_WATCH')",
            )
            cal_fn = fit_confidence_calibrator(past_out, as_of_d=d)
            if cal_fn is not None:
                cal_vals = [
                    cal_fn(float(p)) if float(p) > 0.0 else 0.0
                    for p in out_df["stated_conf"].to_list()
                ]
                out_df = out_df.with_columns(pl.Series("calibrated_p", cal_vals, dtype=pl.Float32))
        except Exception:  # noqa: BLE001
            pass
        try:
            ch.insert_df("ev.outcomes", out_df)
        except Exception as e:  # noqa: BLE001
            log.warning("could not insert resolved recommendation outcomes: %s", e)
            return 0
        return len(outcomes_to_insert)

    return 0


def _symbol_atr14(bars: pl.DataFrame, symbol: str, up_to_d: date) -> float:
    """Compute 14-session simple ATR for `symbol` up to `up_to_d`, or 0.0 if < 15 bars."""
    if bars.is_empty() or "high" not in bars.columns or "low" not in bars.columns:
        return 0.0
    sub = (
        bars.filter((pl.col("symbol") == symbol) & (pl.col("d") <= up_to_d))
        .sort("d")
        .tail(15)
    )
    if sub.height < 15:
        return 0.0
    highs = sub["high"].to_list()
    lows = sub["low"].to_list()
    closes = sub["close"].to_list()
    trs: list[float] = []
    for i in range(1, len(highs)):
        h, lo, pc = float(highs[i]), float(lows[i]), float(closes[i - 1])
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    return round(sum(trs) / len(trs), 4) if trs else 0.0


def _initial_stops_and_partials(
    events_df: pl.DataFrame,
    opened_by_sym: Mapping[str, date],
) -> tuple[dict[str, float], set[str]]:
    """Extract initial entry stops and symbols that already took a partial exit."""
    init_stops: dict[str, float] = {}
    partial_done: set[str] = set()
    if events_df.is_empty():
        return init_stops, partial_done
    for r in events_df.iter_rows(named=True):
        kind = str(r.get("kind") or "")
        try:
            payload = json.loads(r["payload"]) if isinstance(r["payload"], str) else (r["payload"] or {})
        except (ValueError, TypeError):
            continue
        sym = str(payload.get("symbol") or "")
        if sym not in opened_by_sym:
            continue
        ev_d_raw = payload.get("d")
        try:
            ev_d = _as_date(ev_d_raw) if ev_d_raw else None
        except Exception:  # noqa: BLE001
            ev_d = None
        if ev_d is not None and ev_d < opened_by_sym[sym]:
            continue
        if kind == EventKind.ENTRY_FILL.value and payload.get("stop"):
            init_stops[sym] = float(payload["stop"])
        elif kind == EventKind.EXIT_FILL.value and payload.get("partial"):
            partial_done.add(sym)
    return init_stops, partial_done


def step_paper_book(
    ch: GuardedClient, res: RunResult, bars: pl.DataFrame, *, auto_buy: bool = True
) -> None:
    """Advance the paper trading book: mark MTM, resolve exits on daily bars,
    auto-enter BUY recommendations, and record equity daily snapshot."""
    # 0. Read existing ev.ledger_events for hash-chain continuity
    events_df = pl.DataFrame()
    try:
        events_df = ch.query_df(
            "SELECT seq, ts, run_id, kind, payload, prev_hash, hash "
            "FROM ev.ledger_events ORDER BY seq ASC"
        )
        if not events_df.is_empty():
            curr_seq = int(events_df["seq"].max()) + 1
            curr_prev_hash = str(events_df["hash"][-1])
        else:
            curr_seq = 1
            curr_prev_hash = GENESIS_HASH
    except Exception:  # noqa: BLE001
        curr_seq = 1
        curr_prev_hash = GENESIS_HASH

    # 1. Load current open positions (deduped by symbol, opened)
    try:
        pos_df = ch.query_df(
            "SELECT as_of, symbol, industry, qty, entry, last, stop, target, opened, horizon, sleeve, status, pnl "
            "FROM ev.positions"
        )
        if not pos_df.is_empty():
            open_pos = (
                pos_df.sort("as_of")
                .unique(subset=["symbol", "opened"], keep="last")
                .filter(pl.col("status") == "OPEN")
                .to_dicts()
            )
        else:
            open_pos = []
    except Exception as e:  # noqa: BLE001
        log.warning("could not read positions: %s", e)
        open_pos = []

    rec_map = (
        {r["symbol"]: r for r in res.recommendations.iter_rows(named=True)}
        if not res.recommendations.is_empty()
        else {}
    )

    # Variant-aware management inputs, all read once per run at the run's own as-of.
    # The backtest manages each lot by its variant (`lot_var`), on the macro regime of
    # the session; the live book must use the same inputs or it is a different strategy.
    w_mv = load_challenger_weights()
    a_run = AsOf(res.as_of)
    entry_reasons = load_entry_reasons(ch, a_run, ((p["symbol"], p["opened"]) for p in open_pos))
    macro_reg, breadth_50 = live_macro_state(ch, a_run, res.d, bars) if open_pos else (None, None)
    bear_shock = is_bear_shock(macro_reg, breadth_50)
    opened_by_sym = {str(p["symbol"]): _as_date(p["opened"]) for p in open_pos}
    stop_paths = _stop_paths(events_df, opened_by_sym)
    initial_stops, partial_exited_syms = _initial_stops_and_partials(events_df, opened_by_sym)

    # Step 1: Mark-to-market & Stop/Target exits across any unresolved sessions (opened < d <= res.d)
    exited_symbols: set[str] = set()
    for pos in open_pos:
        symbol = str(pos["symbol"])
        opened_d = _as_date(pos["opened"])
        pos_bars = (
            bars.filter(
                (pl.col("symbol") == symbol)
                & (pl.col("d") > opened_d)
                & (pl.col("d") <= res.d)
            )
            .sort("d")
        )
        if pos_bars.is_empty():
            continue

        pos_stop = float(pos["stop"])
        pos_entry = float(pos["entry"])
        pos_qty = int(pos["qty"])
        init_stop = initial_stops.get(symbol, pos_stop)
        risk_r = (pos_entry - init_stop) if pos_entry > init_stop else (pos_entry * w_mv.initial_stop_pct)
        sym_atr = _symbol_atr14(bars, symbol, res.d)
        rec = rec_map.get(symbol)
        pos_horizon = str(pos.get("horizon") or "SWING")
        pos_sleeve = str(pos.get("sleeve") or "")
        variant = variant_of(pos_sleeve, entry_reasons.get((symbol, opened_d)))
        did_partial = False
        # Holding limit in the symbol's own sessions, per variant, exactly the
        # PaperBroker time stop the backtest's Order.max_sessions drives (V1 252,
        # V3/V5 20, V2/V4 w.v24_max_sessions). The old 365/14/2 calendar-day rule held
        # a V3 swing lot ~10 sessions where the backtest held it 20, and a V2 lot a
        # year where the backtest held it 42 sessions.
        max_sessions = max_hold_sessions(variant, w_mv)
        pos_target = effective_exec_target(
            variant=variant, horizon=pos_horizon, entry=pos_entry,
            stored_target=float(pos.get("target") or 0.0), w=w_mv,
        )
        stop_path = stop_paths.get(symbol)

        exited = False
        exit_price = 0.0
        exit_d = res.d
        barrier_hit = ""
        exit_note = ""
        last_close = float(pos["last"])
        last_bar_d: date | None = None
        max_high = 0.0

        # `opened` is the decision session (entered at its close), so the first bar
        # here is the backtest's fill session -- sessions_held 1 -- and the k-th bar
        # is k sessions held. The broker's `sessions_held + 1 >= max_sessions` check
        # on the bar after k-1 held sessions is therefore `k >= max_sessions` here.
        for k, bar in enumerate(pos_bars.to_dicts(), start=1):
            bar_d = _as_date(bar["d"])
            bar_low = float(bar["low"])
            bar_high = float(bar["high"])
            bar_close = float(bar["close"])
            last_close = bar_close
            last_bar_d = bar_d
            max_high = max(max_high, bar_high)
            # Each bar is tested against the stop resting on THAT session (see
            # `_stop_paths`), never tonight's trailed stop applied to last week.
            bar_stop = _stop_in_force(bar_d, pos_stop, stop_path)

            # Same-bar precedence: stop first (pessimistic, Invariant I-14)
            if bar_low <= bar_stop:
                exited = True
                exit_price, gapped = stop_exit_price(bar_stop, float(bar.get("open") or bar_stop))
                exit_d = bar_d
                barrier_hit = "DOWN"
                exit_note = (
                    f"gap through stop on {bar_d}: open {exit_price} <= stop {bar_stop}, filled at open"
                    if gapped
                    else f"stop hit on {bar_d}: day low {bar_low} <= stop {bar_stop}, filled at stop"
                )
                break
            elif pos_target > 0 and bar_high >= pos_target:
                # PaperBroker order: a session that OPENS above the target fills at the
                # open (GAP_TARGET), else at the target -- the mirror of gap-through-stop.
                bar_open = float(bar.get("open") or 0.0)
                exited = True
                exit_price = max(bar_open, pos_target)
                exit_d = bar_d
                barrier_hit = "UP"
                exit_note = (
                    f"gap above target on {bar_d}: open {bar_open} >= target {pos_target}, filled at open"
                    if bar_open >= pos_target
                    else f"target hit on {bar_d}: day high {bar_high} >= target {pos_target}, filled at target"
                )
                break
            elif bar_d == res.d and rec and rec.get("action") == "SELL":
                exited = True
                exit_price = bar_close
                exit_d = bar_d
                afford_note = str(rec.get("afford_note") or "")
                exit_note = f"auto-exit at close on recommendation: {afford_note or 'SELL'}"
                # No TARGET_REACHED -> UP mapping: had the target been touched the
                # branch above would have fired. A close-out at the close is a
                # signal exit, and labelling it UP told the learning loop (and the
                # UI) that a barrier was hit when it was not.
                if "TIME_STOP" in afford_note:
                    barrier_hit = "VERTICAL"
                elif "ROTATE" in afford_note:
                    barrier_hit = "ROTATE"
                elif "STOP_DISCIPLINE" in afford_note:
                    barrier_hit = "DOWN"
                elif "TREND_REVERSAL" in afford_note:
                    barrier_hit = "SIGNAL_SELL"
                else:
                    barrier_hit = "SIGNAL_SELL"
                break
            elif k >= max_sessions:
                exited = True
                exit_price = bar_close
                exit_d = bar_d
                barrier_hit = "VERTICAL"
                exit_note = (
                    f"time stop on {bar_d}: {variant} held {k} sessions "
                    f"(limit {max_sessions}), filled at close"
                )
                break

            # Partial exit at +2R for runners (sell 50%, keep remainder running with stop >= breakeven)
            if (
                variant not in TACTICAL_VARIANTS
                and not did_partial
                and symbol not in partial_exited_syms
                and pos_qty >= 2
                and risk_r > 0
                and bar_high >= pos_entry + w_mv.partial_exit_r * risk_r
            ):
                partial_trigger = round(pos_entry + w_mv.partial_exit_r * risk_r, 2)
                bar_open = float(bar.get("open") or 0.0)
                partial_price = max(bar_open, partial_trigger)
                sell_qty = max(1, min(pos_qty - 1, int(pos_qty * w_mv.partial_exit_frac)))
                rem_qty = pos_qty - sell_qty
                p_costs = compute_costs(
                    pos_entry * sell_qty, partial_price * sell_qty, ProductType.DELIVERY
                ).total
                p_pnl = round((partial_price - pos_entry) * sell_qty - p_costs, 2)
                p_r = round((partial_price - pos_entry) / risk_r, 4)
                p_outcome_df = pl.DataFrame([{
                    "rec_id": f"P-{symbol}-{bar_d}-P1",
                    "symbol": symbol,
                    "arm": "DETERMINISTIC",
                    "horizon": pos_horizon,
                    "entry_date": opened_d,
                    "entry_price": pos_entry,
                    "exit_date": bar_d,
                    "exit_price": partial_price,
                    "barrier_hit": "UP",
                    "r_multiple": p_r,
                    "pnl_rupees": p_pnl,
                    "mae_r": 0.0,
                    "mfe_r": p_r,
                    "holding_days": max(0, (bar_d - opened_d).days),
                    "benchmark_ret": 0.0,
                    "stated_conf": 0.0,
                    "calibrated_p": 0.0,
                    "uniqueness_w": 1.0,
                    "regime": str(res.regime),
                    "degraded_mode": 0,
                    "knowledge_time": res.as_of,
                }], schema={
                    "rec_id": pl.Utf8,
                    "symbol": pl.Utf8,
                    "arm": pl.Utf8,
                    "horizon": pl.Utf8,
                    "entry_date": pl.Date,
                    "entry_price": pl.Float64,
                    "exit_date": pl.Date,
                    "exit_price": pl.Float64,
                    "barrier_hit": pl.Utf8,
                    "r_multiple": pl.Float32,
                    "pnl_rupees": pl.Float64,
                    "mae_r": pl.Float32,
                    "mfe_r": pl.Float32,
                    "holding_days": pl.UInt16,
                    "benchmark_ret": pl.Float32,
                    "stated_conf": pl.Float32,
                    "calibrated_p": pl.Float32,
                    "uniqueness_w": pl.Float32,
                    "regime": pl.Utf8,
                    "degraded_mode": pl.UInt8,
                    "knowledge_time": pl.Datetime("ms", "UTC"),
                })
                ch.insert_df("ev.outcomes", p_outcome_df)
                p_ev = LedgerEvent.create(
                    seq=curr_seq,
                    ts=res.as_of,
                    run_id=res.run_id,
                    kind=EventKind.EXIT_FILL,
                    payload={
                        "d": str(bar_d),
                        "symbol": symbol,
                        "side": "SELL",
                        "qty": sell_qty,
                        "remaining_qty": rem_qty,
                        "partial": True,
                        "price": partial_price,
                        "notional": round(sell_qty * partial_price, 2),
                        "cost_rupees": round(p_costs, 2),
                        "pnl_rupees": p_pnl,
                        "barrier_hit": "UP",
                        "note": f"partial exit (+{w_mv.partial_exit_r}R) on {bar_d}: sold {sell_qty}/{pos_qty} at {partial_price}",
                    },
                    prev_hash=curr_prev_hash,
                )
                ch.insert_df("ev.ledger_events", events_to_df([p_ev]))
                curr_seq += 1
                curr_prev_hash = p_ev.hash
                pos_qty = rem_qty
                did_partial = True
                partial_exited_syms.add(symbol)

        if exited:
            costs = compute_costs(pos_entry * pos_qty, exit_price * pos_qty, ProductType.DELIVERY).total
            pnl_rupees = round((exit_price - pos_entry) * pos_qty - costs, 2)

            pos_close_df = pl.DataFrame([{
                "as_of": res.as_of,
                "symbol": symbol,
                "industry": str(pos.get("industry") or ""),
                "qty": pos_qty,
                "entry": pos_entry,
                "last": exit_price,
                "stop": pos_stop,
                "target": pos_target,
                "opened": pos["opened"],
                "horizon": str(pos.get("horizon") or "SWING"),
                "sleeve": str(pos.get("sleeve") or "MOMENTUM_BREAKOUT"),
                "status": "CLOSED",
                "pnl": pnl_rupees,
            }], schema={
                "as_of": pl.Datetime("ms", "UTC"),
                "symbol": pl.Utf8,
                "industry": pl.Utf8,
                "qty": pl.UInt32,
                "entry": pl.Float64,
                "last": pl.Float64,
                "stop": pl.Float64,
                "target": pl.Float64,
                "opened": pl.Date,
                "horizon": pl.Utf8,
                "sleeve": pl.Utf8,
                "status": pl.Utf8,
                "pnl": pl.Float64,
            })
            ch.insert_df("ev.positions", pos_close_df)

            risk_unit = (pos_entry - pos_stop) if (pos_entry - pos_stop) > 0 else 1.0
            risk_unit = risk_r if risk_r > 0 else 1.0
            r_multiple = round((exit_price - pos_entry) / risk_unit, 4)
            holding_days = (exit_d - opened_d).days

            outcome_df = pl.DataFrame([{
                "rec_id": f"P-{symbol}-{exit_d}",
                "symbol": symbol,
                "arm": "DETERMINISTIC",
                "horizon": str(pos.get("horizon") or "SWING"),
                "entry_date": opened_d,
                "entry_price": pos_entry,
                "exit_date": exit_d,
                "exit_price": exit_price,
                "barrier_hit": barrier_hit,
                "r_multiple": r_multiple,
                "pnl_rupees": pnl_rupees,
                "mae_r": 0.0,
                "mfe_r": 0.0,
                "holding_days": max(0, holding_days),
                "benchmark_ret": 0.0,
                "stated_conf": 0.0,
                "calibrated_p": 0.0,
                "uniqueness_w": 1.0,
                "regime": res.regime.value if hasattr(res.regime, "value") else str(res.regime),
                "degraded_mode": 0,
                "knowledge_time": res.as_of,
            }], schema={
                "rec_id": pl.Utf8,
                "symbol": pl.Utf8,
                "arm": pl.Utf8,
                "horizon": pl.Utf8,
                "entry_date": pl.Date,
                "entry_price": pl.Float64,
                "exit_date": pl.Date,
                "exit_price": pl.Float64,
                "barrier_hit": pl.Utf8,
                "r_multiple": pl.Float32,
                "pnl_rupees": pl.Float64,
                "mae_r": pl.Float32,
                "mfe_r": pl.Float32,
                "holding_days": pl.UInt16,
                "benchmark_ret": pl.Float32,
                "stated_conf": pl.Float32,
                "calibrated_p": pl.Float32,
                "uniqueness_w": pl.Float32,
                "regime": pl.Utf8,
                "degraded_mode": pl.UInt8,
                "knowledge_time": pl.Datetime("ms", "UTC"),
            })
            ch.insert_df("ev.outcomes", outcome_df)

            event = LedgerEvent.create(
                seq=curr_seq,
                ts=res.as_of,
                run_id=res.run_id,
                kind=EventKind.EXIT_FILL,
                payload={
                    "d": str(exit_d),
                    "symbol": symbol,
                    "side": "SELL",
                    "qty": pos_qty,
                    "price": exit_price,
                    "notional": round(pos_qty * exit_price, 2),
                    "cost_rupees": round(costs, 2),
                    "pnl_rupees": pnl_rupees,
                    "barrier_hit": barrier_hit,
                    "note": exit_note,
                },
                prev_hash=curr_prev_hash,
            )
            ch.insert_df("ev.ledger_events", events_to_df([event]))
            curr_seq += 1
            curr_prev_hash = event.hash
            exited_symbols.add(symbol)
        else:
            effective_stop = pos_stop
            trail_notes: list[str] = []
            if rec and rec.get("action") == "HOLD":
                rec_stop = float(rec.get("stop") or 0.0)
                if rec_stop > effective_stop:
                    effective_stop = rec_stop
                    trail_notes.append(f"HOLD card stop {rec_stop}")
            # The backtest's daily trail, run on tonight's close only (as the backtest
            # does, after the session's exits) and only when the lot has a bar today --
            # the backtest skips a lot whose bar is missing. `max_high` is the highest
            # high since entry; `cur_stop` is the stop resting before tonight, as
            # `runner_stage_rules` reads `lot.stop` before the update.
            if last_bar_d == res.d:
                cand = trail_stop_candidate(
                    variant=variant, entry=pos_entry, cur_stop=pos_stop, max_high=max_high,
                    close=last_close, w=w_mv, bear_shock=bear_shock,
                    atr=sym_atr, initial_stop=init_stop,
                )
                if cand is not None and cand > effective_stop:
                    effective_stop = cand
                    trail_notes.append(
                        f"{variant} {'tactical 6%' if variant in TACTICAL_VARIANTS else 'ATR/BE runner'} trail "
                        f"off high {max_high}{' (bear-shock tightened)' if bear_shock and variant not in TACTICAL_VARIANTS else ''}"
                    )
            if effective_stop > pos_stop:
                event = LedgerEvent.create(
                    seq=curr_seq,
                    ts=res.as_of,
                    run_id=res.run_id,
                    kind=EventKind.STOP_TRAILED,
                    payload={
                        "d": str(res.d),
                        "symbol": symbol,
                        "prev_stop": pos_stop,
                        "new_stop": effective_stop,
                        "variant": variant,
                        "note": f"trailing stop raised to {effective_stop}: " + "; ".join(trail_notes),
                    },
                    prev_hash=curr_prev_hash,
                )
                ch.insert_df("ev.ledger_events", events_to_df([event]))
                curr_seq += 1
                curr_prev_hash = event.hash

            if last_close != float(pos["last"]) or effective_stop != pos_stop or did_partial:
                pos_update_df = pl.DataFrame([{
                    "as_of": res.as_of,
                    "symbol": symbol,
                    "industry": str(pos.get("industry") or ""),
                    "qty": pos_qty,
                    "entry": pos_entry,
                    "last": last_close,
                    "stop": effective_stop,
                    "target": pos_target,
                    "opened": pos["opened"],
                    "horizon": str(pos.get("horizon") or "SWING"),
                    "sleeve": str(pos.get("sleeve") or "MOMENTUM_BREAKOUT"),
                    "status": "OPEN",
                    "pnl": round((last_close - pos_entry) * pos_qty, 2),
                }], schema={
                    "as_of": pl.Datetime("ms", "UTC"),
                    "symbol": pl.Utf8,
                    "industry": pl.Utf8,
                    "qty": pl.UInt32,
                    "entry": pl.Float64,
                    "last": pl.Float64,
                    "stop": pl.Float64,
                    "target": pl.Float64,
                    "opened": pl.Date,
                    "horizon": pl.Utf8,
                    "sleeve": pl.Utf8,
                    "status": pl.Utf8,
                    "pnl": pl.Float64,
                })
                ch.insert_df("ev.positions", pos_update_df)

    # Step 1.5: Process SELL recommendation cards on currently open positions (e.g. ROTATE_WEAKEST, STOP_DISCIPLINE)
    if not res.recommendations.is_empty():
        sell_recs = {
            r["symbol"]: r
            for r in res.recommendations.iter_rows(named=True)
            if r.get("action") == "SELL"
        }
        for pos in open_pos:
            symbol = str(pos["symbol"])
            if symbol in sell_recs and symbol not in exited_symbols:
                rec = sell_recs[symbol]
                pos_qty = int(pos["qty"])
                pos_entry = float(pos["entry"])
                exit_price = float(pos["last"])
                pos_stop = float(pos["stop"])
                init_stop_s15 = initial_stops.get(symbol, pos_stop)
                risk_unit_s15 = (
                    (pos_entry - init_stop_s15)
                    if pos_entry > init_stop_s15
                    else (pos_entry * w_mv.initial_stop_pct)
                )
                afford_note = str(rec.get("afford_note") or "")
                if "TIME_STOP" in afford_note:
                    barrier_hit = "VERTICAL"
                elif "ROTATE" in afford_note:
                    barrier_hit = "ROTATE"
                elif "STOP_DISCIPLINE" in afford_note:
                    barrier_hit = "DOWN"
                elif "TREND_REVERSAL" in afford_note:
                    barrier_hit = "SIGNAL_SELL"
                else:
                    barrier_hit = "SIGNAL_SELL"

                costs = compute_costs(pos_entry * pos_qty, exit_price * pos_qty, ProductType.DELIVERY).total
                pnl_rupees = round((exit_price - pos_entry) * pos_qty - costs, 2)

                pos_close_df = pl.DataFrame([{
                    "as_of": res.as_of,
                    "symbol": symbol,
                    "industry": str(pos.get("industry") or ""),
                    "qty": pos_qty,
                    "entry": pos_entry,
                    "last": exit_price,
                    "stop": pos_stop,
                    "target": float(pos.get("target") or 0.0),
                    "opened": pos["opened"],
                    "horizon": str(pos.get("horizon") or "SWING"),
                    "sleeve": str(pos.get("sleeve") or "MOMENTUM_BREAKOUT"),
                    "status": "CLOSED",
                    "pnl": pnl_rupees,
                }], schema={
                    "as_of": pl.Datetime("ms", "UTC"),
                    "symbol": pl.Utf8,
                    "industry": pl.Utf8,
                    "qty": pl.UInt32,
                    "entry": pl.Float64,
                    "last": pl.Float64,
                    "stop": pl.Float64,
                    "target": pl.Float64,
                    "opened": pl.Date,
                    "horizon": pl.Utf8,
                    "sleeve": pl.Utf8,
                    "status": pl.Utf8,
                    "pnl": pl.Float64,
                })
                ch.insert_df("ev.positions", pos_close_df)

                risk_unit = (pos_entry - pos_stop) if (pos_entry - pos_stop) > 0 else 1.0
                risk_unit = risk_unit_s15 if risk_unit_s15 > 0 else 1.0
                r_multiple = round((exit_price - pos_entry) / risk_unit, 4)
                opened_d = pos["opened"] if isinstance(pos["opened"], date) else datetime.strptime(str(pos["opened"]), "%Y-%m-%d").date()
                holding_days = (res.d - opened_d).days

                outcome_df = pl.DataFrame([{
                    "rec_id": f"P-{symbol}-{res.d}",
                    "symbol": symbol,
                    "arm": "DETERMINISTIC",
                    "horizon": str(pos.get("horizon") or "SWING"),
                    "entry_date": opened_d,
                    "entry_price": pos_entry,
                    "exit_date": res.d,
                    "exit_price": exit_price,
                    "barrier_hit": barrier_hit,
                    "r_multiple": r_multiple,
                    "pnl_rupees": pnl_rupees,
                    "mae_r": 0.0,
                    "mfe_r": 0.0,
                    "holding_days": max(0, holding_days),
                    "benchmark_ret": 0.0,
                    "stated_conf": 0.0,
                    "calibrated_p": 0.0,
                    "uniqueness_w": 1.0,
                    "regime": res.regime.value if hasattr(res.regime, "value") else str(res.regime),
                    "degraded_mode": 0,
                    "knowledge_time": res.as_of,
                }], schema={
                    "rec_id": pl.Utf8,
                    "symbol": pl.Utf8,
                    "arm": pl.Utf8,
                    "horizon": pl.Utf8,
                    "entry_date": pl.Date,
                    "entry_price": pl.Float64,
                    "exit_date": pl.Date,
                    "exit_price": pl.Float64,
                    "barrier_hit": pl.Utf8,
                    "r_multiple": pl.Float32,
                    "pnl_rupees": pl.Float64,
                    "mae_r": pl.Float32,
                    "mfe_r": pl.Float32,
                    "holding_days": pl.UInt16,
                    "benchmark_ret": pl.Float32,
                    "stated_conf": pl.Float32,
                    "calibrated_p": pl.Float32,
                    "uniqueness_w": pl.Float32,
                    "regime": pl.Utf8,
                    "degraded_mode": pl.UInt8,
                    "knowledge_time": pl.Datetime("ms", "UTC"),
                })
                ch.insert_df("ev.outcomes", outcome_df)

                event = LedgerEvent.create(
                    seq=curr_seq,
                    ts=res.as_of,
                    run_id=res.run_id,
                    kind=EventKind.EXIT_FILL,
                    payload={
                        "d": str(res.d),
                        "symbol": symbol,
                        "side": "SELL",
                        "qty": pos_qty,
                        "price": exit_price,
                        "notional": round(pos_qty * exit_price, 2),
                        "cost_rupees": round(costs, 2),
                        "pnl_rupees": pnl_rupees,
                        "barrier_hit": barrier_hit,
                        "note": f"auto-exit on recommendation: {afford_note or barrier_hit}",
                    },
                    prev_hash=curr_prev_hash,
                )
                ch.insert_df("ev.ledger_events", events_to_df([event]))
                curr_seq += 1
                curr_prev_hash = event.hash
                exited_symbols.add(symbol)

    # Step 1.6: TIER-04 daily principal heat stop ratchet on surviving open positions.
    # `heat_ratchet_stops` is the backtest's block verbatim (trigger 6.94%, scale to
    # 6.90%, ref min(entry, close), new stop < close * 0.995). The previous live code
    # used `risk.clamp_portfolio_principal_heat` at the entry cap (6.85%), with ceil
    # rounding and no close guard -- it ratcheted earlier and could set a stop a paisa
    # under the close, which the backtest never does.
    try:
        pf_mid = current_portfolio(ch, as_of=a_run)
        new_stops = heat_ratchet_stops(pf_mid.positions, pf_mid.equity)
        if new_stops:
            clamp_ts = res.as_of + timedelta(milliseconds=1)
            for orig_p in pf_mid.positions:
                if orig_p.symbol not in new_stops:
                    continue
                new_p = replace(orig_p, stop=new_stops[orig_p.symbol])
                new_stop_r = round(new_p.stop, 2)
                if new_stop_r > round(orig_p.stop, 2):
                    pos_clamp_df = pl.DataFrame([{
                        "as_of": clamp_ts,
                        "symbol": new_p.symbol,
                        "industry": new_p.industry,
                        "qty": new_p.qty,
                        "entry": new_p.entry,
                        "last": new_p.last,
                        "stop": new_stop_r,
                        "target": new_p.target,
                        "opened": new_p.opened,
                        "horizon": new_p.horizon,
                        "sleeve": new_p.sleeve or "MOMENTUM_BREAKOUT",
                        "status": "OPEN",
                        "pnl": round((new_p.last - new_p.entry) * new_p.qty, 2),
                    }], schema={
                        "as_of": pl.Datetime("ms", "UTC"),
                        "symbol": pl.Utf8,
                        "industry": pl.Utf8,
                        "qty": pl.UInt32,
                        "entry": pl.Float64,
                        "last": pl.Float64,
                        "stop": pl.Float64,
                        "target": pl.Float64,
                        "opened": pl.Date,
                        "horizon": pl.Utf8,
                        "sleeve": pl.Utf8,
                        "status": pl.Utf8,
                        "pnl": pl.Float64,
                    })
                    ch.insert_df("ev.positions", pos_clamp_df)
                    event = LedgerEvent.create(
                        seq=curr_seq,
                        ts=clamp_ts,
                        run_id=res.run_id,
                        kind=EventKind.STOP_TRAILED,
                        payload={
                            "d": str(res.d),
                            "symbol": new_p.symbol,
                            "prev_stop": round(orig_p.stop, 2),
                            "new_stop": new_stop_r,
                            "note": "TIER-04 portfolio principal heat stop ratchet",
                        },
                        prev_hash=curr_prev_hash,
                    )
                    ch.insert_df("ev.ledger_events", events_to_df([event]))
                    curr_seq += 1
                    curr_prev_hash = event.hash
    except Exception as e:  # noqa: BLE001
        log.warning("could not apply TIER-04 heat stop ratchet: %s", e)

    # Step 1.8: Resolve past recommendations against historical paths for learning feedback loop
    try:
        resolved_count = resolve_past_recommendations(ch, bars, res.d, res.as_of)
        if resolved_count:
            log.info("resolved %d past recommendations on %s", resolved_count, res.d)
    except Exception as e:  # noqa: BLE001
        log.warning("could not resolve past recommendations: %s", e)

    # Step 2: Auto-enter tonight's BUY recommendations under 4-Tier Risk Engine
    if auto_buy and not res.recommendations.is_empty():
        pf_pre_buy = current_portfolio(ch, as_of=a_run)
        max_positions = w_mv.tiered_max_positions
        max_per_ind = w_mv.tiered_max_per_industry
        max_ind_heat_rs = TIERED_DEFAULT.max_industry_heat_pct * pf_pre_buy.equity
        max_port_heat_rs = w_mv.tiered_max_portfolio_heat_pct * pf_pre_buy.equity
        avail_cash = pf_pre_buy.cash - pf_pre_buy.equity * TIERED_DEFAULT.cash_floor_pct

        open_symbols = {p.symbol for p in pf_pre_buy.positions}
        ind_counts: dict[str, int] = {}
        ind_heat_rs: dict[str, float] = {}
        horizon_slots: dict[str, int] = {"POSITIONAL": 0, "SWING": 0}
        horizon_notional: dict[str, float] = {"POSITIONAL": 0.0, "SWING": 0.0}
        horizon_heat_rs: dict[str, float] = {"POSITIONAL": 0.0, "SWING": 0.0}
        for p in pf_pre_buy.positions:
            ind_counts[p.industry] = ind_counts.get(p.industry, 0) + 1
            ind_heat_rs[p.industry] = ind_heat_rs.get(p.industry, 0.0) + p.principal_risk_rupees
            h_key = "SWING" if p.horizon == "SWING" else "POSITIONAL"
            horizon_slots[h_key] += 1
            horizon_notional[h_key] += p.notional
            horizon_heat_rs[h_key] += p.principal_risk_rupees
        cur_heat_rs = pf_pre_buy.principal_heat

        from ta_ledger.adaptive_risk import dynamic_sleeve_budgets
        from ta_quant.regime import regime_on

        idx_reg_now = regime_on(
            load_index_regime(ch, res.d, a_run), res.d
        )[0] if pf_pre_buy.equity > 0 else None
        sleeve_budgets = dynamic_sleeve_budgets(
            regime=idx_reg_now or res.regime,
            index_vol_annual=0.14,
        )

        for rec in res.recommendations.iter_rows(named=True):
            if rec["action"] != "BUY" or int(rec.get("qty") or 0) <= 0:
                continue
            sym = str(rec["symbol"])
            ind = str(rec.get("industry") or "")
            if sym in open_symbols or len(open_symbols) >= max_positions:
                continue
            if ind_counts.get(ind, 0) >= max_per_ind:
                continue
            entry_price = round((float(rec["entry_lo"]) + float(rec["entry_hi"])) / 2.0, 2)
            qty = int(rec["qty"])
            stop = float(rec["stop"])
            rec_horizon = str(rec.get("horizon") or "SWING")
            rec_sleeve = str(rec.get("sleeve") or "MOMENTUM_BREAKOUT")
            rec_variant = variant_of(rec_sleeve, rec.get("reasons"))
            card_target = float(rec.get("target") or 0.0)
            # ATR-capped execution target: min(2.2, 1 + 4*ATR/price) when ATR is available.
            rec_atr = _symbol_atr14(bars, sym, res.d)
            exec_target = round(
                entry_price * exec_target_multiple(rec_variant, w_mv, atr=rec_atr, price=entry_price),
                2,
            )
            notional = round(qty * entry_price, 2)
            rec_notional = float(rec.get("notional") or 0.0)
            # I-11: the card's qty is the sizing decision. The fill is that qty at the
            # entry price; if it lands under the variant's floor (V1 Rs 25k, tactical
            # Rs 20k -- the backtest's split) or above what the card sized (the card's
            # risk/heat budgets were computed on that notional, plus the entry band),
            # the entry is REJECTED. Never resized up into compliance.
            floor = min_entry_notional(rec_variant)
            if notional < floor:
                log.info("skip BUY %s: %s fill notional Rs %.0f < Rs %.0f floor (I-11)",
                         sym, rec_variant, notional, floor)
                continue
            if rec_notional > 0 and notional > rec_notional * (1.0 + w_mv.entry_band_pct) + 1.0:
                log.info("skip BUY %s: fill notional Rs %.0f exceeds card notional Rs %.0f",
                         sym, notional, rec_notional)
                continue
            trade_risk_rs = max(0.0, (entry_price - stop) * qty)
            h_key = "SWING" if rec_horizon == "SWING" else "POSITIONAL"
            h_budget = sleeve_budgets[h_key]
            if (
                horizon_slots[h_key] >= int(h_budget["slot_cap"])
                or horizon_notional[h_key] + notional > pf_pre_buy.equity * h_budget["equity_cap_pct"] + 1.0
                or horizon_heat_rs[h_key] + trade_risk_rs > pf_pre_buy.equity * h_budget["heat_cap_pct"] + 1.0
            ):
                log.info(
                    "skip BUY %s: %s sleeve cap reached (slots=%d/%d, eq=%.1f%%/%.1f%%)",
                    sym, h_key, horizon_slots[h_key], int(h_budget["slot_cap"]),
                    (horizon_notional[h_key] / max(pf_pre_buy.equity, 1.0)) * 100,
                    h_budget["equity_cap_pct"] * 100,
                )
                continue
            if (
                notional * ENTRY_CASH_BUFFER > avail_cash
                or ind_heat_rs.get(ind, 0.0) + trade_risk_rs > max_ind_heat_rs + 1.0
                or cur_heat_rs + trade_risk_rs > max_port_heat_rs + 1.0
            ):
                continue

            pos_entry_df = pl.DataFrame([{
                "as_of": res.as_of,
                "symbol": sym,
                "industry": ind,
                "qty": qty,
                "entry": entry_price,
                "last": entry_price,
                "stop": stop,
                "target": exec_target,
                "opened": res.d,
                "horizon": rec_horizon,
                "sleeve": rec_sleeve,
                "status": "OPEN",
                "pnl": 0.0,
            }], schema={
                "as_of": pl.Datetime("ms", "UTC"),
                "symbol": pl.Utf8,
                "industry": pl.Utf8,
                "qty": pl.UInt32,
                "entry": pl.Float64,
                "last": pl.Float64,
                "stop": pl.Float64,
                "target": pl.Float64,
                "opened": pl.Date,
                "horizon": pl.Utf8,
                "sleeve": pl.Utf8,
                "status": pl.Utf8,
                "pnl": pl.Float64,
            })
            ch.insert_df("ev.positions", pos_entry_df)

            event = LedgerEvent.create(
                seq=curr_seq,
                ts=res.as_of,
                run_id=res.run_id,
                kind=EventKind.ENTRY_FILL,
                payload={
                    "d": str(res.d),
                    "symbol": sym,
                    "side": "BUY",
                    "qty": qty,
                    "price": entry_price,
                    "notional": notional,
                    "stop": stop,
                    "target": card_target,
                    "exec_target": exec_target,
                    "variant": rec_variant,
                    "rec_notional": rec_notional,
                    "note": f"auto-executed BUY ({rec.get('afford_note') or 'MetaVoter 4-Tier Risk'})",
                },
                prev_hash=curr_prev_hash,
            )
            ch.insert_df("ev.ledger_events", events_to_df([event]))
            curr_seq += 1
            curr_prev_hash = event.hash
            open_symbols.add(sym)
            ind_counts[ind] = ind_counts.get(ind, 0) + 1
            ind_heat_rs[ind] = ind_heat_rs.get(ind, 0.0) + trade_risk_rs
            horizon_slots[h_key] += 1
            horizon_notional[h_key] += notional
            horizon_heat_rs[h_key] += trade_risk_rs
            cur_heat_rs += trade_risk_rs
            avail_cash -= notional * ENTRY_CASH_BUFFER

    # Step 3: Record ev.equity_daily snapshot for res.d
    try:
        pf_now = current_portfolio(ch)
        eq_df = pl.DataFrame([{
            "d": res.d,
            "arm": "DETERMINISTIC",
            "equity": float(pf_now.equity),
            "cash": float(pf_now.cash),
            "deployed": float(pf_now.deployed),
            "heat_pct": float(pf_now.principal_heat_pct),
            "drawdown": float(pf_now.drawdown_pct),
            "watermark": float(pf_now.watermark),
        }], schema={
            "d": pl.Date,
            "arm": pl.Utf8,
            "equity": pl.Float64,
            "cash": pl.Float64,
            "deployed": pl.Float64,
            "heat_pct": pl.Float32,
            "drawdown": pl.Float32,
            "watermark": pl.Float64,
        })
        ch.insert_df("ev.equity_daily", eq_df)
    except Exception as e:  # noqa: BLE001
        log.warning("could not record equity snapshot: %s", e)


def _stamp(df: pl.DataFrame, res: RunResult) -> pl.DataFrame:
    kt = res.as_of.replace(tzinfo=UTC)
    return df.with_columns(
        pl.lit(res.as_of).cast(pl.Datetime("ms", "UTC")).alias("as_of"),
        pl.lit(res.run_id).alias("run_id"),
        pl.lit(kt).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time"),
    )


def persist(ch: GuardedClient, res: RunResult) -> dict[str, int]:
    """Write the run's outputs. Each table is independent, so one failure does
    not lose the others -- a missing heat map is better than a missing run."""
    out: dict[str, int] = {}
    kt = res.as_of.replace(tzinfo=UTC)

    def write(table: str, df: pl.DataFrame, cols: list[str]) -> None:
        if df.is_empty():
            out[table] = 0
            return
        try:
            out[table] = ch.insert_df(table, df.select(cols))
        except Exception as e:  # noqa: BLE001
            log.error("write %s failed: %s", table, e)
            out[table] = -1

    if not res.sector.is_empty():
        sec = res.sector.with_columns(
            pl.lit(kt).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time"),
            pl.col("n_symbols").cast(pl.UInt16),
            pl.col("adv_count").cast(pl.UInt16), pl.col("dec_count").cast(pl.UInt16),
            *[pl.col(c).cast(pl.Float32) for c in
              ("cap_weighted_ret", "median_ret", "breadth_pct", "move_z", "rs_21d")],
        )
        write("md.sector_daily", sec, [
            "d", "industry", "n_symbols", "turnover", "cap_weighted_ret", "median_ret",
            "breadth_pct", "adv_count", "dec_count", "move_z", "rs_21d", "knowledge_time"])

    if not res.breadth.is_empty():
        br = res.breadth.with_columns(
            pl.lit(kt).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time"),
            pl.col("n_symbols").cast(pl.UInt16),
            pl.col("advancers").cast(pl.UInt16), pl.col("decliners").cast(pl.UInt16),
            *[pl.col(c).cast(pl.Float32) for c in
              ("pct_above_sma50", "pct_above_sma200", "ret_dispersion_xs", "median_ret")],
        )
        write("md.breadth_daily", br, [
            "d", "universe", "n_symbols", "advancers", "decliners", "pct_above_sma50",
            "pct_above_sma200", "ret_dispersion_xs", "median_ret", "knowledge_time"])

    if not res.trend.is_empty():
        tr = res.trend.with_columns(
            pl.lit(kt).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time"),
            pl.lit(0.0).cast(pl.Float32).alias("rs_vs_bench_63"),
            pl.col("flips_63d").cast(pl.UInt16),
            pl.col("trend_enum_version").cast(pl.UInt16),
            *[pl.col(c).cast(pl.Float32) for c in
              ("t_drift_20", "t_drift_63", "t_drift_252", "er_20", "er_63", "er_252",
               "adx14", "adx_delta_10")],
        )
        write("md.trend_1d", tr, [
            "d", "symbol", "trend_20", "trend_63", "trend_252",
            "t_drift_20", "t_drift_63", "t_drift_252", "er_20", "er_63", "er_252",
            "adx14", "adx_delta_10", "flips_63d", "rs_vs_bench_63",
            "trend_enum_version", "knowledge_time"])

    if not res.recommendations.is_empty():
        rec = _stamp(res.recommendations, res).with_columns(
            pl.col("qty").cast(pl.UInt32),
            pl.col("would_qty").cast(pl.UInt32),
            pl.col("barrier_wide").cast(pl.UInt8),
            *[pl.col(c).cast(pl.Float32) for c in
              ("risk_pct", "rr", "cost_bps", "expectancy_atr", "composite", "n_eff")],
            *[pl.col(c).cast(pl.Float32) for c in ("p_up", "p_dn", "p_vert", "ci_lo", "ci_hi")],
        )
        write("ev.recommendations", rec, [
            "as_of", "run_id", "rec_id", "d", "symbol", "name", "industry", "arm",
            "action", "sleeve", "horizon", "entry_lo", "entry_hi", "stop", "target",
            "qty", "notional", "would_qty", "would_notional", "would_risk_rupees",
            "afford_note", "risk_rupees", "risk_pct", "rr", "atr14", "cost_bps",
            "expectancy_atr", "composite", "reasons", "trend_20", "trend_63", "trend_252",
            "ind_trend_20", "ind_trend_63", "ind_trend_252",
            "barrier_wide", "barrier_state", "p_up", "p_dn",
            "p_vert", "ci_lo", "ci_hi", "n_eff", "barrier_reason", "knowledge_time"])

    if not res.rejections.is_empty():
        rej = res.rejections.with_columns(
            pl.lit(res.as_of).cast(pl.Datetime("ms", "UTC")).alias("as_of"),
            pl.lit(res.run_id).alias("run_id"), pl.lit(res.d).alias("d"),
        )
        write("ev.rejections", rej, ["as_of", "run_id", "d", "symbol", "rule_id",
                                     "reason", "detail"])

    log.info("persisted: %s", out)
    return out


def execute_backtest(
    sessions: int = 126, *, persist_results: bool = True, arm: str = "FROZEN_CONTROL",
    regime_filter: bool = False, run_id: str | None = None, entry_block: Any = None,
) -> dict[str, Any]:
    """Execute historical backtest over recent sessions and optionally persist equity curve.

    `arm="FROZEN_CONTROL"` is the day-1 rule set and is what the Honesty view
    shows. `regime_filter=True` runs the ADR-0004 candidate (index regime +
    REG-01 bear block) for research; it is report-only, never persisted, so a
    rejected rule can never overwrite the control's curve. `arm="DETERMINISTIC"`
    is report-only too: writing it would splice a simulation into the real
    paper book (I-23).

    Every control or regime-filter run is also recorded in ev.backtest_runs
    under its requested `sessions` window, so each window keeps its own last
    result. `run_id` pairs the control and variant lines of one request.
    """
    from ta_core.enums import Arm

    arm_obj = Arm(arm)
    if arm_obj not in (Arm.FROZEN_CONTROL, Arm.DETERMINISTIC):
        raise ValueError(f"backtest supports FROZEN_CONTROL or DETERMINISTIC, not {arm}")
    if arm_obj is Arm.DETERMINISTIC or regime_filter:
        persist_results = False

    from .backtest.engine import run_backtest
    from .stats import min_trl

    with GuardedClient() as ch:
        d = latest_session(ch)
        a = AsOf(datetime.now(UTC))
        bars, members = load_panel_inputs(ch, d, a=a, lookback=max(420, sessions + 320))

        n500 = members.filter(pl.col("index_name") == "NIFTY500")["symbol"].to_list() if not members.is_empty() else []
        ref_bars = bars.filter(pl.col("symbol").is_in(n500)) if n500 else bars
        sorted_dates = sorted(ref_bars["d"].unique().to_list())
        start_date = sorted_dates[-sessions] if len(sorted_dates) > sessions else (sorted_dates[0] if sorted_dates else None)

        # For FROZEN_CONTROL v1: filter to Nifty 500 only.
        # For DETERMINISTIC v2: keep all EQ bars over the same session calendar (Zero-Survivorship PIT Top-350).
        if arm_obj is Arm.FROZEN_CONTROL and not regime_filter:
            if n500:
                bars = ref_bars
        else:
            bars = bars.filter((pl.col("series") == "EQ") & pl.col("d").is_in(sorted_dates)) if sorted_dates else bars.filter(pl.col("series") == "EQ")

        # The regime series is loaded for every run: it gates trades only when
        # regime_filter is set, but it is also stamped on each curve point so
        # the chart can say what the market was doing on any day.
        regime_info = load_index_regime(ch, d, a)
        if regime_filter and entry_block is None:
            # The page's comparison line is the LIVE rules: MetaVoter + 4-Tier Risk.
            entry_block = LIVE_ENTRY_BLOCK
        index_regime = regime_info

        # Determine effective strategy version and parameters
        if arm_obj is Arm.DETERMINISTIC or regime_filter:
            # v2 MetaVoter + 4-Tier Risk with PIT liquidity, 5 logged variants, full warmup
            try:
                idx_bars = ch.query_pit(
                    "md.index_1d", a,
                    columns="d, index_name, open, high, low, close",
                    where=f"index_name = '{BENCHMARK_INDEX}' AND d <= '{d}'",
                    order_by="d",
                )
            except Exception as e:  # noqa: BLE001
                log.warning("could not load index_bars for MetaVoter regime: %s", e)
                idx_bars = None
            try:
                vix_bars = ch.query_pit(
                    "md.index_1d", a,
                    columns="d, index_name, close",
                    where=f"index_name = 'India VIX' AND d <= '{d}'",
                    order_by="d",
                )
            except Exception as e:  # noqa: BLE001
                log.warning("could not load vix_bars for MetaVoter regime: %s", e)
                vix_bars = None
            eff_block = entry_block if entry_block is not None else LIVE_ENTRY_BLOCK
            res = run_backtest(
                bars,
                members,
                start_date=start_date,
                end_date=d,
                arm=Arm.DETERMINISTIC,
                warmup_sessions=40,
                index_regime=index_regime,
                entry_block=eff_block,
                strategy_version=LIVE_STRATEGY_VERSION,
                use_pit_liquidity=True,
                n_trials=5,
                index_bars=idx_bars,
                vix_bars=vix_bars,
            )
        else:
            # FROZEN_CONTROL v1 mode: preserve 100% original behavior
            res = run_backtest(
                bars,
                members,
                start_date=start_date,
                end_date=d,
                arm=arm_obj,
                warmup_sessions=40,
                index_regime=index_regime,
                entry_block=entry_block,
                strategy_version="v1",
                use_pit_liquidity=False,
            )

        if persist_results and res.equity_curve:
            eq_df = (
                res.equity_curve
                if isinstance(res.equity_curve, pl.DataFrame)
                else pl.DataFrame(res.equity_curve)
            )
            if not eq_df.is_empty():
                if "drawdown_pct" in eq_df.columns and "drawdown" not in eq_df.columns:
                    eq_df = eq_df.rename({"drawdown_pct": "drawdown"})
                eq_to_write = eq_df.with_columns(
                    pl.col("d").str.to_date() if eq_df.schema["d"] == pl.Utf8 else pl.col("d").cast(pl.Date),
                    pl.lit("FROZEN_CONTROL").cast(pl.Utf8).alias("arm"),
                    pl.col("equity").cast(pl.Float64),
                    pl.col("cash").cast(pl.Float64),
                    pl.col("deployed").cast(pl.Float64),
                    pl.col("heat_pct").cast(pl.Float32),
                    pl.col("drawdown").cast(pl.Float32),
                    pl.col("watermark").cast(pl.Float64),
                ).select(["d", "arm", "equity", "cash", "deployed", "heat_pct", "drawdown", "watermark"])
                try:
                    ch.command("ALTER TABLE ev.equity_daily DELETE WHERE arm = 'FROZEN_CONTROL' SETTINGS mutations_sync = 1")
                    ch.insert_df("ev.equity_daily", eq_to_write)
                except Exception as e:  # noqa: BLE001
                    log.warning("failed to persist equity curve: %s", e)

            if res.outcomes:
                try:
                    ch.command("ALTER TABLE ev.outcomes DELETE WHERE arm = 'FROZEN_CONTROL' SETTINGS mutations_sync = 1")
                    out_rows = [
                        {
                            "rec_id": str(o["rec_id"]),
                            "symbol": str(o["symbol"]),
                            "arm": "FROZEN_CONTROL",
                            "horizon": str(o.get("horizon") or "SWING"),
                            "entry_date": datetime.strptime(str(o["entry_date"]), "%Y-%m-%d").date() if isinstance(o["entry_date"], str) else o["entry_date"],
                            "entry_price": float(o["entry_price"]),
                            "exit_date": datetime.strptime(str(o["exit_date"]), "%Y-%m-%d").date() if isinstance(o["exit_date"], str) else o["exit_date"],
                            "exit_price": float(o["exit_price"]),
                            "barrier_hit": str(o["barrier_hit"]),
                            "r_multiple": float(o["r_multiple"]),
                            "pnl_rupees": float(o["pnl_rupees"]),
                            "mae_r": float(o.get("mae_r") or 0.0),
                            "mfe_r": float(o.get("mfe_r") or 0.0),
                            "holding_days": max(0, int(o.get("holding_days") or 0)),
                            "benchmark_ret": 0.0,
                            "stated_conf": 0.0,
                            "calibrated_p": 0.0,
                            "uniqueness_w": 1.0,
                            "regime": "UNKNOWN",
                            "degraded_mode": 0,
                            "knowledge_time": a.ts,
                        }
                        for o in res.outcomes
                    ]
                    out_df = pl.DataFrame(out_rows, schema={
                        "rec_id": pl.Utf8,
                        "symbol": pl.Utf8,
                        "arm": pl.Utf8,
                        "horizon": pl.Utf8,
                        "entry_date": pl.Date,
                        "entry_price": pl.Float64,
                        "exit_date": pl.Date,
                        "exit_price": pl.Float64,
                        "barrier_hit": pl.Utf8,
                        "r_multiple": pl.Float32,
                        "pnl_rupees": pl.Float64,
                        "mae_r": pl.Float32,
                        "mfe_r": pl.Float32,
                        "holding_days": pl.UInt16,
                        "benchmark_ret": pl.Float32,
                        "stated_conf": pl.Float32,
                        "calibrated_p": pl.Float32,
                        "uniqueness_w": pl.Float32,
                        "regime": pl.Utf8,
                        "degraded_mode": pl.UInt8,
                        "knowledge_time": pl.Datetime("ms", "UTC"),
                    })
                    ch.insert_df("ev.outcomes", out_df)
                except Exception as e:  # noqa: BLE001
                    log.warning("failed to persist backtest outcomes: %s", e)

        s = res.stats
        sim = _forward_simulation(res)
        # min_trl counts observations, so it needs the per-session Sharpe, not the annualised one.
        daily_sr = s.sharpe_annualised / (252.0 ** 0.5)
        m_trl = min_trl(daily_sr) if daily_sr > 0 else 0.0
        min_trl_val = float(round(m_trl, 1)) if m_trl != float("inf") else 0.0
        line = "REGIME_FILTER" if regime_filter else (
            "FROZEN_CONTROL" if arm_obj is Arm.FROZEN_CONTROL and entry_block is None else None)
        if line is not None and (regime_filter or persist_results):
            _persist_run(
                ch, res, a, run_id=run_id or f"BT-{a.ts:%Y%m%dT%H%M%S%f}", line=line, sessions=sessions,
                sim=sim, regime=regime_info,
                min_trl_val=(float(round(m_trl, 1)) if 0 < m_trl != float("inf") else None),
            )
        return {
            "start_date": str(res.start_date),
            "end_date": str(res.end_date),
            "n_sessions": int(s.n_sessions),
            "initial_equity": float(res.initial_equity),
            "final_equity": float(res.final_equity),
            "total_return_pct": float(s.total_return_pct),
            "n_trades": int(s.n_trades),
            "win_rate": float(s.hit_rate),
            "sharpe": float(s.sharpe_annualised),
            "psr": float(s.psr),
            "dsr": float(s.dsr),
            "min_trl": min_trl_val,
            "simulation_status": sim.status,
            "benchmark_index": BENCHMARK_INDEX,
            "benchmark_return_pct": benchmark_return(ch, a, res.start_date, res.end_date),
        }


def _forward_simulation(res: Any) -> Any:
    """Block-bootstrap the backtest's realised daily returns (I-27).

    Starts from the initial capital so an N-session backtest yields N daily
    returns -- otherwise the first session's P&L is dropped and a run of
    exactly SIM_MIN_DAYS sessions is refused as one short.
    """
    from .stats import block_bootstrap_forward

    eq = res.equity_curve if isinstance(res.equity_curve, pl.DataFrame) else pl.DataFrame(res.equity_curve)
    equity = [float(res.initial_equity)] + (eq["equity"].cast(pl.Float64).to_list() if eq.height else [])
    rets = [equity[i] / equity[i - 1] - 1.0 for i in range(1, len(equity)) if equity[i - 1] > 0]
    return block_bootstrap_forward(rets, n_trades=len(res.outcomes))


def _persist_run(
    ch: GuardedClient, res: Any, a: AsOf, *, run_id: str, line: str, sessions: int,
    sim: Any, regime: pl.DataFrame | None, min_trl_val: float | None,
) -> None:
    """Record one backtest line in ev.backtest_runs, keyed by its window.

    The Calibration page shows the latest row for the selected window, so a
    252-session result is still there after a 1250-session run. Statistics are
    the job's own -- the API used to recompute them from the curve and showed
    a different Sharpe than the CLI for the same run. Never ev.equity_daily
    for a variant (I-28).
    """
    from .regime import regime_on

    eq = res.equity_curve if isinstance(res.equity_curve, pl.DataFrame) else pl.DataFrame(res.equity_curve)
    if eq.is_empty():
        return
    ds = [x if isinstance(x, date) else datetime.strptime(str(x), "%Y-%m-%d").date() for x in eq["d"].to_list()]
    if regime is not None and not regime.is_empty():
        index_regimes = [regime_on(regime, x)[0].value for x in ds]
    else:
        index_regimes = ["UNKNOWN"] * len(ds)
    # The breadth regime is what set this run's caps; recorded by the engine.
    rmap = getattr(res, "regimes", None) or {}
    regimes = [rmap.get(x, "UNKNOWN") for x in ds]
    dd_col = "drawdown_pct" if "drawdown_pct" in eq.columns else ("drawdown" if "drawdown" in eq.columns else None)
    st = res.stats
    bench = benchmark_return(ch, a, ds[0], ds[-1])
    row = pl.DataFrame([{
        "run_id": run_id, "run_ts": a.ts, "line": line, "sessions": int(sessions),
        "bench_index": BENCHMARK_INDEX, "bench_return": bench,
        "excess_return": (float(st.total_return_pct) - bench) if bench is not None else None,
        "start_d": ds[0], "end_d": ds[-1], "n_sessions": len(ds), "n_trades": int(st.n_trades),
        "initial_equity": float(res.initial_equity), "final_equity": float(res.final_equity),
        "total_return": float(st.total_return_pct), "sharpe": float(st.sharpe_annualised),
        "psr": float(st.psr), "dsr": float(st.dsr), "min_trl": min_trl_val,
        "win_rate": float(st.hit_rate), "max_drawdown": float(st.max_drawdown_pct),
        "sim_status": sim.status, "sim_horizon": sim.horizon, "sim_block_len": sim.block_len,
        "sim_n_paths": sim.n_paths, "sim_p_lo": sim.p_lo, "sim_p_hi": sim.p_hi, "sim_p_loss": sim.p_loss,
        "sim_hist_lo": [b for b, _ in sim.histogram], "sim_hist_count": [c for _, c in sim.histogram],
        "curve_d": ds, "curve_equity": eq["equity"].cast(pl.Float64).to_list(),
        "curve_drawdown": eq[dd_col].cast(pl.Float32).to_list() if dd_col else [0.0] * len(ds),
        "curve_heat": eq["heat_pct"].cast(pl.Float32).to_list() if "heat_pct" in eq.columns else [0.0] * len(ds),
        "curve_regime": regimes, "curve_index_regime": index_regimes,
    }], schema={
        "run_id": pl.Utf8, "run_ts": pl.Datetime("ms", "UTC"), "line": pl.Utf8, "sessions": pl.UInt32,
        "bench_index": pl.Utf8, "bench_return": pl.Float32, "excess_return": pl.Float32,
        "start_d": pl.Date, "end_d": pl.Date, "n_sessions": pl.UInt32, "n_trades": pl.UInt32,
        "initial_equity": pl.Float64, "final_equity": pl.Float64, "total_return": pl.Float32,
        "sharpe": pl.Float32, "psr": pl.Float32, "dsr": pl.Float32, "min_trl": pl.Float32,
        "win_rate": pl.Float32, "max_drawdown": pl.Float32, "sim_status": pl.Utf8,
        "sim_horizon": pl.UInt16, "sim_block_len": pl.UInt16, "sim_n_paths": pl.UInt32,
        "sim_p_lo": pl.Float32, "sim_p_hi": pl.Float32, "sim_p_loss": pl.Float32,
        "sim_hist_lo": pl.List(pl.Float32), "sim_hist_count": pl.List(pl.UInt32),
        "curve_d": pl.List(pl.Date), "curve_equity": pl.List(pl.Float64),
        "curve_drawdown": pl.List(pl.Float32), "curve_heat": pl.List(pl.Float32),
        "curve_regime": pl.List(pl.Utf8), "curve_index_regime": pl.List(pl.Utf8),
    })
    try:
        ch.insert_df("ev.backtest_runs", row)
    except Exception as e:  # noqa: BLE001
        log.warning("failed to persist %s backtest run: %s", line, e)
    row = pl.DataFrame([{
        "run_ts": a.ts, "arm": "FROZEN_CONTROL", "status": sim.status,
        "start_d": res.start_date if isinstance(res.start_date, date) else datetime.strptime(str(res.start_date), "%Y-%m-%d").date(),
        "end_d": res.end_date if isinstance(res.end_date, date) else datetime.strptime(str(res.end_date), "%Y-%m-%d").date(),
        "n_days": sim.n_days, "n_trades": sim.n_trades, "horizon": sim.horizon,
        "block_len": sim.block_len, "n_paths": sim.n_paths, "seed": sim.seed,
        "p_lo": sim.p_lo, "p_hi": sim.p_hi, "p_loss": sim.p_loss,
        "hist_lo": [b for b, _ in sim.histogram], "hist_count": [c for _, c in sim.histogram],
    }], schema={
        "run_ts": pl.Datetime("ms", "UTC"), "arm": pl.Utf8, "status": pl.Utf8,
        "start_d": pl.Date, "end_d": pl.Date, "n_days": pl.UInt32, "n_trades": pl.UInt32,
        "horizon": pl.UInt16, "block_len": pl.UInt16, "n_paths": pl.UInt32, "seed": pl.UInt64,
        "p_lo": pl.Float32, "p_hi": pl.Float32, "p_loss": pl.Float32,
        "hist_lo": pl.List(pl.Float32), "hist_count": pl.List(pl.UInt32),
    })
    try:
        ch.insert_df("ev.simulation", row)
    except Exception as e:  # noqa: BLE001
        log.warning("failed to persist forward simulation: %s", e)
    return sim
