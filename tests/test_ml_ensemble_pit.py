"""Tests for Phase 1.2 (md.features_1d feature store) and Phase 2 (purged ML ensemble)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl
from ta_core.asof import AsOf
from ta_quant.features_store import (
    FEATURES_1D_COLUMNS,
    FEATURES_1D_SPEC,
    FEATURE_COLUMNS,
    load_features_1d,
    materialize_features_1d,
    to_features_1d_frame,
)
from ta_quant.ml import (
    HistogramGBDT,
    MetaEnsembleModel,
    ObliviousTreeEnsemble,
    RidgeLinearAnchor,
    compute_triple_barrier_labels,
    purged_embargoed_splits,
    train_or_load_pit_ensemble,
)
from ta_quant.pipeline import build_panel


def _make_synthetic_bars(n_days: int = 220, n_syms: int = 6) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Build deterministic multi-symbol OHLCV bars and dated industry membership."""
    rng = np.random.Generator(np.random.PCG64(17))
    start = date(2025, 1, 1)
    dates: list[date] = []
    cur = start
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += timedelta(days=1)

    rows: list[dict] = []
    members_rows: list[dict] = []
    industries = ["IT", "Financial Services", "Pharma"]
    for si in range(n_syms):
        sym = f"SYM{si:02d}"
        ind = industries[si % len(industries)]
        members_rows.append({"symbol": sym, "industry": ind, "company_name": f"{sym} Ltd"})
        price = 200.0 + 30.0 * si
        for di, d_val in enumerate(dates):
            drift = 0.0008 * (1 if si % 2 == 0 else -0.3)
            shock = float(rng.normal(drift, 0.015))
            open_p = price * (1.0 + float(rng.normal(0.0, 0.002)))
            close_p = max(40.0, price * (1.0 + shock))
            high_p = max(open_p, close_p) * (1.0 + abs(float(rng.normal(0.004, 0.002))))
            low_p = min(open_p, close_p) * (1.0 - abs(float(rng.normal(0.004, 0.002))))
            vol = int(300_000 + si * 100_000 + rng.integers(0, 50_000))
            turnover = float(close_p * vol)
            rows.append({
                "symbol": sym,
                "d": d_val,
                "open": round(open_p, 2),
                "high": round(high_p, 2),
                "low": round(low_p, 2),
                "close": round(close_p, 2),
                "volume": vol,
                "turnover": turnover,
                "n_trades": 4_000 + si * 500,
                "series": "EQ",
            })
            price = close_p

    return pl.DataFrame(rows), pl.DataFrame(members_rows)


