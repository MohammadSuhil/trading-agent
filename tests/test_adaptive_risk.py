"""Comprehensive tests for Phase 1.3 Institutional Two-Layer Adaptive Risk Engine."""
from __future__ import annotations

import math
from datetime import date

import numpy as np
import pytest
from ta_core.enums import Regime, RuleAction
from ta_ledger.adaptive_risk import (
    ADAPTIVE_DEFAULT,
    AdaptiveRiskConfig,
    cppi_drawdown_scalar,
    daily_circuit_breaker_state,
    dynamic_sleeve_budgets,
    evaluate_adaptive_entry,
    ewma_vol_scalar,
    ledoit_wolf_marginal_risk_scalar,
    overnight_gap_stress_pct,
    shrinkage_kelly_risk_pct,
)
from ta_ledger.risk import Candidate, Portfolio, Position

EQ = 500_000.0


def flat(equity: float = EQ) -> Portfolio:
    return Portfolio(equity=equity, cash=equity, watermark=equity)


def good(
    symbol: str = "TCS",
    industry: str = "Information Technology",
    price: float = 1000.0,
    stop: float = 940.0,
    adtv_rupees: float = 5e8,
) -> Candidate:
    return Candidate(
        symbol=symbol,
        industry=industry,
        price=price,
        stop=stop,
        target=price * 1.18,
        adtv_rupees=adtv_rupees,
        n_trades=50_000,
        listed_sessions=900,
        series="EQ",
    )


def pos(
    symbol: str,
    industry: str,
    qty: int = 50,
    price: float = 1000.0,
    stop: float | None = None,
) -> Position:
    return Position(
        symbol=symbol,
        industry=industry,
        qty=qty,
        entry=price,
        last=price,
        stop=price * 0.94 if stop is None else stop,
        opened=date(2026, 10, 1),
    )


# ------------------------------------------------------------------ Config
def test_adaptive_config_defaults():
    cfg = ADAPTIVE_DEFAULT
    assert isinstance(cfg, AdaptiveRiskConfig)
    assert cfg.cash_floor_pct == pytest.approx(0.06)
    assert cfg.max_gross_pct == pytest.approx(0.94)
    assert cfg.max_portfolio_heat_pct == pytest.approx(0.0685)
    assert cfg.max_positions == 12
    assert cfg.pos_equity_bounds == (0.35, 0.68)
    assert cfg.swing_equity_bounds == (0.26, 0.59)


# ------------------------------------------------------------------ 1. CPPI Drawdown Scalar
def test_cppi_drawdown_scalar_curve_and_halt():
    assert cppi_drawdown_scalar(-0.05) == 1.0
    assert cppi_drawdown_scalar(0.0) == 1.0
    assert cppi_drawdown_scalar(0.075) == pytest.approx(0.5)
    assert cppi_drawdown_scalar(0.15) == 0.0
    assert cppi_drawdown_scalar(0.25) == 0.0
    assert cppi_drawdown_scalar(0.05, dd_halt_pct=0.0) == 0.0

    # Strictly monotonically non-increasing across drawdowns
    vals = [cppi_drawdown_scalar(d / 100.0) for d in range(20)]
    assert all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1))


# ------------------------------------------------------------------ 2. EWMA Vol Scalar
def test_ewma_vol_scalar_bounds_and_reactivity():
    assert ewma_vol_scalar(()) == 1.0
    assert ewma_vol_scalar([0.01]) == 1.0

    daily_14 = 0.14 / math.sqrt(252.0)
    assert ewma_vol_scalar([daily_14] * 40, target_annual_vol=0.14) == pytest.approx(1.0, rel=1e-4)
    assert ewma_vol_scalar([2.0 * daily_14] * 40, target_annual_vol=0.14) == pytest.approx(0.5, rel=1e-4)
    assert ewma_vol_scalar([5.0 * daily_14] * 40, target_annual_vol=0.14) == pytest.approx(0.40)
    assert ewma_vol_scalar([0.1 * daily_14] * 40, target_annual_vol=0.14) == pytest.approx(1.25)
    assert ewma_vol_scalar([0.0] * 10, target_annual_vol=0.14) == pytest.approx(1.25)

    # Recent vol spike lowers scalar more than stale vol spike
    recent_spike = [daily_14] * 30 + [4.0 * daily_14] * 5
    stale_spike = [4.0 * daily_14] * 5 + [daily_14] * 30
    assert ewma_vol_scalar(recent_spike) < ewma_vol_scalar(stale_spike)


