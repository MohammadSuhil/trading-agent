"""The live paper book manages open lots with the backtest's rules.

Source of truth: `challenger._run_metavoter_4tier_backtest` and the PaperBroker it
drives. The EOD book (`nightly.step_paper_book`) and the 15-minute monitor
(`intraday.step_intraday_book`) must price gaps, trail stops, time out lots and
ratchet heat the same way -- or the live book is evaluating a strategy nobody tested.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from ta_core.enums import Horizon, Sleeve
from ta_datafeed.intraday import IntradayBar, IntradayQuote
from ta_ledger.broker.base import BarData, Order
from ta_ledger.broker.paper import PaperBroker
from ta_ledger.risk import Position
from ta_quant import nightly
from ta_quant.intraday import step_intraday_book
from ta_quant.nightly import (
    current_portfolio,
    heat_ratchet_stops,
    is_bear_shock,
    max_hold_sessions,
    step_paper_book,
    trail_stop_candidate,
)
from ta_quant.weights import load_challenger_weights

W = load_challenger_weights()
OPENED = date(2026, 11, 2)  # a Monday


class _FakeCH:
    """Serves positions, optional entry cards and ledger history; records inserts."""

    def __init__(
        self,
        positions: pl.DataFrame,
        *,
        recs: pl.DataFrame | None = None,
        events: pl.DataFrame | None = None,
    ) -> None:
        self.positions = positions
        self.recs = recs
        self.events = events
        self.inserts: dict[str, list[pl.DataFrame]] = {}
        self.sql: list[str] = []

    def query_df(self, sql: str, *_a: object, **_k: object) -> pl.DataFrame:
        self.sql.append(sql)
        if "FROM ev.positions" in sql:
            return pl.concat([self.positions, *self.inserts.get("ev.positions", [])], how="diagonal_relaxed")
        if "FROM ev.recommendations" in sql and self.recs is not None:
            return self.recs
        if "FROM ev.ledger_events" in sql and self.events is not None:
            return self.events
        return pl.DataFrame()

    def insert_df(self, table: str, df: pl.DataFrame) -> None:
        self.inserts.setdefault(table, []).append(df)

    def ledger(self, kind: str) -> list[dict]:
        if "ev.ledger_events" not in self.inserts:
            return []
        ev = pl.concat(self.inserts["ev.ledger_events"])
        return [json.loads(p) for p in ev.filter(pl.col("kind") == kind)["payload"]]


def _pos(*, sleeve: str, stop: float = 94.0, entry: float = 100.0, target: float = 500.0,
         horizon: str = "SWING", as_of: datetime | None = None, symbol: str = "ABC") -> pl.DataFrame:
    return pl.DataFrame([{
        "as_of": as_of or datetime(2026, 11, 2, 13, 0, tzinfo=UTC), "symbol": symbol,
        "industry": "Metals", "qty": 300, "entry": entry, "last": entry, "stop": stop,
        "target": target, "opened": OPENED, "horizon": horizon, "sleeve": sleeve,
        "status": "OPEN", "pnl": 0.0,
    }])


def _res(d: date, recs: pl.DataFrame | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        d=d, as_of=datetime.combine(d, datetime.min.time(), tzinfo=UTC) + timedelta(hours=13),
        run_id="t", regime="CHOP",
        recommendations=recs if recs is not None else pl.DataFrame(),
    )


def _bars(rows: list[tuple[date, float, float, float, float]], symbol: str = "ABC") -> pl.DataFrame:
    return pl.DataFrame([
        {"d": d, "symbol": symbol, "open": o, "high": h, "low": lo, "close": c}
        for d, o, h, lo, c in rows
    ])


def _sessions(n: int, start: date = OPENED + timedelta(days=1)) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


# --------------------------------------------------------------- gap through stop


def test_eod_gap_through_stop_fills_at_open() -> None:
    d1 = _sessions(1)[0]
    ch = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT", stop=94.0))
    step_paper_book(ch, _res(d1), _bars([(d1, 90.0, 92.0, 88.0, 91.0)]), auto_buy=False)
    (p,) = ch.ledger("EXIT_FILL")
    assert p["barrier_hit"] == "DOWN"
    assert p["price"] == 90.0  # the open, not the 94.0 stop that never traded
    assert p["note"].startswith("gap through stop")


def test_intraday_gap_through_stop_fills_at_open() -> None:
    ch = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT", stop=94.0))
    q = IntradayQuote(
        symbol="ABC", session_date=date(2026, 11, 3), last_price=91.0, day_high=92.0,
        day_low=88.0, as_of=datetime(2026, 11, 3, 4, 30, tzinfo=UTC), source="yahoo_15m",
        bars=(IntradayBar(ts=datetime(2026, 11, 3, 3, 45, tzinfo=UTC), open=90.0, high=92.0,
                          low=88.0, close=91.0, volume=1000),),
    )
    res = step_intraday_book(ch, {"ABC": q}, now_utc=datetime(2026, 11, 3, 4, 30, tzinfo=UTC))
    assert res["closed"] == ["ABC"]
    (p,) = ch.ledger("EXIT_FILL")
    assert p["price"] == 90.0
    assert "gap through stop" in p["note"]


# --------------------------------------------------------------- trailing rule


def test_tactical_and_runner_trail_differently_on_the_same_path() -> None:
    kw = {"entry": 100.0, "cur_stop": 94.0, "max_high": 105.0, "close": 104.0, "w": W}
    # V3/V5: armed above +4%, 6% under the high, never below entry + 0.2%.
    assert trail_stop_candidate(variant="V3", **kw) == 100.2
    assert trail_stop_candidate(variant="V5", **kw) == 100.2
    # Runners (V1/V2/V4) stay unarmed at <= +8% (trail_activate_gain_pct).
    for v in ("V1", "V2", "V4"):
        assert trail_stop_candidate(variant=v, **kw) is None
    # Once a runner clears its variant threshold, V1 trails 17% (95.45) and V2 locks >= entry + 0.4% (101.9).
    assert trail_stop_candidate(variant="V1", entry=100.0, cur_stop=94.0, max_high=115.0, close=114.0, w=W) == 95.45
    assert trail_stop_candidate(variant="V2", entry=100.0, cur_stop=94.0, max_high=115.0, close=114.0, w=W) == 101.9


def test_trail_never_lowers_and_never_sits_at_the_close() -> None:
    assert trail_stop_candidate(variant="V3", entry=100.0, cur_stop=104.0, max_high=110.0, close=108.0, w=W) is None
    # Candidate 103.4 would be within 0.2% of a 103.5 close -> withheld, as the backtest does.
    assert trail_stop_candidate(variant="V3", entry=100.0, cur_stop=94.0, max_high=110.0, close=103.5, w=W) is None


def test_eod_book_trails_a_mean_reversion_lot_with_the_tactical_rule() -> None:
    d1 = _sessions(1)[0]
    ch = _FakeCH(_pos(sleeve="MEAN_REVERSION", stop=94.0, target=135.0))
    step_paper_book(ch, _res(d1), _bars([(d1, 101.0, 107.0, 100.5, 106.0)]), auto_buy=False)
    (p,) = ch.ledger("STOP_TRAILED")
    assert p["new_stop"] == 100.58 and p["variant"] == "V3"
    assert ch.ledger("EXIT_FILL") == []


def test_eod_book_uses_entry_card_reasons_to_tell_v2_from_v1() -> None:
    """Same sleeve, different variant: the V2 card's codes set a 42-session limit."""
    recs = pl.DataFrame([{"d": OPENED, "symbol": "ABC",
                          "reasons": ["MV_ENSEMBLE", "V2_RESIDUAL_HAC", "V2_LOW_BETA_ALPHA"]}])
    ch = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT", stop=50.0, horizon="POSITIONAL"), recs=recs)
    pf = current_portfolio(ch, as_of=nightly.AsOf(datetime(2026, 11, 3, 13, 0, tzinfo=UTC)))
    assert pf.positions[0].variant == "V2" and pf.positions[0].sleeve == "MOMENTUM_BREAKOUT"
    # Without the run's as-of there is no PIT bound, so no card read: sleeve-only.
    assert current_portfolio(_FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT"), recs=recs)).positions[0].variant == "V1"
    assert current_portfolio(_FakeCH(_pos(sleeve="PULLBACK_IN_UPTREND"))).positions[0].variant == "V5"


def test_entry_card_read_is_pit_bounded_at_the_run_as_of() -> None:
    recs = pl.DataFrame([{"d": OPENED, "symbol": "ABC", "reasons": ["V2_RESIDUAL_HAC"]}])
    ch = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT"), recs=recs)
    a = nightly.AsOf(datetime(2026, 11, 3, 13, 0, tzinfo=UTC))
    current_portfolio(ch, as_of=a)
    (sql,) = [s for s in ch.sql if "ev.recommendations" in s]
    assert f"knowledge_time <= {a.sql()}" in sql
    assert "symbol IN ('ABC')" in sql


def test_intraday_trails_a_tactical_lot_with_the_tactical_rule_not_the_runner_trail() -> None:
    """V3 lot +7% intraday: tactical trail arms (100.58) and the pullback exits there.
    The old runner rule would not even arm below +8% and the lot would ride to 94."""
    ch = _FakeCH(_pos(sleeve="MEAN_REVERSION", stop=94.0, target=135.0))
    q = IntradayQuote(
        symbol="ABC", session_date=date(2026, 11, 3), last_price=100.0, day_high=107.0,
        day_low=100.0, as_of=datetime(2026, 11, 3, 9, 30, tzinfo=UTC), source="yahoo_15m",
        bars=(
            IntradayBar(ts=datetime(2026, 11, 3, 4, 0, tzinfo=UTC), open=101.0, high=107.0, low=100.9, close=106.0, volume=1),
            IntradayBar(ts=datetime(2026, 11, 3, 6, 0, tzinfo=UTC), open=105.0, high=105.5, low=100.0, close=100.2, volume=1),
        ),
    )
    res = step_intraday_book(ch, {"ABC": q}, now_utc=datetime(2026, 11, 3, 9, 30, tzinfo=UTC))
    assert res["closed"] == ["ABC"]
    (p,) = ch.ledger("EXIT_FILL")
    assert p["price"] == 100.58 and p["barrier_hit"] == "DOWN"


def test_intraday_and_eod_compute_the_same_trail_for_the_same_day() -> None:
    """One completed day as one 15m bar vs one daily bar -> identical stop."""
    d1 = _sessions(1)[0]
    for sleeve in ("MEAN_REVERSION", "MOMENTUM_BREAKOUT"):
        eod = _FakeCH(_pos(sleeve=sleeve, stop=90.0))
        step_paper_book(eod, _res(d1), _bars([(d1, 101.0, 112.0, 100.5, 111.0)]), auto_buy=False)
        intra = _FakeCH(_pos(sleeve=sleeve, stop=90.0))
        q = IntradayQuote(
            symbol="ABC", session_date=d1, last_price=111.0, day_high=112.0, day_low=100.5,
            as_of=datetime(2026, 11, 3, 10, 0, tzinfo=UTC), source="yahoo_15m",
            bars=(IntradayBar(ts=datetime(2026, 11, 3, 4, 0, tzinfo=UTC), open=101.0, high=112.0,
                              low=100.5, close=111.0, volume=1),),
        )
        step_intraday_book(intra, {"ABC": q}, now_utc=datetime(2026, 11, 3, 10, 0, tzinfo=UTC))
        assert eod.ledger("STOP_TRAILED")[0]["new_stop"] == intra.ledger("STOP_TRAILED")[0]["new_stop"]


# --------------------------------------------------------------- bear-shock tightening


def test_bear_shock_needs_both_the_regime_and_weak_breadth() -> None:
    assert is_bear_shock("BEAR_HIGH_VOL_SHOCK", 0.34)
    assert not is_bear_shock("BEAR_HIGH_VOL_SHOCK", 0.35)
    assert not is_bear_shock("HIGH_VOL_TREND", 0.10)
    assert not is_bear_shock(None, 0.10)


def test_bear_shock_tightens_runners_only() -> None:
    kw = {"entry": 100.0, "cur_stop": 90.0, "max_high": 120.0, "close": 118.0, "w": W}
    # Calm runner at +20% ratchets via S3 profit-spline (102.7).
    assert trail_stop_candidate(variant="V1", **kw) == 102.7
    assert trail_stop_candidate(variant="V1", bear_shock=True, **kw) == round(120.0 * (1 - W.bear_shock_winner_trail_pct), 2)
    assert trail_stop_candidate(variant="V3", bear_shock=True, **kw) == trail_stop_candidate(variant="V3", **kw)


def test_eod_book_applies_bear_tightening_from_the_live_macro_state(monkeypatch: pytest.MonkeyPatch) -> None:
    d1 = _sessions(1)[0]
    bars = _bars([(d1, 101.0, 120.0, 100.5, 118.0)])
    calm = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT", stop=90.0, horizon="POSITIONAL"))
    step_paper_book(calm, _res(d1), bars, auto_buy=False)
    monkeypatch.setattr(nightly, "live_macro_state", lambda *_a, **_k: ("BEAR_HIGH_VOL_SHOCK", 0.30))
    shock = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT", stop=90.0, horizon="POSITIONAL"))
    step_paper_book(shock, _res(d1), bars, auto_buy=False)
    assert calm.ledger("STOP_TRAILED")[0]["new_stop"] == 102.7
    assert shock.ledger("STOP_TRAILED")[0]["new_stop"] == 109.2


def test_breadth_is_share_of_liquid_names_above_their_50dma() -> None:
    days = _sessions(60)
    rows = []
    for sym, slope in (("UP", 1.0), ("DN", -1.0), ("UP2", 0.5)):
        for i, d in enumerate(days):
            c = 500.0 + slope * i
            rows.append({"d": d, "symbol": sym, "series": "EQ", "close": c, "turnover": 5e7})
    assert nightly._breadth_50(pl.DataFrame(rows), days[-1]) == pytest.approx(2 / 3)


# --------------------------------------------------------------- holding limits


def _broker_time_stop_session(max_sessions: int, n: int) -> date | None:
    """When does PaperBroker (the backtest's engine) time out a lot placed on OPENED?"""
    days = _sessions(n)
    b = PaperBroker(initial_equity=1_000_000.0)
    b.place_orders([Order(order_id="o", symbol="ABC", industry="X", placed_d=OPENED,
                          entry_lo=90.0, entry_hi=110.0, stop=50.0, target=500.0, qty=100,
                          horizon=Horizon.SWING, sleeve=Sleeve.MEAN_REVERSION,
                          max_sessions=max_sessions)], run_id="t", ts=datetime(2026, 11, 2, tzinfo=UTC))
    for d in days:
        b.step_session(d, {"ABC": BarData(symbol="ABC", d=d, open=100.0, high=101.0, low=99.0, close=100.0)},
                       run_id="t", ts=datetime.combine(d, datetime.min.time(), tzinfo=UTC))
        if b.outcomes:
            return date.fromisoformat(b.outcomes[0]["exit_date"])
    return None


@pytest.mark.parametrize(("sleeve", "variant"), [("MEAN_REVERSION", "V3"), ("SECTOR_ROTATION", "V4")])
def test_eod_time_stop_fires_on_the_same_session_as_the_backtest_broker(sleeve: str, variant: str) -> None:
    limit = max_hold_sessions(variant, W)
    n = limit + 3
    days = _sessions(n)
    ch = _FakeCH(_pos(sleeve=sleeve, stop=50.0, target=500.0))
    bars = _bars([(d, 100.0, 101.0, 99.0, 100.0) for d in days])
    step_paper_book(ch, _res(days[-1]), bars, auto_buy=False)
    (p,) = ch.ledger("EXIT_FILL")
    assert p["barrier_hit"] == "VERTICAL"
    assert date.fromisoformat(p["d"]) == _broker_time_stop_session(limit, n) == days[limit - 1]


def test_v1_runner_is_not_timed_out_at_the_old_swing_limit() -> None:
    days = _sessions(30)
    ch = _FakeCH(_pos(sleeve="MOMENTUM_BREAKOUT", stop=50.0, horizon="SWING"))
    step_paper_book(ch, _res(days[-1]), _bars([(d, 100.0, 101.0, 99.0, 100.0) for d in days]), auto_buy=False)
    assert ch.ledger("EXIT_FILL") == []


# --------------------------------------------------------------- no look-back stop-outs


def test_a_trailed_stop_is_not_tested_against_bars_from_before_it_was_raised() -> None:
    """Stop 94 at entry, trailed to 103.4 on day 2. Day 1's low of 100 was above the
    stop resting then; re-testing it against 103.4 tonight would be a fake exit."""
    d1, d2, d3 = _sessions(3)
    events = pl.DataFrame([
        {"seq": 1, "kind": "ENTRY_FILL", "hash": "h1",
         "payload": json.dumps({"d": str(OPENED), "symbol": "ABC", "stop": 94.0})},
        {"seq": 2, "kind": "STOP_TRAILED", "hash": "h2",
         "payload": json.dumps({"d": str(d2), "symbol": "ABC", "prev_stop": 94.0, "new_stop": 103.4})},
    ])
    ch = _FakeCH(_pos(sleeve="MEAN_REVERSION", stop=103.4, target=135.0), events=events)
    bars = _bars([
        (d1, 101.0, 104.0, 100.0, 103.0),
        (d2, 103.0, 110.0, 102.5, 109.0),
        (d3, 109.0, 109.5, 106.0, 108.0),
    ])
    step_paper_book(ch, _res(d3), bars, auto_buy=False)
    assert ch.ledger("EXIT_FILL") == []


# --------------------------------------------------------------- heat ratchet


def _p(sym: str, entry: float, last: float, stop: float, qty: int = 100) -> Position:
    return Position(symbol=sym, industry="X", qty=qty, entry=entry, last=last, stop=stop, opened=OPENED)


def test_heat_ratchet_matches_the_backtest_block() -> None:
    book = [_p("A", 100.0, 100.0, 80.0), _p("B", 100.0, 110.0, 85.0), _p("C", 100.0, 95.0, 94.8)]
    eq = 40_000.0
    got = heat_ratchet_stops(book, eq)
    # Backtest literal block, re-derived here.
    risk = sum(max(0.0, min(p.entry, p.last) - p.stop) * p.qty for p in book)
    assert risk > 0.0694 * eq
    scale = 0.0690 * eq / risk
    want = {}
    for p in book:
        ref = min(p.entry, p.last)
        ns = round(ref - (ref - p.stop) * scale, 2)
        if ref > p.stop and p.stop < ns < p.last * 0.995:
            want[p.symbol] = ns
    assert got == want and "C" not in got  # C's stop would land within 0.5% of the close


def test_heat_ratchet_does_not_fire_between_target_and_trigger() -> None:
    eq = 100_000.0
    book = [_p("A", 100.0, 100.0, 100.0 - 69.2 / 1)]  # 6.92% of equity at risk
    assert heat_ratchet_stops(book, eq) == {}


# --------------------------------------------------------------- entry floors


def _buy(sleeve: str, reasons: list[str], qty: int) -> pl.DataFrame:
    return pl.DataFrame([{
        "symbol": "NEW", "industry": "Chemicals", "action": "BUY", "qty": qty,
        "entry_lo": 97.0, "entry_hi": 103.0, "stop": 94.0, "target": 120.0,
        "notional": qty * 100.0, "horizon": "SWING", "sleeve": sleeve, "reasons": reasons,
        "afford_note": "",
    }])


@pytest.mark.parametrize(
    ("sleeve", "reasons", "qty", "filled"),
    [
        ("MEAN_REVERSION", ["MV_ENSEMBLE", "V3_OU_EQUILIBRIUM"], 220, True),   # Rs 22k >= tactical 20k
        ("MOMENTUM_BREAKOUT", ["MV_ENSEMBLE", "V1_SORTINO_MOM"], 220, False),  # Rs 22k <  V1 25k
        ("MOMENTUM_BREAKOUT", ["MV_ENSEMBLE", "V1_SORTINO_MOM"], 260, True),   # Rs 26k >= V1 25k
        ("MEAN_REVERSION", ["MV_ENSEMBLE", "V3_OU_EQUILIBRIUM"], 190, False),  # Rs 19k <  tactical 20k
    ],
)
def test_entry_floor_is_split_by_variant_and_rejects_rather_than_resizes(
    sleeve: str, reasons: list[str], qty: int, filled: bool
) -> None:
    d1 = _sessions(1)[0]
    ch = _FakeCH(pl.DataFrame(schema=_pos(sleeve="X").schema))
    step_paper_book(ch, _res(d1, _buy(sleeve, reasons, qty)), pl.DataFrame(), auto_buy=True)
    fills = ch.ledger("ENTRY_FILL")
    assert bool(fills) is filled
    if filled:
        assert fills[0]["qty"] == qty  # never resized
        expect_mult = 1.35 if sleeve == "MEAN_REVERSION" else W.target_multiple
        assert fills[0]["exec_target"] == round(100.0 * expect_mult, 2)


def test_intraday_second_sync_remembers_morning_and_prior_eod_peak_without_retroactive_stopout() -> None:
    """Second 15m sync keeps morning peak, never re-tests morning lows, and uses initial stop for r_multiple."""
    opened_ts = datetime(2026, 11, 2, 13, 0, tzinfo=UTC)
    mtm_ts = datetime(2026, 11, 3, 4, 30, tzinfo=UTC)  # 10:00 IST
    positions = pl.DataFrame([
        {
            "as_of": opened_ts, "symbol": "ABC", "industry": "Metals", "qty": 100,
            "entry": 100.0, "last": 100.0, "stop": 90.0, "target": 500.0,
            "opened": OPENED, "horizon": "POSITIONAL", "sleeve": "MOMENTUM_BREAKOUT",
            "status": "OPEN", "pnl": 0.0,
        },
        {
            "as_of": mtm_ts, "symbol": "ABC", "industry": "Metals", "qty": 100,
            "entry": 100.0, "last": 117.0, "stop": 101.5, "target": 500.0,
            "opened": OPENED, "horizon": "POSITIONAL", "sleeve": "MOMENTUM_BREAKOUT",
            "status": "OPEN", "pnl": 1700.0,
        },
    ])
    events = pl.DataFrame([{
        "seq": 1, "ts": opened_ts, "run_id": "r0", "kind": "ENTRY_FILL",
        "payload": json.dumps({"d": str(OPENED), "symbol": "ABC", "stop": 90.0}),
        "prev_hash": "0" * 64, "hash": "a" * 64,
    }])
    ch = _FakeCH(positions, events=events)
    # 09:30 IST bar had low=99.5 (below 101.5, BEFORE stop was raised) and high=120.0.
    # 10:15 IST bar holds above 101.5 -> should NOT retroactively stop out on 09:30 low,
    # and should ratchet stop up to 102.7 off the remembered 120.0 peak!
    b_morning = IntradayBar(ts=datetime(2026, 11, 3, 4, 0, tzinfo=UTC), open=101.0, high=120.0, low=99.5, close=117.0, volume=1000)
    b_hold = IntradayBar(ts=datetime(2026, 11, 3, 4, 45, tzinfo=UTC), open=116.0, high=118.0, low=115.0, close=116.0, volume=1000)
    q_hold = IntradayQuote(
        symbol="ABC", session_date=date(2026, 11, 3), last_price=116.0, day_high=120.0,
        day_low=99.5, as_of=datetime(2026, 11, 3, 4, 45, tzinfo=UTC), source="yahoo_15m",
        bars=(b_morning, b_hold),
    )
    res_hold = step_intraday_book(ch, {"ABC": q_hold}, now_utc=datetime(2026, 11, 3, 4, 45, tzinfo=UTC))
    assert res_hold["closed"] == []
    assert res_hold["trailed"] == ["ABC"]
    assert ch.ledger("STOP_TRAILED")[0]["new_stop"] == 102.7

    # Third sync at 10:30 IST hits the ratcheted 102.7 stop -> closes with r_multiple vs initial stop 90.0
    b_exit = IntradayBar(ts=datetime(2026, 11, 3, 5, 0, tzinfo=UTC), open=106.0, high=106.5, low=102.0, close=102.5, volume=1000)
    q_exit = IntradayQuote(
        symbol="ABC", session_date=date(2026, 11, 3), last_price=102.5, day_high=120.0,
        day_low=99.5, as_of=datetime(2026, 11, 3, 5, 0, tzinfo=UTC), source="yahoo_15m",
        bars=(b_morning, b_hold, b_exit),
    )
    res_exit = step_intraday_book(ch, {"ABC": q_exit}, now_utc=datetime(2026, 11, 3, 5, 0, tzinfo=UTC))
    assert res_exit["closed"] == ["ABC"]
    out = ch.inserts["ev.outcomes"][0].to_dicts()[0]
    assert out["r_multiple"] == pytest.approx((102.7 - 100.0) / 10.0, abs=0.01)