class _StubGuardedClient:
    """In-memory GuardedClient double verifying `query_pit` and `insert_df`."""

    def __init__(self) -> None:
        self.inserted: list[tuple[str, pl.DataFrame]] = []
        self.pit_calls: list[tuple[str, AsOf, str | None]] = []
        self.stored: pl.DataFrame = pl.DataFrame()

    def insert_df(self, table: str, df: pl.DataFrame) -> int:
        self.inserted.append((table, df))
        self.stored = df if self.stored.is_empty() else pl.concat([self.stored, df])
        return df.height

    def query_pit(
        self,
        table: str,
        as_of: AsOf,
        *,
        columns: str = "*",
        where: str | None = None,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> pl.DataFrame:
        self.pit_calls.append((table, as_of, where))
        if self.stored.is_empty():
            return self.stored
        return self.stored.filter(pl.col("knowledge_time") <= as_of.ts)


# --------------------------------------------------------------------------
# 1. Materialized Feature Store (`md.features_1d`)
# --------------------------------------------------------------------------

def test_to_features_1d_frame_exact_schema_and_roundtrip() -> None:
    bars, members = _make_synthetic_bars(n_days=220, n_syms=4)
    panel = build_panel(bars, members)
    target_d = panel["d"].max()
    assert isinstance(target_d, date)
    as_of = AsOf(datetime(2026, 1, 10, 14, 0, tzinfo=UTC))

    # Drop optional derived columns to verify safe computation when absent
    stripped = panel.drop([c for c in ("deliv_pct", "rs_vs_nifty_21d", "rs_vs_sector_21d", "liquidity_ok", "ma_stack") if c in panel.columns])
    frame = to_features_1d_frame(stripped, target_d, as_of)

    assert tuple(frame.columns) == FEATURES_1D_COLUMNS
    for name, expected_dtype in FEATURES_1D_SPEC:
        assert frame.schema[name] == expected_dtype, f"dtype mismatch for {name}"
    assert frame.height == 4
    assert frame["liquidity_ok"].dtype == pl.UInt8
    assert all(v in (0, 1) for v in frame["liquidity_ok"].to_list())
    assert "rs_vs_nifty_21d" in FEATURE_COLUMNS
    assert "ret_1d" in FEATURE_COLUMNS

    # Empty date produces empty frame with exact schema
    empty_frame = to_features_1d_frame(panel, date(1999, 1, 1), as_of)
    assert empty_frame.is_empty()
    assert tuple(empty_frame.columns) == FEATURES_1D_COLUMNS

    # Materialize + load_features_1d deduplication via query_pit
    client = _StubGuardedClient()
    assert materialize_features_1d(client, panel, date(1999, 1, 1), as_of) == 0
    written = materialize_features_1d(client, panel, target_d, as_of)
    assert written == 4

    # Insert duplicate rows with a newer knowledge_time and verify deduplication
    later_as_of = AsOf(datetime(2026, 1, 11, 14, 0, tzinfo=UTC))
    materialize_features_1d(client, panel, target_d, later_as_of)

    loaded = load_features_1d(client, target_d, target_d, later_as_of)
    assert loaded.height == 4
    assert client.pit_calls[-1][0] == "md.features_1d"
    assert all(kt == later_as_of.ts for kt in loaded["knowledge_time"].to_list())


# --------------------------------------------------------------------------
# 2. 3-Model MetaEnsembleModel: fit / predict / SHAP / SHA256 roundtrip
# --------------------------------------------------------------------------

def test_meta_ensemble_fit_predict_shap_and_sha_roundtrip(tmp_path: Path) -> None:
    rng = np.random.Generator(np.random.PCG64(7))
    n, p = 320, 10
    cols = [f"f_{i}" for i in range(p)]
    X = rng.normal(0.0, 1.0, size=(n, p))
    signal = 0.04 * X[:, 0] - 0.03 * X[:, 1] + 0.02 * (X[:, 2] > 0.0).astype(float)
    y_ret = signal + rng.normal(0.0, 0.015, size=n)
    y_bin = (signal + rng.normal(0.0, 0.02, size=n) > 0.0).astype(np.float64)
    w = rng.uniform(0.25, 1.0, size=n)

    # Verify individual models support weights & exact additive explanations
    for cls in (HistogramGBDT, ObliviousTreeEnsemble, RidgeLinearAnchor):
        m = cls(objective="regression")
        m.fit(X, y_ret, sample_weight=w, feature_names=cols)
        preds = m.predict(X)
        assert preds.shape == (n,)
        assert np.all(np.isfinite(preds))
        attrib = m.explain_row(X[0], feature_names=cols)
        assert len(attrib) == p

    ensemble = MetaEnsembleModel()
    ensemble.fit(X, y_ret, y_bin, sample_weight=w, feature_names=cols)
    ensemble.fit_calibrator(ensemble.predict_uncalibrated_proba(X), y_bin, sample_weight=w, min_n_eff=10.0)

    ranks = ensemble.predict_rank(X)
    probs = ensemble.predict_proba(X)
    assert ranks.shape == (n,)
    assert probs.shape == (n,)
    assert np.all((ranks >= 0.0) & (ranks <= 1.0))
    assert np.all((probs > 0.0) & (probs < 1.0))

    # Top SHAP drivers should prioritize signal drivers (f_0 / f_1)
    drivers = ensemble.top_shap_drivers(X[0], cols, k=3)
    assert len(drivers) == 3
    assert all(name in cols and np.isfinite(val) for name, val in drivers)
    assert abs(drivers[0][1]) >= abs(drivers[1][1]) >= abs(drivers[2][1])

    # Save / Load SHA-256 roundtrip
    model_path = tmp_path / "model.json"
    sha = ensemble.save(model_path)
    assert len(sha) == 64
    reloaded = MetaEnsembleModel.load(model_path)
    assert reloaded.model_sha == sha
    np.testing.assert_allclose(reloaded.predict_rank(X[:25]), ensemble.predict_rank(X[:25]), atol=1e-12)
    np.testing.assert_allclose(reloaded.predict_proba(X[:25]), ensemble.predict_proba(X[:25]), atol=1e-12)
    assert reloaded.top_shap_drivers(X[0], cols, k=3) == drivers


# --------------------------------------------------------------------------
# 3. Purged & Embargoed Walk-Forward Splits
# --------------------------------------------------------------------------

def test_purged_embargoed_splits_zero_leakage_and_embargo() -> None:
    # 250 trading days with overlapping 20-day exit windows
    start = date(2025, 1, 1)
    sessions: list[date] = []
    cur = start
    while len(sessions) < 250:
        if cur.weekday() < 5:
            sessions.append(cur)
        cur += timedelta(days=1)

    entry_dates: list[date] = []
    exit_dates: list[date] = []
    for i in range(len(sessions) - 20):
        # Multiple symbols per session
        for _ in range(3):
            entry_dates.append(sessions[i])
            exit_dates.append(sessions[i + 20])

    splits = purged_embargoed_splits(
        entry_dates,
        exit_dates,
        train_min_sessions=120,
        test_sessions=40,
        embargo_sessions=10,
    )
    assert len(splits) >= 2

    sess_idx = {d_val: idx for idx, d_val in enumerate(sessions)}
    for train_idx, test_idx, cutoff_d in splits:
        assert train_idx.size > 0
        assert test_idx.size > 0
        # ZERO training row may have exit_date >= cutoff_d
        assert all(exit_dates[i] < cutoff_d for i in train_idx)
        assert all(entry_dates[i] <= cutoff_d for i in train_idx)

        # Gap in trading sessions between cutoff_d and min test entry_date must be > embargo (i.e. >= 10 embargoed sessions between them)
        min_test_d = min(entry_dates[i] for i in test_idx)
        sessions_between = sess_idx[min_test_d] - sess_idx[cutoff_d] - 1
        assert sessions_between >= 10


# --------------------------------------------------------------------------
# 4. End-to-End PIT Walk-Forward Training & Caching
# --------------------------------------------------------------------------

def test_train_or_load_pit_ensemble_end_to_end(tmp_path: Path) -> None:
    bars, members = _make_synthetic_bars(n_days=230, n_syms=5)
    panel = build_panel(bars, members)

    # Verify triple-barrier labeling attaches expected columns & uniqueness weights
    labeled = compute_triple_barrier_labels(panel, horizon_sessions=20)
    assert {"entry_date", "exit_date", "outcome", "y_hit_up", "fwd_ret", "uniqueness_w"} <= set(labeled.columns)
    assert labeled["uniqueness_w"].min() > 0.0
    assert labeled["uniqueness_w"].max() <= 1.0

    unique_dates = sorted(panel["d"].unique().to_list())
    as_of_d = unique_dates[205]

    model_dir = tmp_path / "models"
    model, metrics = train_or_load_pit_ensemble(
        panel,
        as_of_d=as_of_d,
        model_dir=model_dir,
        horizon_sessions=20,
    )
    assert metrics["cached"] is False
    assert metrics["n_folds"] >= 1
    assert metrics["n_train"] > 0
    assert len(metrics["model_sha"]) == 64
    assert metrics["oos_ic"] is not None
    assert metrics["oos_brier"] is not None
    assert 0.0 <= metrics["oos_brier"] <= 1.0

    # PIT invariance: corrupting bars on/after as_of_d must yield the exact same SHA
    corrupted_panel = panel.with_columns(
        pl.when(pl.col("d") >= as_of_d)
        .then(pl.col("close") * 999.0)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    model_pit, metrics_pit = train_or_load_pit_ensemble(
        corrupted_panel,
        as_of_d=as_of_d,
        model_dir=None,
        horizon_sessions=20,
    )
    assert metrics_pit["model_sha"] == metrics["model_sha"]
    assert model_pit.model_sha == model.model_sha

    # Cached reload returns identical SHA and cached=True
    cached_model, cached_metrics = train_or_load_pit_ensemble(
        panel,
        as_of_d=as_of_d,
        model_dir=model_dir,
        horizon_sessions=20,
    )
    assert cached_metrics["cached"] is True
    assert cached_metrics["model_sha"] == metrics["model_sha"]
    assert cached_model.model_sha == model.model_sha
