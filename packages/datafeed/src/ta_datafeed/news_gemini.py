"""Gemini-backed news ingestion, company intelligence, and management governance risk.

Design invariants enforced here:
- **Raw bytes are immutable (I-07):** Every news payload and filing payload is
  written under `data/raw/{kind}/YYYY/MM/DD/{doc_id}.json` BEFORE any parsing.
- **Point-in-time discipline:** `knowledge_time = max(dissemination_utc, first_seen_utc)`
  in UTC. Never uses crawl time as event time (`ts`), and never computes novelty
  against future documents.
- **LLM never computes a number:** Gemini extracts closed-enum classifications,
  qualitative summaries, and text-anchored sentiment/relevance; token-Jaccard
  novelty, management risk scores, `avoid_gate`, trailing decayed panel metrics,
  and ablation gate verdicts are all computed deterministically in Python.
- **Deterministic replay & degraded fallback:** Every Gemini REST response is
  cached by SHA-256 of `(model, prompt)` under `data/raw/gemini_cache/`. When no
  API key is configured or the network fails, an offline rule-based extractor
  runs instead and stamps `degraded_mode=True`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx
import polars as pl

log = logging.getLogger(__name__)

DEFAULT_RAW_ROOT = Path("data/raw")
DEFAULT_GEMINI_CACHE = Path("data/raw/gemini_cache")
GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_ENDPOINT_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TICKER_TOKEN_RE = re.compile(r"\b[A-Z0-9][A-Z0-9&-]{0,19}\b")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_PLEDGE_PCT_RE = re.compile(
    r"(?:pledg\w*[^.\n]{0,40}?(\d+(?:\.\d+)?)\s*%|(\d+(?:\.\d+)?)\s*%[^.\n]{0,40}?pledg\w*)",
    re.IGNORECASE,
)


class NewsEventType(StrEnum):
    """Closed set of news and corporate-announcement event classes."""

    EARNINGS_SURPRISE = "EARNINGS_SURPRISE"
    ORDER_WIN = "ORDER_WIN"
    GUIDANCE_CHANGE = "GUIDANCE_CHANGE"
    PROMOTER_INSIDER = "PROMOTER_INSIDER"
    REGULATORY_LEGAL = "REGULATORY_LEGAL"
    M_AND_A = "M_AND_A"
    SECTOR_MACRO = "SECTOR_MACRO"
    NOISE = "NOISE"


class PromoterPledgeTier(StrEnum):
    """Promoter share-pledge severity tier."""

    NONE = "NONE"
    LOW_LT_10 = "LOW_LT_10"
    MED_10_30 = "MED_10_30"
    HIGH_GT_30 = "HIGH_GT_30"
    RISING_FAST = "RISING_FAST"


class AuditorFlag(StrEnum):
    """Auditor reporting hygiene and independence flag."""

    CLEAN = "CLEAN"
    DELAYED_RESULTS = "DELAYED_RESULTS"
    QUALIFIED_OPINION = "QUALIFIED_OPINION"
    AUDITOR_RESIGNED = "AUDITOR_RESIGNED"


class RegulatoryFlag(StrEnum):
    """Exchange / SEBI regulatory scrutiny flag."""

    NONE = "NONE"
    EXCHANGE_QUERY = "EXCHANGE_QUERY"
    SEBI_SHOW_CAUSE = "SEBI_SHOW_CAUSE"
    SEBI_ENFORCEMENT_OR_FORENSIC = "SEBI_ENFORCEMENT_OR_FORENSIC"


class CapitalAllocationFlag(StrEnum):
    """Capital allocation and minority-shareholder governance flag."""

    DISCIPLINED = "DISCIPLINED"
    NEUTRAL = "NEUTRAL"
    FREQUENT_DILUTION = "FREQUENT_DILUTION"
    RELATED_PARTY_CONCERN = "RELATED_PARTY_CONCERN"


class GuidanceTrackRecord(StrEnum):
    """Historical management guidance delivery track record."""

    BEATS_OR_MEETS = "BEATS_OR_MEETS"
    MIXED = "MIXED"
    CHRONIC_MISS = "CHRONIC_MISS"
    UNKNOWN = "UNKNOWN"


_SOURCE_TIERS: dict[str, int] = {
    "nse": 1,
    "bse": 1,
    "sebi": 1,
    "rbi": 1,
    "exchange_filing": 1,
    "nse_announcement": 1,
    "bse_announcement": 1,
    "press_release": 1,
    "reuters": 2,
    "bloomberg": 2,
    "economic_times": 2,
    "et": 2,
    "mint": 2,
    "livemint": 2,
    "business_standard": 2,
    "moneycontrol": 2,
    "cnbc_tv18": 2,
    "bq_prime": 2,
    "ndtv_profit": 2,
    "pti": 2,
}

_POSITIVE_WORDS: frozenset[str] = frozenset({
    "beat", "beats", "surge", "surges", "surged", "win", "wins", "won", "bags",
    "bagged", "awarded", "growth", "profit", "upgrade", "upgraded", "raises",
    "raised", "strong", "record", "approval", "approved", "expansion", "buyback",
    "outperform", "order", "contract",
})

_NEGATIVE_WORDS: frozenset[str] = frozenset({
    "miss", "missed", "misses", "loss", "losses", "fall", "falls", "fell",
    "drop", "drops", "dropped", "penalty", "fine", "fined", "probe", "fraud",
    "resigned", "resignation", "default", "defaulted", "downgrade", "downgraded",
    "cuts", "cut", "lowered", "delay", "delayed", "sebi", "ban", "debarred",
    "forensic", "litigation", "notice", "crash",
})

_PLEDGE_WEIGHTS: dict[PromoterPledgeTier, float] = {
    PromoterPledgeTier.NONE: 0.00,
    PromoterPledgeTier.LOW_LT_10: 0.20,
    PromoterPledgeTier.MED_10_30: 0.50,
    PromoterPledgeTier.HIGH_GT_30: 0.85,
    PromoterPledgeTier.RISING_FAST: 1.00,
}

_AUDITOR_WEIGHTS: dict[AuditorFlag, float] = {
    AuditorFlag.CLEAN: 0.00,
    AuditorFlag.DELAYED_RESULTS: 0.45,
    AuditorFlag.QUALIFIED_OPINION: 0.80,
    AuditorFlag.AUDITOR_RESIGNED: 1.00,
}

_REGULATORY_WEIGHTS: dict[RegulatoryFlag, float] = {
    RegulatoryFlag.NONE: 0.00,
    RegulatoryFlag.EXCHANGE_QUERY: 0.30,
    RegulatoryFlag.SEBI_SHOW_CAUSE: 0.75,
    RegulatoryFlag.SEBI_ENFORCEMENT_OR_FORENSIC: 1.00,
}

_CAP_ALLOC_WEIGHTS: dict[CapitalAllocationFlag, float] = {
    CapitalAllocationFlag.DISCIPLINED: 0.00,
    CapitalAllocationFlag.NEUTRAL: 0.20,
    CapitalAllocationFlag.FREQUENT_DILUTION: 0.70,
    CapitalAllocationFlag.RELATED_PARTY_CONCERN: 1.00,
}

_GUIDANCE_WEIGHTS: dict[GuidanceTrackRecord, float] = {
    GuidanceTrackRecord.BEATS_OR_MEETS: 0.00,
    GuidanceTrackRecord.UNKNOWN: 0.25,
    GuidanceTrackRecord.MIXED: 0.50,
    GuidanceTrackRecord.CHRONIC_MISS: 1.00,
}


def _ensure_utc(dt: datetime, *, label: str = "datetime") -> datetime:
    if dt.tzinfo is None:
        raise ValueError(f"{label} must be timezone-aware")
    return dt.astimezone(UTC)


def archive_raw_bytes(
    kind: str,
    raw_bytes: bytes,
    *,
    d: date,
    doc_id: str,
    raw_root: Path | None = None,
) -> Path:
    """Persist immutable raw bytes under `data/raw/{kind}/YYYY/MM/DD/{doc_id}.json` BEFORE parsing (I-07)."""
    root = Path(raw_root) if raw_root is not None else DEFAULT_RAW_ROOT
    safe_kind = re.sub(r"[^a-zA-Z0-9_.-]+", "_", kind).strip("._") or "misc"
    safe_doc = re.sub(r"[^a-zA-Z0-9_.-]+", "_", doc_id).strip("._") or "doc"
    out_dir = root / safe_kind / f"{d:%Y}" / f"{d:%m}" / f"{d:%d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{safe_doc}.json"
    path.write_bytes(raw_bytes)
    return path


def pit_knowledge_time(dissemination_utc: datetime, first_seen_utc: datetime) -> datetime:
    """Return PIT knowledge_time = max(dissemination_utc, first_seen_utc) in UTC.

    >>> from datetime import datetime, UTC, timedelta, timezone
    >>> ist = timezone(timedelta(hours=5, minutes=30))
    >>> dissem = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    >>> seen = datetime(2026, 12, 5, 15, 35, tzinfo=ist)
    >>> pit_knowledge_time(dissem, seen).isoformat()
    '2026-12-05T10:05:00+00:00'
    >>> pit_knowledge_time(seen, dissem).isoformat()
    '2026-12-05T10:05:00+00:00'
    """
    d_utc = _ensure_utc(dissemination_utc, label="dissemination_utc")
    s_utc = _ensure_utc(first_seen_utc, label="first_seen_utc")
    return max(d_utc, s_utc)


def _strip_json_fences(text: str) -> str:
    m = _CODE_FENCE_RE.match(text)
    return m.group(1) if m else text.strip()


def _call_gemini_cached(
    prompt: str,
    *,
    model: str = GEMINI_MODEL,
    api_key: str | None = None,
    cache_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Call Gemini generateContent REST endpoint with SHA-256 disk replay cache.

    Returns `(parsed_json_dict, degraded_mode)`. On cache hit, returns `(data, False)`
    even offline. When `api_key` is absent or the request/parse fails, returns
    `(None, True)` so the deterministic offline fallback takes over.
    """
    cdir = Path(cache_dir) if cache_dir is not None else DEFAULT_GEMINI_CACHE
    key_material = json.dumps({"model": model, "prompt": prompt}, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()
    cache_path = cdir / f"{digest}.json"

    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                return cached, False
        except (OSError, json.JSONDecodeError):
            pass

    if not api_key:
        return None, True

    url = GEMINI_ENDPOINT_TMPL.format(model=model)
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        raw_text = body["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(_strip_json_fences(raw_text))
        if not isinstance(parsed, dict):
            raise ValueError("Gemini response JSON root is not an object")
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        log.warning("Gemini call failed, using offline fallback: %s", exc)
        return None, True

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(parsed, sort_keys=True), encoding="utf-8")
    return parsed, False


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _compute_novelty(text: str, prior_docs_30d: Sequence[str]) -> tuple[float, int]:
    """Compute token-Jaccard novelty in [0, 1] against PIT prior docs only."""
    tokens = _tokenize(text)
    if not tokens or not prior_docs_30d:
        return (1.0, 0)
    max_sim = 0.0
    for prior in prior_docs_30d:
        ptokens = _tokenize(prior)
        if not ptokens:
            continue
        union_len = len(tokens | ptokens)
        if union_len > 0:
            sim = len(tokens & ptokens) / union_len
            if sim > max_sim:
                max_sim = sim
    novelty = max(0.0, min(1.0, round(1.0 - max_sim, 6)))
    is_dup = 1 if max_sim >= 0.80 else 0
    return novelty, is_dup


def _validate_symbol(candidates: Sequence[str], valid_symbols: set[str]) -> str:
    if not valid_symbols:
        return ""
    canonical = {s.upper(): s for s in valid_symbols}
    for cand in candidates:
        key = str(cand).strip().upper()
        if key in canonical:
            return canonical[key]
    return ""


def _offline_extract_news(
    headline: str,
    body: str,
    valid_symbols: set[str],
) -> tuple[str, NewsEventType, float, float]:
    combined = f"{headline}\n{body}"
    low = combined.lower()

    # Validate symbols strictly against valid_symbols (headline first, then body).
    tokens_upper = _TICKER_TOKEN_RE.findall(headline.upper()) + _TICKER_TOKEN_RE.findall(body.upper())
    symbol = _validate_symbol(tokens_upper, valid_symbols)

    if any(k in low for k in ("sebi", "show cause", "show-cause", "penalty", "lawsuit", "tribunal", "forensic", "antitrust", "rbi ", "debarred")):
        event_type = NewsEventType.REGULATORY_LEGAL
    elif any(k in low for k in ("promoter", "pledge", "insider", "bulk deal", "block deal", "stake sale", "stake buy", "sast")):
        event_type = NewsEventType.PROMOTER_INSIDER
    elif any(k in low for k in ("order win", "bags order", "bagged order", "awarded contract", "work order", "letter of award", "contract worth")):
        event_type = NewsEventType.ORDER_WIN
    elif any(k in low for k in ("q1", "q2", "q3", "q4", "quarterly results", "net profit", "ebitda", "earnings", "pat ", "revenue grew", "beat estimates", "missed estimates")):
        event_type = NewsEventType.EARNINGS_SURPRISE
    elif any(k in low for k in ("guidance", "outlook", "raises forecast", "cuts forecast", "revises target")):
        event_type = NewsEventType.GUIDANCE_CHANGE
    elif any(k in low for k in ("acquisition", "acquire", "merger", "demerger", "buyout", "amalgamation", "joint venture")):
        event_type = NewsEventType.M_AND_A
    elif any(k in low for k in ("gst", "tariff", "crude", "inflation", "repo rate", "export duty", "policy")):
        event_type = NewsEventType.SECTOR_MACRO
    else:
        event_type = NewsEventType.NOISE

    words = _TOKEN_RE.findall(low)
    pos = sum(1 for w in words if w in _POSITIVE_WORDS)
    neg = sum(1 for w in words if w in _NEGATIVE_WORDS)
    if pos == 0 and neg == 0:
        sentiment = 0.0
    else:
        sentiment = max(-1.0, min(1.0, round((pos - neg) / (pos + neg), 4)))

    if symbol and event_type != NewsEventType.NOISE:
        relevance = 0.75 if event_type == NewsEventType.SECTOR_MACRO else 0.85
    elif symbol:
        relevance = 0.30
    else:
        relevance = 0.10

    return symbol, event_type, sentiment, relevance


def _coerce_enum[E: StrEnum](enum_cls: type[E], raw: Any, default: E) -> E:
    if isinstance(raw, enum_cls):
        return raw
    if isinstance(raw, str):
        norm = raw.strip().upper()
        for member in enum_cls:
            if member.value == norm:
                return member
    return default


def extract_news_event(
    headline: str,
    body: str,
    *,
    source: str,
    url: str,
    dissemination_utc: datetime,
    first_seen_utc: datetime,
    valid_symbols: set[str],
    prior_docs_30d: Sequence[str] = (),
    api_key: str | None = None,
    cache_dir: Path | None = None,
    raw_root: Path | None = None,
) -> dict[str, Any]:
    """Archive raw news bytes first, classify event via cached Gemini or offline fallback, and return `nx.news_features` row + `degraded_mode`."""
    ts = _ensure_utc(dissemination_utc, label="dissemination_utc")
    seen = _ensure_utc(first_seen_utc, label="first_seen_utc")
    knowledge_time = pit_knowledge_time(ts, seen)
    latency_sec = max(0, int((knowledge_time - ts).total_seconds()))

    doc_id = hashlib.sha256(
        f"{source}|{url}|{headline}|{ts.isoformat()}".encode("utf-8")
    ).hexdigest()[:24]

    raw_payload = {
        "doc_id": doc_id,
        "source": source,
        "url": url,
        "headline": headline,
        "body": body,
        "dissemination_utc": ts.isoformat(),
        "first_seen_utc": seen.isoformat(),
    }
    archive_raw_bytes(
        "news",
        json.dumps(raw_payload, sort_keys=True, ensure_ascii=False).encode("utf-8"),
        d=ts.date(),
        doc_id=doc_id,
        raw_root=raw_root,
    )

    allowed_events = ", ".join(e.value for e in NewsEventType)
    prompt = (
        "Extract structured Indian equity news event metadata as JSON with keys: "
        f'"symbol" (primary NSE/BSE ticker or ""), "symbols" (array of tickers), '
        f'"event_type" (strictly one of: {allowed_events}), '
        '"sentiment" (float in [-1.0, 1.0]), "relevance" (float in [0.0, 1.0]).\n'
        f"Source: {source}\nHeadline: {headline}\nBody: {body}"
    )

    parsed, degraded_mode = _call_gemini_cached(
        prompt, model=GEMINI_MODEL, api_key=api_key, cache_dir=cache_dir
    )

    if parsed is not None:
        raw_syms: list[str] = []
        if parsed.get("symbol"):
            raw_syms.append(str(parsed["symbol"]))
        if isinstance(parsed.get("symbols"), list):
            raw_syms.extend(str(s) for s in parsed["symbols"])
        symbol = _validate_symbol(raw_syms, valid_symbols)
        event_type = _coerce_enum(NewsEventType, parsed.get("event_type"), NewsEventType.NOISE)
        try:
            sentiment = max(-1.0, min(1.0, float(parsed.get("sentiment", 0.0))))
        except (TypeError, ValueError):
            sentiment = 0.0
        try:
            relevance = max(0.0, min(1.0, float(parsed.get("relevance", 0.5))))
        except (TypeError, ValueError):
            relevance = 0.5
    else:
        symbol, event_type, sentiment, relevance = _offline_extract_news(
            headline, body, valid_symbols
        )

    novelty, is_duplicate = _compute_novelty(f"{headline} {body}", prior_docs_30d)
    source_tier = _SOURCE_TIERS.get(source.strip().lower(), 3)

    return {
        "ts": ts,
        "symbol": symbol,
        "doc_id": doc_id,
        "source": source,
        "source_tier": source_tier,
        "event_type": event_type.value,
        "sentiment": float(sentiment),
        "relevance": float(relevance),
        "novelty": float(novelty),
        "is_duplicate": int(is_duplicate),
        "headline": headline,
        "url": url,
        "latency_sec": latency_sec,
        "knowledge_time": knowledge_time,
        "degraded_mode": bool(degraded_mode),
    }


def compute_management_risk_score(
    *,
    promoter_pledge_tier: PromoterPledgeTier,
    auditor_flag: AuditorFlag,
    regulatory_flag: RegulatoryFlag,
    capital_allocation_flag: CapitalAllocationFlag,
    guidance_track_record: GuidanceTrackRecord,
) -> tuple[float, bool]:
    """Compute deterministic management governance risk score in [0.0, 1.0] and `avoid_gate`.

    `avoid_gate` is True when `score >= 0.70` OR on any immediate critical trigger:
    - `AUDITOR_RESIGNED`
    - `SEBI_ENFORCEMENT_OR_FORENSIC`
    - `RISING_FAST` promoter pledge paired with `RELATED_PARTY_CONCERN`

    >>> compute_management_risk_score(
    ...     promoter_pledge_tier=PromoterPledgeTier.NONE,
    ...     auditor_flag=AuditorFlag.CLEAN,
    ...     regulatory_flag=RegulatoryFlag.NONE,
    ...     capital_allocation_flag=CapitalAllocationFlag.DISCIPLINED,
    ...     guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    ... )
    (0.0, False)

    >>> compute_management_risk_score(
    ...     promoter_pledge_tier=PromoterPledgeTier.LOW_LT_10,
    ...     auditor_flag=AuditorFlag.CLEAN,
    ...     regulatory_flag=RegulatoryFlag.EXCHANGE_QUERY,
    ...     capital_allocation_flag=CapitalAllocationFlag.NEUTRAL,
    ...     guidance_track_record=GuidanceTrackRecord.UNKNOWN,
    ... )
    (0.18, False)

    >>> compute_management_risk_score(
    ...     promoter_pledge_tier=PromoterPledgeTier.NONE,
    ...     auditor_flag=AuditorFlag.AUDITOR_RESIGNED,
    ...     regulatory_flag=RegulatoryFlag.NONE,
    ...     capital_allocation_flag=CapitalAllocationFlag.DISCIPLINED,
    ...     guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    ... )
    (0.25, True)

    >>> compute_management_risk_score(
    ...     promoter_pledge_tier=PromoterPledgeTier.RISING_FAST,
    ...     auditor_flag=AuditorFlag.CLEAN,
    ...     regulatory_flag=RegulatoryFlag.NONE,
    ...     capital_allocation_flag=CapitalAllocationFlag.RELATED_PARTY_CONCERN,
    ...     guidance_track_record=GuidanceTrackRecord.BEATS_OR_MEETS,
    ... )
    (0.4, True)

    >>> compute_management_risk_score(
    ...     promoter_pledge_tier=PromoterPledgeTier.HIGH_GT_30,
    ...     auditor_flag=AuditorFlag.QUALIFIED_OPINION,
    ...     regulatory_flag=RegulatoryFlag.SEBI_SHOW_CAUSE,
    ...     capital_allocation_flag=CapitalAllocationFlag.FREQUENT_DILUTION,
    ...     guidance_track_record=GuidanceTrackRecord.CHRONIC_MISS,
    ... )
    (0.805, True)
    """
    pledge = PromoterPledgeTier(promoter_pledge_tier)
    auditor = AuditorFlag(auditor_flag)
    regulatory = RegulatoryFlag(regulatory_flag)
    cap_alloc = CapitalAllocationFlag(capital_allocation_flag)
    guidance = GuidanceTrackRecord(guidance_track_record)

    score = (
        0.25 * _PLEDGE_WEIGHTS[pledge]
        + 0.25 * _AUDITOR_WEIGHTS[auditor]
        + 0.25 * _REGULATORY_WEIGHTS[regulatory]
        + 0.15 * _CAP_ALLOC_WEIGHTS[cap_alloc]
        + 0.10 * _GUIDANCE_WEIGHTS[guidance]
    )
    score = max(0.0, min(1.0, round(score, 4)))

    critical_trigger = (
        auditor == AuditorFlag.AUDITOR_RESIGNED
        or regulatory == RegulatoryFlag.SEBI_ENFORCEMENT_OR_FORENSIC
        or (
            pledge == PromoterPledgeTier.RISING_FAST
            and cap_alloc == CapitalAllocationFlag.RELATED_PARTY_CONCERN
        )
    )
    avoid_gate = (score >= 0.70) or critical_trigger
    return score, avoid_gate


def _offline_extract_company_and_risk(
    filing_text: str,
) -> tuple[
    str,
    list[str],
    list[str],
    PromoterPledgeTier,
    AuditorFlag,
    RegulatoryFlag,
    CapitalAllocationFlag,
    GuidanceTrackRecord,
    str,
]:
    low = filing_text.lower()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", filing_text.strip()) if s.strip()]
    business_summary = sentences[0][:280] if sentences else filing_text.strip()[:280]

    # Promoter pledge tier
    if any(k in low for k in ("pledge increased", "rising pledge", "pledge rose", "additional pledge", "pledge surged")):
        pledge = PromoterPledgeTier.RISING_FAST
    else:
        pct_matches = [float(g1 or g2) for g1, g2 in _PLEDGE_PCT_RE.findall(filing_text)]
        max_pct = max(pct_matches, default=-1.0)
        if max_pct > 30.0 or "high pledge" in low:
            pledge = PromoterPledgeTier.HIGH_GT_30
        elif max_pct >= 10.0:
            pledge = PromoterPledgeTier.MED_10_30
        elif max_pct > 0.0:
            pledge = PromoterPledgeTier.LOW_LT_10
        else:
            pledge = PromoterPledgeTier.NONE

    # Auditor flag
    if any(k in low for k in ("auditor resigned", "resignation of auditor", "statutory auditor resigned")):
        auditor = AuditorFlag.AUDITOR_RESIGNED
    elif any(k in low for k in ("qualified opinion", "adverse opinion", "emphasis of matter")):
        auditor = AuditorFlag.QUALIFIED_OPINION
    elif any(k in low for k in ("delayed results", "delay in filing", "extension for filing")):
        auditor = AuditorFlag.DELAYED_RESULTS
    else:
        auditor = AuditorFlag.CLEAN

    # Regulatory flag
    if any(k in low for k in ("forensic audit", "sebi enforcement", "adjudication order", "debarred by sebi", "sebi ban")):
        regulatory = RegulatoryFlag.SEBI_ENFORCEMENT_OR_FORENSIC
    elif any(k in low for k in ("show cause", "show-cause", "sebi notice")):
        regulatory = RegulatoryFlag.SEBI_SHOW_CAUSE
    elif any(k in low for k in ("exchange query", "nse query", "bse query", "clarification sought")):
        regulatory = RegulatoryFlag.EXCHANGE_QUERY
    else:
        regulatory = RegulatoryFlag.NONE

    # Capital allocation flag
    if any(k in low for k in ("related party", "related-party", "rpt concern", "loan to promoter", "diversion of funds")):
        cap_alloc = CapitalAllocationFlag.RELATED_PARTY_CONCERN
    elif any(k in low for k in ("frequent dilution", "equity dilution", "preferential allotment", "qip")):
        cap_alloc = CapitalAllocationFlag.FREQUENT_DILUTION
    elif any(k in low for k in ("debt-free", "debt free", "buyback", "dividend payout", "disciplined capital")):
        cap_alloc = CapitalAllocationFlag.DISCIPLINED
    else:
        cap_alloc = CapitalAllocationFlag.NEUTRAL

    # Guidance track record
    if any(k in low for k in ("missed guidance", "chronic miss", "cut guidance", "lowered guidance")):
        guidance = GuidanceTrackRecord.CHRONIC_MISS
    elif any(k in low for k in ("mixed guidance", "in-line", "in line")):
        guidance = GuidanceTrackRecord.MIXED
    elif any(k in low for k in ("beat guidance", "beats guidance", "met guidance", "raised guidance", "ahead of guidance")):
        guidance = GuidanceTrackRecord.BEATS_OR_MEETS
    else:
        guidance = GuidanceTrackRecord.UNKNOWN

    catalysts = [
        s[:200]
        for s in sentences
        if any(k in s.lower() for k in ("order", "expansion", "capacity", "launch", "approval", "growth", "buyback"))
    ][:5]
    risk_keywords = (
        "pledge", "auditor", "resigned", "qualified", "sebi", "forensic",
        "show cause", "related party", "dilution", "missed guidance", "query", "delay",
    )
    risks = [s[:200] for s in sentences if any(k in s.lower() for k in risk_keywords)][:5]
    evidence_excerpt = " | ".join(risks)[:500] if risks else business_summary[:280]

    return (
        business_summary,
        catalysts,
        risks,
        pledge,
        auditor,
        regulatory,
        cap_alloc,
        guidance,
        evidence_excerpt,
    )


def extract_company_and_management_risk(
    filing_text: str,
    *,
    symbol: str,
    as_of_quarter: date,
    as_of_date: date,
    filed_at_utc: datetime,
    first_seen_utc: datetime,
    source: str = "exchange_filing",
    api_key: str | None = None,
    cache_dir: Path | None = None,
    raw_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Archive raw filing bytes first, extract company profile & governance flags, and score risk deterministically."""
    filed_utc = _ensure_utc(filed_at_utc, label="filed_at_utc")
    seen_utc = _ensure_utc(first_seen_utc, label="first_seen_utc")
    knowledge_time = pit_knowledge_time(filed_utc, seen_utc)

    clean_symbol = symbol.strip().upper()
    doc_id = hashlib.sha256(
        f"{clean_symbol}|{as_of_quarter.isoformat()}|{as_of_date.isoformat()}|{source}|{filing_text}".encode("utf-8")
    ).hexdigest()[:24]

    raw_payload = {
        "doc_id": doc_id,
        "symbol": clean_symbol,
        "as_of_quarter": as_of_quarter.isoformat(),
        "as_of_date": as_of_date.isoformat(),
        "filed_at_utc": filed_utc.isoformat(),
        "first_seen_utc": seen_utc.isoformat(),
        "source": source,
        "filing_text": filing_text,
    }
    archive_raw_bytes(
        "filings",
        json.dumps(raw_payload, sort_keys=True, ensure_ascii=False).encode("utf-8"),
        d=as_of_date,
        doc_id=doc_id,
        raw_root=raw_root,
    )

    prompt = (
        "Extract company intelligence and management governance flags for an Indian listed equity as JSON with keys: "
        '"business_summary" (concise string), "catalysts" (array of strings), "risks" (array of strings), '
        f'"promoter_pledge_tier" (one of: {", ".join(e.value for e in PromoterPledgeTier)}), '
        f'"auditor_flag" (one of: {", ".join(e.value for e in AuditorFlag)}), '
        f'"regulatory_flag" (one of: {", ".join(e.value for e in RegulatoryFlag)}), '
        f'"capital_allocation_flag" (one of: {", ".join(e.value for e in CapitalAllocationFlag)}), '
        f'"guidance_track_record" (one of: {", ".join(e.value for e in GuidanceTrackRecord)}), '
        '"evidence_excerpt" (verbatim short quote supporting the flags).\n'
        f"Symbol: {clean_symbol}\nSource: {source}\nFiling:\n{filing_text}"
    )

    parsed, degraded_mode = _call_gemini_cached(
        prompt, model=GEMINI_MODEL, api_key=api_key, cache_dir=cache_dir
    )

    if parsed is not None:
        business_summary = str(parsed.get("business_summary") or "").strip() or filing_text.strip()[:280]
        raw_cat = parsed.get("catalysts")
        catalysts = [str(x) for x in raw_cat] if isinstance(raw_cat, list) else []
        raw_risks = parsed.get("risks")
        risks = [str(x) for x in raw_risks] if isinstance(raw_risks, list) else []
        pledge = _coerce_enum(PromoterPledgeTier, parsed.get("promoter_pledge_tier"), PromoterPledgeTier.NONE)
        auditor = _coerce_enum(AuditorFlag, parsed.get("auditor_flag"), AuditorFlag.CLEAN)
        regulatory = _coerce_enum(RegulatoryFlag, parsed.get("regulatory_flag"), RegulatoryFlag.NONE)
        cap_alloc = _coerce_enum(CapitalAllocationFlag, parsed.get("capital_allocation_flag"), CapitalAllocationFlag.NEUTRAL)
        guidance = _coerce_enum(GuidanceTrackRecord, parsed.get("guidance_track_record"), GuidanceTrackRecord.UNKNOWN)
        evidence_excerpt = str(parsed.get("evidence_excerpt") or "").strip()
    else:
        (
            business_summary,
            catalysts,
            risks,
            pledge,
            auditor,
            regulatory,
            cap_alloc,
            guidance,
            evidence_excerpt,
        ) = _offline_extract_company_and_risk(filing_text)

    mgmt_risk_score, avoid_gate = compute_management_risk_score(
        promoter_pledge_tier=pledge,
        auditor_flag=auditor,
        regulatory_flag=regulatory,
        capital_allocation_flag=cap_alloc,
        guidance_track_record=guidance,
    )

    company_profile_row: dict[str, Any] = {
        "symbol": clean_symbol,
        "as_of_quarter": as_of_quarter,
        "business_summary": business_summary,
        "catalysts": catalysts,
        "risks": risks,
        "source": source,
        "filed_at": filed_utc,
        "knowledge_time": knowledge_time,
    }
    management_risk_row: dict[str, Any] = {
        "symbol": clean_symbol,
        "as_of_date": as_of_date,
        "promoter_pledge_tier": pledge.value,
        "auditor_flag": auditor.value,
        "regulatory_flag": regulatory.value,
        "capital_allocation_flag": cap_alloc.value,
        "guidance_track_record": guidance.value,
        "mgmt_risk_score": float(mgmt_risk_score),
        "avoid_gate": bool(avoid_gate),
        "evidence_excerpt": evidence_excerpt,
        "degraded_mode": bool(degraded_mode),
        "knowledge_time": knowledge_time,
    }
    return company_profile_row, management_risk_row


def _to_utc_dt(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
    raise TypeError(f"expected datetime, got {type(val).__name__}")


def build_news_feature_panel(
    news_rows: pl.DataFrame,
    mgmt_rows: pl.DataFrame,
    *,
    as_of_d: date,
) -> pl.DataFrame:
    """Build PIT-safe per-symbol trailing 1d/5d/20d decayed news features joined with latest management risk."""
    cutoff_utc = datetime(as_of_d.year, as_of_d.month, as_of_d.day, 23, 59, 59, 999999, tzinfo=UTC)

    # Filter & deduplicate news rows strictly PIT.
    dedup_news: dict[str, dict[str, Any]] = {}
    if news_rows.height > 0:
        for row in news_rows.to_dicts():
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            kt = _to_utc_dt(row["knowledge_time"])
            ts = _to_utc_dt(row["ts"])
            if kt > cutoff_utc or ts > cutoff_utc:
                continue
            doc_id = str(row.get("doc_id") or f"{sym}|{ts.isoformat()}|{row.get('headline', '')}")
            prev = dedup_news.get(doc_id)
            if prev is None or kt >= prev["_kt"]:
                dedup_news[doc_id] = {**row, "symbol": sym, "_kt": kt, "_ts": ts}

    by_sym_news: dict[str, list[dict[str, Any]]] = {}
    for row in dedup_news.values():
        if int(row.get("is_duplicate", 0) or 0) == 1:
            continue
        by_sym_news.setdefault(row["symbol"], []).append(row)

    # Filter mgmt_rows strictly PIT and keep latest (as_of_date, knowledge_time) per symbol.
    latest_mgmt: dict[str, tuple[tuple[date, datetime], dict[str, Any]]] = {}
    if mgmt_rows.height > 0:
        for row in mgmt_rows.to_dicts():
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            kt = _to_utc_dt(row["knowledge_time"])
            row_d = row["as_of_date"]
            if isinstance(row_d, datetime):
                row_d = row_d.date()
            if kt > cutoff_utc or row_d > as_of_d:
                continue
            key = (row_d, kt)
            prev = latest_mgmt.get(sym)
            if prev is None or key >= prev[0]:
                latest_mgmt[sym] = (key, row)

    all_symbols = sorted(set(by_sym_news.keys()) | set(latest_mgmt.keys()))
    schema: dict[str, Any] = {
        "symbol": pl.String,
        "as_of_d": pl.Date,
        "sentiment_1d": pl.Float64,
        "sentiment_5d": pl.Float64,
        "sentiment_20d": pl.Float64,
        "materiality_1d": pl.Float64,
        "materiality_5d": pl.Float64,
        "materiality_20d": pl.Float64,
        "event_count_1d": pl.UInt32,
        "event_count_5d": pl.UInt32,
        "event_count_20d": pl.UInt32,
        "mgmt_risk_score": pl.Float64,
        "avoid_gate": pl.Boolean,
    }
    if not all_symbols:
        return pl.DataFrame(schema=schema)

    panel_rows: list[dict[str, Any]] = []
    for sym in all_symbols:
        events = by_sym_news.get(sym, [])
        out: dict[str, Any] = {"symbol": sym, "as_of_d": as_of_d}

        for window_days in (1, 5, 20):
            half_life = max(0.5, window_days / 2.0)
            w_sum = 0.0
            sent_num = 0.0
            mat_sum = 0.0
            cnt = 0
            for ev in events:
                age_days = max(0.0, (cutoff_utc - ev["_ts"]).total_seconds() / 86400.0)
                if age_days > float(window_days):
                    continue
                cnt += 1
                rel = float(ev.get("relevance", 0.0) or 0.0)
                nov = float(ev.get("novelty", 1.0) or 0.0)
                sent = float(ev.get("sentiment", 0.0) or 0.0)
                decay = math.exp(-math.log(2.0) * age_days / half_life)
                mat = rel * nov * decay
                w_sum += mat
                sent_num += sent * mat
                mat_sum += mat

            out[f"sentiment_{window_days}d"] = round(sent_num / w_sum, 6) if w_sum > 0.0 else 0.0
            out[f"materiality_{window_days}d"] = round(mat_sum, 6)
            out[f"event_count_{window_days}d"] = cnt

        mgmt_entry = latest_mgmt.get(sym)
        if mgmt_entry is not None:
            mrow = mgmt_entry[1]
            out["mgmt_risk_score"] = float(mrow["mgmt_risk_score"])
            out["avoid_gate"] = bool(mrow["avoid_gate"])
        else:
            out["mgmt_risk_score"] = None
            out["avoid_gate"] = False

        panel_rows.append(out)

    return pl.DataFrame(panel_rows, schema=schema)


def evaluate_news_ablation_gate(
    *,
    rank_ic: float,
    bss_price_only: float,
    bss_with_news: float,
    n_eff: float,
) -> tuple[str, dict[str, float]]:
    """Evaluate M7 news ablation gate: PROMOTE iff n_eff >= 30, rank_ic >= 0.020, and delta_bss > 0.

    >>> decision, metrics = evaluate_news_ablation_gate(
    ...     rank_ic=0.025, bss_price_only=0.10, bss_with_news=0.12, n_eff=40.0
    ... )
    >>> decision
    'PROMOTE'
    >>> round(metrics['delta_bss'], 4)
    0.02
    >>> evaluate_news_ablation_gate(
    ...     rank_ic=0.019, bss_price_only=0.10, bss_with_news=0.12, n_eff=40.0
    ... )[0]
    'DISPLAY_ONLY'
    >>> evaluate_news_ablation_gate(
    ...     rank_ic=0.030, bss_price_only=0.12, bss_with_news=0.12, n_eff=40.0
    ... )[0]
    'DISPLAY_ONLY'
    >>> evaluate_news_ablation_gate(
    ...     rank_ic=0.030, bss_price_only=0.10, bss_with_news=0.15, n_eff=29.0
    ... )[0]
    'DISPLAY_ONLY'
    """
    delta_bss = float(bss_with_news) - float(bss_price_only)
    metrics = {
        "rank_ic": float(rank_ic),
        "bss_price_only": float(bss_price_only),
        "bss_with_news": float(bss_with_news),
        "delta_bss": delta_bss,
        "n_eff": float(n_eff),
    }
    if n_eff >= 30.0 and rank_ic >= 0.020 and delta_bss > 0.0:
        return ("PROMOTE", metrics)
    return ("DISPLAY_ONLY", metrics)
