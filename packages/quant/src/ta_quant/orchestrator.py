"""Phase 4 Lean Gemini Orchestrator & V2 Numeric Dossier Validator.

Governing principles enforced here:
  - Principle #1: The LLM never computes a number. Every price, stop, target,
    size, cost, probability, and portfolio figure is pre-computed in Python and
    frozen in the candidate dossier.
  - Invariant P-07 / Validator V2: Every numeric literal emitted in LLM prose
    must match a number in the candidate dossier's ``allowed_numbers`` within
    relative tolerance (default 0.5%), or an exact small integer count <= 20
    present in the dossier. Any violation rejects the LLM decision and triggers
    a deterministic fallback for that candidate.
  - Invariant P-09: Every LLM-touched output and generation record carries
    ``degraded_mode`` and ``model_tier``.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from ta_core.enums import Action, ReasonCode

if TYPE_CHECKING:
    from ta_ledger.risk import Portfolio

__all__ = [
    "DEFAULT_CACHE_DIR",
    "GEMINI_MODEL",
    "MODEL_TIER_GEMINI",
    "MODEL_TIER_OFFLINE",
    "build_candidate_dossier",
    "extract_numeric_literals",
    "run_lean_orchestrator",
    "validate_orchestrator_output",
]

GEMINI_MODEL: str = "gemini-2.5-pro"
GEMINI_ENDPOINT: str = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
)
MODEL_TIER_GEMINI: str = "GEMINI_2_5_PRO"
MODEL_TIER_OFFLINE: str = "OFFLINE_FALLBACK"
DEFAULT_CACHE_DIR: Path = Path("data/raw/gemini_cache")
PROMPT_VERSION: str = "lean-orchestrator-v1"

_VALID_REASON_CODES: frozenset[str] = frozenset(r.value for r in ReasonCode)
_ALLOWED_ORCHESTRATOR_ACTIONS: frozenset[str] = frozenset({
    Action.BUY.value,
    Action.WATCH.value,
    Action.AVOID.value,
})

# Date tokens such as 2026-12-04, 2026-12-04T15:30:00Z, 04/12/2026, 04-12-2026.
_DATE_RE = re.compile(
    r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    r"|\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b"
)

# Currency prefixes immediately preceding a numeric literal (e.g. ₹50,000, Rs. 1,23,456.70, INR 50,000).
_CURRENCY_PREFIX_RE = re.compile(r"(?<![A-Za-z])(?:₹|Rs\.?|INR)\s*(?=[+-]?\d)")

# Alphanumeric rule/version/model codes (e.g. P-07, RISK-01, V2, M4, gemini-2.5-pro).
_CODE_TOKEN_RE = re.compile(r"\b[A-Za-z]+[-_]?\d+(?:\.\d+)?(?:[-_.][A-Za-z0-9]+)*\b")

# Signed or unsigned numbers with Indian/Western comma grouping or plain decimals.
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.,])"
    r"(?P<sign>-)?"
    r"(?P<num>\d{1,3}(?:,\d{2,3})*,\d{3}(?:\.\d+)?|\d+(?:\.\d+)?)"
)


def extract_numeric_literals(text: str) -> list[float]:
    """Extract numeric literals from financial prose, handling Indian formatting.

    Supports Indian comma grouping (``1,23,456.70``), currency markers
    (``₹``, ``Rs``, ``Rs.``, ``INR``), and percentages (``12.5%``), while
    ignoring date tokens like ``2026-12-04`` and rule/model codes like ``P-07``.

    >>> extract_numeric_literals("Buy ₹50,000 (12.5%) up to 1,23,456.70 as of 2026-12-04")
    [50000.0, 12.5, 123456.7]
    >>> extract_numeric_literals("Entry Rs. 1,000-1,020, SHAP -0.12, rule P-07")
    [1000.0, 1020.0, -0.12]
    """
    if not text:
        return []
    cleaned = _DATE_RE.sub(" ", text)
    cleaned = _CURRENCY_PREFIX_RE.sub(" ", cleaned)
    cleaned = _CODE_TOKEN_RE.sub(" ", cleaned)

    out: list[float] = []
    for match in _NUMBER_RE.finditer(cleaned):
        raw = match.group("num").replace(",", "")
        val = float(raw)
        if match.group("sign"):
            val = -val
        if math.isfinite(val):
            out.append(val)
    return out


def validate_orchestrator_output(
    rationale: str,
    allowed_numbers: Sequence[float],
    *,
    tolerance: float = 0.005,
) -> tuple[bool, list[float]]:
    """Invariant P-07 / Validator V2: verify every number in ``rationale`` is grounded.

    Returns ``(True, [])`` iff every numeric literal extracted from ``rationale``
    matches at least one finite entry in ``allowed_numbers`` within relative
    ``tolerance`` (default ``0.005`` = 0.5%) or as an exact small integer count
    ``<= 20`` present in ``allowed_numbers``. Otherwise returns
    ``(False, offending_numbers)``.

    >>> validate_orchestrator_output("Buy 50 shares at ₹1,000 (14.5%)", [50.0, 1000.0, 14.5])
    (True, [])
    >>> validate_orchestrator_output("Buy 50 shares at ₹1,005", [50.0, 1000.0])
    (True, [])
    >>> validate_orchestrator_output("Buy 50 shares at ₹1,250", [50.0, 1000.0])
    (False, [1250.0])
    """
    if tolerance < 0:
        raise ValueError(f"tolerance must be >= 0, got {tolerance}")

    extracted = extract_numeric_literals(rationale)
    if not extracted:
        return True, []

    finite_allowed = [float(a) for a in allowed_numbers if math.isfinite(float(a))]
    offending: list[float] = []

    for num in extracted:
        matched = False
        for ref in finite_allowed:
            if float(num).is_integer() and 0 <= num <= 20 and num == ref:
                matched = True
                break
            if ref == 0.0:
                if num == 0.0:
                    matched = True
                    break
            elif abs(num - ref) <= tolerance * abs(ref) + 1e-12:
                matched = True
                break
        if not matched:
            offending.append(num)

    return len(offending) == 0, offending


def _normalize_shap_drivers(raw: Any) -> list[dict[str, Any]]:
    """Normalize SHAP driver inputs into a deterministic sorted list of dicts."""
    items: list[dict[str, Any]] = []
    if isinstance(raw, Mapping):
        for feat, val in raw.items():
            fval = float(val)
            if math.isfinite(fval):
                items.append({"feature": str(feat), "value": round(fval, 6)})
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for entry in raw:
            if isinstance(entry, Mapping):
                feat = str(entry.get("feature", entry.get("name", "")))
                val = entry.get("value", entry.get("shap", entry.get("contribution", 0.0)))
                fval = float(val)
                if feat and math.isfinite(fval):
                    items.append({"feature": feat, "value": round(fval, 6)})
            elif isinstance(entry, Sequence) and len(entry) >= 2 and not isinstance(entry, (str, bytes)):
                feat = str(entry[0])
                fval = float(entry[1])
                if feat and math.isfinite(fval):
                    items.append({"feature": feat, "value": round(fval, 6)})

    items.sort(key=lambda d: (-abs(float(d["value"])), str(d["feature"])))
    return items


def _normalize_news(recent_news: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalize recent news records into a deterministic list of sorted-key dicts."""
    normalized: list[dict[str, Any]] = []
    for item in recent_news:
        rec: dict[str, Any] = {}
        if "published_at" in item:
            rec["published_at"] = str(item["published_at"])
        elif "date" in item:
            rec["date"] = str(item["date"])
        if "title" in item:
            rec["title"] = str(item["title"])
        elif "headline" in item:
            rec["headline"] = str(item["headline"])
        if "sentiment" in item and item["sentiment"] is not None:
            sval = float(item["sentiment"])
            if math.isfinite(sval):
                rec["sentiment"] = round(sval, 6)
        if "source" in item:
            rec["source"] = str(item["source"])
        if rec:
            normalized.append(dict(sorted(rec.items())))
    return normalized


