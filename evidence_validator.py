"""Internal evidence validation & hallucination prevention engine for EHA reports.

Validates claims, numerical consistency, units, timelines, baselines, duplicates,
contradictions, causal leaps, metadata integrity, and confidence-aware omission.
Internal verification metadata is stored under `analysis["verification_report"]`
and is NEVER rendered in the company-facing PDF.
"""
from __future__ import annotations

import re
from typing import Any

VALID_SOURCE_TYPES = {"presentation", "qa", "presentation_or_qa", "analysis", "recommendation"}
VALID_STATUSES = {"supported", "unverified", "contradicted"}

_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?[kKmM]?%?")
_WORD_NUMS = {
    "zero": "0", "no": "0", "none": "0", "one": "1", "two": "2", "three": "3",
    "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14",
    "fifteen": "15", "sixteen": "16", "seventeen": "17", "eighteen": "18",
    "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50",
    "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90", "hundred": "100",
}
_WORD_NUM_RE = re.compile(r"\b(" + "|".join(_WORD_NUMS) + r")\b", re.IGNORECASE)
# Long precise absolute counts (e.g. "5,172,293", "133000") are the figures most prone to
# model-side fabrication/drift across runs (observed: HR Minds LinkedIn impressions differed
# 5,007,834 vs 5,172,293 between two generations of the same recording). Percentages and small
# counts are excluded deliberately — this only targets high-precision absolute figures.
_WORD_NUMS = {
    "zero": "0", "no": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}
_SHORTHAND_NUM_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([km])\b", re.IGNORECASE)
_LONG_NUM_RE = re.compile(r"\b(?:\d{2,3}(?:,\d{3})+|\d{1,3}(?:,\d{3}){2,}|\d{5,})\b")
_ADDED_MODIFIER_RE = re.compile(r"(?:\b(?:over|more\s+than|exceeding)\s+|>)(\d+(?:\.\d+)?%?)", re.IGNORECASE)
_UNVERIFIED_DURATION_RE = re.compile(
    r"\b(?:over|for|across)\s+(?:two|three|four|five|\d+)\s+consecutive\s+(?:years|months|quarters)\b",
    re.IGNORECASE,
)
_CAUSAL_CLAIM_RE = re.compile(
    r"(?:directly\s+(?:enhances|enhanced|increases|increased|boosts|boosted|drove|caused)\s+"
    r"(?:output|productivity|revenue|growth|sales)|"
    r"well-?being\s+directly\s+(?:increases|boosts|drives|enhances)|"
    r"\bcontributed\s+to\s+lifting\b)",
    re.IGNORECASE,
)


