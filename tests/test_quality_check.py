"""Unit tests for EHA output quality_check (warnings only)."""
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

import config  # noqa: E402
from gemini_client import PolishedEHAProse, build_prompt, normalize_analysis, polish_report_prose, quality_check  # noqa: E402


def _clean_analysis() -> dict:
    return normalize_analysis({
        "company_info": {"company_name": "Meridian Craft Studios"},
        "executive_overview": "Meridian Craft Studios shared its onboarding, training and flexible working practices.",
        "pillars_analysis": [
            {"pillar_name": "Attraction & Onboarding",
             "initiatives_and_practices": "New starters complete a two-week onboarding programme without project tasks."},
        ],
        "key_findings_and_impact": {
            "measurable_outcomes": [
                {"metric_name": "Business Growth", "baseline_or_previous": "Not stated",
                 "achieved_result": "300%", "context_and_significance": "As reported by the organisation."},
            ],
            "survey_and_qualitative_feedback": "eNPS of 62.",
            "progress_against_objectives": "Retention rose from 95% to 98%.",
        },
        "feedback_and_next_steps": {
            "key_observations": ["Structured onboarding supports early adjustment."],
            "areas_of_opportunity": ["Onboarding feedback could be gathered at more checkpoints."],
            "suggested_next_steps": [
                "Gather new-starter feedback at the end of week one and week two.",
                "Track progression through the existing CPD and competency grading framework.",
            ],
        },
        "conclusion": "The organisation shows practical people practices and steady retention.",
        "transcript": "Presenter: We saw 300% business growth. Jury member: We commend your onboarding.",
    })


def test_clean_analysis_has_no_warnings():
    # Transcript contains "Jury" and "commend" — should NOT trigger warnings.
    assert quality_check(_clean_analysis()) == []


def test_flags_jury_buzzwords_revenue_and_new_programme():
    bad = _clean_analysis()
    bad["executive_overview"] = "The jury commended this exemplary, transformative sanctuary."
    bad["key_findings_and_impact"]["measurable_outcomes"][0]["metric_name"] = "Revenue Growth"
    bad["feedback_and_next_steps"]["areas_of_opportunity"] = []
    bad["feedback_and_next_steps"]["suggested_next_steps"] = [
        "Launch a new Artisan Academy.",
        "Step 2", "Step 3", "Step 4", "Step 5", "Step 6",
    ]
    warnings = quality_check(bad)
    joined = "\n".join(warnings).lower()
    assert "jury" in joined
    assert "exemplary" in joined and "transformative" in joined and "sanctuary" in joined
    assert "revenue" in joined
    assert "areas_of_opportunity" in joined
    assert "too many suggested_next_steps" in joined
    assert "academy" in joined


def test_flags_livrichy_ai_tells_repetition_us_spelling_and_upbeat_closer():
    bad = _clean_analysis()
    bad["executive_overview"] = (
        "Furthermore, this centered around structured onboarding and structured reviews. "
        "It used enhanced tools to contextualise structured training and structured feedback "
        "alongside structured coaching."
    )
    bad["conclusion"] = "These steps will support sustained performance as the firm expands further."
    warnings = quality_check(bad)
    joined = "\n".join(warnings).lower()
    assert "enhanced" in joined
    assert "furthermore" in joined
    assert "contextualise" in joined
    assert "'structured' repeated" in joined
    assert "centered" in joined
    assert "generic upbeat closer" in joined


def test_build_prompt_injects_25_categories_and_focus_hint():
    p = build_prompt()
    assert "{CATEGORY_PILLAR_GUIDANCE}" not in p
    for cat in config.EHA_CONFIRMED_CATEGORIES:
        assert cat["name"] in p
    p_focus = build_prompt("Adirondack Studios (00:00 - 30:22)")
    assert "Adirondack Studios (00:00 - 30:22)" in p_focus
    assert "TARGET ORGANISATION / SEGMENT OVERRIDE" in p_focus


def test_flags_multi_presentation_copula_causal_leap_and_participle_obs():
    bad = _clean_analysis()
    bad["multiple_presentations_detected"] = "eSanad presentation starts at 30:22"
    bad["pillars_analysis"][0]["initiatives_and_practices"] = (
        "The handbook serves as a central guide, and employee wellbeing directly increases output."
    )
    bad["feedback_and_next_steps"]["key_observations"] = [
        "The Free Training Day previews the role, allowing candidates to assess fit.",
        "The roadmap structures execution, aligning leadership and department heads.",
        "Survey results inform sessions, addressing practical agent requirements.",
    ]
    bad["conclusion"] = "These steps will support workforce management as it scales."
    warnings = quality_check(bad)
    joined = "\n".join(warnings).lower()
    assert "multiple presentations detected" in joined
    assert "serves as" in joined
    assert "causal leap" in joined
    assert "repetitive ', [verb]-ing'" in joined
    assert "as it scales" in joined


