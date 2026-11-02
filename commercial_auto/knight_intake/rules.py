"""Deterministic routing only. Business authority: supplied mock guideline.

Thresholds and rule identities are versioned in JSON; predicates live here.
No free-text AI recommendation is an input. Missing evidence never implies pass.
"""
from calendar import monthrange
from datetime import date, timedelta
from hashlib import sha256
from importlib.resources import files
import json
from .models import Decision, Evidence, RuleResult, SubmissionFacts

CONFIG = json.loads(files("knight_intake").joinpath("guideline.v2.json").read_text())


def years_before(day: date, years: int) -> date:
    return day.replace(year=day.year-years, day=min(day.day, monthrange(day.year-years, day.month)[1]))


def expected_ifta_quarters(anchor: date) -> list[tuple[int, int]]:
    # A quarter must have ended BEFORE the application date.
    index = anchor.year * 4 + (anchor.month-1)//3 - 1
    return [((index-i)//4, (index-i)%4+1) for i in range(4)]


def evaluate(facts: SubmissionFacts) -> Decision:
    c = CONFIG
    results: list[RuleResult] = []
    anchor = facts.application_date
    unresolved = [x for x in facts.conflicts if not x.resolved]

    def emit(rule: str, status: str, reason: str, paths: list[str], evidence: list[Evidence] | None = None):
        refs = list(evidence or [])
        for key, values in facts.evidence.items():
            if any(key == p or key.startswith(p+'.') for p in paths): refs.extend(values)
        conflicts = [x for x in unresolved if any(x.path == p or x.path.startswith(p+'.') or p.startswith(x.path+'.') for p in paths)]
        if status == "decline" and conflicts:
            status, reason = "refer", reason + " Conflicting evidence must be resolved before this decline can be established."
        if status == "decline" and not any(e.confidence != "low" and e.method != "llm" for e in refs):
            status, reason = "refer", reason + " Verify source evidence before treating this as a confirmed decline."
        results.append(RuleResult(rule_id=rule, status=status, reason=reason, affected_fields=paths, evidence=refs))

    def check(rule, problems, paths, evidence=None):
        emit(rule, "refer" if problems else "pass", "; ".join(problems) if problems else c["rules"][rule]+": no flag found in supplied facts.", paths, evidence)

    # Input exceptions and conflicts never disappear behind an otherwise valid schedule.
    problems = [f"{d.filename}: {d.status}" for d in facts.documents if d.status != "ready" or d.document_type == "unclassifiable"]
    if not facts.documents: problems.append("No document inventory supplied")
    check("R01", problems, ["documents"])
    check("R02", [x.description for x in unresolved], ["conflicts"], [e for x in unresolved for a in x.alternatives for e in a.evidence])
    check("R03", [label+" is missing" for key, label in [("insured_name","Applicant name"),("application_date","Application date"),("fein","FEIN/SSN"),("mc_number","MC/Docket number")] if getattr(facts,key) is None or getattr(facts,key) == ""], ["insured_name","application_date","fein","mc_number"])

    disallowed = {"straight_truck","tow_truck","dump_truck","concrete_mixer","concrete_pumper","crane","mobile_equipment"}
    for v in facts.vehicles:
        if v.kind in disallowed:
            emit("R04","decline",f"{v.vehicle_id}: {v.kind} is not eligible.",["vehicles"],v.evidence)
    appetite = []
    if facts.interstate_general_freight is not True: appetite.append("Confirm semi-truck general-freight interstate operations")
    if any(v.kind in {"box_truck","transit_van"} for v in facts.vehicles): appetite.append("Box truck / transit van appetite conflicts with straight-truck exclusion; underwriter clarification required")
    if any(v.kind == "unknown" for v in facts.vehicles): appetite.append("Confirm equipment types before routing")
    check("R04",appetite,["interstate_general_freight","vehicles"])

    states = set(facts.operating_states or [])
    if facts.garaging_state: states.add(facts.garaging_state)
    states.update(s for q in facts.ifta_quarters for s in q.states)
    territory = []
    if facts.garaging_state is None: territory.append("Garaging state is not established; mailing state is insufficient")
    if facts.operating_states is None: territory.append("Complete operating territory is not established")
    if any(s != s.upper() or len(s) != 2 for s in states): territory.append("Normalize and verify state codes; broad '48 states' is not a verified state schedule")
    forbidden = sorted(s for s in states if len(s)==2 and s.isupper() and s not in c["allowed_states"]+c["selective_states"])
    for state in forbidden:
        # Evaluate each state's own evidence. Confirming one quarter/state must not
        # promote other low-confidence OCR jurisdictions into verified declines.
        state_refs = []
        state_paths = []
        if facts.garaging_state == state: state_paths.append("garaging_state")
        if state in (facts.operating_states or []): state_paths.append("operating_states")
        for q in facts.ifta_quarters:
            if state not in q.states: continue
            quarter = f"ifta_quarters.{q.year}Q{q.quarter}"
            confirmed = facts.evidence.get(quarter + ".states", [])
            mileage = facts.evidence.get(quarter + f".miles.{state}", [])
            state_refs.extend(confirmed or mileage or q.evidence)
            state_paths.append(quarter + ".states")
        emit("R05","decline","Documented operations in non-listed state: "+state,state_paths,state_refs)
    if "IL" in states: territory.append("Illinois operations require selective underwriter review; scope of IL exception needs confirmation")
    if "TX" in states:
        if facts.texas_north_i10 is False: emit("R05","decline","Texas operations are not restricted north of I-10.",["texas_north_i10"])
        elif facts.texas_north_i10 is None: territory.append("Confirm Texas operations are north of I-10")
    check("R05",territory,["garaging_state","operating_states","texas_north_i10","ifta_quarters"])

    known_prohibited = {"hazardous_materials","lithium_batteries","towing_recovery","intermodal_container","waste_disposal"}
    exposures = []
    if facts.prohibited_exposures is None: exposures.append("Prohibited-exposure declarations are incomplete")
    for exposure in facts.prohibited_exposures or []:
        if exposure in known_prohibited: emit("R06","decline",f"Prohibited exposure: {exposure}",["prohibited_exposures"])
        else: exposures.append(f"Unrecognized exposure flag requires review: {exposure}")
    if facts.mexico_border_within_50_miles is True: emit("R06","decline","Operations within 50 miles of USA/Mexico border.",["mexico_border_within_50_miles"])
    elif facts.mexico_border_within_50_miles is None: exposures.append("Confirm no operations within 50 miles of USA/Mexico border")
    if facts.serious_safer_violation is not False: exposures.append("SAFER status / definition of 'serious' requires underwriter verification")
    check("R06",exposures,["prohibited_exposures","mexico_border_within_50_miles","serious_safer_violation"])

    if not facts.drivers: emit("R07","refer","Driver schedule is missing.",["drivers"])
    for d in facts.drivers:
        if d.role == "excluded": continue
        paths = [f"drivers.{d.driver_id}"]
        issues = []
        refs = d.evidence + (d.mvr.evidence if d.mvr else [])
        if d.role == "unknown": issues.append("Confirm whether listed person is an active driver or excluded owner")
        if anchor is None or d.dob is None: issues.append("Application date / birthdate unavailable for age check")
        else:
            age = anchor.year-d.dob.year-((anchor.month,anchor.day)<(d.dob.month,d.dob.day))
            if age < c["minimum_age"]: issues.append(f"Age {age}: minimum is {c['minimum_age']}")
            if age >= c["medical_age"] and d.dot_medical_acceptable is not True: issues.append("Age 65+: acceptable DOT medical report required")
        if d.cdl_years_us_canada is None or d.cdl_years_us_canada < c["minimum_cdl_years"]: issues.append("Two years US/Canada CDL experience is not established")
        if anchor and d.license_expiry and d.license_expiry < anchor:
            issues.append("Licence expiry is before the application date; valid licence/CDL must be confirmed")
        m = d.mvr
        if not m: issues.append("MVR is missing")
        else:
            if m.valid_us_license is not True or m.valid_cdl is not True: issues.append("Valid US license and CDL are not established")
            if not anchor or not m.report_date: issues.append("MVR freshness cannot be determined")
            elif not 0 <= (anchor-m.report_date).days <= c["mvr_days"]: issues.append("MVR is future-dated or more than 90 days before application")
        check("R07",[d.name+": "+s for s in issues],paths,refs)
        if not m: continue
        points = []
        if m.points_12_months is None or m.points_3_years is None: points.append("Application-anchored 12-month / 3-year point totals need verification")
        if m.points_12_months is not None and m.points_12_months > c["maximum_points_12_months"]: points.append("More than 4 points in 12 months")
        if m.points_3_years is not None and m.points_3_years > c["maximum_points_3_years"]: points.append("More than 6 points in 3 years")
        for event in m.events:
            if event.occurred_on and anchor and event.occurred_on > anchor:
                points.append("Future-dated driving event requires verification")
                continue
            unacceptable = event.kind in {"vehicular_homicide","vehicular_assault","negligent_driving","reckless_driving","hit_and_run","fleeing","vehicle_felony","school_bus"}
            if event.kind in {"dui","dwi"}:
                if anchor is None or event.occurred_on is None: points.append("DUI/DWI date unavailable for five-year lookback")
                else: unacceptable = years_before(anchor,c["dui_lookback_years"]) <= event.occurred_on <= anchor
            if event.kind == "speeding":
                if event.mph_over is None: points.append("Speeding delta is unknown; absolute speed does not establish mph over limit")
                else: unacceptable = event.mph_over > c["speeding_mph_over_exclusive"]
            if unacceptable: emit("R08","decline",d.name+": unacceptable driver history: "+event.kind,paths,event.evidence)
        check("R08",[d.name+": "+s for s in points],paths,refs)

    vehicle_issues = []
    if not facts.vehicles: vehicle_issues.append("Vehicle schedule is missing")
    for v in facts.vehicles:
        missing = [label for label in ["year","make","vin","stated_value"] if getattr(v,label) is None or getattr(v,label) == ""]
        if missing: vehicle_issues.append(v.vehicle_id+": missing "+", ".join(missing))
        if v.vin and (len(v.vin.strip()) != 17 or not v.vin.strip().isalnum()): vehicle_issues.append(v.vehicle_id+": VIN must contain 17 letters/digits")
    vins = [v.vin.strip().upper() for v in facts.vehicles if v.vin]
    if len(vins) != len(set(vins)): vehicle_issues.append("Duplicate VINs require reconciliation before counting power units")
    check("R09",vehicle_issues,["vehicles"],[e for v in facts.vehicles for e in v.evidence])

    losses = []
    if not facts.loss_runs: losses.append("Loss runs are missing")
    for run in facts.loss_runs:
        if not anchor or not run.valuation_date: losses.append("Loss valuation date is not established")
        elif not 0 <= (anchor-run.valuation_date).days <= c["loss_run_days"]: losses.append("Loss run is future-dated or valued more than 60 days before application")
        if run.paid_only: losses.append("No-paid-loss letter does not establish outstanding reserves / total incurred")
        if not run.period_start or not run.period_end: losses.append("Loss-run policy term is incomplete")
    # Anchor expiring term on requested inception; do not substitute number of files for years.
    expiry = facts.requested_effective_date
    if expiry is None: losses.append("Requested inception unavailable to establish expiring and three prior loss years")
    else:
        al_runs = [r for r in facts.loss_runs if r.coverage == "auto_liability" and r.period_start and r.period_end]
        for i in range(c["loss_terms"]):
            start,end = years_before(expiry,i+1),years_before(expiry,i)
            if not any(r.period_start <= start and r.period_end >= end for r in al_runs): losses.append(f"Auto liability loss history missing for {start} to {end}")
    def period_covered(coverage, start, end):
        cursor = start
        runs = sorted([r for r in facts.loss_runs if r.coverage == coverage and r.period_start and r.period_end], key=lambda r:r.period_start)
        for run in runs:
            if run.period_start > cursor: break
            cursor = max(cursor, run.period_end)
        return cursor >= end

    # Every prior term asserted on the application / quote needs corresponding evidence.
    for term in facts.prior_terms:
        if not period_covered(term.coverage, term.start, term.end): losses.append(f"Loss history missing for listed {term.coverage} term {term.start} to {term.end}")
    check("R10",sorted(set(losses)),["loss_runs","prior_terms","requested_effective_date"],[e for r in facts.loss_runs for e in r.evidence])

    ifta = []
    if not anchor: ifta.append("Application date unavailable for IFTA quarter check")
    else:
        supplied = {(q.year,q.quarter) for q in facts.ifta_quarters}
        for y,q in expected_ifta_quarters(anchor):
            if (y,q) not in supplied: ifta.append(f"Missing IFTA {y} Q{q}")
    check("R11",ifta,["ifta_quarters"],[e for q in facts.ifta_quarters for e in q.evidence])

    prior = []
    if not anchor: prior.append("Application date unavailable for prior insurance window")
    else:
        cursor = years_before(anchor,c["prior_years"])
        terms = sorted([t for t in facts.prior_terms if t.coverage == "auto_liability" and t.confirmed and t.start <= t.end],key=lambda t:t.start)
        gaps = []
        for term in terms:
            if term.end <= cursor or term.start >= anchor: continue
            if term.start > cursor: gaps.append((term.start-cursor).days)
            cursor = max(cursor,min(term.end,anchor))
        if cursor < anchor: gaps.append((anchor-cursor).days)
        if gaps:
            prior.append("Three years of continuous auto liability coverage is not verified")
            if max(gaps) > c["maximum_unexplained_gap_days"]:
                prior.append("Coverage gap exceeds 30 days: "+("written explanation needs underwriter acceptance" if facts.lapse_explanation else "written explanation required before quoting"))
    check("R12",prior,["prior_terms","lapse_explanation"],[e for t in facts.prior_terms for e in t.evidence])

    coverage = []
    if facts.physical_damage_requested is not False: coverage.append("Physical damage request is present or unconfirmed; program does not offer it")
    if facts.auto_liability_deductible is None or facts.auto_liability_deductible != 0: coverage.append("Confirm no auto liability deductible (cargo deductible is a separate field)")
    check("R13",coverage,["physical_damage_requested","auto_liability_deductible"])

    units = [v for v in facts.vehicles if v.kind != "trailer"]
    unique = len(vins) == len(set(vins))
    count = len(units)
    selective = []
    if facts.automobile_hauler is not False: selective.append("Automobile-hauler exposure is present or unconfirmed")
    if facts.proposed_premium is None: selective.append("Premium unavailable: premium-per-power-unit check not evaluated")
    elif count and facts.proposed_premium/count < c["minimum_premium_per_unit"] and count < c["discount_minimum_units"]: selective.append("Below $13,000 per power unit with fewer than 20 units")
    if any(v.kind in {"box_truck","transit_van"} for v in units) and (facts.proposed_premium is None or facts.proposed_premium < c["box_van_minimum_premium"]): selective.append("Box truck / transit van $250,000 minimum premium is not established")
    check("R14",selective,["automobile_hauler","proposed_premium","vehicles"])

    venture = []
    if facts.new_venture is None: venture.append("New-venture status is unknown")
    elif facts.new_venture:
        if facts.entity_type is None or facts.entity_type.lower() not in {"sole_proprietor","partnership","llc"}: venture.append("Corporate / unconfirmed entity new venture requires underwriter review")
        if facts.new_venture_experience_documented is not True: venture.append("New venture requires two documented CDL years and resume / experience letter")
    check("R15",venture,["new_venture","entity_type","new_venture_experience_documented"])

    route = None
    count_conflicted = any(x.path == "vehicles" or (x.path.startswith("vehicles.") and
                           (len(x.path.split(".")) < 3 or x.path.rsplit(".", 1)[-1] in {"vin", "kind"})) for x in unresolved)
    if count and unique and not any(v.kind == "unknown" for v in units) and not count_conflicted:
        route = "Small Fleet" if count <= c["small_fleet_maximum"] else "Fleet"
        emit("R16","pass",f"{count} scheduled power units: {route} underwriting (provisional when other flags remain).",["vehicles"],[e for v in units for e in v.evidence])
    else: emit("R16","refer","Power-unit count is unavailable, duplicated, unknown or conflicted.",["vehicles"])
    outcome = "decline" if any(r.status == "decline" for r in results) else "refer" if any(r.status == "refer" for r in results) else "route"
    canonical = json.dumps(facts.model_dump(mode="json"),sort_keys=True,separators=(",",":"))
    return Decision(submission_id=facts.submission_id,rule_version=c["version"],facts_sha256=sha256(canonical.encode()).hexdigest(),evaluation_date=anchor,outcome=outcome,route=route,results=results,next_actions=list(dict.fromkeys(r.reason for r in results if r.status != "pass")))
