"""Role checks and audit events at the server-side application boundary."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import json
import shutil

from .models import SubmissionFacts, Decision
from .extraction import Extraction, ReviewNote
from .pipeline import analysis_payload, ingest, ingest_sample, process, rerun, correct, export_trace


class ReviewService:
    def __init__(self, store, principal):
        self.store, self.principal = store, principal

    def _check(self, action, resource=""):
        if not self.principal.can(action):
            self.store.audit(self.principal.username, "access_denied", resource, action)
            self.principal.require(action)

    def record(self, action, resource="", detail=""):
        self.store.audit(self.principal.username, action, resource, detail)

    def ingest_sample(self, ai):
        self._check("ingest")
        with self.store.lock:
            sid = ingest_sample(self.store)
            self.record("submission_ingested", sid, "canonical fictional sample")
            process(self.store, sid, ai)
            return sid

    def ingest_files(self, files, email, ai):
        self._check("ingest")
        if sum(len(raw) for _,raw in files) > 100 * 2**20:
            raise ValueError("Submission exceeds the 100 MB upload limit")
        with self.store.lock:
            sid = ingest(self.store, files, email)
            self.record("submission_ingested", sid, f"{len(files)} attachments")
            process(self.store, sid, ai)
            return sid

    def correct(self, sid, path, value, reason, ai, expected_run_id):
        self._check("correct", sid)
        if not reason.strip():
            raise ValueError("Correction reason required")
        with self.store.lock:
            rid = correct(self.store, sid, path, value, self.principal.username, reason, ai, expected_run_id=expected_run_id)
            self.record("fact_corrected", sid, "New decision run: " + rid)
            return rid

    def analyze(self, sid, ai):
        self._check("analyze", sid)
        with self.store.lock:
            rid = rerun(self.store,sid,ai,analyze=True,trigger="protected AI refresh")
            result = self.store.load(rid,"ai_analysis") or {}
            self.record("ai_analysis",sid,"provider=" + str(result.get("provider")) + ";status=" + str(result.get("status")))
            return rid

    def reveal(self, reason):
        self._check("view_sensitive")
        if len(reason.strip()) < 8:
            raise ValueError("Give a reason of at least eight characters")
        # Record the reason encrypted in the audit; never in routine logs.
        self.record("sensitive_view_authorized",detail=reason.strip())

    def safe_view(self, sid):
        self._check("view_redacted",sid)
        run=self.store.latest_run(sid)
        if not run:
            return None
        rid=run["id"]
        facts=SubmissionFacts.model_validate(self.store.load(rid,"facts"))
        decision=Decision.model_validate(self.store.load(rid,"decision"))
        notes=[ReviewNote.model_validate(n) for n in (self.store.load(rid,"notes") or [])]
        payload,catalogue=analysis_payload(facts,decision,notes,Extraction.model_validate(self.store.load(rid,"extraction")))
        ai=self.store.load(rid,"ai_analysis") or {}
        return {"submission_ref":sid,"run":run["seq"],"payload":payload,"source_catalogue":catalogue,
                "ai_status":ai.get("status","not_run"),"ai_provider":ai.get("provider"),"ai_model":ai.get("model"),
                "ai_stale":bool(ai.get("stale_from_run")),"ai_output":ai.get("output"),  # produced from aliases only
                "document_count":len(facts.documents),"rule_outcome":decision.outcome,"route":decision.route,
                "document_inventory":[{"reference":f"Document {i:02}","type":d.document_type,"status":d.status,
                                       "pages_or_sheets":len(d.pages)} for i,d in enumerate(facts.documents,1)]}

    def export(self,sid,*,sensitive=False,reason=""):
        self._check("export_sensitive" if sensitive else "export_redacted",sid)
        if sensitive and len(reason.strip()) < 8:
            raise ValueError("A sensitive export requires a reason")
        with self.store.lock:
            data=export_trace(self.store,sid) if sensitive else self.safe_view(sid)
            self.record("sensitive_export_prepared" if sensitive else "redacted_export_prepared",sid,reason)
            return json.dumps({"redacted":not sensitive,"data":data},indent=2,default=str).encode()

    def retention_preview(self,days=30,*,at=None):
        self._check("retention")
        if not 1 <= days <= 3650:
            raise ValueError("Retention days must be between 1 and 3650")
        cutoff=(at or datetime.now(timezone.utc))-timedelta(days=days)
        held={r[0] for r in self.store.db.execute("SELECT submission_id FROM legal_holds WHERE enabled=1")}
        return [s["id"] for s in self.store.submissions() if datetime.fromisoformat(s["created_at"]) < cutoff and s["id"] not in held]

    def legal_hold(self,sid,enabled):
        self._check("retention",sid)
        with self.store.lock,self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO legal_holds VALUES (?,?)",(sid,int(enabled)))
        self.record("legal_hold_enabled" if enabled else "legal_hold_removed",sid)

    def purge_expired(self,ids,days=30,*,confirmation,reason,at=None):
        self._check("retention")
        if confirmation != "DELETE EXPIRED" or len(reason.strip()) < 8:
            raise ValueError("Deletion requires the confirmation text and a reason")
        with self.store.lock:
            eligible=set(self.retention_preview(days,at=at))
            if not set(ids) <= eligible:
                raise ValueError("Retention plan changed or contains protected submissions; preview again")
            self.record("retention_delete_requested",detail=json.dumps({"count":len(ids),"reason":reason}))
            with self.store.db:
                for sid in ids:
                    runs=[r["id"] for r in self.store.runs(sid)]
                    for rid in runs:
                        for table in ("artifacts","stages"):
                            self.store.db.execute(f"DELETE FROM {table} WHERE run_id=?",(rid,))
                    for table in ("runs","corrections","intake_events","attachments","legal_holds"):
                        self.store.db.execute(f"DELETE FROM {table} WHERE submission_id=?",(sid,))
                    self.store.db.execute("DELETE FROM submissions WHERE id=?",(sid,))
            used={r[0] for r in self.store.db.execute("SELECT sha256 FROM attachments")}
            for file in (self.store.root/"blobs").glob("*/*"):
                if file.is_file() and file.name not in used:
                    file.unlink()
            if ids:
                # Cached results can include data belonging to deleted records.
                # Clear shared caches; retained submissions can regenerate them.
                for name in ("ai_cache","ocr_cache"):
                    shutil.rmtree(self.store.root/name,ignore_errors=False) if (self.store.root/name).exists() else None
            self.record("retention_delete_completed",detail=f"{len(ids)} submissions; shared caches cleared")
            return len(ids)
