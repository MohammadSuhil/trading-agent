"""PIT-safe learning loop: uniqueness weights, isotonic calibration, benchmark sync,
reason attribution, and Beta-binomial posteriors.

All reads of PIT tables go through `GuardedClient.query_pit` (Invariants I-01..I-04, P-12).
Every calculation uses only outcomes with `exit_date <= d` so no future resolution leaks
into an earlier decision.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import logging
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl
from ta_core.asof import AsOf
from ta_datafeed.store import GuardedClient

log = logging.getLogger(__name__)

__all__ = [
    "LIVE_LEARNING_ARMS",
    "compute_uniqueness_weights",
    "fit_confidence_calibrator",
    "summarize_independent_outcomes",
    "sync_benchmark_1d",
    "update_attribution_and_posteriors",
]

LIVE_LEARNING_ARMS: tuple[str, ...] = (
    "DETERMINISTIC",
    "SHADOW_BUY",
    "SHADOW_WATCH",
    "LLM_COMMITTEE",
)


def compute_uniqueness_weights(outcomes: pl.DataFrame) -> pl.DataFrame:
    """Attach López de Prado interval-concurrency `uniqueness_w` in (0, 1] per row.

    Overlapping `[entry_date, exit_date]` intervals on the same symbol share the same
    underlying price path and are not independent observations. For each outcome on a
    symbol, `uniqueness_w = 1 / overlap_count`, where `overlap_count` is the number of
    outcomes on that same symbol whose `[entry_date, exit_date]` interval intersects it.
    Non-overlapping trades keep `uniqueness_w = 1.0`.

    >>> import polars as pl
    >>> from datetime import date
    >>> df = pl.DataFrame({
    ...     "rec_id": ["a", "b", "c"],
    ...     "symbol": ["INFY", "INFY", "TCS"],
    ...     "entry_date": [date(2026, 11, 1), date(2026, 11, 3), date(2026, 11, 1)],
    ...     "exit_date": [date(2026, 11, 10), date(2026, 11, 12), date(2026, 11, 10)],
    ... })
    >>> compute_uniqueness_weights(df)["uniqueness_w"].to_list()
    [0.5, 0.5, 1.0]
    """
    if outcomes.is_empty():
        if "uniqueness_w" in outcomes.columns:
            return outcomes
        return outcomes.with_columns(pl.lit(1.0, dtype=pl.Float32).alias("uniqueness_w"))

    rows = outcomes.select(["symbol", "entry_date", "exit_date"]).to_dicts()
    by_sym: dict[str, list[tuple[int, date, date]]] = {}
    for idx, r in enumerate(rows):
        sym = str(r["symbol"])
        ed = r["entry_date"]
        xd = r["exit_date"]
        if ed is None or xd is None:
            continue
        by_sym.setdefault(sym, []).append((idx, ed, xd))

    weights = [1.0] * len(rows)
    for items in by_sym.values():
        starts = sorted(s for _, s, e in items if s <= e)
        ends = sorted(e for _, s, e in items if s <= e)
        if len(starts) == len(items):
            for i_idx, i_start, i_end in items:
                overlaps = bisect_right(starts, i_end) - bisect_left(ends, i_start)
                weights[i_idx] = round(1.0 / max(1, overlaps), 4)
        else:
            for i_idx, i_start, i_end in items:
                overlaps = 0
                for _, j_start, j_end in items:
                    if i_start <= j_end and j_start <= i_end:
                        overlaps += 1
                weights[i_idx] = round(1.0 / max(1, overlaps), 4)

    return outcomes.with_columns(pl.Series("uniqueness_w", weights, dtype=pl.Float32))


def summarize_independent_outcomes(outcomes: pl.DataFrame) -> dict[str, Any]:
    """Report outcome statistics weighted by `uniqueness_w` (independent trades only).

    >>> import polars as pl
    >>> from datetime import date
    >>> df = pl.DataFrame({
    ...     "symbol": ["A", "A", "B"],
    ...     "entry_date": [date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 1)],
    ...     "exit_date": [date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 5)],
    ...     "r_multiple": [2.0, 2.0, -1.0],
    ... })
    >>> s = summarize_independent_outcomes(df)
    >>> round(s["n_eff"], 2), round(s["win_rate"], 2), round(s["mean_r"], 2)
    (2.0, 0.5, 0.5)
    """
    if outcomes.is_empty():
        return {"n_raw": 0, "n_eff": 0.0, "win_rate": None, "mean_r": None}

    df = (
        outcomes
        if "uniqueness_w" in outcomes.columns
        else compute_uniqueness_weights(outcomes)
    )
    w = df["uniqueness_w"].cast(pl.Float64).to_numpy()
    r = df["r_multiple"].cast(pl.Float64).to_numpy()
    w_sum = float(np.sum(w))
    if w_sum <= 0:
        return {"n_raw": len(df), "n_eff": 0.0, "win_rate": None, "mean_r": None}
    wins = (r > 0.0).astype(np.float64)
    return {
        "n_raw": int(len(df)),
        "n_eff": round(w_sum, 3),
        "win_rate": round(float(np.sum(w * wins) / w_sum), 4),
        "mean_r": round(float(np.sum(w * r) / w_sum), 4),
    }


def _pav_isotonic(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Weighted Pool Adjacent Violators (PAV) non-decreasing isotonic regression."""
    order = np.argsort(x, kind="mergesort")
    xs = x[order]
    ys = y[order]
    ws = np.maximum(w[order], 1e-9)

    # Blocks: [sum_wy, sum_w, min_x, max_x]
    blocks: list[list[float]] = []
    for xi, yi, wi in zip(xs, ys, ws, strict=True):
        blocks.append([float(wi * yi), float(wi), float(xi), float(xi)])
        while len(blocks) >= 2:
            prev = blocks[-2]
            curr = blocks[-1]
            if (prev[0] / prev[1]) > (curr[0] / curr[1]):
                merged = [
                    prev[0] + curr[0],
                    prev[1] + curr[1],
                    prev[2],
                    curr[3],
                ]
                blocks[-2] = merged
                blocks.pop()
            else:
                break

    knots_x = np.array([0.5 * (b[2] + b[3]) for b in blocks], dtype=np.float64)
    knots_y = np.array([np.clip(b[0] / b[1], 0.01, 0.99) for b in blocks], dtype=np.float64)
    return knots_x, knots_y


