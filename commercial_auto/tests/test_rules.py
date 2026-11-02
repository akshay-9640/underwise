from copy import deepcopy
from datetime import date, timedelta
import unittest
from knight_intake.models import Alternative, Conflict, Document, Driver, DrivingEvent, Evidence, IFTAQuarter, LossRun, MVR, PriorTerm, SubmissionFacts, Vehicle
from knight_intake.rules import evaluate, expected_ifta_quarters, years_before

ANCHOR = date(2026,10,22)
SOURCE = Evidence(document_id="test-source",location="page 1",excerpt="Synthetic verified test fixture",method="human",confidence="high")


def clean_facts():
    expiry = date(2026,12,15)
    return SubmissionFacts(submission_id="synthetic",insured_name="Synthetic Inc",application_date=ANCHOR,requested_effective_date=expiry,fein="00-0000000",mc_number="123",garaging_state="CA",operating_states=["CA","AZ"],interstate_general_freight=True,new_venture=False,texas_north_i10=None,mexico_border_within_50_miles=False,prohibited_exposures=[],serious_safer_violation=False,automobile_hauler=False,physical_damage_requested=False,auto_liability_deductible=0,proposed_premium=14000,
    documents=[Document(document_id="test-source",filename="sample",media_type="test",document_type="application",status="ready")],
    drivers=[Driver(driver_id="d1",name="Test Driver",role="active",dob=date(1990,1,1),cdl_years_us_canada=3,mvr=MVR(report_date=ANCHOR,valid_us_license=True,valid_cdl=True,points_12_months=0,points_3_years=0,evidence=[SOURCE]),evidence=[SOURCE])],
    vehicles=[Vehicle(vehicle_id="v1",kind="tractor",year=2020,make="Test",vin="12345678901234567",stated_value=50000,evidence=[SOURCE])],
    loss_runs=[LossRun(coverage="auto_liability",period_start=years_before(expiry,i+1),period_end=years_before(expiry,i),valuation_date=ANCHOR,evidence=[SOURCE]) for i in range(4)],
    ifta_quarters=[IFTAQuarter(year=y,quarter=q,states=["CA"],evidence=[SOURCE]) for y,q in expected_ifta_quarters(ANCHOR)],
    prior_terms=[PriorTerm(start=years_before(ANCHOR,3),end=expiry,confirmed=True,evidence=[SOURCE])],
    evidence={"operating_states":[SOURCE],"texas_north_i10":[SOURCE],"prohibited_exposures":[SOURCE],"mexico_border_within_50_miles":[SOURCE]})


def flags(facts, rule):
    return [r for r in evaluate(facts).results if r.rule_id == rule and r.status != "pass"]


