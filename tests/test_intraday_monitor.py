"""Tests for free intraday 15m quote fetching (Yahoo -> Google fallback),
raw byte archiving (I-07), 12% intraday trailing stop ratchet, and realistic
UI target / R:R separation from the 5x backend runner ceiling.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import polars as pl
from ta_datafeed.intraday import (
    IntradayBar,
    IntradayQuote,
    fetch_google_intraday,
    fetch_live_quotes,
    fetch_yahoo_intraday,
)
from ta_quant.challenger import realistic_display_target
from ta_quant.intraday import step_intraday_book


class _FakeCH:
    def __init__(self, positions: pl.DataFrame) -> None:
        self.positions = positions
        self.inserts: dict[str, list[pl.DataFrame]] = {}

    def query_df(self, sql: str, *_a: object, **_k: object) -> pl.DataFrame:
        if "FROM ev.positions" in sql:
            all_pos = [self.positions, *self.inserts.get("ev.positions", [])]
            return pl.concat(all_pos)
        return pl.DataFrame()

    def insert_df(self, table: str, df: pl.DataFrame) -> None:
        self.inserts.setdefault(table, []).append(df)


def test_yahoo_15m_archives_raw_bytes_and_parses_bars(tmp_path: Path) -> None:
    payload = {
        "chart": {
            "result": [{
                "meta": {
                    "regularMarketPrice": 512.4,
                    "regularMarketDayHigh": 518.0,
                    "regularMarketDayLow": 495.0,
                    "regularMarketTime": 1794900000,
                },
                "timestamp": [1794892500, 1794893400],
                "indicators": {
                    "quote": [{
                        "open": [498.0, 505.0],
                        "high": [506.0, 518.0],
                        "low": [495.0, 504.0],
                        "close": [505.0, 512.4],
                        "volume": [12000, 18500],
                    }]
                },
            }]
        }
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        q = fetch_yahoo_intraday("KOTAKBANK", raw_root=tmp_path, client=client)

    assert q.symbol == "KOTAKBANK"
    assert q.source == "yahoo_15m"
    assert q.last_price == 512.4
    assert q.day_high == 518.0
    assert q.day_low == 495.0
    assert len(q.bars) == 2
    archived = list(tmp_path.rglob("*_KOTAKBANK_yahoo.json"))
    assert len(archived) == 1 and archived[0].stat().st_size > 0


def test_fetch_live_quotes_falls_back_to_google_when_yahoo_429s(tmp_path: Path, monkeypatch) -> None:
    html = (
        '<html><body>'
        '<div>"INR",[2026,9,30]</div>'
        '<div>["INDHOTEL","NSE"]],0,"INR",[904.75,3.2,0.35,2,2,2],null,901.55</div>'
        '<div><div>High</div><div>₹911.40</div><div>Low</div><div>₹892.10</div></div>'
        '</body></html>'
    )

    def _mock_send(self: httpx.Client, request: httpx.Request, **kwargs):
        if "yahoo.com" in str(request.url):
            return httpx.Response(429, text="Too Many Requests", request=request)
        return httpx.Response(200, text=html, request=request)

    monkeypatch.setattr(httpx.Client, "send", _mock_send)
    quotes = fetch_live_quotes(["INDHOTEL"], raw_root=tmp_path)
    assert "INDHOTEL" in quotes
    q = quotes["INDHOTEL"]
    assert q.source == "google_finance"
    assert q.last_price == 904.75
    assert q.day_low == 892.10
    assert q.day_high == 911.40
    assert list(tmp_path.rglob("*_INDHOTEL_google.html"))


def test_google_parser_handles_plain_rupee_span_when_day_range_absent(tmp_path: Path) -> None:
    html = '<html><body><span jsname="Pdsbrc"><span>₹1,682.50</span></span></body></html>'
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=html))
    with httpx.Client(transport=transport) as client:
        q = fetch_google_intraday("PVRINOX", raw_root=tmp_path, client=client)
    assert q.last_price == 1682.50
    assert q.day_low == 1682.50 and q.day_high == 1682.50


def test_intraday_two_stage_trailing_stop_gives_early_room_and_locks_post_target_profit() -> None:
    """Before Target 1 (+27%), a +16% move uses the wide 17% trail (96.28) so a
    normal pullback to 101 stays open; once Target 1 is crossed (+30% -> 130),
    the trail tightens to 12% (114.40) and locks profit on a drop to 113."""
    ch = _FakeCH(pl.DataFrame([{
        "as_of": datetime(2026, 11, 16, 13, 0, tzinfo=UTC),
        "symbol": "WINNER",
        "industry": "Metals",
        "qty": 500,
        "entry": 100.0,
        "last": 100.0,
        "stop": 92.5,
        "target": 500.0,  # 5x POSITIONAL runner ceiling
        "opened": date(2026, 11, 16),
        "horizon": "POSITIONAL",
        "sleeve": "MOMENTUM_BREAKOUT",
        "status": "OPEN",
        "pnl": 0.0,
    }]))
    quote = IntradayQuote(
        symbol="WINNER",
        session_date=date(2026, 11, 17),
        last_price=113.5,
        day_high=130.0,
        day_low=100.5,
        as_of=datetime(2026, 11, 17, 9, 30, tzinfo=UTC),
        source="yahoo_15m",
        bars=(
            # Bar 1: +16% -> V1 profit floor locks 100.5
            IntradayBar(ts=datetime(2026, 11, 17, 4, 0, tzinfo=UTC), open=101.0, high=116.0, low=100.5, close=114.0, volume=10000),
            # Bar 2: pullback to 101.0 (> 100.5) -> NOT shaken out! Rallies to 130 (+30%) -> S3 spline = 114.76!
            IntradayBar(ts=datetime(2026, 11, 17, 6, 0, tzinfo=UTC), open=114.0, high=130.0, low=101.0, close=128.0, volume=12000),
            # Bar 3: afternoon reversal to 113.0 (<= 114.76) -> exits in locked profit at 114.76!
            IntradayBar(ts=datetime(2026, 11, 17, 8, 45, tzinfo=UTC), open=127.0, high=127.5, low=113.0, close=113.5, volume=15000),
        ),
    )
    res = step_intraday_book(ch, {"WINNER": quote}, now_utc=datetime(2026, 11, 17, 9, 30, tzinfo=UTC))
    assert res["closed"] == ["WINNER"]
    ev = pl.concat(ch.inserts["ev.ledger_events"])
    payload = json.loads(ev.filter(pl.col("kind") == "EXIT_FILL")["payload"][0])
    assert payload["barrier_hit"] == "DOWN"
    assert payload["price"] == 114.76
    assert payload["pnl_rupees"] > 6_000


def test_intraday_ignores_morning_bars_from_same_day_before_eod_entry() -> None:
    """A position opened at 18:30 IST (13:00 UTC) on Nov 17 must NOT stop out on
    09:30 IST (04:00 UTC) bars from earlier that same morning."""
    ch = _FakeCH(pl.DataFrame([{
        "as_of": datetime(2026, 11, 17, 13, 0, tzinfo=UTC),
        "symbol": "PVRINOX",
        "industry": "Media",
        "qty": 30,
        "entry": 1677.4,
        "last": 1677.4,
        "stop": 1640.0,
        "target": 8387.0,
        "opened": date(2026, 11, 17),
        "horizon": "POSITIONAL",
        "sleeve": "MOMENTUM_BREAKOUT",
        "status": "OPEN",
        "pnl": 0.0,
    }]))
    quote = IntradayQuote(
        symbol="PVRINOX",
        session_date=date(2026, 11, 17),
        last_price=1677.4,
        day_high=1690.0,
        day_low=1631.7,
        as_of=datetime(2026, 11, 17, 15, 0, tzinfo=UTC),
        source="yahoo_15m",
        bars=(
            IntradayBar(ts=datetime(2026, 11, 17, 4, 0, tzinfo=UTC), open=1635.0, high=1650.0, low=1631.7, close=1648.0, volume=5000),
        ),
    )
    res = step_intraday_book(ch, {"PVRINOX": quote}, now_utc=datetime(2026, 11, 17, 15, 0, tzinfo=UTC))
    assert res["closed"] == []


def test_realistic_display_target_produces_sensible_rr_instead_of_5x() -> None:
    tgt = realistic_display_target(1677.4, 1540.52, "POSITIONAL", entry_hi=1727.72, atr=34.0)
    assert 1727.72 < tgt <= 1677.4 * 1.35
    rr = round((tgt - 1677.4) / (1677.4 - 1540.52), 2)
    assert 2.0 <= rr <= 4.0


class _StaleEodFakeCH(_FakeCH):
    def __init__(self, positions: pl.DataFrame, latest_rec_d: date, latest_bar_d: date) -> None:
        super().__init__(positions)
        self._latest_rec_d = latest_rec_d
        self._latest_bar_d = latest_bar_d

    def query_pit(self, table: str, *_a: object, **_k: object) -> pl.DataFrame:
        if table == "ev.recommendations":
            return pl.DataFrame({"hi": [self._latest_rec_d]})
        if table == "md.bars_1d":
            return pl.DataFrame({"hi": [self._latest_bar_d]})
        return pl.DataFrame()


def test_intraday_skips_when_eod_is_stale_preventing_cupid_crash_exit() -> None:
    """When nightly missed 2+ weekdays (e.g. Dec 18 -> Dec 31), intraday monitor
    must refuse to close stale OPEN lots at Dec 31's gap-down price."""
    ch = _StaleEodFakeCH(
        positions=pl.DataFrame([{
            "as_of": datetime(2026, 12, 19, 6, 38, tzinfo=UTC),
            "symbol": "CUPID",
            "industry": "Healthcare",
            "qty": 91,
            "entry": 430.95,
            "last": 442.85,
            "stop": 387.86,
            "target": 948.09,
            "opened": date(2026, 12, 17),
            "horizon": "POSITIONAL",
            "sleeve": "MOMENTUM_BREAKOUT",
            "status": "OPEN",
            "pnl": 1082.9,
        }]),
        latest_rec_d=date(2026, 12, 18),
        latest_bar_d=date(2026, 12, 18),
    )
    quote = IntradayQuote(
        symbol="CUPID",
        session_date=date(2026, 12, 31),
        last_price=198.15,
        day_high=292.05,
        day_low=198.15,
        as_of=datetime(2026, 12, 31, 10, 14, tzinfo=UTC),
        source="yahoo_15m",
        bars=(
            IntradayBar(
                ts=datetime(2026, 12, 31, 3, 45, tzinfo=UTC),
                open=289.65, high=292.05, low=280.0, close=285.0, volume=100000,
            ),
        ),
    )
    res = step_intraday_book(ch, {"CUPID": quote}, now_utc=datetime(2026, 12, 31, 10, 14, tzinfo=UTC))
    assert res["skipped"] is True
    assert "stale EOD" in res["reason"]
    assert res["closed"] == []
    assert "ev.positions" not in ch.inserts
    assert "ev.ledger_events" not in ch.inserts


