from hashlib import sha256
from pathlib import Path
import json
import tempfile
import unittest
from openpyxl import Workbook
from knight_intake.documents import classify, read_document
from knight_intake.models import PageText

ROOT=Path(__file__).resolve().parents[1]/"sample"
SAMPLE=ROOT/"candidate_materials/Case Study - Commercial Auto (candidate pack)"
needs_sample=unittest.skipUnless(SAMPLE.exists(),"case-study pack not present in commercial_auto/sample/")


class DocumentTests(unittest.TestCase):
    def test_misnamed_spreadsheet_classifies_by_content(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"LossRuns.pdf"
            wb=Workbook();ws=wb.active
            ws.append(["Vehicle #","Year","Make","Model","VIN","Cost New"])
            ws.append([1,2020,"Test","TRACTOR","12345678901234567",50000])
            wb.save(p)
            doc=read_document(p)
            self.assertEqual(doc.document_type,"vehicle_schedule")
            self.assertEqual(doc.status,"ready")
    @needs_sample
    def test_misnamed_pdf_classifies_by_content(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"DriverList.xlsx"
            p.write_bytes((SAMPLE/"AL 24-25.pdf").read_bytes())
            self.assertEqual(read_document(p).document_type,"loss_run")
    @needs_sample
    def test_scan_requires_ocr_without_cache(self):
        d=read_document(SAMPLE/"Q4 2025.pdf")
        self.assertEqual(d.status,"needs_ocr")
        self.assertEqual(d.document_type,"unclassifiable")
    @needs_sample
    def test_content_bound_ocr_cache(self):
        d=read_document(SAMPLE/"Q4 2025.pdf",ROOT/"reference_text/ocr_cache")
        self.assertEqual(d.document_type,"ifta")
        self.assertEqual(len(d.pages),3)
        self.assertTrue(all(p.confidence=="low" for p in d.pages))
        self.assertIn("COBALT MESA TRANSPORT LLC",d.pages[0].text)
    @needs_sample
    def test_wrong_cache_binding_is_a_failure(self):
        p=SAMPLE/"Q4 2025.pdf"
        digest=sha256(p.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/(digest+".json")).write_text(json.dumps({"document_sha256":"wrong","pages":[]}))
            self.assertEqual(read_document(p,Path(folder)).status,"failed")
    def test_corrupt_pdf_does_not_crash_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"bad.pdf";p.write_bytes(b"%PDF-corrupt")
            self.assertEqual(read_document(p).status,"failed")
    def test_unknown_bytes_need_review(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"vehicle.xlsx";p.write_text("not actually a spreadsheet")
            self.assertEqual(read_document(p).status,"needs_review")
    @needs_sample
    def test_lookup_options_are_not_exposures(self):
        d=read_document(SAMPLE/"COBALT MESA TRANSPORT INC - KNIGHT.xlsx")
        self.assertFalse(any(p.location=="sheet Lookups" for p in d.pages))
        self.assertEqual(d.document_type,"application")
    @needs_sample
    def test_all_fifteen_sample_documents_read(self):
        docs=[read_document(p,ROOT/"reference_text/ocr_cache") for p in SAMPLE.iterdir() if p.suffix in {".pdf",".xlsx"}]
        self.assertEqual(len(docs),15)
        self.assertTrue(all(d.status=="ready" for d in docs))
        self.assertEqual(sum(p.method=="ocr" for d in docs for p in d.pages),13)


if __name__ == "__main__": unittest.main()
