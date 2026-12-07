"""Shared pipeline: presentation detection, clip isolation, Gemini analysis -> PDF -> cleanup.

Emailing is a separate, user-triggered step (see /send-report in app.py).
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import config
from gemini_client import analyze_video, delete_remote_file, detect_presentations
from pdf_report import build_pdf, clean_company, is_available_detail

log = logging.getLogger(__name__)

_SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SESSION_TTL_S = 14400


def safe_delete_temp(path: Path | None) -> None:
    """Delete `path` ONLY if it lives directly inside temp/. Never touches anything else."""
    if not path:
        return
    try:
        resolved = Path(path).resolve()
        if resolved.parent != config.TEMP_DIR.resolve():
            log.warning("Refusing to delete non-temp path: %s", resolved)
            return
        resolved.unlink(missing_ok=True)
        log.info("Deleted temp file %s", resolved.name)
    except Exception as exc:  # cleanup must never raise
        log.warning("Could not delete %s: %s", path, exc)


def make_report_id(now: datetime) -> str:
    return f"EHA-{now:%Y%m%d}-{uuid.uuid4().hex[:4].upper()}"


def parse_timestamp_seconds(ts: str | None) -> float | None:
    """Parse 'MM:SS' (including '72:13') or 'HH:MM:SS' into total seconds."""
    raw = str(ts or "").strip()
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [float(p.strip()) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 2:
        return nums[0] * 60.0 + nums[1]
    return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]


def _find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if Path(candidate).is_file():
            return candidate
    return None


def preprocess_video(
    src_path: Path,
    out_path: Path,
    *,
    max_height: int = 720,
    encode_fps: float = 1.0,
    crf: int = 24,
    start_time: str = "",
    end_time: str = "",
    pad_seconds: float = 2.0,
) -> bool:
    """Create a slide-optimized proxy (downscaled, low-FPS stillimage, mono speech audio, +faststart).

    Optionally slices `[start_time, end_time]` in the same pass. Returns True when `out_path`
    was created cleanly and is smaller than `src_path` (or when slicing a sub-segment).
    Falls back cleanly to False if ffmpeg is unavailable or fails.
    """
    if not getattr(config, "VIDEO_PREPROCESS_ENABLED", True):
        return False
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        return False

    src = Path(src_path)
    if not src.is_file():
        return False

    is_slice = bool(start_time or end_time)
    start_s = parse_timestamp_seconds(start_time) if start_time else None
    end_s = parse_timestamp_seconds(end_time) if end_time else None
    if is_slice:
        if start_s is None:
            start_s = 0.0
        if end_s is not None and end_s <= start_s:
            log.warning("Invalid segment bounds (%s -> %s); skipping preprocess slice.", start_time, end_time)
            return False

    max_w = int(round(max_height * 16 / 9))
    vf = (
        f"scale='min({max_w},iw)':'min({max_height},ih)':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )

    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
    if is_slice:
        s_pad = max(0.0, (start_s or 0.0) - pad_seconds)
        e_pad = (end_s + pad_seconds) if end_s is not None else None
        cmd += ["-ss", f"{s_pad:.2f}"]
        if e_pad is not None:
            cmd += ["-to", f"{e_pad:.2f}"]
    cmd += [
        "-i", str(src),
        "-vf", vf,
        "-r", f"{encode_fps:g}",
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", str(crf),
        "-g", "5", "-keyint_min", "5", "-sc_threshold", "0",
        "-pix_fmt", "yuv420p",
        "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "48k",
        "-movflags", "+faststart",
        str(out_path),
    ]

    try:
        t0 = time.monotonic()
        subprocess.run(cmd, check=True, timeout=600)
        if not out_path.is_file() or out_path.stat().st_size <= 1024:
            safe_delete_temp(out_path)
            return False
        orig_mb = src.stat().st_size / 1e6
        new_mb = out_path.stat().st_size / 1e6
        if not is_slice and out_path.stat().st_size >= src.stat().st_size:
            log.info("Preprocess output (%.1f MB) >= original (%.1f MB); keeping original.", new_mb, orig_mb)
            safe_delete_temp(out_path)
            return False
        pct = (1.0 - (new_mb / orig_mb)) * 100.0 if orig_mb > 0 else 0.0
        log.info(
            "Preprocessed %s -> %s: %.1f MB -> %.1f MB (-%.1f%%) in %.1fs (%dp @ %gfps, mono 48k AAC)",
            src.name, out_path.name, orig_mb, new_mb, pct, time.monotonic() - t0, max_height, encode_fps,
        )
        return True
    except Exception as exc:
        log.warning("ffmpeg preprocessing failed (%s); falling back to un-preprocessed path.", exc)
        safe_delete_temp(out_path)
        return False


def slice_video_segment(
    video_path: Path,
    start_time: str,
    end_time: str,
    out_path: Path,
    pad_seconds: float = 2.0,
) -> bool:
    """Physically isolate `[start_time, end_time]` into `out_path` via ffmpeg.

    Returns True when a valid isolated clip was created, or False when ffmpeg is
    unavailable or timestamps cannot be sliced (allowing timestamp-scoped fallback).
    """
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        log.info("ffmpeg not found; falling back to timestamp-scoped prompt isolation.")
        return False

    start_s = parse_timestamp_seconds(start_time)
    if start_s is None:
        start_s = 0.0
    end_s = parse_timestamp_seconds(end_time)
    if end_s is not None and end_s <= start_s:
        log.warning("Invalid segment bounds (%s -> %s); skipping physical slice.", start_time, end_time)
        return False

    s_pad = max(0.0, start_s - pad_seconds)
    e_pad = (end_s + pad_seconds) if end_s is not None else None

    # Attempt 1: near-instant stream copy
    cmd_copy = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{s_pad:.2f}"]
    if e_pad is not None:
        cmd_copy += ["-to", f"{e_pad:.2f}"]
    cmd_copy += ["-i", str(video_path), "-c", "copy", "-avoid_negative_ts", "make_zero", str(out_path)]

    try:
        subprocess.run(cmd_copy, check=True, timeout=120)
        if out_path.is_file() and out_path.stat().st_size > 1024:
            log.info("Sliced segment [%s - %s] -> %s (%.1f MB)", start_time, end_time or "end", out_path.name, out_path.stat().st_size / 1e6)
            return True
    except Exception as exc:
        log.warning("ffmpeg stream-copy slice failed (%s); attempting fast re-encode...", exc)

    # Attempt 2: fast re-encode fallback (handles rare keyframe/codec quirks)
    safe_delete_temp(out_path)
    cmd_enc = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{s_pad:.2f}"]
    if e_pad is not None:
        cmd_enc += ["-to", f"{e_pad:.2f}"]
    cmd_enc += [
        "-i", str(video_path),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-c:a", "aac", "-b:a", "96k",
        str(out_path),
    ]
    try:
        subprocess.run(cmd_enc, check=True, timeout=240)
        if out_path.is_file() and out_path.stat().st_size > 1024:
            log.info("Re-encoded segment [%s - %s] -> %s", start_time, end_time or "end", out_path.name)
            return True
    except Exception as exc:
        log.warning("ffmpeg re-encode slice failed (%s); falling back to timestamp-scoped prompt.", exc)

    safe_delete_temp(out_path)
    return False


# --- Session staging for multi-presentation review ---------------------------
def cleanup_expired_sessions(max_age_s: int = _SESSION_TTL_S) -> None:
    """Remove any staged `session_*` files in temp/ older than `max_age_s`."""
    now = time.time()
    try:
        for item in config.TEMP_DIR.glob("session_*"):
            try:
                if now - item.stat().st_mtime > max_age_s:
                    safe_delete_temp(item)
            except OSError:
                continue
    except OSError:
        pass


def stage_session_video(temp_upload_path: Path, original_name: str) -> tuple[str, Path]:
    """Move an uploaded temp video into a session-tracked temp path for subsequent batch generation."""
    cleanup_expired_sessions()
    session_id = uuid.uuid4().hex
    ext = Path(original_name).suffix.lower() or temp_upload_path.suffix.lower() or ".mp4"
    staged_video = config.TEMP_DIR / f"session_{session_id}{ext}"
    meta_path = config.TEMP_DIR / f"session_{session_id}.json"

    temp_upload_path.replace(staged_video)
    meta_path.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "video_filename": staged_video.name,
                "original_name": Path(original_name or "video.mp4").name,
                "created_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    return session_id, staged_video


def resolve_session_info(session_id: str) -> tuple[Path, str, bool]:
    """Resolve `(video_path, original_name, is_optimized)` for a valid staged `session_id`."""
    sid = (session_id or "").strip().lower()
    if not _SESSION_ID_RE.match(sid):
        raise ValueError("Invalid or expired session ID. Please upload the video again.")
    meta_path = config.TEMP_DIR / f"session_{sid}.json"
    if not meta_path.is_file():
        raise ValueError("Upload session expired or was already processed. Please upload the video again.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    video_path = config.TEMP_DIR / str(meta.get("video_filename") or "")
    if not video_path.is_file():
        safe_delete_temp(meta_path)
        raise ValueError("Staged session video is no longer available. Please upload the video again.")
    return video_path, str(meta.get("original_name") or video_path.name), bool(meta.get("is_optimized", False))


def resolve_session_video(session_id: str) -> tuple[Path, str]:
    """Resolve `(video_path, original_name)` for a valid staged `session_id`."""
    video_path, orig_name, _ = resolve_session_info(session_id)
    return video_path, orig_name


def cleanup_session(session_id: str) -> None:
    """Delete both the staged video and metadata JSON for `session_id`."""
    sid = (session_id or "").strip().lower()
    if not _SESSION_ID_RE.match(sid):
        return
    meta_path = config.TEMP_DIR / f"session_{sid}.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            vname = str(meta.get("video_filename") or "")
            if vname:
                safe_delete_temp(config.TEMP_DIR / vname)
        except Exception:
            pass
        safe_delete_temp(meta_path)
    for leftover in config.TEMP_DIR.glob(f"session_{sid}*"):
        safe_delete_temp(leftover)


def run_detect_presentations(
    video_path: Path,
    delete_video_after: bool = False,
    session_id: str | None = None,
) -> dict:
    """Detect all distinct company presentations in `video_path`.

    When `session_id` is supplied, encodes the session once into a reusable 720p@1fps
    keyframed MP4 (`session_<id>_opt.mp4`), updates session metadata, deletes the raw
    upload immediately, and reuses that optimized file for instant `-c copy` slicing.
    """
    gemini_ref: dict = {"name": None}
    src = Path(video_path)
    sid = (session_id or "").strip().lower()
    if sid and _SESSION_ID_RE.match(sid):
        opt_path = config.TEMP_DIR / f"session_{sid}_opt.mp4"
        opt_ok = preprocess_video(
            src,
            opt_path,
            max_height=getattr(config, "VIDEO_ANALYZE_MAX_HEIGHT", 720),
            encode_fps=getattr(config, "VIDEO_ANALYZE_ENCODE_FPS", 1.0),
            crf=24,
        )
        if opt_ok:
            meta_path = config.TEMP_DIR / f"session_{sid}.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    meta["video_filename"] = opt_path.name
                    meta["is_optimized"] = True
                    meta_path.write_text(json.dumps(meta), encoding="utf-8")
                    safe_delete_temp(src)
                    src = opt_path
                except Exception as exc:
                    log.warning("Could not update session metadata for %s: %s", sid, exc)
        try:
            return detect_presentations(src, gemini_ref)
        finally:
            delete_remote_file(gemini_ref["name"])
            if delete_video_after:
                safe_delete_temp(src)

    proxy_path = config.TEMP_DIR / f"proxy_{uuid.uuid4().hex}.mp4"
    use_proxy = False
    try:
        use_proxy = preprocess_video(
            src,
            proxy_path,
            max_height=getattr(config, "VIDEO_DETECT_MAX_HEIGHT", 480),
            encode_fps=getattr(config, "VIDEO_DETECT_ENCODE_FPS", 0.5),
            crf=28,
        )
        target = proxy_path if use_proxy else src
        return detect_presentations(target, gemini_ref)
    finally:
        if use_proxy:
            safe_delete_temp(proxy_path)
        delete_remote_file(gemini_ref["name"])
        if delete_video_after:
            safe_delete_temp(src)


# --- Report execution (single & independent batch) ---------------------------
def _execute_single_report(
    target_video: Path,
    source_name: str,
    keep_pdf: bool = False,
    focus_hint: str = "",
    isolated_segment: bool = False,
    segment_overrides: dict[str, Any] | None = None,
) -> dict:
    """Core single-company report builder with guaranteed remote/PDF cleanup."""
    gemini_ref: dict = {"name": None}
    pdf_path: Path | None = None
    try:
        analysis = analyze_video(
            Path(target_video),
            gemini_ref,
            focus_hint=focus_hint,
            isolated_segment=isolated_segment,
        )
        comp_info = dict(analysis.get("company_info") or {})

        # Apply explicit user manual overrides or fallback missing metadata from confirmed segment
        if segment_overrides:
            ov_company = str(segment_overrides.get("company_name") or "").strip()
            ov_cat = str(segment_overrides.get("award_category") or "").strip()
            ov_pres = str(segment_overrides.get("presenter_name_and_designation") or "").strip()
            user_edited = bool(segment_overrides.get("user_edited", False))

            if is_available_detail(ov_company) and (user_edited or not is_available_detail(comp_info.get("company_name"))):
                comp_info["company_name"] = ov_company
                analysis["company_name"] = ov_company
            if is_available_detail(ov_cat) and (user_edited or not is_available_detail(comp_info.get("award_category"))):
                comp_info["award_category"] = ov_cat
                analysis["company_category"] = ov_cat
            if is_available_detail(ov_pres) and (user_edited or not is_available_detail(comp_info.get("presenter_name_and_designation"))):
                comp_info["presenter_name_and_designation"] = ov_pres
            analysis["company_info"] = comp_info

        generated_at = datetime.now().astimezone()
        report_id = make_report_id(generated_at)
        pdf_path = build_pdf(analysis, source_name, report_id, generated_at)
        pdf_bytes = pdf_path.read_bytes()
        company = clean_company(comp_info.get("company_name") or analysis.get("company_name", ""))
        category = str(comp_info.get("award_category") or analysis.get("company_category") or "Not mentioned")
        return {
            "analysis": analysis,
            "report_id": report_id,
            "generated_at": generated_at.isoformat(timespec="seconds"),
            "company": company,
            "category": category,
            "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "pdf_path": str(pdf_path) if keep_pdf else None,
        }
    finally:
        if pdf_path and not keep_pdf:
            safe_delete_temp(pdf_path)
        delete_remote_file(gemini_ref["name"])


def run_pipeline(video_path: Path, source_name: str, keep_pdf: bool = False, focus_hint: str = "") -> dict:
    """Run analysis + PDF on a *temporary copy* of a video inside temp/.

    The temp video, the PDF (unless keep_pdf) and the Gemini remote file are
    always cleaned up, even if a step fails.
    """
    src = Path(video_path)
    proxy_path = config.TEMP_DIR / f"proxy_{uuid.uuid4().hex}.mp4"
    use_proxy = False
    try:
        use_proxy = preprocess_video(
            src,
            proxy_path,
            max_height=getattr(config, "VIDEO_ANALYZE_MAX_HEIGHT", 720),
            encode_fps=getattr(config, "VIDEO_ANALYZE_ENCODE_FPS", 1.0),
            crf=24,
        )
        target = proxy_path if use_proxy else src
        return _execute_single_report(
            target,
            source_name=source_name,
            keep_pdf=keep_pdf,
            focus_hint=focus_hint,
            isolated_segment=False,
        )
    finally:
        if use_proxy:
            safe_delete_temp(proxy_path)
        safe_delete_temp(src)


def run_single_segment_report(
    video_path: Path,
    source_name: str,
    seg: dict[str, Any],
    index: int = 1,
    total: int = 1,
    already_optimized: bool = False,
    keep_pdf: bool = False,
) -> dict[str, Any]:
    """Slice and generate one strictly independent company report from `video_path`."""
    src = Path(video_path)
    ext = src.suffix.lower() or ".mp4"
    company_name = str(seg.get("company_name") or f"Presentation {index}").strip()
    presenter = str(seg.get("presenter_name_and_designation") or "").strip()
    award_cat = str(seg.get("award_category") or "").strip()
    start_time = str(seg.get("start_time") or "00:00").strip()
    end_time = str(seg.get("end_time") or "").strip()

    clip_path = config.TEMP_DIR / f"seg_{uuid.uuid4().hex}{ext}"
    sliced = False
    try:
        if start_time or end_time:
            if already_optimized:
                # Session is already 720p@1fps keyframed MP4 -> instant <1s stream-copy slice!
                sliced = slice_video_segment(src, start_time, end_time, clip_path)
            if not sliced:
                clip_mp4 = config.TEMP_DIR / f"seg_{uuid.uuid4().hex}.mp4"
                sliced = preprocess_video(
                    src,
                    clip_mp4,
                    max_height=getattr(config, "VIDEO_ANALYZE_MAX_HEIGHT", 720),
                    encode_fps=getattr(config, "VIDEO_ANALYZE_ENCODE_FPS", 1.0),
                    crf=24,
                    start_time=start_time,
                    end_time=end_time,
                )
                if sliced:
                    clip_path = clip_mp4
                else:
                    safe_delete_temp(clip_mp4)
                    sliced = slice_video_segment(src, start_time, end_time, clip_path)

        target_video = clip_path if sliced else src
        hint_parts = [company_name]
        if is_available_detail(presenter):
            hint_parts.append(f"Presenter: {presenter}")
        if is_available_detail(award_cat):
            hint_parts.append(f"Category: {award_cat}")
        if not sliced and (start_time or end_time):
            hint_parts.append(f"Session window: {start_time or '00:00'} to {end_time or 'end'}")
        focus_hint = " | ".join(hint_parts)

        log.info(
            "Batch report %d/%d: %s [%s - %s] (physically_sliced=%s, already_optimized=%s)",
            index, total, company_name, start_time, end_time or "end", sliced, already_optimized,
        )
        res = _execute_single_report(
            target_video,
            source_name=source_name,
            keep_pdf=keep_pdf,
            focus_hint=focus_hint,
            isolated_segment=True,
            segment_overrides=seg,
        )
        res["segment"] = {
            "index": index,
            "company_name": company_name,
            "start_time": start_time,
            "end_time": end_time,
            "physically_sliced": sliced,
        }
        return res
    finally:
        safe_delete_temp(clip_path)


def run_batch_pipeline(
    video_path: Path,
    source_name: str,
    segments: list[dict[str, Any]],
    keep_pdfs: bool = False,
    delete_source_temp: bool = True,
    already_optimized: bool = False,
) -> list[dict[str, Any]]:
    """Generate strictly independent reports concurrently for each selected presentation segment."""
    selected = [s for s in (segments or []) if s.get("include", True)]
    if not selected:
        raise ValueError("Please select at least one presentation to generate a report.")

    src = Path(video_path)
    total = len(selected)
    max_workers = min(getattr(config, "BATCH_MAX_WORKERS", 3), total)

    try:
        if max_workers <= 1:
            return [
                run_single_segment_report(
                    src, source_name, seg, index=idx, total=total,
                    already_optimized=already_optimized, keep_pdf=keep_pdfs,
                )
                for idx, seg in enumerate(selected, 1)
            ]

        ordered: dict[int, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    run_single_segment_report,
                    src, source_name, seg,
                    index=idx, total=total,
                    already_optimized=already_optimized, keep_pdf=keep_pdfs,
                ): idx
                for idx, seg in enumerate(selected, 1)
            }
            for fut in as_completed(futures):
                idx = futures[fut]
                ordered[idx] = fut.result()
        return [ordered[i] for i in sorted(ordered)]
    finally:
        if delete_source_temp:
            safe_delete_temp(src)


def run_pipeline_s3(s3_key: str, original_name: str, keep_pdf: bool = False, focus_hint: str = "") -> dict:
    """Download video from S3 to temp, execute pipeline, and ensure S3 cleanup."""
    from s3_client import delete_s3_object, download_s3_to_temp

    ext = Path(original_name).suffix or ".mp4"
    temp_path = config.TEMP_DIR / f"{uuid.uuid4().hex}{ext}"
    try:
        download_s3_to_temp(s3_key, temp_path)
        return run_pipeline(temp_path, original_name, keep_pdf=keep_pdf, focus_hint=focus_hint)
    finally:
        delete_s3_object(s3_key)
