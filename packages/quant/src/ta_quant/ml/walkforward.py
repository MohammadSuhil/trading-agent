"""Purged & embargoed walk-forward cross-validation and PIT-only ML training.

Enforces Lopez de Prado purging (`exit_date < split_cutoff_d`) and a 10-session
embargo after `split_cutoff_d` before test start (`PLAN.md` Surprise 2), so no
overlapping triple-barrier label ever leaks across train/test boundaries.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
from ta_quant.features_store import FEATURE_COLUMNS
from ta_quant.learning import compute_uniqueness_weights

from .ensemble import MetaEnsembleModel

__all__ = [
    "compute_triple_barrier_labels",
    "purged_embargoed_splits",
    "train_or_load_pit_ensemble",
]


def _spearman_corr(x: np.ndarray, y: np.ndarray) -> float:
    """Pure-NumPy Spearman rank correlation (returns 0.0 for constant inputs)."""
    n = x.shape[0]
    if n < 3:
        return 0.0
    rx = np.argsort(np.argsort(x, kind="mergesort"), kind="mergesort").astype(np.float64)
    ry = np.argsort(np.argsort(y, kind="mergesort"), kind="mergesort").astype(np.float64)
    rx -= np.mean(rx)
    ry -= np.mean(ry)
    denom = float(np.sqrt(np.sum(rx * rx) * np.sum(ry * ry)))
    if denom <= 1e-12:
        return 0.0
    return float(np.sum(rx * ry) / denom)


def _mean_cross_sectional_ic(
    scores: np.ndarray,
    targets: np.ndarray,
    dates: Sequence[date],
) -> float:
    if scores.size < 3:
        return 0.0
    d_arr = np.asarray(list(dates), dtype=object)
    ics: list[float] = []
    for d_val in np.unique(d_arr):
        mask = d_arr == d_val
        if int(np.sum(mask)) >= 4:
            ics.append(_spearman_corr(scores[mask], targets[mask]))
    if ics:
        return round(float(np.mean(ics)), 6)
    return round(_spearman_corr(scores, targets), 6)


def purged_embargoed_splits(
    entry_dates: Sequence[date],
    exit_dates: Sequence[date],
    *,
    train_min_sessions: int = 120,
    test_sessions: int = 40,
    embargo_sessions: int = 10,
) -> list[tuple[np.ndarray, np.ndarray, date]]:
    """Build expanding walk-forward folds with strict purging and session embargo.

    Every training index satisfies `entry_date <= cutoff_d` AND `exit_date < cutoff_d`
    (zero resolved-in-future overlap). Test indices start strictly after
    `embargo_sessions` distinct trading sessions following `cutoff_d`.

    Returns `[(train_idx, test_idx, cutoff_d), ...]`.
    """
    if len(entry_dates) != len(exit_dates):
        raise ValueError("entry_dates and exit_dates must have equal length")
    if not entry_dates:
        return []
    if train_min_sessions < 1 or test_sessions < 1 or embargo_sessions < 0:
        raise ValueError("session counts must be positive (embargo >= 0)")

    entry_arr = np.asarray(list(entry_dates), dtype=object)
    exit_arr = np.asarray(list(exit_dates), dtype=object)
    sessions = sorted(set(entry_arr.tolist()))
    n_sessions = len(sessions)

    splits: list[tuple[np.ndarray, np.ndarray, date]] = []
    cutoff_idx = train_min_sessions - 1
    while cutoff_idx + embargo_sessions + 1 < n_sessions:
        cutoff_d = sessions[cutoff_idx]
        test_start_idx = cutoff_idx + embargo_sessions + 1
        test_end_idx = min(test_start_idx + test_sessions, n_sessions)
        test_start_d = sessions[test_start_idx]
        test_end_d = sessions[test_end_idx - 1]

        train_mask = (entry_arr <= cutoff_d) & (exit_arr < cutoff_d)
        test_mask = (entry_arr >= test_start_d) & (entry_arr <= test_end_d)
        train_idx = np.where(train_mask)[0].astype(np.int64)
        test_idx = np.where(test_mask)[0].astype(np.int64)
        if train_idx.size > 0 and test_idx.size > 0:
            splits.append((train_idx, test_idx, cutoff_d))
        cutoff_idx += test_sessions

    return splits


def compute_triple_barrier_labels(
    bars: pl.DataFrame,
    *,
    horizon_sessions: int = 20,
    stop_atr: float = 1.5,
    target_atr: float = 2.0,
) -> pl.DataFrame:
    """Compute pessimistic same-bar triple-barrier labels and interval uniqueness weights.

    Same-bar ties (high >= target AND low <= stop) resolve pessimistically as `DOWN`
    (`y_hit_up = 0`). Returns input columns augmented with `entry_date`, `exit_date`,
    `outcome`, `y_hit_up`, `fwd_ret`, and `uniqueness_w` (via `compute_uniqueness_weights`).
    """
    if bars.is_empty():
        return bars.with_columns(
            pl.col("d").alias("entry_date"),
            pl.col("d").alias("exit_date"),
            pl.lit("VERTICAL").alias("outcome"),
            pl.lit(0, dtype=pl.Int8).alias("y_hit_up"),
            pl.lit(0.0, dtype=pl.Float32).alias("fwd_ret"),
            pl.lit(1.0, dtype=pl.Float32).alias("uniqueness_w"),
        )
    if horizon_sessions < 1:
        raise ValueError("horizon_sessions must be >= 1")

    s = pl.col("symbol")
    df = bars.sort(["symbol", "d"])

    if "atr14" not in df.columns:
        prev_c = pl.col("close").shift(1).over(s)
        tr = pl.max_horizontal(
            pl.col("high") - pl.col("low"),
            (pl.col("high") - prev_c).abs(),
            (pl.col("low") - prev_c).abs(),
        )
        df = df.with_columns(
            tr.ewm_mean(alpha=1.0 / 14.0, adjust=False, min_samples=14).over(s).alias("atr14")
        )

    df = df.with_columns(
        pl.int_range(0, pl.len()).alias("_orig_row"),
        pl.int_range(0, pl.len()).over(s).alias("_sym_i"),
        pl.len().over(s).alias("_sym_n"),
        (pl.col("close") + target_atr * pl.col("atr14")).alias("_up"),
        (pl.col("close") - stop_atr * pl.col("atr14")).alias("_dn"),
        (pl.col("close").shift(-horizon_sessions).over(s) / pl.col("close") - 1.0).alias(
            "_vert_ret"
        ),
    )

    hit_up: pl.Expr = pl.lit(None, dtype=pl.Int32)
    hit_dn: pl.Expr = pl.lit(None, dtype=pl.Int32)
    for step in range(horizon_sessions, 0, -1):
        fh = pl.col("high").shift(-step).over(s)
        fl = pl.col("low").shift(-step).over(s)
        hit_up = pl.when(fh >= pl.col("_up")).then(step).otherwise(hit_up)
        hit_dn = pl.when(fl <= pl.col("_dn")).then(step).otherwise(hit_dn)

    df = df.with_columns(hit_up.alias("_hu"), hit_dn.alias("_hd"))

    all_dates = df["d"].to_list()
    resolvable = df.filter(
        (pl.col("_sym_i") + horizon_sessions < pl.col("_sym_n"))
        & pl.col("atr14").is_not_null()
        & (pl.col("atr14") > 0.0)
        & pl.col("close").is_not_null()
        & (pl.col("close") > 0.0)
    )
    if resolvable.is_empty():
        return resolvable.drop(
            [c for c in resolvable.columns if c.startswith("_")]
        ).with_columns(
            pl.col("d").alias("entry_date"),
            pl.col("d").alias("exit_date"),
            pl.lit("VERTICAL").alias("outcome"),
            pl.lit(0, dtype=pl.Int8).alias("y_hit_up"),
            pl.lit(0.0, dtype=pl.Float32).alias("fwd_ret"),
            pl.lit(1.0, dtype=pl.Float32).alias("uniqueness_w"),
        )

    # Pessimistic tie-breaking: DOWN whenever _hd <= _hu (or _hu is null)
    is_down = pl.col("_hd").is_not_null() & (
        pl.col("_hu").is_null() | (pl.col("_hd") <= pl.col("_hu"))
    )
    is_up = (~is_down) & pl.col("_hu").is_not_null()

    resolvable = resolvable.with_columns(
        pl.when(is_down)
        .then(pl.lit("DOWN"))
        .when(is_up)
        .then(pl.lit("UP"))
        .otherwise(pl.lit("VERTICAL"))
        .alias("outcome"),
        pl.when(is_up).then(1).otherwise(0).cast(pl.Int8).alias("y_hit_up"),
        pl.when(is_down)
        .then(-stop_atr * pl.col("atr14") / pl.col("close"))
        .when(is_up)
        .then(target_atr * pl.col("atr14") / pl.col("close"))
        .otherwise(pl.col("_vert_ret"))
        .cast(pl.Float32)
        .alias("fwd_ret"),
        pl.when(is_down)
        .then(pl.col("_hd"))
        .when(is_up)
        .then(pl.col("_hu"))
        .otherwise(pl.lit(horizon_sessions, dtype=pl.Int32))
        .alias("_exit_step"),
    )

    orig_rows = resolvable["_orig_row"].to_list()
    exit_steps = resolvable["_exit_step"].to_list()
    exit_dates = [all_dates[i + st] for i, st in zip(orig_rows, exit_steps, strict=True)]

    out = resolvable.with_columns(
        pl.col("d").alias("entry_date"),
        pl.Series("exit_date", exit_dates, dtype=pl.Date),
    ).drop([c for c in resolvable.columns if c.startswith("_")])

    return compute_uniqueness_weights(out)


def train_or_load_pit_ensemble(
    panel: pl.DataFrame,
    *,
    as_of_d: date,
    model_dir: Path | None = None,
    horizon_sessions: int = 20,
) -> tuple[MetaEnsembleModel, dict[str, Any]]:
    """Train PIT-only (`exit_date < as_of_d`) or load cached ensemble for `as_of_d`.

    Returns `(model, metrics)` where `metrics` includes `oos_ic`, `oos_brier`, and
    `model_sha`.
    """
    cache_path = Path(model_dir) / f"ensemble_{as_of_d.isoformat()}.json" if model_dir is not None else None
    if cache_path is not None and cache_path.exists():
        model = MetaEnsembleModel.load(cache_path)
        return model, {
            "oos_ic": model.metadata.get("oos_ic"),
            "oos_brier": model.metadata.get("oos_brier"),
            "model_sha": model.model_sha,
            "n_train": int(model.metadata.get("n_train", 0)),
            "n_folds": int(model.metadata.get("n_folds", 0)),
            "cached": True,
        }

    # Strict PIT cut before barrier resolution: zero bars on or after as_of_d are touched.
    pit_bars = panel.filter(pl.col("d") < as_of_d)
    labeled = compute_triple_barrier_labels(pit_bars, horizon_sessions=horizon_sessions)
    labeled = labeled.filter(pl.col("exit_date") < as_of_d)
    if labeled.is_empty():
        raise ValueError(f"No PIT-resolved training rows before {as_of_d.isoformat()}")
    if labeled.height > 20_000:
        uniq_d = sorted(labeled["entry_date"].unique().to_list())
        keep_d = uniq_d[::5]
        if uniq_d and uniq_d[-1] not in keep_d:
            keep_d.append(uniq_d[-1])
        labeled = labeled.filter(pl.col("entry_date").is_in(keep_d))

    feature_cols = [c for c in FEATURE_COLUMNS if c in labeled.columns]
    if not feature_cols:
        excluded = {"symbol", "d", "industry", "entry_date", "exit_date", "outcome", "y_hit_up", "fwd_ret", "uniqueness_w", "knowledge_time"}
        feature_cols = [
            c for c, dt in labeled.schema.items()
            if c not in excluded and dt.is_numeric()
        ]
    if not feature_cols:
        raise ValueError("No numeric feature columns available for training")

    X = labeled.select(feature_cols).to_numpy().astype(np.float64)
    y_ret = labeled["fwd_ret"].cast(pl.Float64).to_numpy()
    y_bin = labeled["y_hit_up"].cast(pl.Float64).to_numpy()
    w = labeled["uniqueness_w"].cast(pl.Float64).to_numpy()
    entry_dates = labeled["entry_date"].to_list()
    exit_dates = labeled["exit_date"].to_list()

    splits = purged_embargoed_splits(entry_dates, exit_dates)
    if not splits:
        n_sessions = len(set(entry_dates))
        tr_min = max(10, n_sessions // 2)
        emb = min(10, max(1, n_sessions // 15))
        te_len = max(5, (n_sessions - tr_min - emb) // 2)
        splits = purged_embargoed_splits(
            entry_dates,
            exit_dates,
            train_min_sessions=tr_min,
            test_sessions=te_len,
            embargo_sessions=emb,
        )

    oos_raw_list: list[np.ndarray] = []
    oos_prob_list: list[np.ndarray] = []
    oos_y_ret_list: list[np.ndarray] = []
    oos_y_bin_list: list[np.ndarray] = []
    oos_w_list: list[np.ndarray] = []
    oos_dates_list: list[date] = []

    for train_idx, test_idx, _cutoff_d in splits[-3:]:
        fold_model = MetaEnsembleModel()
        fold_model.fit(
            X[train_idx],
            y_ret[train_idx],
            y_bin[train_idx],
            sample_weight=w[train_idx],
            feature_names=feature_cols,
        )
        oos_raw_list.append(fold_model.predict_raw(X[test_idx]))
        oos_prob_list.append(fold_model.predict_uncalibrated_proba(X[test_idx]))
        oos_y_ret_list.append(y_ret[test_idx])
        oos_y_bin_list.append(y_bin[test_idx])
        oos_w_list.append(w[test_idx])
        oos_dates_list.extend(entry_dates[i] for i in test_idx)

    oos_ic: float | None = None
    oos_brier: float | None = None
    oos_probs_all: np.ndarray | None = None
    oos_y_bin_all: np.ndarray | None = None
    oos_w_all: np.ndarray | None = None

    if oos_raw_list:
        oos_raw_all = np.concatenate(oos_raw_list)
        oos_probs_all = np.concatenate(oos_prob_list)
        oos_y_ret_all = np.concatenate(oos_y_ret_list)
        oos_y_bin_all = np.concatenate(oos_y_bin_list)
        oos_w_all = np.concatenate(oos_w_list)

        oos_ic = _mean_cross_sectional_ic(oos_raw_all, oos_y_ret_all, oos_dates_list)
        w_sum = float(np.sum(oos_w_all))
        if w_sum > 0.0:
            oos_brier = round(
                float(np.sum(oos_w_all * (oos_probs_all - oos_y_bin_all) ** 2) / w_sum),
                6,
            )

    final_model = MetaEnsembleModel()
    final_model.fit(X, y_ret, y_bin, sample_weight=w, feature_names=feature_cols)
    if oos_probs_all is not None and oos_y_bin_all is not None and oos_w_all is not None:
        final_model.fit_calibrator(oos_probs_all, oos_y_bin_all, sample_weight=oos_w_all)

    final_model.metadata = {
        "as_of_d": as_of_d.isoformat(),
        "horizon_sessions": int(horizon_sessions),
        "oos_ic": oos_ic,
        "oos_brier": oos_brier,
        "n_train": int(labeled.height),
        "n_folds": int(len(splits)),
    }

    if cache_path is not None:
        model_sha = final_model.save(cache_path)
    else:
        model_sha = final_model.compute_sha256()

    return final_model, {
        "oos_ic": oos_ic,
        "oos_brier": oos_brier,
        "model_sha": model_sha,
        "n_train": int(labeled.height),
        "n_folds": int(len(splits)),
        "cached": False,
    }
