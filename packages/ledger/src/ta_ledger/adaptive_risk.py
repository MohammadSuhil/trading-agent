"""Institutional Two-Layer Adaptive Risk Engine (Layer A rails + Layer B sizing).

Layer A (Survival Rails) enforces non-negotiable hard limits on cash, gross
exposure, daily loss circuit breakers, overnight gap stress, drawdown halt,
liquidity, sector concentration, and per-trade risk bands.

Layer B (Adaptive Sizing) continuously modulates risk within Layer A rails via:
  1. CPPI drawdown throttle (`cppi_drawdown_scalar`)
  2. RiskMetrics EWMA volatility targeting (`ewma_vol_scalar`)
  3. Ledoit-Wolf shrunk covariance marginal risk (`ledoit_wolf_marginal_risk_scalar`)
  4. Warm-up shrinkage fractional Kelly (`shrinkage_kelly_risk_pct`)
  5. Dynamic Positional / Swing sleeve budgets (`dynamic_sleeve_budgets`)

Pure functions, no I/O, matching `ta_ledger.risk` conventions.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from ta_core.enums import Regime, RuleAction

from ta_ledger.risk import (
    TIERED_DEFAULT,
    Candidate,
    Decision,
    Portfolio,
    Position,
    TieredRiskConfig,
    _reject,
)

__all__ = [
    "ADAPTIVE_DEFAULT",
    "AdaptiveRiskConfig",
    "cppi_drawdown_scalar",
    "daily_circuit_breaker_state",
    "dynamic_sleeve_budgets",
    "evaluate_adaptive_entry",
    "ewma_vol_scalar",
    "ledoit_wolf_marginal_risk_scalar",
    "overnight_gap_stress_pct",
    "shrinkage_kelly_risk_pct",
]


@dataclass(frozen=True, slots=True)
class AdaptiveRiskConfig:
    """Two-layer adaptive risk parameters: Layer A hard rails + Layer B modulators."""

    # --- Layer A: Survival Rails
    cash_floor_pct: float = 0.06
    max_gross_pct: float = 0.94
    max_daily_loss_freeze_pct: float = 0.020
    max_daily_loss_tighten_pct: float = 0.035
    max_gap_stress_pct: float = 0.080
    gap_shock_pct: float = 0.080
    dd_halt_pct: float = 0.15
    risk_per_trade_min_pct: float = 0.0035
    risk_per_trade_max_pct: float = 0.0100
    base_risk_per_trade_pct: float = 0.0075
    max_notional_pct: float = 0.145
    min_notional: float = 20_000.0
    max_portfolio_heat_pct: float = 0.0685
    max_industry_names: int = 3
    max_industry_heat_pct: float = 0.030
    max_industry_pct: float = 0.25
    max_pct_of_adtv: float = 0.005
    min_adtv_rupees: float = 5e7
    min_trades_per_day: int = 3_000
    min_price: float = 30.0
    min_listed_sessions: int = 150
    max_positions: int = 12

    # --- Layer B: Adaptive Parameters
    target_annual_vol: float = 0.14
    ewma_lambda: float = 0.94
    lw_shrinkage: float = 0.25
    kelly_fraction: float = 0.25
    kelly_warm_n_eff: float = 60.0
    pos_equity_bounds: tuple[float, float] = (0.35, 0.68)
    swing_equity_bounds: tuple[float, float] = (0.26, 0.59)


ADAPTIVE_DEFAULT = AdaptiveRiskConfig()

_TRADING_DAYS_PER_YEAR = 252.0
_VOL_SCALAR_MIN = 0.40
_VOL_SCALAR_MAX = 1.25
_LW_SCALAR_MIN = 0.40
_LW_SCALAR_MAX = 1.00
_MGMT_RISK_REJECT_THRESHOLD = 0.70


def _ewma_annual_vol(index_returns: Sequence[float], lam: float = 0.94) -> float | None:
    """Return annualized EWMA volatility, or None when fewer than 2 returns exist."""
    if len(index_returns) < 2:
        return None
    eff_lam = lam if 0.0 < lam < 1.0 else 0.94
    var = float(index_returns[0]) ** 2
    for r in index_returns:
        rf = float(r)
        if math.isfinite(rf):
            var = eff_lam * var + (1.0 - eff_lam) * (rf * rf)
    return math.sqrt(max(0.0, var) * _TRADING_DAYS_PER_YEAR)


def cppi_drawdown_scalar(drawdown_pct: float, dd_halt_pct: float = 0.15) -> float:
    """Continuous CPPI cushion multiplier in [0.0, 1.0], halting at `dd_halt_pct`.

    >>> cppi_drawdown_scalar(0.0)
    1.0
    >>> cppi_drawdown_scalar(0.075)
    0.5
    >>> cppi_drawdown_scalar(0.15)
    0.0
    >>> cppi_drawdown_scalar(0.22)
    0.0
    """
    if dd_halt_pct <= 0.0:
        return 0.0
    dd = max(0.0, drawdown_pct)
    if dd >= dd_halt_pct:
        return 0.0
    return max(0.0, min(1.0, 1.0 - dd / dd_halt_pct))


def ewma_vol_scalar(
    index_returns: Sequence[float],
    target_annual_vol: float = 0.14,
    lam: float = 0.94,
) -> float:
    """RiskMetrics EWMA volatility-targeting multiplier bounded to [0.40, 1.25].

    Returns 1.0 when fewer than 2 observations are supplied.

    >>> ewma_vol_scalar(())
    1.0
    >>> import math
    >>> daily_14 = 0.14 / math.sqrt(252.0)
    >>> round(ewma_vol_scalar([daily_14] * 30, target_annual_vol=0.14), 4)
    1.0
    >>> round(ewma_vol_scalar([2.0 * daily_14] * 30, target_annual_vol=0.14), 4)
    0.5
    >>> ewma_vol_scalar([5.0 * daily_14] * 30, target_annual_vol=0.14)
    0.4
    """
    if target_annual_vol <= 0.0:
        return 1.0
    ann_vol = _ewma_annual_vol(index_returns, lam=lam)
    if ann_vol is None:
        return 1.0
    if ann_vol <= 1e-9:
        return _VOL_SCALAR_MAX
    return max(_VOL_SCALAR_MIN, min(_VOL_SCALAR_MAX, target_annual_vol / ann_vol))


def ledoit_wolf_marginal_risk_scalar(
    held_returns_matrix: np.ndarray,
    cand_returns: np.ndarray,
    weights: np.ndarray,
    *,
    shrinkage: float = 0.25,
) -> float:
    """Marginal risk contribution scalar in [0.40, 1.00] using shrunk covariance.

    Shrinks the sample covariance matrix toward its diagonal variance matrix
    `(1 - alpha) * S + alpha * diag(S)` and scales size down smoothly as the
    candidate's marginal contribution ratio `Cov(r_cand, r_port) / Var(r_port)`
    rises from 0.0 toward 1.0.

    >>> import numpy as np
    >>> ledoit_wolf_marginal_risk_scalar(np.empty((0, 0)), np.array([0.01, -0.01]), np.array([]))
    1.0
    >>> rng = np.random.default_rng(7)
    >>> h = np.array([[0.01, -0.01], [-0.01, 0.01], [0.02, -0.02], [-0.02, 0.02]])
    >>> c = np.array([0.01, 0.01, -0.01, -0.01])
    >>> ledoit_wolf_marginal_risk_scalar(h, c, np.array([0.5, 0.5]))
    1.0
    >>> same = np.array([[0.01], [-0.02], [0.015], [-0.005], [0.02]])
    >>> round(ledoit_wolf_marginal_risk_scalar(same, same[:, 0], np.array([1.0]), shrinkage=0.25), 4)
    0.55
    """
    held = np.asarray(held_returns_matrix, dtype=float)
    cand = np.asarray(cand_returns, dtype=float).ravel()
    w = np.asarray(weights, dtype=float).ravel()

    if held.ndim != 2 or held.shape[0] < 2 or held.shape[1] == 0:
        return _LW_SCALAR_MAX
    if cand.shape[0] != held.shape[0] or w.shape[0] != held.shape[1]:
        return _LW_SCALAR_MAX
    w_abs_sum = float(np.sum(np.abs(w)))
    if w_abs_sum <= 0.0:
        return _LW_SCALAR_MAX

    mat = np.column_stack([held, cand])
    valid_rows = np.all(np.isfinite(mat), axis=1)
    mat = mat[valid_rows]
    if mat.shape[0] < 2:
        return _LW_SCALAR_MAX

    k = held.shape[1]
    w_norm = w / w_abs_sum
    sample_cov = np.cov(mat, rowvar=False, ddof=1)
    alpha = max(0.0, min(1.0, float(shrinkage)))
    diag_cov = np.diag(np.diag(sample_cov))
    sigma = (1.0 - alpha) * sample_cov + alpha * diag_cov

    port_var = float(w_norm @ sigma[:k, :k] @ w_norm)
    if port_var <= 1e-12:
        return _LW_SCALAR_MAX
    cov_cand_port = float(sigma[k, :k] @ w_norm)
    mcr_ratio = cov_cand_port / port_var
    if mcr_ratio <= 0.0:
        return _LW_SCALAR_MAX
    clamped = min(1.0, mcr_ratio)
    return max(_LW_SCALAR_MIN, min(_LW_SCALAR_MAX, 1.0 - (_LW_SCALAR_MAX - _LW_SCALAR_MIN) * clamped))


def overnight_gap_stress_pct(
    pf: Portfolio,
    cand_notional: float,
    cand_stop_dist_pct: float,
    cand_beta: float = 1.0,
    shock_pct: float = 0.08,
) -> float:
    """Simultaneous overnight gap stress loss of book + candidate as fraction of equity.

    Resting stop orders do not protect against overnight gap opens, so each open
    position contributes `max(notional * shock_pct, risk_rupees)` and the new
    candidate contributes `cand_notional * max(shock_pct * max(0, cand_beta), cand_stop_dist_pct)`.

    >>> pf = Portfolio(equity=500_000.0, cash=500_000.0, watermark=500_000.0)
    >>> round(overnight_gap_stress_pct(pf, 50_000.0, 0.05, cand_beta=1.0, shock_pct=0.08), 4)
    0.008
    """
    if pf.equity <= 0.0:
        return 1.0
    held_loss = sum(max(p.notional * shock_pct, p.risk_rupees) for p in pf.positions)
    cand_unit_loss = max(shock_pct * max(0.0, cand_beta), max(0.0, cand_stop_dist_pct))
    cand_loss = max(0.0, cand_notional) * cand_unit_loss
    return (held_loss + cand_loss) / pf.equity


def shrinkage_kelly_risk_pct(
    *,
    calibrated_p: float,
    payoff_ratio: float,
    n_eff: float,
    vol_scalar: float,
    dd_scalar: float,
    cfg: AdaptiveRiskConfig = ADAPTIVE_DEFAULT,
) -> float:
    """Empirical-Bayes shrinkage fractional Kelly risk per trade within Layer A rails.

    Blends from `cfg.base_risk_per_trade_pct` at `n_eff == 0` toward quarter-Kelly
    as `n_eff` approaches `cfg.kelly_warm_n_eff`, scales by `vol_scalar * dd_scalar`,
    and clamps active trades to `[cfg.risk_per_trade_min_pct, cfg.risk_per_trade_max_pct]`.

    >>> round(shrinkage_kelly_risk_pct(
    ...     calibrated_p=0.0, payoff_ratio=2.0, n_eff=0.0, vol_scalar=1.0, dd_scalar=1.0
    ... ), 6)
    0.0075
    >>> shrinkage_kelly_risk_pct(
    ...     calibrated_p=0.45, payoff_ratio=2.0, n_eff=60.0, vol_scalar=1.0, dd_scalar=0.0
    ... )
    0.0
    >>> round(shrinkage_kelly_risk_pct(
    ...     calibrated_p=0.35, payoff_ratio=2.0, n_eff=60.0, vol_scalar=1.0, dd_scalar=1.0
    ... ), 6)
    0.00625
    >>> shrinkage_kelly_risk_pct(
    ...     calibrated_p=0.50, payoff_ratio=2.0, n_eff=100.0, vol_scalar=1.0, dd_scalar=1.0
    ... )
    0.01
    """
    if dd_scalar <= 0.0 or vol_scalar <= 0.0:
        return 0.0

    if payoff_ratio > 0.0 and calibrated_p > 0.0:
        full_kelly = calibrated_p - (1.0 - calibrated_p) / payoff_ratio
        kelly_risk = max(0.0, cfg.kelly_fraction * full_kelly)
    else:
        kelly_risk = 0.0

    warm = cfg.kelly_warm_n_eff
    w_kelly = max(0.0, min(1.0, n_eff / warm)) if warm > 0.0 and n_eff > 0.0 else 0.0
    blended = (1.0 - w_kelly) * cfg.base_risk_per_trade_pct + w_kelly * kelly_risk
    if blended <= 0.0:
        return 0.0

    scaled = blended * vol_scalar * dd_scalar
    return max(cfg.risk_per_trade_min_pct, min(cfg.risk_per_trade_max_pct, scaled))


def dynamic_sleeve_budgets(
    *,
    regime: Regime,
    index_vol_annual: float,
    pos_expectancy_r: float = 0.0,
    swing_expectancy_r: float = 0.0,
    cfg: AdaptiveRiskConfig = ADAPTIVE_DEFAULT,
) -> dict[str, dict[str, float]]:
    """Allocate equity, slot, and heat caps dynamically across POSITIONAL and SWING.

    Strictly respects `cfg.pos_equity_bounds`, `cfg.swing_equity_bounds`, and total
    Layer A ceilings (`<= cfg.max_gross_pct`, `<= cfg.max_positions`, `<= cfg.max_portfolio_heat_pct`).

    >>> b = dynamic_sleeve_budgets(regime=Regime.TREND_UP, index_vol_annual=0.14)
    >>> round(b["POSITIONAL"]["equity_cap_pct"] + b["SWING"]["equity_cap_pct"], 4) <= 0.94
    True
    >>> b["POSITIONAL"]["slot_cap"] + b["SWING"]["slot_cap"] <= 12.0
    True
    >>> round(b["POSITIONAL"]["heat_cap_pct"] + b["SWING"]["heat_cap_pct"], 6) <= 0.0685
    True
    """
    pos_lo, pos_hi = cfg.pos_equity_bounds
    swing_lo, swing_hi = cfg.swing_equity_bounds
    min_total_eq = pos_lo + swing_lo

    if regime is Regime.TREND_UP:
        regime_eq, regime_slots, regime_heat, base_pos_share = (
            cfg.max_gross_pct,
            cfg.max_positions,
            cfg.max_portfolio_heat_pct,
            0.58,
        )
    elif regime is Regime.CHOP:
        regime_eq, regime_slots, regime_heat, base_pos_share = (
            min(0.88, cfg.max_gross_pct),
            min(12, cfg.max_positions),
            min(0.0620, cfg.max_portfolio_heat_pct),
            0.48,
        )
    elif regime is Regime.HIGH_VOL:
        regime_eq, regime_slots, regime_heat, base_pos_share = (
            min(0.74, cfg.max_gross_pct),
            min(9, cfg.max_positions),
            min(0.0520, cfg.max_portfolio_heat_pct),
            0.45,
        )
    else:  # TREND_DOWN or UNKNOWN
        regime_eq, regime_slots, regime_heat, base_pos_share = (
            min_total_eq,
            min(6, cfg.max_positions),
            min(0.0350, cfg.max_portfolio_heat_pct),
            0.55,
        )

    eff_vol = max(1e-6, index_vol_annual) if index_vol_annual > 0.0 else cfg.target_annual_vol
    vol_mult = min(1.0, cfg.target_annual_vol / eff_vol)

    total_eq = max(min_total_eq, min(cfg.max_gross_pct, regime_eq * (0.50 + 0.50 * vol_mult)))
    pos_weight = max(0.35, min(0.75, base_pos_share + 0.15 * math.tanh(pos_expectancy_r - swing_expectancy_r)))

    pos_eq = max(pos_lo, min(pos_hi, total_eq * pos_weight))
    swing_eq = max(swing_lo, min(swing_hi, total_eq - pos_eq))
    pos_eq = max(pos_lo, min(pos_hi, total_eq - swing_eq))
    # Final guard so floating arithmetic never nudges the sum past max_gross_pct
    if pos_eq + swing_eq > cfg.max_gross_pct:
        swing_eq = max(swing_lo, cfg.max_gross_pct - pos_eq)

    total_slots = max(4, min(cfg.max_positions, round(regime_slots * (0.60 + 0.40 * vol_mult))))
    pos_share_actual = pos_eq / (pos_eq + swing_eq)
    pos_slots = max(2, min(total_slots - 2, round(total_slots * pos_share_actual)))
    swing_slots = total_slots - pos_slots

    total_heat = min(cfg.max_portfolio_heat_pct, max(0.025, regime_heat * (0.60 + 0.40 * vol_mult)))
    pos_heat = round(total_heat * pos_share_actual, 6)
    swing_heat = round(min(total_heat - pos_heat, cfg.max_portfolio_heat_pct - pos_heat), 6)

    return {
        "POSITIONAL": {
            "equity_cap_pct": round(pos_eq, 6),
            "slot_cap": float(pos_slots),
            "heat_cap_pct": pos_heat,
        },
        "SWING": {
            "equity_cap_pct": round(swing_eq, 6),
            "slot_cap": float(swing_slots),
            "heat_cap_pct": swing_heat,
        },
    }


def daily_circuit_breaker_state(
    daily_return_pct: float,
    cfg: AdaptiveRiskConfig = ADAPTIVE_DEFAULT,
) -> tuple[bool, bool]:
    """Return `(freeze_new_buys, tighten_trails)` from today's mark-to-market return.

    >>> daily_circuit_breaker_state(-0.010)
    (False, False)
    >>> daily_circuit_breaker_state(-0.020)
    (True, False)
    >>> daily_circuit_breaker_state(-0.035)
    (True, True)
    """
    freeze_new_buys = daily_return_pct <= -cfg.max_daily_loss_freeze_pct
    tighten_trails = daily_return_pct <= -cfg.max_daily_loss_tighten_pct
    return freeze_new_buys, tighten_trails


def _held_weights_for_matrix(positions: tuple[Position, ...], n_cols: int) -> np.ndarray:
    if len(positions) == n_cols and n_cols > 0:
        return np.array([p.notional for p in positions], dtype=float)
    return np.ones(n_cols, dtype=float)


def evaluate_adaptive_entry(
    pf: Portfolio,
    c: Candidate,
    *,
    horizon: str = "POSITIONAL",
    regime: Regime = Regime.TREND_UP,
    index_returns: Sequence[float] = (),
    held_returns_matrix: np.ndarray | None = None,
    cand_returns: np.ndarray | None = None,
    calibrated_p: float = 0.0,
    payoff_ratio: float = 2.0,
    n_eff: float = 0.0,
    candidate_beta: float = 1.0,
    daily_return_pct: float = 0.0,
    sleeve_deployed: float = 0.0,
    sleeve_slots: int = 0,
    sleeve_heat: float = 0.0,
    mgmt_risk_score: float = 0.0,
    cfg: AdaptiveRiskConfig = ADAPTIVE_DEFAULT,
    tiered: TieredRiskConfig = TIERED_DEFAULT,
) -> Decision:
    """Evaluate candidate under the Two-Layer Adaptive Risk Engine (Layer A rails + Layer B sizing).

    >>> pf = Portfolio(equity=500_000.0, cash=500_000.0, watermark=500_000.0)
    >>> c = Candidate("TCS", "Information Technology", price=1000.0, stop=940.0,
    ...               target=1150.0, adtv_rupees=5e8, n_trades=50_000, listed_sessions=900)
    >>> d = evaluate_adaptive_entry(pf, c, regime=Regime.TREND_UP)
    >>> d.action, d.qty
    (<RuleAction.ALLOW: 'ALLOW'>, 62)
    >>> evaluate_adaptive_entry(pf, c, mgmt_risk_score=0.75).rule_id
    'RISK-14'
    """
    # ---------------------------------------------------------- Layer A: Governance & Breakers
    if mgmt_risk_score >= _MGMT_RISK_REJECT_THRESHOLD:
        return _reject(
            "RISK-14",
            "GOVERNANCE_AVOID",
            f"mgmt_risk_score={mgmt_risk_score:.2f} >= {_MGMT_RISK_REJECT_THRESHOLD:.2f}",
        )

    if pf.equity <= 0.0:
        return _reject("RISK-18", "ZERO_EQUITY", "portfolio equity must be positive")

    dd_scalar = cppi_drawdown_scalar(pf.drawdown_pct, cfg.dd_halt_pct)
    if pf.drawdown_pct >= cfg.dd_halt_pct or dd_scalar <= 0.0:
        return _reject(
            "RISK-18",
            "HALT_DRAWDOWN",
            f"drawdown {pf.drawdown_pct:.1%} >= {cfg.dd_halt_pct:.1%}",
        )

    freeze_buys, _ = daily_circuit_breaker_state(daily_return_pct, cfg)
    if freeze_buys:
        return _reject(
            "RISK-15",
            "DAILY_LOSS_FREEZE",
            f"daily return {daily_return_pct:.2%} <= -{cfg.max_daily_loss_freeze_pct:.2%}",
        )

    # ---------------------------------------------------------- Layer A: Geometry & Liquidity
    if c.price <= 0.0 or c.stop <= 0.0 or c.stop >= c.price:
        return _reject("RISK-13", "INVALID_GEOMETRY", f"stop {c.stop} must be below entry {c.price}")

    if c.series != "EQ" or c.under_surveillance:
        return _reject("RISK-12", "SURVEILLANCE", f"series={c.series} surveillance={c.under_surveillance}")

    if (
        c.adtv_rupees < cfg.min_adtv_rupees
        or c.n_trades < cfg.min_trades_per_day
        or c.price < cfg.min_price
        or c.listed_sessions < cfg.min_listed_sessions
    ):
        return _reject(
            "RISK-11",
            "LIQUIDITY",
            f"adtv={c.adtv_rupees/1e7:.2f}cr trades={c.n_trades} "
            f"price={c.price:.2f} sessions={c.listed_sessions}",
        )

    if c.stop_distance_pct > tiered.max_stop_distance_pct:
        return _reject(
            "RISK-03",
            "STOP_TOO_WIDE",
            f"stop {c.stop_distance_pct:.1%} > {tiered.max_stop_distance_pct:.1%}",
        )

    # ---------------------------------------------------------- Layer A + B: Book & Sleeve Slots
    ann_vol = _ewma_annual_vol(index_returns, lam=cfg.ewma_lambda)
    budgets = dynamic_sleeve_budgets(
        regime=regime,
        index_vol_annual=ann_vol if ann_vol is not None else cfg.target_annual_vol,
        cfg=cfg,
    )
    horizon_key = horizon.upper() if horizon.upper() in budgets else "POSITIONAL"
    sleeve_budget = budgets[horizon_key]

    total_slot_cap = min(
        cfg.max_positions,
        int(budgets["POSITIONAL"]["slot_cap"] + budgets["SWING"]["slot_cap"]),
    )
    if len(pf.positions) >= total_slot_cap:
        return _reject("RISK-05", "MAX_POSITIONS", f"{len(pf.positions)} open, cap {total_slot_cap}")

    sleeve_slot_cap = int(sleeve_budget["slot_cap"])
    if sleeve_slots >= sleeve_slot_cap:
        return _reject(
            "RISK-05",
            "SLEEVE_MAX_POSITIONS",
            f"{horizon_key}: {sleeve_slots} open, cap {sleeve_slot_cap}",
        )

    # ---------------------------------------------------------- Layer A: Industry Cluster Caps
    ind_cap_pct = tiered.finserv_max_pct if c.industry == tiered.finserv_industry else cfg.max_industry_pct
    ind_max_names = tiered.finserv_max_names if c.industry == tiered.finserv_industry else cfg.max_industry_names
    if pf.industry_names(c.industry) >= ind_max_names:
        return _reject(
            "RISK-06",
            "INDUSTRY_NAME_CAP",
            f"{c.industry}: {pf.industry_names(c.industry)} open, cap {ind_max_names}",
        )
    ind_headroom = pf.equity * ind_cap_pct - pf.industry_notional(c.industry)
    if ind_headroom < cfg.min_notional:
        return _reject(
            "RISK-06",
            "INDUSTRY_CAP",
            f"{c.industry}: notional headroom Rs {ind_headroom:,.0f} < Rs {cfg.min_notional:,.0f}",
        )
    ind_heat_headroom = pf.equity * cfg.max_industry_heat_pct - pf.industry_heat(c.industry)
    if ind_heat_headroom <= 0.0:
        return _reject(
            "RISK-06",
            "INDUSTRY_HEAT_CAP",
            f"{c.industry}: industry heat at {cfg.max_industry_heat_pct:.1%} ceiling",
        )

    # ---------------------------------------------------------- Layer A: Hard Pair Correlation
    max_rho = max((c.pair_corr.get(p.symbol, 0.0) for p in pf.positions), default=0.0)
    if max_rho >= tiered.corr_hard_ceiling:
        return _reject(
            "RISK-08",
            "CORRELATION_CAP",
            f"max pair rho={max_rho:.2f} >= {tiered.corr_hard_ceiling:.2f}",
        )

    # ---------------------------------------------------------- Layer B: Adaptive Sizing
    vol_scalar = ewma_vol_scalar(
        index_returns,
        target_annual_vol=cfg.target_annual_vol,
        lam=cfg.ewma_lambda,
    )
    kelly_risk_pct = shrinkage_kelly_risk_pct(
        calibrated_p=calibrated_p,
        payoff_ratio=payoff_ratio,
        n_eff=n_eff,
        vol_scalar=vol_scalar,
        dd_scalar=dd_scalar,
        cfg=cfg,
    )
    if kelly_risk_pct <= 0.0:
        return _reject("RISK-02", "NEGATIVE_EXPECTANCY", "shrinkage Kelly risk budget <= 0")

    lw_scalar = 1.0
    if held_returns_matrix is not None and cand_returns is not None and held_returns_matrix.ndim == 2:
        n_cols = held_returns_matrix.shape[1]
        if n_cols > 0:
            weights = _held_weights_for_matrix(pf.positions, n_cols)
            lw_scalar = ledoit_wolf_marginal_risk_scalar(
                held_returns_matrix,
                cand_returns,
                weights,
                shrinkage=cfg.lw_shrinkage,
            )

    eff_risk_pct = kelly_risk_pct * lw_scalar
    resized = lw_scalar < 0.999
    notional = (pf.equity * eff_risk_pct) / c.stop_distance_pct

    # ---------------------------------------------------------- Layer A + Sleeve Ceilings
    sleeve_eq_headroom = pf.equity * sleeve_budget["equity_cap_pct"] - sleeve_deployed
    if sleeve_eq_headroom < cfg.min_notional:
        return _reject(
            "RISK-05",
            "SLEEVE_EQUITY_CAP",
            f"{horizon_key}: equity headroom Rs {sleeve_eq_headroom:,.0f} < Rs {cfg.min_notional:,.0f}",
        )

    sleeve_heat_headroom = pf.equity * sleeve_budget["heat_cap_pct"] - sleeve_heat
    if sleeve_heat_headroom <= 0.0:
        return _reject(
            "RISK-04",
            "SLEEVE_HEAT_CAP",
            f"{horizon_key}: sleeve heat at {sleeve_budget['heat_cap_pct']:.2%} ceiling",
        )

    total_heat_pct = min(
        cfg.max_portfolio_heat_pct,
        budgets["POSITIONAL"]["heat_cap_pct"] + budgets["SWING"]["heat_cap_pct"],
    )
    heat_headroom = pf.equity * total_heat_pct - pf.principal_heat
    if heat_headroom <= 0.0:
        return _reject(
            "RISK-04",
            "PORTFOLIO_HEAT",
            f"principal heat {pf.principal_heat_pct:.2%} at cap {total_heat_pct:.2%}",
        )

    cash_floor = pf.equity * cfg.cash_floor_pct
    spendable = pf.cash - cash_floor
    if spendable < cfg.min_notional:
        return _reject(
            "RISK-05",
            "CASH_FLOOR",
            f"cash {pf.cash:,.0f} leaves {spendable:,.0f} above {cash_floor:,.0f} floor",
        )

    total_gross_pct = min(
        cfg.max_gross_pct,
        budgets["POSITIONAL"]["equity_cap_pct"] + budgets["SWING"]["equity_cap_pct"],
    )
    gross_headroom = pf.equity * total_gross_pct - pf.deployed
    if gross_headroom < cfg.min_notional:
        return _reject(
            "RISK-05",
            "GROSS_CAP",
            f"gross headroom Rs {gross_headroom:,.0f} < Rs {cfg.min_notional:,.0f}",
        )

    name_ceiling = pf.equity * cfg.max_notional_pct
    adv_cap = c.adtv_rupees * cfg.max_pct_of_adtv
    for lim in (
        name_ceiling,
        ind_headroom,
        ind_heat_headroom / c.stop_distance_pct,
        sleeve_eq_headroom,
        sleeve_heat_headroom / c.stop_distance_pct,
        heat_headroom / c.stop_distance_pct,
        spendable,
        gross_headroom,
        adv_cap,
    ):
        if notional > lim:
            notional, resized = lim, True

    # ---------------------------------------------------------- Layer A: Overnight Gap Stress
    gap_stress = overnight_gap_stress_pct(
        pf,
        notional,
        c.stop_distance_pct,
        cand_beta=candidate_beta,
        shock_pct=cfg.gap_shock_pct,
    )
    if gap_stress > cfg.max_gap_stress_pct:
        base_gap = overnight_gap_stress_pct(
            pf,
            0.0,
            c.stop_distance_pct,
            cand_beta=candidate_beta,
            shock_pct=cfg.gap_shock_pct,
        )
        if base_gap >= cfg.max_gap_stress_pct:
            return _reject(
                "RISK-09",
                "GAP_STRESS_CAP",
                f"book gap stress {base_gap:.2%} >= {cfg.max_gap_stress_pct:.2%}",
            )
        cand_unit_loss = max(cfg.gap_shock_pct * max(0.0, candidate_beta), c.stop_distance_pct)
        gap_max_notional = ((cfg.max_gap_stress_pct - base_gap) * pf.equity) / cand_unit_loss
        if gap_max_notional < cfg.min_notional:
            return _reject(
                "RISK-09",
                "GAP_STRESS_CAP",
                f"gap stress headroom allows Rs {gap_max_notional:,.0f} < floor",
            )
        if notional > gap_max_notional:
            notional, resized = gap_max_notional, True

    # ---------------------------------------------------------- Whole-Share Floor & Ceiling
    qty = int(notional // c.price)
    notional = qty * c.price
    if notional < cfg.min_notional:
        return _reject(
            "RISK-01",
            "BELOW_MIN_NOTIONAL",
            f"Rs {notional:,.0f} < Rs {cfg.min_notional:,.0f} floor",
        )

    actual_risk = (c.price - c.stop) * qty
    ceiling = pf.equity * cfg.risk_per_trade_max_pct
    if actual_risk > ceiling:
        qty = int(ceiling / (c.price - c.stop))
        notional, actual_risk, resized = qty * c.price, (c.price - c.stop) * qty, True
        if notional < cfg.min_notional:
            return _reject("RISK-02", "RISK_CEILING_VS_FLOOR", "risk ceiling vs notional floor")

    return Decision(
        RuleAction.RESIZE if resized else RuleAction.ALLOW,
        qty=qty,
        notional=notional,
        risk_rupees=actual_risk,
        rule_id="",
        reason="ACCEPTED",
        detail=(
            f"{horizon_key} risk {actual_risk/pf.equity:.2%} of equity, "
            f"vol_s={vol_scalar:.2f}, dd_s={dd_scalar:.2f}, lw_s={lw_scalar:.2f}"
        ),
    )
