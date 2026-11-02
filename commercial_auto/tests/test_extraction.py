"""Extraction / reconciliation tests. Sample checks use the hash-bound reference OCR (no Vision, no network)."""
from datetime import date, datetime, timezone
from pathlib import Path
import shutil
import tempfile
import unittest
from openpyxl import Workbook
from knight_intake.documents import read_document
from knight_intake.extraction import Extraction, extract_observations, license_matches, speeding_delta, checkbox_answers
from knight_intake.models import Document, PageText
from knight_intake.reconciliation import Correction, apply_corrections, assemble, missing_information, reconcile_submission
from knight_intake.rules import evaluate

ROOT = Path(__file__).resolve().parents[1] / "sample"
SAMPLE = ROOT / "candidate_materials/Case Study - Commercial Auto (candidate pack)"
OCR = ROOT / "reference_text/ocr_cache"
needs_sample = unittest.skipUnless(SAMPLE.exists(), "case-study pack not present in commercial_auto/sample/")


def sample_docs():
    docs, files = [], {}
    for p in sorted(SAMPLE.iterdir()):
        if p.suffix in {".zip", ".docx"}:
            continue
        d = read_document(p, OCR)
        docs.append(d)
        files[d.document_id] = p
    return docs, files


@needs_sample
class SampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs, files = sample_docs()
        cls.ex = extract_observations(cls.docs, files=files)
        facts, cls.notes = assemble("T", cls.docs, cls.ex)
        cls.facts = reconcile_submission(facts)
        cls.decision = evaluate(cls.facts)
        cls.msgs = " ".join(n.message for n in list(cls.ex.notes) + list(cls.notes))

    def driver(self, surname):
        return next(d for d in self.facts.drivers if surname in d.name)

    def conflict(self, path):
        return next((c for c in self.facts.conflicts if c.path == path), None)

    def test_application_identity_and_blanks(self):
        f = self.facts
        self.assertEqual((f.application_date, f.requested_effective_date), (date(2026, 10, 22), date(2026, 12, 15)))
        self.assertIsNone(f.fein)  # DOT number is never substituted
        self.assertEqual(f.mc_number, "1987405")
        self.assertIsNone(f.garaging_state)  # mailing CA is not garaging
        self.assertIn("FEIN", self.msgs)
        self.assertIn("garaging address is blank", self.msgs)

    def test_vehicles_cost_new_not_stated_value_and_short_vin_kept(self):
        self.assertEqual(len(self.facts.vehicles), 4)  # placeholders / trailer-interchange rows are not units
        self.assertTrue(all(v.stated_value is None and v.cost_new for v in self.facts.vehicles))
        short = [v for v in self.facts.vehicles if len(v.vin) != 17]
        self.assertEqual(len(short), 1)
        self.assertEqual(short[0].vin, "3AKJGLD59HSKR736")  # retained as written, never padded

    def test_vin_links_loss_run_make_discrepancy(self):
        c = self.conflict("vehicles.4V4NC9EH9LN248615.make")
        self.assertEqual({a.value for a in c.alternatives}, {"VOLVO", "FREIGHTLINER"})
        self.assertIn("not on the current vehicle schedule", self.msgs)

    def test_driver_conflicts_and_ocr_uncertainty(self):
        self.assertIsNone(self.driver("MORALES").dob)
        dob = self.conflict("drivers.M5520814.dob")
        self.assertEqual({a.value for a in dob.alternatives}, {date(1991, 10, 3), date(1991, 10, 30)})
        self.assertTrue(all(a.evidence for a in dob.alternatives))
        for path, values in [("drivers.V61930287415503.license_expiry", {date(2026, 6, 2), date(2030, 6, 2)}),
                             ("drivers.O7314062.license_expiry", {date(2025, 2, 17), date(2030, 2, 17)})]:
            self.assertEqual({a.value for a in self.conflict(path).alternatives}, values)
        self.assertFalse(any("license_number" in c.path for c in self.facts.conflicts))  # O vs 0 is OCR uncertainty
        self.assertIn("OCR character normalisation", self.msgs)

    def test_owner_class_c_not_cdl_years(self):
        owner = self.driver("SANDHU")
        self.assertEqual(owner.role, "unknown")
        self.assertIsNone(owner.cdl_years_us_canada)
        self.assertFalse(owner.mvr.valid_cdl)

    def test_mvr_history_points_and_speeding(self):
        w = self.driver("WHITFIELD")
        self.assertEqual(w.mvr.report_date, date(2026, 10, 9))  # old copy retained as history only
        self.assertIn("older MVR dated 2025-09-24", self.msgs)
        self.assertEqual(w.mvr.points_3_years, 0)  # 2023 event is outside the application-anchored window
        self.assertEqual(next(e for e in w.mvr.events if e.kind == "speeding").mph_over, 29)
        self.assertIsNone(next(e for e in self.driver("MORALES").mvr.events if e.kind == "speeding").mph_over)

    def test_entity_conflict_and_ifta_quarters(self):
        self.assertIsNone(self.facts.entity_type)
        self.assertEqual({a.value for a in self.conflict("entity_type").alternatives}, {"corporation", "llc"})
        self.assertEqual({(q.year, q.quarter) for q in self.facts.ifta_quarters}, {(2025, 3), (2025, 4), (2026, 1), (2026, 2)})
        # Reference OCR has jurisdiction names without aligned miles: no state counts as proven operations.
        self.assertTrue(all(q.states == [] for q in self.facts.ifta_quarters))
        self.assertIn("visual verification needed", self.msgs)

    def test_losses_terms_and_coverage(self):
        al = sorted((r.period_start, r.period_end) for r in self.facts.loss_runs if r.coverage == "auto_liability")
        self.assertEqual(len(al), 3)
        self.assertTrue(any(r.paid_only and r.coverage == "cargo" for r in self.facts.loss_runs))
        confirmed = {t.start: t.confirmed for t in self.facts.prior_terms}
        self.assertFalse(confirmed[date(2022, 3, 8)])
        self.assertTrue(confirmed[date(2025, 12, 15)])
        self.assertTrue(self.facts.physical_damage_requested)
        self.assertIsNone(self.facts.proposed_premium)

    def test_rules_reproduce_findings_without_hardcoded_outcome(self):
        reasons = " ".join(r.reason for r in self.decision.results)
        self.assertIn("Missing IFTA 2026 Q3", reasons)
        self.assertIn("Auto liability loss history missing for 2022-12-15 to 2023-12-15", reasons)
        self.assertIn("Physical damage", reasons)
        self.assertIn("FEIN/SSN is missing", reasons)
        self.assertIn("Speeding delta is unknown", reasons)
        self.assertNotEqual(self.decision.outcome, "route")
        self.assertIn({"path": "fein", "item": "FEIN / SSN"}, missing_information(self.facts))


