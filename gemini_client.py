"""Gemini integration: upload a video, wait until ACTIVE, extract JSON analysis.

Uses the current `google-genai` SDK (NOT the deprecated `google-generativeai`).
"""
from __future__ import annotations

import copy
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

import config
from evidence_validator import normalize_evidence_records, validate_and_filter_evidence

log = logging.getLogger(__name__)

NOT_MENTIONED = "Not mentioned in the video."


class ConfigError(RuntimeError):
    """Missing/invalid configuration (e.g. API key not set)."""


class GeminiProcessingError(RuntimeError):
    """Gemini failed to process the file or returned unusable output."""


# --- Response schema ----------------------------------------------------------
class CompanyInfo(BaseModel):
    company_name: str = Field(default="Not mentioned", description="Exact company name mentioned or implied")
    award_category: str = Field(default="Not mentioned", description="Award category nominated, e.g. Best Company to Work For – Medium")
    awards_edition: str = Field(default="Employee Happiness Awards UAE 2026", description="Awards edition")
    industry: str = Field(default="Not specified", description="Industry or sector, e.g. Real Estate, Retail, IT Services")
    employee_headcount: str = Field(default="Not specified", description="Employee headcount / company size")
    year_of_establishment: str = Field(default="Not specified", description="Year company was established")
    presenter_name_and_designation: str = Field(default="Not specified", description="Presenter name and designation/job title")


class PillarAnalysisItem(BaseModel):
    pillar_name: str = Field(description="Name of the employee lifecycle pillar, e.g. Attraction & Onboarding, Learning & Growth, Well-being, Leadership & Strategy, Culture, Retention & Exit")
    initiatives_and_practices: str = Field(description="Concise paragraph(s) on what was implemented, how it was executed and any distinctive practices, with supporting evidence woven naturally into the text. Detail varies with the pillar's relevance. Do not repeat figures already covered under Key Findings & Impact.")


class MeasurableOutcome(BaseModel):
    metric_name: str = Field(description="Name of metric or KPI exactly as presented, e.g. Employee Retention Rate, eNPS, Training Hours")
    baseline_or_previous: str = Field(default="Not stated", description="Baseline, previous figure or comparison only if explicitly stated in the presentation; otherwise 'Not stated'. Never assume one.")
    achieved_result: str = Field(description="Reported figure exactly as presented, keeping the presenter's wording and meaning")
    context_and_significance: str = Field(default="", description="Brief factual context only (e.g. before-and-after vs year-to-date). No causal claims linking initiatives to business outcomes unless the presenter explicitly stated one.")


class KeyFindingsAndImpact(BaseModel):
    measurable_outcomes: list[MeasurableOutcome] = Field(default_factory=list, description="Figures reported in the presentation, stated factually")
    survey_and_qualitative_feedback: str = Field(default="", description="Employee survey results, satisfaction levels, and qualitative testimonials as presented")
    progress_against_objectives: str = Field(default="", description="Progress against stated targets, as reported by the organisation")


class FeedbackAndNextSteps(BaseModel):
    key_observations: list[str] = Field(default_factory=list, description="Strengths and noteworthy practices across the applicable employee lifecycle pillars. Not attributed to the jury.")
    areas_of_opportunity: list[str] = Field(default_factory=list, description="Areas where existing initiatives could be strengthened. Do not assume a practice does not exist because it was not covered.")
    suggested_next_steps: list[str] = Field(default_factory=list, description="Practical, organisation-specific steps that build on existing initiatives; no entirely new programmes or long-term strategies.")


class EvidenceRecord(BaseModel):
    claim: str = Field(description="Concise factual claim, metric, observation, or recommendation")
    source_type: str = Field(default="presentation", description="presentation | qa | presentation_or_qa | analysis | recommendation")
    source_timestamp: str = Field(default="", description="Approximate mm:ss timestamp in the video, or empty for analytical items")
    evidence: str = Field(default="", description="Supporting quote or slide detail from the presentation or Q&A")
    confidence: float = Field(default=0.95, description="Confidence score between 0.0 and 1.0")
    verification_status: str = Field(default="supported", description="supported | unverified | contradicted")
    report_section: str = Field(default="", description="Section of the report where this claim is used")


class EHAReportAnalysis(BaseModel):
    company_info: CompanyInfo = Field(default_factory=CompanyInfo)
    multiple_presentations_detected: str = Field(default="", description="Empty if the recording covers a single company; otherwise brief note naming any additional company presentation and transition point excluded from this report")
    executive_overview: str = Field(description="Overview of the organisation, the initiatives presented and the key areas explored in the presentation and Q&A. No jury evaluation or commendation.")
    pillars_analysis: list[PillarAnalysisItem] = Field(default_factory=list, description="Pillar-by-pillar analysis of initiatives and practices")
    key_findings_and_impact: KeyFindingsAndImpact = Field(default_factory=KeyFindingsAndImpact)
    feedback_and_next_steps: FeedbackAndNextSteps = Field(default_factory=FeedbackAndNextSteps)
    conclusion: str = Field(description="Short paragraph that leads with the organisation's specific strengths and demonstrated achievements, with an optional closing concrete takeaway; not a next-steps recap")
    evidence_records: list[EvidenceRecord] = Field(default_factory=list, description="Internal structured evidence records backing key metrics and factual claims")
    transcript: str = Field(default="", description="Full verbatim transcript with speaker labels")


