"""Fresh OCR for image-only pages, written as hash-bound caches that read_document() accepts.

Engines, in order: local macOS Vision (boxes -> row-ordered text, so table rows stay intact),
then an optional page transcriber (OpenAI vision via ai.AIClient). Never keyed by filename.
"""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import json
import platform
import shutil
import subprocess
import tempfile
from .security import cache_read, cache_write

SWIFT_SOURCE = Path(__file__).with_name("ocr_boxes.swift")
IMAGE_MAGIC = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"II*\x00": "image/tiff", b"MM\x00*": "image/tiff"}
RENDER_SCALE = 3.0


def image_media_type(raw: bytes) -> str | None:
    return next((t for magic, t in IMAGE_MAGIC.items() if raw.startswith(magic)), None)


def image_to_pdf(raw: bytes) -> bytes:
    from PIL import Image
    out = BytesIO()
    Image.open(BytesIO(raw)).convert("RGB").save(out, format="PDF", resolution=200)
    return out.getvalue()


def render_page(pdf_bytes: bytes, page: int, scale: float = RENDER_SCALE):
    import pypdfium2
    pdf = pypdfium2.PdfDocument(pdf_bytes)
    try:
        return pdf[page - 1].render(scale=scale).to_pil().convert("L")
    finally:
        pdf.close()


def render_page_png(pdf_bytes: bytes, page: int, scale: float = 2.0) -> bytes:
    out = BytesIO()
    render_page(pdf_bytes, page, scale).save(out, format="PNG")
    return out.getvalue()


def image_only_pages(pdf_bytes: bytes) -> list[int]:
    import pdfplumber
    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        return [i for i, p in enumerate(pdf.pages, 1) if len((p.extract_text() or "").strip()) < 30]


def vision_available() -> bool:
    return platform.system() == "Darwin" and shutil.which("swiftc") is not None


def _vision_binary(work_dir: Path) -> Path:
    digest = sha256(SWIFT_SOURCE.read_bytes()).hexdigest()[:12]
    binary = work_dir / "bin" / f"ocr_boxes-{digest}"
    if not binary.exists():
        binary.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["swiftc", "-O", str(SWIFT_SOURCE), "-o", str(binary)], check=True, capture_output=True, timeout=300)
    return binary


def vision_images(images, work_dir: Path) -> list[list[dict]]:
    """OCR PIL images in one Vision process; returns the boxes for each image."""
    if not images:
        return []
    binary = _vision_binary(work_dir)
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for i, image in enumerate(images):
            paths.append(f"{tmp}/{i}.png")
            image.save(paths[-1])
        done = subprocess.run([str(binary), *paths], capture_output=True, timeout=600)
    if done.returncode:
        raise RuntimeError("Vision OCR failed: " + done.stderr.decode(errors="replace")[:300])
    return [page["lines"] for page in json.loads(done.stdout)]


def rows_from_boxes(lines: list[dict]) -> list[list[dict]]:
    """Group OCR boxes into visual rows by vertical centre, then order each row left to right."""
    if not lines:
        return []
    heights = sorted(l["h"] for l in lines)
    tolerance = heights[len(heights) // 2] * 0.6
    rows: list[list[dict]] = []
    for line in sorted(lines, key=lambda l: l["y"] + l["h"] / 2):
        centre = line["y"] + line["h"] / 2
        if rows and abs(centre - sum(x["y"] + x["h"] / 2 for x in rows[-1]) / len(rows[-1])) <= tolerance:
            rows[-1].append(line)
        else:
            rows.append([line])
    return [sorted(r, key=lambda l: l["x"]) for r in rows]


def row_text(lines: list[dict]) -> str:
    # " | " separates visual cells so downstream parsers can address table columns.
    return "\n".join(" | ".join(l["text"] for l in row) for row in rows_from_boxes(lines))


def merged_columns(lines: list[dict]) -> bool:
    """Vision sometimes reads a whole numeric column as one tall box; such pages need row strips."""
    if len(lines) < 5:
        return False
    heights = sorted(l["h"] for l in lines)
    return any(l["h"] > 3 * heights[len(heights) // 2] for l in lines)


def line_bands(gray) -> list[tuple[int, int]]:
    """Text-line strips from the horizontal ink profile of a grayscale page."""
    import numpy as np
    ink = (np.asarray(gray) < 140).sum(axis=1)
    on = ink > max(3, gray.width * 0.002)
    runs, start = [], None
    for y, value in enumerate(list(on) + [False]):
        if value and start is None:
            start = y
        elif not value and start is not None:
            if runs and start - runs[-1][1] < 4:
                runs[-1] = (runs[-1][0], y)
            else:
                runs.append((start, y))
            start = None
    pad = 6
    return [(max(0, a - pad), min(gray.height, b + pad)) for a, b in runs if b - a >= 8]


def vision_page_texts(pdf_bytes: bytes, pages: list[int], work_dir: Path) -> list[dict]:
    images = [render_page(pdf_bytes, p) for p in pages]
    out = []
    for number, image, lines in zip(pages, images, vision_images(images, work_dir)):
        method = "boxes"
        text = row_text(lines)
        if merged_columns(lines):
            bands = line_bands(image)
            strips = vision_images([image.crop((0, a, image.width, b)) for a, b in bands], work_dir)
            text = "\n".join(" | ".join(l["text"] for l in sorted(s, key=lambda l: l["x"])) for s in strips if s)
            method = "row-strips"
        confidence = sum(l["confidence"] for l in lines) / len(lines) if lines else 0
        out.append({"page": number, "text": text, "confidence": confidence, "layout": method})
    return out


def ensure_ocr_cache(pdf_bytes: bytes, cache_dir: Path, work_dir: Path, transcriber=None, *, vault=None) -> dict:
    """Create <cache_dir>/<sha256>.json for image-only pages. Returns {engine, pages, errors, cached}."""
    digest = sha256(pdf_bytes).hexdigest()
    cache = cache_dir / f"{digest}.json"
    regenerated = []
    if cache.exists():
        try:
            payload = json.loads(cache_read(cache, vault))
            if payload.get("document_sha256") != digest:
                raise ValueError("OCR cache belongs to different bytes")
            return {"engine": payload.get("engine", "cached"), "pages": [p["page"] for p in payload["pages"]], "errors": [], "cached": True}
        except (OSError, ValueError, KeyError, TypeError):
            regenerated = ["Previous OCR cache was unreadable or mismatched; regenerated from the original"]
    pages = image_only_pages(pdf_bytes)
    result = {"engine": None, "pages": pages, "errors": regenerated, "cached": False}
    if not pages:
        return result
    out = []
    if vision_available():
        try:
            out = vision_page_texts(pdf_bytes, pages, work_dir)
            result["engine"] = "apple-vision (local)"
        except Exception as exc:  # sandbox / missing Vision service: fall through to the next engine
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            out = []
    if not out and transcriber is not None:
        for page in pages:
            text, engine = transcriber(render_page_png(pdf_bytes, page), digest, page)
            if text:
                out.append({"page": page, "text": text, "confidence": None, "layout": "model transcription"})
                result["engine"] = engine
            else:
                result["errors"].append(f"page {page}: {engine}")
    if out:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_write(cache, json.dumps({"document_sha256": digest, "engine": result["engine"], "pages": out}), vault)
    return result
