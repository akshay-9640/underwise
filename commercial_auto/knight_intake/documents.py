"""Content-based document inventory; file names have no classification authority.

OCR caches are keyed by original SHA256 and never used for a different document.
No external AI service is called here. Unsupported inputs explicitly need review.
"""
from hashlib import sha256
from pathlib import Path
import json
from io import BytesIO
import zipfile
from xml.etree import ElementTree as ET
from .models import Document, PageText
from .security import cache_read


def classify(pages: list[PageText]) -> tuple[str, str]:
    text = "\n".join(p.text for p in pages).lower()
    text = " ".join(text.split())
    if "commercial auto insurance application" in text and "date of application" in text:
        return "application", "high"
    if "quick quote form" in text: return "quote_form", "high"
    if "driver record" in text and "license" in text: return "mvr", "high"
    if "ifta" in text and ("filing" in text or "period begin" in text): return "ifta", "medium"
    if ("total incurred" in text and "policy" in text) or ("no paid losses" in text and "policy number" in text): return "loss_run", "high"
    if "driver license #" in text and "date of birth" in text: return "driver_schedule", "high"
    if "vin" in text and "cost new" in text and "make" in text: return "vehicle_schedule", "high"
    if "program appetite" in text and "safe driver criteria" in text: return "guideline", "high"
    return "unclassifiable", "low"


def read_document(path: Path, ocr_cache_dir: Path | None = None, *, vault=None) -> Document:
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    doc = Document(document_id=digest,filename=path.name,media_type="application/octet-stream")
    try:
        if raw.startswith(b"%PDF-"):
            import pdfplumber
            doc.media_type = "application/pdf"
            cached = {}
            if ocr_cache_dir:
                cache = ocr_cache_dir/(digest+".json")
                if cache.exists():
                    try:
                        payload = json.loads(cache_read(cache, vault))
                    except (OSError, ValueError):
                        payload = None  # unreadable / wrong-key / truncated cache is a miss; OCR regenerates it
                    if payload is not None:
                        if payload.get("document_sha256") != digest: raise ValueError("OCR cache hash mismatch")  # integrity failure stays visible
                        cached = {p["page"]:p for p in payload["pages"]}
            with pdfplumber.open(path) as pdf:
                for i,page in enumerate(pdf.pages,1):
                    native = page.extract_text() or ""
                    if len(native.strip()) >= 30:
                        doc.pages.append(PageText(location=f"page {i}",text=native,method="pdf_text",confidence="high"))
                    elif i in cached:
                        doc.pages.append(PageText(location=f"page {i}",text=cached[i]["text"],method="ocr",confidence="low"))
                    else:
                        doc.pages.append(PageText(location=f"page {i}",text="",method="pdf_text",confidence="low"))
            doc.status = "needs_ocr" if any(not p.text.strip() for p in doc.pages) else "ready"
        elif raw.startswith(b"PK"):
            with zipfile.ZipFile(path) as z:
                members = set(z.namelist())
                if "xl/workbook.xml" in members:
                    from openpyxl import load_workbook
                    doc.media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    wb = load_workbook(BytesIO(raw),data_only=True,read_only=True)
                    for sheet in wb:
                        # Lookup vocabularies and unchecked form options are not exposures.
                        if sheet.title.lower() == "lookups": continue
                        rows = []
                        for row in sheet:
                            cells = [f"{c.coordinate}={c.value}" for c in row if c.value is not None]
                            if cells: rows.append(" | ".join(cells))
                        doc.pages.append(PageText(location=f"sheet {sheet.title}",text="\n".join(rows),method="spreadsheet",confidence="high"))
                    wb.close()
                elif "word/document.xml" in members:
                    doc.media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                    root = ET.fromstring(z.read("word/document.xml"))
                    ns = {"w":"http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                    text = "\n".join("".join(t.text or "" for t in p.findall(".//w:t",ns)) for p in root.findall(".//w:p",ns))
                    # PageText's spreadsheet method would misrepresent DOCX evidence.
                    doc.status = "needs_review"
                    doc.errors.append("DOCX content identified; use reference guideline, not applicant evidence")
                    if "program appetite" in text.lower():
                        doc.document_type,doc.classification_confidence = "guideline","high"
                    return doc
                else:
                    raise ValueError("ZIP container is not a supported document; unpack submission archives separately")
            doc.status = "ready"
        else:
            doc.status = "needs_review"
            doc.errors.append("Unsupported content; image OCR / attachment handling required")
        doc.document_type,doc.classification_confidence = classify(doc.pages)
        if doc.document_type == "unclassifiable" and doc.status == "ready": doc.status = "needs_review"
    except Exception as exc:
        doc.status = "failed"
        doc.errors.append(f"{type(exc).__name__}: {exc}")
    return doc
