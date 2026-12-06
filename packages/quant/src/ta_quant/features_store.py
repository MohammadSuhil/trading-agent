"""Materialized daily feature store (`md.features_1d`) and ML factor catalog.

Bridges `ta_quant.pipeline.build_panel(...)` with ClickHouse `md.features_1d` so
nightly scoring, walk-forward backtests, and ML training share identical
PIT-guarded features (all reads via `GuardedClient.query_pit`).
"""
from __future__ import annotations

from datetime import date

import polars as pl
from ta_core.asof import AsOf
from ta_datafeed.store import GuardedClient
from ta_quant.factors.price import FACTOR_COLUMNS
from ta_quant.trend import LOOKBACKS

__all__ = [
    "FEATURES_1D_COLUMNS",
    "FEATURE_COLUMNS",
    "load_features_1d",
    "materialize_features_1d",
    "to_features_1d_frame",
]

#: Exact column order and Polars dtypes matching `infra/clickhouse/schema.sql` (`md.features_1d`).
FEATURES_1D_SPEC: tuple[tuple[str, pl.DataType], ...] = (
    ("d", pl.Date),
    ("symbol", pl.Utf8),
    ("industry", pl.Utf8),
    ("close", pl.Float64),
    ("ret_1d", pl.Float32),
    ("ret_5d", pl.Float32),
    ("ret_21d", pl.Float32),
    ("ret_63d", pl.Float32),
    ("ret_126d", pl.Float32),
    ("ret_252d", pl.Float32),
    ("mom_12_1", pl.Float32),
    ("sma20", pl.Float32),
    ("sma50", pl.Float32),
    ("sma200", pl.Float32),
    ("ma_stack", pl.Int8),
    ("atr14", pl.Float32),
    ("realised_vol_21d", pl.Float32),
    ("rsi14", pl.Float32),
    ("adx14", pl.Float32),
    ("bb_z", pl.Float32),
    ("dist_52w_high", pl.Float32),
    ("dist_52w_low", pl.Float32),
    ("rvol_20", pl.Float32),
    ("adtv_20", pl.Float64),
    ("turnover", pl.Float64),
    ("deliv_pct", pl.Float32),
    ("rs_vs_nifty_21d", pl.Float32),
    ("rs_vs_sector_21d", pl.Float32),
    ("liquidity_ok", pl.UInt8),
    ("knowledge_time", pl.Datetime("ms", "UTC")),
)

FEATURES_1D_COLUMNS: tuple[str, ...] = tuple(name for name, _ in FEATURES_1D_SPEC)

_TREND_NUMERIC_COLUMNS: tuple[str, ...] = (
    *(f"t_drift_{n}" for n in LOOKBACKS),
    *(f"er_{n}" for n in LOOKBACKS),
    "adx_delta_10",
    "flips_63d",
    "bars_seen",
)

_FEATURES_1D_NUMERIC_EXTRAS: tuple[str, ...] = (
    "close",
    "turnover",
    "deliv_pct",
    "rs_vs_nifty_21d",
    "rs_vs_sector_21d",
    "liquidity_ok",
)