class RuleTests(unittest.TestCase):
    def setUp(self): self.f = clean_facts()
    def test_complete_synthetic_routes_without_approval(self):
        d=evaluate(self.f)
        self.assertEqual(d.outcome,"route")
        self.assertEqual(d.route,"Small Fleet")
    def test_missing_never_routes(self): self.assertEqual(evaluate(SubmissionFacts(submission_id="empty")).outcome,"refer")
    def test_missing_fein(self):
        self.f.fein=None
        self.assertTrue(flags(self.f,"R03"))
    def test_no_garage_from_mailing_assumption(self):
        self.f.garaging_state=None
        self.assertTrue(flags(self.f,"R05"))
    def test_disallowed_state_declines_with_evidence(self):
        self.f.operating_states=["NJ"]
        self.assertEqual(evaluate(self.f).outcome,"decline")
    def test_llm_only_decline_downgraded(self):
        self.f.operating_states=["NJ"]
        self.f.evidence["operating_states"]=[SOURCE.model_copy(update={"method":"llm"})]
        self.f.ifta_quarters=[]
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_unrelated_reference_does_not_support_decline(self):
        self.f.operating_states=["NJ"]
        self.f.evidence["operating_states"]=[]
        self.f.ifta_quarters=[]
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_territory_conflict_blocks_territory_decline(self):
        self.f.operating_states=["NJ"]
        self.f.conflicts=[Conflict(path="operating_states",description="Territory disagreement",alternatives=[Alternative(value=["CA"],evidence=[SOURCE]),Alternative(value=["NJ"],evidence=[SOURCE])])]
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_unrelated_conflict_does_not_erase_proven_decline(self):
        self.f.operating_states=["NJ"]
        self.f.conflicts=[Conflict(path="insured_name",description="Name disagreement",alternatives=[])]
        self.assertEqual(evaluate(self.f).outcome,"decline")
    def test_illinois_refers(self):
        self.f.operating_states=["IL"]
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_texas_unknown_refers(self):
        self.f.operating_states=["TX"]
        self.assertTrue(flags(self.f,"R05"))
    def test_texas_south_declines(self):
        self.f.operating_states=["TX"]; self.f.texas_north_i10=False
        self.assertEqual(evaluate(self.f).outcome,"decline")
    def test_prohibited_exposure(self):
        self.f.prohibited_exposures=["hazardous_materials"]
        self.assertEqual(evaluate(self.f).outcome,"decline")
    def test_undefined_safer_refers(self):
        self.f.serious_safer_violation=True
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_invalid_cdl_refers(self):
        self.f.drivers[0].mvr.valid_cdl=False
        self.assertTrue(flags(self.f,"R07"))
    def test_owner_role_unknown_refers(self):
        self.f.drivers[0].role="unknown"
        self.assertTrue(flags(self.f,"R07"))
    def test_excluded_owner_not_tested_as_active_driver(self):
        self.f.drivers[0].role="excluded"; self.f.drivers[0].mvr=None
        self.assertFalse(flags(self.f,"R07"))
    def test_age_thresholds(self):
        for years,expected in [(22,True),(23,False),(64,False),(65,True)]:
            with self.subTest(years=years):
                self.f.drivers[0].dob=years_before(ANCHOR,years)
                self.assertEqual(bool(flags(self.f,"R07")),expected)
    def test_cdl_experience_boundary(self):
        for years,expected in [(1.99,True),(2,False)]:
            self.f.drivers[0].cdl_years_us_canada=years
            self.assertEqual(bool(flags(self.f,"R07")),expected)
    def test_mvr_date_boundaries(self):
        for days,expected in [(-1,True),(0,False),(90,False),(91,True)]:
            with self.subTest(days=days):
                self.f.drivers[0].mvr.report_date=ANCHOR-timedelta(days=days)
                self.assertEqual(bool(flags(self.f,"R07")),expected)
    def test_points_boundaries(self):
        for p12,p3,expected in [(4,6,False),(5,6,True),(4,7,True)]:
            self.f.drivers[0].mvr.points_12_months=p12; self.f.drivers[0].mvr.points_3_years=p3
            self.assertEqual(bool(flags(self.f,"R08")),expected)
    def test_speed_strictly_over_30(self):
        for delta,expected in [(30,"route"),(31,"decline")]:
            self.f.drivers[0].mvr.events=[DrivingEvent(kind="speeding",mph_over=delta,occurred_on=ANCHOR,evidence=[SOURCE])]
            self.assertEqual(evaluate(self.f).outcome,expected)
    def test_absolute_speed_is_not_delta(self):
        self.f.drivers[0].mvr.events=[DrivingEvent(kind="speeding",occurred_on=ANCHOR,evidence=[SOURCE])]
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_dui_lookback(self):
        for when,expected in [(date(2021,10,21),"route"),(date(2021,10,22),"decline"),(date(2026,10,23),"refer")]:
            self.f.drivers[0].mvr.events=[DrivingEvent(kind="dui",occurred_on=when,evidence=[SOURCE])]
            self.assertEqual(evaluate(self.f).outcome,expected)
    def test_event_requires_its_own_evidence(self):
        self.f.drivers[0].mvr.events=[DrivingEvent(kind="reckless_driving",occurred_on=ANCHOR)]
        self.assertEqual(evaluate(self.f).outcome,"refer")
    def test_cost_new_not_stated_value(self):
        self.f.vehicles[0].stated_value=None; self.f.vehicles[0].cost_new=50000
        self.assertTrue(flags(self.f,"R09"))
    def test_bad_vin(self):
        self.f.vehicles[0].vin="3AKJGLD59HSKR736"
        self.assertTrue(flags(self.f,"R09"))
    def test_duplicate_vin_suppresses_route(self):
        self.f.vehicles.append(self.f.vehicles[0].model_copy(update={"vehicle_id":"v2"}))
        self.assertIsNone(evaluate(self.f).route)
    def test_loss_freshness(self):
        for days,expected in [(-1,True),(60,False),(61,True)]:
            for run in self.f.loss_runs: run.valuation_date=ANCHOR-timedelta(days=days)
            self.assertEqual(bool(flags(self.f,"R10")),expected)
    def test_six_files_not_six_years(self):
        self.f.loss_runs=self.f.loss_runs[:3]*2
        self.assertTrue(flags(self.f,"R10"))
    def test_paid_only_letter_not_zero_incurred(self):
        self.f.loss_runs[0].paid_only=True
        self.assertTrue(flags(self.f,"R10"))
    def test_expected_ifta_anchor(self): self.assertEqual(expected_ifta_quarters(ANCHOR),[(2026,3),(2026,2),(2026,1),(2025,4)])
    def test_quarter_end_boundary(self):
        self.assertEqual(expected_ifta_quarters(date(2026,9,30))[0],(2026,2))
        self.assertEqual(expected_ifta_quarters(date(2026,10,1))[0],(2026,3))
    def test_sample_ifta_not_latest_four(self):
        self.f.ifta_quarters=[IFTAQuarter(year=y,quarter=q) for y,q in [(2025,3),(2025,4),(2026,1),(2026,2)]]
        self.assertIn("2026 Q3",flags(self.f,"R11")[0].reason)
    def test_unverified_prior_terms_not_continuity(self):
        self.f.prior_terms[0].confirmed=False
        self.assertTrue(flags(self.f,"R12"))
    def test_explained_gap_still_needs_acceptance(self):
        self.f.prior_terms[0].start=date(2024,1,1);self.f.lapse_explanation="Written explanation"
        self.assertIn("underwriter acceptance",flags(self.f,"R12")[0].reason)
    def test_coverage(self):
        self.f.physical_damage_requested=True
        self.assertTrue(flags(self.f,"R13"))
    def test_premium_per_unit_boundary(self):
        for premium,expected in [(12999,True),(13000,False)]:
            self.f.proposed_premium=premium
            self.assertEqual(bool(flags(self.f,"R14")),expected)
    def test_route_10_11_and_trailers(self):
        for count,route in [(10,"Small Fleet"),(11,"Fleet")]:
            self.f.vehicles=[self.f.vehicles[0].model_copy(update={"vehicle_id":str(i),"vin":f'{i:017}'}) for i in range(count)]
            self.f.vehicles.append(Vehicle(vehicle_id="trailer",kind="trailer",vin="T1234567890123456",year=2020,make="T",stated_value=20000))
            self.assertEqual(evaluate(self.f).route,route)
    def test_new_venture_corporation(self):
        self.f.new_venture=True;self.f.entity_type="corporation";self.f.new_venture_experience_documented=True
        self.assertTrue(flags(self.f,"R15"))
    def test_repeatable_hash_and_decision(self): self.assertEqual(evaluate(self.f),evaluate(deepcopy(self.f)))
    def test_hash_changes_with_input(self):
        before=evaluate(self.f).facts_sha256; self.f.fein=None
        self.assertNotEqual(before,evaluate(self.f).facts_sha256)
    def test_leap_date_math(self): self.assertEqual(years_before(date(2024,2,29),3),date(2021,2,28))


if __name__ == "__main__": unittest.main()
