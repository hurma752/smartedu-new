# app/services/evaluation_service.py
"""
AI evaluation engine — uses assignment description, instructions,
rubric criteria, and extracted submission text to generate
rich, criterion-specific feedback.
"""

import json
import re
import os
import logging
from datetime import datetime, timezone
import ollama
from sqlalchemy.orm import Session, joinedload

from app.services.ocr_service import extract_text_from_pdf
from app.services.plagiarism_service import compute_plagiarism_report
from app.models.models import Submission, AIEvaluation, Assignment, Rubric, RubricCriterion
from app.config import settings
from app.utils.llm_json import parse_llm_json, LLMJsonError

logger = logging.getLogger("smartedu.evaluation")
FAILED_OUTPUT_DIR = os.path.join("logs", "evaluation_failures")


def clean_extracted_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _prepare_submission_text(text: str, max_chars: int = 14000) -> str:
    """
    Instead of blindly truncating from the start (which loses most content
    for long documents), take content from the beginning, middle, and end.
    This ensures the LLM sees a representative sample of the full submission.
    """
    if len(text) <= max_chars:
        return text

    chunk = max_chars // 3
    start = text[:chunk]
    mid_start = len(text) // 2 - chunk // 2
    middle = text[mid_start:mid_start + chunk]
    end = text[-chunk:]

    return (
        f"{start}\n\n[... middle section ...]\n\n"
        f"{middle}\n\n[... final section ...]\n\n"
        f"{end}"
    )


def _dump_raw_output(submission_id, raw, reason):
    """Persist the exact model response that could not be used or needed repair."""
    try:
        os.makedirs(FAILED_OUTPUT_DIR, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        path = os.path.join(FAILED_OUTPUT_DIR, f"submission_{submission_id}_{stamp}.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"# submission_id : {submission_id}\n")
            fh.write(f"# model         : {settings.OLLAMA_MODEL}\n")
            fh.write(f"# reason        : {reason}\n")
            fh.write(f"# raw length    : {len(raw or '')} chars\n")
            fh.write("# ---- raw model output ----\n")
            fh.write(raw or "<empty>")
        return path
    except Exception as exc:
        logger.warning("could not save raw output for submission %s: %s", submission_id, exc)
        return None


def _as_int(value, default=0):
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            return int(float(match.group()))
    return default


def _as_list(value):
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str)]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


# ── Level based scoring ──────────────────────────────────────────────────
# The model no longer invents raw marks. It picks a performance level (0-4)
# per criterion and the CODE converts it to marks. Feedback text and marks are
# then reconciled so they can never contradict each other.
LEVEL_FRACTION = {0: 0.0, 1: 0.25, 2: 0.5, 3: 0.75, 4: 1.0}


