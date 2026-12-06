"""Regression guards for the calendar-anchored tactical cadence and gap-through-stop fills.

Cadence: the v2 backtest used `ti % 4 == 0` where `ti` indexed the *loaded lookback
window*. Each new daily bar slid that window by one session, re-phased every tactical
day and rewrote already-published historical backtests (observed 2026-11-18). These
tests fail if a session's tactical status ever depends on where the window starts or
on bars that arrive after it.

Gap fills: a stop is a trigger, not a price guarantee. A bar that opens through the
stop must fill at the open in every path (backtest broker, nightly book, 15m monitor).
"""

from __future__ import annotations

from datetime import date, timedelta

from ta_ledger.broker.paper import stop_exit_price
from ta_quant.challenger import (
    cadence_week_index,
    is_tactical_session,
    tactical_session_dates,
)


def _weekdays(start: date, n: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_tactical_days_do_not_shift_when_a_new_bar_arrives() -> None:
    sessions = _weekdays(date(2025, 1, 1), 480)
    before = tactical_session_dates(sessions[:-1])
    after = tactical_session_dates(sessions)
    # Same history, one extra bar: every pre-existing session keeps its status.
    assert before == {d for d in after if d <= sessions[-2]}


def test_tactical_days_do_not_depend_on_window_start() -> None:
    sessions = _weekdays(date(2025, 1, 1), 480)
    full = tactical_session_dates(sessions)
    for drop in (1, 2, 3, 7, 50):
        sliced = tactical_session_dates(sessions[drop:])
        # Only the (forced) first session of a sliced window may differ.
        assert {d for d in sliced if d != sessions[drop]} == {d for d in full if d > sessions[drop]}


def test_single_session_rule_matches_the_set_rule_with_holidays() -> None:
    sessions = [d for d in _weekdays(date(2026, 1, 1), 200) if d.toordinal() % 11]  # synthetic holidays
    expected = tactical_session_dates(sessions)
    got = {d for prev, d in zip(sessions, sessions[1:]) if is_tactical_session(d, prev)} | {sessions[0]}
    assert got == expected


def test_monday_holiday_moves_tactical_day_to_tuesday() -> None:
    assert is_tactical_session(date(2026, 11, 17), date(2026, 11, 13))  # Mon 16th closed


def test_v3_sub_cadence_is_calendar_anchored() -> None:
    d = date(2026, 11, 16)
    assert cadence_week_index(d) == cadence_week_index(d + timedelta(days=4))
    assert cadence_week_index(d + timedelta(days=7)) == cadence_week_index(d) + 1


def test_gap_through_stop_fills_at_open_not_stop() -> None:
    assert stop_exit_price(100.0, 91.0) == (91.0, True)
    assert stop_exit_price(100.0, 101.0) == (100.0, False)
