"""Simulated email intake and stage orchestration.

intake -> read documents (+ fresh OCR / vision) -> extract observations -> reconcile -> rules -> AI analysis.
Each stage records a status. One bad attachment becomes a visible exception; the rest continue.
Corrections rerun reconciliation and rules from the stored observations (no re-extraction, no repeat model calls).
"""
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import logging
import os
import stat
import tempfile
import zipfile
from .ai import AIClient, PROMPT_VERSION
from .ai_context import analysis_inventory
from .documents import read_document
from .extraction import Extraction, extract_observations
from .models import Document, SubmissionFacts
from .ocr import ensure_ocr_cache, image_media_type, image_to_pdf
from .privacy import minimize_analysis, protected_analysis
from .reconciliation import Correction, apply_corrections, assemble, missing_information, reconcile_submission
from .rules import CONFIG, evaluate
from .storage import Store
from .security import private_write

log = logging.getLogger("knight_intake")  # stage names and short hashes only: no excerpts, licences or DOBs
# The case-study pack is not redistributed; drop it into commercial_auto/sample/ (git-ignored) to run the demo.
PROJECT = Path(os.environ.get("KNIGHT_SAMPLE_DIR") or Path(__file__).resolve().parents[1] / "sample")
SAMPLE_ARCHIVE = PROJECT / "Case Study - Commercial Auto.zip"
REFERENCE_OCR = PROJECT / "reference_text" / "ocr_cache"
LIMITS = {"member_bytes": 50 * 2**20, "total_bytes": 300 * 2**20, "members": 500, "ratio": 200, "depth": 3}


def data_dir() -> Path:
    return Path(os.environ.get("KNIGHT_DATA_DIR") or Path(__file__).resolve().parents[1] / "runs")


# ---------- intake ----------
def _is_archive(raw: bytes) -> bool:
    if not raw.startswith(b"PK"):
        return False
    try:
        with zipfile.ZipFile(BytesIO(raw)) as z:
            return "[Content_Types].xml" not in z.namelist()  # Office files are zips too; they are documents
    except zipfile.BadZipFile:
        return False


def unpack(raw: bytes, name: str, warnings: list[str], depth: int = 0, budget: dict | None = None):
    """Yield (filename, bytes, origin). Members are read into memory and stored by hash, never extracted by name."""
    budget = budget if budget is not None else {"bytes": 0, "members": 0}
    if not _is_archive(raw):
        yield name, raw, "attachment" if depth == 0 else f"archive depth {depth}"
        return
    if depth >= LIMITS["depth"]:
        warnings.append(f"{name}: nested archive deeper than {LIMITS['depth']} levels skipped")
        return
    with zipfile.ZipFile(BytesIO(raw)) as z:
        for info in z.infolist():
            member = info.filename
            base = member.rsplit("/", 1)[-1]
            if info.is_dir() or member.startswith("__MACOSX/") or base.startswith("._") or base in {".DS_Store", ""}:
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                warnings.append(f"{member}: symbolic link in archive skipped")
                continue
            if member.startswith(("/", "\\")) or ".." in member.replace("\\", "/").split("/"):
                warnings.append(f"{member}: unsafe path in archive (stored by content hash only, never written by name)")
            budget["members"] += 1
            if budget["members"] > LIMITS["members"]:
                warnings.append("Archive member limit reached; remaining members skipped")
                return
            if info.file_size > LIMITS["member_bytes"] or (info.compress_size and info.file_size / info.compress_size > LIMITS["ratio"]):
                warnings.append(f"{member}: exceeds size / compression-ratio limits; skipped as a possible decompression bomb")
                continue
            with z.open(info) as handle:
                data = handle.read(LIMITS["member_bytes"] + 1)  # do not trust header sizes
            budget["bytes"] += len(data)
            if len(data) > LIMITS["member_bytes"] or budget["bytes"] > LIMITS["total_bytes"]:
                warnings.append(f"{member}: archive size limit exceeded; skipped")
                continue
            yield from unpack(data, base, warnings, depth + 1, budget)


