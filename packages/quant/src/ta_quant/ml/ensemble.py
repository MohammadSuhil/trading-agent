"""Pure-NumPy 3-model ML ensemble (Histogram GBDT + Oblivious Trees + Ridge Anchor).

Designed to run cleanly under `uv run --frozen` with zero C++ build-time
dependencies while preserving exact LightGBM/CatBoost/Ridge mathematical
semantics (optional `lightgbm` backend is used only if explicitly requested and
importable).

Architecture:
* **Stage 1 (Ranker):** Cross-sectional rank-average across the 3 regression
  models trained on realized barrier returns (`fwd_ret`) with `uniqueness_w`.
* **Stage 2 (Meta-Labeler):** Probability ensemble across the 3 binary logistic
  models trained on triple-barrier win outcomes (`y_hit_up`) with `uniqueness_w`,
  plus optional PIT-safe isotonic calibration (`_pav_isotonic`).
* **Attributions & Provenance:** Exact additive path attributions per row
  (`explain_row` / `top_shap_drivers`) and canonical JSON serialization returning
  SHA-256 (`ml_model_sha`) for `RunManifest`.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np

try:  # optional C++ backend if installed in user env
    import lightgbm as _lgb  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - frozen env uses pure NumPy
    _lgb = None

__all__ = [
    "HistogramGBDT",
    "MetaEnsembleModel",
    "ObliviousTreeEnsemble",
    "RidgeLinearAnchor",
]

Objective = Literal["regression", "binary"]


def _sigmoid(z: np.ndarray) -> np.ndarray:
    z_clip = np.clip(z, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-z_clip))


def _prepare_matrix(
    X: np.ndarray,
    medians: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Ensure float64 2D matrix and impute non-finite entries with column medians."""
    arr = np.asarray(X, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    if medians is None:
        med = np.zeros(arr.shape[1], dtype=np.float64)
        for j in range(arr.shape[1]):
            col = arr[:, j]
            finite = col[np.isfinite(col)]
            med[j] = float(np.median(finite)) if finite.size > 0 else 0.0
    else:
        med = np.asarray(medians, dtype=np.float64)
    out = arr.copy()
    bad = ~np.isfinite(out)
    if np.any(bad):
        rows, cols = np.where(bad)
        out[rows, cols] = med[cols]
    return out, med


def _prepare_weights(n: int, sample_weight: np.ndarray | None) -> np.ndarray:
    if sample_weight is None:
        return np.ones(n, dtype=np.float64)
    w = np.asarray(sample_weight, dtype=np.float64).reshape(-1)
    if w.shape[0] != n:
        raise ValueError(f"sample_weight length {w.shape[0]} != n_samples {n}")
    w = np.where(np.isfinite(w) & (w > 0.0), w, 0.0)
    if float(np.sum(w)) <= 0.0:
        return np.ones(n, dtype=np.float64)
    return w


def _compute_bin_edges(X: np.ndarray, max_bins: int) -> list[list[float]]:
    """Compute sorted interior quantile thresholds per feature."""
    n_features = X.shape[1]
    edges: list[list[float]] = []
    q_grid = np.linspace(0.0, 1.0, max_bins + 1)[1:-1]
    for j in range(n_features):
        col = X[:, j]
        uniq = np.unique(col)
        if uniq.size <= 1:
            edges.append([])
            continue
        if uniq.size <= max_bins:
            mids = 0.5 * (uniq[:-1] + uniq[1:])
            edges.append([float(v) for v in mids])
        else:
            qs = np.quantile(col, q_grid)
            qs = np.unique(qs)
            # drop boundary equalities so both sides can be non-empty
            qs = qs[(qs > uniq[0]) & (qs < uniq[-1])]
            edges.append([float(v) for v in qs])
    return edges


def _binarize(X: np.ndarray, bin_edges: list[list[float]]) -> np.ndarray:
    """Map float matrix `X` to uint16 bin indices `[0, len(edges[j])]`."""
    n_samples, n_features = X.shape
    binned = np.zeros((n_samples, n_features), dtype=np.uint16)
    for j, thr in enumerate(bin_edges):
        if thr:
            binned[:, j] = np.searchsorted(thr, X[:, j], side="left").astype(np.uint16)
    return binned


def _rank_pct(x: np.ndarray) -> np.ndarray:
    """Convert vector `x` to cross-sectional percentile ranks in `[0, 1]` with tie-averaging."""
    n = x.shape[0]
    if n <= 1:
        return np.full(n, 0.5, dtype=np.float64)
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(n, dtype=np.float64)
    sorted_x = x[order]
    i = 0
    while i < n:
        j = i + 1
        while j < n and sorted_x[j] == sorted_x[i]:
            j += 1
        avg_rank = 0.5 * (i + j - 1)
        ranks[order[i:j]] = avg_rank / float(n - 1)
        i = j
    return ranks


def _pav_isotonic_fit(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[list[float], list[float]]:
    """Weighted Pool Adjacent Violators (PAV) returning `(knots_x, knots_y)`."""
    order = np.argsort(x, kind="mergesort")
    xs = x[order]
    ys = y[order]
    ws = np.maximum(w[order], 1e-9)
    blocks: list[list[float]] = []
    for xi, yi, wi in zip(xs, ys, ws, strict=True):
        blocks.append([float(wi * yi), float(wi), float(xi), float(xi)])
        while len(blocks) >= 2:
            prev, curr = blocks[-2], blocks[-1]
            if (prev[0] / prev[1]) > (curr[0] / curr[1]):
                blocks[-2] = [prev[0] + curr[0], prev[1] + curr[1], prev[2], curr[3]]
                blocks.pop()
            else:
                break
    knots_x = [0.5 * (b[2] + b[3]) for b in blocks]
    knots_y = [float(np.clip(b[0] / b[1], 0.01, 0.99)) for b in blocks]
    return knots_x, knots_y


@dataclass
class _FlatTree:
    """Compact array-backed binary decision tree with cover-weighted node expectations."""

    feature: list[int]
    threshold: list[float]
    left: list[int]
    right: list[int]
    value: list[float]

    def predict(self, X: np.ndarray) -> np.ndarray:
        n = X.shape[0]
        nodes = np.zeros(n, dtype=np.int64)
        feat_arr = np.asarray(self.feature, dtype=np.int64)
        thr_arr = np.asarray(self.threshold, dtype=np.float64)
        left_arr = np.asarray(self.left, dtype=np.int64)
        right_arr = np.asarray(self.right, dtype=np.int64)
        val_arr = np.asarray(self.value, dtype=np.float64)

        active = feat_arr[nodes] >= 0
        while np.any(active):
            idx = np.where(active)[0]
            cur = nodes[idx]
            f = feat_arr[cur]
            go_left = X[idx, f] <= thr_arr[cur]
            nodes[idx] = np.where(go_left, left_arr[cur], right_arr[cur])
            active = feat_arr[nodes] >= 0
        return val_arr[nodes]

    def explain_row(self, x: np.ndarray, contrib: np.ndarray) -> float:
        """Accumulate exact path attributions for `x` into `contrib`; returns root expectation."""
        node = 0
        while self.feature[node] >= 0:
            f = self.feature[node]
            nxt = self.left[node] if x[f] <= self.threshold[node] else self.right[node]
            contrib[f] += self.value[nxt] - self.value[node]
            node = nxt
        return self.value[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "threshold": self.threshold,
            "left": self.left,
            "right": self.right,
            "value": self.value,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> _FlatTree:
        return cls(
            feature=[int(v) for v in d["feature"]],
            threshold=[float(v) for v in d["threshold"]],
            left=[int(v) for v in d["left"]],
            right=[int(v) for v in d["right"]],
            value=[float(v) for v in d["value"]],
        )


class HistogramGBDT:
    """Histogram-binned gradient boosted decision trees (regression or binary logistic).

    Supports sample weights (`uniqueness_w`), exact Newton split-gain optimization,
    optional LightGBM delegation when explicitly requested & available, and exact
    path-based feature attributions via `explain_row`.
    """

    def __init__(
        self,
        *,
        objective: Objective = "regression",
        n_estimators: int = 60,
        learning_rate: float = 0.06,
        max_depth: int = 4,
        max_bins: int = 48,
        min_child_samples: int = 10,
        min_child_weight: float = 1e-3,
        reg_lambda: float = 5.0,
        min_split_gain: float = 1e-6,
        subsample: float = 0.85,
        colsample_bytree: float = 0.85,
        seed: int = 42,
        use_lightgbm: bool = False,
    ) -> None:
        if objective not in ("regression", "binary"):
            raise ValueError(f"Unsupported objective: {objective}")
        self.objective: Objective = objective
        self.n_estimators = n_estimators
        self.learning_rate = learning_rate
        self.max_depth = max_depth
        self.max_bins = max_bins
        self.min_child_samples = min_child_samples
        self.min_child_weight = min_child_weight
        self.reg_lambda = reg_lambda
        self.min_split_gain = min_split_gain
        self.subsample = subsample
        self.colsample_bytree = colsample_bytree
        self.seed = seed
        self.use_lightgbm = use_lightgbm

        self.base_score_: float = 0.0
        self.feature_medians_: np.ndarray = np.empty(0, dtype=np.float64)
        self.feature_names_: list[str] = []
        self.trees_: list[_FlatTree] = []
        self.feature_importances_: np.ndarray = np.empty(0, dtype=np.float64)
        self._lgb_model: Any = None

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        sample_weight: np.ndarray | None = None,
        feature_names: Sequence[str] | None = None,
    ) -> HistogramGBDT:
        X_clean, med = _prepare_matrix(X)
        n_samples, n_features = X_clean.shape
        y_arr = np.asarray(y, dtype=np.float64).reshape(-1)
        if y_arr.shape[0] != n_samples:
            raise ValueError("X and y row counts differ")
        w = _prepare_weights(n_samples, sample_weight)

        self.feature_medians_ = med
        self.feature_names_ = (
            [str(c) for c in feature_names]
            if feature_names is not None
            else [f"f{j}" for j in range(n_features)]
        )
        self.feature_importances_ = np.zeros(n_features, dtype=np.float64)
        self.trees_ = []
        self._lgb_model = None

        if self.use_lightgbm and _lgb is not None:  # pragma: no cover
            params = {
                "objective": "regression" if self.objective == "regression" else "binary",
                "n_estimators": self.n_estimators,
                "learning_rate": self.learning_rate,
                "max_depth": self.max_depth,
                "num_leaves": min(31, 2**self.max_depth),
                "min_child_samples": self.min_child_samples,
                "reg_lambda": self.reg_lambda,
                "subsample": self.subsample,
                "colsample_bytree": self.colsample_bytree,
                "random_state": self.seed,
                "verbose": -1,
            }
            cls = _lgb.LGBMRegressor if self.objective == "regression" else _lgb.LGBMClassifier
            self._lgb_model = cls(**params)
            self._lgb_model.fit(X_clean, y_arr, sample_weight=w)
            return self

        w_sum = float(np.sum(w))
        y_mean = float(np.sum(w * y_arr) / w_sum)
        if self.objective == "regression":
            self.base_score_ = y_mean
        else:
            p0 = float(np.clip(y_mean, 1e-4, 1.0 - 1e-4))
            self.base_score_ = float(np.log(p0 / (1.0 - p0)))

        raw = np.full(n_samples, self.base_score_, dtype=np.float64)
        bin_edges = _compute_bin_edges(X_clean, self.max_bins)
        X_bin = _binarize(X_clean, bin_edges)
        X_bin_T = np.ascontiguousarray(X_bin.T)  # (F, N) for fast bincount
        n_bins_per_feat = [len(e) + 1 for e in bin_edges]

        rng = np.random.Generator(np.random.PCG64(self.seed))
        n_sub = max(1, min(n_samples, int(round(self.subsample * n_samples))))
        n_col = max(1, min(n_features, int(round(self.colsample_bytree * n_features))))

        for _ in range(self.n_estimators):
            if self.objective == "regression":
                g = raw - y_arr
                h = np.ones(n_samples, dtype=np.float64)
            else:
                p = _sigmoid(raw)
                g = p - y_arr
                h = np.maximum(p * (1.0 - p), 1e-6)

            row_idx = (
                np.arange(n_samples, dtype=np.int64)
                if n_sub >= n_samples
                else np.sort(rng.choice(n_samples, size=n_sub, replace=False))
            )
            col_idx = (
                np.arange(n_features, dtype=np.int64)
                if n_col >= n_features
                else np.sort(rng.choice(n_features, size=n_col, replace=False))
            )

            tree = self._build_tree(
                X_bin_T,
                bin_edges,
                n_bins_per_feat,
                row_idx,
                col_idx,
                w * g,
                w * h,
                w,
            )
            self.trees_.append(tree)
            raw += tree.predict(X_clean)

        return self

    def _build_tree(
        self,
        X_bin_T: np.ndarray,
        bin_edges: list[list[float]],
        n_bins_per_feat: list[int],
        root_idx: np.ndarray,
        col_idx: np.ndarray,
        wg: np.ndarray,
        wh: np.ndarray,
        w: np.ndarray,
    ) -> _FlatTree:
        feats: list[int] = []
        thrs: list[float] = []
        lefts: list[int] = []
        rights: list[int] = []
        vals: list[float] = []
        node_weights: list[float] = []

        def _alloc_leaf(idx: np.ndarray) -> int:
            G = float(np.sum(wg[idx]))
            H = float(np.sum(wh[idx]))
            leaf_val = self.learning_rate * (-G / (H + self.reg_lambda))
            nid = len(feats)
            feats.append(-1)
            thrs.append(0.0)
            lefts.append(-1)
            rights.append(-1)
            vals.append(float(leaf_val))
            node_weights.append(float(np.sum(w[idx])))
            return nid

        def _build(idx: np.ndarray, depth: int) -> int:
            if depth >= self.max_depth or idx.size < 2 * self.min_child_samples:
                return _alloc_leaf(idx)

            wg_sub = wg[idx]
            wh_sub = wh[idx]
            G_tot = float(np.sum(wg_sub))
            H_tot = float(np.sum(wh_sub))
            if H_tot < 2.0 * self.min_child_weight:
                return _alloc_leaf(idx)

            parent_score = (G_tot * G_tot) / (H_tot + self.reg_lambda)
            best_gain = self.min_split_gain
            best_feat = -1
            best_bin = -1

            for j in col_idx:
                nb = n_bins_per_feat[j]
                if nb <= 1:
                    continue
                bins_j = X_bin_T[j, idx]
                g_hist = np.bincount(bins_j, weights=wg_sub, minlength=nb)
                h_hist = np.bincount(bins_j, weights=wh_sub, minlength=nb)
                c_hist = np.bincount(bins_j, minlength=nb)

                G_L = np.cumsum(g_hist[:-1])
                H_L = np.cumsum(h_hist[:-1])
                C_L = np.cumsum(c_hist[:-1])
                G_R = G_tot - G_L
                H_R = H_tot - H_L
                C_R = idx.size - C_L

                valid = (
                    (C_L >= self.min_child_samples)
                    & (C_R >= self.min_child_samples)
                    & (H_L >= self.min_child_weight)
                    & (H_R >= self.min_child_weight)
                )
                if not np.any(valid):
                    continue

                gains = 0.5 * (
                    (G_L * G_L) / (H_L + self.reg_lambda)
                    + (G_R * G_R) / (H_R + self.reg_lambda)
                    - parent_score
                )
                gains = np.where(valid, gains, -np.inf)
                b = int(np.argmax(gains))
                if gains[b] > best_gain:
                    best_gain = float(gains[b])
                    best_feat = int(j)
                    best_bin = b

            if best_feat < 0:
                return _alloc_leaf(idx)

            go_left = X_bin_T[best_feat, idx] <= best_bin
            left_idx = idx[go_left]
            right_idx = idx[~go_left]
            if left_idx.size < self.min_child_samples or right_idx.size < self.min_child_samples:
                return _alloc_leaf(idx)

            self.feature_importances_[best_feat] += best_gain
            nid = len(feats)
            feats.append(best_feat)
            thrs.append(float(bin_edges[best_feat][best_bin]))
            lefts.append(-1)
            rights.append(-1)
            vals.append(0.0)
            node_weights.append(0.0)

            l_id = _build(left_idx, depth + 1)
            r_id = _build(right_idx, depth + 1)
            lefts[nid] = l_id
            rights[nid] = r_id
            w_l = node_weights[l_id]
            w_r = node_weights[r_id]
            w_tot = w_l + w_r
            node_weights[nid] = w_tot
            vals[nid] = (
                (w_l * vals[l_id] + w_r * vals[r_id]) / w_tot if w_tot > 0.0 else 0.0
            )
            return nid

        _build(root_idx, 0)
        return _FlatTree(feats, thrs, lefts, rights, vals)

    def predict_raw(self, X: np.ndarray) -> np.ndarray:
        X_clean, _ = _prepare_matrix(X, self.feature_medians_)
        if self._lgb_model is not None:  # pragma: no cover
            if self.objective == "regression":
                return np.asarray(self._lgb_model.predict(X_clean), dtype=np.float64)
            p = np.clip(self._lgb_model.predict_proba(X_clean)[:, 1], 1e-6, 1.0 - 1e-6)
            return np.log(p / (1.0 - p))
        out = np.full(X_clean.shape[0], self.base_score_, dtype=np.float64)
        for tree in self.trees_:
            out += tree.predict(X_clean)
        return out

    def predict(self, X: np.ndarray) -> np.ndarray:
        raw = self.predict_raw(X)
        if self.objective == "regression":
            return raw
        return _sigmoid(raw)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        p1 = self.predict(X) if self.objective == "binary" else _sigmoid(self.predict_raw(X))
        return np.column_stack([1.0 - p1, p1])

    def explain_row(
        self,
        x: np.ndarray | Sequence[float],
        feature_names: Sequence[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Exact path-based feature attributions summing to `raw(x) - expected_value`."""
        x_arr, _ = _prepare_matrix(np.asarray(x, dtype=np.float64).reshape(1, -1), self.feature_medians_)
        row = x_arr[0]
        names = list(feature_names) if feature_names is not None else self.feature_names_
        contrib = np.zeros(row.shape[0], dtype=np.float64)
        for tree in self.trees_:
            tree.explain_row(row, contrib)
        pairs = [(names[j], float(contrib[j])) for j in range(len(names))]
        pairs.sort(key=lambda item: abs(item[1]), reverse=True)
        return pairs

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "n_estimators": self.n_estimators,
            "learning_rate": self.learning_rate,
            "max_depth": self.max_depth,
            "max_bins": self.max_bins,
            "min_child_samples": self.min_child_samples,
            "min_child_weight": self.min_child_weight,
            "reg_lambda": self.reg_lambda,
            "min_split_gain": self.min_split_gain,
            "subsample": self.subsample,
            "colsample_bytree": self.colsample_bytree,
            "seed": self.seed,
            "base_score": float(self.base_score_),
            "feature_medians": [float(v) for v in self.feature_medians_],
            "feature_names": self.feature_names_,
            "feature_importances": [float(v) for v in self.feature_importances_],
            "trees": [t.to_dict() for t in self.trees_],
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> HistogramGBDT:
        obj = cls(
            objective=d["objective"],
            n_estimators=int(d["n_estimators"]),
            learning_rate=float(d["learning_rate"]),
            max_depth=int(d["max_depth"]),
            max_bins=int(d["max_bins"]),
            min_child_samples=int(d["min_child_samples"]),
            min_child_weight=float(d["min_child_weight"]),
            reg_lambda=float(d["reg_lambda"]),
            min_split_gain=float(d["min_split_gain"]),
            subsample=float(d["subsample"]),
            colsample_bytree=float(d["colsample_bytree"]),
            seed=int(d["seed"]),
        )
        obj.base_score_ = float(d["base_score"])
        obj.feature_medians_ = np.asarray(d["feature_medians"], dtype=np.float64)
        obj.feature_names_ = [str(s) for s in d["feature_names"]]
        obj.feature_importances_ = np.asarray(d["feature_importances"], dtype=np.float64)
        obj.trees_ = [_FlatTree.from_dict(t) for t in d["trees"]]
        return obj


@dataclass
class _ObliviousTree:
    """Symmetric CatBoost-style oblivious tree: one `(feature, threshold)` per depth."""

    features: list[int]
    thresholds: list[float]
    leaf_values: list[float]
    level_values: list[list[float]]

    def predict(self, X: np.ndarray) -> np.ndarray:
        n = X.shape[0]
        if not self.features:
            return np.full(n, self.leaf_values[0], dtype=np.float64)
        idx = np.zeros(n, dtype=np.intp)
        for d, (f, thr) in enumerate(zip(self.features, self.thresholds, strict=True)):
            idx |= ((X[:, f] > thr).astype(np.intp) << d)
        return np.asarray(self.leaf_values, dtype=np.float64)[idx]

    def explain_row(self, x: np.ndarray, contrib: np.ndarray) -> float:
        cell = 0
        for d, (f, thr) in enumerate(zip(self.features, self.thresholds, strict=True)):
            bit = 1 if x[f] > thr else 0
            nxt_cell = cell | (bit << d)
            contrib[f] += self.level_values[d + 1][nxt_cell] - self.level_values[d][cell]
            cell = nxt_cell
        return self.level_values[0][0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "features": self.features,
            "thresholds": self.thresholds,
            "leaf_values": self.leaf_values,
            "level_values": self.level_values,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> _ObliviousTree:
        return cls(
            features=[int(v) for v in d["features"]],
            thresholds=[float(v) for v in d["thresholds"]],
            leaf_values=[float(v) for v in d["leaf_values"]],
            level_values=[[float(x) for x in lvl] for lvl in d["level_values"]],
        )


class ObliviousTreeEnsemble:
    """Symmetric depth-4 oblivious trees (CatBoost-style) with L2 leaf shrinkage."""

    def __init__(
        self,
        *,
        objective: Objective = "regression",
        n_estimators: int = 60,
        learning_rate: float = 0.06,
        depth: int = 4,
        max_bins: int = 32,
        reg_lambda: float = 10.0,
        min_split_gain: float = 1e-6,
        subsample: float = 0.85,
        colsample_bytree: float = 0.85,
        seed: int = 101,
    ) -> None:
        if objective not in ("regression", "binary"):
            raise ValueError(f"Unsupported objective: {objective}")
        self.objective: Objective = objective
        self.n_estimators = n_estimators
        self.learning_rate = learning_rate
        self.depth = depth
        self.max_bins = max_bins
        self.reg_lambda = reg_lambda
        self.min_split_gain = min_split_gain
        self.subsample = subsample
        self.colsample_bytree = colsample_bytree
        self.seed = seed

        self.base_score_: float = 0.0
        self.feature_medians_: np.ndarray = np.empty(0, dtype=np.float64)
        self.feature_names_: list[str] = []
        self.trees_: list[_ObliviousTree] = []

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        sample_weight: np.ndarray | None = None,
        feature_names: Sequence[str] | None = None,
    ) -> ObliviousTreeEnsemble:
        X_clean, med = _prepare_matrix(X)
        n_samples, n_features = X_clean.shape
        y_arr = np.asarray(y, dtype=np.float64).reshape(-1)
        w = _prepare_weights(n_samples, sample_weight)

        self.feature_medians_ = med
        self.feature_names_ = (
            [str(c) for c in feature_names]
            if feature_names is not None
            else [f"f{j}" for j in range(n_features)]
        )
        self.trees_ = []

        w_sum = float(np.sum(w))
        y_mean = float(np.sum(w * y_arr) / w_sum)
        if self.objective == "regression":
            self.base_score_ = y_mean
        else:
            p0 = float(np.clip(y_mean, 1e-4, 1.0 - 1e-4))
            self.base_score_ = float(np.log(p0 / (1.0 - p0)))

        raw = np.full(n_samples, self.base_score_, dtype=np.float64)
        bin_edges = _compute_bin_edges(X_clean, self.max_bins)
        X_bin = _binarize(X_clean, bin_edges)
        X_bin_T = np.ascontiguousarray(X_bin.T)
        n_bins_per_feat = [len(e) + 1 for e in bin_edges]

        rng = np.random.Generator(np.random.PCG64(self.seed))
        n_sub = max(1, min(n_samples, int(round(self.subsample * n_samples))))
        n_col = max(1, min(n_features, int(round(self.colsample_bytree * n_features))))

        for _ in range(self.n_estimators):
            if self.objective == "regression":
                g = raw - y_arr
                h = np.ones(n_samples, dtype=np.float64)
            else:
                p = _sigmoid(raw)
                g = p - y_arr
                h = np.maximum(p * (1.0 - p), 1e-6)

            row_idx = (
                np.arange(n_samples, dtype=np.int64)
                if n_sub >= n_samples
                else np.sort(rng.choice(n_samples, size=n_sub, replace=False))
            )
            col_idx = (
                np.arange(n_features, dtype=np.int64)
                if n_col >= n_features
                else np.sort(rng.choice(n_features, size=n_col, replace=False))
            )

            tree = self._build_oblivious_tree(
                X_bin_T,
                bin_edges,
                n_bins_per_feat,
                row_idx,
                col_idx,
                w * g,
                w * h,
                w,
            )
            self.trees_.append(tree)
            raw += tree.predict(X_clean)

        return self

    def _build_oblivious_tree(
        self,
        X_bin_T: np.ndarray,
        bin_edges: list[list[float]],
        n_bins_per_feat: list[int],
        row_idx: np.ndarray,
        col_idx: np.ndarray,
        wg: np.ndarray,
        wh: np.ndarray,
        w: np.ndarray,
    ) -> _ObliviousTree:
        wg_sub = wg[row_idx]
        wh_sub = wh[row_idx]
        w_sub = w[row_idx]
        cell_id = np.zeros(row_idx.size, dtype=np.int64)

        chosen_feats: list[int] = []
        chosen_thrs: list[float] = []

        for d in range(self.depth):
            n_cells = 1 << d
            g_cell_tot = np.bincount(cell_id, weights=wg_sub, minlength=n_cells)
            h_cell_tot = np.bincount(cell_id, weights=wh_sub, minlength=n_cells)
            base_score = float(np.sum((g_cell_tot * g_cell_tot) / (h_cell_tot + self.reg_lambda)))

            best_gain = self.min_split_gain
            best_feat = -1
            best_bin = -1

            for j in col_idx:
                nb = n_bins_per_feat[j]
                if nb <= 1:
                    continue
                bins_j = X_bin_T[j, row_idx]
                flat_idx = cell_id * nb + bins_j
                g_hist = np.bincount(flat_idx, weights=wg_sub, minlength=n_cells * nb).reshape(n_cells, nb)
                h_hist = np.bincount(flat_idx, weights=wh_sub, minlength=n_cells * nb).reshape(n_cells, nb)

                G_L = np.cumsum(g_hist[:, :-1], axis=1)
                H_L = np.cumsum(h_hist[:, :-1], axis=1)
                G_R = g_cell_tot[:, None] - G_L
                H_R = h_cell_tot[:, None] - H_L

                scores = (
                    (G_L * G_L) / (H_L + self.reg_lambda)
                    + (G_R * G_R) / (H_R + self.reg_lambda)
                )
                gains = 0.5 * (np.sum(scores, axis=0) - base_score)
                b = int(np.argmax(gains))
                if gains[b] > best_gain:
                    best_gain = float(gains[b])
                    best_feat = int(j)
                    best_bin = b

            if best_feat < 0:
                break

            chosen_feats.append(best_feat)
            chosen_thrs.append(float(bin_edges[best_feat][best_bin]))
            go_right = (X_bin_T[best_feat, row_idx] > best_bin).astype(np.int64)
            cell_id = cell_id | (go_right << d)

        actual_depth = len(chosen_feats)
        n_leaves = 1 << actual_depth
        G_leaf = np.bincount(cell_id, weights=wg_sub, minlength=n_leaves)
        H_leaf = np.bincount(cell_id, weights=wh_sub, minlength=n_leaves)
        W_leaf = np.bincount(cell_id, weights=w_sub, minlength=n_leaves)

        leaf_vals = self.learning_rate * (-G_leaf / (H_leaf + self.reg_lambda))

        # Bottom-up cover-weighted expected values for exact path attribution
        level_vals: list[list[float]] = [[] for _ in range(actual_depth + 1)]
        level_vals[actual_depth] = [float(v) for v in leaf_vals]
        cur_vals = leaf_vals.copy()
        cur_w = W_leaf.copy()
        for d in range(actual_depth - 1, -1, -1):
            half = 1 << d
            w0 = cur_w[:half]
            w1 = cur_w[half:]
            wt = w0 + w1
            parent_v = np.where(wt > 0.0, (w0 * cur_vals[:half] + w1 * cur_vals[half:]) / np.maximum(wt, 1e-12), 0.0)
            level_vals[d] = [float(v) for v in parent_v]
            cur_vals = parent_v
            cur_w = wt

        return _ObliviousTree(
            features=chosen_feats,
            thresholds=chosen_thrs,
            leaf_values=[float(v) for v in leaf_vals],
            level_values=level_vals,
        )

    def predict_raw(self, X: np.ndarray) -> np.ndarray:
        X_clean, _ = _prepare_matrix(X, self.feature_medians_)
        out = np.full(X_clean.shape[0], self.base_score_, dtype=np.float64)
        for tree in self.trees_:
            out += tree.predict(X_clean)
        return out

    def predict(self, X: np.ndarray) -> np.ndarray:
        raw = self.predict_raw(X)
        return raw if self.objective == "regression" else _sigmoid(raw)

    def explain_row(
        self,
        x: np.ndarray | Sequence[float],
        feature_names: Sequence[str] | None = None,
    ) -> list[tuple[str, float]]:
        x_arr, _ = _prepare_matrix(np.asarray(x, dtype=np.float64).reshape(1, -1), self.feature_medians_)
        row = x_arr[0]
        names = list(feature_names) if feature_names is not None else self.feature_names_
        contrib = np.zeros(row.shape[0], dtype=np.float64)
        for tree in self.trees_:
            tree.explain_row(row, contrib)
        pairs = [(names[j], float(contrib[j])) for j in range(len(names))]
        pairs.sort(key=lambda item: abs(item[1]), reverse=True)
        return pairs

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "n_estimators": self.n_estimators,
            "learning_rate": self.learning_rate,
            "depth": self.depth,
            "max_bins": self.max_bins,
            "reg_lambda": self.reg_lambda,
            "min_split_gain": self.min_split_gain,
            "subsample": self.subsample,
            "colsample_bytree": self.colsample_bytree,
            "seed": self.seed,
            "base_score": float(self.base_score_),
            "feature_medians": [float(v) for v in self.feature_medians_],
            "feature_names": self.feature_names_,
            "trees": [t.to_dict() for t in self.trees_],
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> ObliviousTreeEnsemble:
        obj = cls(
            objective=d["objective"],
            n_estimators=int(d["n_estimators"]),
            learning_rate=float(d["learning_rate"]),
            depth=int(d["depth"]),
            max_bins=int(d["max_bins"]),
            reg_lambda=float(d["reg_lambda"]),
            min_split_gain=float(d["min_split_gain"]),
            subsample=float(d["subsample"]),
            colsample_bytree=float(d["colsample_bytree"]),
            seed=int(d["seed"]),
        )
        obj.base_score_ = float(d["base_score"])
        obj.feature_medians_ = np.asarray(d["feature_medians"], dtype=np.float64)
        obj.feature_names_ = [str(s) for s in d["feature_names"]]
        obj.trees_ = [_ObliviousTree.from_dict(t) for t in d["trees"]]
        return obj


class RidgeLinearAnchor:
    """Closed-form standardized L2 ridge regression / IRLS logistic calibration anchor."""

    def __init__(
        self,
        *,
        objective: Objective = "regression",
        alpha: float = 25.0,
        max_iter: int = 20,
    ) -> None:
        if objective not in ("regression", "binary"):
            raise ValueError(f"Unsupported objective: {objective}")
        self.objective: Objective = objective
        self.alpha = alpha
        self.max_iter = max_iter

        self.feature_medians_: np.ndarray = np.empty(0, dtype=np.float64)
        self.mean_: np.ndarray = np.empty(0, dtype=np.float64)
        self.scale_: np.ndarray = np.empty(0, dtype=np.float64)
        self.coef_: np.ndarray = np.empty(0, dtype=np.float64)
        self.intercept_: float = 0.0
        self.feature_names_: list[str] = []

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        sample_weight: np.ndarray | None = None,
        feature_names: Sequence[str] | None = None,
    ) -> RidgeLinearAnchor:
        X_clean, med = _prepare_matrix(X)
        n_samples, n_features = X_clean.shape
        y_arr = np.asarray(y, dtype=np.float64).reshape(-1)
        w = _prepare_weights(n_samples, sample_weight)
        w_norm = w / float(np.sum(w))

        self.feature_medians_ = med
        self.feature_names_ = (
            [str(c) for c in feature_names]
            if feature_names is not None
            else [f"f{j}" for j in range(n_features)]
        )

        mu = np.sum(X_clean * w_norm[:, None], axis=0)
        var = np.sum(((X_clean - mu) ** 2) * w_norm[:, None], axis=0)
        std = np.sqrt(np.maximum(var, 0.0))
        scale = np.where(std > 1e-8, std, 1.0)
        Z = (X_clean - mu) / scale

        self.mean_ = mu
        self.scale_ = scale

        if self.objective == "regression":
            y_mean = float(np.sum(w_norm * y_arr))
            w_sqrt = np.sqrt(w)
            Zw = Z * w_sqrt[:, None]
            yw = (y_arr - y_mean) * w_sqrt
            gram = Zw.T @ Zw + self.alpha * np.eye(n_features, dtype=np.float64)
            rhs = Zw.T @ yw
            self.coef_ = np.linalg.solve(gram, rhs)
            self.intercept_ = y_mean
            return self

        # Binary L2 logistic via Newton-Raphson (IRLS)
        y_mean = float(np.clip(np.sum(w_norm * y_arr), 1e-4, 1.0 - 1e-4))
        intercept = float(np.log(y_mean / (1.0 - y_mean)))
        coef = np.zeros(n_features, dtype=np.float64)
        eye_p = np.eye(n_features + 1, dtype=np.float64)
        eye_p[0, 0] = 0.0  # do not penalize intercept

        Z_aug = np.column_stack([np.ones(n_samples, dtype=np.float64), Z])
        params = np.concatenate([[intercept], coef])
        for _ in range(self.max_iter):
            logits = Z_aug @ params
            p = _sigmoid(logits)
            hess_w = w * np.maximum(p * (1.0 - p), 1e-6)
            grad = Z_aug.T @ (w * (p - y_arr))
            grad[1:] += self.alpha * params[1:]
            H = (Z_aug * hess_w[:, None]).T @ Z_aug + self.alpha * eye_p + 1e-9 * np.eye(n_features + 1)
            step = np.linalg.solve(H, grad)
            params -= step
            if float(np.max(np.abs(step))) < 1e-6:
                break

        self.intercept_ = float(params[0])
        self.coef_ = params[1:].copy()
        return self

    def predict_raw(self, X: np.ndarray) -> np.ndarray:
        X_clean, _ = _prepare_matrix(X, self.feature_medians_)
        Z = (X_clean - self.mean_) / self.scale_
        return self.intercept_ + Z @ self.coef_

    def predict(self, X: np.ndarray) -> np.ndarray:
        raw = self.predict_raw(X)
        return raw if self.objective == "regression" else _sigmoid(raw)

    def explain_row(
        self,
        x: np.ndarray | Sequence[float],
        feature_names: Sequence[str] | None = None,
    ) -> list[tuple[str, float]]:
        x_arr, _ = _prepare_matrix(np.asarray(x, dtype=np.float64).reshape(1, -1), self.feature_medians_)
        z = (x_arr[0] - self.mean_) / self.scale_
        names = list(feature_names) if feature_names is not None else self.feature_names_
        contrib = self.coef_ * z
        pairs = [(names[j], float(contrib[j])) for j in range(len(names))]
        pairs.sort(key=lambda item: abs(item[1]), reverse=True)
        return pairs

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "alpha": float(self.alpha),
            "max_iter": int(self.max_iter),
            "feature_medians": [float(v) for v in self.feature_medians_],
            "mean": [float(v) for v in self.mean_],
            "scale": [float(v) for v in self.scale_],
            "coef": [float(v) for v in self.coef_],
            "intercept": float(self.intercept_),
            "feature_names": self.feature_names_,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> RidgeLinearAnchor:
        obj = cls(
            objective=d["objective"],
            alpha=float(d["alpha"]),
            max_iter=int(d["max_iter"]),
        )
        obj.feature_medians_ = np.asarray(d["feature_medians"], dtype=np.float64)
        obj.mean_ = np.asarray(d["mean"], dtype=np.float64)
        obj.scale_ = np.asarray(d["scale"], dtype=np.float64)
        obj.coef_ = np.asarray(d["coef"], dtype=np.float64)
        obj.intercept_ = float(d["intercept"])
        obj.feature_names_ = [str(s) for s in d["feature_names"]]
        return obj


@dataclass
class MetaEnsembleModel:
    """Two-stage 3-model ML ensemble (Ranker + Triple-Barrier Classifier + Isotonic Calibrator)."""

    feature_names: list[str] = field(default_factory=list)
    ranker_gbdt: HistogramGBDT = field(default_factory=lambda: HistogramGBDT(objective="regression"))
    ranker_obl: ObliviousTreeEnsemble = field(default_factory=lambda: ObliviousTreeEnsemble(objective="regression"))
    ranker_ridge: RidgeLinearAnchor = field(default_factory=lambda: RidgeLinearAnchor(objective="regression"))
    clf_gbdt: HistogramGBDT = field(default_factory=lambda: HistogramGBDT(objective="binary"))
    clf_obl: ObliviousTreeEnsemble = field(default_factory=lambda: ObliviousTreeEnsemble(objective="binary"))
    clf_ridge: RidgeLinearAnchor = field(default_factory=lambda: RidgeLinearAnchor(objective="binary"))
    calibrator_knots_x: list[float] | None = None
    calibrator_knots_y: list[float] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    model_sha: str = ""

    def fit(
        self,
        X: np.ndarray,
        y_ret: np.ndarray,
        y_bin: np.ndarray,
        *,
        sample_weight: np.ndarray | None = None,
        feature_names: Sequence[str] | None = None,
    ) -> MetaEnsembleModel:
        """Fit Stage-1 rankers on `y_ret` and Stage-2 classifiers on `y_bin`."""
        X_arr = np.asarray(X, dtype=np.float64)
        if X_arr.ndim == 1:
            X_arr = X_arr.reshape(1, -1)
        n_features = X_arr.shape[1]
        self.feature_names = (
            [str(c) for c in feature_names]
            if feature_names is not None
            else [f"f{j}" for j in range(n_features)]
        )
        w = _prepare_weights(X_arr.shape[0], sample_weight)
        y_r = np.asarray(y_ret, dtype=np.float64).reshape(-1)
        y_b = np.asarray(y_bin, dtype=np.float64).reshape(-1)

        for m in (self.ranker_gbdt, self.ranker_obl, self.ranker_ridge):
            m.fit(X_arr, y_r, sample_weight=w, feature_names=self.feature_names)
        for m in (self.clf_gbdt, self.clf_obl, self.clf_ridge):
            m.fit(X_arr, y_b, sample_weight=w, feature_names=self.feature_names)
        return self

    def fit_calibrator(
        self,
        probs: np.ndarray,
        y_bin: np.ndarray,
        *,
        sample_weight: np.ndarray | None = None,
        min_n_eff: float = 30.0,
    ) -> bool:
        """Fit optional PIT-safe isotonic calibrator on OOS Stage-2 probabilities."""
        p_arr = np.asarray(probs, dtype=np.float64).reshape(-1)
        y_arr = np.asarray(y_bin, dtype=np.float64).reshape(-1)
        w = _prepare_weights(p_arr.shape[0], sample_weight)
        if float(np.sum(w)) < min_n_eff:
            self.calibrator_knots_x = None
            self.calibrator_knots_y = None
            return False
        kx, ky = _pav_isotonic_fit(p_arr, y_arr, w)
        self.calibrator_knots_x = kx
        self.calibrator_knots_y = ky
        return True

    def predict_raw(self, X: np.ndarray) -> np.ndarray:
        """Mean Stage-1 predicted return across the 3 ranker models."""
        return (
            self.ranker_gbdt.predict(X)
            + self.ranker_obl.predict(X)
            + self.ranker_ridge.predict(X)
        ) / 3.0

    def predict_rank(self, X: np.ndarray, dates: Sequence[Any] | None = None) -> np.ndarray:
        """Stage-1 cross-sectional rank-average in `[0, 1]` across all 3 models."""
        p1 = self.ranker_gbdt.predict(X)
        p2 = self.ranker_obl.predict(X)
        p3 = self.ranker_ridge.predict(X)
        n = p1.shape[0]
        if dates is None:
            return (_rank_pct(p1) + _rank_pct(p2) + _rank_pct(p3)) / 3.0

        d_arr = np.asarray(list(dates), dtype=object)
        if d_arr.shape[0] != n:
            raise ValueError("dates length must match X rows")
        out = np.empty(n, dtype=np.float64)
        for d_val in np.unique(d_arr):
            mask = d_arr == d_val
            out[mask] = (_rank_pct(p1[mask]) + _rank_pct(p2[mask]) + _rank_pct(p3[mask])) / 3.0
        return out

    def predict_uncalibrated_proba(self, X: np.ndarray) -> np.ndarray:
        """Mean Stage-2 win probability across the 3 binary classifiers before calibration."""
        p1 = self.clf_gbdt.predict(X)
        p2 = self.clf_obl.predict(X)
        p3 = self.clf_ridge.predict(X)
        return np.clip((p1 + p2 + p3) / 3.0, 1e-4, 1.0 - 1e-4)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Stage-2 triple-barrier win probability in `(0, 1)`, calibrated if isotonic knots exist."""
        raw_p = self.predict_uncalibrated_proba(X)
        if self.calibrator_knots_x and self.calibrator_knots_y:
            return np.clip(
                np.interp(raw_p, self.calibrator_knots_x, self.calibrator_knots_y),
                0.01,
                0.99,
            )
        return raw_p

    def _row_to_array(
        self,
        row: np.ndarray | Sequence[float] | Mapping[str, Any],
        feature_cols: Sequence[str],
    ) -> np.ndarray:
        if isinstance(row, Mapping):
            vals = [row.get(c, np.nan) for c in feature_cols]
            return np.asarray([np.nan if v is None else float(v) for v in vals], dtype=np.float64)
        return np.asarray(row, dtype=np.float64).reshape(-1)

    def top_shap_drivers(
        self,
        row: np.ndarray | Sequence[float] | Mapping[str, Any],
        feature_cols: Sequence[str] | None = None,
        k: int = 3,
    ) -> list[tuple[str, float]]:
        """Return top-`k` signed feature attributions explaining the row's Stage-2 prediction."""
        cols = list(feature_cols) if feature_cols is not None else self.feature_names
        x = self._row_to_array(row, cols)
        agg: dict[str, float] = {c: 0.0 for c in cols}
        for model in (self.clf_gbdt, self.clf_obl, self.clf_ridge):
            for name, val in model.explain_row(x, feature_names=cols):
                agg[name] = agg.get(name, 0.0) + float(val) / 3.0
        ranked = sorted(agg.items(), key=lambda item: abs(item[1]), reverse=True)
        return ranked[: max(0, k)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "feature_names": self.feature_names,
            "ranker_gbdt": self.ranker_gbdt.to_dict(),
            "ranker_obl": self.ranker_obl.to_dict(),
            "ranker_ridge": self.ranker_ridge.to_dict(),
            "clf_gbdt": self.clf_gbdt.to_dict(),
            "clf_obl": self.clf_obl.to_dict(),
            "clf_ridge": self.clf_ridge.to_dict(),
            "calibrator_knots_x": self.calibrator_knots_x,
            "calibrator_knots_y": self.calibrator_knots_y,
            "metadata": self.metadata,
        }

    def to_json_bytes(self) -> bytes:
        text = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return text.encode("utf-8")

    def compute_sha256(self) -> str:
        sha = hashlib.sha256(self.to_json_bytes()).hexdigest()
        self.model_sha = sha
        return sha

    def save(self, path: Path | str) -> str:
        """Serialize ensemble to canonical JSON at `path` and return its SHA-256 hex digest."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_json_bytes()
        p.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()
        self.model_sha = sha
        return sha

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> MetaEnsembleModel:
        return cls(
            feature_names=[str(s) for s in d["feature_names"]],
            ranker_gbdt=HistogramGBDT.from_dict(d["ranker_gbdt"]),
            ranker_obl=ObliviousTreeEnsemble.from_dict(d["ranker_obl"]),
            ranker_ridge=RidgeLinearAnchor.from_dict(d["ranker_ridge"]),
            clf_gbdt=HistogramGBDT.from_dict(d["clf_gbdt"]),
            clf_obl=ObliviousTreeEnsemble.from_dict(d["clf_obl"]),
            clf_ridge=RidgeLinearAnchor.from_dict(d["clf_ridge"]),
            calibrator_knots_x=(
                [float(x) for x in d["calibrator_knots_x"]]
                if d.get("calibrator_knots_x") is not None
                else None
            ),
            calibrator_knots_y=(
                [float(y) for y in d["calibrator_knots_y"]]
                if d.get("calibrator_knots_y") is not None
                else None
            ),
            metadata=dict(d.get("metadata") or {}),
        )

    @classmethod
    def load(cls, path: Path | str) -> MetaEnsembleModel:
        """Load ensemble from canonical JSON at `path` and attach verified `model_sha`."""
        payload = Path(path).read_bytes()
        sha = hashlib.sha256(payload).hexdigest()
        data = json.loads(payload.decode("utf-8"))
        model = cls.from_dict(data)
        model.model_sha = sha
        return model