def _add_allowed(nums: set[float], value: float | None, *, include_pct: bool = False) -> None:
    if value is None:
        return
    fval = float(value)
    if not math.isfinite(fval):
        return
    nums.add(fval)
    if fval < 0:
        nums.add(abs(fval))
    if include_pct and 0.0 <= fval <= 1.0:
        nums.add(round(fval * 100.0, 6))


def build_candidate_dossier(
    candidate: Mapping[str, Any],
    *,
    portfolio: Portfolio,
    ml_pred: Mapping[str, Any] | None = None,
    mgmt_risk: Mapping[str, Any] | None = None,
    recent_news: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a byte-stable candidate dossier with grounded ``allowed_numbers``.

    Every numeric value the LLM is allowed to cite is computed here and placed
    into the sorted ``allowed_numbers`` list for Validator V2 enforcement.
    """
    symbol = str(candidate.get("symbol", "")).strip()
    fallback_entry = candidate.get("entry", candidate.get("price", 0.0))
    entry_lo = round(float(candidate.get("entry_lo", fallback_entry) or 0.0), 4)
    entry_hi = round(float(candidate.get("entry_hi", fallback_entry) or 0.0), 4)
    stop = round(float(candidate.get("stop", 0.0) or 0.0), 4)
    target = round(float(candidate.get("target", 0.0) or 0.0), 4)
    qty = int(candidate.get("qty", 0) or 0)
    raw_notional = candidate.get("notional")
    if raw_notional is None:
        notional = round(qty * entry_hi, 2)
    else:
        notional = round(float(raw_notional), 2)
    cost_bps = round(float(candidate.get("cost_bps", 0.0) or 0.0), 4)

    p_ml: float | None = None
    if ml_pred is not None:
        for key in ("p_ml", "prob", "p_up"):
            if key in ml_pred and ml_pred[key] is not None:
                p_ml = round(float(ml_pred[key]), 6)
                break
    elif candidate.get("p_ml") is not None:
        p_ml = round(float(candidate["p_ml"]), 6)

    shap_source = ml_pred.get("shap_drivers") if ml_pred is not None else candidate.get("shap_drivers")
    shap_drivers = _normalize_shap_drivers(shap_source)

    mgmt_risk_score: float | None = None
    avoid_gate = False
    if mgmt_risk is not None:
        avoid_gate = bool(mgmt_risk.get("avoid_gate", False))
        for key in ("mgmt_risk_score", "risk_score", "score"):
            if key in mgmt_risk and mgmt_risk[key] is not None:
                mgmt_risk_score = round(float(mgmt_risk[key]), 6)
                break

    equity = round(float(portfolio.equity), 2)
    cash = round(float(portfolio.cash), 2)
    heat_pct = round(float(portfolio.heat_pct), 6)
    normalized_news = _normalize_news(recent_news)

    nums: set[float] = set()
    _add_allowed(nums, entry_lo)
    _add_allowed(nums, entry_hi)
    _add_allowed(nums, stop)
    _add_allowed(nums, target)
    _add_allowed(nums, qty)
    _add_allowed(nums, notional)
    _add_allowed(nums, cost_bps)
    _add_allowed(nums, p_ml, include_pct=True)
    for drv in shap_drivers:
        _add_allowed(nums, drv["value"])
    _add_allowed(nums, mgmt_risk_score, include_pct=True)
    _add_allowed(nums, equity)
    _add_allowed(nums, cash)
    _add_allowed(nums, heat_pct, include_pct=True)
    if normalized_news:
        _add_allowed(nums, len(normalized_news))
        for item in normalized_news:
            if "sentiment" in item:
                _add_allowed(nums, item["sentiment"])

    allowed_numbers = sorted(nums)

    return {
        "symbol": symbol,
        "entry_lo": entry_lo,
        "entry_hi": entry_hi,
        "stop": stop,
        "target": target,
        "qty": qty,
        "notional": notional,
        "cost_bps": cost_bps,
        "p_ml": p_ml,
        "shap_drivers": shap_drivers,
        "mgmt_risk_score": mgmt_risk_score,
        "avoid_gate": avoid_gate,
        "equity": equity,
        "cash": cash,
        "heat_pct": heat_pct,
        "recent_news": normalized_news,
        "allowed_numbers": allowed_numbers,
    }


def _candidate_sort_key(
    candidate: Mapping[str, Any],
    ml_preds: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[float, float, float, str]:
    """Deterministic ranking with alphabetical symbol tie-breaking."""
    sym = str(candidate.get("symbol", "")).strip()
    pred = (ml_preds or {}).get(sym) or {}
    score = float(candidate.get("score", 0.0) or 0.0)
    p_ml = 0.0
    for key in ("p_ml", "prob", "p_up"):
        if key in pred and pred[key] is not None:
            p_ml = float(pred[key])
            break
    else:
        if candidate.get("p_ml") is not None:
            p_ml = float(candidate["p_ml"])
    raw_rank = float(candidate.get("rank", 0) or 0)
    rank_key = raw_rank if raw_rank > 0 else float("inf")
    return (-score, -p_ml, rank_key, sym)


def _valid_candidate_reasons(candidate: Mapping[str, Any]) -> list[str]:
    raw = candidate.get("reason_codes", candidate.get("reasons", ()))
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    if isinstance(raw, Sequence):
        for code in raw:
            s = str(code)
            if s in _VALID_REASON_CODES and s not in out:
                out.append(s)
    return out


def _deterministic_decision(
    dossier: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    model_tier: str,
    degraded_mode: bool,
    fallback_used: bool,
    v2_valid: bool = True,
) -> dict[str, Any]:
    """Build a deterministic, V2-compliant, immutable-risk decision for one candidate."""
    sym = str(dossier["symbol"])
    stop = float(dossier["stop"])
    target = float(dossier["target"])
    entry_lo = float(dossier["entry_lo"])
    entry_hi = float(dossier["entry_hi"])
    base_qty = int(dossier["qty"])
    base_notional = float(dossier["notional"])
    p_ml = dossier["p_ml"]

    if dossier["avoid_gate"]:
        score_str = (
            f" (mgmt_risk_score {dossier['mgmt_risk_score']})"
            if dossier["mgmt_risk_score"] is not None
            else ""
        )
        rationale = (
            f"{sym} vetoed to WATCH due to governance avoid_gate{score_str}; "
            f"entry {entry_lo}-{entry_hi}, stop {stop}, target {target}."
        )
        return {
            "symbol": sym,
            "action": Action.WATCH.value,
            "decision": "VETO_TO_WATCH",
            "vetoed": True,
            "reason_codes": [ReasonCode.REGIME_RISK_OFF.value],
            "reason_code": ReasonCode.REGIME_RISK_OFF.value,
            "qty": 0,
            "notional": 0.0,
            "entry_lo": entry_lo,
            "entry_hi": entry_hi,
            "stop": stop,
            "target": target,
            "confidence": float(p_ml) if p_ml is not None else 0.0,
            "rationale": rationale,
            "v2_valid": True,
            "fallback_used": fallback_used,
            "degraded_mode": degraded_mode,
            "model_tier": model_tier,
        }

    req_action = str(candidate.get("action", Action.BUY.value)).upper()
    if base_qty > 0 and req_action == Action.BUY.value:
        action = Action.BUY.value
        decision_label = "APPROVE"
        qty = base_qty
        notional = base_notional
    else:
        action = Action.AVOID.value if req_action == Action.AVOID.value else Action.WATCH.value
        decision_label = action
        qty = 0
        notional = 0.0

    reasons = _valid_candidate_reasons(candidate)
    if not reasons:
        reasons = [
            ReasonCode.MULTI_HORIZON_MOMENTUM.value
            if (p_ml is not None and p_ml >= 0.5)
            else ReasonCode.STOP_DISCIPLINE.value
        ]

    prob_clause = f", p_ml {p_ml}" if p_ml is not None else ""
    rationale = (
        f"{sym} {action} {qty} shares (notional ₹{notional:,.2f}) at entry "
        f"₹{entry_lo}-₹{entry_hi}, stop ₹{stop}, target ₹{target}, "
        f"cost {dossier['cost_bps']} bps{prob_clause}."
    )
    return {
        "symbol": sym,
        "action": action,
        "decision": decision_label,
        "vetoed": False,
        "reason_codes": reasons,
        "reason_code": reasons[0],
        "qty": qty,
        "notional": notional,
        "entry_lo": entry_lo,
        "entry_hi": entry_hi,
        "stop": stop,
        "target": target,
        "confidence": float(p_ml) if p_ml is not None else 0.5,
        "rationale": rationale,
        "v2_valid": v2_valid,
        "fallback_used": fallback_used,
        "degraded_mode": degraded_mode,
        "model_tier": model_tier,
    }


def _offline_pm_desk_note(
    decisions: Sequence[Mapping[str, Any]],
    portfolio: Portfolio,
) -> str:
    buys = sum(1 for d in decisions if d["action"] == Action.BUY.value)
    vetoed = sum(1 for d in decisions if d["vetoed"])
    return (
        f"Desk summary: {len(decisions)} candidates reviewed ({buys} BUY, {vetoed} vetoed); "
        f"equity ₹{float(portfolio.equity):,.2f}, cash ₹{float(portfolio.cash):,.2f}, "
        f"heat {float(portfolio.heat_pct) * 100.0:.2f}%."
    )


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped


def _extract_gemini_json(body: Mapping[str, Any]) -> dict[str, Any]:
    """Parse either direct orchestrator JSON or Gemini generateContent envelope."""
    if "decisions" in body:
        return dict(body)
    candidates = body.get("candidates")
    if not isinstance(candidates, Sequence) or not candidates:
        raise ValueError("Gemini response missing candidates")
    parts = candidates[0].get("content", {}).get("parts", ())
    if not parts:
        raise ValueError("Gemini response missing content parts")
    text = str(parts[0].get("text", ""))
    parsed = json.loads(_strip_json_fences(text))
    if not isinstance(parsed, dict):
        raise TypeError("Gemini response payload is not a JSON object")
    return parsed


def _build_gemini_prompts(
    dossiers: Sequence[Mapping[str, Any]],
    portfolio: Portfolio,
) -> tuple[str, str]:
    system_prompt = (
        "You are a disciplined Indian equities portfolio orchestrator. "
        "Never invent or alter numbers: every number in your rationale and pm_desk_note "
        "must match a value in the candidate dossier's allowed_numbers within 0.5%. "
        "Never increase qty or lower stop. "
        f"Use only closed ReasonCode values: {sorted(_VALID_REASON_CODES)}. "
        "Return strict JSON with keys 'decisions' (list of {symbol, action, reason_codes, "
        "confidence, rationale}) and 'pm_desk_note' (string)."
    )
    payload = {
        "portfolio": {
            "equity": round(float(portfolio.equity), 2),
            "cash": round(float(portfolio.cash), 2),
            "heat_pct": round(float(portfolio.heat_pct), 6),
        },
        "dossiers": list(dossiers),
    }
    user_prompt = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return system_prompt, user_prompt


def _call_gemini_cached(
    dossiers: Sequence[Mapping[str, Any]],
    portfolio: Portfolio,
    *,
    api_key: str,
    cache_dir: Path,
) -> tuple[dict[str, Any] | None, str, bool]:
    """Call Gemini 2.5 Pro via httpx with deterministic SHA-256 disk caching."""
    system_prompt, user_prompt = _build_gemini_prompts(dossiers, portfolio)
    cache_envelope = {
        "model": GEMINI_MODEL,
        "prompt_version": PROMPT_VERSION,
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
    }
    request_sha256 = hashlib.sha256(
        json.dumps(cache_envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()

    cache_path = cache_dir / f"{request_sha256}.json"
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                return cached, request_sha256, True
        except (OSError, ValueError):
            pass

    req_body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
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
            resp = client.post(GEMINI_ENDPOINT, json=req_body, headers=headers)
            resp.raise_for_status()
            parsed = _extract_gemini_json(resp.json())
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None, request_sha256, False

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
            encoding="utf-8",
        )
    except OSError:
        pass

    return parsed, request_sha256, False


def _validate_and_merge_llm_decision(
    llm_item: Mapping[str, Any] | None,
    dossier: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Validate one LLM decision against closed enums, V2 numbers, and risk immutability.

    Returns ``(decision_dict, was_v2_rejected)``.
    """
    if dossier["avoid_gate"]:
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=False,
                fallback_used=False,
                v2_valid=True,
            ),
            False,
        )

    if not isinstance(llm_item, Mapping):
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=True,
                fallback_used=True,
                v2_valid=False,
            ),
            True,
        )

    raw_action = str(llm_item.get("action", "")).upper()
    if raw_action not in _ALLOWED_ORCHESTRATOR_ACTIONS:
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=True,
                fallback_used=True,
                v2_valid=False,
            ),
            True,
        )

    raw_reasons = llm_item.get("reason_codes")
    if raw_reasons is None and "reason_code" in llm_item:
        raw_reasons = [llm_item["reason_code"]]
    if isinstance(raw_reasons, str):
        raw_reasons = [raw_reasons]
    if not isinstance(raw_reasons, Sequence) or not raw_reasons:
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=True,
                fallback_used=True,
                v2_valid=False,
            ),
            True,
        )
    reason_codes = [str(r) for r in raw_reasons]
    if any(r not in _VALID_REASON_CODES for r in reason_codes):
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=True,
                fallback_used=True,
                v2_valid=False,
            ),
            True,
        )

    rationale = str(llm_item.get("rationale", "")).strip()
    if not rationale:
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=True,
                fallback_used=True,
                v2_valid=False,
            ),
            True,
        )

    v2_ok, _offending = validate_orchestrator_output(
        rationale,
        dossier["allowed_numbers"],
        tolerance=0.005,
    )
    if not v2_ok:
        return (
            _deterministic_decision(
                dossier,
                candidate,
                model_tier=MODEL_TIER_GEMINI,
                degraded_mode=True,
                fallback_used=True,
                v2_valid=False,
            ),
            True,
        )

    # Stop & qty immutability: never increase qty or widen stop.
    base_qty = int(dossier["qty"])
    base_stop = float(dossier["stop"])
    base_notional = float(dossier["notional"])
    entry_lo = float(dossier["entry_lo"])
    entry_hi = float(dossier["entry_hi"])
    target = float(dossier["target"])

    action = raw_action
    if action == Action.BUY.value and base_qty <= 0:
        action = Action.WATCH.value

    if action == Action.BUY.value:
        qty = base_qty
        notional = base_notional
        decision_label = "APPROVE"
    else:
        qty = 0
        notional = 0.0
        decision_label = action

    raw_conf = llm_item.get("confidence", dossier["p_ml"] if dossier["p_ml"] is not None else 0.5)
    try:
        confidence = max(0.0, min(1.0, float(raw_conf)))
    except (TypeError, ValueError):
        confidence = 0.5

    return (
        {
            "symbol": str(dossier["symbol"]),
            "action": action,
            "decision": decision_label,
            "vetoed": False,
            "reason_codes": reason_codes,
            "reason_code": reason_codes[0],
            "qty": qty,
            "notional": notional,
            "entry_lo": entry_lo,
            "entry_hi": entry_hi,
            "stop": base_stop,
            "target": target,
            "confidence": confidence,
            "rationale": rationale,
            "v2_valid": True,
            "fallback_used": False,
            "degraded_mode": False,
            "model_tier": MODEL_TIER_GEMINI,
        },
        False,
    )


