# backend/tools/vlm_diagnose.py
"""
Find out WHY the vision model (VLM) times out on this machine and which settings fix it.

Usage (from backend/, venv active, Ollama running):
    python tools/vlm_diagnose.py
    python tools/vlm_diagnose.py --pdf ocr_eval/pdfs/hand_01.pdf --page 1
    python tools/vlm_diagnose.py --pdf my.pdf --dims 640,896,1280,1792 --timeout 900
"""

import argparse
import io
import os
import sys
import time

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, BACKEND_ROOT)

STRIPS_PER_PAGE = 5   # an A4 page at 300 DPI is about 5 strips of 900 px


def gpu_share(model_info: dict) -> float:
    """Fraction (0-1) of the loaded model that sits in GPU memory."""
    size = float(model_info.get("size") or 0)
    vram = float(model_info.get("size_vram") or 0)
    return 0.0 if size <= 0 else min(1.0, vram / size)


def recommend(results: list, timeout: float, strips_per_page: int = STRIPS_PER_PAGE):
    """
    results: [(max_dim, seconds, ok)] for one strip each.
    Pick the LARGEST size that finishes comfortably (<= 1/3 of the timeout): the biggest image
    that works gives the best handwriting accuracy. Returns (max_dim or None, seconds per page).
    """
    good = [(d, t) for d, t, ok in results if ok and t <= timeout / 3.0]
    if not good:
        return None, None
    d, t = max(good, key=lambda x: x[0])
    return d, round(t * strips_per_page)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", help="PDF with a handwritten page (optional)")
    ap.add_argument("--page", type=int, default=1)
    ap.add_argument("--dims", default="768,1024,1280,1792", help="comma separated max image sizes")
    ap.add_argument("--timeout", type=float, default=900.0, help="seconds allowed per call in this test")
    args = ap.parse_args()

    import httpx
    import ollama
    from PIL import Image, ImageDraw
    from app.services.ocr import vlm_engine as ve

    host, model = ve.OLLAMA_HOST, ve.OCR_VLM_MODEL
    print("=" * 70)
    print(f"Ollama host: {host}   model: {model}")
    print("=" * 70)

    # 1. server and model
    try:
        version = httpx.get(f"{host}/api/version", timeout=10).json().get("version")
        print(f"[1] Ollama reachable, version {version}")
    except Exception as exc:
        sys.exit(f"[1] FAIL: cannot reach Ollama at {host} ({exc}). Start it with:  ollama serve")
    names = [m.model if hasattr(m, "model") else m.get("model") for m in ollama.Client(host=host).list().models]
    if not any(model in (n or "").lower() for n in names):
        sys.exit(f"[1] FAIL: model '{model}' not installed. Run:  ollama pull {model}")
    print(f"[1] Model installed. Installed models: {', '.join(n for n in names if n)}")

    client = ollama.Client(host=host, timeout=args.timeout)

    # 3. warm-up (load) time
    print("\n[3] Loading the model (first call can take minutes on a slow disk / low RAM) ...")
    t0 = time.perf_counter()
    try:
        client.generate(model=model, prompt="Reply with the single word OK.", keep_alive="30m",
                        options={"num_predict": 2, "num_ctx": ve.OCR_VLM_NUM_CTX})
        print(f"    loaded in {time.perf_counter() - t0:.1f} s")
    except Exception as exc:
        sys.exit(f"    FAIL after {time.perf_counter() - t0:.0f} s: {exc}\n"
                 f"    The model cannot be loaded in {args.timeout:.0f} s. Close other programs, "
                 f"free RAM, or use a smaller model.")

    # 2. GPU or CPU?
    try:
        loaded = httpx.get(f"{host}/api/ps", timeout=10).json().get("models", [])
        mine = next((m for m in loaded if model in (m.get("name") or m.get("model") or "").lower()), None)
        if mine:
            share = gpu_share(mine)
            size_gb = float(mine.get("size", 0)) / 1e9
            where = "GPU" if share > 0.95 else ("CPU only" if share == 0 else f"split GPU {share:.0%} / CPU {1-share:.0%}")
            print(f"\n[2] Model uses {size_gb:.1f} GB, running on: {where}")
            if share < 0.95:
                print("    -> On the CPU the vision model is VERY slow. Expect minutes per page.")
                print("       Options: NVIDIA driver / CUDA Ollama, close other programs to free VRAM,")
                print("       lower OCR_VLM_STRIP_MAX_DIM, or demo on a GPU machine.")
    except Exception as exc:
        print(f"\n[2] could not read /api/ps: {exc}")

    # 4. a real strip
    if args.pdf:
        import fitz
        from app.services.ocr.preprocess import flatten_lighting_and_deskew, isolate_handwriting_ink
        from app.services.ocr.router import _compute_strip_cuts, OCR_VLM_STRIP_HEIGHT
        doc = fitz.open(args.pdf)
        pix = doc[args.page - 1].get_pixmap(dpi=300)
        raw = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        flat = flatten_lighting_and_deskew(raw)
        _, mask = isolate_handwriting_ink(raw)
        cuts, xr = _compute_strip_cuts(mask, OCR_VLM_STRIP_HEIGHT)
        x1, x2 = xr if xr else (0, flat.size[0])
        strip = flat.crop((x1, cuts[0], x2, cuts[1]))
        print(f"\n[4] Using strip 1 of page {args.page} ({strip.size[0]}x{strip.size[1]} px, "
              f"{len(cuts)-1} strips on this page)")
        per_page = len(cuts) - 1
    else:
        strip = Image.new("RGB", (2400, 900), "white")
        d = ImageDraw.Draw(strip)
        for i in range(6):
            d.text((60, 40 + i * 140), "The operating system schedules each process on the cpu " * 2, fill="black")
        print("\n[4] No --pdf given: timing a synthetic image (speed only, not handwriting accuracy)")
        per_page = STRIPS_PER_PAGE

    prompt = ("This image is a horizontal strip of a handwritten student assignment page. "
              "Transcribe every line exactly as written. Output only the transcribed text.")
    results = []
    for dim in [int(x) for x in args.dims.split(",")]:
        img = strip.copy()
        w, h = img.size
        if max(w, h) > dim:
            sc = dim / float(max(w, h))
            img = img.resize((int(w * sc), int(h * sc)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        t0 = time.perf_counter()
        try:
            r = client.generate(model=model, prompt=prompt, images=[buf.getvalue()], keep_alive="30m",
                                options={"temperature": 0.0, "num_ctx": ve.OCR_VLM_NUM_CTX,
                                         "num_predict": ve.OCR_VLM_NUM_PREDICT})
            secs, ok = time.perf_counter() - t0, True
            text = (r.get("response") or "").strip().replace("\n", " / ")
            print(f"    max_dim {dim:>5}: {secs:6.1f} s   {len(text):>4} chars   {text[:90]!r}")
        except Exception as exc:
            secs, ok = time.perf_counter() - t0, False
            print(f"    max_dim {dim:>5}: FAILED after {secs:.0f} s ({exc})")
        results.append((dim, secs, ok))

    # 5. recommendation
    dim, est = recommend(results, args.timeout, per_page)
    print("\n" + "=" * 70)
    if dim is None:
        print("No tested size finished comfortably. The VLM is too slow on this machine.")
        print("Options: run on a GPU, use a smaller model, or set OCR_VLM_ENABLED=false and rely on TrOCR")
        print("(lower accuracy). Do not report VLM results from a run that timed out.")
    else:
        print("Suggested settings for backend/.env :")
        print(f"  OCR_VLM_STRIP_MAX_DIM={dim}")
        chosen_secs = next(t for d, t, ok in results if d == dim and ok)
        print(f"  VLM_TIMEOUT={int(max(120, chosen_secs * 3))}")
        print("  OCR_VLM_KEEP_ALIVE=30m")
        print(f"Estimated time: about {est} s per handwritten page ({per_page} strips).")
        print("Check with a real page (--pdf) that the transcription is still readable at this size.")
    print("=" * 70)


if __name__ == "__main__":
    main()