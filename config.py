"""Central configuration. All tunables and secrets are loaded here.

Secrets come from a `.env` file in the project root (see `.env.example`).
Category-to-pillar mappings come from `eha_categories.json` (overridable via `EHA_CATEGORIES_FILE`)
so categories and pillars can be reconfigured without modifying Python source code.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# --- Paths -------------------------------------------------------------------
TEMP_DIR = Path("/tmp") if os.getenv("VERCEL") else BASE_DIR / "temp"  # on Vercel /tmp is writable
STATIC_DIR = BASE_DIR / "static"      # frontend files
FONTS_DIR = BASE_DIR / "fonts"        # bundled Unicode fonts for the PDF
TEMP_DIR.mkdir(parents=True, exist_ok=True)

# --- Secrets (from .env) -----------------------------------------------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()       # Gemini API key
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()                # Brevo API key
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()  # Gmail App Password

# --- AWS S3 (Direct Storage) -------------------------------------------------
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "").strip()
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "").strip()
AWS_REGION = os.getenv("AWS_REGION", "ap-south-1").strip()
S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "eventyst-videos").strip()
S3_PREFIX = os.getenv("S3_PREFIX", "uploads/").strip()
S3_ENABLED = bool(AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY and S3_BUCKET_NAME)

# --- Gemini ------------------------------------------------------------------
# Change the model here (or set GEMINI_MODEL in .env).
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite").strip()
FILE_PROCESSING_TIMEOUT_S = int(os.getenv("FILE_PROCESSING_TIMEOUT_S", "1200"))   # max wait for uploaded video to become ACTIVE
POLL_INTERVAL_S = 3
ENABLE_PROSE_POLISH = os.getenv("ENABLE_PROSE_POLISH", "true").strip().lower() in ("1", "true", "yes")

# --- Video Preprocessing & Gemini Sampling -----------------------------------
VIDEO_PREPROCESS_ENABLED = os.getenv("VIDEO_PREPROCESS_ENABLED", "true").strip().lower() in ("1", "true", "yes")
VIDEO_DETECT_MAX_HEIGHT = int(os.getenv("VIDEO_DETECT_MAX_HEIGHT", "480"))
VIDEO_DETECT_ENCODE_FPS = float(os.getenv("VIDEO_DETECT_ENCODE_FPS", "0.5"))
VIDEO_ANALYZE_MAX_HEIGHT = int(os.getenv("VIDEO_ANALYZE_MAX_HEIGHT", "720"))
VIDEO_ANALYZE_ENCODE_FPS = float(os.getenv("VIDEO_ANALYZE_ENCODE_FPS", "1.0"))
GEMINI_DETECT_FPS = float(os.getenv("GEMINI_DETECT_FPS", "0.2"))
GEMINI_ANALYZE_FPS = float(os.getenv("GEMINI_ANALYZE_FPS", "0.5"))
BATCH_MAX_WORKERS = max(1, int(os.getenv("BATCH_MAX_WORKERS", "3")))

# --- Email -------------------------------------------------------------------
EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "brevo").strip().lower()   # brevo | gmail
# Sender address (BREVO_SENDER_EMAIL is accepted as a legacy alias).
SENDER_EMAIL = (os.getenv("SENDER_EMAIL") or os.getenv("BREVO_SENDER_EMAIL") or "rk26.ftw@gmail.com").strip()
SENDER_NAME = (os.getenv("SENDER_NAME") or os.getenv("BREVO_SENDER_NAME") or "Employee Happiness Awards").strip()
EMAIL_SUBJECT = "EHA | Insights & Analysis Report"
MAX_ATTACHMENT_MB = 5
SEND_LIMIT_PER_MINUTE = 10

# --- Uploads -----------------------------------------------------------------
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "5120"))
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi"}
VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

# --- EHA Report Settings & Configurable Category-to-Pillar Mappings ----------
REPORT_TITLE = "EHA | Insights & Analysis Report"
PDF_FOOTER_TEXT = "Employee Happiness Awards | Confidential"
DEFAULT_AWARDS_EDITION = "Employee Happiness Awards UAE 2026"
EHA_LOGO_PATH = STATIC_DIR / "eha_logo.png"
EHA_CATEGORIES_FILE = Path(os.getenv("EHA_CATEGORIES_FILE", str(BASE_DIR / "eha_categories.json")))

_DEFAULT_PILLARS = [
    "Attraction & Onboarding",
    "Learning & Growth",
    "Well-being",
    "Leadership & Strategy",
    "Culture",
    "Retention & Exit",
]

EHA_LIFECYCLE_PILLARS: list[str] = list(_DEFAULT_PILLARS)
EHA_CONFIRMED_CATEGORIES: list[dict[str, Any]] = []
CATEGORY_PILLAR_MAPPING: dict[str, list[str]] = {}


def _normalize_category_key(text: str) -> str:
    """Normalize quotes, dashes, whitespace, and symbols for robust matching."""
    s = text.lower().strip()
    s = re.sub(r"[‘’'\"`]", "", s)
    s = re.sub(r"[–—−]", "-", s)
    s = s.replace("&", "and")
    s = re.sub(r"\s+", " ", s)
    return s


def reload_category_config(path: Path | str | None = None) -> None:
    """Load or reload category-to-pillar mappings from external JSON without modifying code."""
    cfg_path = Path(path) if path else Path(os.getenv("EHA_CATEGORIES_FILE", str(EHA_CATEGORIES_FILE)))
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))

    pillars = [str(p).strip() for p in (raw.get("lifecycle_pillars") or _DEFAULT_PILLARS) if str(p).strip()]
    cats = raw.get("categories") or []
    aliases = raw.get("aliases") or {}

    EHA_LIFECYCLE_PILLARS.clear()
    EHA_LIFECYCLE_PILLARS.extend(pillars)

    EHA_CONFIRMED_CATEGORIES.clear()
    mapping: dict[str, list[str]] = {}

    for idx, cat in enumerate(cats, 1):
        if not isinstance(cat, dict) or not cat.get("name"):
            continue
        c_pillars = [str(p).strip() for p in (cat.get("pillars") or pillars) if str(p).strip()]
        entry = {
            "id": int(cat.get("id", idx)),
            "name": str(cat["name"]).strip(),
            "pillars": c_pillars,
            "desc": str(cat.get("desc") or "").strip(),
        }
        EHA_CONFIRMED_CATEGORIES.append(entry)
        norm_name = _normalize_category_key(entry["name"])
        mapping[norm_name] = c_pillars
        clean_name = re.sub(r"\s*\(.*?\)", "", norm_name).strip()
        mapping[clean_name] = c_pillars

    for alias_key, alias_pillars in aliases.items():
        norm_alias = _normalize_category_key(str(alias_key))
        mapping[norm_alias] = [str(p).strip() for p in alias_pillars if str(p).strip()]

    CATEGORY_PILLAR_MAPPING.clear()
    CATEGORY_PILLAR_MAPPING.update(mapping)


reload_category_config()


def resolve_official_category(category: str | None, min_token_overlap: float = 0.5) -> str:
    """Snap free-text award category to the closest official EHA category name.

    The model occasionally lifts a category-shaped phrase from an org's own motto or
    tagline (e.g. "Rise to Success Award" from "The Rise to Success: Not just rising
    myself..."), which is not a real EHA category. Per the client's accuracy rule
    (omit rather than invent), anything that cannot be confidently matched to an
    official category name or a known alias is reported as "Not mentioned" instead
    of being printed verbatim in the client-facing PDF.
    """
    if not category:
        return "Not mentioned"
    norm = _normalize_category_key(category)
    if norm in ("not mentioned", "not specified", "n a", "none", ""):
        return "Not mentioned"

    def _clean_cat_name(name: str) -> str:
        return re.sub(r"\s*\(.*?\)", "", _normalize_category_key(name)).strip()

    # 1. Exact / long-substring match against official category names (canonical display name).
    for cat in EHA_CONFIRMED_CATEGORIES:
        cat_norm = _clean_cat_name(cat["name"])
        if norm == cat_norm or cat_norm in norm or (len(norm) >= 12 and norm in cat_norm):
            return cat["name"]

    # 2. Known alias match — exact match or full alias phrase contained in normalized input.
    if norm in CATEGORY_PILLAR_MAPPING:
        return category.strip()
    for alias_key in CATEGORY_PILLAR_MAPPING:
        if len(alias_key) >= 6 and alias_key in norm:
            return category.strip()

    # 3. Fuzzy token-overlap fallback against official category names only.
    best_name: str | None = None
    best_score = 0.0
    norm_tokens = set(norm.split())
    for cat in EHA_CONFIRMED_CATEGORIES:
        cat_tokens = set(_clean_cat_name(cat["name"]).split())
        if not norm_tokens or not cat_tokens:
            continue
        overlap = len(norm_tokens & cat_tokens) / len(norm_tokens | cat_tokens)
        if overlap > best_score:
            best_score = overlap
            best_name = cat["name"]
    if best_name and best_score >= min_token_overlap:
        return best_name

    return "Not mentioned"


def get_applicable_pillars(category: str | None) -> list[str]:
    """Resolve applicable pillars based on category string, defaulting to all six pillars."""
    if not category:
        return list(EHA_LIFECYCLE_PILLARS)
    norm = _normalize_category_key(category)
    if norm in CATEGORY_PILLAR_MAPPING:
        return list(CATEGORY_PILLAR_MAPPING[norm])
    for cat_key, pillars in CATEGORY_PILLAR_MAPPING.items():
        if cat_key in norm or norm in cat_key:
            return list(pillars)
    return list(EHA_LIFECYCLE_PILLARS)


# --- Legacy compatibility questions (fallback) ------------------------------
QUESTIONS = [
    "Six Pillars of Wellbeing: What are the six pillars of employee wellbeing identified or referenced in the presentation, and what is the organisation's core philosophy on each?",
    "Initiatives Implemented: What specific programmes, initiatives, or workplace policies have been implemented to support employee wellbeing across these pillars?",
    "Key Findings & Impact: What measurable improvements, metrics, survey feedback, or notable findings resulted from the initiatives discussed?",
    "Growth & Professional Development: How does the organisation foster continuous learning, skill enhancement, and career growth within its employee wellbeing framework?",
    "Feedback & Long-term Sustainability: How is employee feedback gathered and evaluated, and how does leadership ensure these initiatives remain effective and sustainable over time?",
]
