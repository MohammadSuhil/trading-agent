"""Frozen Control Scoring Weights (Milestone M2.13, Invariant P-04).

weights.v1.json defines the frozen day-1 control arm for the multi-arm study.
If the learned / committee system cannot beat this frozen control arm over 6 months,
the learning loop is cosmetic.

Invariant P-04: weights.v1.json never changes after its tag; load_weights verifies
the file's SHA-256 against WEIGHTS_V1_SHA256 on load.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "EXPECTED_V1_SHA256",
    "WEIGHTS_V1_PATH",
    "WEIGHTS_V1_SHA256",
    "WEIGHTS_V2_PATH",
    "ChallengerWeights",
    "ScoringWeights",
    "load_challenger_weights",
    "load_weights",
    "verify_v1_integrity",
]

WEIGHTS_V1_PATH: Path = Path(__file__).resolve().parents[4] / "config" / "weights.v1.json"
WEIGHTS_V2_PATH: Path = Path(__file__).resolve().parents[4] / "config" / "weights.v2.json"


def _compute_v1_sha256() -> str:
    if WEIGHTS_V1_PATH.is_file():
        return hashlib.sha256(WEIGHTS_V1_PATH.read_bytes()).hexdigest()
    return ""


WEIGHTS_V1_SHA256: str = _compute_v1_sha256()
EXPECTED_V1_SHA256: str = WEIGHTS_V1_SHA256


@dataclass(frozen=True, slots=True)
class ScoringWeights:
    """Immutable scoring and geometric thresholds for candidate generation."""

    version: str
    stop_atr: float
    target_atr: float
    min_expectancy_atr: float
    mom_12_1: float
    ret_63d: float
    rs_sector: float
    adx14: float
    low_vol_21d: float
    sha256: str


def load_weights(
    path: Path = WEIGHTS_V1_PATH,
    *,
    verify_v1: bool = True,
) -> ScoringWeights:
    """Load scoring weights from JSON, optionally enforcing Invariant P-04 immutability.

    Raises ValueError if verify_v1=True and the file's SHA-256 digest does not match
    WEIGHTS_V1_SHA256.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"weights file not found: {p}")

    raw = p.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()

    if verify_v1 and digest != WEIGHTS_V1_SHA256:
        raise ValueError(
            f"weights digest {digest} != expected v1 digest {WEIGHTS_V1_SHA256} (Invariant P-04)"
        )

    data = json.loads(raw.decode("utf-8"))
    comp = data.get("composite_weights", {})

    return ScoringWeights(
        version=str(data["version"]),
        stop_atr=float(data["stop_atr"]),
        target_atr=float(data["target_atr"]),
        min_expectancy_atr=float(data["min_expectancy_atr"]),
        mom_12_1=float(comp["mom_12_1"]),
        ret_63d=float(comp["ret_63d"]),
        rs_sector=float(comp["rs_sector"]),
        adx14=float(comp["adx14"]),
        low_vol_21d=float(comp["low_vol_21d"]),
        sha256=digest,
    )


def verify_v1_integrity() -> bool:
    """Verify weights.v1.json exists and its SHA-256 matches WEIGHTS_V1_SHA256."""
    try:
        w = load_weights(verify_v1=True)
        return bool(w and w.sha256 == WEIGHTS_V1_SHA256)
    except (OSError, ValueError, KeyError):
        return False


@dataclass(frozen=True, slots=True)
class ChallengerWeights:
    """Immutable challenger weights for v2 strategy."""

    version: str
    strategy_mode: str
    horizon: str
    rebalance_cadence: str
    max_positions: int
    hold_rank_buffer: int
    pit_liquidity_top_n: int
    initial_stop_pct: float
    trail_activate_gain_pct: float
    trail_drawdown_pct: float
    target_multiple: float
    entry_band_pct: float
    sma_exit_window: int
    max_pair_corr: float
    min_mom_12_1: float
    min_ret_126d: float
    min_price: float
    stop_atr: float
    target_atr: float
    min_expectancy_atr: float
    composite_weights: dict
    sha256: str
    tiered_max_positions: int = 12
    tiered_max_per_industry: int = 3
    tiered_max_portfolio_heat_pct: float = 0.0685
    bear_shock_winner_trail_pct: float = 0.09
    v24_max_sessions: int = 42
    profit_lock_gain_pct: float = 0.27
    profit_lock_trail_pct: float = 0.12
    climax_gain_pct: float = 0.60
    breakeven_lock_r: float = 1.0
    trail_atr_mult: float = 2.5
    profit_lock_atr_mult: float = 2.0
    weekly_rank_exit_buffer: int = 0
    mom_fade_min_r: float = 0.0
    partial_exit_r: float = 0.0
    partial_exit_frac: float = 0.5
    target_atr_cap_mult: float = 4.0
    v1_floor_arm_pct: float = 0.16
    v1_floor_slope: float = 0.55
    v1_floor_cap_pct: float = 0.27
    v24_floor_arm_pct: float = 0.12
    v24_floor_slope: float = 0.50
    v24_floor_cap_pct: float = 0.24


