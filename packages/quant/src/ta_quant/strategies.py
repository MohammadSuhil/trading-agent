"""Parallel strategy registry, isolated shadow books, and promotion gates.

Invariant I-33:
  Exactly one enabled strategy has `role == "CHAMPION"` and writes the live
  `ev.positions` / `ev.equity_daily` book. N `RESEARCH` challengers run alongside
  it on shared PIT inputs into isolated `ev.strategy_positions` and
  `ev.strategy_equity_daily` books, sharing `compute_costs`, `stop_exit_price`,
  and `ta_ledger.risk` entry gates.
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
from ta_core.asof import AsOf
from ta_core.costs import compute_costs
from ta_core.enums import HORIZON_SESSIONS, Arm, Horizon, ProductType, Regime, Sleeve
from ta_datafeed.store import GuardedClient
from ta_ledger.broker.paper import stop_exit_price
from ta_ledger.risk import (
    DEFAULT,
    TIERED_DEFAULT,
    Candidate,
    Decision,
    Portfolio,
    Position,
    RiskConfig,
    TieredRiskConfig,
    evaluate_entry,
    evaluate_tiered_entry,
)

from .challenger import score_universe_v2
from .learning import summarize_independent_outcomes
from .regime import regime_on
from .stats import compute_backtest_stats
from .weights import WEIGHTS_V1_PATH, load_challenger_weights, load_weights

log = logging.getLogger(__name__)

STRATEGIES_PATH: Path = Path(__file__).resolve().parents[4] / "config" / "strategies.json"
_REPO_ROOT: Path = Path(__file__).resolve().parents[4]

_VALID_ROLES: frozenset[str] = frozenset({"CHAMPION", "RESEARCH"})

_STRATEGY_POSITIONS_SCHEMA: dict[str, pl.DataType] = {
    "as_of": pl.Datetime("ms", "UTC"),
    "strategy_id": pl.Utf8,
    "arm": pl.Utf8,
    "symbol": pl.Utf8,
    "industry": pl.Utf8,
    "qty": pl.UInt32,
    "entry": pl.Float64,
    "last": pl.Float64,
    "stop": pl.Float64,
    "target": pl.Float64,
    "opened": pl.Date,
    "horizon": pl.Utf8,
    "sleeve": pl.Utf8,
    "status": pl.Utf8,
    "pnl": pl.Float64,
}

_STRATEGY_EQUITY_SCHEMA: dict[str, pl.DataType] = {
    "d": pl.Date,
    "strategy_id": pl.Utf8,
    "arm": pl.Utf8,
    "is_champion": pl.UInt8,
    "equity": pl.Float64,
    "cash": pl.Float64,
    "deployed": pl.Float64,
    "heat_pct": pl.Float32,
    "drawdown": pl.Float32,
    "watermark": pl.Float64,
}

__all__ = [
    "STRATEGIES_PATH",
    "StrategySpec",
    "champion_strategy",
    "evaluate_promotion_gates",
    "load_shadow_portfolio",
    "load_strategy_registry",
    "research_strategies",
    "run_parallel_research_strategies",
    "step_research_strategy",
]


@dataclass(frozen=True, slots=True)
class StrategySpec:
    """Immutable specification of a registered Champion or Research strategy."""

    strategy_id: str
    role: str
    arm: Arm
    risk_mode: str
    enabled: bool
    description: str = ""
    weights_path: str | None = None

    def __post_init__(self) -> None:
        if not self.strategy_id or not isinstance(self.strategy_id, str):
            raise ValueError("strategy_id must be a non-empty string")
        if self.role not in _VALID_ROLES:
            raise ValueError(f"invalid role {self.role!r}; expected CHAMPION or RESEARCH")
        if not isinstance(self.arm, Arm):
            raise ValueError(f"arm must be an Arm enum, got {self.arm!r}")
        if not self.risk_mode or not isinstance(self.risk_mode, str):
            raise ValueError("risk_mode must be a non-empty string")


def _as_date(v: Any) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()


def _escape_sql(val: str) -> str:
    return val.replace("'", "''")


def load_strategy_registry(path: Path = STRATEGIES_PATH) -> tuple[StrategySpec, ...]:
    """Load and validate the strategy registry.

    Validates that every `arm` is a valid closed `Arm` member, every `role` is
    `CHAMPION` or `RESEARCH`, `strategy_id` values are unique, and **exactly one**
    enabled strategy has `role == "CHAMPION"` (Invariant I-33).
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"strategy registry not found: {p}")

    raw = json.loads(p.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = []
    if isinstance(raw, list):
        entries = [dict(item) for item in raw]
    elif isinstance(raw, dict):
        if "strategies" in raw:
            if not isinstance(raw["strategies"], list):
                raise ValueError("'strategies' field must be a list")
            entries = [dict(item) for item in raw["strategies"]]
        else:
            for sid, cfg in raw.items():
                if isinstance(cfg, Mapping):
                    item = dict(cfg)
                    item.setdefault("strategy_id", sid)
                    entries.append(item)
    else:
        raise ValueError("strategy registry JSON must be a list or object")

    specs: list[StrategySpec] = []
    seen_ids: set[str] = set()
    for item in entries:
        sid = str(item.get("strategy_id") or "").strip()
        if not sid:
            raise ValueError("strategy entry missing strategy_id")
        if sid in seen_ids:
            raise ValueError(f"duplicate strategy_id in registry: {sid!r}")
        seen_ids.add(sid)

        role = str(item.get("role") or "").strip().upper()
        arm_raw = item.get("arm")
        try:
            arm = Arm(str(arm_raw))
        except ValueError as exc:
            raise ValueError(f"strategy {sid!r} has invalid Arm {arm_raw!r}") from exc

        risk_mode = str(item.get("risk_mode") or "").strip()
        if not risk_mode:
            raise ValueError(f"strategy {sid!r} missing risk_mode")

        enabled = bool(item.get("enabled", True))
        description = str(item.get("description") or "")
        weights_path = str(item["weights_path"]) if item.get("weights_path") else None
        specs.append(
            StrategySpec(
                strategy_id=sid,
                role=role,
                arm=arm,
                risk_mode=risk_mode,
                enabled=enabled,
                description=description,
                weights_path=weights_path,
            )
        )

    enabled_champions = [s for s in specs if s.enabled and s.role == "CHAMPION"]
    if len(enabled_champions) != 1:
        raise ValueError(
            f"strategy registry must have exactly 1 enabled CHAMPION, found {len(enabled_champions)}"
        )

    return tuple(specs)


def champion_strategy(specs: Sequence[StrategySpec]) -> StrategySpec:
    """Return the single enabled CHAMPION strategy from `specs`."""
    champs = [s for s in specs if s.enabled and s.role == "CHAMPION"]
    if len(champs) != 1:
        raise ValueError(f"expected exactly 1 enabled CHAMPION, found {len(champs)}")
    return champs[0]


def research_strategies(specs: Sequence[StrategySpec]) -> list[StrategySpec]:
    """Return all enabled RESEARCH challenger strategies from `specs`."""
    return [s for s in specs if s.enabled and s.role == "RESEARCH"]


def load_shadow_portfolio(
    ch: GuardedClient,
    strategy_id: str,
    *,
    initial_equity: float = 500_000.0,
) -> Portfolio:
    """Rebuild a shadow strategy's portfolio strictly from `ev.strategy_*` tables.

    Never reads `ev.positions` or `ev.equity_daily` (Invariant I-33 isolation).
    """
    sid_sql = _escape_sql(strategy_id)
    pos_df = pl.DataFrame()
    try:
        pos_df = ch.query_df(
            "SELECT as_of, strategy_id, arm, symbol, industry, qty, entry, last, "
            "stop, target, opened, horizon, sleeve, status, pnl "
            f"FROM ev.strategy_positions WHERE strategy_id = '{sid_sql}'"
        )
        if not pos_df.is_empty():
            if "strategy_id" in pos_df.columns:
                pos_df = pos_df.filter(pl.col("strategy_id") == strategy_id)
            if not pos_df.is_empty():
                pos_df = (
                    pos_df.sort("as_of")
                    .unique(subset=["symbol", "opened"], keep="last")
                    .filter(pl.col("status") == "OPEN")
                )
    except Exception as exc:  # noqa: BLE001
        log.debug("shadow positions unavailable for %s (%s); starting flat", strategy_id, exc)
        pos_df = pl.DataFrame()

    positions: tuple[Position, ...] = ()
    if not pos_df.is_empty():
        positions = tuple(
            Position(
                symbol=str(r["symbol"]),
                industry=str(r.get("industry") or "Unclassified"),
                qty=int(r["qty"]),
                entry=float(r["entry"]),
                last=float(r["last"]),
                stop=float(r["stop"]),
                opened=_as_date(r["opened"]),
                target=float(r.get("target") or 0.0),
                horizon=str(r.get("horizon") or Horizon.SWING.value),
                sleeve=str(r.get("sleeve") or Sleeve.MOMENTUM_BREAKOUT.value),
            )
            for r in pos_df.iter_rows(named=True)
            if int(r["qty"]) > 0
        )

    eq_df = pl.DataFrame()
    try:
        eq_df = ch.query_df(
            "SELECT d, strategy_id, equity, cash, deployed, watermark "
            f"FROM ev.strategy_equity_daily WHERE strategy_id = '{sid_sql}' "
            "ORDER BY d DESC LIMIT 1"
        )
        if not eq_df.is_empty() and "strategy_id" in eq_df.columns:
            eq_df = eq_df.filter(pl.col("strategy_id") == strategy_id).sort("d")
    except Exception as exc:  # noqa: BLE001
        log.debug("shadow equity unavailable for %s (%s); using initial_equity", strategy_id, exc)
        eq_df = pl.DataFrame()

    deployed = round(sum(p.last * p.qty for p in positions), 2)
    if not eq_df.is_empty():
        latest = eq_df.tail(1).to_dicts()[0]
        cash = float(latest["cash"])
        equity = round(cash + deployed, 2) if positions else float(latest["equity"])
        watermark = max(float(latest.get("watermark") or initial_equity), equity)
    elif positions:
        cost_basis = sum(p.entry * p.qty for p in positions)
        cash = round(initial_equity - cost_basis, 2)
        equity = round(cash + deployed, 2)
        watermark = max(initial_equity, equity)
    else:
        cash = float(initial_equity)
        equity = float(initial_equity)
        watermark = float(initial_equity)

    return Portfolio(
        equity=equity,
        cash=cash,
        positions=positions,
        watermark=watermark,
    )


def _load_optional_ml_predictor() -> Any:
    try:
        mod = importlib.import_module("ta_quant.ml.walkforward")
        return getattr(mod, "train_or_load_pit_ensemble", None)
    except ImportError:
        return None


def _load_optional_orchestrator() -> Any:
    for mod_name in ("ta_llm.orchestrator", "ta_quant.orchestrator", "orchestrator"):
        try:
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, "run_lean_orchestrator", None)
            if fn is not None:
                return fn
        except ImportError:
            continue
    return None