def test_step_paper_book_blocks_duplicate_rebuy_on_overlapping_closed_lot() -> None:
    """Catch-up on Dec 21 must not re-buy CUPID if a Dec 17 lot was already closed on Dec 31."""
    from types import SimpleNamespace

    from ta_core.enums import Regime
    from ta_quant.nightly import step_paper_book

    ch = _FakeCH(pl.DataFrame([{
        "as_of": datetime(2026, 12, 31, 10, 14, tzinfo=UTC),
        "symbol": "CUPID",
        "industry": "Healthcare",
        "qty": 91,
        "entry": 430.95,
        "last": 289.65,
        "stop": 387.86,
        "target": 948.09,
        "opened": date(2026, 12, 17),
        "horizon": "POSITIONAL",
        "sleeve": "MOMENTUM_BREAKOUT",
        "status": "CLOSED",
        "pnl": -12947.47,
    }]))
    recs = pl.DataFrame([{
        "symbol": "CUPID",
        "industry": "Healthcare",
        "action": "BUY",
        "qty": 90,
        "entry_lo": 431.7,
        "entry_hi": 431.7,
        "stop": 388.53,
        "target": 561.21,
        "horizon": "POSITIONAL",
        "sleeve": "MOMENTUM_BREAKOUT",
        "reasons": ["V2_POS"],
        "afford_note": "V2 slot",
    }])
    bars = pl.DataFrame([{
        "d": date(2026, 12, 21),
        "symbol": "CUPID",
        "open": 442.85,
        "high": 444.25,
        "low": 430.0,
        "close": 431.7,
        "turnover": 2e8,
    }])
    res = SimpleNamespace(
        run_id="TEST-CATCHUP",
        d=date(2026, 12, 21),
        as_of=datetime(2026, 12, 31, 13, 15, tzinfo=UTC),
        regime=Regime.CHOP,
        recommendations=recs,
    )
    step_paper_book(ch, res, bars, auto_buy=True)
    assert "ev.positions" not in ch.inserts
    assert "ev.ledger_events" not in ch.inserts
