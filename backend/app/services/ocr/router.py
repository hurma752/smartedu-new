
# app/services/ocr/router.py
"""
Per-Page OCR Routing & Pipeline Orchestrator for SmartEdu.

Routes pages:
1. Native PyMuPDF block extraction for typed digital PDFs.
2. Print Probe using Tesseract.
3. Handwritten route using Ollama VLM + TrOCR.

Uses a module-level semaphore to limit heavy OCR concurrency to 1 job.
"""

import os
import time
import re
import threading
import logging

from PIL import Image
import fitz
import numpy as np

from app.services.ocr.preprocess import (
    flatten_lighting_and_deskew,
    isolate_handwriting_ink,
)
from app.services.ocr.lines import segment_page_lines
from app.services.ocr.trocr_engine import TrOCREngine
from app.services.ocr.vlm_engine import VLMEngine
from app.services.ocr.postprocess import clean_academic_text

from app.services.ocr.scoring import (
    evaluate_handwritten_quality,
    evaluate_print_quality,
    calculate_lexical_validity,
    build_vocab,
)

from app.services.ocr_engines import TesseractOCREngine


logger = logging.getLogger("smartedu.ocr.router")


# Concurrency semaphore
OCR_SEMAPHORE = threading.Semaphore(1)


# OCR settings
OCR_PRINT_PROBE_CONF = float(
    os.getenv("OCR_PRINT_PROBE_CONF", "70.0")
)

OCR_PRINT_PROBE_WORD_RATIO = float(
    os.getenv("OCR_PRINT_PROBE_WORD_RATIO", "0.65")
)

OCR_VLM_STRIP_HEIGHT = int(
    os.getenv("OCR_VLM_STRIP_HEIGHT", "900")
)

OCR_VLM_MAX_FAILS = int(
    os.getenv("OCR_VLM_MAX_FAILS", "2")
)

OCR_HANDWRITTEN_GATE_OK_CAP = float(
    os.getenv("OCR_HANDWRITTEN_GATE_OK", "75.0")
)


def _compute_strip_cuts(
    ink_mask: np.ndarray,
    target_h: int
) -> tuple[list[int], tuple[int, int] | None]:
    """
    Choose horizontal cut rows at the emptiest inter-line gaps.
    """

    H, W = ink_mask.shape[:2]

    rows = (ink_mask > 0).sum(1).astype(np.float32)

    ink_rows = np.where(rows > 0)[0]
    cols = np.where((ink_mask > 0).sum(0) > 0)[0]

    if len(ink_rows) == 0 or target_h <= 0:
        return [0, H], None

    top = max(0, int(ink_rows[0]) - 40)
    bot = min(H, int(ink_rows[-1]) + 40)

    x_range = (
        max(0, int(cols[0]) - 40),
        min(W, int(cols[-1]) + 40)
    ) if len(cols) else None

    smooth = np.convolve(
        rows,
        np.ones(15, dtype=np.float32) / 15,
        mode="same"
    )

    cuts = [top]

    while bot - cuts[-1] > target_h * 1.3:

        tgt = cuts[-1] + target_h

        lo = int(tgt - target_h * 0.3)
        hi = int(min(bot, tgt + target_h * 0.3))

        win = smooth[lo:hi]

        is_min = win <= win.min() + 1e-3

        runs = np.split(
            np.arange(len(win)),
            np.where(
                np.diff(is_min.astype(np.int8)) != 0
            )[0] + 1
        )

        runs = [
            r for r in runs
            if len(r) > 0 and is_min[r[0]]
        ]

        if not runs:
            break

        best = min(
            runs,
            key=lambda r: (
                -len(r),
                abs(lo + r.mean() - tgt)
            )
        )

        cuts.append(lo + int(best.mean()))

    cuts.append(bot)

    return cuts, x_range


def _is_typed_text_page(page) -> bool:
    """
    Determines whether a PDF page contains a genuine typed text layer.
    """

    raw_text = page.get_text()

    if not raw_text or not raw_text.strip():
        return False

    images = page.get_images()

    if not images:
        return True

    cleaned = re.sub(
        r"(?i)\b(camscanner|scanned by|scanned with|adobe scan|tapscanner|docscanner|genius scan|fastscanner|page\s+\d+)\b",
        "",
        raw_text,
    ).strip()

    words = cleaned.split()

    if len(cleaned) < 100 or len(words) < 20:
        return False

    return True


