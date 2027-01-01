"""Intraday 15-minute position monitor for active open positions.

Polls free live / 15m data (Yahoo Finance v8 primary, Google Finance fallback)
strictly for currently OPEN positions in `ev.positions`. Evaluates post-entry
15-minute candles chronologically with pessimistic stop-first precedence
(Invariant I-14), ratchets the variant's trailing stop upward during intraday
rallies, executes intraday stop/target exits into the hash-chained ledger, and
marks open positions and `ev.equity_daily` to live market prices.

Parity with the backtest (`challenger._run_metavoter_4tier_backtest`): the trail is
`nightly.trail_stop_candidate` -- the SAME function the EOD book calls -- so a V3/V5
lot trails 6% off its high and a runner uses the stage trail, here and at EOD alike.
Three deliberate differences, each because the 15-minute path cannot see what the
EOD path sees:

* No bear-shock tightening. The macro regime needs the index, India VIX and
  market-wide breadth on the session's close; none exists mid-session. The EOD run
  applies it, and stops only rise, so the tighter stop is in force from the next
  morning -- exactly when the backtest's EOD trail would take effect.
* No time stop. The PaperBroker fills a time stop at the session CLOSE; the EOD run
  owns it (`nightly.max_hold_sessions`), so the fill price matches.
* The peak is the highs of today's post-entry bars, not the lot's whole history
  (that would need adjusted daily bars, P-05). Earlier peaks were already trailed by
  the EOD run, so this can only miss a raise, never set a stop above the backtest's.
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import polars as pl
from ta_core.asof import AsOf
from ta_core.costs import compute_costs
from ta_core.enums import ProductType
from ta_datafeed.intraday import (
    IntradayBar,
    IntradayQuote,
    bars_to_clickhouse_df,
    fetch_live_quotes,
)
from ta_datafeed.store import GuardedClient
from ta_ledger.broker.paper import stop_exit_price
from ta_ledger.events import GENESIS_HASH, EventKind, LedgerEvent, events_to_df

from .challenger import TACTICAL_VARIANTS, variant_of
from .nightly import (
    _initial_stops_and_partials,
    _symbol_atr14,
    current_portfolio,
    effective_exec_target,
    is_bear_shock,
    live_macro_state,
    load_entry_reasons,
    trail_stop_candidate,
)
from .weights import load_challenger_weights

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

MARKET_OPEN_IST = time(9, 15)
MARKET_CLOSE_BUFFER_IST = time(15, 45)

__all__ = [
    "is_nse_market_hours",
    "step_intraday_book",
    "sync_intraday_positions",
]


def is_nse_market_hours(now_utc: datetime | None = None) -> bool:
    """True when `now_utc` falls within Mon-Fri 09:15..15:45 IST."""
    ts_ist = (now_utc or datetime.now(UTC)).astimezone(IST)
    if ts_ist.weekday() >= 5:
        return False
    cur_t = ts_ist.timetz().replace(tzinfo=None)
    return MARKET_OPEN_IST <= cur_t <= MARKET_CLOSE_BUFFER_IST


def _as_utc(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)
    return None


def _as_date(v: Any) -> date:
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()


def _intervening_weekdays(start_d: date, end_d: date) -> int:
    """Count Mon-Fri dates strictly between `start_d` and `end_d`."""
    if end_d <= start_d + timedelta(days=1):
        return 0
    cur = start_d + timedelta(days=1)
    n = 0
    while cur < end_d:
        if cur.weekday() < 5:
            n += 1
        cur += timedelta(days=1)
    return n


def _eod_staleness_reason(
    ch: GuardedClient,
    as_of: datetime,
    session_date: date,
) -> str | None:
    """Return a human-readable skip reason if EOD nightly is behind `session_date`.

    Prevents `ta intraday` from closing stale OPEN positions at today's crash price
    when `ta daily` missed earlier sessions where the stop was already cleanly hit.
    """
    if not hasattr(ch, "query_pit"):
        return None
    a = AsOf(as_of)
    latest_rec_d: date | None = None
    latest_bar_d: date | None = None
    try:
        rdf = ch.query_pit("ev.recommendations", a, columns="max(d) AS hi")
        if not rdf.is_empty() and rdf["hi"][0] is not None:
            d_val = _as_date(rdf["hi"][0])
            if d_val > date(1970, 1, 2):
                latest_rec_d = d_val
    except Exception:  # noqa: BLE001
        latest_rec_d = None
    try:
        bdf = ch.query_pit("md.bars_1d", a, columns="max(d) AS hi")
        if not bdf.is_empty() and bdf["hi"][0] is not None:
            d_val = _as_date(bdf["hi"][0])
            if d_val > date(1970, 1, 2):
                latest_bar_d = d_val
    except Exception:  # noqa: BLE001
        latest_bar_d = None

    if latest_rec_d is not None and latest_bar_d is not None and latest_bar_d > latest_rec_d:
        return (
            f"stale EOD: bars ingested through {latest_bar_d} but nightly last ran {latest_rec_d}; "
            "run `ta daily` before intraday sync"
        )
    anchor_d = min(d for d in (latest_rec_d, latest_bar_d) if d is not None) if (latest_rec_d or latest_bar_d) else None
    if anchor_d is not None and _intervening_weekdays(anchor_d, session_date) >= 2:
        return (
            f"stale EOD: nightly last ran {anchor_d} ({_intervening_weekdays(anchor_d, session_date)} "
            f"missed weekdays before {session_date}); run `ta daily` before intraday sync"
        )
    return None


def _post_entry_bars(
    pos: dict[str, Any],
    quote: IntradayQuote,
    *,
    entry_as_of: datetime | None = None,
) -> list[IntradayBar]:
    """Return intraday bars strictly AFTER the position was entered.

    An EOD run on session `d` buys at `d`'s close (~18:30 IST) with `opened = d`.
    Yahoo's `range=1d` after hours still returns `d`'s 09:15..15:30 candles, which
    occurred BEFORE that EOD entry existed. Filtering by both `session > opened`
    (when entered after market close) and `bar.ts > entry_ts` prevents a newly
    opened EOD position from retroactively stopping out on morning candles, while
    keeping morning highs in `peak` across subsequent 15-minute syncs.
    """
    opened_d = _as_date(pos["opened"])
    pos_ts = entry_as_of if entry_as_of is not None else _as_utc(pos.get("as_of"))
    eligible: list[IntradayBar] = []
    for b in quote.bars:
        bar_ist = b.ts.astimezone(IST)
        bar_d = bar_ist.date()
        if bar_d < opened_d:
            continue
        if pos_ts is not None and b.ts <= pos_ts:
            continue
        # If opened on `bar_d` via an EOD run (timestamp >= 15:30 IST on `opened_d`),
        # none of `opened_d`'s regular-session candles happened after entry.
        if (
            bar_d == opened_d
            and pos_ts is not None
            and pos_ts.astimezone(IST).date() == opened_d
            and pos_ts.astimezone(IST).timetz().replace(tzinfo=None) >= time(15, 30)
        ):
            continue
        eligible.append(b)
    return eligible


def step_intraday_book(
    ch: GuardedClient,
    quotes: dict[str, IntradayQuote],
    *,
    now_utc: datetime | None = None,
    run_id: str | None = None,
    allow_stale_eod: bool = False,
) -> dict[str, Any]:
    """Advance open positions against live 15-minute quotes & candles."""
    as_of = now_utc or datetime.now(UTC)
    if not allow_stale_eod:
        snap_session_d = max((q.session_date for q in quotes.values()), default=as_of.astimezone(IST).date())
        stale_reason = _eod_staleness_reason(ch, as_of, snap_session_d)
        if stale_reason is not None:
            log.warning("intraday skipped: %s", stale_reason)
            return {
                "ok": True,
                "skipped": True,
                "reason": stale_reason,
                "synced_at": as_of.isoformat(),
                "n_open_checked": 0,
                "quotes_fetched": len(quotes),
                "updated": [],
                "trailed": [],
                "closed": [],
            }
    rid = run_id or f"INTRA-{uuid.uuid4().hex[:8]}"
    w_mv = load_challenger_weights()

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
        events_df = pl.DataFrame()
        curr_seq = 1
        curr_prev_hash = GENESIS_HASH

    entry_ts_map: dict[tuple[str, date], datetime | None] = {}
    try:
        pos_df = ch.query_df(
            "SELECT as_of, symbol, industry, qty, entry, last, stop, target, "
            "opened, horizon, sleeve, status, pnl FROM ev.positions"
        )
        if not pos_df.is_empty():
            sorted_pos = pos_df.sort("as_of")
            for row in sorted_pos.unique(subset=["symbol", "opened"], keep="first").to_dicts():
                entry_ts_map[(str(row["symbol"]), _as_date(row["opened"]))] = _as_utc(row.get("as_of"))
            open_pos = (
                sorted_pos.unique(subset=["symbol", "opened"], keep="last")
                .filter(pl.col("status") == "OPEN")
                .to_dicts()
            )
        else:
            open_pos = []
    except Exception as e:  # noqa: BLE001
        log.warning("intraday monitor could not read ev.positions: %s", e)
        open_pos = []

    closed_syms: list[str] = []
    trailed_syms: list[str] = []
    updated_syms: list[str] = []
    entry_reasons = load_entry_reasons(
        ch, AsOf(as_of), ((p["symbol"], p["opened"]) for p in open_pos if p["symbol"] in quotes)
    )
    opened_by_sym = {str(p["symbol"]): _as_date(p["opened"]) for p in open_pos}
    initial_stops, _ = _initial_stops_and_partials(events_df, opened_by_sym)

    eod_bars = pl.DataFrame()
    bear_shock = False
    if open_pos and quotes and hasattr(ch, "query_pit"):
        try:
            quote_max_d = max(q.session_date for q in quotes.values())
            min_open_d = min(opened_by_sym.values())
            min_load_d = min(min_open_d, quote_max_d - timedelta(days=90))
            raw_eod = ch.query_pit(
                "md.bars_1d",
                AsOf(as_of),
                columns="d, symbol, series, open, high, low, close, turnover",
                where=f"d >= '{min_load_d}'",
                order_by="symbol, d",
            )
            if not raw_eod.is_empty():
                if raw_eod.schema.get("d") == pl.Utf8:
                    raw_eod = raw_eod.with_columns(pl.col("d").str.to_date())
                eod_bars = raw_eod.unique(subset=["symbol", "d"], keep="last").sort(["symbol", "d"])
                latest_eod_d = _as_date(eod_bars["d"].max())
                macro_reg, breadth_50 = live_macro_state(ch, AsOf(as_of), latest_eod_d, eod_bars)
                bear_shock = is_bear_shock(macro_reg, breadth_50)
        except Exception as e:  # noqa: BLE001
            log.debug("intraday monitor could not load EOD context: %s", e)
            eod_bars = pl.DataFrame()

    for pos in open_pos:
        symbol = str(pos["symbol"])
        quote = quotes.get(symbol)
        if quote is None:
            continue

        pos_qty = int(pos["qty"])
        pos_entry = float(pos["entry"])
        orig_stop = float(pos["stop"])
        init_stop = initial_stops.get(symbol, orig_stop)
        effective_stop = orig_stop
        pos_target = float(pos.get("target") or 0.0)
        pos_horizon = str(pos.get("horizon") or "SWING")
        pos_sleeve = str(pos.get("sleeve") or "MOMENTUM_BREAKOUT")
        pos_industry = str(pos.get("industry") or "")
        opened_d = _as_date(pos["opened"])
        variant = variant_of(pos_sleeve, entry_reasons.get((symbol, opened_d)))

        exec_target = effective_exec_target(
            variant=variant, horizon=pos_horizon, entry=pos_entry,
            stored_target=pos_target, w=w_mv,
        )

        entry_ts = entry_ts_map.get((symbol, opened_d))
        last_mtm_ts = _as_utc(pos.get("as_of"))
        all_post_entry_bars = _post_entry_bars(pos, quote, entry_as_of=entry_ts)
        if last_mtm_ts is not None and entry_ts is not None and last_mtm_ts > entry_ts:
            prior_bars = [b for b in all_post_entry_bars if b.ts <= last_mtm_ts]
            bars_after = [b for b in all_post_entry_bars if b.ts > last_mtm_ts]
        else:
            prior_bars = []
            bars_after = all_post_entry_bars

        eod_high = 0.0
        sym_atr = 0.0
        prior_eod_closes: list[float] = []
        if not eod_bars.is_empty():
            sym_eod = eod_bars.filter(pl.col("symbol") == symbol)
            if not sym_eod.is_empty():
                held_eod = sym_eod.filter((pl.col("d") > opened_d) & (pl.col("d") <= quote.session_date))
                if not held_eod.is_empty():
                    hi_val = held_eod["high"].max()
                    if hi_val is not None:
                        eod_high = float(hi_val)
                sym_atr = _symbol_atr14(sym_eod, symbol, quote.session_date)
                prior_eod_closes = [
                    float(x) for x in sym_eod.filter(pl.col("d") < quote.session_date).tail(19)["close"].to_list()
                ]

        exited = False
        exit_price = 0.0
        exit_d = quote.session_date
        barrier_hit = ""
        exit_note = ""
        peak = max(
            pos_entry,
            float(pos.get("last") or 0.0),
            eod_high,
            *(b.high for b in prior_bars),
        )

        if not bars_after and peak > pos_entry:
            sma20_ok = (
                True
                if len(prior_eod_closes) < 19
                else (quote.last_price > (sum(prior_eod_closes) + quote.last_price) / (len(prior_eod_closes) + 1))
            )
            cand_stop = trail_stop_candidate(
                variant=variant, entry=pos_entry, cur_stop=effective_stop,
                max_high=peak, close=quote.last_price, w=w_mv,
                bear_shock=bear_shock, atr=sym_atr, initial_stop=init_stop, sma20_above=sma20_ok,
            )
            if cand_stop is not None:
                effective_stop = cand_stop

        for bar in bars_after:
            bar_ist = bar.ts.astimezone(IST)
            stamp_ist = bar_ist.strftime("%Y-%m-%d %H:%M IST")

            # 1. Stop first (Invariant I-14 same-bar pessimism)
            if bar.low <= effective_stop:
                exited = True
                exit_price, gapped = stop_exit_price(effective_stop, bar.open)
                exit_d = bar_ist.date()
                barrier_hit = "DOWN"
                exit_note = (
                    f"intraday 15m gap through stop at {stamp_ist}: "
                    f"bar open {bar.open} <= stop {effective_stop}, filled at open"
                    if gapped
                    else f"intraday 15m stop hit at {stamp_ist}: "
                    f"bar low {bar.low} <= stop {effective_stop}, filled at stop"
                )
                break

            # 2. Hard execution target (a bar opening above it fills at the open,
            #    as PaperBroker's GAP_TARGET and the EOD book do)
            if exec_target > 0 and bar.high >= exec_target:
                exited = True
                exit_price = max(bar.open, exec_target)
                exit_d = bar_ist.date()
                barrier_hit = "UP"
                exit_note = (
                    f"intraday 15m target hit at {stamp_ist}: "
                    f"bar high {bar.high} >= target {exec_target}, filled at "
                    + ("open" if bar.open >= exec_target else "target")
                )
                break

            # 3. Variant trail on the completed bar -- the one rule EOD also uses.
            #    Raised AFTER this bar's stop test, so it binds from the next bar
            #    (a stop set on a bar's high cannot have been resting during it).
            peak = max(peak, bar.high)
            sma20_ok = (
                True
                if len(prior_eod_closes) < 19
                else (bar.close > (sum(prior_eod_closes) + bar.close) / (len(prior_eod_closes) + 1))
            )
            cand_stop = trail_stop_candidate(
                variant=variant, entry=pos_entry, cur_stop=effective_stop,
                max_high=peak, close=bar.close, w=w_mv,
                bear_shock=bear_shock, atr=sym_atr, initial_stop=init_stop, sma20_above=sma20_ok,
            )
            if cand_stop is not None:
                effective_stop = cand_stop

        if exited:
            costs = compute_costs(
                pos_entry * pos_qty, exit_price * pos_qty, ProductType.DELIVERY
            ).total
            pnl_rupees = round((exit_price - pos_entry) * pos_qty - costs, 2)

            pos_close_df = pl.DataFrame(
                [{
                    "as_of": as_of,
                    "symbol": symbol,
                    "industry": pos_industry,
                    "qty": pos_qty,
                    "entry": pos_entry,
                    "last": exit_price,
                    "stop": effective_stop,
                    "target": pos_target,
                    "opened": opened_d,
                    "horizon": pos_horizon,
                    "sleeve": pos_sleeve,
                    "status": "CLOSED",
                    "pnl": pnl_rupees,
                }],
                schema={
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
                },
            )
            ch.insert_df("ev.positions", pos_close_df)

            risk_r = (pos_entry - init_stop) if pos_entry > init_stop else (pos_entry * w_mv.initial_stop_pct)
            risk_unit = risk_r if risk_r > 0 else 1.0
            r_multiple = round((exit_price - pos_entry) / risk_unit, 4)
            holding_days = max(0, (exit_d - opened_d).days)

            outcome_df = pl.DataFrame(
                [{
                    "rec_id": f"P-{symbol}-{exit_d}",
                    "symbol": symbol,
                    "arm": "DETERMINISTIC",
                    "horizon": pos_horizon,
                    "entry_date": opened_d,
                    "entry_price": pos_entry,
                    "exit_date": exit_d,
                    "exit_price": exit_price,
                    "barrier_hit": barrier_hit,
                    "r_multiple": r_multiple,
                    "pnl_rupees": pnl_rupees,
                    "mae_r": 0.0,
                    "mfe_r": 0.0,
                    "holding_days": holding_days,
                    "benchmark_ret": 0.0,
                    "stated_conf": 0.0,
                    "calibrated_p": 0.0,
                    "uniqueness_w": 1.0,
                    "regime": "INTRADAY",
                    "degraded_mode": 0,
                    "knowledge_time": as_of,
                }],
                schema={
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
                },
            )
            ch.insert_df("ev.outcomes", outcome_df)

            event = LedgerEvent.create(
                seq=curr_seq,
                ts=as_of,
                run_id=rid,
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
                    "source": quote.source,
                    "note": exit_note,
                },
                prev_hash=curr_prev_hash,
            )
            ch.insert_df("ev.ledger_events", events_to_df([event]))
            curr_seq += 1
            curr_prev_hash = event.hash
            closed_syms.append(symbol)
            continue

        if effective_stop > orig_stop:
            event = LedgerEvent.create(
                seq=curr_seq,
                ts=as_of,
                run_id=rid,
                kind=EventKind.STOP_TRAILED,
                payload={
                    "d": str(quote.session_date),
                    "symbol": symbol,
                    "prev_stop": orig_stop,
                    "new_stop": effective_stop,
                    "source": quote.source,
                    "variant": variant,
                    "note": (
                        f"intraday {variant} "
                        f"{'tactical 6%' if variant in TACTICAL_VARIANTS else 'runner'} trailing stop "
                        f"raised from {orig_stop} to {effective_stop}"
                    ),
                },
                prev_hash=curr_prev_hash,
            )
            ch.insert_df("ev.ledger_events", events_to_df([event]))
            curr_seq += 1
            curr_prev_hash = event.hash
            trailed_syms.append(symbol)

        live_px = quote.last_price
        if live_px != float(pos["last"]) or effective_stop != orig_stop:
            pos_update_df = pl.DataFrame(
                [{
                    "as_of": as_of,
                    "symbol": symbol,
                    "industry": pos_industry,
                    "qty": pos_qty,
                    "entry": pos_entry,
                    "last": live_px,
                    "stop": effective_stop,
                    "target": pos_target,
                    "opened": opened_d,
                    "horizon": pos_horizon,
                    "sleeve": pos_sleeve,
                    "status": "OPEN",
                    "pnl": round((live_px - pos_entry) * pos_qty, 2),
                }],
                schema={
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
                },
            )
            ch.insert_df("ev.positions", pos_update_df)
            updated_syms.append(symbol)

    if closed_syms or trailed_syms or updated_syms:
        try:
            pf_now = current_portfolio(ch)
            snap_d = max((q.session_date for q in quotes.values()), default=as_of.astimezone(IST).date())
            eq_df = pl.DataFrame(
                [{
                    "d": snap_d,
                    "arm": "DETERMINISTIC",
                    "equity": float(pf_now.equity),
                    "cash": float(pf_now.cash),
                    "deployed": float(pf_now.deployed),
                    "heat_pct": float(pf_now.principal_heat_pct),
                    "drawdown": float(pf_now.drawdown_pct),
                    "watermark": float(pf_now.watermark),
                }],
                schema={
                    "d": pl.Date,
                    "arm": pl.Utf8,
                    "equity": pl.Float64,
                    "cash": pl.Float64,
                    "deployed": pl.Float64,
                    "heat_pct": pl.Float32,
                    "drawdown": pl.Float32,
                    "watermark": pl.Float64,
                },
            )
            ch.insert_df("ev.equity_daily", eq_df)
        except Exception as e:  # noqa: BLE001
            log.warning("could not record intraday equity snapshot: %s", e)

    return {
        "ok": True,
        "synced_at": as_of.isoformat(),
        "n_open_checked": len(open_pos),
        "quotes_fetched": len(quotes),
        "updated": updated_syms,
        "trailed": trailed_syms,
        "closed": closed_syms,
        "quotes": {
            s: {
                "last": q.last_price,
                "day_high": q.day_high,
                "day_low": q.day_low,
                "bars": len(q.bars),
                "source": q.source,
                "session_date": q.session_date.isoformat(),
            }
            for s, q in quotes.items()
        },
    }


def sync_intraday_positions(
    ch: GuardedClient | None = None,
    *,
    force: bool = False,
    interval: str = "15m",
    raw_root: str = "data/raw",
    now_utc: datetime | None = None,
    allow_stale_eod: bool = False,
) -> dict[str, Any]:
    """Fetch free live 15m data for active open positions and step the paper book."""
    as_of = now_utc or datetime.now(UTC)
    if not force and not is_nse_market_hours(as_of):
        return {
            "ok": True,
            "skipped": True,
            "reason": "outside NSE market hours (09:15-15:45 IST Mon-Fri)",
            "synced_at": as_of.isoformat(),
            "quotes_fetched": 0,
            "updated": [],
            "trailed": [],
            "closed": [],
        }

    own_ch = ch is None
    client = ch or GuardedClient()
    try:
        if not allow_stale_eod:
            stale_reason = _eod_staleness_reason(client, as_of, as_of.astimezone(IST).date())
            if stale_reason is not None:
                log.warning("intraday skipped: %s", stale_reason)
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": stale_reason,
                    "synced_at": as_of.isoformat(),
                    "quotes_fetched": 0,
                    "updated": [],
                    "trailed": [],
                    "closed": [],
                }
        pf = current_portfolio(client)
        open_syms = [p.symbol for p in pf.positions]
        if not open_syms:
            return {
                "ok": True,
                "skipped": False,
                "reason": "no open positions",
                "synced_at": as_of.isoformat(),
                "quotes_fetched": 0,
                "updated": [],
                "trailed": [],
                "closed": [],
            }

        quotes = fetch_live_quotes(open_syms, interval=interval, raw_root=raw_root)
        if quotes:
            try:
                bars_df = bars_to_clickhouse_df(list(quotes.values()))
                if not bars_df.is_empty():
                    client.insert_df("md.bars_1m", bars_df)
            except Exception as e:  # noqa: BLE001
                log.warning("could not persist intraday 15m bars into md.bars_1m: %s", e)

        return step_intraday_book(client, quotes, now_utc=as_of, allow_stale_eod=allow_stale_eod)
    finally:
        if own_ch:
            client.close()