def fit_confidence_calibrator(
    outcomes: pl.DataFrame,
    *,
    as_of_d: date,
    min_n_eff: float = 30.0,
) -> Callable[[float], float] | None:
    """Fit a PIT-safe isotonic calibrator on independent resolved outcomes (`exit_date <= as_of_d`).

    Refuses (returns `None`) when effective sample size `n_eff < min_n_eff` (Invariants
    I-15 and P-12). Only rows with `stated_conf > 0` and `exit_date <= as_of_d` are used.
    """
    if outcomes.is_empty():
        return None
    pit = outcomes.filter(
        (pl.col("exit_date") <= pl.lit(as_of_d))
        & (pl.col("stated_conf").is_not_null())
        & (pl.col("stated_conf") > 0.0)
    )
    if pit.is_empty():
        return None
    pit = compute_uniqueness_weights(pit)
    w = pit["uniqueness_w"].cast(pl.Float64).to_numpy()
    if float(np.sum(w)) < min_n_eff:
        return None
    x = pit["stated_conf"].cast(pl.Float64).to_numpy()
    y = (pit["r_multiple"].cast(pl.Float64).to_numpy() > 0.0).astype(np.float64)
    knots_x, knots_y = _pav_isotonic(x, y, w)

    def _calibrate(p: float) -> float:
        return round(float(np.interp(float(p), knots_x, knots_y)), 4)

    return _calibrate