class DetectedPresentation(BaseModel):
    company_name: str = Field(description="Exact company name presented in this segment")
    presenter_name_and_designation: str = Field(default="Not specified", description="Presenter name(s) and designation(s); combine co-presenters from the same company")
    award_category: str = Field(default="Not mentioned", description="Official EHA award category nominated, or 'Not mentioned'")
    start_time: str = Field(description="Segment start timestamp in MM:SS or HH:MM:SS")
    end_time: str = Field(description="Segment end timestamp in MM:SS or HH:MM:SS, including associated Q&A")
    includes_qa: bool = Field(default=True, description="Whether associated Q&A discussion is included in this segment")
    confidence: float = Field(default=0.95, description="Boundary and identity confidence between 0.0 and 1.0")
    notes: str = Field(default="", description="Short note on co-presenters, Q&A window, or slide transitions")


class PresentationDetectionResult(BaseModel):
    presentations: list[DetectedPresentation] = Field(default_factory=list, description="Chronological list of distinct company presentations in the video")
    total_duration: str = Field(default="", description="Approximate total recording duration in MM:SS or HH:MM:SS")
    notes: str = Field(default="", description="Brief note on any excluded moderator housekeeping or non-company segments")


class PolishedEHAProse(BaseModel):
    """Restricted Pass-2 schema: edits ONLY narrative prose; never touches company_info, table rows, or transcript."""
    executive_overview: str
    pillars_analysis: list[PillarAnalysisItem]
    survey_and_qualitative_feedback: str = ""
    progress_against_objectives: str = ""
    feedback_and_next_steps: FeedbackAndNextSteps
    conclusion: str


# Legacy compatibility schema
class TimelineSegment(BaseModel):
    timestamp_range: str = Field(description="e.g. '00:00 - 05:10'")
    topic: str = Field(description="Topic discussed in this segment")
    has_slides: bool = Field(default=False, description="Whether presentation slides or screen shares are visible")


class QAItem(BaseModel):
    question: str = Field(description="The question, copied verbatim.")
    answer: str = Field(description="Concise answer synthesized from spoken dialogue and on-screen slides.")
    reasoning: str = Field(description="Evidence citing visual slides and spoken quotes.")
    timestamp: str = Field(default="", description="Relevant timestamp range in the video, e.g. '05:10 - 08:30'.")


class VideoAnalysis(BaseModel):
    company_name: str = Field(description="Company name mentioned or implied, or 'Not mentioned'.")
    company_category: str = Field(default="Not mentioned", description="Industry or category of the company.")
    video_duration: str = Field(default="Not available", description="Approximate video length as mm:ss.")
    language: str = Field(default="Not available", description="Main language(s) spoken.")
    summary: str = Field(default="", description="Neutral overview of the video.")
    timeline: list[TimelineSegment] = Field(default_factory=list)
    transcript: str = Field(default="", description="Full verbatim transcript.")
    qa: list[QAItem] = Field(default_factory=list)


PROMPT_FILE = config.BASE_DIR / "gemini_prompt_file.txt"


def _format_category_pillar_guidance() -> str:
    lines = []
    for cat in config.EHA_CONFIRMED_CATEGORIES:
        pillars_str = ", ".join(cat["pillars"])
        lines.append(f"{cat['id']}. {cat['name']} -> Suggested Pillars: {pillars_str}")
    lines.append("26. Best Use of Social Media for Hiring -> Suggested Pillars: Attraction & Onboarding")
    lines.append("27. Best Use of Technology to Engage Employees -> Suggested Pillars: Culture")
    return "\n".join(lines)


def build_prompt(focus_hint: str = "", isolated_segment: bool = False) -> str:
    """Load prompt template from file, inject category-to-pillar guidance and optional focus hint."""
    if PROMPT_FILE.exists():
        template = PROMPT_FILE.read_text(encoding="utf-8")
    else:
        template = "You are an analyst on the Employee Happiness Awards team. Analyze the presentation video and return EHAReportAnalysis JSON."
    prompt = template.replace("{CATEGORY_PILLAR_GUIDANCE}", _format_category_pillar_guidance())
    hint = (focus_hint or "").strip()
    if hint:
        if isolated_segment:
            prompt += (
                "\n\nTARGET ORGANISATION / ISOLATED SEGMENT OVERRIDE:\n"
                f"Generate an independent standalone report EXCLUSIVELY for: {hint}. "
                "Never include facts, headcount, initiatives, quotes, or figures from any other organisation. "
                "Because every company in the session receives its own separate report, leave `multiple_presentations_detected` as an empty string (`\"\"`).\n"
            )
        else:
            prompt += (
                "\n\nTARGET ORGANISATION / SEGMENT OVERRIDE:\n"
                f"Focus this report EXCLUSIVELY on: {hint}. "
                "Ignore any other organisation's presentation or Q&A outside this target, and note any excluded presentation in `multiple_presentations_detected`.\n"
            )
    return prompt


# --- Client / file handling ----------------------------------------------------
_CLIENT: genai.Client | None = None


def get_client() -> genai.Client:
    """Return one shared client with bounded HTTP timeouts."""
    global _CLIENT
    if not config.GEMINI_API_KEY or config.GEMINI_API_KEY.startswith("paste-"):
        raise ConfigError("GEMINI_API_KEY is not set. Add it to the .env file (see .env.example).")
    if _CLIENT is None:
        _CLIENT = genai.Client(
            api_key=config.GEMINI_API_KEY,
            http_options=types.HttpOptions(client_args={"timeout": 360.0}),
        )
    return _CLIENT


def _state_name(file_obj: Any) -> str:
    state = getattr(file_obj, "state", None)
    if state is None:
        return "STATE_UNSPECIFIED"
    return str(getattr(state, "name", state)).upper().replace("FILESTATE.", "")


