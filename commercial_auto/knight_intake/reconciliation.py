"""Observations -> SubmissionFacts, cross-document linking, conflicts and human corrections.

Agreeing sources reinforce a value; disagreeing sources become a Conflict that keeps every value
with its evidence, and the canonical scalar stays None until a reviewer resolves it.
"""
from collections import defaultdict
from datetime import date, datetime
from typing import Any
import json
import re
from pydantic import TypeAdapter
from .extraction import Extraction, Observation, ReviewNote, base_name, license_matches
from .models import (MVR, Alternative, Conflict, Document, DrivingEvent, Driver, Evidence, IFTAQuarter, LossRun, Model, PriorTerm,
                     SubmissionFacts, Vehicle)
from .rules import years_before

ENTITY_LISTS = {"submission_id", "drivers", "vehicles", "loss_runs", "ifta_quarters", "prior_terms", "documents", "conflicts", "evidence"}
FACT_SCALARS = set(SubmissionFacts.model_fields) - ENTITY_LISTS
PROHIBITED = ["hazardous_materials", "lithium_batteries", "towing_recovery", "intermodal_container", "waste_disposal"]
PROHIBITED_WORDS = {"hazardous_materials": r"hazmat|hazardous", "lithium_batteries": r"lithium|batter", "waste_disposal": r"waste|garbage|refuse",
                    "intermodal_container": r"intermodal|container", "towing_recovery": r"towing|recovery"}
SPECIALIZED = r"hazmat|hazardous|lithium|batter|waste|garbage|auto|vehicle|car hauler|livestock|logs|oversize|tanker|bulk liquid|intermodal|container"
LABELS = {"insured_name": "Applicant legal name", "entity_type": "Legal entity type", "mc_number": "MC number", "dob": "Date of birth",
          "license_expiry": "Licence expiry", "make": "Vehicle make", "year": "Model year"}


class Correction(Model):
    correction_id: str
    path: str
    value: Any
    reviewer: str
    reason: str
    created_at: datetime


