"""Tests for Phase 3: Gemini news ingestion, company intelligence, and management governance risk."""
from __future__ import annotations

import doctest
import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import polars as pl
import pytest
import ta_datafeed.news_gemini as news_gemini
from ta_datafeed.news_gemini import (
    AuditorFlag,
    CapitalAllocationFlag,
    GuidanceTrackRecord,
    NewsEventType,
    PromoterPledgeTier,
    RegulatoryFlag,
    archive_raw_bytes,
    build_news_feature_panel,
    compute_management_risk_score,
    evaluate_news_ablation_gate,
    extract_company_and_management_risk,
    extract_news_event,
    pit_knowledge_time,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _mock_httpx_client_factory(payload: dict, *, calls: list[dict]) -> type:
    """Return a drop-in replacement for httpx.Client recording POST calls."""

    class _FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return payload

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def post(self, url: str, *, json: dict | None = None, headers: dict | None = None) -> _FakeResponse:
            calls.append({"url": url, "json": json, "headers": headers})
            return _FakeResponse()

    return _FakeClient


def test_doctests_pass() -> None:
    res = doctest.testmod(news_gemini)
    assert res.attempted > 0
    assert res.failed == 0


def test_closed_enums_have_expected_members() -> None:
    assert {e.value for e in NewsEventType} == {
        "EARNINGS_SURPRISE",
        "ORDER_WIN",
        "GUIDANCE_CHANGE",
        "PROMOTER_INSIDER",
        "REGULATORY_LEGAL",
        "M_AND_A",
        "SECTOR_MACRO",
        "NOISE",
    }
    assert {e.value for e in PromoterPledgeTier} == {
        "NONE", "LOW_LT_10", "MED_10_30", "HIGH_GT_30", "RISING_FAST",
    }
    assert {e.value for e in AuditorFlag} == {
        "CLEAN", "DELAYED_RESULTS", "QUALIFIED_OPINION", "AUDITOR_RESIGNED",
    }
    assert {e.value for e in RegulatoryFlag} == {
        "NONE", "EXCHANGE_QUERY", "SEBI_SHOW_CAUSE", "SEBI_ENFORCEMENT_OR_FORENSIC",
    }
    assert {e.value for e in CapitalAllocationFlag} == {
        "DISCIPLINED", "NEUTRAL", "FREQUENT_DILUTION", "RELATED_PARTY_CONCERN",
    }
    assert {e.value for e in GuidanceTrackRecord} == {
        "BEATS_OR_MEETS", "MIXED", "CHRONIC_MISS", "UNKNOWN",
    }


def test_archive_raw_bytes_and_pit_knowledge_time(tmp_path: Path) -> None:
    d = date(2026, 12, 5)
    raw = b'{"hello": "world"}'
    out = archive_raw_bytes("news", raw, d=d, doc_id="abc123", raw_root=tmp_path)
    assert out == tmp_path / "news" / "2026" / "12" / "05" / "abc123.json"
    assert out.read_bytes() == raw

    dissem = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    seen_ist = datetime(2026, 12, 5, 15, 45, tzinfo=IST)  # 10:15 UTC
    assert pit_knowledge_time(dissem, seen_ist) == datetime(2026, 12, 5, 10, 15, tzinfo=UTC)
    assert pit_knowledge_time(seen_ist, dissem) == datetime(2026, 12, 5, 10, 15, tzinfo=UTC)

    with pytest.raises(ValueError, match="timezone-aware"):
        pit_knowledge_time(datetime(2026, 12, 5, 10, 0), seen_ist)


def test_extract_news_event_gemini_success_cache_and_symbol_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    gemini_json = {
        "symbol": "HALLUCINATED_SYM",
        "symbols": ["HALLUCINATED_SYM", "TCS"],
        "event_type": "ORDER_WIN",
        "sentiment": 0.82,
        "relevance": 0.91,
    }
    response_payload = {
        "candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]
    }
    monkeypatch.setattr(httpx, "Client", _mock_httpx_client_factory(response_payload, calls=calls))

    raw_root = tmp_path / "raw"
    cache_dir = tmp_path / "gemini_cache"
    dissem = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    seen = datetime(2026, 12, 5, 9, 10, tzinfo=UTC)

    row = extract_news_event(
        "TCS bags multi-year cloud contract worth $500M",
        "Tata Consultancy Services announced a large multi-year order win in Europe.",
        source="nse_announcement",
        url="https://nsearchives.nseindia.com/ann/tcs1.pdf",
        dissemination_utc=dissem,
        first_seen_utc=seen,
        valid_symbols={"RELIANCE", "TCS", "INFY"},
        prior_docs_30d=["RELIANCE reports Q2 net profit surge in retail segment"],
        api_key="fake-key",
        cache_dir=cache_dir,
        raw_root=raw_root,
    )

    assert len(calls) == 1
    assert "generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent" in calls[0]["url"]
    assert row["symbol"] == "TCS"
    assert row["event_type"] == "ORDER_WIN"
    assert row["sentiment"] == pytest.approx(0.82)
    assert row["relevance"] == pytest.approx(0.91)
    assert row["source_tier"] == 1
    assert row["ts"] == dissem
    assert row["knowledge_time"] == seen
    assert row["latency_sec"] == 600
    assert row["degraded_mode"] is False
    assert row["novelty"] > 0.8
    assert row["is_duplicate"] == 0

    # Raw bytes archived before parsing under news/YYYY/MM/DD/{doc_id}.json.
    archived = raw_root / "news" / "2026" / "12" / "05" / f"{row['doc_id']}.json"
    assert archived.exists()
    assert "TCS bags multi-year" in archived.read_text(encoding="utf-8")

    # Replay determinism: cache hit does not make any new HTTP calls even without api_key.
    row_replay = extract_news_event(
        "TCS bags multi-year cloud contract worth $500M",
        "Tata Consultancy Services announced a large multi-year order win in Europe.",
        source="nse_announcement",
        url="https://nsearchives.nseindia.com/ann/tcs1.pdf",
        dissemination_utc=dissem,
        first_seen_utc=seen,
        valid_symbols={"RELIANCE", "TCS", "INFY"},
        prior_docs_30d=["RELIANCE reports Q2 net profit surge in retail segment"],
        api_key=None,
        cache_dir=cache_dir,
        raw_root=raw_root,
    )
    assert len(calls) == 1
    assert row_replay == row


def test_extract_news_event_offline_fallback_and_duplicate_novelty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_root = tmp_path / "raw"
    cache_dir = tmp_path / "gemini_cache"
    dissem = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)
    seen = datetime(2026, 12, 5, 10, 50, tzinfo=UTC)  # earlier crawl clock must not win

    headline = "INFY hit with SEBI show cause notice and penalty"
    body = "Regulator issued show cause notice to INFY over disclosure delay."

    row = extract_news_event(
        headline,
        body,
        source="economic_times",
        url="https://economictimes.indiatimes.com/infy",
        dissemination_utc=dissem,
        first_seen_utc=seen,
        valid_symbols={"INFY", "TCS"},
        prior_docs_30d=[f"{headline} {body}"],
        api_key=None,
        cache_dir=cache_dir,
        raw_root=raw_root,
    )

    assert row["degraded_mode"] is True
    assert row["symbol"] == "INFY"
    assert row["event_type"] == NewsEventType.REGULATORY_LEGAL.value
    assert row["sentiment"] < 0.0
    assert row["source_tier"] == 2
    assert row["knowledge_time"] == dissem
    assert row["latency_sec"] == 0
    assert row["novelty"] == 0.0
    assert row["is_duplicate"] == 1
    assert (raw_root / "news" / "2026" / "12" / "05" / f"{row['doc_id']}.json").exists()

    # Network error also triggers degraded_mode=True offline fallback cleanly.
    def _failing_client(*args, **kwargs):
        mock = MagicMock()
        mock.__enter__.return_value.post.side_effect = httpx.ConnectError("offline")
        return mock

    monkeypatch.setattr(httpx, "Client", _failing_client)
    row_err = extract_news_event(
        "TCS bags order win in UK",
        "TCS won a major order.",
        source="mint",
        url="https://livemint.com/tcs",
        dissemination_utc=dissem,
        first_seen_utc=dissem,
        valid_symbols={"TCS"},
        api_key="fake-key",
        cache_dir=cache_dir,
        raw_root=raw_root,
    )
    assert row_err["degraded_mode"] is True
    assert row_err["symbol"] == "TCS"
    assert row_err["event_type"] == NewsEventType.ORDER_WIN.value
    assert row_err["sentiment"] > 0.0


