# app/services/ocr/vlm_engine.py
"""
Ollama VLM (Vision Language Model) Engine for SmartEdu OCR.
"""

import os
import io
import re
import time
import logging
from PIL import Image
import httpx
import ollama

logger = logging.getLogger("smartedu.ocr.vlm")

OCR_VLM_ENABLED = os.getenv("OCR_VLM_ENABLED", "true").lower() in ("true", "1", "yes")
OCR_VLM_MODEL = os.getenv("OCR_VLM_MODEL", "qwen3-vl:4b").lower()
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
VLM_TIMEOUT = float(os.getenv("VLM_TIMEOUT", "900.0"))

OCR_VLM_KEEP_ALIVE = os.getenv("OCR_VLM_KEEP_ALIVE", "30m")
OCR_VLM_NUM_CTX = int(os.getenv("OCR_VLM_NUM_CTX", "8192"))
OCR_VLM_NUM_PREDICT = int(os.getenv("OCR_VLM_NUM_PREDICT", "2048"))

OCR_VLM_STRIP_MAX_DIM = int(os.getenv("OCR_VLM_STRIP_MAX_DIM", "1024"))
OCR_VLM_PAGE_MAX_DIM = int(os.getenv("OCR_VLM_PAGE_MAX_DIM", "1024"))

VLM_WARMUP_TIMEOUT = float(os.getenv("VLM_WARMUP_TIMEOUT", "900.0"))


def parse_version_tuple(ver_str: str) -> tuple[int, ...]:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", ver_str or "")
    if match:
        g1, g2, g3 = match.groups()
        return (int(g1), int(g2), int(g3 or 0))
    return (0, 0, 0)