def sync_benchmark_1d(ch: GuardedClient, as_of: AsOf) -> int:
    """Populate `md.benchmark_1d` from `md.index_1d` (`Nifty 500`) for any missing dates."""
    idx = ch.query_pit(
        "md.index_1d",
        as_of,
        columns="d, close, knowledge_time",
        where="index_name = 'Nifty 500'",
        order_by="d ASC",
    )
    if idx.is_empty():
        return 0
    idx = (
        idx.sort("knowledge_time")
        .unique(subset=["d"], keep="last")
        .sort("d")
        .with_columns(
            (pl.col("close") / pl.col("close").shift(1) - 1.0)
            .fill_null(0.0)
            .cast(pl.Float32)
            .alias("ret_1d")
        )
    )

    try:
        existing = ch.query_pit(
            "md.benchmark_1d",
            as_of,
            columns="d",
            where="index_id = 'NIFTY500'",
        )
        have_dates = set(existing["d"].to_list()) if not existing.is_empty() else set()
    except Exception:  # noqa: BLE001
        have_dates = set()

    missing = idx.filter(~pl.col("d").is_in(list(have_dates))) if have_dates else idx
    if missing.is_empty():
        return 0

    out = missing.select([
        pl.col("d").cast(pl.Date),
        pl.lit("NIFTY500").alias("index_id"),
        pl.lit("PRICE").alias("series_kind"),
        pl.col("close").cast(pl.Float64),
        pl.col("ret_1d").cast(pl.Float32),
        pl.lit("PUBLISHED_PRICE").alias("tri_source"),
        pl.lit(as_of.ts).cast(pl.Datetime("ms", "UTC")).alias("knowledge_time"),
    ])
    ch.insert_df("md.benchmark_1d", out)
    return len(out)