class UnitTests(unittest.TestCase):
    def test_speeding_delta(self):
        self.assertEqual(speeding_delta("SPEEDING 15-29 MPH Y 79 PENNSYLVANIA 4 OVER LIMIT"), 29)
        self.assertIsNone(speeding_delta("SPEED-TRUCK/TRAILER N STOCKTON OVER 55 MPH"))  # absolute speed
        self.assertIsNone(speeding_delta("SPEEDING 26-35 MPH OVER LIMIT"))  # straddles 30
        self.assertEqual(speeding_delta("SPEEDING 31-40 MPH OVER LIMIT"), 31)
        self.assertEqual(speeding_delta("SPEEDING 30 MPH OVER LIMIT"), 30)  # exactly 30 is not "over 30"

    def test_license_matching(self):
        self.assertEqual(license_matches("O7314062", "O7314062"), "exact")
        self.assertEqual(license_matches("07314062", "O7314062"), "ocr")
        self.assertIsNone(license_matches("07314063", "O7314062"))

    @needs_sample

    def test_quote_checkboxes_from_layout(self):
        answers = {a["question"]: a["option"] for a in checkbox_answers(SAMPLE / "COBALT MESA TRANSPORT INC - QUOTE FORM.pdf")}
        self.assertEqual(answers["Do you need a quote for Physical Damage?"], "Yes")
        self.assertEqual(next(v for k, v in answers.items() if "hazardous" in k), "No")

    def test_ifta_rows_need_positive_miles(self):
        doc = Document(document_id="a" * 64, filename="x.pdf", media_type="application/pdf", document_type="ifta", status="ready", pages=[
            PageText(location="page 1", method="ocr", confidence="low", text="Taxpayer Name: | ACME HAULING LLC\nPeriod Begin: | April 01, 2026\nPeriod End: | June 30, 2026"),
            PageText(location="page 2", method="ocr", confidence="low", text="Jurisdiction | Total Miles | Taxable Miles\nArizona | 2. Diesel | 1,200 | 1,200 | 6.1\n"
                     "Kentucky | 2. Diesel | 0 | 0 | 0.00\nKentucky | Surcharge | 2. Diesel | 0 | 0\nlowa | 2. Diesel | 4.898 | 4,898\nGeorgia")])
        ex = extract_observations([doc])
        facts, _ = assemble("T", [doc], ex)
        self.assertEqual(facts.ifta_quarters[0].states, ["AZ", "IA"])
        self.assertTrue(any("zero-mile" in n.message for n in ex.notes))
        self.assertTrue(any("GA" in n.message and n.kind == "exception" for n in ex.notes))

    def _schedule(self, folder, name, rows):
        wb = Workbook()
        ws = wb.active
        ws.append(["Driver #", "First Name", "Last Name", "Date of Birth", "State Licensed", "Driver License #", "EXP. IN YRS", "D.O.H"])
        for r in rows:
            ws.append(r)
        path = Path(folder) / name
        wb.save(path)
        return read_document(path)

    def test_conflict_keeps_both_values_and_agreement_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            a = self._schedule(folder, "LossRuns.xlsx", [[1, "ANA", "RIVERA", date(1990, 1, 2), "AZ", "R1234567", "5", date(2024, 1, 1)]])
            b = self._schedule(folder, "Vehicles.xlsx", [[1, "ANA", "RIVERA", date(1990, 2, 1), "AZ", "R1234567", "5", date(2024, 1, 1)],
                                                         [2, "BO", "LEE", date(1985, 5, 5), "AZ", "L7654321", "CLASS C", "OWNER"]])
        self.assertEqual(a.document_type, "driver_schedule")  # misleading names do not matter
        facts, _ = assemble("T", [a, b], extract_observations([a, b]))
        rivera = next(d for d in facts.drivers if d.driver_id == "R1234567")
        self.assertIsNone(rivera.dob)
        conflict = facts.conflicts[0]
        self.assertEqual(conflict.path, "drivers.R1234567.dob")
        self.assertEqual(len(conflict.alternatives), 2)
        self.assertEqual(rivera.cdl_years_us_canada, 5.0)
        lee = next(d for d in facts.drivers if d.driver_id == "L7654321")
        self.assertIsNone(lee.cdl_years_us_canada)
        self.assertEqual(lee.role, "unknown")

    def test_correction_updates_fact_and_preserves_observations(self):
        with tempfile.TemporaryDirectory() as folder:
            a = self._schedule(folder, "a.xlsx", [[1, "ANA", "RIVERA", date(1990, 1, 2), "AZ", "R1234567", "5", date(2024, 1, 1)]])
            b = self._schedule(folder, "b.xlsx", [[1, "ANA", "RIVERA", date(1990, 2, 1), "AZ", "R1234567", "5", date(2024, 1, 1)]])
        ex = extract_observations([a, b])
        before = ex.model_dump_json()
        facts, _ = assemble("T", [a, b], ex)
        c = Correction(correction_id="C1", path="drivers.R1234567.dob", value="1990-02-01", reviewer="rev", reason="licence copy", created_at=datetime.now(timezone.utc))
        fixed = reconcile_submission(apply_corrections(facts, [c]))
        self.assertEqual(fixed.drivers[0].dob, date(1990, 2, 1))
        self.assertTrue(fixed.conflicts[0].resolved)
        self.assertEqual(fixed.evidence["drivers.R1234567.dob"][-1].method, "human")
        self.assertIsNone(facts.drivers[0].dob)  # input facts untouched
        self.assertEqual(ex.model_dump_json(), before)
        self.assertEqual(Extraction.model_validate_json(before).observations[0].evidence.document_id, a.document_id)
        with self.assertRaises(Exception):
            apply_corrections(facts, [c.model_copy(update={"value": "not a date"})])
        with self.assertRaises(ValueError):
            apply_corrections(facts, [c.model_copy(update={"path": "drivers.NOPE.dob"})])

    @needs_sample

    def test_failed_document_does_not_stop_others(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "broken.pdf"
            bad.write_bytes(b"%PDF-1.4 truncated")
            good = Path(folder) / "AL.pdf"
            shutil.copy(SAMPLE / "AL 24-25.pdf", good)
            docs = [read_document(bad), read_document(good)]
        ex = extract_observations(docs)
        self.assertTrue(any(n.kind == "exception" and "broken.pdf" in n.message for n in ex.notes))
        self.assertTrue(any(o.path.startswith("loss_runs.") for o in ex.observations))


if __name__ == "__main__":
    unittest.main()