def _resolve_weights_path(weights_path: str | None) -> Path:
    if not weights_path:
        return WEIGHTS_V1_PATH
    p = Path(weights_path)
    return p if p.is_absolute() else (_REPO_ROOT / p)


def _fallback_score_day(day_panel: pl.DataFrame, *, tradeable: set[str] | None = None) -> pl.DataFrame:
    """Compact fallback scorer when v2 columns are absent in minimal synthetic panels."""
    df = day_panel
    if tradeable:
        df = df.filter(pl.col("symbol").is_in(sorted(tradeable)))
    if df.is_empty():
        return df
    score_col = next(
        (c for c in ("composite", "mom_12_1", "ret_63d", "ret_21d", "ret_1d") if c in df.columns),
        None,
    )
    if score_col is not None:
        return df.with_columns(pl.col(score_col).cast(pl.Float64).fill_null(0.0).alias("composite")).sort(
            ["composite", "symbol"], descending=[True, False]
        )
    return df.with_columns(pl.lit(0.0).alias("composite")).sort("symbol")


def _score_frozen_control(
    day_panel: pl.DataFrame,
    *,
    spec: StrategySpec,
    tradeable: set[str] | None,
    cfg: RiskConfig,
) -> pl.DataFrame:
    w_path = _resolve_weights_path(spec.weights_path)
    verify = w_path.resolve() == WEIGHTS_V1_PATH.resolve()
    w = load_weights(w_path, verify_v1=verify)
    df = day_panel
    if tradeable:
        df = df.filter(pl.col("symbol").is_in(sorted(tradeable)))
    if "series" in df.columns:
        df = df.filter(pl.col("series") == "EQ")
    if df.is_empty():
        return df

    if "adtv_20" in df.columns:
        df = df.filter(pl.col("adtv_20").fill_null(0.0) >= cfg.min_adtv_rupees)
    if "n_trades" in df.columns:
        df = df.filter(pl.col("n_trades").fill_null(0) >= cfg.min_trades_per_day)
    if "bars_seen" in df.columns:
        df = df.filter(pl.col("bars_seen").fill_null(0) >= cfg.min_listed_sessions)
    df = df.filter(pl.col("close") >= cfg.min_price)
    if df.is_empty():
        return df

    if "industry" not in df.columns:
        df = df.with_columns(pl.lit("Unclassified").alias("industry"))
    if "rs_sector" not in df.columns:
        if "ret_21d" in df.columns:
            df = df.with_columns(
                (pl.col("ret_21d") - pl.col("ret_21d").mean().over("industry")).fill_null(0.0).alias("rs_sector")
            )
        else:
            df = df.with_columns(pl.lit(0.0).alias("rs_sector"))

    def z_in_sector(col: str) -> pl.Expr:
        if col not in df.columns:
            return pl.lit(0.0)
        c = pl.col(col).cast(pl.Float64)
        return ((c - c.mean().over("industry")) / c.std().over("industry")).fill_nan(0.0).fill_null(0.0)

    return (
        df.with_columns(
            (
                w.mom_12_1 * z_in_sector("mom_12_1")
                + w.ret_63d * z_in_sector("ret_63d")
                + w.rs_sector * z_in_sector("rs_sector")
                + w.adx14 * z_in_sector("adx14")
                + w.low_vol_21d * (-z_in_sector("realised_vol_21d"))
            )
            .fill_null(0.0)
            .fill_nan(0.0)
            .alias("composite")
        )
        .sort(["composite", "symbol"], descending=[True, False])
    )


