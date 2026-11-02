"""Integration-review regressions: correction semantics and evidence-specific outcomes."""
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import json
import httpx
from openai import OpenAI
from pydantic import ValidationError
from knight_intake.ai import AIClient, AnalysisOutput
from knight_intake.models import Alternative, Conflict, IFTAQuarter
from knight_intake.pipeline import ingest, process
from knight_intake.reconciliation import Correction, apply_corrections, reconcile_submission
from knight_intake.rules import evaluate
from knight_intake.storage import Store
from test_rules import clean_facts, SOURCE, flags, ANCHOR
from test_pipeline import FakeOpenAI, analysis


def conflict(path, values):
    return Conflict(path=path, description="Synthetic conflicting sources", alternatives=[Alternative(value=v,evidence=[SOURCE]) for v in values])


def correction(path, value):
    return Correction(correction_id="review-test",path=path,value=value,reviewer="Test reviewer",reason="Verified original source",created_at=datetime.now(timezone.utc))


class RoutingAndEvidenceTests(TestCase):
    def test_vehicle_make_conflict_keeps_provisional_route(self):
        f=clean_facts();f.conflicts=[conflict("vehicles.v1.make",["A","B"])]
        d=evaluate(f)
        self.assertEqual((d.outcome,d.route),("refer","Small Fleet"))

    def test_vehicle_count_conflicts_still_block_route(self):
        for path in ("vehicles","vehicles.v1","vehicles.v1.kind","vehicles.v1.vin"):
            with self.subTest(path=path):
                f=clean_facts();f.conflicts=[conflict(path,["a","b"])]
                self.assertIsNone(evaluate(f).route)

    def test_confirmation_of_allowed_quarter_does_not_verify_other_quarter(self):
        f=clean_facts()
        low=SOURCE.model_copy(update={"document_id":"scan","method":"ocr","confidence":"low"})
        f.ifta_quarters=[IFTAQuarter(year=2026,quarter=1,states=["CA"],evidence=[SOURCE]),
                         IFTAQuarter(year=2026,quarter=2,states=["CO"],evidence=[low])]
        f.evidence["ifta_quarters.2026Q1.states"]=[SOURCE]
        self.assertFalse(any(r.rule_id=="R05" and r.status=="decline" for r in evaluate(f).results))

    def test_each_prohibited_state_retains_its_own_confidence(self):
        f=clean_facts()
        low=SOURCE.model_copy(update={"document_id":"scan","method":"ocr","confidence":"low"})
        f.ifta_quarters=[IFTAQuarter(year=2026,quarter=1,states=["CO"],evidence=[SOURCE]),
                         IFTAQuarter(year=2026,quarter=2,states=["NV"],evidence=[low])]
        results=[r for r in evaluate(f).results if r.rule_id=="R05"]
        self.assertTrue(any(r.status=="decline" and r.reason.endswith("CO") for r in results))
        self.assertFalse(any(r.status=="decline" and "NV" in r.reason for r in results))
        self.assertTrue(any(r.status=="refer" and "NV" in r.reason for r in results))

    def test_quarter_header_cannot_verify_ocr_mileage(self):
        f=clean_facts()
        low=SOURCE.model_copy(update={"document_id":"scan","method":"ocr","confidence":"low"})
        f.ifta_quarters=[IFTAQuarter(year=2026,quarter=1,states=["CO"],evidence=[SOURCE,low])]
        f.evidence["ifta_quarters.2026Q1.miles.CO"]=[low]
        self.assertFalse(any(r.rule_id=="R05" and r.status=="decline" for r in evaluate(f).results))

    def test_mvr_validity_does_not_erase_confirmed_expired_licence(self):
        f=clean_facts();f.drivers[0].license_expiry=date(2026,10,21)
        self.assertTrue(any("expiry" in r.reason for r in flags(f,"R07")))
        f.drivers[0].license_expiry=ANCHOR
        self.assertFalse(flags(f,"R07"))


class CorrectionReviewTests(TestCase):
    def test_licence_expiry_updates_typed_fact_and_rule(self):
        f=clean_facts();path="drivers.d1.license_expiry"
        f.conflicts=[conflict(path,[date(2025,1,1),date(2030,1,1)])]
        fixed=reconcile_submission(apply_corrections(f,[correction(path,"2025-01-01")]))
        self.assertEqual(fixed.drivers[0].license_expiry,date(2025,1,1))
        self.assertEqual(fixed.conflicts[0].resolution,date(2025,1,1))
        self.assertTrue(fixed.conflicts[0].resolved)
        self.assertTrue(flags(fixed,"R07"))
        self.assertIsNone(f.drivers[0].license_expiry)

    def test_licence_expiry_rejects_invalid_date(self):
        with self.assertRaises(ValidationError):
            apply_corrections(clean_facts(),[correction("drivers.d1.license_expiry","not-a-date")])

    def test_conflict_without_a_fact_field_cannot_be_marked_resolved(self):
        f=clean_facts();f.conflicts=[conflict("drivers.d1.imaginary_field",["a","b"])]
        with self.assertRaises(ValueError):
            apply_corrections(f,[correction("drivers.d1.imaginary_field","a")])

    def test_null_is_not_a_conflict_resolution(self):
        f=clean_facts();f.conflicts=[conflict("drivers.d1.dob",["1990-01-01","1990-01-02"])]
        with self.assertRaises(ValueError):
            apply_corrections(f,[correction("drivers.d1.dob",None)])

    def test_correction_enforces_model_field_constraints(self):
        with self.assertRaises(ValidationError):
            apply_corrections(clean_facts(),[correction("drivers.d1.cdl_years_us_canada",-1)])

    def test_quarter_identity_is_not_mutable_via_correction(self):
        f=clean_facts();q=f.ifta_quarters[0]
        with self.assertRaises(ValueError):
            apply_corrections(f,[correction(f"ifta_quarters.{q.year}Q{q.quarter}.year",2020)])


