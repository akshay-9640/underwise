"""Explicit record counts and value states for advisory analysis, derived from facts."""
from .models import SubmissionFacts


def analysis_inventory(facts: SubmissionFacts) -> dict:
    conflicts = {c.path for c in facts.conflicts if not c.resolved}

    def state(path, value):
        return "unresolved_conflict" if path in conflicts else "absent" if value is None else "recorded"

    vehicles = [{"vin": v.vin, "make": v.make,
                 "make_state": state(f"vehicles.{v.vehicle_id}.make", v.make),
                 "stated_value_state": state(f"vehicles.{v.vehicle_id}.stated_value", v.stated_value)} for v in facts.vehicles]
    return {
        "scheduled_vehicle_count": len(vehicles),
        "vehicle_make_recorded_count": sum(v["make_state"] == "recorded" for v in vehicles),
        "vehicle_make_absent_without_conflict_count": sum(v["make_state"] == "absent" for v in vehicles),
        "vehicle_make_unresolved_conflict_count": sum(v["make_state"] == "unresolved_conflict" for v in vehicles),
        "vehicle_stated_value_absent_count": sum(v["stated_value_state"] == "absent" for v in vehicles),
        "vehicle_field_states": vehicles,
        "loss_run_document_count": len(facts.loss_runs),
        "supplied_ifta_quarters": [f"{q.year}Q{q.quarter}" for q in facts.ifta_quarters],
        "unresolved_conflict_paths": sorted(conflicts),
        "interpretation_notes": [
            "A conflicting make is recorded differently in two sources, not absent from both.",
            "Loss-run documents, claims, and annual coverage periods are different record types.",
            "Historical claims involving a vehicle or driver absent from today's schedule are review questions, not proven current errors.",
            "SAFER is a motor-carrier review, not a separate driver record requirement.",
            "Missing quarters and loss periods are determined by the supplied deterministic rule results.",
        ],
    }