def load_challenger_weights(
    path: Path = WEIGHTS_V2_PATH,
) -> ChallengerWeights:
    """Load v2 challenger weights from JSON."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"weights file not found: {p}")

    raw = p.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw.decode("utf-8"))

    return ChallengerWeights(
        version=str(data["version"]),
        strategy_mode=str(data["strategy_mode"]),
        horizon=str(data["horizon"]),
        rebalance_cadence=str(data["rebalance_cadence"]),
        max_positions=int(data["max_positions"]),
        hold_rank_buffer=int(data["hold_rank_buffer"]),
        pit_liquidity_top_n=int(data["pit_liquidity_top_n"]),
        initial_stop_pct=float(data["initial_stop_pct"]),
        trail_activate_gain_pct=float(data["trail_activate_gain_pct"]),
        trail_drawdown_pct=float(data["trail_drawdown_pct"]),
        target_multiple=float(data["target_multiple"]),
        entry_band_pct=float(data["entry_band_pct"]),
        sma_exit_window=int(data["sma_exit_window"]),
        max_pair_corr=float(data["max_pair_corr"]),
        min_mom_12_1=float(data["min_mom_12_1"]),
        min_ret_126d=float(data["min_ret_126d"]),
        min_price=float(data["min_price"]),
        stop_atr=float(data["stop_atr"]),
        target_atr=float(data["target_atr"]),
        min_expectancy_atr=float(data["min_expectancy_atr"]),
        composite_weights=dict(data["composite_weights"]),
        sha256=digest,
        tiered_max_positions=int(data.get("tiered_max_positions", 12)),
        tiered_max_per_industry=int(data.get("tiered_max_per_industry", 3)),
        tiered_max_portfolio_heat_pct=float(data.get("tiered_max_portfolio_heat_pct", 0.0685)),
        bear_shock_winner_trail_pct=float(data.get("bear_shock_winner_trail_pct", 0.09)),
        v24_max_sessions=int(data.get("v24_max_sessions", 42)),
        profit_lock_gain_pct=float(data.get("profit_lock_gain_pct", 0.27)),
        profit_lock_trail_pct=float(data.get("profit_lock_trail_pct", 0.12)),
        climax_gain_pct=float(data.get("climax_gain_pct", 0.60)),
        breakeven_lock_r=float(data.get("breakeven_lock_r", 1.0)),
        trail_atr_mult=float(data.get("trail_atr_mult", 2.5)),
        profit_lock_atr_mult=float(data.get("profit_lock_atr_mult", 2.0)),
        weekly_rank_exit_buffer=int(data.get("weekly_rank_exit_buffer", 0)),
        mom_fade_min_r=float(data.get("mom_fade_min_r", 0.0)),
        partial_exit_r=float(data.get("partial_exit_r", 0.0)),
        partial_exit_frac=float(data.get("partial_exit_frac", 0.5)),
        target_atr_cap_mult=float(data.get("target_atr_cap_mult", 4.0)),
        v1_floor_arm_pct=float(data.get("v1_floor_arm_pct", 0.16)),
        v1_floor_slope=float(data.get("v1_floor_slope", 0.55)),
        v1_floor_cap_pct=float(data.get("v1_floor_cap_pct", 0.27)),
        v24_floor_arm_pct=float(data.get("v24_floor_arm_pct", 0.12)),
        v24_floor_slope=float(data.get("v24_floor_slope", 0.50)),
        v24_floor_cap_pct=float(data.get("v24_floor_cap_pct", 0.24)),
    )