def ingest(store: Store, files: list[tuple[str, bytes]], email: dict) -> str:
    sid = store.create_submission(email.get("source", "upload"), email.get("sender", ""), email.get("recipient", ""),
                                  email.get("subject", ""), email.get("received_at", ""), email.get("body", ""))
    for name, raw in files:
        warnings: list[str] = []
        for member, data, origin in unpack(raw, name, warnings):
            digest, new = store.add_attachment(sid, data, member, origin)
            if not new:
                store.log(sid, "info", f"{member}: identical content already received ({digest[:12]}); ingested once")
        for w in warnings:
            store.log(sid, "warning", w)
    log.info("ingested %s", sid)
    return sid


def ingest_sample(store: Store) -> str:
    """Canonical sample as one simulated email: the outer pack, including its nested duplicate archive."""
    email = {"source": "simulated email (sample pack)", "sender": "broker@example.com", "recipient": "submissions@knight-casestudy.example",
             "subject": "New business submission - commercial auto", "body": "Please find the submission attached. (Simulated message.)"}
    return ingest(store, [(SAMPLE_ARCHIVE.name, SAMPLE_ARCHIVE.read_bytes())], email)


# ---------- processing ----------
def _read(store: Store, att: dict, ai: AIClient | None) -> tuple[Document, dict]:
    raw = store.read_blob(att["sha256"])
    ocr_dir, work = store.root / "ocr_cache", store.root / "work"
    meta = {"ocr_engine": None, "ocr_notes": []}
    transcriber = ai.transcribe if ai is not None and ai.available else None
    image_type = image_media_type(raw)
    pdf = image_to_pdf(raw) if image_type else raw
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "original"
        private_write(path, pdf)
        doc = read_document(path, ocr_dir, vault=store.vault)
        if doc.status == "needs_ocr":
            result = ensure_ocr_cache(pdf, ocr_dir, work, transcriber, vault=store.vault)
            meta["ocr_engine"] = result["engine"]
            meta["ocr_notes"] = result["errors"]
            doc = read_document(path, ocr_dir, vault=store.vault)
        if doc.status == "needs_ocr" and REFERENCE_OCR.exists() and not image_type:
            doc = read_document(path, REFERENCE_OCR)  # hash-bound transcripts made during source review
            if doc.status != "needs_ocr":
                meta["ocr_engine"] = "reference OCR cache (hash-bound, made during source review)"
        elif any(p.method == "ocr" for p in doc.pages) and meta["ocr_engine"] is None:
            meta["ocr_engine"] = "local OCR cache (hash-bound)"
    doc.filename = att["filename"]
    if image_type:
        doc.document_id, doc.media_type = att["sha256"], image_type
    if doc.status == "needs_ocr":
        doc.errors.append("Image-only page(s) could not be OCR'd: " + "; ".join(meta["ocr_notes"] or ["no OCR engine available"]))
    return doc, meta


def _timed(store, rid, stage, fn):
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        value, detail, status = fn()
        store.stage(rid, stage, status, detail, started)
        return value
    except Exception as exc:
        store.stage(rid, stage, "failed", f"{type(exc).__name__}: {exc}", started)
        raise


def _corrections(store: Store, sid: str) -> list[Correction]:
    return [Correction(correction_id=c["id"], path=c["path"], value=c["new_value"], reviewer=c["reviewer"], reason=c["reason"],
                       created_at=datetime.fromisoformat(c["created_at"])) for c in store.corrections(sid)]