# ------------------------------------------------------------------ 3. Ledoit-Wolf MCR Scalar
def test_ledoit_wolf_marginal_risk_scalar():
    # Empty or invalid shapes gracefully return 1.0
    assert ledoit_wolf_marginal_risk_scalar(np.empty((0, 0)), np.array([0.01, -0.01]), np.array([])) == 1.0
    assert ledoit_wolf_marginal_risk_scalar(np.empty((5, 0)), np.ones(5), np.array([])) == 1.0
    assert ledoit_wolf_marginal_risk_scalar(np.ones((5, 2)), np.ones(4), np.ones(2)) == 1.0
    assert ledoit_wolf_marginal_risk_scalar(np.ones((5, 2)), np.ones(5), np.zeros(2)) == 1.0

    # Orthogonal candidate -> no penalty (1.0)
    h_orth = np.array([[0.01, -0.01], [-0.01, 0.01], [0.02, -0.02], [-0.02, 0.02]])
    c_orth = np.array([0.01, 0.01, -0.01, -0.01])
    assert ledoit_wolf_marginal_risk_scalar(h_orth, c_orth, np.array([0.5, 0.5])) == 1.0

    # Identical candidate: mcr_ratio = (1 - shrinkage) -> scalar = 1 - 0.6 * (1 - shrinkage)
    series = np.array([[0.01], [-0.02], [0.015], [-0.005], [0.02], [-0.01]])
    assert ledoit_wolf_marginal_risk_scalar(series, series[:, 0], np.array([1.0]), shrinkage=0.25) == pytest.approx(0.55)
    assert ledoit_wolf_marginal_risk_scalar(series, series[:, 0], np.array([1.0]), shrinkage=0.0) == pytest.approx(0.40)
    assert ledoit_wolf_marginal_risk_scalar(series, series[:, 0], np.array([1.0]), shrinkage=1.0) == pytest.approx(1.00)

    # Higher correlation produces lower scalar, strictly bounded in [0.40, 1.00]
    rng = np.random.default_rng(42)
    base = rng.normal(0.0, 0.015, size=60)
    noise = rng.normal(0.0, 0.015, size=60)
    held = base.reshape(-1, 1)
    low_corr = 0.2 * base + noise
    high_corr = 0.9 * base + 0.1 * noise
    s_low = ledoit_wolf_marginal_risk_scalar(held, low_corr, np.array([1.0]))
    s_high = ledoit_wolf_marginal_risk_scalar(held, high_corr, np.array([1.0]))
    assert 0.40 <= s_high < s_low <= 1.00


# ------------------------------------------------------------------ 4. Overnight Gap Stress
def test_overnight_gap_stress_pct():
    pf0 = flat()
    assert overnight_gap_stress_pct(pf0, 50_000.0, 0.05, cand_beta=1.0, shock_pct=0.08) == pytest.approx(0.008)
    # Wide stop exceeds 8% shock -> stop distance dominates
    assert overnight_gap_stress_pct(pf0, 50_000.0, 0.11, cand_beta=1.0, shock_pct=0.08) == pytest.approx(0.011)
    # High beta amplifies shock
    assert overnight_gap_stress_pct(pf0, 50_000.0, 0.05, cand_beta=1.5, shock_pct=0.08) == pytest.approx(0.012)

    # Held positions add max(notional * shock, risk_rupees)
    held = pos("INFY", "IT", qty=100, price=1000.0, stop=950.0)  # notional 100k -> 8% = 8,000 > risk 5,000
    pf1 = Portfolio(equity=EQ, cash=EQ - 100_000.0, watermark=EQ, positions=(held,))
    assert overnight_gap_stress_pct(pf1, 50_000.0, 0.05, cand_beta=1.0, shock_pct=0.08) == pytest.approx(
        (8_000.0 + 4_000.0) / EQ
    )
    assert overnight_gap_stress_pct(flat(0.0), 50_000.0, 0.05) == 1.0


