from unittest import TestCase
from knight_intake.ai_context import analysis_inventory
from knight_intake.models import Alternative, Conflict
from test_rules import clean_facts, SOURCE
from knight_intake.extraction import Extraction
from knight_intake.pipeline import analysis_payload
from knight_intake.rules import evaluate


class AnalysisInventoryTests(TestCase):
    def test_inventory_is_in_analysis_payload_without_mutating_facts(self):
        facts = clean_facts()
        before = facts.model_dump_json()
        payload, _ = analysis_payload(facts, evaluate(facts), [], Extraction())
        self.assertEqual(payload["validated_inventory"]["scheduled_vehicle_count"], 1)
        self.assertEqual(payload["validated_inventory"]["loss_run_document_count"], 4)
        self.assertEqual(facts.model_dump_json(), before)

    def test_conflicting_make_is_not_an_absent_make(self):
        facts = clean_facts()
        facts.vehicles[0].make = None
        path = f"vehicles.{facts.vehicles[0].vehicle_id}.make"
        facts.conflicts = [Conflict(path=path, description="Disagreement", alternatives=[
            Alternative(value=v, evidence=[SOURCE]) for v in ("VOLVO", "FREIGHTLINER")])]
        inventory = analysis_inventory(facts)
        self.assertEqual(inventory["vehicle_make_unresolved_conflict_count"], 1)
        self.assertEqual(inventory["vehicle_make_absent_without_conflict_count"], 0)
        self.assertEqual(inventory["vehicle_field_states"][0]["make_state"], "unresolved_conflict")
        facts.conflicts = []
        inventory = analysis_inventory(facts)
        self.assertEqual(inventory["vehicle_make_absent_without_conflict_count"], 1)
        self.assertEqual(inventory["vehicle_make_unresolved_conflict_count"], 0)