def process(store: Store, sid: str, ai: AIClient | None = None, trigger: str = "initial") -> str:
    rid = store.create_run(sid, trigger)
    try:
        def read_all():
            docs, metas = [], {}
            for att in store.attachments(sid):
                try:
                    doc, meta = _read(store, att, ai)
                except Exception as exc:
                    # Invalid images, blob integrity failures or renderer errors are
                    # per-document exceptions, just like an unreadable PDF.
                    doc = Document(document_id=att["sha256"], filename=att["filename"],
                                   media_type="application/octet-stream", status="failed",
                                   errors=[f"{type(exc).__name__}: could not process original attachment"])
                    meta = {"ocr_engine": None, "ocr_notes": []}
                docs.append(doc)
                metas[doc.document_id] = meta | {"sha256": att["sha256"], "duplicate_names": att["duplicate_names"]}
            failed = [d for d in docs if d.status != "ready" and d.document_type != "guideline"]
            return (docs, metas), f"{len(docs)} documents; {len(failed)} need attention", "needs_review" if failed else "done"
        docs, metas = _timed(store, rid, "read_documents", read_all)
        def extract():
            with store.materialized_blobs(store.attachments(sid)) as files:
                ex = extract_observations(docs, ai_client=ai, files=files)
            from_licences = {o.evidence.document_id for o in ex.observations if o.path.startswith("license_images.")}
            for d in docs:  # a standalone licence photo is a known kind of evidence, not an unclassifiable file
                if d.document_type == "unclassifiable" and d.document_id in from_licences and d.status == "needs_review":
                    d.document_type, d.classification_confidence, d.status = "driver_license", "medium", "ready"
            exceptions = [n for n in ex.notes if n.kind == "exception"]
            return ex, f"{len(ex.observations)} observations; {len(exceptions)} exceptions", "needs_review" if exceptions else "done"
        extraction = _timed(store, rid, "extract", extract)
        store.save(rid, "documents", {"documents": [d.model_dump(mode="json") for d in docs], "meta": metas})
        store.save(rid, "extraction", extraction.model_dump(mode="json"))
        return _decide(store, sid, rid, docs, extraction, ai, analyze=True)
    except Exception as exc:
        store.finish_run(rid, status="failed")
        store.log(sid, "error", f"Run {rid} failed: {type(exc).__name__}")
        log.error("run %s failed (%s)", rid, type(exc).__name__)
        return rid


def _decide(store, sid, rid, docs, extraction: Extraction, ai: AIClient | None, analyze: bool, previous_ai=None) -> str:
    def reconcile():
        facts, notes = assemble(sid, docs, extraction)
        facts = reconcile_submission(apply_corrections(facts, _corrections(store, sid)))
        open_conflicts = [c for c in facts.conflicts if not c.resolved]
        return (facts, notes), f"{len(facts.conflicts)} conflicts ({len(open_conflicts)} open)", "done"
    facts, notes = _timed(store, rid, "reconcile", reconcile)

    def rules():
        decision = evaluate(facts)
        return decision, f"outcome {decision.outcome}; {len(decision.results)} rule results", "done"
    decision = _timed(store, rid, "rules", rules)
    store.save(rid, "facts", facts.model_dump(mode="json"))
    store.save(rid, "notes", [n.model_dump(mode="json") for n in notes])
    store.save(rid, "decision", decision.model_dump(mode="json"))
    store.save(rid, "missing", missing_information(facts))

    def analysis():
        if not analyze:
            carried = dict(previous_ai or {"status": "not_run", "message": "AI analysis not requested for this rerun"})
            if previous_ai:
                carried["stale_from_run"] = carried.get("stale_from_run") or carried.get("run_id")
                carried["message"] = "Carried over from an earlier run; facts have changed since. Refresh to re-analyse."
            return carried, carried["status"] + " (carried over)", "skipped"
        if ai is None:
            return {"status": "unavailable", "message": "No AI client configured"}, "unavailable", "skipped"
        payload, catalogue, sources = analysis_payload(facts, decision, notes, extraction, with_sources=True)
        store.save(rid, "ai_input", {"payload":payload,"catalogue":catalogue})
        store.save(rid, "ai_sources", sources)  # E-id -> original evidence; encrypted locally, never sent
        result = ai.analyze(payload, catalogue) | {"run_id": rid}
        status = "done" if result["status"] in {"live", "cached"} else "unavailable" if result["status"] == "unavailable" else "degraded"
        return result, result["status"] + (": " + result["message"] if result.get("message") else ""), status
    ai_result = _timed(store, rid, "ai_analysis", analysis)
    store.save(rid, "ai_analysis", ai_result)
    store.save(rid, "ai_calls", ai.calls if ai else [])
    store.finish_run(rid, status="complete", rule_version=decision.rule_version, prompt_version=PROMPT_VERSION,
                     ai_model=(ai_result.get("model") or (ai.model if ai else None) or None), facts_sha256=decision.facts_sha256,
                     outcome=decision.outcome, route=decision.route)
    log.info("run %s complete: %s", rid, decision.outcome)
    return rid


