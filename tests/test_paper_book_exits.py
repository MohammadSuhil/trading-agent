"""How `nightly.step_paper_book` labels exits.

`barrier_hit` feeds ev.outcomes (the learning loop) and the ledger note is what
the UI prints. A close-out at the close on a SELL card must never be recorded
as UP: the target barrier was not touched.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import polars as pl
from ta_quant.nightly import pending_sessions, step_paper_book

D = date(2026, 11, 17)


class _FakeCH:
    """Serves one open position; records every insert."""

    def __init__(self, positions: pl.DataFrame) -> None:
        self.positions = positions
        self.inserts: dict[str, list[pl.DataFrame]] = {}

    def query_df(self, sql: str, *_a: object, **_k: object) -> pl.DataFrame:
        if "FROM ev.positions" in sql:
            return self.positions
        return pl.DataFrame()

    def insert_df(self, table: str, df: pl.DataFrame) -> None:
        self.inserts.setdefault(table, []).append(df)


def _run(*, low: float, high: float, close: float, rec_action: str, note: str) -> _FakeCH:
    ch = _FakeCH(pl.DataFrame([{
        "as_of": datetime(2026, 11, 16, 13, 0, tzinfo=UTC), "symbol": "IGIL",
        "industry": "Services", "qty": 154, "entry": 426.8, "last": 433.7,
        "stop": 400.95, "target": 461.27, "opened": date(2026, 11, 9),
        "horizon": "SWING", "sleeve": "MOMENTUM_BREAKOUT", "status": "OPEN", "pnl": 0.0,
    }]))
    res = SimpleNamespace(
        d=D, as_of=datetime(2026, 11, 17, 13, 0, tzinfo=UTC), run_id="t", regime="CHOP",
        recommendations=pl.DataFrame([{"symbol": "IGIL", "action": rec_action, "afford_note": note,
                                       "stop": 400.95, "qty": 0}]),
    )
    bars = pl.DataFrame([{"d": D, "symbol": "IGIL", "open": 430.0, "high": high,
                          "low": low, "close": close}])
    step_paper_book(ch, res, bars, auto_buy=False)
    return ch


def _exit(ch: _FakeCH) -> dict:
    ev = pl.concat(ch.inserts["ev.ledger_events"])
    return json.loads(ev.filter(pl.col("kind") == "EXIT_FILL")["payload"][0])


def test_signal_sell_below_target_is_not_labelled_up() -> None:
    ch = _run(low=429.9, high=453.0, close=450.6, rec_action="SELL",
              note="PROFIT_TAKE: up 3%+ from entry and stretched above its 20-day mean")
    p = _exit(ch)
    assert p["barrier_hit"] == "SIGNAL_SELL"
    assert p["price"] == 450.6
    assert "PROFIT_TAKE" in p["note"]
    assert pl.concat(ch.inserts["ev.outcomes"])["barrier_hit"][0] == "SIGNAL_SELL"


def test_legacy_target_reached_note_without_touch_is_not_labelled_up() -> None:
    p = _exit(_run(low=429.9, high=453.0, close=450.6, rec_action="SELL",
                   note="TARGET_REACHED: OU equilibrium mean-reversion exit"))
    assert p["barrier_hit"] == "SIGNAL_SELL"


def test_real_target_touch_fills_at_target_and_says_so() -> None:
    p = _exit(_run(low=440.0, high=465.0, close=462.0, rec_action="HOLD", note=""))
    assert p["barrier_hit"] == "UP"
    assert p["price"] == 461.27
    assert p["note"].startswith("target hit")


def test_missed_session_stop_resolves_on_missed_day_when_later_day_recovers() -> None:
    """If a nightly run was missed (e.g. Nov 16 dipped below stop, Nov 17 stayed above),
    the paper book must still resolve the stop on the missed day (Nov 16)."""
    ch = _FakeCH(pl.DataFrame([{
        "as_of": datetime(2026, 11, 13, 13, 0, tzinfo=UTC), "symbol": "LAURUSLABS",
        "industry": "Healthcare", "qty": 21, "entry": 2424.0, "last": 2424.0,
        "stop": 2249.16, "target": 12120.0, "opened": date(2026, 11, 13),
        "horizon": "POSITIONAL", "sleeve": "MOMENTUM_BREAKOUT", "status": "OPEN", "pnl": 0.0,
    }]))
    res = SimpleNamespace(
        d=date(2026, 11, 17), as_of=datetime(2026, 11, 17, 13, 0, tzinfo=UTC),
        run_id="t", regime="CHOP",
        recommendations=pl.DataFrame([{"symbol": "LAURUSLABS", "action": "HOLD",
                                       "afford_note": "", "stop": 2249.16, "qty": 21}]),
    )
    bars = pl.DataFrame([
        # Missed day Nov 16 breached stop (low 2190 <= 2249.16)
        {"d": date(2026, 11, 16), "symbol": "LAURUSLABS", "open": 2430.0, "high": 2439.0, "low": 2190.0, "close": 2220.0},
        # Current run day Nov 17 stayed completely above stop (low 2260 > 2249.16)
        {"d": date(2026, 11, 17), "symbol": "LAURUSLABS", "open": 2265.0, "high": 2348.8, "low": 2260.0, "close": 2338.0},
    ])
    step_paper_book(ch, res, bars, auto_buy=False)
    p = _exit(ch)
    assert p["barrier_hit"] == "DOWN"
    assert p["price"] == 2249.16
    assert p["d"] == "2026-11-16"
    assert "2026-11-16" in p["note"]
    out = pl.concat(ch.inserts["ev.outcomes"])
    assert out["exit_date"][0] == date(2026, 11, 16)
    assert out["holding_days"][0] == 3


def test_pending_sessions_returns_missing_days_in_chronological_order() -> None:
    """Sessions in md.bars_1d strictly after max(d) in ev.recommendations are caught up in order."""

    class _FakePendingCH:
        def query_df(self, sql: str, *_a: object, **_k: object) -> pl.DataFrame:
            if "SELECT min(d)" in sql:
                return pl.DataFrame([{"min_d": date(2026, 11, 9), "max_d": date(2026, 11, 13)}])
            if "FROM md.bars_1d" in sql:
                return pl.DataFrame({"d": [
                    date(2026, 11, 16), date(2026, 11, 17),
                ]})
            return pl.DataFrame()

    todo = pending_sessions(_FakePendingCH(), date(2026, 11, 17))  # type: ignore[arg-type]
    assert todo == [date(2026, 11, 16), date(2026, 11, 17)]