def test_management_risk_score_rubric_and_critical_triggers() -> None:
    clean_score, clean_gate = compute_management_risk_score(
        promoter_pledge_tier=PromoterPledgeTier.NONE,
        auditor_flag=AuditorFlag.CLEAN,
        regulatory_flag=RegulatoryFlag.NONE,
        capital_allocation_flag=CapitalAllocationFlag.DISCIPLINED,
        guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    )
    assert clean_score == 0.0
    assert clean_gate is False

    # Critical trigger: AUDITOR_RESIGNED alone
    s_aud, g_aud = compute_management_risk_score(
        promoter_pledge_tier=PromoterPledgeTier.NONE,
        auditor_flag=AuditorFlag.AUDITOR_RESIGNED,
        regulatory_flag=RegulatoryFlag.NONE,
        capital_allocation_flag=CapitalAllocationFlag.DISCIPLINED,
        guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    )
    assert s_aud < 0.70
    assert g_aud is True

    # Critical trigger: SEBI_ENFORCEMENT_OR_FORENSIC alone
    s_sebi, g_sebi = compute_management_risk_score(
        promoter_pledge_tier=PromoterPledgeTier.NONE,
        auditor_flag=AuditorFlag.CLEAN,
        regulatory_flag=RegulatoryFlag.SEBI_ENFORCEMENT_OR_FORENSIC,
        capital_allocation_flag=CapitalAllocationFlag.DISCIPLINED,
        guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    )
    assert s_sebi < 0.70
    assert g_sebi is True

    # Critical combo: RISING_FAST + RELATED_PARTY_CONCERN
    s_combo, g_combo = compute_management_risk_score(
        promoter_pledge_tier=PromoterPledgeTier.RISING_FAST,
        auditor_flag=AuditorFlag.CLEAN,
        regulatory_flag=RegulatoryFlag.NONE,
        capital_allocation_flag=CapitalAllocationFlag.RELATED_PARTY_CONCERN,
        guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    )
    assert s_combo < 0.70
    assert g_combo is True

    # RISING_FAST without RELATED_PARTY_CONCERN does not trip the critical combo
    s_single, g_single = compute_management_risk_score(
        promoter_pledge_tier=PromoterPledgeTier.RISING_FAST,
        auditor_flag=AuditorFlag.CLEAN,
        regulatory_flag=RegulatoryFlag.NONE,
        capital_allocation_flag=CapitalAllocationFlag.NEUTRAL,
        guidance_track_record=GuidanceTrackRecord.UNKNOWN,
    )
    assert s_single < 0.70
    assert g_single is False

    # High composite score >= 0.70 without critical trigger
    s_hi, g_hi = compute_management_risk_score(
        promoter_pledge_tier=PromoterPledgeTier.HIGH_GT_30,
        auditor_flag=AuditorFlag.QUALIFIED_OPINION,
        regulatory_flag=RegulatoryFlag.SEBI_SHOW_CAUSE,
        capital_allocation_flag=CapitalAllocationFlag.FREQUENT_DILUTION,
        guidance_track_record=GuidanceTrackRecord.CHRONIC_MISS,
    )
    assert s_hi >= 0.70
    assert g_hi is True


