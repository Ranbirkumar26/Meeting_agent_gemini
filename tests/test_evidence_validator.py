"""Level A unit tests for `evidence_validator.py` (hallucination & accuracy checks)."""
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from evidence_validator import normalize_evidence_records, validate_and_filter_evidence  # noqa: E402
from gemini_client import normalize_analysis  # noqa: E402
from pdf_report import build_pdf  # noqa: E402


def _supported_sample() -> dict:
    return normalize_analysis({
        "company_info": {
            "company_name": "Adirondack Studios Middle East",
            "award_category": "Best Company to Work For – Medium",
            "industry": "Creative Design & Fabrication",
            "employee_headcount": "165 active employees (August 2026)",
            "year_of_establishment": "2015",
            "presenter_name_and_designation": "Michaelirst, Regional Director",
        },
        "executive_overview": "Adirondack Studios Middle East presented its people practices across Dubai operations.",
        "pillars_analysis": [
            {
                "pillar_name": "Attraction & Onboarding",
                "initiatives_and_practices": "New starters complete a two-week induction before taking project tasks.",
            }
        ],
        "key_findings_and_impact": {
            "measurable_outcomes": [
                {
                    "metric_name": "Business Growth",
                    "baseline_or_previous": "Not stated",
                    "achieved_result": "300% over three years",
                    "context_and_significance": "As reported on the company overview slide.",
                },
                {
                    "metric_name": "Retention Rate (Before and After)",
                    "baseline_or_previous": "95%",
                    "achieved_result": "98%",
                    "context_and_significance": "Before-and-after comparison shared in presentation.",
                },
                {
                    "metric_name": "YTD Retention Rate (Jan-Aug 2026)",
                    "baseline_or_previous": "Not stated",
                    "achieved_result": "98.18%",
                    "context_and_significance": "Year-to-date retention figure reported separately.",
                },
            ],
            "survey_and_qualitative_feedback": "Employee survey participation reached 88%.",
            "progress_against_objectives": "Zero lost-time incidents, as reported by the organisation.",
        },
        "feedback_and_next_steps": {
            "key_observations": ["Two-week onboarding protects early learning time."],
            "areas_of_opportunity": ["Check-in notes could be logged at set intervals."],
            "suggested_next_steps": ["Collect new-hire feedback at the end of week two."],
        },
        "conclusion": "Onboarding and safety practices are well established; logging check-ins is the clearest next step.",
        "evidence_records": [
            {
                "claim": "300% business growth over three years",
                "source_type": "presentation",
                "source_timestamp": "04:12",
                "evidence": "Slide 3: 300% business growth over three years",
                "confidence": 0.96,
                "verification_status": "supported",
                "report_section": "Key Findings & Impact",
            },
            {
                "claim": "Retention improved from 95% to 98%; YTD retention is 98.18%",
                "source_type": "qa",
                "source_timestamp": "19:40",
                "evidence": "Spoken Q&A and impact slide: 95% to 98%, and 98.18% YTD, 88% survey participation",
                "confidence": 0.94,
                "verification_status": "supported",
                "report_section": "Key Findings & Impact",
            },
        ],
        "transcript": (
            "Presenter: We achieved 300% business growth over three years, retention moved from 95% to 98%, "
            "YTD retention is 98.18%, survey participation reached 88%, and we had zero lost-time incidents."
        ),
    })


def test_supported_report_passes_cleanly():
    a = _supported_sample()
    rep = validate_and_filter_evidence(a)
    assert rep["passed"] is True
    assert rep["warnings"] == []
    assert rep["stats"]["supported"] == 2
    assert len(a["key_findings_and_impact"]["measurable_outcomes"]) == 3


def test_normalize_evidence_records_clamps_and_sanitizes():
    recs = normalize_evidence_records([
        {"claim": "Valid claim", "source_type": "INVALID_SRC", "confidence": 1.7, "verification_status": "UNKNOWN"},
        {"claim": ""},
        "not-a-dict",
    ])
    assert len(recs) == 1
    assert recs[0]["source_type"] == "presentation_or_qa"
    assert recs[0]["confidence"] == 1.0
    assert recs[0]["verification_status"] == "supported"


def test_flags_over_modifier_revenue_drift_and_unverified_duration():
    a = _supported_sample()
    a["key_findings_and_impact"]["measurable_outcomes"][0]["metric_name"] = "Revenue Growth"
    a["key_findings_and_impact"]["measurable_outcomes"][0]["achieved_result"] = "Over 300%"
    a["key_findings_and_impact"]["progress_against_objectives"] = (
        "Zero lost-time incidents over two consecutive years."
    )
    rep = validate_and_filter_evidence(a)
    joined = "\n".join(rep["warnings"]).lower()
    assert "revenue" in joined
    assert "over 300%" in joined
    assert "over two consecutive years" in joined