def resolve_pdf_filepath(file_path: str) -> str:
    """
    Resolves relative or DB-stored upload paths.
    """

    if file_path and os.path.exists(file_path):
        return file_path

    if file_path:

        backend_path = os.path.join("backend", file_path)

        if os.path.exists(backend_path):
            return backend_path

        filename = os.path.basename(file_path)

        candidates = [
            os.path.join("backend", "uploads", filename),
            os.path.join("uploads", filename),
            os.path.join("backend", filename),
        ]

        for candidate in candidates:

            if os.path.exists(candidate):
                return candidate

    return file_path


def process_pdf_document(
    file_path: str,
    compare: bool = False,
    vocab_text: str = None
) -> dict:
    """
    Main entry point for document text extraction.
    Uses PyMuPDF, Tesseract, VLM and TrOCR.
    """

    start_time = time.perf_counter()

    resolved_path = resolve_pdf_filepath(file_path)

    if not os.path.exists(resolved_path):

        logger.error("PDF file not found: %s", file_path)

        return {
            "text": "",
            "raw_text": "",
            "method": "ocr",
            "confidence": 0,
            "low_confidence": True,
            "text_usable": False,
            "quality_tier": "LOW_QUALITY",
            "warning_message": "Document file missing on server.",
            "ocr_engine_used": None,
            "extraction_status": "ocr_low_confidence",
            "processing_time": round(
                time.perf_counter() - start_time, 2
            ),
            "page_details": [],
            "needs_review": True,
        }

    # Acquire OCR semaphore
    acquired = OCR_SEMAPHORE.acquire(timeout=600)

    if not acquired:

        logger.error("OCR semaphore timeout for file: %s", file_path)

        return {
            "text": "",
            "raw_text": "",
            "method": "ocr",
            "confidence": 0,
            "low_confidence": True,
            "text_usable": False,
            "quality_tier": "LOW_QUALITY",
            "warning_message": "OCR is busy. Please try again.",
            "ocr_engine_used": None,
            "extraction_status": "ocr_low_confidence",
            "processing_time": round(
                time.perf_counter() - start_time, 2
            ),
            "page_details": [],
            "needs_review": True,
        }

    try:

        doc = fitz.open(resolved_path)

        try:

            page_texts = []
            page_details = []
            engines_used = set()
            page_scores = []

            used_ocr = False
            any_vlm_partial = False

            trocr_engine = TrOCREngine()
            vlm_engine = VLMEngine()
            tess_engine = TesseractOCREngine()

            # Assignment/domain vocabulary
            vocab = build_vocab(vocab_text) or None

            # Track consecutive VLM failures
            vlm_fail_streak = 0

            for p_idx, page in enumerate(doc):

                page_num = p_idx + 1

                # ----------------------------------
                # 1. TYPED PDF ROUTE
                # ----------------------------------

                if _is_typed_text_page(page):

                    blocks = page.get_text("blocks")

                    block_strings = [
                        b[4].strip()
                        for b in blocks
                        if b[4].strip()
                    ]

                    joined = clean_academic_text(
                        "\n\n".join(block_strings)
                    )

                    page_texts.append(joined)

                    page_details.append({
                        "page": page_num,
                        "route": "typed",
                        "engine": "pymupdf",
                        "score": 100,
                        "status": "typed",
                        "line_count": len(joined.split("\n")),
                    })

                    page_scores.append(100.0)
                    engines_used.add("pymupdf")

                    continue

                # ----------------------------------
                # 2. OCR ROUTE
                # ----------------------------------

                used_ocr = True

                pix = page.get_pixmap(dpi=300)

                raw_img = Image.frombytes(
                    "RGB",
                    [pix.width, pix.height],
                    pix.samples
                )

                # ----------------------------------
                # 3. TESSERACT PRINT PROBE
                # ----------------------------------

                flattened_img = flatten_lighting_and_deskew(
                    raw_img
                )

                tess_res = tess_engine.process_page(
                    flattened_img
                )

                tess_conf = tess_res.get(
                    "confidence", 0.0
                )

                tess_text = tess_res.get(
                    "text", ""
                )

                logger.warning(
                    "NEW ROUTER page=%s probe_conf=%.1f",
                    page_num,
                    tess_conf
                )

                word_ratio = (
                    calculate_lexical_validity(
                        tess_text,
                        vocab
                    ) / 100.0
                )

                # Check print route
                if (
                    tess_conf >= OCR_PRINT_PROBE_CONF
                    and word_ratio >= OCR_PRINT_PROBE_WORD_RATIO
                ):

                    print_eval = evaluate_print_quality(
                        tess_text,
                        tess_conf,
                        vocab_text
                    )

                    if (
                        print_eval["status_code"]
                        != "ocr_escalate_handwritten"
                    ):

                        clean_text = clean_academic_text(
                            tess_text
                        )

                        page_texts.append(clean_text)

                        page_scores.append(
                            print_eval["composite_score"]
                        )

                        engines_used.add("tesseract")

                        page_details.append({
                            "page": page_num,
                            "route": "print",
                            "engine": "tesseract",
                            "score": print_eval["composite_score"],
                            "status": print_eval["status_code"],
                            "line_count": len(
                                clean_text.split("\n")
                            ),
                        })

                        continue

                # ----------------------------------
                # 4. HANDWRITTEN ROUTE
                # ----------------------------------

                clean_page_img, ink_mask = (
                    isolate_handwriting_ink(raw_img)
                )

                vlm_res = {
                    "text": "",
                    "success": False,
                    "partial": False,
                }

                # Check VLM availability and failure limit
                vlm_allowed = (
                    vlm_engine.is_available
                    and vlm_fail_streak < OCR_VLM_MAX_FAILS
                )

                # Warm up VLM before processing
                if vlm_allowed:

                    if not vlm_engine.warm_up():

                        logger.warning(
                            "VLM warm-up failed on page %s.",
                            page_num
                        )

                        vlm_fail_streak = OCR_VLM_MAX_FAILS
                        vlm_allowed = False

                if (
                    vlm_engine.is_available
                    and not vlm_allowed
                ):

                    logger.warning(
                        "Skipping VLM for page %s: "
                        "%s consecutive VLM failures.",
                        page_num,
                        vlm_fail_streak
                    )

                # VLM page or strip processing
                if vlm_allowed:

                    if (
                        OCR_VLM_STRIP_HEIGHT > 0
                        and ink_mask is not None
                        and ink_mask.size
                        and ink_mask.shape[:2] == (
                            flattened_img.size[1],
                            flattened_img.size[0]
                        )
                    ):

                        cuts, x_range = _compute_strip_cuts(
                            ink_mask,
                            OCR_VLM_STRIP_HEIGHT
                        )

                        vlm_res = (
                            vlm_engine.process_page_strips(
                                flattened_img,
                                cuts,
                                x_range
                            )
                        )

                    else:

                        vlm_res = (
                            vlm_engine.process_page_image(
                                flattened_img
                            )
                        )

                    # Update consecutive failure count
                    if (
                        vlm_res.get("success")
                        and not vlm_res.get("partial")
                    ):

                        vlm_fail_streak = 0

                    else:

                        vlm_fail_streak += 1

                # ----------------------------------
                # 5. TrOCR LINE RECOGNITION
                # ----------------------------------

                line_crops = segment_page_lines(
                    clean_page_img,
                    ink_mask
                )

                vlm_has_content = bool(
                    vlm_res.get("success")
                    and len(
                        vlm_res.get("text", "").strip()
                    ) >= 30
                )

                if vlm_has_content and not compare:

                    trocr_res = {
                        "text": "",
                        "confidence": 0.0,
                    }

                else:

                    if trocr_engine.is_available:

                        trocr_res = (
                            trocr_engine.process_page_lines(
                                line_crops
                            )
                        )

                    else:

                        trocr_res = {
                            "text": "",
                            "confidence": 0.0,
                        }

                # ----------------------------------
                # 6. HANDWRITTEN QUALITY SCORING
                # ----------------------------------

                hw_eval = evaluate_handwritten_quality(
                    vlm_text=vlm_res.get("text", ""),
                    trocr_text=trocr_res.get("text", ""),
                    trocr_conf=trocr_res.get(
                        "confidence", 0.0
                    ),
                    line_crops_count=len(line_crops),
                    vocab_text=vocab_text,
                )

                # ----------------------------------
                # 7. PARTIAL VLM PROTECTION
                # ----------------------------------

                vlm_partial = bool(
                    vlm_res.get("partial")
                )

                if vlm_partial:

                    any_vlm_partial = True

                    # Partial VLM transcription must not
                    # receive an OK score.
                    if (
                        hw_eval["composite_score"]
                        >= OCR_HANDWRITTEN_GATE_OK_CAP
                    ):

                        hw_eval["composite_score"] = round(
                            OCR_HANDWRITTEN_GATE_OK_CAP - 0.1,
                            1
                        )

                        hw_eval["status_code"] = (
                            "ocr_needs_review"
                        )

                # ----------------------------------
                # 8. FALLBACK TEXT
                # ----------------------------------

                primary_text = hw_eval["primary_text"]

                if (
                    len(primary_text.strip()) < 20
                    and len(tess_text.strip()) >= 20
                ):

                    primary_text = tess_text

                clean_hw_text = clean_academic_text(
                    primary_text
                )

                page_texts.append(clean_hw_text)

                page_scores.append(
                    hw_eval["composite_score"]
                )

                # ----------------------------------
                # 9. ENGINE INFORMATION
                # ----------------------------------

                if (
                    vlm_res.get("success")
                    and trocr_res.get("text")
                ):

                    engine_tag = "vlm+trocr"

                elif vlm_res.get("success"):

                    engine_tag = "vlm"

                elif trocr_res.get("text"):

                    engine_tag = "trocr"

                else:

                    engine_tag = "tesseract"

                engines_used.add(engine_tag)

                # ----------------------------------
                # 10. PAGE DETAILS
                # ----------------------------------

                page_details.append({

                    "page": page_num,

                    "route": "handwritten",

                    "engine": engine_tag,

                    "score": hw_eval["composite_score"],

                    "status": hw_eval["status_code"],

                    "line_count": len(
                        clean_hw_text.split("\n")
                    ),

                    "agreement": hw_eval["agreement"],

                    "lexical_validity": (
                        hw_eval["lexical_validity"]
                    ),

                    "line_coverage": (
                        hw_eval["line_coverage"]
                    ),

                    "vlm_partial": vlm_partial,
                })

        finally:

            doc.close()

        # ----------------------------------
        # 11. FINAL DOCUMENT TEXT
        # ----------------------------------

        full_text = clean_academic_text(
            "\n\n".join(page_texts)
        )

        avg_score = (
            float(np.mean(page_scores))
            if page_scores
            else 0.0
        )

        # ----------------------------------
        # 12. OVERALL DOCUMENT STATUS
        # ----------------------------------

        if not used_ocr:

            overall_status = "typed"
            quality_tier = "HIGH_QUALITY"
            needs_review = False
            warning_msg = None

        elif avg_score >= 75.0 and not any_vlm_partial:

            overall_status = "ocr_ok"
            quality_tier = "HIGH_QUALITY"
            needs_review = False
            warning_msg = None

        elif avg_score >= 50.0:

            overall_status = "ocr_needs_review"
            quality_tier = "ACCEPTABLE_WITH_WARNING"
            needs_review = True

            if any_vlm_partial:

                warning_msg = (
                    "Partial VLM transcription detected. "
                    "Please review the extracted text."
                )

            else:

                warning_msg = (
                    f"Moderate OCR confidence ({avg_score:.0f}%). "
                    "Text is usable for AI evaluation, "
                    "but please review transcript."
                )

        else:

            overall_status = "ocr_low_confidence"
            quality_tier = "LOW_QUALITY"
            needs_review = True

            warning_msg = (
                f"Low OCR extraction score ({avg_score:.0f}%). "
                "Submission requires teacher transcript correction."
            )

        # Partial VLM output always requires review,
        # even if the average score is high.
        if any_vlm_partial:

            needs_review = True

            if overall_status == "ocr_ok":

                overall_status = "ocr_needs_review"
                quality_tier = "ACCEPTABLE_WITH_WARNING"

            if not warning_msg:

                warning_msg = (
                    "Partial VLM transcription detected. "
                    "Please review the extracted text."
                )

        engine_str = (
            "+".join(sorted(engines_used))
            or "pymupdf"
        )

        # ----------------------------------
        # 13. FINAL RESULT
        # ----------------------------------

        return {

            "text": full_text,

            "raw_text": full_text,

            "method": "ocr" if used_ocr else "typed",

            "confidence": round(avg_score),

            "low_confidence": (
                overall_status == "ocr_low_confidence"
            ),

            "text_usable": (
                overall_status != "ocr_low_confidence"
            ),

            "quality_tier": quality_tier,

            "warning_message": warning_msg,

            "ocr_engine_used": engine_str,

            "extraction_status": overall_status,

            "processing_time": round(
                time.perf_counter() - start_time,
                2
            ),

            "page_details": page_details,

            "needs_review": needs_review,
        }

    finally:

        OCR_SEMAPHORE.release()