def test_extract_company_and_management_risk_gemini_and_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    gemini_json = {
        "business_summary": "Leading Indian IT services exporter.",
        "catalysts": ["Strong US BFSI deal pipeline"],
        "risks": ["Wage inflation"],
        "promoter_pledge_tier": "NONE",
        "auditor_flag": "CLEAN",
        "regulatory_flag": "NONE",
        "capital_allocation_flag": "DISCIPLINED",
        "guidance_track_record": "BEATS_OR_MEETS",
        "evidence_excerpt": "Debt-free balance sheet with consistent buybacks.",
    }
    monkeypatch.setattr(
        httpx,
        "Client",
        _mock_httpx_client_factory(
            {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}] },
            calls=calls,
        ),
    )

    raw_root = tmp_path / "raw"
    cache_dir = tmp_path / "gemini_cache"
    filed = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    seen = datetime(2026, 11, 15, 12, 5, tzinfo=UTC)
    qtr = date(2026, 9, 30)
    as_of_d = date(2026, 11, 15)

    profile, risk = extract_company_and_management_risk(
        "TCS Q2 filing: debt-free balance sheet, buyback completed, beat guidance.",
        symbol="tcs",
        as_of_quarter=qtr,
        as_of_date=as_of_d,
        filed_at_utc=filed,
        first_seen_utc=seen,
        api_key="fake-key",
        cache_dir=cache_dir,
        raw_root=raw_root,
    )

    assert len(calls) == 1
    assert profile["symbol"] == "TCS"
    assert profile["as_of_quarter"] == qtr
    assert profile["catalysts"] == ["Strong US BFSI deal pipeline"]
    assert profile["knowledge_time"] == seen

    assert risk["symbol"] == "TCS"
    assert risk["as_of_date"] == as_of_d
    assert risk["mgmt_risk_score"] == 0.0
    assert risk["avoid_gate"] is False
    assert risk["degraded_mode"] is False
    assert risk["knowledge_time"] == seen

    # Verify raw filing archived
    archived_files = list((raw_root / "filings" / "2026" / "11" / "15").glob("*.json"))
    assert len(archived_files) == 1

    # Offline fallback on high-risk text
    _, risk_off = extract_company_and_management_risk(
        "Statutory auditor resigned ahead of delayed results. Promoter pledge increased by 15% and related party loan flagged.",
        symbol="BADCO",
        as_of_quarter=qtr,
        as_of_date=as_of_d,
        filed_at_utc=filed,
        first_seen_utc=seen,
        api_key=None,
        cache_dir=cache_dir,
        raw_root=raw_root,
    )
    assert risk_off["degraded_mode"] is True
    assert risk_off["auditor_flag"] == AuditorFlag.AUDITOR_RESIGNED.value
    assert risk_off["promoter_pledge_tier"] == PromoterPledgeTier.RISING_FAST.value
    assert risk_off["capital_allocation_flag"] == CapitalAllocationFlag.RELATED_PARTY_CONCERN.value
    assert risk_off["avoid_gate"] is True
    assert risk_off["mgmt_risk_score"] > 0.5