def _score_random_baseline(
    day_panel: pl.DataFrame,
    *,
    d: date,
    tradeable: set[str] | None,
    cfg: RiskConfig,
    seed: int | None,
) -> pl.DataFrame:
    df = day_panel
    if tradeable:
        df = df.filter(pl.col("symbol").is_in(sorted(tradeable)))
    if "series" in df.columns:
        df = df.filter(pl.col("series") == "EQ")
    if "adtv_20" in df.columns:
        df = df.filter(pl.col("adtv_20").fill_null(0.0) >= cfg.min_adtv_rupees)
    if "n_trades" in df.columns:
        df = df.filter(pl.col("n_trades").fill_null(0) >= cfg.min_trades_per_day)
    if "bars_seen" in df.columns:
        df = df.filter(pl.col("bars_seen").fill_null(0) >= cfg.min_listed_sessions)
    df = df.filter(pl.col("close") >= cfg.min_price)
    if df.is_empty():
        return df

    rows = df.sort("symbol").to_dicts()
    seed_val = seed if seed is not None else int(d.strftime("%Y%m%d"))
    rng = random.Random(seed_val)
    rng.shuffle(rows)
    for idx, r in enumerate(rows):
        r["composite"] = float(len(rows) - idx)
    return pl.DataFrame(rows)


def _score_v2_like(
    day_panel: pl.DataFrame,
    *,
    tradeable: set[str] | None,
    cfg: RiskConfig,
) -> pl.DataFrame:
    w_v2 = load_challenger_weights()
    use_pit_liq = day_panel.height > 350
    try:
        scored = score_universe_v2(
            day_panel,
            tradeable=tradeable,
            cfg=cfg,
            weights=w_v2,
            use_pit_liquidity=use_pit_liq,
        )
        if not scored.is_empty():
            return scored
    except Exception as exc:  # noqa: BLE001
        log.debug("score_universe_v2 fallback (%s)", exc)
    return _fallback_score_day(day_panel, tradeable=tradeable)


def _apply_gbdt_scoring(
    ch: GuardedClient,
    base_df: pl.DataFrame,
    panel: pl.DataFrame,
    *,
    d: date,
    as_of: AsOf,
    tradeable: set[str] | None = None,
) -> pl.DataFrame:
    predictor = _load_optional_ml_predictor()
    if predictor is None or base_df.is_empty():
        return base_df
    try:
        train_panel = panel
        if tradeable and "symbol" in train_panel.columns:
            train_panel = train_panel.filter(pl.col("symbol").is_in(sorted(tradeable)))
        elif "symbol" in base_df.columns and "symbol" in train_panel.columns:
            train_panel = train_panel.filter(pl.col("symbol").is_in(base_df["symbol"].to_list()))
        sig = inspect.signature(predictor)
        kwargs: dict[str, Any] = {}
        for name in sig.parameters:
            if name in ("ch", "client"):
                kwargs[name] = ch
            elif name == "panel":
                kwargs[name] = train_panel
            elif name in ("day_panel", "candidates"):
                kwargs[name] = base_df
            elif name in ("d", "as_of_d"):
                kwargs[name] = d
            elif name == "as_of":
                kwargs[name] = as_of
            elif name == "model_dir":
                kwargs[name] = _REPO_ROOT / "data" / "models"
        result = predictor(**kwargs)
        model = result[0] if isinstance(result, tuple) and len(result) >= 1 else result
        if hasattr(model, "predict_rank") and hasattr(model, "feature_cols"):
            fcols = [c for c in model.feature_cols]
            mat = np.column_stack([
                base_df[c].cast(pl.Float64).to_numpy()
                if c in base_df.columns
                else np.full(base_df.height, np.nan, dtype=np.float64)
                for c in fcols
            ])
            r_scores = model.predict_rank(mat)
            p_scores = model.predict_proba(mat)
            blended = 0.5 * r_scores + 0.5 * p_scores
            return (
                base_df.with_columns(
                    pl.Series("composite", blended, dtype=pl.Float64),
                    pl.Series("p_ml", p_scores, dtype=pl.Float64),
                ).sort(["composite", "symbol"], descending=[True, False])
            )
        if isinstance(result, pl.DataFrame) and not result.is_empty() and "symbol" in result.columns:
            score_col = next(
                (c for c in ("ml_score", "p_up", "score", "pred", "composite") if c in result.columns),
                None,
            )
            if score_col:
                scores = result.select(["symbol", pl.col(score_col).cast(pl.Float64).alias("_ml_s")])
                return (
                    base_df.join(scores, on="symbol", how="left")
                    .with_columns(pl.coalesce([pl.col("_ml_s"), pl.col("composite")]).alias("composite"))
                    .drop("_ml_s")
                    .sort(["composite", "symbol"], descending=[True, False])
                )
        elif isinstance(result, Mapping):
            scores_map = {str(k): float(v) for k, v in result.items()}
            if scores_map:
                return (
                    base_df.with_columns(
                        pl.col("symbol").replace_strict(scores_map, default=None).cast(pl.Float64).alias("_ml_s")
                    )
                    .with_columns(pl.coalesce([pl.col("_ml_s"), pl.col("composite")]).alias("composite"))
                    .drop("_ml_s")
                    .sort(["composite", "symbol"], descending=[True, False])
                )
        elif callable(result):
            scored_rows = []
            for row in base_df.to_dicts():
                try:
                    row["composite"] = float(result(row))
                except Exception:  # noqa: BLE001
                    pass
                scored_rows.append(row)
            return pl.DataFrame(scored_rows).sort(["composite", "symbol"], descending=[True, False])
    except Exception as exc:  # noqa: BLE001
        log.warning("GBDT_META ensemble fallback to deterministic ranking (%s)", exc)
    return base_df