def _clean_text_field(value):
    """Return a stripped string, or None for null / 'none' / 'n/a' / empty."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v or v.lower().strip(". ") in {"null", "none", "n/a", "na", "nil", "no weakness", "no gaps"}:
        return None
    return v


def _level_to_marks(level: int, max_marks: int) -> int:
    return int(max_marks * LEVEL_FRACTION[level] + 0.5)


def _reconcile_level(level: int, strength, weakness):
    """
    Make the level agree with the written feedback.
      - a stated weakness means the work is NOT perfect   -> max level 3
      - no weakness and level 3                           -> level 4 (nothing to deduct for)
      - no strength at all                                -> max level 2
    Returns (level, was_changed).
    """
    original = level
    if weakness and level == 4:
        level = 3
    if not weakness and level == 3:
        level = 4
    if not strength and level > 2:
        level = 2
    return level, level != original


def _run_model(prompt: str, num_predict: int):
    response = ollama.chat(
        model=settings.OLLAMA_MODEL,
        messages=[{"role": "user", "content": prompt}],
        format="json",
        options={
            "num_predict": num_predict,
            "num_ctx": 12288,
            "temperature": 0,
            "seed": 42,
            "num_thread": os.cpu_count(),
        },
    )
    return response["message"]["content"]


def _save_evaluation(db, submission, criteria_scores, total, feedback, raw_output):
    """Insert or update — submission_id is unique on ai_evaluations."""
    existing = db.query(AIEvaluation).filter(
        AIEvaluation.submission_id == submission.id
    ).first()
    feedback_str = json.dumps(feedback) if isinstance(feedback, (dict, list)) else str(feedback)
    if existing:
        existing.criteria_scores = criteria_scores
        existing.total_score = total
        existing.feedback = feedback_str
        existing.raw_model_output = raw_output
    else:
        db.add(AIEvaluation(
            submission_id=submission.id,
            criteria_scores=criteria_scores,
            total_score=total,
            feedback=feedback_str,
            raw_model_output=raw_output,
        ))

def _build_vocab_text(assignment) -> str:
    """Assignment title + brief + rubric wording, used only as OCR scoring vocabulary."""
    parts = [getattr(assignment, "title", "") or "", getattr(assignment, "description", "") or ""]
    try:
        rubric = getattr(assignment, "rubric", None)
        for c in (rubric.criteria if rubric else []):
            parts += [c.label or "", c.description or ""]
    except Exception:
        pass  # vocabulary is a bonus; never block grading
    return " ".join(parts)

def evaluate_submission_task(submission_id: int, file_path: str, db_session_factory):
    db: Session = db_session_factory()
    submission = None
    try:
        # Eager load assignment in a single joined query
        submission = db.query(Submission).options(
            joinedload(Submission.assignment)
        ).filter(Submission.id == submission_id).first()

        if not submission:
            return

        # ── Text extraction (Check existing cached text first) ───────────
        if submission.extracted_text and submission.extracted_text.strip():
            cleaned_text = submission.extracted_text
        else:
            extraction = extract_text_from_pdf(
            file_path, vocab_text=_build_vocab_text(submission.assignment)
            )

            if not extraction["text"].strip():
                submission.status = "failed"
                submission.error_message = "No text could be extracted from this PDF."
                db.commit()
                return

            cleaned_text = clean_extracted_text(extraction["text"])
            submission.extracted_text = cleaned_text
            submission.extraction_method = extraction["method"]
            submission.extraction_confidence = (
                round(extraction["confidence"]) if extraction["confidence"] is not None else None
            )
            submission.ocr_engine_used = extraction.get("ocr_engine_used")
            submission.extraction_status = extraction.get("extraction_status")
            submission.ocr_processing_time = extraction.get("processing_time")
            if extraction.get("page_details"):
                submission.ocr_details = json.dumps(extraction.get("page_details"))
            submission.needs_review = extraction.get("needs_review", False)

            if extraction["low_confidence"]:
                submission.status = "ocr_low_confidence"
                conf_str = f"{extraction['confidence']:.0f}%" if extraction['confidence'] is not None else "N/A"
                engine_str = f" using {extraction['ocr_engine_used']}" if extraction.get('ocr_engine_used') else ""
                submission.error_message = (
                    f"Text extraction confidence was low ({conf_str}){engine_str}. "
                    "Please review and correct the transcript below before evaluating."
                )
                db.commit()
                return

            submission.status = "extracted"
            db.commit()

        # ── Plagiarism Detection ──────────────────────────────────────────
        plagiarism_report = None
        try:
            plagiarism_report = compute_plagiarism_report(submission.id, db)
        except Exception as p_err:
            logger.warning("Plagiarism computation error for submission %s: %s", submission.id, p_err)

        # ── Load assignment + rubric ──────────────────────────────────────
        assignment = submission.assignment or db.query(Assignment).filter(
            Assignment.id == submission.assignment_id
        ).first()

        rubric = db.query(Rubric).filter(Rubric.id == assignment.rubric_id).first()
        criteria = db.query(RubricCriterion).filter(
            RubricCriterion.rubric_id == rubric.id
        ).order_by(RubricCriterion.id).all()

        # ── Prepare submission text — sample across full document ─────────
        submission_excerpt = _prepare_submission_text(cleaned_text)
        was_sampled = len(cleaned_text) > len(submission_excerpt) - 100

        # ── Build evaluation prompt ───────────────────────────────────────
        criteria_block = "\n".join([
            f'- Key: "{c.key}" | Criterion: {c.label}'
            + (f' | What is expected: {c.description}' if c.description else '')
            for c in criteria
        ])

        example_keys = [c.key for c in criteria][:2] or ["criterion_key"]
        plagiarism_notice_block = ""
        if plagiarism_report and plagiarism_report.risk_level in ["medium", "high"]:
            plagiarism_notice_block = (
                f"\nNOTE: a {plagiarism_report.risk_level} similarity risk was detected against another "
                f"submission. Do NOT change levels because of it; a human teacher reviews plagiarism.\n"
            )

        sample_notice = (
            "\nNOTE: the submission below is a sample (start, middle, end) of a longer document. "
            "Judge only what you can see. Do not claim something is missing if it could be in a part you cannot see; "
            "in that case just do not give it credit.\n"
        ) if was_sampled else ""

        prompt = f"""You are a strict but fair university lecturer marking a student assignment.
