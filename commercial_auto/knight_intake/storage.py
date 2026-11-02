"""Local prototype store: SQLite metadata + content-addressed original bytes.

Guarantees are local only: originals are written once under their SHA256 and verified on read;
runs, stage statuses, artifacts and corrections are append-only by convention. A local SQLite file
is NOT tamper-proof audit storage (anyone with file access can edit it).
"""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from contextlib import contextmanager
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import uuid
from .security import PREFIX, private_write

SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (id TEXT PRIMARY KEY, created_at TEXT, source TEXT, sender TEXT, recipient TEXT,
    subject TEXT, received_at TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS attachments (submission_id TEXT, sha256 TEXT, filename TEXT, size INTEGER, origin TEXT,
    duplicate_names TEXT DEFAULT '[]', PRIMARY KEY (submission_id, sha256));
CREATE TABLE IF NOT EXISTS intake_events (submission_id TEXT, at TEXT, level TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, submission_id TEXT, seq INTEGER, created_at TEXT, trigger TEXT, status TEXT,
    rule_version TEXT, prompt_version TEXT, ai_model TEXT, facts_sha256 TEXT, outcome TEXT, route TEXT, parent_run TEXT);
CREATE TABLE IF NOT EXISTS stages (run_id TEXT, stage TEXT, status TEXT, started_at TEXT, finished_at TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS artifacts (run_id TEXT, kind TEXT, body TEXT, sha256 TEXT, PRIMARY KEY (run_id, kind));
CREATE TABLE IF NOT EXISTS corrections (id TEXT PRIMARY KEY, submission_id TEXT, path TEXT, old_value TEXT, new_value TEXT,
    reviewer TEXT, reason TEXT, created_at TEXT, run_before TEXT, run_after TEXT);
CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS security_audit (seq INTEGER PRIMARY KEY, body TEXT NOT NULL, mac TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS legal_holds (submission_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    SENSITIVE = {"submissions": {"source", "sender", "recipient", "subject", "received_at", "body"},
                 "attachments": {"filename", "origin", "duplicate_names"}, "intake_events": {"message"},
                 "runs": {"trigger"}, "stages": {"detail"}, "artifacts": {"body"},
                 "corrections": {"path", "old_value", "new_value", "reviewer", "reason"}}

    def __init__(self, root: Path, *, vault=None, audit_anchor: Path | None = None):
        self.root = Path(root)
        self.vault, self.audit_anchor = vault, audit_anchor
        self.lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        (self.root / "blobs").mkdir(exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.root / "knight.db", check_same_thread=False)
        (self.root / "knight.db").chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA secure_delete=ON")
        row = self.db.execute("SELECT value FROM store_meta WHERE key='encryption'").fetchone()
        expected = vault.fingerprint if vault else "plaintext-test-profile"
        if row and row[0] != expected:
            raise ValueError("Store encryption profile/key mismatch; use a separate secure data directory")
        if not row:
            if vault and self.db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]:
                raise ValueError("Legacy plaintext store rejected; migrate into a fresh secure directory")
            with self.lock, self.db:
                self.db.execute("INSERT INTO store_meta VALUES ('encryption',?)", (expected,))
        if vault and audit_anchor is None:
            raise ValueError("Secure store requires an audit anchor outside the data directory")
        if vault and not self.verify_audit():
            raise ValueError("Security audit integrity verification failed")

    def _encode(self, table, column, value):
        if self.vault and column in self.SENSITIVE.get(table, set()) and value is not None:
            return self.vault.encrypt(str(value).encode(), f"db:{table}:{column}").decode()
        return value

    def _row(self, table, row):
        if row is None:
            return None
        data = dict(row)
        if self.vault:
            for column in self.SENSITIVE.get(table, set()) & data.keys():
                if data[column] is not None:
                    data[column] = self.vault.decrypt(data[column].encode(), f"db:{table}:{column}").decode()
        return data

    # ----- raw bytes -----
    def blob_path(self, digest: str) -> Path:
        return self.root / "blobs" / digest[:2] / digest

    def put_blob(self, raw: bytes) -> str:
        digest = sha256(raw).hexdigest()
        path = self.blob_path(digest)
        if not path.exists():
            if self.vault:
                self.vault.write(path, raw, "blob:" + digest)
            else:
                private_write(path, raw)
        return digest

    def read_blob(self, digest: str) -> bytes:
        path = self.blob_path(digest)
        raw = self.vault.read(path, "blob:" + digest) if self.vault else path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError(f"Stored original {digest[:12]} no longer matches its hash")
        return raw

    @contextmanager
    def materialized_blobs(self, attachments):
        """Parser inputs exist only in a private, automatically cleaned temporary directory."""
        with tempfile.TemporaryDirectory(prefix="knight-parse-") as folder:
            files = {}
            for att in attachments:
                path = Path(folder) / att["sha256"]
                private_write(path, self.read_blob(att["sha256"]))
                files[att["sha256"]] = path
            yield files

    # ----- submissions -----
    def create_submission(self, source: str, sender="", recipient="", subject="", received_at="", body="") -> str:
        sid = "SUB-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        with self.lock, self.db:
            values = {"id": sid, "created_at": now(), "source": source, "sender": sender, "recipient": recipient,
                      "subject": subject, "received_at": received_at or now(), "body": body}
            self.db.execute("INSERT INTO submissions VALUES (?,?,?,?,?,?,?,?)", tuple(self._encode("submissions", k, v) for k,v in values.items()))
        return sid

    def add_attachment(self, submission_id: str, raw: bytes, filename: str, origin: str) -> tuple[str, bool]:
        """Store once per content hash; a repeated copy only records its extra filename. Returns (sha, is_new)."""
        digest = self.put_blob(raw)
        row = self.db.execute("SELECT duplicate_names FROM attachments WHERE submission_id=? AND sha256=?", (submission_id, digest)).fetchone()
        with self.lock, self.db:
            if row:
                names = json.loads(self._row("attachments", row)["duplicate_names"]) + [f"{origin}:{filename}"]
                self.db.execute("UPDATE attachments SET duplicate_names=? WHERE submission_id=? AND sha256=?", (self._encode("attachments", "duplicate_names", json.dumps(names)), submission_id, digest))
                return digest, False
            self.db.execute("INSERT INTO attachments VALUES (?,?,?,?,?,?)", (submission_id, digest, self._encode("attachments", "filename", filename), len(raw), self._encode("attachments", "origin", origin), self._encode("attachments", "duplicate_names", "[]")))
        return digest, True

    def log(self, submission_id: str, level: str, message: str):
        with self.lock, self.db:
            self.db.execute("INSERT INTO intake_events VALUES (?,?,?,?)", (submission_id, now(), level, self._encode("intake_events", "message", message)))

    def submission(self, sid: str) -> dict:
        return self._row("submissions", self.db.execute("SELECT * FROM submissions WHERE id=?", (sid,)).fetchone())

    def submissions(self) -> list[dict]:
        return [self._row("submissions", r) for r in self.db.execute("SELECT * FROM submissions ORDER BY created_at DESC")]

    def attachments(self, sid: str) -> list[dict]:
        return [self._row("attachments", r) | {"duplicate_names": json.loads(self._row("attachments", r)["duplicate_names"])} for r in
                self.db.execute("SELECT * FROM attachments WHERE submission_id=? ORDER BY filename", (sid,))]

    def events(self, sid: str) -> list[dict]:
        return [self._row("intake_events", r) for r in self.db.execute("SELECT * FROM intake_events WHERE submission_id=? ORDER BY rowid", (sid,))]

    # ----- runs / stages / artifacts -----
    def create_run(self, sid: str, trigger: str, parent_run: str | None = None) -> str:
        seq = self.db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM runs WHERE submission_id=?", (sid,)).fetchone()[0]
        rid = f"{sid}-R{seq}"
        with self.lock, self.db:
            self.db.execute("INSERT INTO runs (id, submission_id, seq, created_at, trigger, status, parent_run) VALUES (?,?,?,?,?,?,?)",
                            (rid, sid, seq, now(), self._encode("runs", "trigger", trigger), "running", parent_run))
        return rid

    def finish_run(self, rid: str, **fields):
        allowed = {"status", "rule_version", "prompt_version", "ai_model", "facts_sha256", "outcome", "route"}
        if not fields.keys() <= allowed:
            raise ValueError("Unsupported run update")
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock, self.db:
            self.db.execute(f"UPDATE runs SET {cols} WHERE id=?", (*fields.values(), rid))

    def stage(self, rid: str, stage: str, status: str, detail: str = "", started_at: str | None = None):
        with self.lock, self.db:
            self.db.execute("INSERT INTO stages VALUES (?,?,?,?,?,?)", (rid, stage, status, started_at or now(), now(), self._encode("stages", "detail", detail)))

    def stages(self, rid: str) -> list[dict]:
        return [self._row("stages", r) for r in self.db.execute("SELECT * FROM stages WHERE run_id=? ORDER BY rowid", (rid,))]

    def save(self, rid: str, kind: str, payload) -> str:
        body = json.dumps(payload, sort_keys=True, default=str)
        digest = sha256(body.encode()).hexdigest()
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO artifacts VALUES (?,?,?,?)", (rid, kind, self._encode("artifacts", "body", body), digest))
        return digest

    def load(self, rid: str, kind: str):
        row = self._row("artifacts", self.db.execute("SELECT body,sha256 FROM artifacts WHERE run_id=? AND kind=?", (rid, kind)).fetchone())
        if row and sha256(row["body"].encode()).hexdigest() != row["sha256"]:
            raise ValueError("Artifact integrity verification failed")
        return json.loads(row["body"]) if row else None

    def runs(self, sid: str) -> list[dict]:
        return [self._row("runs", r) for r in self.db.execute("SELECT * FROM runs WHERE submission_id=? ORDER BY seq", (sid,))]

    def latest_run(self, sid: str, status: str = "complete") -> dict | None:
        row = self.db.execute("SELECT * FROM runs WHERE submission_id=? AND status=? ORDER BY seq DESC LIMIT 1", (sid, status)).fetchone()
        return self._row("runs", row)

    # ----- human corrections -----
    def add_correction(self, sid: str, path: str, old_value, new_value, reviewer: str, reason: str, run_before: str) -> dict:
        row = {"id": "COR-" + uuid.uuid4().hex[:8], "submission_id": sid, "path": path, "old_value": json.dumps(old_value, default=str),
               "new_value": json.dumps(new_value, default=str), "reviewer": reviewer, "reason": reason, "created_at": now(),
               "run_before": run_before, "run_after": None}
        with self.lock, self.db:
            self.db.execute("INSERT INTO corrections VALUES (:id,:submission_id,:path,:old_value,:new_value,:reviewer,:reason,:created_at,:run_before,:run_after)", {k:self._encode("corrections", k, v) for k,v in row.items()})
        return row

    def link_correction(self, cid: str, run_after: str):
        with self.lock, self.db:
            self.db.execute("UPDATE corrections SET run_after=? WHERE id=?", (run_after, cid))

    def corrections(self, sid: str) -> list[dict]:
        rows = [self._row("corrections", r) for r in
                self.db.execute("SELECT * FROM corrections WHERE submission_id=? ORDER BY created_at, rowid", (sid,))]
        return [r | {"old_value": json.loads(r["old_value"]), "new_value": json.loads(r["new_value"])} for r in rows]

    def audit(self, actor: str, action: str, resource="", detail=""):
        if not self.vault:
            return  # Legacy test profile has no security/audit claims.
        with self.lock:
            if not self.verify_audit():
                raise ValueError("Security audit integrity verification failed")
            previous = self.db.execute("SELECT seq,mac FROM security_audit ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prior = (previous[0] + 1, previous[1]) if previous else (1, "0" * 64)
            body = json.dumps({"seq":seq, "at":now(), "actor":actor, "action":action, "resource":resource,
                               "detail":detail, "previous_mac":prior}, sort_keys=True)
            mac = hmac.digest(self.vault.audit_key, body.encode(), "sha256").hex()
            sealed = self.vault.encrypt(body.encode(), "audit:" + str(seq)).decode()
            with self.lock, self.db:
                self.db.execute("INSERT INTO security_audit VALUES (?,?,?)", (seq, sealed, mac))
            self.vault.write(self.audit_anchor, json.dumps({"seq":seq, "mac":mac}).encode(), "audit-anchor")

    def verify_audit(self):
        if not self.vault:
            return False
        prior, seq = "0" * 64, 0
        try:
            for row in self.db.execute("SELECT * FROM security_audit ORDER BY seq"):
                seq += 1
                body = self.vault.decrypt(row["body"].encode(), "audit:" + str(seq)).decode()
                data = json.loads(body)
                expected = hmac.digest(self.vault.audit_key, body.encode(), "sha256").hex()
                if data["seq"] != seq or data["previous_mac"] != prior or not hmac.compare_digest(expected, row["mac"]):
                    return False
                prior = row["mac"]
            if self.audit_anchor.exists():
                anchor = json.loads(self.vault.read(self.audit_anchor, "audit-anchor"))
                return anchor == {"seq":seq, "mac":prior}
            return seq == 0
        except (ValueError, KeyError, TypeError):
            return False