def test_flags_invented_numbers_and_invented_baselines():
    a = _supported_sample()
    a["key_findings_and_impact"]["measurable_outcomes"].append({
        "metric_name": "eNPS Score",
        "baseline_or_previous": "41",
        "achieved_result": "79",
        "context_and_significance": "Reported score.",
    })
    rep = validate_and_filter_evidence(a)
    joined = "\n".join(rep["warnings"]).lower()
    assert "numerical grounding warning" in joined and "79" in joined
    assert "baseline grounding warning" in joined and "41" in joined


def test_omits_low_confidence_and_unverified_outcomes_from_report_and_pdf():
    fitz = pytest.importorskip("fitz")
    a = _supported_sample()
    a["key_findings_and_impact"]["measurable_outcomes"].append({
        "metric_name": "Speculative Market Share",
        "baseline_or_previous": "Not stated",
        "achieved_result": "42%",
        "context_and_significance": "Uncertain mention",
    })
    a["evidence_records"].append({
        "claim": "Speculative Market Share of 42%",
        "source_type": "qa",
        "source_timestamp": "24:10",
        "evidence": "Mumbled audio",
        "confidence": 0.42,
        "verification_status": "unverified",
        "report_section": "Key Findings & Impact",
    })
    rep = validate_and_filter_evidence(a)
    metric_names = [m["metric_name"] for m in a["key_findings_and_impact"]["measurable_outcomes"]]
    assert "Speculative Market Share" not in metric_names
    assert len(rep["omitted_claims"]) >= 2

    # Ensure internal evidence_records and omitted claims never leak into the client PDF
    with tempfile.TemporaryDirectory() as d:
        pdf = build_pdf(a, "test.mp4", "EHA-EVID", datetime.now().astimezone(), out_dir=Path(d))
        pdf_text = "\n".join(p.get_text() for p in fitz.open(pdf))
    assert "Speculative Market Share" not in pdf_text
    assert "04:12" not in pdf_text
    assert "verification_status" not in pdf_text


def test_flags_duplicates_contradictions_causal_leaps_and_metadata_confusion():
    a = _supported_sample()
    a["company_info"]["industry"] = a["company_info"]["award_category"]
    a["pillars_analysis"][0]["initiatives_and_practices"] = (
        "Employee wellbeing directly increases output across the 95%, 98%, and 98.18% cohorts."
    )
    a["key_findings_and_impact"]["measurable_outcomes"].append({
        "metric_name": "Business Growth",
        "baseline_or_previous": "Not stated",
        "achieved_result": "250%",
        "context_and_significance": "Conflicting slide.",
    })
    rep = validate_and_filter_evidence(a)
    joined = "\n".join(rep["warnings"]).lower()
    assert "metadata confusion" in joined
    assert "duplicate metric row" in joined
    assert "conflicting figures" in joined
    assert "causal relationship" in joined
    assert "cross-section metric repetition" in joined


def test_long_number_grounding_and_shorthand_expansion():
    a = _supported_sample()
    a["transcript"] = (
        "Presenter: We reached 5M+ impressions, 133K+ followers, ~2,000 salary submissions, "
        "and a one hour recess break."
    )
    a["key_findings_and_impact"]["measurable_outcomes"] = [
        {
            "metric_name": "LinkedIn Impressions",
            "baseline_or_previous": "Not stated",
            "achieved_result": "5,172,293 impressions (5M+)",
            "context_and_significance": "Trailing 12 months.",
        },
        {
            "metric_name": "Salary Data Points",
            "baseline_or_previous": "Not stated",
            "achieved_result": "~2,000 submissions",
            "context_and_significance": "Collected from professionals.",
        },
        {
            "metric_name": "Recess Period",
            "baseline_or_previous": "Not stated",
            "achieved_result": "1 Hour",
            "context_and_significance": "Daily break.",
        },
    ]
    rep = validate_and_filter_evidence(a)
    outcomes = a["key_findings_and_impact"]["measurable_outcomes"]
    # 5,172,293 (unverified) collapses cleanly to 5M+ impressions; ~2,000 is untouched
    assert outcomes[0]["achieved_result"] == "5M+ impressions"
    assert outcomes[1]["achieved_result"] == "~2,000 submissions"
    # "one hour" in transcript satisfies "1 Hour" without a false numerical warning
    assert not any("Recess Period" in w for w in rep["warnings"])


def test_strips_raw_slide_references_from_outcome_context():
    a = _supported_sample()
    a["key_findings_and_impact"]["measurable_outcomes"] = [
        {
            "metric_name": "Happiness Score",
            "baseline_or_previous": "74%",
            "achieved_result": "82%",
            "context_and_significance": "Reported as before-and-after KPI on Slide 6 Impact",
        },
        {
            "metric_name": "Retention",
            "baseline_or_previous": "70%",
            "achieved_result": "84%",
            "context_and_significance": "Annual survey comparison (Slides 4-5)",
        },
    ]
    validate_and_filter_evidence(a)
    outcomes = a["key_findings_and_impact"]["measurable_outcomes"]
    assert outcomes[0]["context_and_significance"] == "Reported as before-and-after KPI"
    assert outcomes[1]["context_and_significance"] == "Annual survey comparison"