def rerun(store: Store, sid: str, ai: AIClient | None = None, analyze: bool = False, trigger: str = "correction") -> str:
    """Re-reconcile and re-evaluate from the latest run's stored observations, applying all corrections."""
    base = store.latest_run(sid)
    if base is None:
        raise ValueError("No completed run to rerun")
    stored = store.load(base["id"], "documents")
    docs = [Document.model_validate(d) for d in stored["documents"]]
    extraction = Extraction.model_validate(store.load(base["id"], "extraction"))
    rid = store.create_run(sid, trigger, parent_run=base["id"])
    store.save(rid, "documents", stored)
    store.save(rid, "extraction", extraction.model_dump(mode="json"))
    store.stage(rid, "read_documents", "reused", f"from {base['id']}")
    store.stage(rid, "extract", "reused", f"observations from {base['id']}")
    try:
        return _decide(store, sid, rid, docs, extraction, ai, analyze, previous_ai=store.load(base["id"], "ai_analysis"))
    except Exception as exc:
        store.finish_run(rid, status="failed")
        store.log(sid, "error", f"Run {rid} failed: {type(exc).__name__}")
        return rid


def get_path(facts: SubmissionFacts, path: str):
    data = facts.model_dump(mode="json")
    parts = path.split(".")
    if len(parts) == 1:
        return data.get(parts[0])
    lists = {"drivers": "driver_id", "vehicles": "vehicle_id"}
    if parts[0] in lists:
        item = next((x for x in data[parts[0]] if x[lists[parts[0]]] == parts[1]), None)
        if item and parts[2] in item:
            return item[parts[2]]
    if parts[0] == "ifta_quarters":
        item = next((q for q in data["ifta_quarters"] if f"{q['year']}Q{q['quarter']}" == parts[1]), None)
        return item and item["states"]
    conflict = next((c for c in data["conflicts"] if c["path"] == path), None)
    return conflict and [a["value"] for a in conflict["alternatives"]]


def correct(store: Store, sid: str, path: str, value, reviewer: str, reason: str, ai: AIClient | None = None,
            *, expected_run_id: str | None = None) -> str:
    """Record a reviewer correction (original observations untouched), then rerun reconciliation + rules."""
    if not reviewer.strip() or not reason.strip():
        raise ValueError("Reviewer and reason are required")
    base = store.latest_run(sid)
    if base is None:
        raise ValueError("No completed run to correct")
    if expected_run_id is not None and base["id"] != expected_run_id:
        raise ValueError("A newer run exists. Select the latest completed run before applying a correction.")
    facts = SubmissionFacts.model_validate(store.load(base["id"], "facts"))
    probe = Correction(correction_id="probe", path=path, value=value, reviewer=reviewer, reason=reason, created_at=datetime.now(timezone.utc))
    apply_corrections(facts, [probe])  # validates path and type before anything is stored
    row = store.add_correction(sid, path, get_path(facts, path), value, reviewer.strip(), reason.strip(), base["id"])
    rid = rerun(store, sid, ai, analyze=False, trigger=f"correction {row['id']}")
    store.link_correction(row["id"], rid)
    if store.runs(sid)[-1]["status"] != "complete":
        raise RuntimeError(f"Correction {row['id']} stored, but rerun {rid} failed; see History for the stage error")
    return rid


