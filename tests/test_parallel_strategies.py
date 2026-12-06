"""Tests for Phase 1.4: Parallel Strategy Registry, Shadow Books & Promotion Gates.

Enforces Invariant I-33 (`test_only_champion_touches_live_book`) and promotion
gate discipline (`evaluate_promotion_gates`).
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from ta_core.asof import AsOf, assert_pit_bounded, build_pit_query
from ta_core.enums import Arm
from ta_quant.strategies import (
    STRATEGIES_PATH,
    StrategySpec,
    champion_strategy,
    evaluate_promotion_gates,
    load_shadow_portfolio,
    load_strategy_registry,
    research_strategies,
    run_parallel_research_strategies,
    step_research_strategy,
)

AS_OF = AsOf(datetime(2026, 12, 5, 13, 0, tzinfo=UTC))
D_TODAY = date(2026, 12, 5)


class _FakeShadowCH:
    """In-memory ClickHouse mock that enforces PIT bounds and logs every table write."""

    def __init__(self) -> None:
        self.tables: dict[str, list[pl.DataFrame]] = {}
        self.inserted_tables: list[str] = []
        self.queried_sql: list[str] = []
        self.pit_queries: list[tuple[str, AsOf]] = []

    def seed(self, table: str, df: pl.DataFrame) -> None:
        self.tables.setdefault(table, []).append(df)

    def _read_table(self, table: str) -> pl.DataFrame:
        dfs = self.tables.get(table, [])
        return pl.concat(dfs, how="diagonal_relaxed") if dfs else pl.DataFrame()

    def insert_df(self, table: str, df: pl.DataFrame) -> int:
        if df.height == 0:
            return 0
        self.inserted_tables.append(table)
        self.tables.setdefault(table, []).append(df)
        return df.height

    def query_df(self, sql: str, as_of: AsOf | None = None) -> pl.DataFrame:
        assert_pit_bounded(sql, as_of)
        self.queried_sql.append(sql)
        lower = sql.lower()
        for tbl in (
            "ev.strategy_positions",
            "ev.strategy_equity_daily",
            "ev.positions",
            "ev.equity_daily",
            "ev.outcomes",
            "md.benchmark_1d",
        ):
            if tbl in lower:
                return self._read_table(tbl)
        return pl.DataFrame()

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
        sql = build_pit_query(
            table, as_of, columns=columns, where=where, order_by=order_by, limit=limit
        )
        assert_pit_bounded(sql, as_of)
        self.pit_queries.append((table, as_of))
        return self._read_table(table)


def _sample_panel_and_bars(d: date) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    symbols = [
        ("INFY", "IT", 1500.0, 0.25, 0.14, 0.18, -0.02),
        ("TCS", "IT", 3800.0, 0.20, 0.11, 0.16, -0.03),
        ("RELIANCE", "Energy", 2500.0, 0.30, 0.18, 0.20, -0.01),
        ("HDFCBANK", "Financial Services", 1700.0, 0.18, 0.10, 0.15, -0.04),
        ("LT", "Capital Goods", 3500.0, 0.22, 0.15, 0.17, -0.02),
        ("SUNPHARMA", "Healthcare", 1800.0, 0.24, 0.13, 0.16, -0.02),
    ]
    panel_rows: list[dict[str, Any]] = []
    bar_rows: list[dict[str, Any]] = []
    member_rows: list[dict[str, Any]] = []
    for sym, ind, px, mom12, ret6, dvol, dist52 in symbols:
        panel_rows.append({
            "d": d,
            "symbol": sym,
            "series": "EQ",
            "industry": ind,
            "open": px * 0.995,
            "high": px * 1.01,
            "low": px * 0.99,
            "close": px,
            "atr14": px * 0.025,
            "sma50": px * 0.95,
            "sma200": px * 0.88,
            "adtv_20": 2e8,
            "adtv_126": 2e8,
            "turnover": 2e8,
            "n_trades": 25_000,
            "bars_seen": 300,
            "mom_12_1": mom12,
            "ret_126d": ret6,
            "ret_63d": ret6 * 0.5,
            "ret_21d": 0.04,
            "dvol_252": dvol,
            "realised_vol_21d": dvol,
            "dist_52w_high": dist52,
            "adx14": 28.0,
            "trend_20": "UP",
            "trend_63": "UP",
            "trend_252": "UP",
        })
        bar_rows.append({
            "d": d,
            "symbol": sym,
            "series": "EQ",
            "open": px * 0.995,
            "high": px * 1.01,
            "low": px * 0.99,
            "close": px,
            "turnover": 2e8,
            "n_trades": 25_000,
        })
        member_rows.append({
            "index_name": "NIFTY500",
            "symbol": sym,
            "industry": ind,
            "company_name": sym,
            "snapshot_date": d,
        })
    return pl.DataFrame(panel_rows), pl.DataFrame(bar_rows), pl.DataFrame(member_rows)


def test_default_strategy_registry_loads_and_validates() -> None:
    specs = load_strategy_registry(STRATEGIES_PATH)
    champ = champion_strategy(specs)
    research = research_strategies(specs)

    assert champ.strategy_id == "V2_CHAMPION"
    assert champ.arm is Arm.DETERMINISTIC
    assert champ.risk_mode == "TIERED_DEFAULT"
    assert {s.strategy_id for s in research} == {
        "V1_FROZEN_CONTROL",
        "V2_ADAPTIVE_RISK",
        "GBDT_META_V1",
        "COMMITTEE_VETO_V1",
        "RANDOM_BASELINE",
    }


def test_only_champion_touches_live_book() -> None:
    """Invariant I-33: research challengers write ONLY ev.strategy_* and registry enforces 1 champion."""
    ch = _FakeShadowCH()
    panel, bars, members = _sample_panel_and_bars(D_TODAY)

    results = run_parallel_research_strategies(
        ch, panel, bars, members, d=D_TODAY, as_of=AS_OF
    )
    assert len(results) == 5
    assert all(r["status"] == "OK" for r in results)

    written = set(ch.inserted_tables)
    assert "ev.positions" not in written
    assert "ev.equity_daily" not in written
    assert written <= {"ev.strategy_positions", "ev.strategy_equity_daily"}
    assert "ev.strategy_equity_daily" in written

    # No live book reads either
    for sql in ch.queried_sql:
        assert "ev.positions" not in sql
        assert "ev.equity_daily" not in sql

    # Registry rejects 0 or 2 enabled champions
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        p0 = Path(tmp) / "zero_champ.json"
        p0.write_text(
            json.dumps([
                {
                    "strategy_id": "R1",
                    "role": "RESEARCH",
                    "arm": "RANDOM",
                    "risk_mode": "TIERED_DEFAULT",
                    "enabled": True,
                }
            ]),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="exactly 1 enabled CHAMPION"):
            load_strategy_registry(p0)

        p2 = Path(tmp) / "two_champs.json"
        p2.write_text(
            json.dumps([
                {
                    "strategy_id": "C1",
                    "role": "CHAMPION",
                    "arm": "DETERMINISTIC",
                    "risk_mode": "TIERED_DEFAULT",
                    "enabled": True,
                },
                {
                    "strategy_id": "C2",
                    "role": "CHAMPION",
                    "arm": "FROZEN_CONTROL",
                    "risk_mode": "RISK_DEFAULT",
                    "enabled": True,
                },
            ]),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="exactly 1 enabled CHAMPION"):
            load_strategy_registry(p2)

        p_bad_arm = Path(tmp) / "bad_arm.json"
        p_bad_arm.write_text(
            json.dumps([
                {
                    "strategy_id": "C1",
                    "role": "CHAMPION",
                    "arm": "NON_EXISTENT_ARM",
                    "risk_mode": "TIERED_DEFAULT",
                    "enabled": True,
                }
            ]),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="invalid Arm"):
            load_strategy_registry(p_bad_arm)


def test_step_research_strategy_rejects_champion_and_handles_gap_stop() -> None:
    ch = _FakeShadowCH()
    panel, bars, members = _sample_panel_and_bars(D_TODAY)

    champ_spec = StrategySpec("V2_CHAMPION", "CHAMPION", Arm.DETERMINISTIC, "TIERED_DEFAULT", True)
    with pytest.raises(ValueError, match="RESEARCH"):
        step_research_strategy(ch, champ_spec, panel, bars, members, d=D_TODAY, as_of=AS_OF)

    # Seed a shadow open position for V2_ADAPTIVE_RISK that gaps below its stop today
    opened = D_TODAY - timedelta(days=3)
    ch.seed(
        "ev.strategy_positions",
        pl.DataFrame([{
            "as_of": datetime(2026, 12, 2, 13, 0, tzinfo=UTC),
            "strategy_id": "V2_ADAPTIVE_RISK",
            "arm": "DETERMINISTIC",
            "symbol": "GAPDOWN",
            "industry": "Metals",
            "qty": 100,
            "entry": 500.0,
            "last": 500.0,
            "stop": 450.0,
            "target": 700.0,
            "opened": opened,
            "horizon": "POSITIONAL",
            "sleeve": "MOMENTUM_BREAKOUT",
            "status": "OPEN",
            "pnl": 0.0,
        }]),
    )
    ch.seed(
        "ev.strategy_equity_daily",
        pl.DataFrame([{
            "d": opened,
            "strategy_id": "V2_ADAPTIVE_RISK",
            "arm": "DETERMINISTIC",
            "is_champion": 0,
            "equity": 500_000.0,
            "cash": 450_000.0,
            "deployed": 50_000.0,
            "heat_pct": 0.01,
            "drawdown": 0.0,
            "watermark": 500_000.0,
        }]),
    )
    # Seed a live position with the same symbol to confirm shadow ignores ev.positions
    ch.seed(
        "ev.positions",
        pl.DataFrame([{
            "as_of": datetime(2026, 12, 2, 13, 0, tzinfo=UTC),
            "symbol": "LIVE_ONLY",
            "industry": "IT",
            "qty": 50,
            "entry": 1000.0,
            "last": 1000.0,
            "stop": 900.0,
            "target": 1200.0,
            "opened": opened,
            "horizon": "SWING",
            "sleeve": "MOMENTUM_BREAKOUT",
            "status": "OPEN",
            "pnl": 0.0,
        }]),
    )

    pf = load_shadow_portfolio(ch, "V2_ADAPTIVE_RISK")
    assert [p.symbol for p in pf.positions] == ["GAPDOWN"]

    bars_with_gap = pl.concat(
        [
            bars,
            pl.DataFrame([{
                "d": D_TODAY,
                "symbol": "GAPDOWN",
                "series": "EQ",
                "open": 420.0,
                "high": 435.0,
                "low": 415.0,
                "close": 430.0,
                "turnover": 1e8,
                "n_trades": 10_000,
            }]),
        ],
        how="diagonal_relaxed",
    )

    spec = StrategySpec("V2_ADAPTIVE_RISK", "RESEARCH", Arm.DETERMINISTIC, "ADAPTIVE", True)
    res = step_research_strategy(ch, spec, panel, bars_with_gap, members, d=D_TODAY, as_of=AS_OF)
    assert res["exited"] == 1

    pos_written = pl.concat(ch.tables["ev.strategy_positions"], how="diagonal_relaxed")
    closed = pos_written.filter((pl.col("symbol") == "GAPDOWN") & (pl.col("status") == "CLOSED"))
    assert closed.height == 1
    # Gap-through-stop fills at open (420.0), not stop (450.0) (Invariant I-32)
    assert float(closed["last"][0]) == 420.0
    assert float(closed["pnl"][0]) < -8000.0


def test_parallel_runner_isolates_strategy_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    reg = tmp_path / "strategies.json"
    reg.write_text(
        json.dumps([
            {
                "strategy_id": "V2_CHAMPION",
                "role": "CHAMPION",
                "arm": "DETERMINISTIC",
                "risk_mode": "TIERED_DEFAULT",
                "enabled": True,
            },
            {
                "strategy_id": "FAILING_CHALLENGER",
                "role": "RESEARCH",
                "arm": "GBDT_META",
                "risk_mode": "ADAPTIVE",
                "enabled": True,
            },
            {
                "strategy_id": "HEALTHY_CHALLENGER",
                "role": "RESEARCH",
                "arm": "RANDOM",
                "risk_mode": "TIERED_DEFAULT",
                "enabled": True,
            },
        ]),
        encoding="utf-8",
    )

    import ta_quant.strategies as strat_mod

    orig_step = strat_mod.step_research_strategy

    def _boom_on_first(ch: Any, spec: StrategySpec, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if spec.strategy_id == "FAILING_CHALLENGER":
            raise RuntimeError("simulated ML failure")
        return orig_step(ch, spec, *args, **kwargs)

    monkeypatch.setattr(strat_mod, "step_research_strategy", _boom_on_first)

    ch = _FakeShadowCH()
    panel, bars, members = _sample_panel_and_bars(D_TODAY)
    out = run_parallel_research_strategies(
        ch, panel, bars, members, d=D_TODAY, as_of=AS_OF, registry_path=reg
    )
    by_id = {r["strategy_id"]: r for r in out}
    assert by_id["FAILING_CHALLENGER"]["status"] == "ERROR"
    assert "simulated ML failure" in by_id["FAILING_CHALLENGER"]["error"]
    assert by_id["HEALTHY_CHALLENGER"]["status"] == "OK"


def test_evaluate_promotion_gates_blocks_and_passes(tmp_path: Path) -> None:
    reg = tmp_path / "strategies.json"
    reg.write_text(
        json.dumps([
            {
                "strategy_id": "V2_CHAMPION",
                "role": "CHAMPION",
                "arm": "DETERMINISTIC",
                "risk_mode": "TIERED_DEFAULT",
                "enabled": True,
            },
            {
                "strategy_id": "V1_FROZEN_CONTROL",
                "role": "RESEARCH",
                "arm": "FROZEN_CONTROL",
                "risk_mode": "RISK_DEFAULT",
                "enabled": True,
            },
            {
                "strategy_id": "WINNER_CHALLENGER",
                "role": "RESEARCH",
                "arm": "GBDT_META",
                "risk_mode": "ADAPTIVE",
                "enabled": True,
            },
            {
                "strategy_id": "LOW_NEFF_CHALLENGER",
                "role": "RESEARCH",
                "arm": "COMMITTEE",
                "risk_mode": "ADAPTIVE",
                "enabled": True,
            },
            {
                "strategy_id": "UNDERPERFORM_CHALLENGER",
                "role": "RESEARCH",
                "arm": "RANDOM",
                "risk_mode": "TIERED_DEFAULT",
                "enabled": True,
            },
            {
                "strategy_id": "ZERO_DSR_CHALLENGER",
                "role": "RESEARCH",
                "arm": "SHADOW_BUY",
                "risk_mode": "TIERED_DEFAULT",
                "enabled": True,
            },
        ]),
        encoding="utf-8",
    )

    ch = _FakeShadowCH()
    n_days = 60
    start_d = date(2026, 9, 1)
    dates = [start_d + timedelta(days=i) for i in range(n_days)]

    # Benchmark: Nifty 500 +5% over 60 days
    bench_rows = [
        {
            "d": d_i,
            "index_id": "NIFTY500",
            "close": 20_000.0 * (1.0 + 0.05 * (i / (n_days - 1))),
            "ret_1d": 0.05 / (n_days - 1),
            "knowledge_time": AS_OF.ts,
        }
        for i, d_i in enumerate(dates)
    ]
    ch.seed("md.benchmark_1d", pl.DataFrame(bench_rows))

    # Equity curves
    eq_rows: list[dict[str, Any]] = []
    for i, d_i in enumerate(dates):
        frac = i / (n_days - 1)
        # Champion +8%, Control +4%
        eq_rows.append({
            "d": d_i, "strategy_id": "V2_CHAMPION", "arm": "DETERMINISTIC", "is_champion": 1,
            "equity": 500_000.0 * (1.0 + 0.08 * frac), "cash": 100_000.0, "deployed": 400_000.0,
            "heat_pct": 0.04, "drawdown": 0.0, "watermark": 550_000.0,
        })
        eq_rows.append({
            "d": d_i, "strategy_id": "V1_FROZEN_CONTROL", "arm": "FROZEN_CONTROL", "is_champion": 0,
            "equity": 500_000.0 * (1.0 + 0.04 * frac), "cash": 100_000.0, "deployed": 400_000.0,
            "heat_pct": 0.04, "drawdown": 0.0, "watermark": 520_000.0,
        })
        # Winner: +25% with slight oscillation -> positive Sharpe, high DSR, beats Nifty + Control + Champ
        wiggle = 0.002 * (1 if i % 2 == 0 else -1) if 0 < i < n_days - 1 else 0.0
        eq_rows.append({
            "d": d_i, "strategy_id": "WINNER_CHALLENGER", "arm": "GBDT_META", "is_champion": 0,
            "equity": 500_000.0 * (1.0 + 0.25 * frac + wiggle), "cash": 100_000.0, "deployed": 400_000.0,
            "heat_pct": 0.04, "drawdown": 0.0, "watermark": 630_000.0,
        })
        # Low n_eff: same strong curve (+25%) but only 10 independent trades -> blocked
        eq_rows.append({
            "d": d_i, "strategy_id": "LOW_NEFF_CHALLENGER", "arm": "COMMITTEE", "is_champion": 0,
            "equity": 500_000.0 * (1.0 + 0.25 * frac + wiggle), "cash": 100_000.0, "deployed": 400_000.0,
            "heat_pct": 0.04, "drawdown": 0.0, "watermark": 630_000.0,
        })
        # Underperformer: +2% (excess vs Nifty 500 = -3% <= 0) -> blocked
        eq_rows.append({
            "d": d_i, "strategy_id": "UNDERPERFORM_CHALLENGER", "arm": "RANDOM", "is_champion": 0,
            "equity": 500_000.0 * (1.0 + 0.02 * frac + wiggle), "cash": 100_000.0, "deployed": 400_000.0,
            "heat_pct": 0.04, "drawdown": 0.0, "watermark": 510_000.0,
        })
        # Zero DSR: losing curve (-6% with wiggle -> negative daily Sharpe, dsr < 0.50) -> blocked
        eq_rows.append({
            "d": d_i, "strategy_id": "ZERO_DSR_CHALLENGER", "arm": "SHADOW_BUY", "is_champion": 0,
            "equity": 500_000.0 * (1.0 - 0.06 * frac + wiggle), "cash": 100_000.0, "deployed": 400_000.0,
            "heat_pct": 0.04, "drawdown": 0.06, "watermark": 500_000.0,
        })
    ch.seed("ev.strategy_equity_daily", pl.DataFrame(eq_rows))

    # Outcomes with non-overlapping intervals so n_eff matches count
    out_rows: list[dict[str, Any]] = []
    for strat_id, arm_name, n_trades in (
        ("WINNER_CHALLENGER", "GBDT_META", 35),
        ("LOW_NEFF_CHALLENGER", "COMMITTEE", 10),
        ("UNDERPERFORM_CHALLENGER", "RANDOM", 35),
        ("ZERO_DSR_CHALLENGER", "SHADOW_BUY", 35),
        ("V1_FROZEN_CONTROL", "FROZEN_CONTROL", 35),
    ):
        for t in range(n_trades):
            ed = start_d + timedelta(days=t)
            out_rows.append({
                "rec_id": f"{strat_id}-{t}",
                "symbol": f"SYM{t}",
                "arm": arm_name,
                "horizon": "SWING",
                "entry_date": ed,
                "entry_price": 100.0,
                "exit_date": ed + timedelta(days=2),
                "exit_price": 105.0 if arm_name != "SHADOW_BUY" else 95.0,
                "r_multiple": 1.2 if arm_name != "SHADOW_BUY" else -1.0,
                "pnl_rupees": 2500.0 if arm_name != "SHADOW_BUY" else -2000.0,
                "uniqueness_w": 1.0,
                "knowledge_time": AS_OF.ts,
            })
    ch.seed("ev.outcomes", pl.DataFrame(out_rows))

    gates = evaluate_promotion_gates(ch, AS_OF, min_n_eff=30.0, registry_path=reg)
    by_id = {g["strategy_id"]: g for g in gates}

    # Verify PIT queries were issued for outcomes and benchmark_1d
    pit_tables_queried = {t for t, _ in ch.pit_queries}
    assert {"ev.outcomes", "md.benchmark_1d"} <= pit_tables_queried

    assert by_id["WINNER_CHALLENGER"]["eligible_for_promotion"] is True
    assert by_id["WINNER_CHALLENGER"]["n_eff"] >= 30.0
    assert by_id["WINNER_CHALLENGER"]["excess_vs_nifty500"] > 0.0
    assert by_id["WINNER_CHALLENGER"]["dsr"] > 0.50

    assert by_id["LOW_NEFF_CHALLENGER"]["eligible_for_promotion"] is False
    assert by_id["LOW_NEFF_CHALLENGER"]["n_eff"] == 10.0

    assert by_id["UNDERPERFORM_CHALLENGER"]["eligible_for_promotion"] is False
    assert by_id["UNDERPERFORM_CHALLENGER"]["excess_vs_nifty500"] <= 0.0

    assert by_id["ZERO_DSR_CHALLENGER"]["eligible_for_promotion"] is False
    assert by_id["ZERO_DSR_CHALLENGER"]["dsr"] < 0.50


def test_random_seed_determinism_and_optional_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    import ta_quant.strategies as strat_mod

    panel, bars, members = _sample_panel_and_bars(D_TODAY)
    rand_spec = StrategySpec("RANDOM_BASELINE", "RESEARCH", Arm.RANDOM, "TIERED_DEFAULT", True)

    ch1 = _FakeShadowCH()
    ch2 = _FakeShadowCH()
    step_research_strategy(ch1, rand_spec, panel, bars, members, d=D_TODAY, as_of=AS_OF, seed=1234)
    step_research_strategy(ch2, rand_spec, panel, bars, members, d=D_TODAY, as_of=AS_OF, seed=1234)
    pos1 = pl.concat(ch1.tables["ev.strategy_positions"])["symbol"].to_list()
    pos2 = pl.concat(ch2.tables["ev.strategy_positions"])["symbol"].to_list()
    assert pos1 == pos2 and len(pos1) > 0

    # Verify mgmt_risks avoid_gate blocks entry
    ch3 = _FakeShadowCH()
    avoid_all = {s: {"avoid_gate": True} for s in panel["symbol"].to_list()}
    res_avoid = step_research_strategy(
        ch3, rand_spec, panel, bars, members, d=D_TODAY, as_of=AS_OF, mgmt_risks=avoid_all
    )
    assert res_avoid["entered"] == 0

    # Verify GBDT_META and COMMITTEE optional hooks are invoked when present
    called: list[str] = []
    monkeypatch.setattr(
        strat_mod,
        "_load_optional_ml_predictor",
        lambda: (lambda ch, panel, d, as_of: called.append("gbdt") or {"INFY": 99.0}),
    )
    monkeypatch.setattr(
        strat_mod,
        "_load_optional_orchestrator",
        lambda: (lambda ch, candidates, d, as_of, mgmt_risks=None: called.append("comm") or {"INFY": {"action": "AVOID", "veto": True}}),
    )

    ch4 = _FakeShadowCH()
    gbdt_spec = StrategySpec("GBDT_META_V1", "RESEARCH", Arm.GBDT_META, "ADAPTIVE", True)
    comm_spec = StrategySpec("COMMITTEE_VETO_V1", "RESEARCH", Arm.COMMITTEE, "ADAPTIVE", True)
    step_research_strategy(ch4, gbdt_spec, panel, bars, members, d=D_TODAY, as_of=AS_OF)
    step_research_strategy(ch4, comm_spec, panel, bars, members, d=D_TODAY, as_of=AS_OF)
    assert called == ["gbdt", "comm"]
    comm_pos = pl.concat(ch4.tables["ev.strategy_positions"]).filter(
        pl.col("strategy_id") == "COMMITTEE_VETO_V1"
    )["symbol"].to_list()
    assert "INFY" not in comm_pos