# ------------------------------------------------------------------ 5. Shrinkage Kelly
def test_shrinkage_kelly_risk_pct():
    # Cold start returns base risk modulated by scalars
    assert shrinkage_kelly_risk_pct(
        calibrated_p=0.0, payoff_ratio=2.0, n_eff=0.0, vol_scalar=1.0, dd_scalar=1.0
    ) == pytest.approx(0.0075)

    # Half-warm blends 50/50 between base (0.0075) and quarter-Kelly (at p=0.36, b=2 -> 0.010)
    mid = shrinkage_kelly_risk_pct(
        calibrated_p=0.36, payoff_ratio=2.0, n_eff=30.0, vol_scalar=1.0, dd_scalar=1.0
    )
    assert mid == pytest.approx(0.5 * 0.0075 + 0.5 * 0.0100)

    # Full warm interior value
    warm = shrinkage_kelly_risk_pct(
        calibrated_p=0.35, payoff_ratio=2.0, n_eff=60.0, vol_scalar=1.0, dd_scalar=1.0
    )
    assert warm == pytest.approx(0.00625)

    # High edge hits 0.0100 ceiling
    assert shrinkage_kelly_risk_pct(
        calibrated_p=0.55, payoff_ratio=2.5, n_eff=100.0, vol_scalar=1.25, dd_scalar=1.0
    ) == pytest.approx(0.0100)

    # Low positive edge floors at 0.0035
    assert shrinkage_kelly_risk_pct(
        calibrated_p=0.34, payoff_ratio=2.0, n_eff=60.0, vol_scalar=1.0, dd_scalar=1.0
    ) == pytest.approx(0.0035)

    # Negative expectancy when warm -> 0.0
    assert shrinkage_kelly_risk_pct(
        calibrated_p=0.20, payoff_ratio=1.5, n_eff=60.0, vol_scalar=1.0, dd_scalar=1.0
    ) == 0.0

    # Halted drawdown -> 0.0
    assert shrinkage_kelly_risk_pct(
        calibrated_p=0.50, payoff_ratio=2.0, n_eff=60.0, vol_scalar=1.0, dd_scalar=0.0
    ) == 0.0


# ------------------------------------------------------------------ 6. Dynamic Sleeve Budgets
@pytest.mark.parametrize("regime", list(Regime))
@pytest.mark.parametrize("vol", [0.10, 0.14, 0.22, 0.35])
@pytest.mark.parametrize("exp_pair", [(0.0, 0.0), (1.5, 0.1), (0.1, 1.5)])
def test_dynamic_sleeve_budgets_always_within_rails(
    regime: Regime,
    vol: float,
    exp_pair: tuple[float, float],
):
    cfg = ADAPTIVE_DEFAULT
    b = dynamic_sleeve_budgets(
        regime=regime,
        index_vol_annual=vol,
        pos_expectancy_r=exp_pair[0],
        swing_expectancy_r=exp_pair[1],
        cfg=cfg,
    )
    assert set(b.keys()) == {"POSITIONAL", "SWING"}
    for key in ("POSITIONAL", "SWING"):
        assert set(b[key].keys()) == {"equity_cap_pct", "slot_cap", "heat_cap_pct"}

    pos_b, sw_b = b["POSITIONAL"], b["SWING"]
    assert cfg.pos_equity_bounds[0] <= pos_b["equity_cap_pct"] <= cfg.pos_equity_bounds[1]
    assert cfg.swing_equity_bounds[0] <= sw_b["equity_cap_pct"] <= cfg.swing_equity_bounds[1]
    assert pos_b["equity_cap_pct"] + sw_b["equity_cap_pct"] <= cfg.max_gross_pct + 1e-9
    assert pos_b["slot_cap"] + sw_b["slot_cap"] <= cfg.max_positions
    assert pos_b["heat_cap_pct"] + sw_b["heat_cap_pct"] <= cfg.max_portfolio_heat_pct + 1e-9


def test_dynamic_sleeve_budgets_tilt_and_regime_sensitivity():
    up_pos = dynamic_sleeve_budgets(
        regime=Regime.TREND_UP, index_vol_annual=0.14, pos_expectancy_r=1.5, swing_expectancy_r=0.0
    )
    up_sw = dynamic_sleeve_budgets(
        regime=Regime.TREND_UP, index_vol_annual=0.14, pos_expectancy_r=0.0, swing_expectancy_r=1.5
    )
    assert up_pos["POSITIONAL"]["equity_cap_pct"] > up_sw["POSITIONAL"]["equity_cap_pct"]
    assert up_sw["SWING"]["equity_cap_pct"] > up_pos["SWING"]["equity_cap_pct"]

    down = dynamic_sleeve_budgets(regime=Regime.TREND_DOWN, index_vol_annual=0.14)
    assert down["POSITIONAL"]["heat_cap_pct"] + down["SWING"]["heat_cap_pct"] < (
        up_pos["POSITIONAL"]["heat_cap_pct"] + up_pos["SWING"]["heat_cap_pct"]
    )