def _norm(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return " ".join(value.upper().split())
    return json.dumps(value, sort_keys=True, default=str)


def _name_key(value):
    return tuple(sorted(re.sub(r"[^A-Z ]", " ", str(value).upper()).split()))


class Assembler:
    def __init__(self, submission_id: str, documents: list[Document], extraction: Extraction):
        self.facts = SubmissionFacts(submission_id=submission_id, documents=[d for d in documents if d.document_type != "guideline"])
        self.names = {d.document_id: d.filename for d in documents}
        self.by_path: dict[str, list[Observation]] = defaultdict(list)
        for o in extraction.observations:
            self.by_path[o.path].append(o)
        self.notes: list[ReviewNote] = []

    def note(self, kind, message, evidence=()):
        self.notes.append(ReviewNote(kind=kind, message=message, evidence=list(evidence)))

    def prefixed(self, prefix: str) -> dict[str, list[Observation]]:
        return {p: obs for p, obs in self.by_path.items() if p.startswith(prefix)}

    def decide(self, path: str, observations: list[Observation], key=_norm, prefer_method: str | None = None):
        """One agreed value, or a Conflict listing every alternative (and None as the canonical value)."""
        if not observations:
            return None
        self.facts.evidence.setdefault(path, []).extend(o.evidence for o in observations)
        groups: dict[Any, list[Observation]] = {}
        for o in observations:
            groups.setdefault(key(o.value), []).append(o)
        if len(groups) == 1:
            # Same normalised value written differently: keep the primary (e.g. application) wording.
            chosen = [o for o in observations if o.evidence.method == prefer_method] or observations
            return chosen[0].value
        label = LABELS.get(path.rsplit(".", 1)[-1], path)
        def sources(obs):
            names = sorted({self.source(o) for o in obs})
            return ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")
        parts = [f"{obs[0].value} ({sources(obs)})" for obs in groups.values()]
        self.facts.conflicts.append(Conflict(path=path, description=f"{label} differs across sources: " + " vs ".join(parts),
                                             alternatives=[Alternative(value=obs[0].value, evidence=[o.evidence for o in obs]) for obs in groups.values()]))
        return None

    def source(self, o: Observation) -> str:
        return f"{self.names.get(o.evidence.document_id, o.evidence.document_id[:8])} {o.evidence.location}"

    # ----- linking -----
    def match_driver(self, license_number: str, name_tokens: set[str]) -> tuple[str | None, str | None]:
        for driver_id, obs in self.drivers.items():
            kind = license_matches(license_number, driver_id)
            surname_ok = any(t in name_tokens for o in obs.get("name", []) for t in _name_key(o.value))
            if kind == "exact" or (kind == "ocr" and surname_ok):
                return driver_id, kind
        return None, None

    def build(self) -> SubmissionFacts:
        f = self.facts
        anchor = self.decide("application_date", self.by_path.get("application_date", []))
        self.drivers: dict[str, dict[str, list[Observation]]] = defaultdict(lambda: defaultdict(list))
        for path, obs in self.prefixed("drivers.").items():
            _, driver_id, field = path.split(".", 2)
            self.drivers[driver_id][field].extend(obs)
        self.link_mvrs(anchor)
        self.link_license_images()
        self.vehicles: dict[str, dict[str, list[Observation]]] = defaultdict(lambda: defaultdict(list))
        for path, obs in self.prefixed("vehicles.").items():
            _, vehicle_id, field = path.split(".", 2)
            self.vehicles[vehicle_id][field].extend(obs)
        self.build_scalars(anchor)
        self.build_drivers()
        self.build_vehicles()
        self.build_losses()
        self.build_ifta()
        self.build_derived()
        return f

    def link_mvrs(self, anchor):
        reports = defaultdict(list)
        for path, obs in self.prefixed("mvr_reports.").items():
            o = obs[0]
            rec = o.value
            tokens = set(_name_key(rec.get("name") or ""))
            driver_id, kind = self.match_driver(rec["license_number"], tokens)
            if driver_id is None:
                self.note("exception", f"MVR for licence ending {rec['license_number'][-4:]} ({rec.get('name')}) does not match a scheduled driver.", [o.evidence])
                continue
            reports[driver_id].append(o)
        self.current_mvr = {}
        for driver_id, obs in reports.items():
            obs.sort(key=lambda o: o.value.get("order_date") or date.min, reverse=True)
            current = obs[0]
            self.current_mvr[driver_id] = current
            for old in obs[1:]:
                self.note("finding", f"{current.value.get('name')}: older MVR dated {old.value.get('order_date')} retained as history"
                          f"{' (marked OLD MVR)' if old.value.get('marked_old') else ''}; current report dated {current.value.get('order_date')} is used.",
                          [old.evidence, current.evidence])
            rec = current.value
            ev = current.evidence
            if rec.get("dob"):
                self.drivers[driver_id]["dob"].append(Observation(path=f"drivers.{driver_id}.dob", value=rec["dob"], evidence=ev, note="MVR"))
            if rec.get("expires"):
                self.drivers[driver_id]["license_expiry"].append(Observation(path=f"drivers.{driver_id}.license_expiry", value=rec["expires"], evidence=ev, note="MVR"))

    def link_license_images(self):
        for path, obs in self.prefixed("license_images.").items():
            o = obs[0]
            rec = o.value
            driver_id, kind = self.match_driver(rec.get("license_number") or "", set(rec.get("name_tokens", [])))
            if driver_id is None:
                self.note("exception", f"Photographed licence on {self.source(o)} could not be linked to a scheduled driver by licence number and name.", [o.evidence])
                continue
            if kind == "ocr":
                self.note("finding", f"Licence photo on {self.source(o)} reads number {rec['license_number']}; it matches scheduled licence {driver_id} only after "
                          "OCR character normalisation (e.g. O/0). Treated as OCR uncertainty, not a licence-number conflict.", [o.evidence])
            for field, key in (("license_expiry", "expires"), ("dob", "dob")):
                if rec.get(key):
                    self.drivers[driver_id][field].append(Observation(path=f"drivers.{driver_id}.{field}", value=rec[key], evidence=o.evidence, note=o.note or "licence photo"))

    def build_scalars(self, anchor):
        f = self.facts
        handled = {"application_date"}
        f.application_date = anchor
        f.insured_name = self.decide("insured_name", self.by_path.get("insured_name", []), key=base_name, prefer_method="spreadsheet")
        for field in sorted(FACT_SCALARS - handled - {"insured_name", "operating_states", "prohibited_exposures", "interstate_general_freight", "automobile_hauler"}):
            obs = self.by_path.get(field, [])
            if obs:
                setattr(f, field, TypeAdapter(SubmissionFacts.model_fields[field].annotation).validate_python(self.decide(field, obs)))
        if f.fein is None and self.by_path.get("dot_number"):
            self.note("finding", f"DOT number {self.by_path['dot_number'][0].value} is present but is not a FEIN; FEIN remains missing.",
                      [o.evidence for o in self.by_path["dot_number"][:1]])

    def build_drivers(self):
        owner_flag = self.decide("owner_is_driver", self.by_path.get("owner_is_driver", []))
        for driver_id, fields in self.drivers.items():
            base = f"drivers.{driver_id}"
            names = fields.get("name", [])
            if not names:
                self.note("exception", f"Driver {driver_id} appears only in supporting documents, not on a schedule.")
                continue
            name = names[0].value
            dob = self.decide(base + ".dob", fields.get("dob", []))
            expiry = self.decide(base + ".license_expiry", fields.get("license_expiry", []))
            years = self.decide(base + ".cdl_years_us_canada", fields.get("cdl_years_us_canada", []))
            types = " ".join(str(o.value) for o in fields.get("driver_type", []))
            role = "unknown"
            if re.search(r"EXCLUDED", types):
                role = "excluded"
            elif re.search(r"OWNER", types):
                role = "active" if owner_flag is True else "unknown"
                if owner_flag is False:
                    self.note("finding", f"{name}: listed as OWNER on the driver schedule while the application answers 'Is owner a driver?' = No. "
                              "Confirm whether the owner is an active or excluded driver.", [o.evidence for o in fields.get("driver_type", [])[:1]] +
                              [o.evidence for o in self.by_path.get("owner_is_driver", [])[:1]])
            elif fields.get("hire_date"):
                role = "active"
            mvr = self.build_mvr(driver_id)
            evidence = [o.evidence for obs in fields.values() for o in obs]
            self.facts.drivers.append(Driver(driver_id=driver_id, name=name, dob=dob, license_expiry=expiry,
                                            role=role, cdl_years_us_canada=years, mvr=mvr, evidence=evidence))

    def build_mvr(self, driver_id) -> MVR | None:
        current = self.current_mvr.get(driver_id)
        if not current:
            return None
        rec, ev = current.value, current.evidence
        anchor = self.facts.application_date
        licenses = rec.get("licenses", [])
        valid_any = any(l["status"] == "VALID" for l in licenses) if licenses else (rec.get("status") == "VALID" or None)
        valid_cdl = any(l["status"] == "VALID" and l["type"] == "COMMERCIAL" for l in licenses) if licenses else None
        events, p12, p36 = [], 0, 0
        for e in rec.get("events", []):
            occurred = e["occurred_on"]
            events.append(DrivingEvent(kind=e["kind"], occurred_on=occurred, mph_over=e["mph_over"],
                                       evidence=[ev.model_copy(update={"excerpt": e["excerpt"]})]))
            if anchor and occurred and occurred <= anchor:
                p36 += e["points"] if occurred >= years_before(anchor, 3) else 0
                p12 += e["points"] if occurred >= years_before(anchor, 1) else 0
        return MVR(report_date=rec.get("order_date"), valid_us_license=valid_any, valid_cdl=valid_cdl,
                   points_12_months=p12 if anchor else None, points_3_years=p36 if anchor else None, events=events, evidence=[ev])

    def build_vehicles(self):
        for vehicle_id, fields in self.vehicles.items():
            if not fields.get("vin"):
                for o in fields.get("make", [])[:1]:
                    claim = next((c[0].value for c in self.prefixed("claims.").values() if c[0].value.get("vin") == vehicle_id), {})
                    self.note("finding", f"Loss-run claim {claim.get('claim_number', '')} involves VIN {vehicle_id} ({claim.get('vehicle_year', '')} {o.value}) "
                              f"which is not on the current vehicle schedule (unreported unit: {claim.get('unreported_unit', '?')}).", [o.evidence])
                continue
            base = f"vehicles.{vehicle_id}"
            v = Vehicle(vehicle_id=vehicle_id, vin=self.decide(base + ".vin", fields["vin"]))
            for field in ("kind", "year", "make", "cost_new", "stated_value"):
                value = self.decide(f"{base}.{field}", fields.get(field, []))
                if value is not None:
                    setattr(v, field, TypeAdapter(Vehicle.model_fields[field].annotation).validate_python(value))
            v.evidence = [o.evidence for obs in fields.values() for o in obs]
            self.facts.vehicles.append(v)

    def build_losses(self):
        f = self.facts
        for path, obs in self.prefixed("loss_runs.").items():
            rec = obs[0].value
            f.loss_runs.append(LossRun(coverage=rec.get("coverage", "unknown"), period_start=rec.get("period_start"), period_end=rec.get("period_end"),
                                       valuation_date=rec.get("valuation_date"), paid_only=rec.get("paid_only", False), evidence=[o.evidence for o in obs]))
        scheduled = {_name_key(d.name) for d in f.drivers}
        for path, obs in self.prefixed("claims.").items():
            claim = obs[0].value
            if claim.get("driver") and _name_key(claim["driver"]) not in scheduled:
                self.note("finding", f"Claim {claim['claim_number']} driver {claim['driver']} is not on the driver schedule "
                          f"(loss run driver status: {claim.get('driver_status')}).", [obs[0].evidence])
        units = len([v for v in f.vehicles if v.kind != "trailer"])
        for path, obs in sorted(self.prefixed("prior_terms.").items()):
            rec = obs[0].value
            if not (rec.get("start") and rec.get("end")) or rec["start"] > rec["end"]:
                self.note("exception", f"Prior policy row could not be read as a date range: {obs[0].evidence.excerpt}", [obs[0].evidence])
                continue
            runs = [r for r in f.loss_runs if r.coverage == "auto_liability" and r.period_start == rec["start"] and r.period_end == rec["end"]]
            f.prior_terms.append(PriorTerm(start=rec["start"], end=rec["end"], coverage="auto_liability", confirmed=bool(runs),
                                           evidence=[o.evidence for o in obs] + [e for r in runs for e in r.evidence]))
            if rec.get("units_insured") is not None and units and rec["units_insured"] != units:
                self.note("finding", f"Prior term {rec['start']} to {rec['end']} lists {rec['units_insured']} insured units; current schedule has {units} "
                          "power units. Historical counts are a follow-up question, not a same-date conflict.", [obs[0].evidence])
        terms = sorted(f.prior_terms, key=lambda t: t.start)
        for a, b in zip(terms, terms[1:]):
            if (b.start - a.end).days > 30:
                self.note("finding", f"Listed prior terms leave a {(b.start - a.end).days}-day documentary gap between {a.end} and {b.start}; "
                          "potential lapse needing explanation (not proof of an uninsured interval).", a.evidence[:1] + b.evidence[:1])

    def build_ifta(self):
        quarters: dict[str, dict] = {}
        for path, obs in self.prefixed("ifta_quarters.").items():
            self.facts.evidence.setdefault(path, []).extend(o.evidence for o in obs)
            _, key, kind = path.split(".", 2)
            q = quarters.setdefault(key, {"states": set(), "evidence": [], "docs": set()})
            q["evidence"].extend(o.evidence for o in obs)
            if kind == "period":
                q["docs"].update(o.evidence.document_id for o in obs)
            elif kind.startswith("miles."):
                q["states"].add(kind.split(".", 1)[1])
        for key, q in sorted(quarters.items()):
            year, quarter = int(key[:4]), int(key[-1])
            if len(q["docs"]) > 1:
                self.note("finding", f"IFTA {key} was supplied in {len(q['docs'])} different files; jurisdictions are merged and both copies retained.")
            self.facts.ifta_quarters.append(IFTAQuarter(year=year, quarter=quarter, states=sorted(q["states"]), evidence=q["evidence"]))

    def build_derived(self):
        f = self.facts
        commodities = self.by_path.get("commodities", [])
        com_text = " ".join(str(o.value.get("commodity", "")) for o in commodities)
        if commodities:
            hauler = bool(re.search(r"\bauto|vehicle|car hauler", com_text, re.I))
            covered = max(sum(o.value.get("percent", 0) for o in commodities if o.evidence.document_id == d)
                          for d in {o.evidence.document_id for o in commodities})
            f.automobile_hauler = True if hauler else (False if covered >= 95 else None)
            f.evidence["automobile_hauler"] = [o.evidence for o in commodities]
        declared = {cat: self.decide(f"declarations.{cat}", self.by_path.get(f"declarations.{cat}", [])) for cat in PROHIBITED}
        hits = [cat for cat, value in declared.items() if value is True]
        hits += [cat for cat, rx in PROHIBITED_WORDS.items() if re.search(rx, com_text, re.I) and cat not in hits]
        f.prohibited_exposures = hits if hits else ([] if all(v is False for v in declared.values()) else None)
        f.evidence["prohibited_exposures"] = [o.evidence for cat in PROHIBITED for o in self.by_path.get(f"declarations.{cat}", [])] + [o.evidence for o in commodities]
        if f.prohibited_exposures is None:
            missing = [c.replace("_", " ") for c, v in declared.items() if v is None]
            self.note("finding", "No explicit declaration found for: " + ", ".join(missing) + ". Prohibited-exposure screen is incomplete.")
        units = [v for v in f.vehicles if v.kind != "trailer"]
        semis = bool(units) and all(v.kind == "tractor" for v in units)
        general = bool(commodities) and not re.search(SPECIALIZED, com_text, re.I)
        interstate = any(len(q.states) >= 2 for q in f.ifta_quarters) or any(re.search(r"48 states|all states|nationwide", str(o.value), re.I)
                                                                             for o in self.by_path.get("territory_statements", []))
        for_hire = any(re.search(r"hire", str(o.value), re.I) for k in ("operation_type", "operation_description") for o in self.by_path.get(k, []))
        if semis and general and interstate and for_hire:
            f.interstate_general_freight = True
            f.evidence["interstate_general_freight"] = ([e for v in units for e in v.evidence[:1]] + [o.evidence for o in commodities[:2]] +
                                                        [o.evidence for k in ("operation_type", "operation_description", "territory_statements") for o in self.by_path.get(k, [])[:1]])
        for o in self.by_path.get("territory_statements", []):
            f.evidence.setdefault("operating_states", []).append(o.evidence)
        if self.by_path.get("territory_statements"):
            self.note("finding", "Territory statements (" + "; ".join(sorted({str(o.value)[:60] for o in self.by_path["territory_statements"]})) +
                      ") are not a verified state schedule; operating states remain unconfirmed apart from IFTA mileage rows.",
                      [o.evidence for o in self.by_path["territory_statements"]])


def assemble(submission_id: str, documents: list[Document], extraction: Extraction) -> tuple[SubmissionFacts, list[ReviewNote]]:
    a = Assembler(submission_id, documents, extraction)
    return a.build(), a.notes


def build_facts(submission_id: str, documents: list[Document], extraction: Extraction) -> SubmissionFacts:
    return assemble(submission_id, documents, extraction)[0]


# ----- paths, corrections, reconciliation -----
def _entity(facts: SubmissionFacts, kind: str, key: str):
    if kind == "drivers":
        return next((d for d in facts.drivers if d.driver_id == key), None)
    if kind == "vehicles":
        return next((v for v in facts.vehicles if v.vehicle_id == key), None)
    if kind == "ifta_quarters":
        return next((q for q in facts.ifta_quarters if f"{q.year}Q{q.quarter}" == key), None)
    return None


def set_path(facts: SubmissionFacts, path: str, value) -> bool:
    """Set a structured fact by stable path, validating its type. False if the path is not a fact field."""
    parts = path.split(".")
    if len(parts) == 1 and parts[0] in FACT_SCALARS:
        if parts[0] in {"operating_states", "prohibited_exposures"} and isinstance(value, str):
            value = [s.strip().upper() if parts[0] == "operating_states" else s.strip() for s in value.split(",") if s.strip()]
        setattr(facts, parts[0], TypeAdapter(SubmissionFacts.model_fields[parts[0]].annotation).validate_python(value))
        return True
    if len(parts) == 3:
        entity = _entity(facts, parts[0], parts[1])
        if entity is None:
            return False
        if parts[0] == "ifta_quarters" and parts[2] == "states":
            states = [s.strip().upper() for s in (value.split(",") if isinstance(value, str) else value or []) if s.strip()]
            entity.states = TypeAdapter(list[str]).validate_python(sorted(set(states)))
            return True
        if parts[0] == "ifta_quarters":
            return False  # year/quarter form the stable identity, not an editable fact
        protected = {"driver_id", "vehicle_id", "evidence", "mvr", "events"}
        if parts[2] in type(entity).model_fields and parts[2] not in protected:
            setattr(entity, parts[2], TypeAdapter(type(entity).model_fields[parts[2]].annotation).validate_python(value))
            return True
    return False


def correctable_paths(facts: SubmissionFacts) -> list[str]:
    paths = sorted(FACT_SCALARS)
    for d in facts.drivers:
        paths += [f"drivers.{d.driver_id}.{k}" for k in ("dob", "license_expiry", "role", "cdl_years_us_canada", "dot_medical_acceptable")]
    for v in facts.vehicles:
        paths += [f"vehicles.{v.vehicle_id}.{k}" for k in ("kind", "year", "make", "vin", "stated_value")]
    paths += [f"ifta_quarters.{q.year}Q{q.quarter}.states" for q in facts.ifta_quarters]
    return sorted(set(paths) | {c.path for c in facts.conflicts})


def apply_corrections(facts: SubmissionFacts, corrections: list[Correction]) -> SubmissionFacts:
    """Reviewer edits change the structured facts; original observations are stored separately and untouched."""
    facts = facts.model_copy(deep=True)
    for c in sorted(corrections, key=lambda c: c.created_at):
        evidence = Evidence(document_id="human-review", location=f"correction {c.correction_id}",
                            excerpt=f"{c.reviewer} at {c.created_at.isoformat(timespec='seconds')}: {c.reason}"[:300], method="human", confidence="high")
        matched = [x for x in facts.conflicts if x.path == c.path]
        if matched and c.value is None:
            raise ValueError("Resolve a conflict with a concrete verified value; clearing it does not resolve the disagreement")
        changed = set_path(facts, c.path, c.value)
        if not changed:
            raise ValueError(f"Not a correctable fact path: {c.path}")
        parts = c.path.split(".")
        entity = _entity(facts, parts[0], parts[1]) if len(parts) == 3 else None
        canonical = getattr(entity, parts[2]) if entity is not None else getattr(facts, c.path)
        for x in matched:
            x.resolved, x.resolution = True, canonical
        facts.evidence.setdefault(c.path, []).append(evidence)
        if entity is not None:
            entity.evidence.append(evidence)
    # TypeAdapter(annotation) alone does not apply a model field's ge/le constraints.
    return SubmissionFacts.model_validate(facts.model_dump(mode="python"))


def reconcile_submission(facts: SubmissionFacts) -> SubmissionFacts:
    """Enforce conflict invariants: resolved conflicts carry their resolution; unresolved scalars stay None."""
    facts = facts.model_copy(deep=True)
    seen, kept = set(), []
    for c in facts.conflicts:
        key = (c.path, c.description)
        if key in seen:
            continue
        seen.add(key)
        kept.append(c)
        try:
            set_path(facts, c.path, c.resolution if c.resolved else None)
        except Exception:  # non-nullable field: keep the value, the open conflict still forces review
            pass
    facts.conflicts = kept
    return facts


REQUIRED = [("insured_name", "Applicant name"), ("application_date", "Application date"), ("requested_effective_date", "Requested effective date"),
            ("fein", "FEIN / SSN"), ("mc_number", "MC / docket number"), ("garaging_state", "Garaging state"), ("operating_states", "Verified operating states"),
            ("proposed_premium", "Proposed premium"), ("prohibited_exposures", "Complete prohibited-exposure declarations"),
            ("mexico_border_within_50_miles", "Distance from USA/Mexico border"), ("serious_safer_violation", "SAFER status")]


def missing_information(facts: SubmissionFacts) -> list[dict]:
    out = [{"path": p, "item": label} for p, label in REQUIRED if getattr(facts, p) in (None, "")]
    for v in facts.vehicles:
        for field in ("year", "make", "vin", "stated_value"):
            if getattr(v, field) in (None, ""):
                out.append({"path": f"vehicles.{v.vehicle_id}.{field}", "item": f"Vehicle {v.vehicle_id}: {field.replace('_', ' ')}"})
        if v.vin and len(v.vin) != 17:
            out.append({"path": f"vehicles.{v.vehicle_id}.vin", "item": f"Vehicle {v.vehicle_id}: complete 17-character VIN (has {len(v.vin)})"})
    for d in facts.drivers:
        if d.role == "excluded":
            continue
        for field, label in (("dob", "date of birth"), ("cdl_years_us_canada", "CDL years"), ("mvr", "current MVR")):
            if getattr(d, field) is None:
                out.append({"path": f"drivers.{d.driver_id}.{field}", "item": f"{d.name}: {label}"})
    return out