def _dedup_preserve(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


#: All numeric ML factor columns plus numeric `md.features_1d` columns.
FEATURE_COLUMNS: tuple[str, ...] = _dedup_preserve(
    [
        *FACTOR_COLUMNS,
        *_TREND_NUMERIC_COLUMNS,
        *(
            name
            for name, _ in FEATURES_1D_SPEC
            if name not in {"d", "symbol", "industry", "knowledge_time"}
        ),
        *_FEATURES_1D_NUMERIC_EXTRAS,
    ]
)

#: Liquidity thresholds matching `ta_ledger.risk.RiskConfig` (`RISK-11`).
_MIN_ADTV_RUPEES: float = 5e7
_MIN_PRICE: float = 30.0
_MIN_TRADES: int = 3_000
_MIN_LISTED_SESSIONS: int = 150


def _empty_features_1d_frame() -> pl.DataFrame:
    return pl.DataFrame(schema={name: dtype for name, dtype in FEATURES_1D_SPEC})


def to_features_1d_frame(panel: pl.DataFrame, d: date, as_of: AsOf) -> pl.DataFrame:
    """Map `build_panel(...)` output for session `d` onto the exact `md.features_1d` schema.

    Computes missing `ma_stack`, `liquidity_ok`, `rs_vs_nifty_21d`, `rs_vs_sector_21d`,
    and `deliv_pct` safely if absent, and casts/fills all columns to ClickHouse
    non-nullable types with `knowledge_time = as_of.ts`.
    """
    if panel.is_empty() or "d" not in panel.columns:
        return _empty_features_1d_frame()

    day = panel.filter(pl.col("d") == d)
    if day.is_empty():
        return _empty_features_1d_frame()

    cols = set(day.columns)

    if "industry" not in cols:
        day = day.with_columns(pl.lit("Unclassified").alias("industry"))
    else:
        day = day.with_columns(pl.col("industry").cast(pl.Utf8).fill_null("Unclassified"))

    # Ensure required base columns exist before derived expressions.
    for base_col, default_val, dtype in (
        ("close", 0.0, pl.Float64),
        ("sma20", 0.0, pl.Float32),
        ("sma50", 0.0, pl.Float32),
        ("sma200", 0.0, pl.Float32),
        ("ret_21d", 0.0, pl.Float32),
        ("adtv_20", 0.0, pl.Float64),
        ("turnover", 0.0, pl.Float64),
    ):
        if base_col not in day.columns:
            day = day.with_columns(pl.lit(default_val).cast(dtype).alias(base_col))

    if "ma_stack" not in day.columns:
        day = day.with_columns(
            pl.when(
                (pl.col("close") > pl.col("sma20"))
                & (pl.col("sma20") > pl.col("sma50"))
                & (pl.col("sma50") > pl.col("sma200"))
            )
            .then(1)
            .when(
                (pl.col("close") < pl.col("sma20"))
                & (pl.col("sma20") < pl.col("sma50"))
                & (pl.col("sma50") < pl.col("sma200"))
            )
            .then(-1)
            .otherwise(0)
            .cast(pl.Int8)
            .alias("ma_stack")
        )

    if "deliv_pct" not in day.columns:
        day = day.with_columns(pl.lit(0.0).cast(pl.Float32).alias("deliv_pct"))

    if "rs_vs_nifty_21d" not in day.columns:
        # Cross-sectional excess 21d return relative to day's market median (strictly same-day PIT).
        day = day.with_columns(
            (pl.col("ret_21d").fill_null(0.0) - pl.col("ret_21d").fill_null(0.0).median())
            .fill_null(0.0)
            .fill_nan(0.0)
            .cast(pl.Float32)
            .alias("rs_vs_nifty_21d")
        )

    if "rs_vs_sector_21d" not in day.columns:
        day = day.with_columns(
            (
                pl.col("ret_21d").fill_null(0.0)
                - pl.col("ret_21d").fill_null(0.0).median().over("industry")
            )
            .fill_null(0.0)
            .fill_nan(0.0)
            .cast(pl.Float32)
            .alias("rs_vs_sector_21d")
        )

    if "liquidity_ok" not in day.columns:
        liq_expr = (pl.col("adtv_20").fill_null(0.0) >= _MIN_ADTV_RUPEES) & (
            pl.col("close").fill_null(0.0) >= _MIN_PRICE
        )
        if "n_trades" in day.columns:
            liq_expr = liq_expr & (pl.col("n_trades").fill_null(0) >= _MIN_TRADES)
        if "bars_seen" in day.columns:
            liq_expr = liq_expr & (pl.col("bars_seen").fill_null(0) >= _MIN_LISTED_SESSIONS)
        day = day.with_columns(liq_expr.cast(pl.UInt8).alias("liquidity_ok"))

    day = day.with_columns(
        pl.lit(as_of.ts).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time")
    )

    select_exprs: list[pl.Expr] = []
    for name, dtype in FEATURES_1D_SPEC:
        if name == "d":
            select_exprs.append(pl.col("d").cast(pl.Date))
        elif name == "symbol":
            select_exprs.append(pl.col("symbol").cast(pl.Utf8))
        elif name == "industry":
            select_exprs.append(pl.col("industry").cast(pl.Utf8).fill_null("Unclassified"))
        elif name == "knowledge_time":
            select_exprs.append(pl.col("knowledge_time").cast(pl.Datetime("ms", "UTC")))
        elif name in day.columns:
            if dtype in (pl.Float32, pl.Float64):
                select_exprs.append(
                    pl.col(name).cast(dtype).fill_nan(0.0).fill_null(0.0).alias(name)
                )
            else:
                select_exprs.append(pl.col(name).cast(dtype).fill_null(0).alias(name))
        else:
            default = 0.0 if dtype in (pl.Float32, pl.Float64) else 0
            select_exprs.append(pl.lit(default).cast(dtype).alias(name))

    return day.select(select_exprs)


def materialize_features_1d(
    ch: GuardedClient,
    panel: pl.DataFrame,
    d: date,
    as_of: AsOf,
) -> int:
    """Insert session `d`'s feature rows into `md.features_1d`. Skips if empty."""
    frame = to_features_1d_frame(panel, d, as_of)
    if frame.is_empty():
        return 0
    return int(ch.insert_df("md.features_1d", frame))


def load_features_1d(
    ch: GuardedClient,
    start_d: date,
    end_d: date,
    as_of: AsOf,
) -> pl.DataFrame:
    """PIT-guarded read from `md.features_1d` over `[start_d, end_d]`, deduplicated on `(symbol, d)`."""
    df = ch.query_pit(
        "md.features_1d",
        as_of,
        columns="*",
        where=f"d >= '{start_d.isoformat()}' AND d <= '{end_d.isoformat()}'",
        order_by="symbol ASC, d ASC",
    )
    if df.is_empty():
        return df
    if "knowledge_time" in df.columns:
        df = df.sort("knowledge_time")
    return df.unique(subset=["symbol", "d"], keep="last").sort(["symbol", "d"])