# ------------------------------------------------------------------ 7. Daily Circuit Breaker
def test_daily_circuit_breaker_state():
    assert daily_circuit_breaker_state(0.015) == (False, False)
    assert daily_circuit_breaker_state(-0.019) == (False, False)
    assert daily_circuit_breaker_state(-0.020) == (True, False)
    assert daily_circuit_breaker_state(-0.034) == (True, False)
    assert daily_circuit_breaker_state(-0.035) == (True, True)
    assert daily_circuit_breaker_state(-0.050) == (True, True)


# ------------------------------------------------------------------ 8. Full Entry Evaluation
def test_evaluate_adaptive_entry_happy_path():
    d = evaluate_adaptive_entry(flat(), good(), regime=Regime.TREND_UP)
    assert d.allowed
    assert d.action is RuleAction.ALLOW
    # 0.75% of 500,000 = 3,750 / 60 = 62 shares -> Rs 62,000
    assert d.qty == 62
    assert d.notional == pytest.approx(62_000.0)
    assert d.risk_rupees == pytest.approx(3_720.0)


def test_evaluate_adaptive_entry_governance_avoid():
    d_bad = evaluate_adaptive_entry(flat(), good(), mgmt_risk_score=0.70)
    assert d_bad.action is RuleAction.REJECT
    assert d_bad.rule_id == "RISK-14"
    assert d_bad.reason == "GOVERNANCE_AVOID"

    d_ok = evaluate_adaptive_entry(flat(), good(), mgmt_risk_score=0.69)
    assert d_ok.allowed


def test_evaluate_adaptive_entry_drawdown_and_daily_breakers():
    pf_dd = Portfolio(equity=425_000.0, cash=425_000.0, watermark=500_000.0)  # 15% DD
    d_dd = evaluate_adaptive_entry(pf_dd, good())
    assert d_dd.rule_id == "RISK-18"

    d_freeze = evaluate_adaptive_entry(flat(), good(), daily_return_pct=-0.025)
    assert d_freeze.rule_id == "RISK-15"
    assert d_freeze.reason == "DAILY_LOSS_FREEZE"


def test_evaluate_adaptive_entry_geometry_liquidity_and_stop():
    assert evaluate_adaptive_entry(flat(), good(price=100.0, stop=100.0)).rule_id == "RISK-13"
    assert evaluate_adaptive_entry(
        flat(),
        Candidate("A", "IT", 1000.0, 940.0, 1150.0, adtv_rupees=5e8, n_trades=50_000, listed_sessions=900, series="BE"),
    ).rule_id == "RISK-12"
    assert evaluate_adaptive_entry(
        flat(),
        Candidate("A", "IT", 1000.0, 940.0, 1150.0, adtv_rupees=5e8, n_trades=50_000, listed_sessions=900, under_surveillance=True),
    ).rule_id == "RISK-12"
    assert evaluate_adaptive_entry(flat(), good(adtv_rupees=1e6)).rule_id == "RISK-11"
    assert evaluate_adaptive_entry(flat(), good(price=100.0, stop=85.0)).rule_id == "RISK-03"


def test_evaluate_adaptive_entry_slots_industry_and_correlation():
    # Sleeve slot cap reached
    budgets = dynamic_sleeve_budgets(regime=Regime.TREND_UP, index_vol_annual=0.14)
    pos_cap = int(budgets["POSITIONAL"]["slot_cap"])
    d_slv_slot = evaluate_adaptive_entry(flat(), good(), horizon="POSITIONAL", sleeve_slots=pos_cap)
    assert d_slv_slot.rule_id == "RISK-05"
    assert d_slv_slot.reason == "SLEEVE_MAX_POSITIONS"

    # Industry name cap (3)
    pf_ind = Portfolio(
        equity=EQ,
        cash=EQ * 0.7,
        watermark=EQ,
        positions=(pos("A", "Power", qty=30), pos("B", "Power", qty=30), pos("C", "Power", qty=30)),
    )
    assert evaluate_adaptive_entry(pf_ind, good(industry="Power")).rule_id == "RISK-06"

    # Hard correlation >= 0.68
    pf_corr = Portfolio(equity=EQ, cash=EQ * 0.9, watermark=EQ, positions=(pos("INFY", "IT", qty=40),))
    c_corr = Candidate(
        "WIPRO", "Capital Goods", 1000.0, 940.0, 1150.0,
        adtv_rupees=5e8, n_trades=50_000, listed_sessions=900, pair_corr={"INFY": 0.69},
    )
    assert evaluate_adaptive_entry(pf_corr, c_corr).rule_id == "RISK-08"