Mark ONLY against the rubric criteria below, using ONLY evidence in the submission text.

ASSIGNMENT TITLE: {assignment.title}

ASSIGNMENT DESCRIPTION AND INSTRUCTIONS:
{assignment.description or 'No specific instructions provided.'}

RUBRIC CRITERIA:
{criteria_block}

STUDENT SUBMISSION:
{submission_excerpt}
{sample_notice}{plagiarism_notice_block}
HOW TO MARK — for EACH criterion, in this order:
1. evidence: quote or closely paraphrase what the student actually wrote for this criterion (or "nothing relevant found").
2. strength: ONE specific thing done well for this criterion, or null if there is none.
3. weakness: ONE specific mistake, gap, or missing part for this criterion, or null if there is genuinely none.
   Do NOT invent a weakness just to have one, and do NOT invent a strength just to have one.
4. level: choose the level that matches the evidence, strengths and weaknesses you just wrote:
   4 = fully and correctly meets the criterion, no real weakness
   3 = mostly meets it, only a minor weakness
   2 = partly meets it, clear gaps or some mistakes
   1 = barely meets it, major mistakes or mostly missing
   0 = absent or completely wrong

CONSISTENCY RULES:
- If you wrote a real weakness, the level must NOT be 4.
- If you wrote no strength, the level must be 2 or lower.
- If the student made factual mistakes in a criterion, say so in the weakness and lower the level accordingly.
- Do not give a high level out of kindness and do not give a low level out of strictness; follow the evidence.
- Judge each criterion independently of the others.