class VLMEngine:
    _instance = None
    _available = None
    _ollama_version = None
    _last_ok = 0.0

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(VLMEngine, cls).__new__(cls)
            cls._instance._check_availability()
        return cls._instance

    def _check_availability(self):
        if not OCR_VLM_ENABLED:
            logger.info("OCR VLM is disabled. Using TrOCR-only pipeline.")
            self._available = False
            return

        try:
            logger.info("Checking Ollama server and VLM model '%s'...", OCR_VLM_MODEL)
            client = ollama.Client(host=OLLAMA_HOST, timeout=10.0)

            try:
                ver_resp = httpx.get(
                    f"{OLLAMA_HOST}/api/version", timeout=5.0
                ).json()
                ver_str = ver_resp.get("version", "0.0.0")
                self._ollama_version = ver_str

                if parse_version_tuple(ver_str) < (0, 12, 7):
                    logger.warning(
                        "Ollama version is %s, below recommended 0.12.7.",
                        ver_str
                    )
                else:
                    logger.info("Ollama version %s verified.", ver_str)

            except Exception as ver_err:
                logger.debug("Could not verify Ollama version: %s", ver_err)

            models_list = client.list()
            available_names = []

            if hasattr(models_list, "models"):
                available_names = [
                    m.model for m in models_list.models
                    if hasattr(m, "model")
                ]
            elif isinstance(models_list, dict):
                available_names = [
                    m.get("name") or m.get("model")
                    for m in models_list.get("models", [])
                ]

            matching = [
                n for n in available_names
                if n and OCR_VLM_MODEL in n.lower()
            ]

            if matching:
                self._available = True
                logger.info("VLM model '%s' verified.", OCR_VLM_MODEL)
            else:
                logger.warning(
                    "VLM model '%s' not found. Available models: %s",
                    OCR_VLM_MODEL, available_names
                )
                self._available = False

        except Exception as exc:
            logger.warning("Ollama VLM check failed: %s", exc)
            self._available = False

    @property
    def is_available(self) -> bool:
        if self._available is None:
            self._check_availability()
        return self._available is True

    def warm_up(self) -> bool:
        if not self.is_available:
            return False

        if time.time() - VLMEngine._last_ok < 20 * 60:
            return True

        try:
            client = ollama.Client(
                host=OLLAMA_HOST,
                timeout=VLM_WARMUP_TIMEOUT
            )

            t0 = time.perf_counter()

            client.generate(
                model=OCR_VLM_MODEL,
                prompt="Reply with the single word OK.",
                keep_alive=OCR_VLM_KEEP_ALIVE,
                options={
                    "temperature": 0.0,
                    "num_ctx": OCR_VLM_NUM_CTX,
                    "num_predict": 2
                },
            )

            VLMEngine._last_ok = time.time()

            logger.info(
                "VLM warm-up finished in %.1f seconds.",
                time.perf_counter() - t0
            )
            return True

        except Exception as exc:
            logger.warning("VLM warm-up failed: %s", exc)
            return False

    def _transcribe(
        self,
        img: Image.Image,
        prompt: str,
        max_dim: int
    ) -> str:

        width, height = img.size

        if max(width, height) > max_dim:
            scale = max_dim / float(max(width, height))
            img = img.resize(
                (int(width * scale), int(height * scale)),
                Image.Resampling.LANCZOS
            )

        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")

        client = ollama.Client(
            host=OLLAMA_HOST,
            timeout=VLM_TIMEOUT
        )

        kwargs = dict(
            model=OCR_VLM_MODEL,
            prompt=prompt,
            images=[buf.getvalue()],
            keep_alive=OCR_VLM_KEEP_ALIVE,
            options={
                "temperature": 0.0,
                "num_ctx": OCR_VLM_NUM_CTX,
                "num_predict": OCR_VLM_NUM_PREDICT,
                "repeat_penalty": 1.05,
            },
        )

        try:
            response = client.generate(think=False, **kwargs)
        except TypeError:
            response = client.generate(**kwargs)

        VLMEngine._last_ok = time.time()

        raw = (response.get("response", "") or "").strip()
        raw = re.sub(r"(?s)<think>.*?</think>", "", raw).strip()
        raw = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", raw).strip()

        lines = raw.split("\n")

        if lines and any(
            phrase in lines[0].lower()
            for phrase in [
                "transcription", "here is",
                "transcribed", "text:"
            ]
        ):
            raw = "\n".join(lines[1:]).strip()

        return raw

    @staticmethod
    def _is_timeout(exc: Exception) -> bool:
        return (
            isinstance(exc, httpx.TimeoutException)
            or "timed out" in str(exc).lower()
        )

    def process_page_strips(
        self,
        page_image: Image.Image,
        cuts: list[int],
        x_range: tuple[int, int] | None = None
    ) -> dict:

        if not self.is_available:
            return {
                "text": "",
                "success": False,
                "engine": "vlm"
            }

        width, height = page_image.size
        x1, x2 = x_range if x_range else (0, width)

        prompt = (
            "This image is a horizontal strip of a handwritten student assignment page. "
            "Transcribe every line of handwriting exactly as written, top to bottom, "
            "one output line per written line. Include headings, names, numbers, "
            "symbols and punctuation. Keep the student's spelling. Do not summarize, "
            "translate, correct, explain, or add anything. If a word is unclear, "
            "give your best reading. Output only the transcribed text."
        )

        parts = []
        failures = 0
        total = 0

        for top, bottom in zip(cuts[:-1], cuts[1:]):
            if bottom - top < 20:
                continue

            total += 1
            strip = page_image.crop((x1, top, x2, bottom))

            try:
                txt = self._transcribe(
                    strip,
                    prompt,
                    max_dim=OCR_VLM_STRIP_MAX_DIM
                )

            except Exception as exc:
                failures += 1
                logger.warning("VLM strip %d failed: %s", total, exc)

                if self._is_timeout(exc) or failures >= 2:
                    break

                continue

            if txt:
                parts.append(txt)

        text = "\n".join(parts).strip()
        partial = failures > 0 and bool(text)

        logger.info(
            "VLM strip transcription: %d/%d strips ok, %d chars%s.",
            len(parts),
            total,
            len(text),
            " (PARTIAL)" if partial else ""
        )

        return {
            "text": text,
            "success": bool(text),
            "engine": "vlm",
            "partial": partial
        }

    def process_page_image(self, page_image: Image.Image) -> dict:

        if not self.is_available:
            return {
                "text": "",
                "success": False,
                "engine": "vlm"
            }

        try:
            prompt = (
                "Transcribe this page completely and accurately, line by line. "
                "Output all text exactly as written, including headers, student "
                "details, questions, answers, numbers, and bullet points. "
                "Preserve spelling and punctuation. Do NOT summarize, omit, "
                "or add words. Output only the transcription."
            )

            cleaned = self._transcribe(
                page_image,
                prompt,
                max_dim=OCR_VLM_PAGE_MAX_DIM
            )

            logger.info(
                "VLM transcription complete (%d characters).",
                len(cleaned)
            )

            return {
                "text": cleaned,
                "success": bool(cleaned),
                "engine": "vlm"
            }

        except Exception as exc:
            logger.warning("VLM transcription failed: %s", exc)

            return {
                "text": "",
                "success": False,
                "engine": "vlm"
            }