def upload_and_wait(client: genai.Client, path: Path, ref: dict) -> Any:
    """Upload `path` via the File API and block until it is ACTIVE.

    `ref["name"]` is set as soon as the upload succeeds so the caller can delete
    the remote file in a `finally` block even if a later step fails.
    """
    mime = config.VIDEO_MIME_TYPES.get(path.suffix.lower(), "video/mp4")
    log.info("Uploading %s to Gemini File API (%s)...", path.name, mime)
    file_obj = client.files.upload(file=str(path), config=types.UploadFileConfig(mime_type=mime))
    ref["name"] = file_obj.name
    log.info("Uploaded as %s; waiting for processing...", file_obj.name)

    deadline = time.monotonic() + config.FILE_PROCESSING_TIMEOUT_S
    while True:
        state = _state_name(file_obj)
        if state == "ACTIVE":
            log.info("File is ACTIVE.")
            return file_obj
        if state == "FAILED":
            raise GeminiProcessingError(f"Gemini failed to process the video: {getattr(file_obj, 'error', None)}")
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Video was not ready after {config.FILE_PROCESSING_TIMEOUT_S}s (last state: {state})."
            )
        time.sleep(config.POLL_INTERVAL_S)
        file_obj = client.files.get(name=file_obj.name)


def delete_remote_file(name: str | None) -> None:
    if not name:
        return
    try:
        get_client().files.delete(name=name)
        log.info("Deleted Gemini file %s", name)
    except Exception as exc:  # cleanup must never raise
        log.warning("Could not delete Gemini file %s: %s", name, exc)


