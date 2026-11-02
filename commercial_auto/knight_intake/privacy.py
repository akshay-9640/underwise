"""Minimise known identifiers in advisory AI input, including evidence excerpts.

This is not a general DLP system. Full source images/text can still be necessary
for explicitly requested extraction or transcription; this helper is for analysis.
"""
from datetime import date, datetime
import re


def minimize_analysis(payload, catalogue, facts, extraction):
    replacements = {}

    def identifier(value, label):
        compact = re.sub(r"[^A-Z0-9]", "", str(value).upper())
        if len(compact) >= 5:
            pattern = r"(?<![A-Z0-9])" + r"[\s-]*".join(re.escape(c) for c in compact) + r"(?![A-Z0-9])"
            replacements[pattern] = label

    def birthday(value):
        if isinstance(value, datetime): value = value.date()
        if isinstance(value, str):
            try: value = date.fromisoformat(value)
            except ValueError: return
        if not isinstance(value, date): return
        variants = {value.isoformat(), f"{value.month}/{value.day}/{value.year}",
                    f"{value.month}/{value.day}/{value.year % 100:02}"}
        variants.update(value.strftime(fmt) for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y"))
        for text in variants:
            replacements[r"(?<!\d)" + re.escape(text) + r"(?!\d)"] = "[DOB redacted]"

    for d in facts.drivers:
        identifier(d.driver_id, f"[licence ending {d.driver_id[-4:]}]")
        birthday(d.dob)
    if facts.fein: identifier(facts.fein, "[tax identifier redacted]")
    for o in extraction.observations:
        if o.path.endswith(".dob"): birthday(o.value)
        if o.path.endswith(".license_number"): identifier(o.value, "[licence redacted]")
        if o.path == "fein": identifier(o.value, "[tax identifier redacted]")
        if isinstance(o.value, dict):
            birthday(o.value.get("dob"))
            if o.value.get("license_number"): identifier(o.value["license_number"], "[licence redacted]")

    patterns = [(re.compile(pattern, re.I), replacement) for pattern, replacement in replacements.items()]
    def scrub(value):
        if isinstance(value, (date, datetime)): value = value.isoformat()
        if isinstance(value, str):
            for pattern, replacement in patterns: value = pattern.sub(lambda _: replacement, value)
            return value
        if isinstance(value, dict): return {scrub(k): scrub(v) for k,v in value.items()}
        if isinstance(value, list): return [scrub(v) for v in value]
        return value
    return scrub(payload), scrub(catalogue)


def protected_analysis(payload, catalogue, facts):
    """Allowlist-only outbound view: no names, IDs, filenames, excerpts or free text.

    Pseudonymization reduces exposure; operational facts still go to the provider.
    The source-ID mapping and full evidence stay inside the encrypted local store.
    """
    from .rules import CONFIG, expected_ifta_quarters
    from .ai_context import analysis_inventory
    drivers = {d.driver_id: f"Driver {i:02}" for i,d in enumerate(facts.drivers, 1)}
    vehicles = {v.vehicle_id: f"Vehicle {i:02}" for i,v in enumerate(facts.vehicles, 1)}
    document_refs = {d.filename: (f"Document {i:02}", d.document_type) for i,d in enumerate(facts.documents, 1)}
    known_fields = set(type(facts).model_fields) | {"dob", "license_expiry", "make", "vin", "stated_value", "kind", "year", "states"}

    def field(path):
        parts = path.split(".")
        root = parts[0] if parts[0] in known_fields else "field"
        entity = next((drivers[p] if p in drivers else vehicles[p] for p in parts[1:] if p in drivers or p in vehicles), None)
        suffix = parts[-1] if parts[-1] in known_fields else "value"
        return ".".join([root] + ([entity] if entity else []) + ([suffix] if len(parts)>1 else []))

    def numeric(value):
        return value if type(value) in (int, float, bool) else None

    def states(values):
        valid = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
        return [v for v in (values or []) if v in valid]

    safe_catalogue = {}
    for eid, item in catalogue.items():
        alias, kind = document_refs.get(item.get("document"), ("Reference document", "unknown"))
        location = item.get("location", "")
        # Parse the location grammar instead of searching arbitrary source labels:
        # a private sheet name such as D987654321 must never become a "cell".
        pages = []
        if re.fullmatch(r"page [1-9]\d{0,3}(?:, page [1-9]\d{0,3})*", location):
            pages = location.split(", ")
        cells = []
        if "!" in location:
            candidate = location.rsplit("!", 1)[1]
            match = re.fullmatch(r"([A-Z]{1,3})([1-9]\d{0,6})", candidate)
            if match:
                column = 0
                for char in match[1]:
                    column = column * 26 + ord(char) - ord("A") + 1
                if column <= 16384 and int(match[2]) <= 1048576:
                    cells = [candidate]
        safe_catalogue[eid] = {"document":alias, "document_type":kind,
                               "location":", ".join(pages or cells) or "source location retained locally",
                               "excerpt":"Source excerpt retained locally; not sent to AI",
                               "method":item.get("method") if item.get("method") in {"pdf_text","spreadsheet","ocr","human","llm"} else "unknown",
                               "confidence":item.get("confidence") if item.get("confidence") in {"high","medium","low"} else "low"}
    refs = lambda evidence: [eid for eid in evidence if eid in safe_catalogue]
    allow_scalars = {"interstate_general_freight", "new_venture", "new_venture_experience_documented", "texas_north_i10",
                     "mexico_border_within_50_miles", "serious_safer_violation", "automobile_hauler", "physical_damage_requested",
                     "auto_liability_deductible", "proposed_premium"}
    app = {k:numeric(getattr(facts,k)) for k in allow_scalars}
    app.update(applicant_ref="Applicant 01", fein_present=bool(facts.fein), mc_number_present=bool(facts.mc_number),
               application_date=str(facts.application_date) if facts.application_date else None,
               requested_effective_date=str(facts.requested_effective_date) if facts.requested_effective_date else None,
               garaging_state=next(iter(states([facts.garaging_state])),None),
               operating_states=states(facts.operating_states) if facts.operating_states is not None else None,
               prohibited_exposure_declarations_complete=facts.prohibited_exposures is not None)
    safe_drivers=[]
    for d,original in zip(facts.drivers,payload["drivers"]):
        mvr = d.mvr
        safe_drivers.append({"driver_ref":drivers[d.driver_id], "age_at_application":original["age_at_application"],
            "role":d.role, "cdl_years":d.cdl_years_us_canada, "license_expiry":str(d.license_expiry) if d.license_expiry else None,
            "evidence":refs(original["evidence"]), "mvr": None if not mvr else {
                "report_date":str(mvr.report_date) if mvr.report_date else None, "valid_license":mvr.valid_us_license,
                "valid_cdl":mvr.valid_cdl,"points_12m":mvr.points_12_months,"points_3y":mvr.points_3_years,
                "events":[{"kind":e.kind,"date":str(e.occurred_on) if e.occurred_on else None,"mph_over":e.mph_over} for e in mvr.events]}})
    inventory=analysis_inventory(facts)
    inventory["vehicle_field_states"]=[{**v,"vin":f"Vehicle {i:02}"} for i,v in enumerate(inventory["vehicle_field_states"],1)]
    for v in inventory["vehicle_field_states"]:
        v["make"] = "Recorded make" if v["make"] else None
    inventory["unresolved_conflict_paths"]=[field(p) for p in inventory["unresolved_conflict_paths"]]
    actual={(q.year,q.quarter) for q in facts.ifta_quarters}
    expected=expected_ifta_quarters(facts.application_date) if facts.application_date else []
    safe = {"privacy_profile":"pseudonymized-v1", "applicant":app, "drivers":safe_drivers,
        "vehicles":[{"vehicle_ref":vehicles[v.vehicle_id],"kind":v.kind,"year":v.year,"vin_length":len(v.vin or ""),
                     "make_present":bool(v.make),"stated_value":v.stated_value,"cost_new":v.cost_new,
                     "evidence":refs(original["evidence"])} for v,original in zip(facts.vehicles,payload["vehicles"])],
        "conflicts":[{"field":field(c.path),"resolved":c.resolved,
                      "alternatives":[{"alternative_ref":i+1,"evidence":refs(original["alternatives"][i]["evidence"])} for i,_ in enumerate(c.alternatives)]}
                     for c,original in zip(facts.conflicts,payload["conflicts"])],
        "loss_runs":[r.model_dump(mode="json",exclude={"evidence"}) for r in facts.loss_runs],
        "prior_terms":[t.model_dump(mode="json",exclude={"evidence"}) for t in facts.prior_terms],
        "ifta_quarters":[{"year":q.year,"quarter":q.quarter,"states_with_positive_miles":states(q.states)} for q in facts.ifta_quarters],
        "claims":[{"claim_ref":f"Claim {i:02}", **{k:numeric(c.get(k)) for k in ("incurred","bi_outstanding","paid","reserve")}}
                  for i,c in enumerate(payload.get("claims",[]),1)],
        "missing_fields":[field(m) for m in payload.get("missing_paths",[])],
        "rules":{"outcome":payload["rules"]["outcome"],"provisional_route":payload["rules"]["provisional_route"],
                 "results":[{"rule_id":r["rule_id"],"status":r["status"],"check":CONFIG["rules"].get(r["rule_id"],"Guideline check")} for r in payload["rules"]["results"]]},
        "validated_inventory":inventory, "guideline_context":{**CONFIG,"required_ifta_quarters":4},
        "missing_ifta_quarters":[f"{y}Q{q}" for y,q in expected if (y,q) not in actual]}
    return safe,safe_catalogue