Respond with ONLY valid JSON, no other text:
{{
  "criteria_feedback": [
    {{
      "key": "{example_keys[0]}",
      "evidence": "what the student wrote about this criterion",
      "strength": "one specific strength or null",
      "weakness": "one specific weakness or null",
      "level": 0
    }}
  ],
  "improvements": ["actionable suggestion 1", "actionable suggestion 2"],
  "summary": "2-3 sentence overall assessment consistent with the levels above."
}}
Include one object in criteria_feedback for EVERY rubric criterion, using its exact key."""

        required_keys = {c.key for c in criteria}

        def _covers_all_criteria(data):
            items = data.get("criteria_feedback") if isinstance(data, dict) else None
            if not isinstance(items, list):
                return False
            found = {i.get("key") for i in items if isinstance(i, dict)}
            return required_keys.issubset(found)

        # ── Generate, retry on parse failure OR incomplete criteria ───────
        raw_output, parsed, parse_error = "", None, None
        for attempt, budget in enumerate((2000, 3000), start=1):
            raw_output = _run_model(prompt, budget)
            try:
                candidate, repaired = parse_llm_json(raw_output)
                if repaired:
                    logger.warning(
                        "submission %s: model JSON needed repair (attempt %s, %s chars)",
                        submission.id, attempt, len(raw_output),
                    )
                    _dump_raw_output(submission.id, raw_output, "repaired before parsing")
                if not _covers_all_criteria(candidate):
                    parse_error = "model skipped one or more rubric criteria"
                    logger.warning("submission %s: attempt %s skipped criteria", submission.id, attempt)
                    parsed = candidate  # keep as fallback if retry also fails
                    continue
                parsed = candidate
                break
            except LLMJsonError as exc:
                parse_error = exc
                path = _dump_raw_output(submission.id, raw_output, str(exc))
                logger.error(
                    "submission %s: JSON parse failed (attempt %s, truncated=%s) — %s | %s | saved to %s",
                    submission.id, attempt, exc.truncated, exc, exc.detail, path,
                )

        # ── Unusable output: keep the submission gradable ────────────────
        if parsed is None:
            note = (
                "Automated evaluation was unavailable for this submission — the AI "
                "response could not be read. Please grade it manually against the rubric."
            )
            _save_evaluation(
                db, submission,
                criteria_scores={c.key: 0 for c in criteria},
                total=0,
                feedback={
                    "criteria_feedback": [
                        {
                            "key": c.key,
                            "label": c.label,
                            "score": 0,
                            "max_score": c.max_marks,
                            "what_was_good": None,
                            "what_was_missing": None,
                        }
                        for c in criteria
                    ],
                    "strengths": [],
                    "weaknesses": [],
                    "improvements": [],
                    "summary": note,
                    "ai_evaluation_failed": True,
                    "ai_error": str(parse_error) if parse_error else "unknown parse failure",
                    "ai_score": submission.ai_score,
                    "plagiarism_score": submission.plagiarism_score,
                },
                raw_output=raw_output,
            )
            submission.status = "ai_evaluated"
            submission.error_message = note
            db.commit()
            return

        # ── Marks are computed HERE from level, reconciled with feedback ──
        by_key = {
            item["key"]: item
            for item in (parsed.get("criteria_feedback") or [])
            if isinstance(item, dict) and item.get("key") in required_keys
        }

        clamped_scores, criteria_feedback = {}, []
        strengths, weaknesses = [], []
        needs_review = []

        for c in criteria:
            item = by_key.get(c.key)
            if item is None:
                # model never judged this criterion: do not silently give 0
                clamped_scores[c.key] = 0
                needs_review.append(c.label)
                criteria_feedback.append({
                    "key": c.key, "label": c.label, "score": 0, "max_score": c.max_marks,
                    "what_was_good": None,
                    "what_was_missing": "Not evaluated by AI — please mark manually.",
                })
                continue

            strength = _clean_text_field(item.get("strength") or item.get("what_was_good"))
            weakness = _clean_text_field(item.get("weakness") or item.get("what_was_missing"))
            raw_level = max(0, min(_as_int(item.get("level"), default=2), 4))
            level, changed = _reconcile_level(raw_level, strength, weakness)
            if changed:
                logger.info(
                    "submission %s criterion %s: level %s -> %s to match feedback",
                    submission.id, c.key, raw_level, level,
                )

            marks = _level_to_marks(level, c.max_marks)
            clamped_scores[c.key] = marks
            if strength:
                strengths.append(f"{c.label}: {strength}")
            if weakness:
                weaknesses.append(f"{c.label}: {weakness}")

            criteria_feedback.append({
                "key": c.key,
                "label": c.label,
                "score": marks,
                "max_score": c.max_marks,
                "level": level,
                "evidence": item.get("evidence") if isinstance(item.get("evidence"), str) else None,
                "what_was_good": strength,
                "what_was_missing": weakness,
            })

        total_score = sum(clamped_scores.values())

        _save_evaluation(
            db, submission,
            criteria_scores=clamped_scores,
            total=total_score,
            feedback={
                "criteria_feedback": criteria_feedback,
                # derived from the per-criterion items so they always agree with the marks
                "strengths": strengths,
                "weaknesses": weaknesses,
                "improvements": _as_list(parsed.get("improvements")),
                "summary": parsed.get("summary") if isinstance(parsed.get("summary"), str) else "",
                "needs_teacher_review": needs_review,
                "text_was_sampled": was_sampled,
                "ai_score": submission.ai_score,
                "plagiarism_score": submission.plagiarism_score,
            },
            raw_output=raw_output,
        )
        submission.status = "ai_evaluated"
        submission.error_message = None
        db.commit()

    except Exception as e:
        logger.exception("submission %s: evaluation task failed", submission_id)
        try:
            if submission is None:
                submission = db.query(Submission).filter(
                    Submission.id == submission_id
                ).first()
            if submission:
                submission.status = "failed"
                submission.error_message = f"Evaluation failed: {e}"
                db.commit()
        except Exception:
            db.rollback()
    finally:
        db.close()