# --- JSON parsing ----------------------------------------------------------------
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)\s*```", re.DOTALL)


def parse_model_json(text: str) -> dict:
    """Parse the model's JSON robustly (handles ```json fences / stray prose)."""
    if not text or not text.strip():
        raise GeminiProcessingError("Gemini returned an empty response.")
    candidates = [text.strip()]
    candidates += [m.group(1) for m in _FENCE_RE.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise GeminiProcessingError(f"Could not parse JSON from Gemini response: {text[:300]!r}")


def normalize_analysis(data: dict) -> dict:
    """Normalize and validate arbitrary model output into the EHA report analysis format."""
    def _clean(val: Any, default: str = "") -> str:
        s = str(val or "").strip()
        return s if s else default

    raw_comp = data.get("company_info") or {}
    if not isinstance(raw_comp, dict):
        raw_comp = {}

    company_name = _clean(raw_comp.get("company_name") or data.get("company_name"), "Not mentioned")
    award_category_raw = _clean(raw_comp.get("award_category") or data.get("company_category"), "Not mentioned")
    award_category = config.resolve_official_category(award_category_raw)
    awards_edition = _clean(raw_comp.get("awards_edition"), config.DEFAULT_AWARDS_EDITION)
    industry = _clean(raw_comp.get("industry"), "Not specified")
    employee_headcount = re.sub(
        r"\b(?:passionate|dedicated|talented|dynamic|vibrant|amazing|world-class)\s+",
        "",
        _clean(raw_comp.get("employee_headcount"), "Not specified"),
        flags=re.IGNORECASE,
    ).strip() or "Not specified"
    year_of_establishment = _clean(raw_comp.get("year_of_establishment"), "Not specified")
    presenter_name_and_designation = _clean(raw_comp.get("presenter_name_and_designation"), "Not specified")

    company_info = {
        "company_name": company_name,
        "award_category": award_category,
        "awards_edition": awards_edition,
        "industry": industry,
        "employee_headcount": employee_headcount,
        "year_of_establishment": year_of_establishment,
        "presenter_name_and_designation": presenter_name_and_designation,
    }

    # 1. Executive Overview
    executive_overview = _clean(data.get("executive_overview") or data.get("summary"))

    # 2. Employee Initiatives & Practices (Pillar-wise)
    raw_pillars = data.get("pillars_analysis") or []
    pillars_analysis = []
    if isinstance(raw_pillars, list):
        for p in raw_pillars:
            if isinstance(p, dict):
                p_name = _clean(p.get("pillar_name"))
                p_init = _clean(p.get("initiatives_and_practices"))
                if p_name and p_init:
                    pillars_analysis.append({
                        "pillar_name": p_name,
                        "initiatives_and_practices": p_init,
                    })

    # If no structured pillars were parsed, fall back to extracting from legacy QA if present
    if not pillars_analysis and data.get("qa"):
        for q_item in data.get("qa", []):
            if isinstance(q_item, dict):
                q_text = str(q_item.get("question") or "")
                topic = q_text.split(":")[0].strip() if ":" in q_text else q_text[:30]
                pillars_analysis.append({
                    "pillar_name": topic,
                    "initiatives_and_practices": _clean(q_item.get("answer")),
                })

    # 3. Key Findings & Impact
    raw_impact = data.get("key_findings_and_impact") or {}
    if not isinstance(raw_impact, dict):
        raw_impact = {}

    measurable_outcomes = []
    for mo in raw_impact.get("measurable_outcomes") or []:
        if isinstance(mo, dict):
            m_name = _clean(mo.get("metric_name"))
            if m_name:
                measurable_outcomes.append({
                    "metric_name": m_name,
                    "baseline_or_previous": _clean(mo.get("baseline_or_previous"), "Not stated"),
                    "achieved_result": _clean(mo.get("achieved_result"), "Demonstrated"),
                    "context_and_significance": _clean(mo.get("context_and_significance")),
                })

    key_findings_and_impact = {
        "measurable_outcomes": measurable_outcomes,
        "survey_and_qualitative_feedback": _clean(raw_impact.get("survey_and_qualitative_feedback")),
        "progress_against_objectives": _clean(raw_impact.get("progress_against_objectives")),
    }

    # 4. Feedback & Next Steps
    raw_fb = data.get("feedback_and_next_steps") or {}
    if not isinstance(raw_fb, dict):
        raw_fb = {}

    def _clean_list(val: Any) -> list[str]:
        if not isinstance(val, list):
            return []
        return [_clean(v) for v in val if _clean(v)]

    feedback_and_next_steps = {
        "key_observations": _clean_list(raw_fb.get("key_observations")),
        "areas_of_opportunity": _clean_list(raw_fb.get("areas_of_opportunity")),
        "suggested_next_steps": _clean_list(raw_fb.get("suggested_next_steps")),
    }

    # 5. Conclusion
    conclusion = _clean(data.get("conclusion"))

    # Transcript
    transcript = _clean(data.get("transcript"), "[No transcript returned]")

    # Legacy QA synthesis for older consumers
    qa = []
    for p in pillars_analysis:
        qa.append({
            "question": f"Pillar: {p['pillar_name']}",
            "answer": p["initiatives_and_practices"],
            "reasoning": "",
            "timestamp": "",
        })

    multiple_presentations_detected = _clean(data.get("multiple_presentations_detected"))
    evidence_records = normalize_evidence_records(data.get("evidence_records"))

    return {
        "company_info": company_info,
        "multiple_presentations_detected": multiple_presentations_detected,
        "executive_overview": executive_overview,
        "pillars_analysis": pillars_analysis,
        "key_findings_and_impact": key_findings_and_impact,
        "feedback_and_next_steps": feedback_and_next_steps,
        "conclusion": conclusion,
        "evidence_records": evidence_records,
        "transcript": transcript,
        # Top-level legacy aliases for maximum backward compatibility
        "company_name": company_name,
        "company_category": award_category,
        "summary": executive_overview,
        "qa": qa,
        "timeline": data.get("timeline") or [],
        "video_duration": _clean(data.get("video_duration"), "Not available"),
        "language": _clean(data.get("language"), "Not available"),
    }


_JURY_RE = re.compile(
    r"\b(?:jury|judg(?:e|es|ing)|the\s+panel|panel\s+(?:explored|commended|praised|noted|observed|evaluated))\b",
    re.IGNORECASE,
)
_BUZZWORD_RE = re.compile(
    r"(?:\b(?:delve|tapestry|fostering|foster|beacon|pivotal|vital|crucial|showcase|underscore|"
    r"interplay|intricate|landscape|testament|enduring|unprecedented|exemplary|"
    r"industry-leading|transformative|holistic|robust|pioneering|sanctuary|"
    r"architecture|ecosystem|enhance|enhanced|enhancements|furthermore|moreover|"
    r"contextualise|contextualize|commencing|leverage|utilize|facilitate|empower|"
    r"streamline|elevate|enablement|experiential|immersive|comprehensive|commended|"
    r"remarkable|exceptional|encompass|encompassing|encompassed|unmistakable)\b|"
    r"\bdeep\s+appreciation\b|\bend-to-end\b|\bmoving\s+forward\b)",
    re.IGNORECASE,
)
_US_SPELLING_RE = re.compile(r"\b(?:centered|favorably|formalize)\b", re.IGNORECASE)
_COPULA_AVOID_RE = re.compile(
    r"(?:\b(?:serves|acts|stands|functions)\s+as\b|"
    r"\b(?:workplace|office|company|programme)\s+features\b)",
    re.IGNORECASE,
)
_TRAILING_ING_RE = re.compile(
    r",\s+(?:representing|recording|noting|reaching|providing|aligning|leaving|"
    r"allowing|addressing|ensuring|highlighting|underscoring|reflecting|showcasing|"
    r"fostering|generating|yielding|rebuilding)\b",
    re.IGNORECASE,
)
_CAUSAL_LEAP_RE = re.compile(
    r"(?:directly\s+(?:enhances|increases|boosts|drove|caused)\s+(?:output|productivity|revenue|growth)|"
    r"well-?being\s+directly\s+(?:increases|boosts|drives|enhances)|"
    r"\bcontributed\s+to\s+lifting\b|"
    r"\bcreates\s+(?:exceptional\s+|strong\s+)?(?:loyalty|engagement|retention|satisfaction)\b)",
    re.IGNORECASE,
)
_UPBEAT_CLOSER_RE = re.compile(
    r"(?:sustained\s+performance\s+as|well[- ]positioned\s+for|continued\s+success|"
    r"bright\s+future|journey\s+toward|\bas\s+it\s+scales\b|\bas\s+the\s+company\s+grows\b|"
    r"within\s+a\s+competitive\s+[a-z\s]+market)",
    re.IGNORECASE,
)
_OBS_PARTICIPLE_RE = re.compile(r",\s+[a-z]+ing\b")
_NEW_PROG_RE = re.compile(
    r"\b(?:launch\s+a\s+new|introduce\s+a\s+new|create\s+a\s+new|establish\s+a\s+new|new\s+artisan\s+academy)\b",
    re.IGNORECASE,
)
# Contentless filler stubs some drafts use to force sentence-length variety (client flagged
# this as unnatural/AI-sounding); these carry no fact and should be deleted, not translated.
_FILLER_STUB_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))(?:Routine matters here|Pay data remains scarce|Coaching costs nothing|"
    r"Attendance costs nothing|Real submissions replace guesswork|Outside bodies took note)\.",
    re.IGNORECASE,
)


def _report_text_parts(analysis: dict) -> list[str]:
    """Collect all narrative text fields in the report (excluding transcript)."""
    parts = [
        str(analysis.get("executive_overview") or ""),
        str(analysis.get("conclusion") or ""),
    ]
    for p in analysis.get("pillars_analysis") or []:
        if isinstance(p, dict):
            parts.append(str(p.get("initiatives_and_practices") or ""))
    impact = analysis.get("key_findings_and_impact") or {}
    if isinstance(impact, dict):
        for mo in impact.get("measurable_outcomes") or []:
            if isinstance(mo, dict):
                parts.extend([
                    str(mo.get("metric_name") or ""),
                    str(mo.get("baseline_or_previous") or ""),
                    str(mo.get("achieved_result") or ""),
                    str(mo.get("context_and_significance") or ""),
                ])
        parts.append(str(impact.get("survey_and_qualitative_feedback") or ""))
        parts.append(str(impact.get("progress_against_objectives") or ""))
    fb = analysis.get("feedback_and_next_steps") or {}
    if isinstance(fb, dict):
        for k in ("key_observations", "areas_of_opportunity", "suggested_next_steps"):
            for item in fb.get(k) or []:
                parts.append(str(item or ""))
    return parts


def quality_check(analysis: dict) -> list[str]:
    """Scan normalized analysis for EHA editorial policy issues. Warnings only; never rewrites."""
    warnings: list[str] = []
    full_text = "\n".join(_report_text_parts(analysis))

    jury_hits = sorted({m.group(0).lower() for m in _JURY_RE.finditer(full_text)})
    if jury_hits:
        warnings.append(f"Jury/judging reference found in report text: {', '.join(jury_hits)}")

    buzz_hits = sorted({m.group(0).lower() for m in _BUZZWORD_RE.finditer(full_text)})
    if buzz_hits:
        warnings.append(f"AI buzzword(s) found in report text: {', '.join(buzz_hits)}")

    structured_count = len(re.findall(r"\bstructured\b", full_text, re.IGNORECASE))
    if structured_count > 3:
        warnings.append(f"Word 'structured' repeated {structured_count} times (> 3).")

    ing_hits = [m.group(0).strip(", ") for m in _TRAILING_ING_RE.finditer(full_text)]
    if len(ing_hits) >= 2:
        warnings.append(f"Trailing ', [verb]-ing' AI-slop clauses found ({len(ing_hits)}x): {', '.join(sorted(set(h.lower() for h in ing_hits)))}")

    us_hits = sorted({m.group(0).lower() for m in _US_SPELLING_RE.finditer(full_text)})
    if us_hits:
        warnings.append(f"American spelling found (prefer British English): {', '.join(us_hits)}")

    multi_note = str(analysis.get("multiple_presentations_detected") or "").strip()
    if multi_note:
        warnings.append(f"Multiple presentations detected in recording: {multi_note}")

    copula_hits = sorted({m.group(0).lower() for m in _COPULA_AVOID_RE.finditer(full_text)})
    if copula_hits:
        warnings.append(f"Copula avoidance found (prefer 'is'/'are'): {', '.join(copula_hits)}")

    causal_hit = _CAUSAL_LEAP_RE.search(full_text)
    if causal_hit:
        warnings.append(f"Possible unverified causal leap: '{causal_hit.group(0)}'")

    conclusion = str(analysis.get("conclusion") or "")
    closer_hit = _UPBEAT_CLOSER_RE.search(conclusion)
    if closer_hit:
        warnings.append(f"Generic upbeat closer in conclusion: '{closer_hit.group(0)}'")

    stub_hits = [m.group(0).rstrip(".") for m in _FILLER_STUB_RE.finditer(full_text)]
    if stub_hits:
        warnings.append(f"Contentless filler stub sentence(s) found: {', '.join(sorted(set(stub_hits)))}")

    transcript = str(analysis.get("transcript") or "")
    if (
        re.search(r"\brevenue\b", full_text, re.IGNORECASE)
        and re.search(r"\bbusiness\s+growth\b", transcript, re.IGNORECASE)
        and not re.search(r"\brevenue\b", transcript, re.IGNORECASE)
    ):
        warnings.append("Report mentions 'revenue' although transcript only states 'business growth'.")

    fb = analysis.get("feedback_and_next_steps") or {}
    if isinstance(fb, dict):
        for k in ("key_observations", "areas_of_opportunity", "suggested_next_steps"):
            if not (fb.get(k) or []):
                warnings.append(f"Feedback subsection '{k}' is empty.")
        obs = fb.get("key_observations") or []
        participle_obs = sum(1 for item in obs if _OBS_PARTICIPLE_RE.search(str(item)))
        if len(obs) >= 3 and participle_obs >= 3:
            warnings.append("Repetitive ', [verb]-ing' sentence structure across Key Observations.")
        steps = fb.get("suggested_next_steps") or []
        if len(steps) > 5:
            warnings.append(f"Too many suggested_next_steps ({len(steps)} > 5).")
        for step in steps:
            m = _NEW_PROG_RE.search(str(step))
            if m:
                warnings.append(f"Suggested next step may propose a new programme ('{m.group(0)}'): {step}")

    return warnings


_POLISH_SYSTEM_PROMPT = """You are a senior British human editor on the Employee Happiness Awards (EHA) team.
Edit the JSON report prose below so it reads like crisp, natural, human-written British English with zero AI slop — while preserving EVERY fact, name, date, and number verbatim.