def test_build_news_feature_panel_pit_and_decay() -> None:
    as_of_d = date(2026, 12, 5)
    news_rows = pl.DataFrame([
        # Today (age <= 1d), high positive sentiment
        {
            "ts": datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
            "symbol": "TCS",
            "doc_id": "d1",
            "source": "nse",
            "source_tier": 1,
            "event_type": "ORDER_WIN",
            "sentiment": 0.8,
            "relevance": 0.9,
            "novelty": 1.0,
            "is_duplicate": 0,
            "headline": "TCS order",
            "url": "u1",
            "latency_sec": 0,
            "knowledge_time": datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
        },
        # Duplicate of d1: must be ignored
        {
            "ts": datetime(2026, 12, 5, 11, 0, tzinfo=UTC),
            "symbol": "TCS",
            "doc_id": "d1_dup",
            "source": "mint",
            "source_tier": 2,
            "event_type": "ORDER_WIN",
            "sentiment": -1.0,
            "relevance": 1.0,
            "novelty": 0.0,
            "is_duplicate": 1,
            "headline": "TCS order dup",
            "url": "u1b",
            "latency_sec": 0,
            "knowledge_time": datetime(2026, 12, 5, 11, 0, tzinfo=UTC),
        },
        # 3 days ago (in 5d and 20d, outside 1d)
        {
            "ts": datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
            "symbol": "TCS",
            "doc_id": "d2",
            "source": "mint",
            "source_tier": 2,
            "event_type": "SECTOR_MACRO",
            "sentiment": -0.4,
            "relevance": 0.5,
            "novelty": 1.0,
            "is_duplicate": 0,
            "headline": "IT macro",
            "url": "u2",
            "latency_sec": 0,
            "knowledge_time": datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        },
        # Future knowledge_time (Dec 6): MUST be excluded by PIT filter!
        {
            "ts": datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
            "symbol": "TCS",
            "doc_id": "d_future",
            "source": "nse",
            "source_tier": 1,
            "event_type": "REGULATORY_LEGAL",
            "sentiment": -1.0,
            "relevance": 1.0,
            "novelty": 1.0,
            "is_duplicate": 0,
            "headline": "Future leak",
            "url": "u_fut",
            "latency_sec": 86400,
            "knowledge_time": datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
        },
    ])

    mgmt_rows = pl.DataFrame([
        {
            "symbol": "TCS",
            "as_of_date": date(2026, 11, 30),
            "mgmt_risk_score": 0.12,
            "avoid_gate": False,
            "knowledge_time": datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
        },
        # Future mgmt row: MUST be excluded by PIT filter!
        {
            "symbol": "TCS",
            "as_of_date": date(2026, 12, 6),
            "mgmt_risk_score": 0.95,
            "avoid_gate": True,
            "knowledge_time": datetime(2026, 12, 6, 9, 0, tzinfo=UTC),
        },
        # Symbol with only mgmt_risk and no news
        {
            "symbol": "BADCO",
            "as_of_date": date(2026, 12, 1),
            "mgmt_risk_score": 0.85,
            "avoid_gate": True,
            "knowledge_time": datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        },
    ])

    panel = build_news_feature_panel(news_rows, mgmt_rows, as_of_d=as_of_d)
    assert panel.height == 2
    tcs = panel.filter(pl.col("symbol") == "TCS").to_dicts()[0]
    assert tcs["event_count_1d"] == 1
    assert tcs["event_count_5d"] == 2
    assert tcs["event_count_20d"] == 2
    assert tcs["sentiment_1d"] == pytest.approx(0.8)
    assert 0.0 < tcs["sentiment_5d"] < 0.8
    assert tcs["materiality_1d"] > 0.0
    assert tcs["mgmt_risk_score"] == pytest.approx(0.12)
    assert tcs["avoid_gate"] is False

    badco = panel.filter(pl.col("symbol") == "BADCO").to_dicts()[0]
    assert badco["event_count_20d"] == 0
    assert badco["mgmt_risk_score"] == pytest.approx(0.85)
    assert badco["avoid_gate"] is True

    empty = build_news_feature_panel(news_rows.head(0), mgmt_rows.head(0), as_of_d=as_of_d)
    assert empty.height == 0
    assert empty.columns == panel.columns


def test_evaluate_news_ablation_gate() -> None:
    dec, metrics = evaluate_news_ablation_gate(
        rank_ic=0.020, bss_price_only=0.10, bss_with_news=0.101, n_eff=30.0
    )
    assert dec == "PROMOTE"
    assert metrics["delta_bss"] == pytest.approx(0.001)

    assert evaluate_news_ablation_gate(
        rank_ic=0.019, bss_price_only=0.10, bss_with_news=0.15, n_eff=50.0
    )[0] == "DISPLAY_ONLY"
    assert evaluate_news_ablation_gate(
        rank_ic=0.050, bss_price_only=0.10, bss_with_news=0.10, n_eff=50.0
    )[0] == "DISPLAY_ONLY"
    assert evaluate_news_ablation_gate(
        rank_ic=0.050, bss_price_only=0.10, bss_with_news=0.15, n_eff=29.9
    )[0] == "DISPLAY_ONLY"
