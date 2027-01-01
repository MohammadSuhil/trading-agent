"""Tests for Phase 4 Lean Gemini Orchestrator and V2 numeric dossier validator."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
from ta_core.enums import Action, ReasonCode
from ta_ledger.manifest import RunManifest
from ta_ledger.risk import Portfolio
from ta_quant.orchestrator import (
    MODEL_TIER_GEMINI,
    MODEL_TIER_OFFLINE,
    build_candidate_dossier,
    extract_numeric_literals,
    run_lean_orchestrator,
    validate_orchestrator_output,
)


def _sample_portfolio() -> Portfolio:
    return Portfolio(equity=500_000.0, cash=450_000.0, watermark=500_000.0)


def _sample_candidate(symbol: str = "INFY", **overrides) -> dict:
    base = {
        "symbol": symbol,
        "entry_lo": 1500.0,
        "entry_hi": 1510.0,
        "stop": 1425.0,
        "target": 1680.0,
        "qty": 50,
        "notional": 75_500.0,
        "cost_bps": 23.76,
        "score": 0.85,
        "reason_codes": [ReasonCode.MA_STACK_ALIGNED.value],
    }
    base.update(overrides)
    return base


def test_extract_numeric_literals_indian_formats_and_dates() -> None:
    text = (
        "As of 2026-12-04 (also 04/12/2026), buy ₹50,000 up to Rs. 1,23,456.70 "
        "for 14.5% target; range 980-1,000, SHAP -0.12, under P-07 / V2 / gemini-2.5-pro."
    )
    nums = extract_numeric_literals(text)
    assert nums == [50000.0, 123456.7, 14.5, 980.0, 1000.0, -0.12]


def test_build_candidate_dossier_byte_stable_and_complete() -> None:
    pf = _sample_portfolio()
    cand_a = _sample_candidate("TCS")
    cand_b = dict(reversed(list(cand_a.items())))

    ml_a = {"p_ml": 0.64, "shap_drivers": {"rvol_10d": 0.08, "rs_20d": 0.14}}
    ml_b = {"shap_drivers": {"rs_20d": 0.14, "rvol_10d": 0.08}, "p_ml": 0.64}
    mgmt = {"mgmt_risk_score": 0.15, "avoid_gate": False}
    news = [{"published_at": "2026-12-04", "title": "TCS wins order", "sentiment": 0.42}]

    d1 = build_candidate_dossier(cand_a, portfolio=pf, ml_pred=ml_a, mgmt_risk=mgmt, recent_news=news)
    d2 = build_candidate_dossier(cand_b, portfolio=pf, ml_pred=ml_b, mgmt_risk=mgmt, recent_news=news)

    b1 = json.dumps(d1, sort_keys=True, separators=(",", ":"))
    b2 = json.dumps(d2, sort_keys=True, separators=(",", ":"))
    assert b1 == b2

    for key in (
        "entry_lo",
        "entry_hi",
        "stop",
        "target",
        "qty",
        "notional",
        "cost_bps",
        "p_ml",
        "shap_drivers",
        "mgmt_risk_score",
        "avoid_gate",
        "equity",
        "cash",
        "heat_pct",
        "allowed_numbers",
    ):
        assert key in d1
    assert d1["allowed_numbers"] == sorted(d1["allowed_numbers"])
    assert 64.0 in d1["allowed_numbers"]  # percentage form of p_ml=0.64
    assert 1500.0 in d1["allowed_numbers"]


def test_v2_validator_tolerance_and_hallucinated_number_rejection() -> None:
    allowed = [123456.7, 50000.0, 14.5, 5.0]

    # Exact & within 0.5% tolerance + Indian formatting
    ok, bad = validate_orchestrator_output(
        "Target ₹1,23,456.70 with ₹50,000 allocation, +14.5% upside, count 5.",
        allowed,
    )
    assert ok is True
    assert bad == []

    ok_tol, bad_tol = validate_orchestrator_output("Target ₹1,23,900", allowed, tolerance=0.005)
    assert ok_tol is True
    assert bad_tol == []

    # Hallucinated number (> 0.5% off) and small integer not in dossier (7 not in allowed)
    ok_bad, offending = validate_orchestrator_output(
        "Target ₹1,30,000 and hold 7 days.",
        allowed,
        tolerance=0.005,
    )
    assert ok_bad is False
    assert offending == [130000.0, 7.0]


def test_governance_red_flag_veto_overrides_llm_buy(monkeypatch, tmp_path: Path) -> None:
    pf = _sample_portfolio()
    cand = _sample_candidate("ADANI", qty=40, notional=60_400.0)

    def _mock_post(*args, **kwargs):
        body = {
            "decisions": [
                {
                    "symbol": "ADANI",
                    "action": "BUY",
                    "reason_codes": [ReasonCode.MA_STACK_ALIGNED.value],
                    "confidence": 0.9,
                    "rationale": "Buy 40 shares at ₹1,500-₹1,510, stop ₹1,425, target ₹1,680.",
                }
            ],
            "pm_desk_note": "Desk equity ₹5,00,000.",
        }
        return httpx.Response(200, json=body, request=httpx.Request("POST", "https://example.test"))

    monkeypatch.setattr(httpx.Client, "post", _mock_post)

    res = run_lean_orchestrator(
        [cand],
        portfolio=pf,
        mgmt_risks={"ADANI": {"avoid_gate": True, "mgmt_risk_score": 0.92}},
        api_key="test-key",
        cache_dir=tmp_path,
    )
    assert len(res["decisions"]) == 1
    dec = res["decisions"][0]
    assert dec["decision"] == "VETO_TO_WATCH"
    assert dec["action"] == Action.WATCH.value
    assert dec["vetoed"] is True
    assert dec["qty"] == 0
    assert dec["notional"] == 0.0
    assert dec["reason_codes"] == [ReasonCode.REGIME_RISK_OFF.value]


def test_tie_breaking_and_max_candidates_cap() -> None:
    pf = _sample_portfolio()
    # Identical score and p_ml -> alphabetical tie-break: AAA, BBB, CCC
    cands = [
        _sample_candidate("CCC", score=0.80),
        _sample_candidate("AAA", score=0.80),
        _sample_candidate("BBB", score=0.80),
        _sample_candidate("TOP", score=0.95),
    ]
    res1 = run_lean_orchestrator(cands, portfolio=pf, max_candidates=3, api_key=None)
    res2 = run_lean_orchestrator(list(reversed(cands)), portfolio=pf, max_candidates=3, api_key=None)

    syms1 = [d["symbol"] for d in res1["decisions"]]
    syms2 = [d["symbol"] for d in res2["decisions"]]
    assert syms1 == ["TOP", "AAA", "BBB"]
    assert syms1 == syms2


def test_stop_qty_immutability_and_per_candidate_v2_rejection(monkeypatch, tmp_path: Path) -> None:
    pf = _sample_portfolio()
    c_good = _sample_candidate("TCS", qty=50, stop=1425.0, score=0.9)
    c_bad = _sample_candidate("INFY", qty=40, stop=1425.0, score=0.8)

    def _mock_post(*args, **kwargs):
        # TCS attempts to mutate qty=999 and widen stop=900 -> orchestrator keeps qty=50, stop=1425
        # INFY hallucinates ₹99,999 in rationale -> V2 rejects and falls back cleanly for INFY only
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps({
                                    "decisions": [
                                        {
                                            "symbol": "TCS",
                                            "action": "BUY",
                                            "qty": 999,
                                            "stop": 900.0,
                                            "reason_codes": [ReasonCode.MA_STACK_ALIGNED.value],
                                            "confidence": 0.8,
                                            "rationale": (
                                                "TCS BUY 50 shares (₹75,500) at ₹1,500-₹1,510, "
                                                "stop ₹1,425, target ₹1,680."
                                            ),
                                        },
                                        {
                                            "symbol": "INFY",
                                            "action": "BUY",
                                            "reason_codes": [ReasonCode.RVOL_SPIKE.value],
                                            "confidence": 0.75,
                                            "rationale": "INFY breakout toward ₹99,999 target.",
                                        },
                                    ],
                                    "pm_desk_note": "Equity ₹5,00,000, cash ₹4,50,000.",
                                })
                            }
                        ]
                    }
                }
            ]
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", "https://example.test"))

    monkeypatch.setattr(httpx.Client, "post", _mock_post)

    res = run_lean_orchestrator(
        [c_good, c_bad],
        portfolio=pf,
        api_key="test-key",
        cache_dir=tmp_path,
    )
    by_sym = {d["symbol"]: d for d in res["decisions"]}

    assert by_sym["TCS"]["qty"] == 50
    assert by_sym["TCS"]["stop"] == 1425.0
    assert by_sym["TCS"]["v2_valid"] is True
    assert by_sym["TCS"]["fallback_used"] is False

    assert by_sym["INFY"]["qty"] == 40
    assert by_sym["INFY"]["stop"] == 1425.0
    assert by_sym["INFY"]["v2_valid"] is False
    assert by_sym["INFY"]["fallback_used"] is True
    assert res["generation_record"]["v2_rejections"] == 1


def test_mocked_gemini_pro_response_and_sha256_cache_hit(monkeypatch, tmp_path: Path) -> None:
    pf = _sample_portfolio()
    cand = _sample_candidate("HDFCBANK", qty=50, notional=75_500.0)
    call_count = 0

    def _mock_post(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        body = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps({
                                    "decisions": [
                                        {
                                            "symbol": "HDFCBANK",
                                            "action": "BUY",
                                            "reason_codes": [ReasonCode.RS_VS_NIFTY.value],
                                            "confidence": 0.78,
                                            "rationale": (
                                                "HDFCBANK BUY 50 shares at ₹1,500-₹1,510, "
                                                "stop ₹1,425, target ₹1,680, cost 23.76 bps."
                                            ),
                                        }
                                    ],
                                    "pm_desk_note": "1 BUY out of 1; equity ₹5,00,000.",
                                })
                            }
                        ]
                    }
                }
            ]
        }
        return httpx.Response(200, json=body, request=httpx.Request("POST", "https://example.test"))

    monkeypatch.setattr(httpx.Client, "post", _mock_post)

    first = run_lean_orchestrator([cand], portfolio=pf, api_key="test-key", cache_dir=tmp_path)
    assert call_count == 1
    assert first["degraded_mode"] is False
    assert first["model_tier"] == MODEL_TIER_GEMINI
    assert first["generation_record"]["cache_hit"] is False
    cache_files = list(tmp_path.glob("*.json"))
    assert len(cache_files) == 1

    # Second call with identical inputs hits SHA-256 disk cache with zero HTTP requests
    second = run_lean_orchestrator([cand], portfolio=pf, api_key="test-key", cache_dir=tmp_path)
    assert call_count == 1
    assert second["degraded_mode"] is False
    assert second["model_tier"] == MODEL_TIER_GEMINI
    assert second["generation_record"]["cache_hit"] is True
    assert second["decisions"] == first["decisions"]


def test_offline_degraded_mode_fallback_and_manifest_extension(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    pf = _sample_portfolio()
    cand = _sample_candidate("RELIANCE", qty=35, notional=52_850.0)

    res = run_lean_orchestrator(
        [cand],
        portfolio=pf,
        ml_preds={"RELIANCE": {"p_ml": 0.62, "shap_drivers": {"rs_20d": 0.11}}},
        api_key=None,
        cache_dir=tmp_path,
    )
    assert res["degraded_mode"] is True
    assert res["model_tier"] == MODEL_TIER_OFFLINE
    assert res["generation_record"]["degraded_mode"] is True
    assert res["generation_record"]["model_tier"] == MODEL_TIER_OFFLINE

    dec = res["decisions"][0]
    assert dec["degraded_mode"] is True
    assert dec["model_tier"] == MODEL_TIER_OFFLINE
    assert dec["fallback_used"] is True
    assert dec["qty"] == 35

    dossier = build_candidate_dossier(
        cand,
        portfolio=pf,
        ml_pred={"p_ml": 0.62, "shap_drivers": {"rs_20d": 0.11}},
    )
    v2_ok, bad = validate_orchestrator_output(dec["rationale"], dossier["allowed_numbers"])
    assert v2_ok is True
    assert bad == []

    # Generation record extends RunManifest cleanly (Invariant P-02 / P-09)
    manifest = RunManifest(
        run_id="RUN-20261205-ORCH",
        d=date(2026, 12, 5),
        as_of=datetime(2026, 12, 5, 15, 30, tzinfo=UTC),
        arm="COMMITTEE",
        git_sha="deadbeef",
        uv_lock_sha="abc",
        weights_sha="def",
        config_sha="ghi",
        model_tier=res["model_tier"],
        degraded_mode=res["degraded_mode"],
        generations=(res["generation_record"],),
    )
    roundtrip = RunManifest.from_dict(manifest.to_dict())
    assert roundtrip.model_tier == MODEL_TIER_OFFLINE
    assert roundtrip.degraded_mode is True
    assert len(roundtrip.generations) == 1