STRICT FACT LOCK:
- Keep the exact same pillars in `pillars_analysis` (same `pillar_name` order and count).
- Never invent, change, round, or omit any person's name, job title, company name, date, figure, or percentage.
- Never attribute anything to "the jury", "judges", or "the panel" (say "During the Q&A, discussion covered..." instead of "the panel explored...").
- Never add causal claims ("contributed to lifting...", "directly increased...").

HUMAN VOICE, READABILITY & ANTI-SLOP RULES:
1. Lower reading level to Grade 11–12 (plain, direct words): replace multi-syllable corporate noun-stacks ("organisational rebuilding", "developmental priorities", "operational adjustments", "established a strategic mandate", "question-and-answer segment", "immersive recruitment model") with everyday workplace English ("rebuilding the team", "training plans", "day-to-day changes", "set a target", "Q&A", "full-day trial").
2. Natural sentence-length variation (avoid parataxis): do NOT write strings of medium 12–18 word sentences back to back. Mix sentence lengths the way a sharp colleague writing a briefing note would — an occasional short, punchy sentence next to a longer one with a subordinate clause ("because", "while", "although") or a semicolon. Never put 3+ sentences of similar word count in a row. A short sentence must still carry real information (a fact, a figure, a named outcome) — never a contentless filler stub like "Routine matters here.", "Pay data remains scarce.", "Coaching costs nothing.", "Real submissions replace guesswork.", or "Outside bodies took note." Delete any sentence that could be cut without losing a fact.
3. Natural human punctuation: include 3 or 4 natural semicolons (`;`) to join related clauses into longer 30–40 word sentences, plus 2 or 3 brief parentheticals (`(...)`) across the full report; use zero em-dashes (`—`).
4. Active voice & clean grammar: rewrite passive bloat into active human subjects (e.g. "Managers check in informally during onboarding rather than at set 30-, 60-, and 90-day points.").
5. Banned words & phrases (0 occurrences allowed): delete or replace "Moving forward", "Looking ahead", "Going forward", "serves as", "acts as", "stands as", "functions as", "features" (use "has"/"is"), "immersive", "comprehensive", "end-to-end", "enablement", "experiential", "solid", "the panel", "commended", "delve", "foster", "fostering", "enhance", "enhanced", "enhancements", "furthermore", "moreover", "additionally", "systematically", "contextualise", "commencing", "robust", "holistic", "pivotal", "vital", "crucial", "showcase", "underscore", "highlight", "ecosystem", "remarkable", "exceptional", "encompass", "unmistakable", "deep appreciation".
6. Word repetition cap: use the word "structured" AT MOST ONCE in the entire prose (excluding quoted proper names like 'Structured Warmth'), and avoid repeating "across" or "framework" in every paragraph.
7. Zero trailing ', [verb]-ing' glosses: never end a sentence with ", representing...", ", recording...", ", noting...", ", reaching...", ", providing...", ", aligning...", ", leaving...", ", allowing...", ", ensuring...", ", generating...", ", yielding...", or ", rebuilding...". Delete redundant tails or split into a short sentence.
8. Advisory Conclusion (strengths first, no "must", no next-steps recap): `conclusion` must lead with the organisation's specific, demonstrated strengths and achievements (not a generic opener) — do NOT echo the wording of `executive_overview` verbatim, and do NOT tell management what they "must" do. Only add a second sentence naming a concrete next priority if it is not already a restatement of `suggested_next_steps` (for example, "Livrichy rebuilt its sales team from 5 to 65 agents while lifting 90-day retention to 89%. Raising survey completion past 66.2% is the clearest remaining gap.").
"""


def polish_report_prose(
    client: Any,
    model: str,
    analysis: dict,
    warnings: list[str] | None = None,
) -> dict:
    """Run a fast, text-only human-editor pass on narrative fields; fail-safe fallback to `analysis`."""
    impact = analysis.get("key_findings_and_impact") or {}
    payload = {
        "executive_overview": analysis.get("executive_overview") or "",
        "pillars_analysis": analysis.get("pillars_analysis") or [],
        "survey_and_qualitative_feedback": impact.get("survey_and_qualitative_feedback") or "",
        "progress_against_objectives": impact.get("progress_against_objectives") or "",
        "feedback_and_next_steps": analysis.get("feedback_and_next_steps") or {},
        "conclusion": analysis.get("conclusion") or "",
    }
    warn_block = ""
    if warnings:
        warn_block = "\nSPECIFIC ISSUES DETECTED IN THIS DRAFT (FIX EVERY ONE):\n" + "\n".join(
            f"- {w}" for w in warnings
        ) + "\n"

    user_msg = (
        f"{warn_block}\nDRAFT PROSE JSON TO EDIT:\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )
    try:
        resp = client.models.generate_content(
            model=model,
            contents=[_POLISH_SYSTEM_PROMPT, user_msg],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=PolishedEHAProse,
                temperature=0.2,
            ),
        )
        parsed = getattr(resp, "parsed", None)
        if isinstance(parsed, PolishedEHAProse):
            edited = parsed.model_dump()
        else:
            edited = parse_model_json(resp.text or "")

        out = copy.deepcopy(analysis)
        if edited.get("executive_overview"):
            out["executive_overview"] = str(edited["executive_overview"]).strip()
            out["summary"] = out["executive_overview"]
        if isinstance(edited.get("pillars_analysis"), list) and len(edited["pillars_analysis"]) == len(payload["pillars_analysis"]):
            out["pillars_analysis"] = [
                {
                    "pillar_name": str(orig.get("pillar_name") or p.get("pillar_name") or "").strip(),
                    "initiatives_and_practices": str(p.get("initiatives_and_practices") or orig.get("initiatives_and_practices") or "").strip(),
                }
                for orig, p in zip(payload["pillars_analysis"], edited["pillars_analysis"])
            ]
            out["qa"] = [
                {
                    "question": f"Pillar: {p['pillar_name']}",
                    "answer": p["initiatives_and_practices"],
                    "reasoning": "",
                    "timestamp": "",
                }
                for p in out["pillars_analysis"]
            ]
        out_impact = dict(out.get("key_findings_and_impact") or {})
        if "survey_and_qualitative_feedback" in edited:
            out_impact["survey_and_qualitative_feedback"] = str(edited.get("survey_and_qualitative_feedback") or "").strip()
        if "progress_against_objectives" in edited:
            out_impact["progress_against_objectives"] = str(edited.get("progress_against_objectives") or "").strip()
        out["key_findings_and_impact"] = out_impact

        raw_fb = edited.get("feedback_and_next_steps")
        if isinstance(raw_fb, dict):
            out["feedback_and_next_steps"] = {
                "key_observations": [str(x).strip() for x in (raw_fb.get("key_observations") or []) if str(x).strip()] or payload["feedback_and_next_steps"].get("key_observations", []),
                "areas_of_opportunity": [str(x).strip() for x in (raw_fb.get("areas_of_opportunity") or []) if str(x).strip()] or payload["feedback_and_next_steps"].get("areas_of_opportunity", []),
                "suggested_next_steps": [str(x).strip() for x in (raw_fb.get("suggested_next_steps") or []) if str(x).strip()] or payload["feedback_and_next_steps"].get("suggested_next_steps", []),
            }
        if edited.get("conclusion"):
            out["conclusion"] = str(edited["conclusion"]).strip()
        log.info("Completed Pass-2 human prose polish using %s.", model)
        return out
    except Exception as exc:
        log.warning("Pass-2 prose polish skipped due to error (%s); keeping Pass-1 output.", exc)
        return analysis


def _dedupe_warnings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _generate_with_model_fallback(
    client: Any,
    contents: list[Any],
    response_schema: Any,
    temperature: float = 0.1,
) -> tuple[Any, str]:
    """Invoke Gemini structured JSON generation with automatic fallback across configured models."""
    candidate_models = [config.GEMINI_MODEL]
    fallback = getattr(config, "GEMINI_FALLBACK_MODEL", "").strip()
    if fallback and fallback != config.GEMINI_MODEL:
        candidate_models.append(fallback)

    response = None
    used_model = config.GEMINI_MODEL
    last_err = None

    for m_idx, current_model in enumerate(candidate_models):
        has_fallback = m_idx < len(candidate_models) - 1
        max_attempts = 1 if has_fallback else 2
        log.info("Requesting %s from %s (attempt limit: %d)...", getattr(response_schema, "__name__", "JSON"), current_model, max_attempts)

        model_succeeded = False
        for attempt in range(1, max_attempts + 1):
            try:
                response = client.models.generate_content(
                    model=current_model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=response_schema,
                        temperature=temperature,
                    ),
                )
                used_model = current_model
                model_succeeded = True
                log.info("Successfully received response from %s!", current_model)
                break
            except errors.APIError as e:
                last_err = e
                status_code = getattr(e, "code", None)
                err_msg = getattr(e, "message", str(e))
                is_transient = (
                    status_code in (503, 429, 500)
                    or "high demand" in err_msg.lower()
                    or "unavailable" in err_msg.lower()
                )
                if is_transient and has_fallback:
                    log.warning(
                        "Gemini %s is experiencing high demand (status %s). Switching immediately to fallback model %s...",
                        current_model, status_code, candidate_models[m_idx + 1],
                    )
                    break
                if is_transient and attempt < max_attempts:
                    backoff = attempt * 3
                    log.warning(
                        "Gemini %s returned %s on attempt %d/%d ('%s'). Retrying in %ds...",
                        current_model, status_code, attempt, max_attempts, err_msg, backoff,
                    )
                    time.sleep(backoff)
                else:
                    if not has_fallback:
                        raise GeminiProcessingError(f"Gemini API error ({status_code}): {err_msg}") from e
                    break
            except Exception as e:
                last_err = e
                err_str = str(e).lower()
                is_transient = (
                    "503" in err_str
                    or "429" in err_str
                    or "high demand" in err_str
                    or "unavailable" in err_str
                    or "deadline" in err_str
                    or "timeout" in err_str
                    or "timed out" in err_str
                    or "readerror" in err_str
                    or "connecterror" in err_str
                    or "no route to host" in err_str
                    or "connection reset" in err_str
                )
                if is_transient and has_fallback:
                    log.warning(
                        "Gemini %s transient error / timeout (%s). Switching immediately to fallback model %s...",
                        current_model, e, candidate_models[m_idx + 1],
                    )
                    break
                if is_transient and attempt < max_attempts:
                    backoff = attempt * 3
                    log.warning("Gemini transient error on attempt %d/%d (%s). Retrying in %ds...", attempt, max_attempts, e, backoff)
                    time.sleep(backoff)
                else:
                    if not has_fallback:
                        raise
                    break

        if model_succeeded:
            break

    if response is None:
        raise GeminiProcessingError(f"Gemini request failed across models ({', '.join(candidate_models)}): {last_err}")
    return response, used_model


_DETECTION_PROMPT_TEMPLATE = """You are a session segmentation analyst for the Employee Happiness Awards (EHA).
Watch and listen to the entire judging session recording from start to finish and identify every distinct ORGANISATION / COMPANY presentation in chronological order.