def normalize_evidence_records(raw_records: Any) -> list[dict[str, Any]]:
    """Normalize model-emitted evidence records into the canonical internal schema."""
    if not isinstance(raw_records, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_records:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()
        if not claim:
            continue
        src = str(item.get("source_type") or "presentation_or_qa").strip().lower()
        if src not in VALID_SOURCE_TYPES:
            src = "presentation_or_qa"
        status = str(item.get("verification_status") or "supported").strip().lower()
        if status not in VALID_STATUSES:
            status = "supported"
        try:
            conf = float(item.get("confidence", 0.9))
            conf = max(0.0, min(1.0, conf))
        except (TypeError, ValueError):
            conf = 0.9
        out.append({
            "claim": claim,
            "source_type": src,
            "source_timestamp": str(item.get("source_timestamp") or "").strip(),
            "evidence": str(item.get("evidence") or "").strip(),
            "confidence": round(conf, 3),
            "verification_status": status,
            "report_section": str(item.get("report_section") or "").strip(),
        })
    return out


def _norm_num(tok: str) -> str:
    """Normalize numeric token for matching (e.g. '60.0%' -> '60', '1,000' -> '1000', '130K' -> '130000')."""
    s = tok.replace(",", "").rstrip("%")
    mult = 1
    if s.lower().endswith("k"):
        mult = 1000
        s = s[:-1]
    elif s.lower().endswith("m"):
        mult = 1_000_000
        s = s[:-1]
    if mult > 1:
        try:
            return str(int(round(float(s) * mult)))
        except ValueError:
            pass
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _extract_norm_nums(text: str) -> set[str]:
    cleaned = (text or "").replace(",", "")
    nums: set[str] = set()
    for m in _NUM_TOKEN_RE.finditer(cleaned):
        raw = m.group(0)
        n = _norm_num(raw)
        if n:
            nums.add(n)
        # Also keep base prefix for K/M tokens (e.g. '130K' -> '130' and '130000')
        if raw.lower().rstrip("%").endswith(("k", "m")):
            base = raw.lower().rstrip("%")[:-1]
            if base:
                nums.add(_norm_num(base))
    for wm in _WORD_NUM_RE.finditer(cleaned):
        nums.add(_WORD_NUMS[wm.group(1).lower()])
    return nums


def _soften_unverifiable_long_numbers(text: str, corpus_nums: set[str]) -> tuple[str, bool]:
    """Soften non-round 5+ digit numbers not found verbatim in the evidence corpus.

    If a rounded headline exists in parentheses (e.g. '5,172,293 impressions (5M+)'),
    collapse cleanly to '5M+ impressions'. Otherwise replace with a clean phrase.
    """
    raw = text or ""
    unverified = [
        m.group(0)
        for m in _LONG_NUM_RE.finditer(raw)
        if (n := _norm_num(m.group(0))) and n not in corpus_nums and not n.endswith("000")
    ]
    if not unverified:
        return raw, False

    paren_m = re.search(r"\(([^)]*\b\d+(?:\.\d+)?[KM]\+?[^)]*)\)", raw, re.IGNORECASE)
    if paren_m:
        headline = paren_m.group(1).strip()
        cleaned = re.sub(r"\s*\([^)]*\)", "", raw).strip()
        for bad in unverified:
            cleaned = cleaned.replace(bad, headline, 1)
        return cleaned, True

    return "Reported figure (exact digits unverified)", True


def _metric_base_key(name: str) -> str:
    s = re.sub(r"\(.*?\)", "", (name or "").lower())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


_SLIDE_REF_RE = re.compile(
    r"(?:\s*\bon\s+Slides?\s+\d+(?:\s*[-–&,]\s*\d+)*(?:\s+[A-Z][A-Za-z0-9&/-]+(?:\s+[A-Z][A-Za-z0-9&/-]+)?)?|"
    r"\s*\(\s*Slides?\s+\d+(?:\s*[-–&,]\s*\d+)*[^)]*\)|"
    r"\bSlides?\s+\d+(?:\s*[-–&,]\s*\d+)*\s*[:–-]\s*)",
    re.IGNORECASE,
)


def _strip_slide_refs(text: str) -> str:
    """Remove raw slide-number references (e.g. 'on Slide 6 Impact') from report prose/context."""
    cleaned = _SLIDE_REF_RE.sub("", text or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;:-")
    return cleaned


def validate_and_filter_evidence(analysis: dict[str, Any], min_confidence: float = 0.60) -> dict[str, Any]:
    """Run all 10 evidence & accuracy checks on `analysis` (mutating confidence-filtered rows safely).

    Returns a structured `verification_report` dict.
    """
    warnings: list[str] = []
    omitted_claims: list[dict[str, Any]] = []

    records = normalize_evidence_records(analysis.get("evidence_records"))
    analysis["evidence_records"] = records

    transcript = str(analysis.get("transcript") or "")
    has_grounding_corpus = bool(records) or (transcript and transcript != "[No transcript returned]" and len(transcript) > 40)
    evidence_corpus = "\n".join(
        [transcript] + [f"{r['claim']} {r['evidence']}" for r in records if r["verification_status"] == "supported" and r["confidence"] >= min_confidence]
    )
    corpus_nums = _extract_norm_nums(evidence_corpus)

    # 1. Confidence-aware filtering of evidence_records & matching measurable_outcomes
    flagged_unverified_claims: list[str] = []
    supported_count = 0
    unverified_count = 0
    contradicted_count = 0

    for r in records:
        if r["verification_status"] == "contradicted":
            contradicted_count += 1
            flagged_unverified_claims.append(r["claim"].lower())
            omitted_claims.append({"reason": "contradicted_evidence_record", "record": r})
            warnings.append(f"Contradicted claim flagged: {r['claim']}")
        elif r["verification_status"] == "unverified" or r["confidence"] < min_confidence:
            unverified_count += 1
            flagged_unverified_claims.append(r["claim"].lower())
            omitted_claims.append({"reason": f"low_confidence_or_unverified ({r['confidence']})", "record": r})
            warnings.append(f"Low-confidence/unverified claim omitted ({r['confidence']}): {r['claim']}")
        else:
            supported_count += 1

    # 2. Metadata integrity check (Industry != Award Category)
    comp = analysis.get("company_info") or {}
    ind = str(comp.get("industry") or "").strip()
    cat = str(comp.get("award_category") or "").strip()
    if ind and cat and ind.lower() not in ("not specified", "not mentioned") and ind.lower() == cat.lower():
        warnings.append(f"Metadata confusion: Industry ('{ind}') is identical to Award Category ('{cat}').")

    # 3. Validate measurable_outcomes: confidence omission, numerical & baseline grounding, duplicates, contradictions
    impact = analysis.get("key_findings_and_impact") or {}
    outcomes = list(impact.get("measurable_outcomes") or [])
    kept_outcomes: list[dict[str, Any]] = []
    seen_exact_names: set[str] = set()
    by_base_metric: dict[str, list[tuple[str, str, str]]] = {}

    for row in outcomes:
        if not isinstance(row, dict):
            continue
        m_name = str(row.get("metric_name") or "").strip()
        base_val = str(row.get("baseline_or_previous") or "Not stated").strip()
        ach_val = str(row.get("achieved_result") or "").strip()
        ctx_val = _strip_slide_refs(str(row.get("context_and_significance") or "").strip())
        row["context_and_significance"] = ctx_val
        row_blob = f"{m_name} {base_val} {ach_val} {ctx_val}".lower()

        # Omit outcome row if it directly matches an unverified/contradicted evidence claim
        drop = False
        for bad_claim in flagged_unverified_claims:
            if m_name and m_name.lower() in bad_claim:
                drop = True
                omitted_claims.append({"reason": "outcome_matched_unverified_claim", "row": row})
                break
        if drop:
            continue

        # Duplicate metric detection
        norm_exact = re.sub(r"\s+", " ", m_name.lower())
        if norm_exact in seen_exact_names:
            warnings.append(f"Duplicate metric row detected in Key Findings: '{m_name}'.")
        seen_exact_names.add(norm_exact)

        # Contradiction / merged-period detection
        bkey = _metric_base_key(m_name)
        is_ytd = bool(re.search(r"\b(?:ytd|year[- ]to[- ]date|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|202\d)\b", f"{m_name} {ctx_val}", re.IGNORECASE))
        is_ba = bool(re.search(r"\b(?:before|after|prior|baseline)\b", f"{m_name} {base_val} {ctx_val}", re.IGNORECASE))
        # Catch merged 95% -> 98.18% style error (combining before/after baseline with YTD figure when distinct)
        if base_val.lower() != "not stated" and is_ytd and "before" in f"{m_name} {ctx_val}".lower():
            warnings.append(f"Possible merged measurement period in '{m_name}': baseline '{base_val}' paired with YTD result '{ach_val}'.")

        if bkey:
            period_tag = "ytd" if is_ytd else ("ba" if is_ba else "general")
            for prev_period, prev_ach, prev_name in by_base_metric.get(bkey, []):
                if prev_period == period_tag and prev_ach != ach_val:
                    warnings.append(
                        f"Potential conflicting figures for '{m_name}' vs '{prev_name}' in same period: '{ach_val}' vs '{prev_ach}'."
                    )
            by_base_metric.setdefault(bkey, []).append((period_tag, ach_val, m_name))

        # Numerical & baseline grounding against transcript/evidence (when grounding corpus exists)
        if has_grounding_corpus and corpus_nums:
            ach_nums = _extract_norm_nums(ach_val)
            unmatched_ach = [n for n in ach_nums if n not in corpus_nums]
            if unmatched_ach and ach_nums:
                warnings.append(
                    f"Numerical grounding warning: '{m_name}' achieved_result '{ach_val}' has number(s) {unmatched_ach} not found verbatim in transcript/evidence."
                )
            if base_val.lower() not in ("not stated", "not specified", "n/a", "none", ""):
                base_nums = _extract_norm_nums(base_val)
                unmatched_base = [n for n in base_nums if n not in corpus_nums]
                if unmatched_base and base_nums:
                    warnings.append(
                        f"Baseline grounding warning: '{m_name}' baseline '{base_val}' has number(s) {unmatched_base} not found in transcript/evidence."
                    )

        # Added intensifier check ("over 300%", "more than 300%")
        for mod_match in _ADDED_MODIFIER_RE.finditer(f"{ach_val} {ctx_val}"):
            num_str = mod_match.group(1)
            if has_grounding_corpus and not re.search(rf"\b(?:over|more\s+than|exceeding|\+)\s*{re.escape(num_str)}", evidence_corpus, re.IGNORECASE):
                warnings.append(f"Unsupported modifier ('{mod_match.group(0)}') on '{m_name}' — not present in source evidence.")

        # Grounding gate: soften long precise absolute figures not found verbatim anywhere in
        # the transcript/evidence corpus, instead of printing a number that may have drifted or
        # been fabricated (client priority: omit/soften rather than risk an inaccurate figure).
        if has_grounding_corpus and corpus_nums:
            new_ach, ach_softened = _soften_unverifiable_long_numbers(ach_val, corpus_nums)
            new_ctx, ctx_softened = _soften_unverifiable_long_numbers(ctx_val, corpus_nums)
            new_base = base_val
            base_softened = False
            if base_val.lower() not in ("not stated", "not specified", "n/a", "none", ""):
                new_base, base_softened = _soften_unverifiable_long_numbers(base_val, corpus_nums)
            if ach_softened or ctx_softened or base_softened:
                ach_val, ctx_val, base_val = new_ach, new_ctx, new_base
                caveat = "(precise figure as reported by the organisation; not confirmed verbatim against the transcript)"
                if caveat not in ctx_val:
                    ctx_val = f"{ctx_val} {caveat}".strip()
                row["achieved_result"] = ach_val
                row["context_and_significance"] = ctx_val
                row["baseline_or_previous"] = base_val
                warnings.append(f"Softened unverifiable precise figure in '{m_name}' (exact digits not found in transcript/evidence).")

        kept_outcomes.append(row)

    if isinstance(impact, dict):
        impact["measurable_outcomes"] = kept_outcomes
        analysis["key_findings_and_impact"] = impact

    # 4. Narrative checks: business-vs-revenue, unverified durations, causal leaps, cross-section metric duplication
    pillars_text = "\n".join(str(p.get("initiatives_and_practices") or "") for p in (analysis.get("pillars_analysis") or []) if isinstance(p, dict))
    narrative_text = "\n".join([
        str(analysis.get("executive_overview") or ""),
        pillars_text,
        str(impact.get("survey_and_qualitative_feedback") or ""),
        str(impact.get("progress_against_objectives") or ""),
        str(analysis.get("conclusion") or ""),
    ])

    if has_grounding_corpus:
        if (
            re.search(r"\brevenue\b", narrative_text + " " + str(kept_outcomes), re.IGNORECASE)
            and re.search(r"\bbusiness\s+growth\b", evidence_corpus, re.IGNORECASE)
            and not re.search(r"\brevenue\b", evidence_corpus, re.IGNORECASE)
        ):
            warnings.append("Misclassification warning: 'revenue' used where source states 'business growth'.")

        for dur_m in _UNVERIFIED_DURATION_RE.finditer(narrative_text + " " + str(kept_outcomes)):
            phrase = dur_m.group(0)
            if phrase.lower() not in evidence_corpus.lower():
                warnings.append(f"Unsupported timeline/duration phrase '{phrase}' not found in source evidence.")

    causal_m = _CAUSAL_CLAIM_RE.search(narrative_text)
    if causal_m:
        warnings.append(f"Unsupported causal relationship phrasing: '{causal_m.group(0)}'.")

    # Cross-section duplication check: warn if >=3 distinct multi-digit percentages from measurable_outcomes are repeated inside Section 2 pillars
    outcome_pcts = {
        m.group(0)
        for r in kept_outcomes
        for m in re.finditer(r"\b\d{2,3}(?:\.\d+)?%", f"{r.get('baseline_or_previous','')} {r.get('achieved_result','')}")
    }
    repeated_in_pillars = sorted(pct for pct in outcome_pcts if pct in pillars_text)
    if len(repeated_in_pillars) >= 3:
        warnings.append(
            f"Cross-section metric repetition: {len(repeated_in_pillars)} outcome percentages ({', '.join(repeated_in_pillars)}) repeated inside Section 2 pillars."
        )

    source_breakdown: dict[str, int] = {}
    for r in records:
        source_breakdown[r["source_type"]] = source_breakdown.get(r["source_type"], 0) + 1

    report = {
        "passed": len(warnings) == 0,
        "warnings": warnings,
        "omitted_claims": omitted_claims,
        "stats": {
            "total_evidence_records": len(records),
            "supported": supported_count,
            "unverified": unverified_count,
            "contradicted": contradicted_count,
            "source_breakdown": source_breakdown,
        },
    }
    analysis["verification_report"] = report
    return report