def test_flags_attachment2_ai_slop_patterns():
    bad = _clean_analysis()
    bad["pillars_analysis"][0]["initiatives_and_practices"] = (
        "They introduced an experiential recruitment model for deeper technical enablement, "
        "representing a 31% conversion, and maintained rituals, recording 80% attendance."
    )
    bad["key_findings_and_impact"]["survey_and_qualitative_feedback"] = (
        "Employees commended management support."
    )
    bad["conclusion"] = (
        "These initiatives contributed to lifting retention and will maintain stability "
        "within a competitive brokerage market."
    )
    warnings = quality_check(bad)
    joined = "\n".join(warnings).lower()
    assert "experiential" in joined and "enablement" in joined and "commended" in joined
    assert "trailing ', [verb]-ing'" in joined
    assert "contributed to lifting" in joined
    assert "competitive brokerage market" in joined


def test_flags_pass1_livrichy_audit_defects():
    bad = _clean_analysis()
    bad["executive_overview"] = "During Q&A, the panel explored immersive training and comprehensive orientation."
    bad["pillars_analysis"][0]["initiatives_and_practices"] = (
        "HR owned onboarding end-to-end. The workplace features QR codes, generating +84 advocacy, yielding 31% hires."
    )
    bad["conclusion"] = "Moving forward, raising survey participation is a priority."
    warnings = quality_check(bad)
    joined = "\n".join(warnings).lower()
    assert "the panel" in joined
    assert "immersive" in joined and "comprehensive" in joined and "end-to-end" in joined and "moving forward" in joined
    assert "workplace features" in joined
    assert "generating" in joined and "yielding" in joined


def test_polish_report_prose_merges_and_falls_back_safely():
    orig = _clean_analysis()
    orig["multiple_presentations_detected"] = "Second presentation at 26:33"

    class _FakeModels:
        def __init__(self, should_fail=False):
            self.should_fail = should_fail

        def generate_content(self, **kwargs):
            if self.should_fail:
                raise RuntimeError("transient network failure")

            class _Resp:
                parsed = PolishedEHAProse(
                    executive_overview="Polished overview.",
                    pillars_analysis=[
                        {"pillar_name": "IGNORED_RENAME", "initiatives_and_practices": "Polished pillar text."}
                    ],
                    survey_and_qualitative_feedback="Polished survey text.",
                    progress_against_objectives="Polished progress text.",
                    feedback_and_next_steps={
                        "key_observations": ["Polished obs."],
                        "areas_of_opportunity": ["Polished opp."],
                        "suggested_next_steps": ["Polished step."],
                    },
                    conclusion="Polished conclusion.",
                )
            return _Resp()

    class _FakeClient:
        def __init__(self, should_fail=False):
            self.models = _FakeModels(should_fail=should_fail)

    polished = polish_report_prose(_FakeClient(), "gemini-3.8-flash", orig, warnings=["test warning"])
    assert polished["executive_overview"] == "Polished overview."
    assert polished["summary"] == "Polished overview."
    # Original pillar_name, company_info, measurable_outcomes, multiple_presentations_detected, and transcript stay locked!
    assert polished["pillars_analysis"][0]["pillar_name"] == "Attraction & Onboarding"
    assert polished["pillars_analysis"][0]["initiatives_and_practices"] == "Polished pillar text."
    assert polished["company_info"] == orig["company_info"]
    assert polished["key_findings_and_impact"]["measurable_outcomes"] == orig["key_findings_and_impact"]["measurable_outcomes"]
    assert polished["multiple_presentations_detected"] == "Second presentation at 26:33"
    assert polished["transcript"] == orig["transcript"]

    # Fail-safe fallback returns original analysis untouched
    fallback = polish_report_prose(_FakeClient(should_fail=True), "gemini-3.8-flash", orig)
    assert fallback == orig


def test_flags_telegraphic_filler_stubs():
    bad = _clean_analysis()
    bad["pillars_analysis"][0]["initiatives_and_practices"] = (
        "Routine matters here. New starters complete a two-week induction. Nobody was laid off."
    )
    warnings = quality_check(bad)
    assert any("filler stub" in w.lower() for w in warnings)


def test_strips_promotional_adjectives_from_headcount_and_flags_exaggerated_buzzwords():
    from gemini_client import normalize_analysis

    raw = {
        "company_info": {
            "company_name": "Intercat Hospitality LLC",
            "award_category": "Best Company to Work For – Large",
            "employee_headcount": "1,800+ passionate staff",
        },
        "executive_overview": "Overview.",
        "pillars_analysis": [
            {
                "pillar_name": "Culture",
                "initiatives_and_practices": "Modules encompass daily training and deep appreciation.",
            }
        ],
        "key_findings_and_impact": {"measurable_outcomes": []},
        "feedback_and_next_steps": {
            "key_observations": ["Observation one."],
            "areas_of_opportunity": ["Area one."],
            "suggested_next_steps": ["Step one."],
        },
        "conclusion": "Intercat retains staff over remarkable lifespans and creates exceptional loyalty.",
    }
    norm = normalize_analysis(raw)
    assert norm["company_info"]["employee_headcount"] == "1,800+ staff"

    warnings = quality_check(norm)
    assert any("encompass" in w and "remarkable" in w and "deep appreciation" in w for w in warnings)
    assert any("causal leap" in w.lower() for w in warnings)