# ---------- AI input and trace export ----------
def analysis_payload(facts: SubmissionFacts, decision, notes, extraction: Extraction, *, with_sources: bool = False):
    """Protected, evidence-indexed view for the model, plus (optionally) the local E-id -> source map.

    Only the pseudonymized payload and alias catalogue may leave the machine. The source map keeps
    filenames, locations and excerpts so cited evidence can be shown again during authorized review."""
    names = {d.document_id: d.filename for d in facts.documents}
    catalogue, index = {}, {}

    def ref(evidence):
        out = []
        for e in evidence:
            key = (e.document_id, e.location, e.excerpt)
            if key not in index and len(index) < 250:
                index[key] = f"E{len(index) + 1}"
                catalogue[index[key]] = {"document": names.get(e.document_id, e.document_id[:12]), "location": e.location,
                                         "excerpt": e.excerpt[:200], "method": e.method, "confidence": e.confidence}
            if key in index:
                out.append(index[key])
        return out

    anchor = facts.application_date
    age = lambda dob: (anchor.year - dob.year - ((anchor.month, anchor.day) < (dob.month, dob.day))) if anchor and dob else None
    scalars = {k: v for k, v in facts.model_dump(mode="json").items() if not isinstance(v, (list, dict)) or k in {"operating_states", "prohibited_exposures"}}
    obs = lambda prefix: [o for o in extraction.observations if o.path.startswith(prefix)]
    payload = {
        "applicant": scalars,
        "drivers": [{"name": d.name, "licence_last4": d.driver_id[-4:], "age_at_application": age(d.dob), "role": d.role,
                     "cdl_years": d.cdl_years_us_canada, "mvr": d.mvr and {"report_date": str(d.mvr.report_date), "valid_license": d.mvr.valid_us_license,
                     "valid_cdl": d.mvr.valid_cdl, "points_12m": d.mvr.points_12_months, "points_3y": d.mvr.points_3_years,
                     "events": [{"kind": e.kind, "date": str(e.occurred_on), "mph_over": e.mph_over, "evidence": ref(e.evidence)} for e in d.mvr.events]},
                     "evidence": ref(d.evidence[:4])} for d in facts.drivers],
        "vehicles": [{"vin": v.vin, "kind": v.kind, "year": v.year, "make": v.make, "cost_new": v.cost_new, "stated_value": v.stated_value,
                      "evidence": ref(v.evidence[:3])} for v in facts.vehicles],
        "loss_runs": [r.model_dump(mode="json", exclude={"evidence"}) | {"evidence": ref(r.evidence)} for r in facts.loss_runs],
        "claims": [o.value | {"driver": o.value.get("driver"), "evidence": ref([o.evidence])} for o in obs("claims.")],
        "prior_terms": [t.model_dump(mode="json", exclude={"evidence"}) | {"evidence": ref(t.evidence[:2])} for t in facts.prior_terms],
        "ifta_quarters": [{"quarter": f"{q.year}Q{q.quarter}", "states_with_positive_miles": q.states, "evidence": ref(q.evidence[:1])} for q in facts.ifta_quarters],
        "commodities": [o.value for o in obs("commodities")],
        "territory_statements": [{"text": o.value, "evidence": ref([o.evidence])} for o in obs("territory_statements")],
        "checkbox_answers": {o.path.split(".", 1)[1]: o.value for o in obs("quote_answers.")},
        "conflicts": [{"path": c.path, "description": c.description, "resolved": c.resolved,
                       "alternatives": [{"value": a.value, "evidence": ref(a.evidence)} for a in c.alternatives]} for c in facts.conflicts],
        "review_notes": [{"kind": n.kind, "message": n.message, "evidence": ref(n.evidence)} for n in list(extraction.notes) + list(notes)],
        "rules": {"outcome": decision.outcome, "provisional_route": decision.route, "rule_version": decision.rule_version,
                  "results": [{"rule_id": r.rule_id, "status": r.status, "reason": r.reason} for r in decision.results]},
        "missing_information": [m["item"] for m in missing_information(facts)],
        "missing_paths": [m["path"] for m in missing_information(facts)],
        "validated_inventory": analysis_inventory(facts),
    }
    safe, safe_catalogue = protected_analysis(payload, catalogue, facts)
    return (safe, safe_catalogue, catalogue) if with_sources else (safe, safe_catalogue)


def export_trace(store: Store, sid: str) -> dict:
    runs = []
    for run in store.runs(sid):
        runs.append(run | {"stages": store.stages(run["id"]),
                           "artifacts": {k: store.load(run["id"], k) for k in ("documents", "extraction", "facts", "decision", "notes", "missing", "ai_input", "ai_sources", "ai_analysis", "ai_calls")}})
    return {"exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "submission": store.submission(sid),
            "attachments": store.attachments(sid), "intake_events": store.events(sid), "corrections": store.corrections(sid), "runs": runs,
            "rule_config_version": CONFIG["version"], "prompt_version": PROMPT_VERSION,
            "storage_note": "Local SQLite prototype store; not tamper-proof audit storage."}
