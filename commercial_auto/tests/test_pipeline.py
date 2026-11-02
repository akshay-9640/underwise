"""Intake safety, storage, fake-client AI states and the no-key end-to-end path.
Optional live-provider connectivity checks live in tools/, outside this suite."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import stat
import tempfile
import unittest
import zipfile
from knight_intake.ai import AIClient, AnalysisOutput, DocumentExtraction, ExtractedField
from knight_intake.models import Document, PageText, SubmissionFacts
from knight_intake.pipeline import SAMPLE_ARCHIVE, correct, export_trace, ingest, ingest_sample, process, rerun, unpack
from knight_intake.storage import Store


def analysis(ids=("E1", "E999")):
    return AnalysisOutput(summary="s", concerns=[{"title": "t", "detail": "d", "severity": "high", "confidence": "medium", "evidence_ids": list(ids)}],
                          inconsistencies=[{"description": "x", "confidence": "low", "evidence_ids": ["E999"]}],
                          next_actions=[{"action": "a", "rationale": "r", "owner": "broker", "confidence": "high"}],
                          industry_context=[{"topic": "t", "consideration": "c", "assumptions": "a", "uncertainty": "u"}], broker_followup_draft="hi")


class FakeOpenAI:
    """Mimics responses.parse(); `mode` picks the outcome. Counts calls so cache reuse is provable."""
    def __init__(self, mode="ok", parsed=None):
        self.mode, self.parsed, self.calls = mode, parsed, []
        self.responses = self

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        if self.mode == "error":
            raise TimeoutError("simulated timeout")
        content = [SimpleNamespace(type="refusal", refusal="no")] if self.mode == "refusal" else [SimpleNamespace(type="output_text")]
        return SimpleNamespace(id=f"resp_{len(self.calls)}", model="fake-model", status="incomplete" if self.mode == "incomplete" else "completed",
                               incomplete_details=SimpleNamespace(reason="max_output_tokens"), output=[SimpleNamespace(type="message", content=content)],
                               output_parsed=None if self.mode == "refusal" else (self.parsed or analysis()))


def zip_bytes(members: dict, symlink: str | None = None) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "/etc/passwd")
    return out.getvalue()


class IntakeTests(unittest.TestCase):
    def test_archive_safety_and_duplicates(self):
        inner = zip_bytes({"a.pdf": b"%PDF-1.4 one"})
        bomb = b"0" * (60 * 2**20)
        raw = zip_bytes({"../../evil.pdf": b"%PDF-1.4 two", "a.pdf": b"%PDF-1.4 one", "nested.zip": inner, "big.bin": bomb,
                         "__MACOSX/._a.pdf": b"junk"}, symlink="link.pdf")
        warnings = []
        members = list(unpack(raw, "pack.zip", warnings))
        self.assertEqual(sorted(n for n, _, _ in members), ["a.pdf", "a.pdf", "evil.pdf"])
        text = " ".join(warnings)
        for expected in ("symbolic link", "unsafe path", "decompression bomb"):
            self.assertIn(expected, text)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            sid = ingest(store, [("pack.zip", raw)], {"sender": "b@example.com"})
            atts = store.attachments(sid)
            self.assertEqual(len(atts), 2)  # duplicate a.pdf from the nested zip stored once
            self.assertEqual(sum(len(a["duplicate_names"]) for a in atts), 1)
            self.assertFalse(any(Path(tmp).rglob("evil.pdf")))  # never written by name

    def test_blob_tamper_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            digest = store.put_blob(b"original")
            store.blob_path(digest).write_bytes(b"changed")
            with self.assertRaises(ValueError):
                store.read_blob(digest)


class AITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_states_are_distinct(self):
        payload, catalogue = {"a": 1}, {"E1": {"document": "d", "location": "p1", "excerpt": "x", "method": "pdf_text", "confidence": "high"}}
        self.assertEqual(AIClient(self.dir, api_key="", model="").analyze(payload, catalogue)["status"], "unavailable")
        for mode, status in [("refusal", "refused"), ("incomplete", "incomplete"), ("error", "failed")]:
            self.assertEqual(AIClient(self.dir / mode, model="m", client=FakeOpenAI(mode)).analyze(payload, catalogue)["status"], status)
        fake = FakeOpenAI()
        live = AIClient(self.dir / "ok", model="m", client=fake).analyze(payload, catalogue)
        self.assertEqual(live["status"], "live")
        concern = live["output"]["concerns"][0]
        self.assertEqual([e["location"] for e in concern["evidence"]], ["p1"])  # E999 dropped
        self.assertIn("E999", live["dropped_evidence_ids"])
        self.assertFalse(live["output"]["inconsistencies"][0]["supported"])
        replay = AIClient(self.dir / "ok", model="m", client=fake).analyze(payload, catalogue)
        self.assertEqual(replay["status"], "cached")
        self.assertEqual(len(fake.calls), 1)  # no duplicate model call
        self.assertIn("<submission_data>", fake.calls[0]["input"][0]["content"][0]["text"])
        budget = AIClient(self.dir / "b", model="m", client=FakeOpenAI(), max_calls=0).analyze(payload, catalogue)
        self.assertEqual(budget["status"], "budget_exceeded")

    def test_extraction_drops_unquoted_values(self):
        doc = Document(document_id="b" * 64, filename="note.pdf", media_type="application/pdf", status="ready",
                       pages=[PageText(location="page 1", text="Applicant: ACME LLC  FEIN 12-3456789", method="pdf_text", confidence="high")])
        parsed = DocumentExtraction(document_type_guess="other", fields=[
            ExtractedField(field="fein", entity_key=None, value="12-3456789", page="page 1", excerpt="FEIN 12-3456789", confidence="high"),
            ExtractedField(field="mc_number", entity_key=None, value="999999", page="page 1", excerpt="MC 999999", confidence="high")])
        result = AIClient(self.dir, model="m", client=FakeOpenAI(parsed=parsed), allow_raw_documents=True).extract_document(doc)
        self.assertEqual([(o["path"], o["value"]) for o in result["observations"]], [("fein", "12-3456789")])
        self.assertEqual(result["observations"][0]["confidence"], "medium")  # LLM-only evidence is never high

@unittest.skipUnless(SAMPLE_ARCHIVE.exists(), "case-study pack not present in commercial_auto/sample/")
class EndToEndNoKeyTests(unittest.TestCase):
    """Canonical outer pack -> intake -> OCR -> extraction -> rules, with no API key."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Store(Path(cls.tmp.name))
        cls.ai = AIClient(cls.store.root / "ai", api_key="", model="")
        cls.sid = ingest_sample(cls.store)
        cls.rid = process(cls.store, cls.sid, cls.ai)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_full_run_without_key(self):
        run = self.store.runs(self.sid)[-1]
        self.assertEqual(run["status"], "complete")
        docs = self.store.load(self.rid, "documents")["documents"]
        applicant = [d for d in docs if d["document_type"] != "guideline"]
        self.assertEqual(len(applicant), 15)  # nested duplicate archive ingested once
        self.assertTrue(all(d["status"] == "ready" for d in applicant))
        self.assertEqual(sum(p["method"] == "ocr" for d in docs for p in d["pages"]), 13)
        self.assertEqual(self.store.load(self.rid, "ai_analysis")["status"], "unavailable")
        stages = {s["stage"]: s["status"] for s in self.store.stages(self.rid)}
        self.assertEqual(stages["rules"], "done")
        self.assertEqual(self.store.load(self.rid, "decision")["outcome"], run["outcome"])
        facts = SubmissionFacts.model_validate(self.store.load(self.rid, "facts"))
        self.assertGreaterEqual(len(facts.conflicts), 4)

    def test_correction_creates_new_run_and_keeps_history(self):
        before = self.store.latest_run(self.sid)
        rid = correct(self.store, self.sid, "fein", "12-3456789", "Reviewer A", "Broker supplied FEIN by phone", self.ai)
        self.assertNotEqual(rid, before["id"])
        facts = SubmissionFacts.model_validate(self.store.load(rid, "facts"))
        self.assertEqual(facts.fein, "12-3456789")
        self.assertEqual(facts.evidence["fein"][-1].method, "human")
        old = SubmissionFacts.model_validate(self.store.load(before["id"], "facts"))
        self.assertIsNone(old.fein)  # previous decision inputs kept
        row = self.store.corrections(self.sid)[-1]
        self.assertEqual((row["old_value"], row["run_before"], row["run_after"]), (None, before["id"], rid))
        reasons = " ".join(r["reason"] for r in self.store.load(rid, "decision")["results"])
        self.assertNotIn("FEIN/SSN is missing", reasons)
        trace = export_trace(self.store, self.sid)
        self.assertGreaterEqual(len(trace["runs"]), 2)
        with self.assertRaises(ValueError):
            correct(self.store, self.sid, "fein", "x", "", "", self.ai)

    def test_reviewer_confirmed_ifta_states_can_establish_territory_decline(self):
        before = self.store.load(self.store.latest_run(self.sid)["id"], "decision")
        self.assertFalse(any(r["rule_id"] == "R05" and r["status"] == "decline" for r in before["results"]))  # OCR alone only refers
        rid = correct(self.store, self.sid, "ifta_quarters.2026Q1.states", "CA, AZ, CO, GA", "Reviewer B", "Checked scan rows visually", self.ai)
        after = self.store.load(rid, "decision")
        self.assertTrue(any(r["rule_id"] == "R05" and r["status"] == "decline" and "CO" in r["reason"] for r in after["results"]))

    def test_cached_ai_reused_across_reruns(self):
        fake = FakeOpenAI()
        first = rerun(self.store, self.sid, AIClient(self.store.root / "ai", model="m", client=fake), analyze=True, trigger="ai refresh")
        second = rerun(self.store, self.sid, AIClient(self.store.root / "ai", model="m", client=fake), analyze=True, trigger="ai refresh")
        self.assertEqual(self.store.load(first, "ai_analysis")["status"], "live")
        self.assertEqual(self.store.load(second, "ai_analysis")["status"], "cached")
        self.assertEqual(len(fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