def run_lean_orchestrator(
    candidates: Sequence[Mapping[str, Any]],
    *,
    portfolio: Portfolio,
    ml_preds: Mapping[str, Mapping[str, Any]] | None = None,
    mgmt_risks: Mapping[str, Mapping[str, Any]] | None = None,
    news_by_sym: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    max_candidates: int = 15,
    api_key: str | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate top candidates via Gemini 2.5 Pro with V2 grounding and offline fallback."""
    ranked = sorted(candidates, key=lambda c: _candidate_sort_key(c, ml_preds))
    selected = ranked[: max(0, max_candidates)]

    dossiers: list[dict[str, Any]] = []
    for cand in selected:
        sym = str(cand.get("symbol", "")).strip()
        dossiers.append(
            build_candidate_dossier(
                cand,
                portfolio=portfolio,
                ml_pred=(ml_preds or {}).get(sym),
                mgmt_risk=(mgmt_risks or {}).get(sym),
                recent_news=(news_by_sym or {}).get(sym, ()),
            )
        )

    effective_key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY")
    effective_cache_dir = cache_dir if cache_dir is not None else DEFAULT_CACHE_DIR

    llm_payload: dict[str, Any] | None = None
    request_sha256 = hashlib.sha256(
        json.dumps(dossiers, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    cache_hit = False

    if effective_key and dossiers:
        llm_payload, request_sha256, cache_hit = _call_gemini_cached(
            dossiers,
            portfolio,
            api_key=effective_key,
            cache_dir=effective_cache_dir,
        )

    decisions: list[dict[str, Any]] = []
    v2_rejections = 0

    if llm_payload is not None:
        model_tier = MODEL_TIER_GEMINI
        degraded_mode = False
        by_sym: dict[str, Mapping[str, Any]] = {}
        raw_decisions = llm_payload.get("decisions", ())
        if isinstance(raw_decisions, Sequence):
            for item in raw_decisions:
                if isinstance(item, Mapping) and "symbol" in item:
                    by_sym[str(item["symbol"]).strip()] = item

        for cand, dossier in zip(selected, dossiers, strict=True):
            dec, rejected = _validate_and_merge_llm_decision(
                by_sym.get(dossier["symbol"]),
                dossier,
                cand,
            )
            if rejected:
                v2_rejections += 1
            decisions.append(dec)

        combined_allowed: set[float] = {
            float(portfolio.equity),
            float(portfolio.cash),
            float(portfolio.heat_pct),
            round(float(portfolio.heat_pct) * 100.0, 6),
            float(len(decisions)),
            float(sum(1 for d in decisions if d["action"] == Action.BUY.value)),
            float(sum(1 for d in decisions if d["vetoed"])),
        }
        for d in dossiers:
            combined_allowed.update(d["allowed_numbers"])

        raw_note = str(llm_payload.get("pm_desk_note", "")).strip()
        note_ok, _ = (
            validate_orchestrator_output(raw_note, sorted(combined_allowed), tolerance=0.005)
            if raw_note
            else (False, [])
        )
        pm_desk_note = raw_note if note_ok else _offline_pm_desk_note(decisions, portfolio)
    else:
        model_tier = MODEL_TIER_OFFLINE
        degraded_mode = True
        for cand, dossier in zip(selected, dossiers, strict=True):
            decisions.append(
                _deterministic_decision(
                    dossier,
                    cand,
                    model_tier=model_tier,
                    degraded_mode=degraded_mode,
                    fallback_used=True,
                    v2_valid=True,
                )
            )
        pm_desk_note = _offline_pm_desk_note(decisions, portfolio)

    vetoed_count = sum(1 for d in decisions if d["vetoed"])
    generation_record: dict[str, Any] = {
        "stage": "LEAN_ORCHESTRATOR",
        "model": GEMINI_MODEL,
        "model_tier": model_tier,
        "degraded_mode": degraded_mode,
        "prompt_sha256": request_sha256,
        "cache_hit": cache_hit,
        "candidates_evaluated": len(decisions),
        "v2_rejections": v2_rejections,
        "vetoed_count": vetoed_count,
    }

    return {
        "decisions": decisions,
        "pm_desk_note": pm_desk_note,
        "degraded_mode": degraded_mode,
        "model_tier": model_tier,
        "generation_record": generation_record,
    }