def update_attribution_and_posteriors(
    ch: GuardedClient,
    d: date,
    as_of: AsOf,
) -> tuple[int, int]:
    """Populate `ev.attribution` and `ev.posteriors` from PIT-bounded resolved outcomes.

    Uses only outcomes with `exit_date <= d` in live/shadow arms, weighted by
    `uniqueness_w` so overlapping shadow repeats do not inflate `n_eff`.
    Returns `(attribution_rows_inserted, posterior_rows_inserted)`.
    """
    arms_sql = ", ".join(f"'{a}'" for a in LIVE_LEARNING_ARMS)
    outcomes = ch.query_pit(
        "ev.outcomes",
        as_of,
        columns=(
            "rec_id, symbol, arm, horizon, entry_date, exit_date, "
            "r_multiple, regime, knowledge_time"
        ),
        where=f"arm IN ({arms_sql}) AND exit_date <= '{d.isoformat()}'",
        order_by="exit_date ASC",
    )
    if outcomes.is_empty():
        return 0, 0

    outcomes = outcomes.sort("knowledge_time").unique(subset=["rec_id", "arm"], keep="last")
    outcomes = compute_uniqueness_weights(outcomes)

    # Load matching recommendations for reason_codes, industry, sleeve (PIT-bounded)
    syms = sorted({str(s) for s in outcomes["symbol"].to_list()})
    recs_by_key: dict[tuple[str, date], dict[str, Any]] = {}
    if syms:
        in_syms = ", ".join(f"'{s.replace(chr(39), '')}'" for s in syms)
        try:
            recs = ch.query_pit(
                "ev.recommendations",
                as_of,
                columns="d, symbol, industry, sleeve, horizon, reasons, knowledge_time",
                where=f"symbol IN ({in_syms})",
                order_by="knowledge_time ASC",
            )
            for r in recs.iter_rows(named=True):
                recs_by_key[(str(r["symbol"]), r["d"])] = r
        except Exception as e:  # noqa: BLE001
            log.warning("attribution rec lookup failed: %s", e)

    try:
        existing_attr = ch.query_pit(
            "ev.attribution",
            as_of,
            columns="rec_id, reason_code",
        )
        have_attr = {
            (str(r["rec_id"]), str(r["reason_code"]))
            for r in existing_attr.iter_rows(named=True)
        } if not existing_attr.is_empty() else set()
    except Exception:  # noqa: BLE001
        have_attr = set()

    attr_rows: list[dict[str, Any]] = []
    all_attr_for_posteriors: list[dict[str, Any]] = []
    for r in outcomes.iter_rows(named=True):
        rec_id = str(r["rec_id"])
        sym = str(r["symbol"])
        ed = r["entry_date"]
        xd = r["exit_date"]
        arm = str(r["arm"])
        horizon = str(r["horizon"] or "SWING")
        regime = str(r["regime"] or "UNKNOWN")
        r_mult = float(r["r_multiple"] or 0.0)
        uw = float(r["uniqueness_w"] or 1.0)

        meta = recs_by_key.get((sym, ed), {})
        industry = str(meta.get("industry") or "")
        sleeve = str(meta.get("sleeve") or "MOMENTUM_BREAKOUT")
        reasons = list(meta.get("reasons") or [])
        if not reasons:
            reasons = ["UNATTRIBUTED"]

        per_reason_w = round(uw / len(reasons), 4)
        for rc in reasons:
            rc_s = str(rc)
            row = {
                "rec_id": rec_id,
                "reason_code": rc_s,
                "arm": arm,
                "industry": industry,
                "regime": regime,
                "sleeve": sleeve,
                "horizon": horizon,
                "r_multiple": r_mult,
                "weight": per_reason_w,
                "resolved_date": xd,
                "knowledge_time": as_of.ts,
            }
            all_attr_for_posteriors.append(row)
            if (rec_id, rc_s) not in have_attr:
                attr_rows.append(row)
                have_attr.add((rec_id, rc_s))

    if attr_rows:
        attr_df = pl.DataFrame(
            attr_rows,
            schema={
                "rec_id": pl.Utf8,
                "reason_code": pl.Utf8,
                "arm": pl.Utf8,
                "industry": pl.Utf8,
                "regime": pl.Utf8,
                "sleeve": pl.Utf8,
                "horizon": pl.Utf8,
                "r_multiple": pl.Float32,
                "weight": pl.Float32,
                "resolved_date": pl.Date,
                "knowledge_time": pl.Datetime("ms", "UTC"),
            },
        )
        ch.insert_df("ev.attribution", attr_df)

    # Aggregate Beta-binomial posteriors per (reason_code, regime, horizon)
    buckets: dict[tuple[str, str, str], dict[str, float]] = {}
    for row in all_attr_for_posteriors:
        key = (row["reason_code"], row["regime"], row["horizon"])
        b = buckets.setdefault(key, {"w_sum": 0.0, "w_win": 0.0, "w_r": 0.0})
        wt = float(row["weight"])
        b["w_sum"] += wt
        if float(row["r_multiple"]) > 0.0:
            b["w_win"] += wt
        b["w_r"] += wt * float(row["r_multiple"])

    post_rows: list[dict[str, Any]] = []
    for (rc, reg, hor), b in sorted(buckets.items()):
        n_eff = b["w_sum"]
        alpha = 1.0 + b["w_win"]
        beta = 1.0 + max(0.0, n_eff - b["w_win"])
        p_hat = alpha / (alpha + beta)
        exp_r = (b["w_r"] / n_eff) if n_eff > 0 else 0.0
        post_rows.append({
            "as_of": d,
            "reason_code": rc,
            "regime": reg,
            "horizon": hor,
            "alpha": round(alpha, 4),
            "beta": round(beta, 4),
            "p_hat": round(p_hat, 4),
            "n_eff": round(n_eff, 4),
            "gated": 1 if n_eff >= 30.0 else 0,
            "expectancy_r": round(exp_r, 4),
            "knowledge_time": as_of.ts,
        })

    if post_rows:
        post_df = pl.DataFrame(
            post_rows,
            schema={
                "as_of": pl.Date,
                "reason_code": pl.Utf8,
                "regime": pl.Utf8,
                "horizon": pl.Utf8,
                "alpha": pl.Float64,
                "beta": pl.Float64,
                "p_hat": pl.Float32,
                "n_eff": pl.Float32,
                "gated": pl.UInt8,
                "expectancy_r": pl.Float32,
                "knowledge_time": pl.Datetime("ms", "UTC"),
            },
        )
        ch.insert_df("ev.posteriors", post_df)

    return len(attr_rows), len(post_rows)