def test_evaluate_adaptive_entry_sleeve_caps_and_gap_stress():
    # Sleeve equity cap reached
    d_slv_eq = evaluate_adaptive_entry(flat(), good(), horizon="SWING", sleeve_deployed=290_000.0)
    assert d_slv_eq.rule_id == "RISK-05"
    assert d_slv_eq.reason == "SLEEVE_EQUITY_CAP"

    # Sleeve heat cap reached
    d_slv_heat = evaluate_adaptive_entry(flat(), good(), horizon="SWING", sleeve_heat=15_000.0)
    assert d_slv_heat.rule_id == "RISK-04"
    assert d_slv_heat.reason == "SLEEVE_HEAT_CAP"

    # Gap stress cap rejects when remaining gap budget is below min_notional
    positions_4 = tuple(
        pos(f"G{i}", f"IND{i}", qty=100, price=1000.0, stop=960.0) for i in range(4)  # 400k -> 6.4% gap
    )
    pf_4 = Portfolio(equity=EQ, cash=100_000.0, watermark=EQ, positions=positions_4)
    # Remaining gap budget = (8.0% - 6.4%) * 500k = 8,000. With cand_beta=5.0 -> shock 40% -> max notional 20k
    # With cand_beta=6.0 -> shock 48% -> max notional 16,666 < min_notional 20k -> RISK-09!
    d_gap_rej = evaluate_adaptive_entry(pf_4, good(), candidate_beta=6.0)
    assert d_gap_rej.action is RuleAction.REJECT
    assert d_gap_rej.rule_id == "RISK-09"

    # Milder beta resizes rather than rejecting
    d_gap_res = evaluate_adaptive_entry(pf_4, good(), candidate_beta=2.5)
    assert d_gap_res.action is RuleAction.RESIZE
    assert d_gap_res.notional <= 40_000.0 + 1e-6


def test_evaluate_adaptive_entry_layer_b_modulators():
    base = evaluate_adaptive_entry(flat(), good())

    # High market volatility reduces position size
    daily_30 = 0.30 / math.sqrt(252.0)
    hi_vol = evaluate_adaptive_entry(flat(), good(), index_returns=[daily_30] * 40)
    assert hi_vol.allowed
    assert hi_vol.qty < base.qty

    # CPPI drawdown throttle reduces position size before halt
    pf_75 = Portfolio(equity=462_500.0, cash=462_500.0, watermark=500_000.0)  # 7.5% DD -> scalar 0.5
    dd_dec = evaluate_adaptive_entry(pf_75, good())
    assert dd_dec.allowed
    assert dd_dec.qty < base.qty

    # Ledoit-Wolf correlated book triggers RESIZE and shrinks size
    same = np.array([[0.01], [-0.02], [0.015], [-0.005], [0.02], [-0.01]])
    pf_1 = Portfolio(equity=EQ, cash=EQ - 50_000.0, watermark=EQ, positions=(pos("INFY", "IT", qty=50),))
    lw_dec = evaluate_adaptive_entry(
        pf_1,
        good("BEL", industry="Capital Goods"),
        held_returns_matrix=same,
        cand_returns=same[:, 0],
    )
    assert lw_dec.action is RuleAction.RESIZE
    assert lw_dec.qty < base.qty

    # Warm positive Kelly edge scales up to risk_per_trade_max_pct (1.0%)
    kelly_up = evaluate_adaptive_entry(flat(), good(), calibrated_p=0.50, payoff_ratio=2.5, n_eff=80.0)
    assert kelly_up.allowed
    assert kelly_up.qty > base.qty
    assert kelly_up.risk_rupees <= EQ * ADAPTIVE_DEFAULT.risk_per_trade_max_pct

    # Warm negative Kelly edge rejects
    kelly_neg = evaluate_adaptive_entry(flat(), good(), calibrated_p=0.20, payoff_ratio=1.5, n_eff=80.0)
    assert kelly_neg.action is RuleAction.REJECT
    assert kelly_neg.rule_id == "RISK-02"