def _apply_committee_scoring(
    ch: GuardedClient,
    base_df: pl.DataFrame,
    *,
    portfolio: Portfolio,
    d: date,
    as_of: AsOf,
    mgmt_risks: Mapping[str, Mapping[str, Any]] | None,
) -> pl.DataFrame:
    orchestrator = _load_optional_orchestrator()
    if orchestrator is None or base_df.is_empty():
        return base_df
    try:
        top_cands: list[dict[str, Any]] = []
        for row in base_df.head(15).to_dicts():
            px = float(row.get("close") or 100.0)
            top_cands.append({
                **row,
                "entry_lo": round(px * 0.995, 2),
                "entry_hi": round(px * 1.005, 2),
                "stop": round(px * 0.875, 2),
                "target": round(px * 2.2, 2),
                "qty": max(1, int(50_000.0 // px)) if px > 0 else 0,
                "notional": 50_000.0,
            })
        sig = inspect.signature(orchestrator)
        kwargs: dict[str, Any] = {}
        for name in sig.parameters:
            if name in ("ch", "client"):
                kwargs[name] = ch
            elif name == "candidates":
                kwargs[name] = top_cands
            elif name in ("day_panel", "panel"):
                kwargs[name] = base_df
            elif name == "portfolio":
                kwargs[name] = portfolio
            elif name == "d":
                kwargs[name] = d
            elif name == "as_of":
                kwargs[name] = as_of
            elif name == "mgmt_risks":
                kwargs[name] = mgmt_risks
        verdicts = orchestrator(**kwargs)
        vetoed: set[str] = set()
        boosts: dict[str, float] = {}
        items_seq: Sequence[Any] = ()
        if isinstance(verdicts, Mapping) and isinstance(verdicts.get("decisions"), Sequence):
            items_seq = verdicts["decisions"]
        elif isinstance(verdicts, Sequence) and not isinstance(verdicts, (str, bytes)):
            items_seq = verdicts
        elif isinstance(verdicts, Mapping):
            for sym, v in verdicts.items():
                if isinstance(v, Mapping):
                    act = str(v.get("action") or "").upper()
                    if v.get("veto") or v.get("vetoed") or act in ("AVOID", "REJECT", "VETO", "VETO_TO_WATCH"):
                        vetoed.add(str(sym))
                    if v.get("conviction") is not None:
                        boosts[str(sym)] = float(v["conviction"])
        for item in items_seq:
            if isinstance(item, Mapping) and item.get("symbol"):
                sym = str(item["symbol"])
                act = str(item.get("action") or "").upper()
                if item.get("veto") or item.get("vetoed") or act in ("AVOID", "REJECT", "VETO", "VETO_TO_WATCH"):
                    vetoed.add(sym)
                if item.get("conviction") is not None:
                    boosts[sym] = float(item["conviction"])
        df = base_df.filter(~pl.col("symbol").is_in(sorted(vetoed))) if vetoed else base_df
        if boosts and not df.is_empty():
            df = (
                df.with_columns(
                    pl.col("symbol").replace_strict(boosts, default=None).cast(pl.Float64).alias("_comm_s")
                )
                .with_columns(pl.coalesce([pl.col("_comm_s"), pl.col("composite")]).alias("composite"))
                .drop("_comm_s")
                .sort(["composite", "symbol"], descending=[True, False])
            )
        return df
    except Exception as exc:  # noqa: BLE001
        log.warning("COMMITTEE orchestrator fallback to deterministic ranking (%s)", exc)
    return base_df


def _evaluate_entry_by_mode(
    pf: Portfolio,
    cand: Candidate,
    *,
    risk_mode: str,
    regime: Regime,
    breadth_above_sma50: float,
    risk_cfg: RiskConfig,
    tiered_cfg: TieredRiskConfig,
    horizon: str = "POSITIONAL",
    mgmt_risk_score: float = 0.0,
) -> Decision:
    mode = risk_mode.upper()
    if mode == "RISK_DEFAULT":
        return evaluate_entry(pf, cand, regime=regime, cfg=risk_cfg)
    if mode == "ADAPTIVE":
        try:
            from ta_ledger.adaptive_risk import ADAPTIVE_DEFAULT, evaluate_adaptive_entry

            return evaluate_adaptive_entry(
                pf,
                cand,
                horizon=horizon,
                regime=regime,
                mgmt_risk_score=mgmt_risk_score,
                cfg=ADAPTIVE_DEFAULT,
            )
        except ImportError:
            pass
    return evaluate_tiered_entry(
        pf, cand, regime=regime, breadth_above_sma50=breadth_above_sma50, cfg=tiered_cfg
    )


def _infer_regime_and_breadth(
    day_panel: pl.DataFrame,
    index_regime: pl.DataFrame | None,
    d: date,
) -> tuple[Regime, float]:
    breadth = 0.50
    if not day_panel.is_empty() and {"close", "sma50"} <= set(day_panel.columns):
        valid = day_panel.filter(pl.col("sma50").is_not_null() & (pl.col("sma50") > 0))
        if not valid.is_empty():
            breadth = float((valid["close"] > valid["sma50"]).mean() or 0.50)
    if index_regime is not None and not index_regime.is_empty():
        reg, _ = regime_on(index_regime, d)
        return reg, breadth
    if breadth >= 0.60:
        return Regime.TREND_UP, breadth
    if breadth <= 0.35:
        return Regime.TREND_DOWN, breadth
    return Regime.CHOP, breadth


def _adaptive_risk_configs(panel: pl.DataFrame) -> tuple[RiskConfig, TieredRiskConfig]:
    max_bars = 0
    if not panel.is_empty() and "bars_seen" in panel.columns:
        max_bars = int(panel["bars_seen"].max() or 0)
    if 0 < max_bars < DEFAULT.min_listed_sessions:
        min_sess = max(5, int(max_bars * 0.8))
        return (
            replace(DEFAULT, min_listed_sessions=min_sess),
            replace(TIERED_DEFAULT, min_listed_sessions=min_sess),
        )
    return DEFAULT, TIERED_DEFAULT


def step_research_strategy(
    ch: GuardedClient,
    spec: StrategySpec,
    panel: pl.DataFrame,
    bars: pl.DataFrame,
    members: pl.DataFrame,
    *,
    d: date,
    as_of: AsOf,
    index_regime: pl.DataFrame | None = None,
    mgmt_risks: Mapping[str, Mapping[str, Any]] | None = None,
    initial_equity: float = 500_000.0,
    seed: int | None = None,
) -> dict[str, Any]:
    """Advance one `RESEARCH` strategy by one session into `ev.strategy_*` only.

    Never reads or writes `ev.positions` or `ev.equity_daily` (Invariant I-33).
    """
    if spec.role != "RESEARCH":
        raise ValueError(f"step_research_strategy only runs RESEARCH strategies, got {spec.role!r}")

    pf = load_shadow_portfolio(ch, spec.strategy_id, initial_equity=initial_equity)
    cash = float(pf.cash)
    surviving: list[Position] = []
    pos_rows: list[dict[str, Any]] = []
    exited_count = 0
    entered_count = 0

    # Index today's bars by symbol for exit / MTM evaluation
    bars_norm = bars
    if not bars_norm.is_empty() and bars_norm.schema.get("d") == pl.Utf8:
        bars_norm = bars_norm.with_columns(pl.col("d").str.to_date())

    day_bars_df = bars_norm.filter(pl.col("d") == d) if not bars_norm.is_empty() else pl.DataFrame()
    day_bars: dict[str, dict[str, Any]] = (
        {str(r["symbol"]): r for r in day_bars_df.iter_rows(named=True)}
        if not day_bars_df.is_empty()
        else {}
    )

    # 1. Mark-to-market & evaluate exits on existing open positions (opened < d)
    for pos in pf.positions:
        if pos.opened >= d:
            surviving.append(pos)
            continue

        bar = day_bars.get(pos.symbol)
        if bar is None:
            surviving.append(pos)
            continue

        bar_close = float(bar["close"])
        bar_open = float(bar.get("open") or bar_close)
        bar_low = float(bar.get("low") or bar_close)
        bar_high = float(bar.get("high") or bar_close)

        if not bars_norm.is_empty():
            sessions_held = int(
                bars_norm.filter(
                    (pl.col("symbol") == pos.symbol) & (pl.col("d") > pos.opened) & (pl.col("d") <= d)
                ).height
            )
        else:
            sessions_held = max(1, (d - pos.opened).days)

        try:
            h_enum = Horizon(pos.horizon)
            max_sessions = HORIZON_SESSIONS.get(h_enum, 10)
        except ValueError:
            max_sessions = 10

        exit_price: float | None = None
        if bar_low <= pos.stop:
            # Invariant I-14 / I-32: stop beats target on same bar, gaps fill at open
            exit_price, _ = stop_exit_price(pos.stop, bar_open)
        elif pos.target > 0 and bar_high >= pos.target:
            exit_price = max(bar_open, pos.target)
        elif sessions_held >= max_sessions:
            exit_price = bar_close

        if exit_price is not None:
            exit_cost = compute_costs(0.0, pos.qty * exit_price, ProductType.DELIVERY).total
            cash += pos.qty * exit_price - exit_cost
            rt_cost = compute_costs(pos.qty * pos.entry, pos.qty * exit_price, ProductType.DELIVERY).total
            pnl = round((exit_price - pos.entry) * pos.qty - rt_cost, 2)
            exited_count += 1
            pos_rows.append({
                "as_of": as_of.ts,
                "strategy_id": spec.strategy_id,
                "arm": spec.arm.value,
                "symbol": pos.symbol,
                "industry": pos.industry,
                "qty": pos.qty,
                "entry": pos.entry,
                "last": exit_price,
                "stop": pos.stop,
                "target": pos.target,
                "opened": pos.opened,
                "horizon": pos.horizon,
                "sleeve": pos.sleeve or Sleeve.MOMENTUM_BREAKOUT.value,
                "status": "CLOSED",
                "pnl": pnl,
            })
        else:
            new_stop = pos.stop
            if bar_close > pos.entry * 1.08:
                cand_stop = round(max(pos.entry * 1.002, bar_high * 0.90), 2)
                if cand_stop > new_stop and cand_stop < bar_close * 0.998:
                    new_stop = cand_stop
            updated = replace(pos, last=bar_close, stop=new_stop)
            surviving.append(updated)
            pos_rows.append({
                "as_of": as_of.ts,
                "strategy_id": spec.strategy_id,
                "arm": spec.arm.value,
                "symbol": updated.symbol,
                "industry": updated.industry,
                "qty": updated.qty,
                "entry": updated.entry,
                "last": updated.last,
                "stop": updated.stop,
                "target": updated.target,
                "opened": updated.opened,
                "horizon": updated.horizon,
                "sleeve": updated.sleeve or Sleeve.MOMENTUM_BREAKOUT.value,
                "status": "OPEN",
                "pnl": round((bar_close - updated.entry) * updated.qty, 2),
            })

    # 2. Rank and sequentially gate new candidates against the growing shadow book (I-10)
    panel_norm = panel
    if not panel_norm.is_empty() and panel_norm.schema.get("d") == pl.Utf8:
        panel_norm = panel_norm.with_columns(pl.col("d").str.to_date())

    day_panel = panel_norm.filter(pl.col("d") == d) if not panel_norm.is_empty() else pl.DataFrame()
    if not day_panel.is_empty() and "industry" not in day_panel.columns:
        if not members.is_empty() and {"symbol", "industry"} <= set(members.columns):
            day_panel = day_panel.join(
                members.select(["symbol", "industry"]).unique(subset=["symbol"]),
                on="symbol",
                how="left",
            ).with_columns(pl.col("industry").fill_null("Unclassified"))
        else:
            day_panel = day_panel.with_columns(pl.lit("Unclassified").alias("industry"))

    regime, breadth_50 = _infer_regime_and_breadth(day_panel, index_regime, d)
    risk_cfg, tiered_cfg = _adaptive_risk_configs(day_panel)

    tradeable: set[str] | None = None
    if not members.is_empty() and "symbol" in members.columns:
        if "index_name" in members.columns:
            n500 = members.filter(pl.col("index_name") == "NIFTY500")["symbol"].to_list()
            tradeable = set(n500) if n500 else set(members["symbol"].to_list())
        else:
            tradeable = set(members["symbol"].to_list())

    held_syms = {p.symbol for p in surviving}
    avoid_syms: set[str] = set()
    if mgmt_risks:
        avoid_syms = {
            str(sym)
            for sym, info in mgmt_risks.items()
            if isinstance(info, Mapping) and bool(info.get("avoid_gate"))
        }

    growing_pf = Portfolio(
        equity=round(cash + sum(p.last * p.qty for p in surviving), 2),
        cash=round(cash, 2),
        positions=tuple(surviving),
        watermark=max(pf.watermark, round(cash + sum(p.last * p.qty for p in surviving), 2)),
    )

    candidates_df = pl.DataFrame()
    if not day_panel.is_empty():
        filtered_day = day_panel.filter(
            ~pl.col("symbol").is_in(sorted(held_syms | avoid_syms))
        )
        if not filtered_day.is_empty():
            if spec.arm is Arm.FROZEN_CONTROL:
                candidates_df = _score_frozen_control(
                    filtered_day, spec=spec, tradeable=tradeable, cfg=risk_cfg
                )
            elif spec.arm is Arm.RANDOM:
                candidates_df = _score_random_baseline(
                    filtered_day, d=d, tradeable=tradeable, cfg=risk_cfg, seed=seed
                )
            elif spec.arm is Arm.GBDT_META:
                base = _score_v2_like(filtered_day, tradeable=tradeable, cfg=risk_cfg)
                candidates_df = _apply_gbdt_scoring(
                    ch, base, panel_norm, d=d, as_of=as_of, tradeable=tradeable
                )
            elif spec.arm is Arm.COMMITTEE:
                base = _score_v2_like(filtered_day, tradeable=tradeable, cfg=risk_cfg)
                candidates_df = _apply_committee_scoring(
                    ch, base, portfolio=growing_pf, d=d, as_of=as_of, mgmt_risks=mgmt_risks
                )
            else:
                candidates_df = _score_v2_like(filtered_day, tradeable=tradeable, cfg=risk_cfg)

    if not candidates_df.is_empty():
        for row in candidates_df.head(25).iter_rows(named=True):
            sym = str(row["symbol"])
            if sym in held_syms:
                continue
            price = float(row.get("close") or 0.0)
            if price <= 0:
                continue
            atr = float(row.get("atr14") or (price * 0.02))
            if atr <= 0:
                atr = price * 0.02
            if spec.arm is Arm.FROZEN_CONTROL:
                stop = round(price - 1.5 * atr, 2)
                target = round(price + 2.0 * atr, 2)
                horizon_str = Horizon.SWING.value
            else:
                stop = round(price * (1.0 - 0.125), 2)
                target = round(price * 2.2, 2)
                horizon_str = Horizon.POSITIONAL.value

            adtv = float(row.get("adtv_20") or row.get("turnover") or 0.0)
            n_trades = int(row.get("n_trades") or 0)
            listed = int(row.get("bars_seen") or risk_cfg.min_listed_sessions)
            cand = Candidate(
                symbol=sym,
                industry=str(row.get("industry") or "Unclassified"),
                price=price,
                stop=stop,
                target=target,
                adtv_rupees=adtv,
                n_trades=n_trades,
                listed_sessions=listed,
                series=str(row.get("series") or "EQ"),
            )
            sym_risk = float(
                (mgmt_risks or {}).get(sym, {}).get("mgmt_risk_score", 0.0)
                if isinstance((mgmt_risks or {}).get(sym), Mapping)
                else 0.0
            )
            dec = _evaluate_entry_by_mode(
                growing_pf,
                cand,
                risk_mode=spec.risk_mode,
                regime=regime,
                breadth_above_sma50=breadth_50,
                risk_cfg=risk_cfg,
                tiered_cfg=tiered_cfg,
                horizon=horizon_str,
                mgmt_risk_score=sym_risk,
            )
            if not dec.allowed or dec.qty <= 0:
                continue

            entry_cost = compute_costs(dec.notional, 0.0, ProductType.DELIVERY).total
            if cash < dec.notional + entry_cost:
                continue

            cash -= dec.notional + entry_cost
            new_pos = Position(
                symbol=sym,
                industry=cand.industry,
                qty=dec.qty,
                entry=price,
                last=price,
                stop=stop,
                opened=d,
                target=target,
                horizon=horizon_str,
                sleeve=Sleeve.MOMENTUM_BREAKOUT.value,
            )
            surviving.append(new_pos)
            held_syms.add(sym)
            entered_count += 1

            new_deployed = round(sum(p.last * p.qty for p in surviving), 2)
            new_eq = round(cash + new_deployed, 2)
            growing_pf = Portfolio(
                equity=new_eq,
                cash=round(cash, 2),
                positions=tuple(surviving),
                watermark=max(growing_pf.watermark, new_eq),
            )
            pos_rows.append({
                "as_of": as_of.ts,
                "strategy_id": spec.strategy_id,
                "arm": spec.arm.value,
                "symbol": sym,
                "industry": cand.industry,
                "qty": dec.qty,
                "entry": price,
                "last": price,
                "stop": stop,
                "target": target,
                "opened": d,
                "horizon": horizon_str,
                "sleeve": Sleeve.MOMENTUM_BREAKOUT.value,
                "status": "OPEN",
                "pnl": 0.0,
            })

    # 3. Persist ONLY to ev.strategy_positions and ev.strategy_equity_daily
    if pos_rows:
        pos_df = pl.DataFrame(pos_rows, schema=_STRATEGY_POSITIONS_SCHEMA)
        ch.insert_df("ev.strategy_positions", pos_df)

    deployed = round(sum(p.last * p.qty for p in surviving), 2)
    equity = round(cash + deployed, 2)
    watermark = round(max(pf.watermark, equity), 2)
    drawdown = round((watermark - equity) / watermark, 4) if watermark > 0 else 0.0
    heat = sum(max(0.0, (p.last - p.stop) * p.qty) for p in surviving)
    heat_pct = round(heat / equity, 4) if equity > 0 else 0.0

    eq_row = pl.DataFrame(
        [{
            "d": d,
            "strategy_id": spec.strategy_id,
            "arm": spec.arm.value,
            "is_champion": 0,
            "equity": equity,
            "cash": round(cash, 2),
            "deployed": deployed,
            "heat_pct": heat_pct,
            "drawdown": drawdown,
            "watermark": watermark,
        }],
        schema=_STRATEGY_EQUITY_SCHEMA,
    )
    ch.insert_df("ev.strategy_equity_daily", eq_row)

    return {
        "strategy_id": spec.strategy_id,
        "arm": spec.arm.value,
        "risk_mode": spec.risk_mode,
        "status": "OK",
        "equity": equity,
        "cash": round(cash, 2),
        "open_positions": len(surviving),
        "entered": entered_count,
        "exited": exited_count,
    }


def run_parallel_research_strategies(
    ch: GuardedClient,
    panel: pl.DataFrame,
    bars: pl.DataFrame,
    members: pl.DataFrame,
    *,
    d: date,
    as_of: AsOf,
    index_regime: pl.DataFrame | None = None,
    mgmt_risks: Mapping[str, Mapping[str, Any]] | None = None,
    registry_path: Path = STRATEGIES_PATH,
) -> list[dict[str, Any]]:
    """Run all enabled RESEARCH strategies on shared PIT inputs with per-strategy isolation.

    An error in one challenger is captured in its result entry (`status: "ERROR"`) and
    never aborts sibling challengers or the live run.
    """
    specs = load_strategy_registry(registry_path)
    challengers = research_strategies(specs)
    results: list[dict[str, Any]] = []
    for spec in challengers:
        try:
            res = step_research_strategy(
                ch,
                spec,
                panel,
                bars,
                members,
                d=d,
                as_of=as_of,
                index_regime=index_regime,
                mgmt_risks=mgmt_risks,
            )
            results.append(res)
        except Exception as exc:
            log.exception("research strategy %s failed on %s: %s", spec.strategy_id, d, exc)
            results.append({
                "strategy_id": spec.strategy_id,
                "arm": spec.arm.value,
                "risk_mode": spec.risk_mode,
                "status": "ERROR",
                "error": str(exc),
            })
    return results


def _benchmark_return_over_dates(
    bench_df: pl.DataFrame,
    start_d: date,
    end_d: date,
) -> tuple[float | None, bool]:
    """Compute Nifty 500 return from `md.benchmark_1d` over `[start_d, end_d]`.

    Returns `(return_fraction, has_prior_anchor)`.
    """
    if bench_df.is_empty():
        return None, False
    df = bench_df
    if df.schema.get("d") == pl.Utf8:
        df = df.with_columns(pl.col("d").str.to_date())
    if "knowledge_time" in df.columns:
        df = df.sort("knowledge_time").unique(subset=["d"], keep="last")
    else:
        df = df.unique(subset=["d"], keep="last")
    df = df.sort("d")

    before = df.filter(pl.col("d") < start_d).tail(1)
    has_prior = not before.is_empty()
    first = before if has_prior else df.filter(pl.col("d") >= start_d).head(1)
    last = df.filter(pl.col("d") <= end_d).tail(1)
    if first.is_empty() or last.is_empty():
        return None, False
    c0 = float(first["close"][0] or 0.0)
    c1 = float(last["close"][0] or 0.0)
    if c0 <= 0.0 or c1 <= 0.0:
        return None, False
    return (c1 / c0) - 1.0, has_prior


def _curve_return(
    curve: pl.DataFrame,
    *,
    has_prior_anchor: bool,
    initial_equity: float = 500_000.0,
) -> float:
    if curve.is_empty():
        return 0.0
    final_eq = float(curve["equity"][-1])
    base_eq = initial_equity if has_prior_anchor else float(curve["equity"][0])
    if base_eq <= 0.0:
        base_eq = initial_equity
    return (final_eq / base_eq) - 1.0 if base_eq > 0.0 else 0.0


def evaluate_promotion_gates(
    ch: GuardedClient,
    as_of: AsOf,
    *,
    min_n_eff: float = 30.0,
    registry_path: Path = STRATEGIES_PATH,
    initial_equity: float = 500_000.0,
) -> list[dict[str, Any]]:
    """Evaluate every RESEARCH strategy against Champion, V1_FROZEN_CONTROL, and Nifty 500.

    All PIT reads (`ev.outcomes`, `md.benchmark_1d`) go through `ch.query_pit(..., as_of)`.
    A strategy is `eligible_for_promotion=True` only when:
      1. `n_eff >= min_n_eff` (independent outcomes after interval-concurrency weighting)
      2. `excess_vs_nifty500 > 0`
      3. `dsr >= 0.50` (and `dsr > 0`)
      4. Beats `V1_FROZEN_CONTROL` and Champion whenever their equity curves exist.
    """
    specs = load_strategy_registry(registry_path)
    champ = champion_strategy(specs)
    research = research_strategies(specs)
    non_random_specs = [s for s in specs if s.enabled and s.arm != Arm.RANDOM]
    n_trials = max(1, len(non_random_specs))

    try:
        eq_all = ch.query_df(
            "SELECT d, strategy_id, arm, is_champion, equity, cash, deployed, "
            "heat_pct, drawdown, watermark "
            "FROM ev.strategy_equity_daily ORDER BY strategy_id, d ASC"
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not query ev.strategy_equity_daily: %s", exc)
        eq_all = pl.DataFrame()

    if not eq_all.is_empty() and eq_all.schema.get("d") == pl.Utf8:
        eq_all = eq_all.with_columns(pl.col("d").str.to_date())

    try:
        outcomes_all = ch.query_pit(
            "ev.outcomes",
            as_of,
            columns=(
                "rec_id, symbol, arm, horizon, entry_date, entry_price, "
                "exit_date, exit_price, r_multiple, pnl_rupees, uniqueness_w, knowledge_time"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not query PIT ev.outcomes: %s", exc)
        outcomes_all = pl.DataFrame()

    try:
        strat_pos_all = ch.query_df(
            "SELECT as_of, strategy_id, arm, symbol, qty, entry, last, stop, opened, horizon, status, pnl "
            "FROM ev.strategy_positions"
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not query ev.strategy_positions: %s", exc)
        strat_pos_all = pl.DataFrame()

    try:
        bench_all = ch.query_pit(
            "md.benchmark_1d",
            as_of,
            columns="d, index_id, close, ret_1d, knowledge_time",
            where="index_id = 'NIFTY500'",
            order_by="d ASC",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not query PIT md.benchmark_1d: %s", exc)
        bench_all = pl.DataFrame()

    def _curve_for(strategy_id: str, fallback_arm: str | None = None) -> pl.DataFrame:
        if not eq_all.is_empty() and "strategy_id" in eq_all.columns:
            sub = eq_all.filter(pl.col("strategy_id") == strategy_id).unique(subset=["d"], keep="last").sort("d")
            if not sub.is_empty():
                return sub
        if fallback_arm:
            try:
                live_eq = ch.query_df(
                    "SELECT d, arm, equity, cash, deployed, heat_pct, drawdown, watermark "
                    f"FROM ev.equity_daily WHERE arm = '{_escape_sql(fallback_arm)}' ORDER BY d ASC"
                )
                if not live_eq.is_empty():
                    if live_eq.schema.get("d") == pl.Utf8:
                        live_eq = live_eq.with_columns(pl.col("d").str.to_date())
                    if "arm" in live_eq.columns:
                        live_eq = live_eq.filter(pl.col("arm") == fallback_arm)
                    return live_eq.unique(subset=["d"], keep="last").sort("d")
            except Exception:  # noqa: BLE001
                pass
        return pl.DataFrame()

    def _outcomes_for(spec: StrategySpec) -> pl.DataFrame:
        if not outcomes_all.is_empty():
            if "strategy_id" in outcomes_all.columns:
                sub = outcomes_all.filter(pl.col("strategy_id") == spec.strategy_id)
                if not sub.is_empty():
                    return sub
            if "rec_id" in outcomes_all.columns:
                pref = f"{spec.strategy_id}-"
                pref_colon = f"{spec.strategy_id}:"
                sub = outcomes_all.filter(
                    pl.col("rec_id").str.starts_with(pref) | pl.col("rec_id").str.starts_with(pref_colon)
                )
                if not sub.is_empty():
                    return sub
            if "arm" in outcomes_all.columns:
                sub = outcomes_all.filter(pl.col("arm") == spec.arm.value)
                if not sub.is_empty():
                    return sub
        if not strat_pos_all.is_empty() and "strategy_id" in strat_pos_all.columns:
            sp = strat_pos_all.filter(pl.col("strategy_id") == spec.strategy_id)
            if not sp.is_empty():
                sp = (
                    sp.sort("as_of")
                    .unique(subset=["symbol", "opened"], keep="last")
                    .filter(pl.col("status") == "CLOSED")
                )
                if not sp.is_empty():
                    synth_rows = []
                    for r in sp.to_dicts():
                        ep = float(r.get("entry") or 0.0)
                        xp = float(r.get("last") or 0.0)
                        stp = float(r.get("stop") or 0.0)
                        risk_u = (ep - stp) if ep > stp else (ep * 0.075)
                        r_mult = ((xp - ep) / risk_u) if risk_u > 0 else 0.0
                        opened_val = _as_date(r["opened"])
                        exit_val = _as_date(r["as_of"])
                        if exit_val <= as_of.d:
                            synth_rows.append({
                                "rec_id": f"{spec.strategy_id}-{r['symbol']}-{opened_val}",
                                "symbol": str(r["symbol"]),
                                "arm": spec.arm.value,
                                "horizon": str(r.get("horizon") or "SWING"),
                                "entry_date": opened_val,
                                "entry_price": ep,
                                "exit_date": exit_val,
                                "exit_price": xp,
                                "r_multiple": round(r_mult, 4),
                                "pnl_rupees": float(r.get("pnl") or 0.0),
                                "uniqueness_w": 1.0,
                                "stated_conf": 0.5,
                            })
                    if synth_rows:
                        return pl.DataFrame(synth_rows)
        return pl.DataFrame()

    champ_curve = _curve_for(champ.strategy_id, fallback_arm=champ.arm.value)
    ctrl_spec = next((s for s in specs if s.strategy_id == "V1_FROZEN_CONTROL"), None)
    ctrl_curve = _curve_for("V1_FROZEN_CONTROL", fallback_arm="FROZEN_CONTROL") if ctrl_spec else pl.DataFrame()

    trial_daily_srs: list[float] = []
    for sp_spec in non_random_specs:
        sp_curve = _curve_for(
            sp_spec.strategy_id,
            fallback_arm=(
                sp_spec.arm.value
                if sp_spec.strategy_id in (champ.strategy_id, "V1_FROZEN_CONTROL")
                else None
            ),
        )
        if not sp_curve.is_empty() and sp_curve.height >= 10:
            sp_st = compute_backtest_stats(
                sp_curve.to_dicts(), [], n_trials=1, initial_equity=initial_equity
            )
            if math.isfinite(sp_st.sharpe_annualised):
                trial_daily_srs.append(sp_st.sharpe_annualised / math.sqrt(252.0))
    emp_trial_std_sr: float | None = None
    if len(trial_daily_srs) >= 2:
        mean_sr = sum(trial_daily_srs) / len(trial_daily_srs)
        var_sr = sum((x - mean_sr) ** 2 for x in trial_daily_srs) / (len(trial_daily_srs) - 1)
        if var_sr > 0:
            emp_trial_std_sr = min(0.05, math.sqrt(var_sr))

    def _window_curve_return(
        ref_curve: pl.DataFrame, start_d: date, end_d: date, fallback_has_prior: bool
    ) -> float | None:
        if ref_curve.is_empty():
            return None
        sub = ref_curve.filter((pl.col("d") >= start_d) & (pl.col("d") <= end_d))
        if sub.is_empty():
            return None
        prior = ref_curve.filter(pl.col("d") < start_d).tail(1)
        if not prior.is_empty():
            base_eq = float(prior["equity"][0] or 0.0)
            end_eq = float(sub["equity"][-1] or 0.0)
            return ((end_eq / base_eq) - 1.0) if base_eq > 0.0 else 0.0
        return _curve_return(sub, has_prior_anchor=fallback_has_prior, initial_equity=initial_equity)

    reports: list[dict[str, Any]] = []
    for spec in research:
        curve = _curve_for(spec.strategy_id)
        strat_outcomes = _outcomes_for(spec)
        ind_summary = summarize_independent_outcomes(strat_outcomes)
        n_eff = float(ind_summary["n_eff"] or 0.0)

        curve_dicts = curve.to_dicts() if not curve.is_empty() else []
        outcome_dicts = strat_outcomes.to_dicts() if not strat_outcomes.is_empty() else []
        stats = compute_backtest_stats(
            curve_dicts,
            outcome_dicts,
            n_trials=n_trials,
            initial_equity=initial_equity,
            trial_std_sr=emp_trial_std_sr,
        )

        bench_ret: float | None = None
        has_prior = False
        strat_ret = stats.total_return_pct
        excess_nifty: float | None = None
        excess_ctrl: float | None = None
        excess_champ: float | None = None

        if not curve.is_empty():
            start_d = _as_date(curve["d"][0])
            end_d = _as_date(curve["d"][-1])
            bench_ret, has_prior = _benchmark_return_over_dates(bench_all, start_d, end_d)
            strat_ret = _curve_return(curve, has_prior_anchor=has_prior, initial_equity=initial_equity)
            if bench_ret is not None:
                excess_nifty = round(strat_ret - bench_ret, 6)

            ctrl_ret = _window_curve_return(ctrl_curve, start_d, end_d, has_prior)
            if ctrl_ret is not None:
                excess_ctrl = round(strat_ret - ctrl_ret, 6)

            champ_ret = _window_curve_return(champ_curve, start_d, end_d, has_prior)
            if champ_ret is not None:
                excess_champ = round(strat_ret - champ_ret, 6)

        reasons: list[str] = []
        if n_eff < min_n_eff:
            reasons.append(f"n_eff {n_eff:.1f} < {min_n_eff:.1f}")
        if excess_nifty is None or excess_nifty <= 0.0:
            reasons.append("excess_vs_nifty500 <= 0" if excess_nifty is not None else "missing_benchmark")
        if stats.dsr <= 0.0 or stats.dsr < 0.50:
            reasons.append(f"dsr {stats.dsr:.4f} below promotion threshold")
        if stats.sharpe_annualised <= 0.0:
            reasons.append(f"sharpe {stats.sharpe_annualised:.4f} <= 0")
        if excess_ctrl is not None and excess_ctrl <= 0.0:
            reasons.append(f"excess_vs_control {excess_ctrl:.4f} <= 0")
        if excess_champ is not None and excess_champ <= 0.0:
            reasons.append(f"excess_vs_champion {excess_champ:.4f} <= 0")

        reports.append({
            "strategy_id": spec.strategy_id,
            "arm": spec.arm.value,
            "role": spec.role,
            "n_sessions": int(stats.n_sessions),
            "n_trades": int(stats.n_trades),
            "n_eff": n_eff,
            "total_return": round(strat_ret, 6),
            "sharpe": float(stats.sharpe_annualised),
            "dsr": float(stats.dsr),
            "bench_return": round(bench_ret, 6) if bench_ret is not None else None,
            "excess_vs_nifty500": excess_nifty,
            "excess_vs_control": excess_ctrl,
            "excess_vs_champion": excess_champ,
            "eligible_for_promotion": len(reasons) == 0,
            "reasons": reasons,
        })

    return reports
