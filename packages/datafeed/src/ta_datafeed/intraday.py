"""Free live & 15-minute intraday NSE quotes for active positions.

Why this is scoped strictly to active open positions (5-12 symbols):
bulk-scraping 2,700 symbols every 15 minutes gets rate-limited (HTTP 429),
whereas polling only open positions requires a handful of requests per 15-minute
bar. Yahoo Finance v8 (`query2` -> `query1`) supplies full 15-minute OHLCV
candles plus intraday high/low; Google Finance (`quote/<SYM>:NSE`) acts as an
automatic zero-key fallback if Yahoo throttles or fails.

Raw response bytes are written under `data/raw/YYYY/MM/DD/intraday/` BEFORE any
JSON or HTML parsing (Governing Principle #3 / Invariant I-07).
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import polars as pl

from .http import DEFAULT_UA, FetchError

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

YAHOO_HOSTS: tuple[str, ...] = (
    "https://query2.finance.yahoo.com",
    "https://query1.finance.yahoo.com",
)
GOOGLE_QUOTE_URL = "https://www.google.com/finance/quote/{ticker}"

_GOOGLE_PDSBRC_RE = re.compile(r'jsname="Pdsbrc"[^>]*>\s*<span>\s*₹\s*([0-9,]+(?:\.[0-9]+)?)')
_GOOGLE_QUOTE6_FMT = (
    r'"{sym}"\s*,\s*"NSE"\][^\n]{{0,200}}?,\s*0\s*,\s*"INR"\s*,\s*'
    r'\[\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*-?[0-9.]+\s*,\s*-?[0-9.]+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\]'
)
_GOOGLE_HIGH_RE = re.compile(r">High</div>\s*<div[^>]*>\s*₹\s*([0-9,]+(?:\.[0-9]+)?)")
_GOOGLE_LOW_RE = re.compile(r">Low</div>\s*<div[^>]*>\s*₹\s*([0-9,]+(?:\.[0-9]+)?)")
_GOOGLE_RANGE_RE = re.compile(
    r"Day\s+range.*?₹\s*([0-9,]+(?:\.[0-9]+)?)\s*-\s*₹\s*([0-9,]+(?:\.[0-9]+)?)",
    re.IGNORECASE | re.DOTALL,
)

__all__ = [
    "IntradayBar",
    "IntradayQuote",
    "bars_to_clickhouse_df",
    "fetch_google_intraday",
    "fetch_live_quotes",
    "fetch_yahoo_intraday",
]


@dataclass(frozen=True, slots=True)
class IntradayBar:
    """One intraday OHLCV candle timestamped in UTC."""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True, slots=True)
class IntradayQuote:
    """Live intraday snapshot + intraday candle series for one NSE equity."""

    symbol: str
    session_date: date
    last_price: float
    day_high: float
    day_low: float
    as_of: datetime
    source: str
    bars: tuple[IntradayBar, ...] = ()


def _archive_raw(
    raw_root: Path | str,
    now_utc: datetime,
    symbol: str,
    source_tag: str,
    ext: str,
    body: bytes,
) -> Path:
    now_ist = now_utc.astimezone(IST)
    safe_sym = re.sub(r"[^A-Za-z0-9_-]", "_", symbol.upper())
    out_dir = Path(raw_root) / f"{now_ist:%Y/%m/%d}" / "intraday"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{now_utc:%H%M%S_%f}_{safe_sym}_{source_tag}.{ext}"
    path.write_bytes(body)
    return path


def _parse_yahoo_chart(symbol: str, body: bytes, as_of: datetime) -> IntradayQuote:
    payload = json.loads(body.decode("utf-8"))
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        raise FetchError(f"Yahoo chart returned empty result for {symbol}")
    res = results[0]
    meta = res.get("meta") or {}

    timestamps = res.get("timestamp") or []
    quotes = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    vols = quotes.get("volume") or []

    bars: list[IntradayBar] = []
    for idx, ts_raw in enumerate(timestamps):
        c_val = closes[idx] if idx < len(closes) else None
        if c_val is None:
            continue
        c_f = float(c_val)
        o_f = float(opens[idx]) if idx < len(opens) and opens[idx] is not None else c_f
        h_f = float(highs[idx]) if idx < len(highs) and highs[idx] is not None else max(o_f, c_f)
        l_f = float(lows[idx]) if idx < len(lows) and lows[idx] is not None else min(o_f, c_f)
        v_i = int(vols[idx]) if idx < len(vols) and vols[idx] is not None else 0
        bars.append(
            IntradayBar(
                ts=datetime.fromtimestamp(int(ts_raw), tz=UTC),
                open=round(o_f, 2),
                high=round(h_f, 2),
                low=round(l_f, 2),
                close=round(c_f, 2),
                volume=max(0, v_i),
            )
        )
    bars.sort(key=lambda b: b.ts)

    reg_price = meta.get("regularMarketPrice")
    if reg_price is None and bars:
        reg_price = bars[-1].close
    if reg_price is None or float(reg_price) <= 0:
        raise FetchError(f"Yahoo chart missing positive regularMarketPrice for {symbol}")
    last_px = round(float(reg_price), 2)

    cand_highs = [last_px] + [b.high for b in bars]
    cand_lows = [last_px] + [b.low for b in bars]
    if meta.get("regularMarketDayHigh"):
        cand_highs.append(float(meta["regularMarketDayHigh"]))
    if meta.get("regularMarketDayLow") and float(meta["regularMarketDayLow"]) > 0:
        cand_lows.append(float(meta["regularMarketDayLow"]))

    reg_time = meta.get("regularMarketTime")
    if bars:
        sess_d = bars[-1].ts.astimezone(IST).date()
    elif reg_time:
        sess_d = datetime.fromtimestamp(int(reg_time), tz=UTC).astimezone(IST).date()
    else:
        sess_d = as_of.astimezone(IST).date()

    return IntradayQuote(
        symbol=symbol.upper(),
        session_date=sess_d,
        last_price=last_px,
        day_high=round(max(cand_highs), 2),
        day_low=round(min(cand_lows), 2),
        as_of=as_of,
        source="yahoo_15m",
        bars=tuple(bars),
    )


def fetch_yahoo_intraday(
    symbol: str,
    *,
    interval: str = "15m",
    raw_root: Path | str = "data/raw",
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> IntradayQuote:
    """Fetch 15m intraday candles + live quote from Yahoo Finance (`query2` -> `query1`)."""
    sym = symbol.upper().strip()
    encoded = quote(f"{sym}.NS", safe="-.")
    own_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_UA, "Accept": "application/json"},
    )
    last_err: Exception | None = None
    try:
        for host in YAHOO_HOSTS:
            url = f"{host}/v8/finance/chart/{encoded}?interval={interval}&range=1d"
            try:
                resp = http.get(url)
                if resp.status_code != 200:
                    raise FetchError(f"{url}: HTTP {resp.status_code}")
                now_utc = datetime.now(UTC)
                _archive_raw(raw_root, now_utc, sym, "yahoo", "json", resp.content)
                return _parse_yahoo_chart(sym, resp.content, now_utc)
            except Exception as e:  # noqa: BLE001
                last_err = e
                continue
        raise FetchError(f"Yahoo intraday fetch failed for {sym}: {last_err}")
    finally:
        if own_client:
            http.close()


def _parse_google_quote(symbol: str, body: bytes, as_of: datetime) -> IntradayQuote:
    html = body.decode("utf-8", errors="replace")
    sym = symbol.upper().strip()
    m_hero = _GOOGLE_PDSBRC_RE.search(html)
    if m_hero:
        last_px = round(float(m_hero.group(1).replace(",", "")), 2)
    else:
        m_q6 = re.search(_GOOGLE_QUOTE6_FMT.format(sym=re.escape(sym)), html)
        if not m_q6:
            raise FetchError(f"Google Finance quote price not found for {sym}")
        last_px = round(float(m_q6.group(1)), 2)

    if last_px <= 0:
        raise FetchError(f"Google Finance non-positive price for {sym}: {last_px}")

    day_lo = last_px
    day_hi = last_px
    m_hi = _GOOGLE_HIGH_RE.search(html)
    m_lo = _GOOGLE_LOW_RE.search(html)
    if m_hi and m_lo:
        lo_cand = float(m_lo.group(1).replace(",", ""))
        hi_cand = float(m_hi.group(1).replace(",", ""))
        if lo_cand > 0 and hi_cand >= lo_cand:
            day_lo = round(min(lo_cand, last_px), 2)
            day_hi = round(max(hi_cand, last_px), 2)
    else:
        m_rng = _GOOGLE_RANGE_RE.search(html)
        if m_rng:
            lo_cand = float(m_rng.group(1).replace(",", ""))
            hi_cand = float(m_rng.group(2).replace(",", ""))
            if lo_cand > 0 and hi_cand >= lo_cand:
                day_lo = round(min(lo_cand, last_px), 2)
                day_hi = round(max(hi_cand, last_px), 2)

    sess_d = as_of.astimezone(IST).date()
    synth_bar = IntradayBar(
        ts=as_of,
        open=last_px,
        high=day_hi,
        low=day_lo,
        close=last_px,
        volume=0,
    )
    return IntradayQuote(
        symbol=symbol.upper(),
        session_date=sess_d,
        last_price=last_px,
        day_high=day_hi,
        day_low=day_lo,
        as_of=as_of,
        source="google_finance",
        bars=(synth_bar,),
    )


def fetch_google_intraday(
    symbol: str,
    *,
    raw_root: Path | str = "data/raw",
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> IntradayQuote:
    """Fallback live NSE quote fetcher using Google Finance."""
    sym = symbol.upper().strip()
    url = GOOGLE_QUOTE_URL.format(ticker=quote(f"{sym}:NSE", safe=":-."))
    own_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_UA, "Accept": "text/html"},
    )
    try:
        resp = http.get(url)
        if resp.status_code != 200:
            raise FetchError(f"{url}: HTTP {resp.status_code}")
        now_utc = datetime.now(UTC)
        _archive_raw(raw_root, now_utc, sym, "google", "html", resp.content)
        return _parse_google_quote(sym, resp.content, now_utc)
    except httpx.HTTPError as e:
        raise FetchError(f"{url}: {e}") from e
    finally:
        if own_client:
            http.close()


def fetch_live_quotes(
    symbols: Sequence[str],
    *,
    interval: str = "15m",
    raw_root: Path | str = "data/raw",
    timeout: float = 10.0,
) -> dict[str, IntradayQuote]:
    """Fetch intraday quotes for `symbols`: Yahoo 15m primary, Google Finance fallback."""
    unique_syms = list(dict.fromkeys(s.upper().strip() for s in symbols if s and s.strip()))
    if not unique_syms:
        return {}

    out: dict[str, IntradayQuote] = {}
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
    ) as client:
        for idx, sym in enumerate(unique_syms):
            if idx > 0:
                time.sleep(0.35)
            try:
                out[sym] = fetch_yahoo_intraday(
                    sym, interval=interval, raw_root=raw_root, timeout=timeout, client=client
                )
            except Exception as y_err:  # noqa: BLE001
                log.warning("Yahoo 15m failed for %s (%s); falling back to Google Finance", sym, y_err)
                try:
                    out[sym] = fetch_google_intraday(
                        sym, raw_root=raw_root, timeout=timeout, client=client
                    )
                except Exception as g_err:  # noqa: BLE001
                    log.warning("Google Finance fallback also failed for %s: %s", sym, g_err)
    return out


def bars_to_clickhouse_df(quotes: Sequence[IntradayQuote]) -> pl.DataFrame:
    """Convert fetched intraday bars into `md.bars_1m` schema."""
    rows: list[dict[str, object]] = []
    for q in quotes:
        for b in q.bars:
            rows.append({
                "ts": b.ts.astimezone(IST).replace(microsecond=0),
                "symbol": q.symbol,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
                "knowledge_time": q.as_of,
                "source": q.source,
            })
    if not rows:
        return pl.DataFrame()
    return pl.DataFrame(
        rows,
        schema={
            "ts": pl.Datetime("ms", "Asia/Kolkata"),
            "symbol": pl.Utf8,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.UInt64,
            "knowledge_time": pl.Datetime("ms", "UTC"),
            "source": pl.Utf8,
        },
    )