class AICacheAndSDKTests(TestCase):
    def test_corrupt_cache_degrades_without_stopping_rules(self):
        with TemporaryDirectory() as tmp:
            ai=AIClient(Path(tmp),model="m",client=FakeOpenAI());ai.analyze({}, {})
            for p in Path(tmp).glob("*.json"):p.write_text("truncated{")
            unavailable=AIClient(Path(tmp),api_key="",model="m")
            self.assertEqual(unavailable.analyze({}, {})["status"],"unavailable")

    def test_changed_prompt_or_input_does_not_reuse_cache(self):
        with TemporaryDirectory() as tmp:
            fake=FakeOpenAI();ai=AIClient(Path(tmp),model="m",client=fake)
            for instructions,content in [("one",[]),("two",[]),("two",[{"type":"input_text","text":"new OCR"}])]:
                ai.call("analysis",AnalysisOutput,instructions,content,"same-original-hash")
            self.assertEqual(len(fake.calls),3)

    def test_real_sdk_serializes_and_parses_with_mock_http_transport(self):
        requests=[]
        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200,json={"id":"resp_sdk_mock","object":"response","created_at":0,"status":"completed",
                "model":"sdk-test","error":None,"incomplete_details":None,"instructions":None,"metadata":{},
                "parallel_tool_calls":False,"temperature":1,"tool_choice":"auto","tools":[],"top_p":1,
                "output":[{"id":"msg_sdk_mock","type":"message","role":"assistant","status":"completed",
                           "content":[{"type":"output_text","text":analysis(ids=()).model_dump_json(),"annotations":[]}]}]})
        with TemporaryDirectory() as tmp, OpenAI(api_key="test-not-a-real-key",base_url="https://api.openai.com/v1",
                                               http_client=httpx.Client(transport=httpx.MockTransport(handle))) as sdk:
            result=AIClient(Path(tmp),model="sdk-test",client=sdk).analyze({}, {})
            self.assertEqual(result["status"],"live")  # adapter label; network is mocked in this test
            self.assertEqual(result["output"]["summary"],"s")
        self.assertEqual(len(requests),1)
        self.assertFalse(requests[0]["store"])
        fmt=requests[0]["text"]["format"]
        self.assertEqual(fmt["type"],"json_schema")
        self.assertTrue(fmt["strict"])
        self.assertFalse(fmt["schema"]["additionalProperties"])


class FailureIsolationTests(TestCase):
    def test_invalid_image_does_not_abort_other_attachments(self):
        with TemporaryDirectory() as tmp:
            store=Store(Path(tmp))
            sid=ingest(store,[("bad.png",b"\x89PNG\r\n\x1a\nnot-a-real-image"),("note.txt",b"unknown document")],{})
            rid=process(store,sid,AIClient(Path(tmp)/"ai",api_key="",model=""))
            self.assertEqual(store.latest_run(sid)["id"],rid)
            docs=store.load(rid,"documents")["documents"]
            self.assertEqual(len(docs),2)
            self.assertEqual(next(d for d in docs if d["filename"]=="bad.png")["status"],"failed")
            self.assertEqual(store.load(rid,"decision")["outcome"],"refer")


class DateAndPrivacyTests(TestCase):
    def test_two_digit_birth_year_uses_application_not_today(self):
        from knight_intake.extraction import parse_birth_date
        self.assertEqual(parse_birth_date("09/14/79",date(2026,10,22)),date(1979,9,14))
        self.assertEqual(parse_birth_date("01/01/21",date(2026,10,22)),date(2021,1,1))
        self.assertIsNone(parse_birth_date("09/14/79",None))
        self.assertEqual(parse_birth_date("01/01/2015",date(2026,10,22)),date(2015,1,1))

    def test_analysis_redacts_known_identifiers_inside_evidence_and_conflicts(self):
        from knight_intake.extraction import Extraction
        from knight_intake.privacy import minimize_analysis
        f=clean_facts()
        f.drivers[0].driver_id="D1234567";f.fein="12-3456789"
        payload={"path":"drivers.D1234567.dob","alternatives":[date(1990,1,1)],"fein":f.fein}
        catalogue={"E1":{"excerpt":"DL D 123 4567 DOB 01/01/1990 FEIN 12-3456789"}}
        redacted,catalogue=minimize_analysis(payload,catalogue,f,Extraction())
        text=json.dumps([redacted,catalogue],default=str)
        for sensitive in ("D1234567","D 123 4567","1990-01-01","01/01/1990","12-3456789"):
            self.assertNotIn(sensitive,text)
        self.assertIn("[DOB redacted]",text)
        self.assertIn("E1",catalogue)