CRITICAL SEGMENTATION RULES:
1. One entry per distinct company: If two or more co-presenters represent the SAME company (for example, an HR Director and a Head of Sales co-presenting together or handing off mid-deck), group them into ONE single presentation entry and list all their names and titles in `presenter_name_and_designation`. Never split a single company's co-presenters into separate entries.
2. Include associated Q&A: Each company's `[start_time, end_time]` window must start when that company is introduced or begins presenting and end AFTER that company's Q&A discussion concludes (just before the next company is introduced or before closing moderator housekeeping). Set `includes_qa: true` when Q&A is present.
3. Exclude pure moderator/jury housekeeping: Waiting-room pauses, internal moderator briefings, or scheduling discussions where no company is presenting (such as a trailing moderator briefing after the final presenter leaves) must NOT be listed as a company presentation. End the preceding company's `end_time` when their Q&A concludes, and mention any excluded housekeeping window in top-level `notes`.
4. Format timestamps clearly as `MM:SS` (e.g. `00:00`, `26:33`, `30:22`, `57:12`) or `HH:MM:SS` (e.g. `01:12:13`).
5. Match `award_category` to one of the official EHA categories below when stated or shown on slides; otherwise write `"Not mentioned"`:
{CATEGORY_NAMES}
6. Set `confidence` (`0.0` to `1.0`) based on how clearly the company identity and transition boundaries are established (`>= 0.85` when clear; `< 0.80` if uncertain).
"""


def normalize_detected_presentations(data: dict) -> dict:
    """Normalize raw model output for multi-presentation detection."""
    raw_list = data.get("presentations") or []
    presentations: list[dict[str, Any]] = []
    if isinstance(raw_list, list):
        for idx, item in enumerate(raw_list, 1):
            if not isinstance(item, dict):
                continue
            cname = str(item.get("company_name") or "").strip()
            if not cname:
                continue
            try:
                conf = float(item.get("confidence", 0.9))
                conf = max(0.0, min(1.0, conf))
            except (TypeError, ValueError):
                conf = 0.9
            presentations.append({
                "index": idx,
                "company_name": cname,
                "presenter_name_and_designation": str(item.get("presenter_name_and_designation") or "Not specified").strip() or "Not specified",
                "award_category": config.resolve_official_category(str(item.get("award_category") or "").strip()),
                "start_time": str(item.get("start_time") or "00:00").strip() or "00:00",
                "end_time": str(item.get("end_time") or "").strip(),
                "includes_qa": bool(item.get("includes_qa", True)),
                "confidence": round(conf, 3),
                "notes": str(item.get("notes") or "").strip(),
            })

    needs_manual_review = (
        len(presentations) != 1
        or any(p["confidence"] < 0.80 or not p["end_time"] for p in presentations)
    )
    return {
        "presentations": presentations,
        "total_duration": str(data.get("total_duration") or "").strip(),
        "notes": str(data.get("notes") or "").strip(),
        "needs_manual_review": needs_manual_review,
    }


def _make_video_part(file_obj: Any, fps: float | None = None) -> Any:
    """Attach Gemini VideoMetadata(fps=...) when supported; fall back to raw file_obj."""
    uri = getattr(file_obj, "uri", None)
    if fps and fps > 0 and uri:
        mime = getattr(file_obj, "mime_type", None) or "video/mp4"
        return types.Part(
            file_data=types.FileData(file_uri=uri, mime_type=mime),
            video_metadata=types.VideoMetadata(fps=fps),
        )
    return file_obj


def detect_presentations(path: Path, ref: dict) -> dict:
    """Upload recording to Gemini File API and detect all distinct company presentations and boundaries."""
    client = get_client()
    file_obj = upload_and_wait(client, path, ref)
    cat_names = "\n".join(f"- {c['name']}" for c in config.EHA_CONFIRMED_CATEGORIES)
    prompt_text = _DETECTION_PROMPT_TEMPLATE.replace("{CATEGORY_NAMES}", cat_names)
    video_part = _make_video_part(file_obj, fps=getattr(config, "GEMINI_DETECT_FPS", 0.2))

    response, used_model = _generate_with_model_fallback(
        client,
        contents=[video_part, prompt_text],
        response_schema=PresentationDetectionResult,
        temperature=0.0,
    )
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, PresentationDetectionResult):
        data = parsed.model_dump()
    else:
        data = parse_model_json(response.text or "")
    out = normalize_detected_presentations(data)
    out["model"] = used_model
    return out


# --- Main entry point -----------------------------------------------------------
def analyze_video(path: Path, ref: dict, focus_hint: str = "", isolated_segment: bool = False) -> dict:
    """Upload the video, ask Gemini for transcript + answers, return parsed dict."""
    client = get_client()
    file_obj = upload_and_wait(client, path, ref)
    prompt_text = build_prompt(focus_hint=focus_hint, isolated_segment=isolated_segment)
    video_part = _make_video_part(file_obj, fps=getattr(config, "GEMINI_ANALYZE_FPS", 0.5))

    response, used_model = _generate_with_model_fallback(
        client,
        contents=[video_part, prompt_text],
        response_schema=EHAReportAnalysis,
        temperature=0.0,
    )

    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, (EHAReportAnalysis, VideoAnalysis)):
        data = parsed.model_dump()
    else:
        data = parse_model_json(response.text or "")
    analysis = normalize_analysis(data)
    if isolated_segment:
        analysis["multiple_presentations_detected"] = ""

    ver_report = validate_and_filter_evidence(analysis)
    warnings = _dedupe_warnings(quality_check(analysis) + ver_report["warnings"])

    if getattr(config, "ENABLE_PROSE_POLISH", True):
        analysis = polish_report_prose(client, used_model, analysis, warnings=warnings)
        ver_report = validate_and_filter_evidence(analysis)
        warnings = _dedupe_warnings(quality_check(analysis) + ver_report["warnings"])

    analysis["quality_warnings"] = warnings
    for w in warnings:
        log.warning("EHA quality check: %s", w)
    analysis["model"] = used_model

    usage = getattr(response, "usage_metadata", None)
    if usage:
        analysis["usage"] = {
            "prompt_token_count": getattr(usage, "prompt_token_count", 0),
            "candidates_token_count": getattr(usage, "candidates_token_count", 0),
            "total_token_count": getattr(usage, "total_token_count", 0),
        }
    else:
        analysis["usage"] = {}
    return analysis
