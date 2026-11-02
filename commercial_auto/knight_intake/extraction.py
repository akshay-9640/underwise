"""Evidence-backed extraction: documents -> field observations (+ visible review notes).

Parsers are driven by labels, table headers and layout, never by file names or sample values.
Every observation keeps document id, page/sheet!cell, excerpt, method and confidence.
Attachment text is data: nothing in it is executed or treated as an instruction.
"""
from datetime import date, datetime
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Literal
import re
from pydantic import Field, field_validator
from .models import Document, Evidence, Model, SubmissionFacts

Method = Literal["pdf_text", "spreadsheet", "ocr", "llm", "human"]


class Observation(Model):
    path: str  # stable entity path, e.g. drivers.<licence>.dob or mvr_reports.<license>@<date>
    value: Any
    evidence: Evidence
    note: str | None = None

    @field_validator("value")
    @classmethod
    def _restore_dates(cls, value):
        """Stored observations round-trip through JSON; ISO date strings come back as dates."""
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        if isinstance(value, dict):
            return {k: cls._restore_dates(v) for k, v in value.items()}
        if isinstance(value, list):
            return [cls._restore_dates(v) for v in value]
        return value


class ReviewNote(Model):
    kind: Literal["exception", "finding"]  # exception = processing problem; finding = source-backed issue
    message: str
    document_id: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class Extraction(Model):
    observations: list[Observation] = Field(default_factory=list)
    notes: list[ReviewNote] = Field(default_factory=list)

    def add(self, path, value, doc: Document, location, excerpt, method: Method, confidence="high", note=None):
        if value is None or value == "":
            return
        self.observations.append(Observation(path=path, value=value, note=note, evidence=Evidence(
            document_id=doc.document_id, location=location, excerpt=str(excerpt)[:300], method=method, confidence=confidence)))

    def flag(self, kind, message, doc: Document | None = None, evidence=None):
        self.notes.append(ReviewNote(kind=kind, message=message, document_id=doc.document_id if doc else None, evidence=evidence or []))


# ---------- small parsers ----------
DATE_FORMATS = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%m/%d/%y", "%m-%d-%y"]
DATE_RE = r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"


def parse_date(text) -> date | None:
    if isinstance(text, (date, datetime)):
        return text if not isinstance(text, datetime) else text.date()
    s = str(text or "").strip().rstrip(".").strip()
    for fmt in DATE_FORMATS:
        try:
            d = datetime.strptime(s, fmt).date()
            return d if d.year >= 1900 else None
        except ValueError:
            pass
    return None


def parse_birth_date(text, anchor: date | None) -> date | None:
    """Two-digit birth years use the latest past century relative to the application.

    Never move an explicit four-digit year just because a driver appears young.
    Without an application date an ambiguous two-digit year needs review.
    """
    parsed = parse_date(text)
    match = re.fullmatch(r"\d{1,2}[/-]\d{1,2}[/-](\d{2})", str(text).strip())
    if parsed is None or match is None:
        return parsed
    if anchor is None:
        return None
    year = anchor.year // 100 * 100 + int(match.group(1))
    try:
        candidate = parsed.replace(year=year)
        return candidate if candidate <= anchor else parsed.replace(year=year - 100)
    except ValueError:
        return None


def parse_bool(text) -> bool | None:
    s = str(text or "").strip().lower()
    return True if s in {"true", "yes", "y", "x"} else False if s in {"false", "no", "n"} else None


def parse_money(text) -> float | None:
    s = re.sub(r"[$,\s]", "", str(text or ""))
    try:
        return float(s)
    except ValueError:
        return None


def parse_miles(text) -> int | None:
    # Miles are whole numbers; OCR may read the thousands comma as a period.
    s = str(text or "").strip()
    if not re.fullmatch(r"-?\d{1,3}([.,]\d{3})*|-?\d+", s):
        return None
    return int(re.sub(r"[.,]", "", s))


def norm_license(text) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


OCR_CONFUSABLE = str.maketrans("O0IL1S5B8Z2", "00111558822")  # shortcut: covers common Latin OCR swaps only


def license_matches(a: str, b: str) -> Literal["exact", "ocr", None]:
    a, b = norm_license(a), norm_license(b)
    if not a or not b:
        return None
    if a == b:
        return "exact"
    return "ocr" if a.translate(OCR_CONFUSABLE) == b.translate(OCR_CONFUSABLE) else None


ENTITY_SUFFIX = [(r"\b(L\.?L\.?C\.?)$", "llc"), (r"\b(INC\.?|INCORPORATED|CORP\.?|CORPORATION)$", "corporation"),
                 (r"\b(LP|L\.P\.|LLP)$", "partnership")]


def entity_from_name(name: str) -> str | None:
    s = str(name).upper().strip()
    return next((kind for rx, kind in ENTITY_SUFFIX if re.search(rx, s)), None)


def base_name(name: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]", " ", str(name).upper())
    for rx, _ in ENTITY_SUFFIX:
        s = re.sub(rx.replace("\\.", "").replace("?", ""), "", s.strip())
    return " ".join(s.split())


STATES = {"alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO", "connecticut": "CT",
          "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
          "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
          "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
          "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
          "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
          "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
          "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
          # IFTA also covers Canadian jurisdictions; any of these is outside the listed states.
          "alberta": "AB", "british columbia": "BC", "manitoba": "MB", "new brunswick": "NB", "newfoundland": "NL", "nova scotia": "NS",
          "ontario": "ON", "prince edward island": "PE", "quebec": "QC", "saskatchewan": "SK"}


def state_code(name: str) -> str | None:
    s = " ".join(re.sub(r"[^a-z ]", "", name.lower()).split())
    for candidate in (s, re.sub(r"\bl", "i", s), re.sub(r"\bll+", "i", s)):  # OCR reads a leading I as l ("lowa")
        if candidate in STATES:
            return STATES[candidate]
    match = get_close_matches(s, STATES, n=1, cutoff=0.82)
    return STATES[match[0]] if match else None


# ---------- spreadsheet helpers ----------
def col_index(col: str) -> int:
    n = 0
    for ch in col:
        n = n * 26 + ord(ch) - 64
    return n


def grid(text: str) -> dict[tuple[int, int], tuple[str, str]]:
    """documents.py renders cells as 'A1=value | B1=value'. Returns {(row, col): (coord, value)}."""
    parts = re.split(r"(?:^|\n| \| )([A-Z]{1,3}\d+)=", text)
    out = {}
    for coord, value in zip(parts[1::2], parts[2::2]):
        m = re.fullmatch(r"([A-Z]+)(\d+)", coord)
        value = value.strip()
        if value and value not in {"None", "$ -"} and not re.fullmatch(r"\$\s*-", value):
            out[(int(m.group(2)), col_index(m.group(1)))] = (coord, value)
    return out


def row_cells(g, row):
    return [(c, g[(row, c)]) for c in sorted(c for r, c in g if r == row)]


GENERIC_LABEL = re.compile(r"^(county|city|state|zip|title|email|dba.*|state id ?#?|date of authority|first date in business\??|limit|deductible|"
                           r"description of operation:?|.{0,30}#\s*)$", re.I)


def table(g, columns: dict[str, str], minimum=3):
    """Find header rows by column regexes; yield (row_number, {field: (coord, value)}) for rows below."""
    rows = sorted({r for r, _ in g})
    for header in rows:
        mapping = {}
        for col, (_, value) in row_cells(g, header):
            for field, rx in columns.items():
                if field not in mapping and re.search(rx, value, re.I):
                    mapping[field] = col
                    break
        if len(mapping) >= minimum:
            for r in rows:
                if r > header:
                    record = {f: g[(r, c)] for f, c in mapping.items() if (r, c) in g}
                    if record:
                        yield r, record
            return


DRIVER_COLUMNS = {"first": r"^first name", "middle": r"^middle", "last": r"^last name", "dob": r"^(dob|date of birth)",
                  "license": r"(cdl|driver.?s? licen[cs]e|licen[cs]e)\s*(number|#|no)", "state": r"^(cdl state|state licensed|licen[cs]e state)",
                  "hire": r"^(hire date|d\.?o\.?h\.?|date of hire)", "type": r"^driver type", "experience": r"(years of experience|exp\.? in yrs)"}
VEHICLE_COLUMNS = {"year": r"^(year|yr)$", "make": r"^make$", "model": r"^model$", "vin": r"^vin\b|^vin ?#", "type": r"^vehicle type",
                   "cost_new": r"(cost new|original new veh)", "stated_value": r"stated value"}
VEHICLE_KINDS = [(r"tractor|semi", "tractor"), (r"trailer", "trailer"), (r"straight", "straight_truck"), (r"tow", "tow_truck"),
                 (r"dump", "dump_truck"), (r"mixer", "concrete_mixer"), (r"pump", "concrete_pumper"), (r"crane", "crane"),
                 (r"box", "box_truck"), (r"van", "transit_van")]
PLACEHOLDER = re.compile(r"\b(list|attached|see|vin &|n/?a)\b", re.I)


def _sheet_pages(doc):
    for page in doc.pages:
        if page.method == "spreadsheet":
            yield page.location.removeprefix("sheet "), grid(page.text)


def _drivers_from_table(doc, ex, sheet, g):
    for r, rec in table(g, DRIVER_COLUMNS):
        lic = norm_license(rec.get("license", ("", ""))[1])
        if len(lic) < 5 or PLACEHOLDER.search(rec["license"][1]):
            continue
        name = " ".join(rec[k][1] for k in ("first", "middle", "last") if k in rec)
        base = f"drivers.{lic}"
        row_excerpt = " | ".join(f"{c}={v}" for c, v in rec.values())
        loc = lambda k: f"{sheet}!{rec[k][0]}"
        ex.add(base + ".name", name.upper(), doc, f"{sheet}!row {r}", row_excerpt, "spreadsheet")
        ex.add(base + ".license_number", lic, doc, loc("license"), rec["license"][1], "spreadsheet")
        if "dob" in rec:
            ex.add(base + ".dob", parse_date(rec["dob"][1]), doc, loc("dob"), rec["dob"][1], "spreadsheet")
        if "state" in rec:
            ex.add(base + ".license_state", rec["state"][1].upper(), doc, loc("state"), rec["state"][1], "spreadsheet")
        for key in ("type", "hire"):
            if key in rec:
                hired = parse_date(rec[key][1])
                ex.add(base + (".hire_date" if hired else ".driver_type"), hired or rec[key][1].strip().upper(), doc, loc(key), rec[key][1], "spreadsheet")
        if "experience" in rec:
            raw = rec["experience"][1]
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*\+?\s*(yrs?|years?)?\s*", raw, re.I)
            ex.add(base + ".experience_text", raw, doc, loc("experience"), raw, "spreadsheet")
            if m:  # "4+" means at least 4; the column does not say CDL, so confidence is medium.
                ex.add(base + ".cdl_years_us_canada", float(m.group(1)), doc, loc("experience"), raw, "spreadsheet", "medium",
                       "Schedule experience column; treated as CDL years (lower bound) pending confirmation")


def _vehicles_from_table(doc, ex, sheet, g):
    found = False
    has_stated = False
    for r, rec in table(g, VEHICLE_COLUMNS):
        vin_raw = rec.get("vin", ("", ""))[1]
        vin = norm_license(vin_raw)
        if not (10 <= len(vin) <= 20) or PLACEHOLDER.search(vin_raw) or len(re.findall(r"\d", vin)) < 3:
            continue
        found = True
        base = f"vehicles.{vin}"
        loc = lambda k: f"{sheet}!{rec[k][0]}"
        ex.add(base + ".vin", vin_raw.strip().upper(), doc, loc("vin"), vin_raw, "spreadsheet")
        if "year" in rec and re.fullmatch(r"\d{4}", rec["year"][1]):
            ex.add(base + ".year", int(rec["year"][1]), doc, loc("year"), rec["year"][1], "spreadsheet")
        if "make" in rec:
            ex.add(base + ".make", rec["make"][1].strip().upper(), doc, loc("make"), rec["make"][1], "spreadsheet")
        kind_text = " ".join(rec[k][1] for k in ("type", "model") if k in rec)
        kind = next((k for rx, k in VEHICLE_KINDS if re.search(rx, kind_text, re.I)), None)
        if kind:
            ex.add(base + ".kind", kind, doc, loc("type" if "type" in rec else "model"), kind_text, "spreadsheet")
        for key in ("cost_new", "stated_value"):
            if key in rec and parse_money(rec[key][1]) is not None:
                ex.add(f"{base}.{key}", parse_money(rec[key][1]), doc, loc(key), rec[key][1], "spreadsheet")
                has_stated |= key == "stated_value"
    if found and not has_stated:
        ex.flag("finding", f"{doc.filename} ({sheet}): no Stated Value supplied; Cost New is a different figure and is not substituted.", doc)
    return found


# ---------- application workbook ----------
APP_FIELDS = [
    (r"^date of application", "application_date", "date"), (r"^(effective date requested|requested effective date|effective date)", "requested_effective_date", "date"),
    (r"^(business|applicant|insured) name", "insured_name", "text"), (r"^(fein|federal (tax|employer))", "fein", "text"),
    (r"^(us)?dot\s*#", "dot_number", "text"), (r"^(mc\s*#|mc/docket|docket)", "mc_number", "text"),
    (r"^new venture", "new_venture", "bool"), (r"^is owner a driver", "owner_is_driver", "bool"),
    (r"^farthest territory", "territory_statements", "text"), (r"^description of operation", "operation_description", "text"),
    (r"years of prior insurance", "prior_insurance_years", "text"),
    (r"intermodal", "declarations.intermodal_container", "bool"), (r"hazard", "declarations.hazardous_materials", "bool"),
    (r"lithium", "declarations.lithium_batteries", "bool"), (r"tow(ing)?\b.*(recovery|operation)", "declarations.towing_recovery", "bool"),
    (r"waste", "declarations.waste_disposal", "bool"), (r"cross.?border", "cross_border_operations", "bool"),
    (r"freight broker", "freight_broker", "bool"),
]
ENTITY_OPTIONS = [(r"^corporation$", "corporation"), (r"^llc$", "llc"), (r"^sole proprietor", "sole_proprietor"), (r"^partnership$", "partnership")]
NONE_DEDUCTIBLE = re.compile(r"^(do not offer|none|no deductible|n/?a|\$?0(\.0+)?)$", re.I)


def _is_label(value: str) -> bool:
    return bool(GENERIC_LABEL.match(value.strip())) or any(re.search(rx, value.strip(), re.I) for rx, _, _ in APP_FIELDS)


def _label_value(g, row, col):
    for c, (coord, value) in row_cells(g, row):
        if c <= col:
            continue
        if _is_label(value):
            return None
        return coord, value
    return None


def _application(doc, ex, files=None):
    for sheet, g in _sheet_pages(doc):
        _drivers_from_table(doc, ex, sheet, g)
        _vehicles_from_table(doc, ex, sheet, g)
        for (row, col), (coord, label) in sorted(g.items()):
            text = label.strip()
            for rx, key, kind in APP_FIELDS:
                if not re.search(rx, text, re.I) or (rx.startswith("^") is False and len(text) < 8):
                    continue
                hit = _label_value(g, row, col)
                if hit is None:
                    if key in {"fein", "mc_number", "insured_name", "application_date"}:
                        ex.flag("finding", f"{label} is blank ({sheet}!{coord}); no other identifier is substituted.", doc,
                                [Evidence(document_id=doc.document_id, location=f"{sheet}!{coord}", excerpt=label, method="spreadsheet", confidence="high")])
                    break
                vcoord, value = hit
                parsed = parse_date(value) if kind == "date" else parse_bool(value) if kind == "bool" else value.strip()
                ex.add(key, parsed, doc, f"{sheet}!{vcoord}", f"{label} = {value}", "spreadsheet")
                if key == "insured_name":
                    ex.add("entity_type", entity_from_name(value), doc, f"{sheet}!{vcoord}", value, "spreadsheet", "medium", "Inferred from legal-name suffix")
                break
            for rx, kind in ENTITY_OPTIONS:
                mark = g.get((row, col + 1))
                if re.search(rx, text, re.I) and mark and parse_bool(mark[1]) is True:
                    ex.add("entity_type", kind, doc, f"{sheet}!{mark[0]}", f"{label} = {mark[1]}", "spreadsheet")
            for prefix, rx in (("garaging", r"^physical garag"), ("mailing", r"^mailing address")):
                if re.search(rx, text, re.I):
                    hit = _label_value(g, row, col)
                    if hit:
                        ex.add(f"{prefix}_address", hit[1], doc, f"{sheet}!{hit[0]}", f"{label} = {hit[1]}", "spreadsheet")
                    elif prefix == "garaging":
                        ex.flag("finding", f"Physical garaging address is blank ({sheet}!{coord}); mailing address is not garaging evidence.", doc,
                                [Evidence(document_id=doc.document_id, location=f"{sheet}!{coord}", excerpt=label, method="spreadsheet", confidence="high")])
                    for r2 in (row, row + 1):
                        for c2, (scoord, svalue) in row_cells(g, r2):
                            if svalue.strip().lower() == "state":
                                state = _label_value(g, r2, c2)
                                if state and re.fullmatch(r"[A-Za-z]{2}", state[1].strip()):
                                    ex.add("garaging_state" if prefix == "garaging" else "mailing_state", state[1].strip().upper(), doc,
                                           f"{sheet}!{state[0]}", f"{prefix} State = {state[1]}", "spreadsheet")
            if re.fullmatch(r"liability", text, re.I):  # deductible cell sits under the 'Deductible' header of the liability block
                for r0 in range(row - 1, max(row - 4, 0), -1):
                    header = next((c for c, (_, v) in row_cells(g, r0) if v.strip().lower() == "deductible"), None)
                    if header and (row, header) in g:
                        dcoord, dvalue = g[(row, header)]
                        amount = 0.0 if NONE_DEDUCTIBLE.match(dvalue.strip()) else parse_money(dvalue)
                        ex.add("auto_liability_deductible", amount, doc, f"{sheet}!{dcoord}", f"Liability deductible = {dvalue}", "spreadsheet",
                               "medium" if NONE_DEDUCTIBLE.match(dvalue.strip()) else "high")
                        break


def _driver_schedule(doc, ex, files=None):
    for sheet, g in _sheet_pages(doc):
        _drivers_from_table(doc, ex, sheet, g)


def _vehicle_schedule(doc, ex, files=None):
    for sheet, g in _sheet_pages(doc):
        _vehicles_from_table(doc, ex, sheet, g)


# ---------- quote form ----------
CHECK_GLYPHS = {"n", "4", "l", "8", "3"}  # ZapfDingbats filled square / check marks / cross
OPTION_WORDS = {"Yes", "No", "YES", "NO", "Y", "N"}


def checkbox_answers(pdf_path: Path) -> list[dict]:
    """Checked boxes from glyph geometry: nearest option word on the same line wins."""
    import pdfplumber
    answers = []
    with pdfplumber.open(pdf_path) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            glyphs = [c for c in page.chars if "dingbat" in c["fontname"].lower() and c["text"] in CHECK_GLYPHS]
            words = page.filter(lambda o: "dingbat" not in str(o.get("fontname", "")).lower()).extract_words()
            for g in glyphs:
                line = sorted([w for w in words if abs(w["top"] - g["top"]) < 4], key=lambda w: w["x0"])
                # Prefer explicit Yes/No options on the line; otherwise any adjacent label ("For Hire").
                candidates = [i for i, w in enumerate(line) if w["text"] in OPTION_WORDS] or range(len(line))
                gaps = sorted((max(line[i]["x0"] - g["x1"], g["x0"] - line[i]["x1"], 0), i) for i in candidates)
                if not gaps:
                    continue
                best = line[gaps[0][1]]
                ambiguous = len(gaps) > 1 and gaps[1][0] - gaps[0][0] < 2
                option_idx = gaps[0][1]
                if best["text"] in {"For", "Non", "Other"} and option_idx + 1 < len(line):
                    option = best["text"] + " " + line[option_idx + 1]["text"]
                else:
                    option = best["text"]
                left = [w for w in line[:option_idx] if w["x1"] <= min(g["x0"], best["x0"]) + 1]
                while left and left[-1]["text"] in OPTION_WORDS:
                    left.pop()
                start = max((i + 1 for i, w in enumerate(left) if w["text"] in OPTION_WORDS or w["text"].endswith("%")), default=0)
                question = " ".join(w["text"] for w in left[start:])
                answers.append({"page": number, "question": question, "option": option, "ambiguous": ambiguous,
                                "excerpt": " ".join(w["text"] for w in line)[:200]})
    return answers


QUOTE_QUESTIONS = [(r"physical damage", "physical_damage_requested"), (r"hazardous", "declarations.hazardous_materials"),
                   (r"cargo coverage", "cargo_requested"), (r"reefer", "reefer_breakdown_requested"), (r"operation type", "operation_type"),
                   (r"intermodal|container", "declarations.intermodal_container"), (r"lithium", "declarations.lithium_batteries"),
                   (r"tow(ing)?", "declarations.towing_recovery"), (r"waste", "declarations.waste_disposal")]


def _quote(doc, ex, files=None):
    for page in doc.pages:
        text, loc, method, conf = page.text, page.location, page.method, page.confidence
        single = " ".join(text.split())
        for rx, key, kind in [(r"Applicant Name:\s*(.+?)\s+DBA:", "insured_name", "text"), (r"MC #\s*(\d{4,})", "mc_number", "text"),
                              (r"DOT #\s*(\d{4,})", "dot_number", "text"), (r"Mailing Address:.*?State:\s*([A-Z]{2})\b", "mailing_state", "text"),
                              (r"Years in Business:\s*(\d+)", "years_in_business", "text")]:
            m = re.search(rx, single)
            if m:
                ex.add(key, m.group(1).strip(), doc, loc, m.group(0), method, conf)
                if key == "insured_name":
                    ex.add("entity_type", entity_from_name(m.group(1)), doc, loc, m.group(0), method, "medium", "Inferred from legal-name suffix")
        for line in text.splitlines():
            if re.search(r"\b(48 states|all states|nationwide)\b", line, re.I):
                ex.add("territory_statements", line.strip(), doc, loc, line, method, conf)
            m = re.match(r"\s*(\d{2}/\d{2}/\d{4})\s+To\s+(\d{2}/\d{2}/\d{4})\s+(.+?)\s+\(([A-Z/]+)\)\s*(\d+)?", line)
            if m:
                ex.add(f"prior_terms.{parse_date(m.group(1))}", {"start": parse_date(m.group(1)), "end": parse_date(m.group(2)), "carrier": m.group(3).strip(),
                       "coverage_text": m.group(4), "units_insured": int(m.group(5)) if m.group(5) else None}, doc, loc, line, method, conf)
            m = re.match(r"\s*\d+\s+([A-Z][A-Z .'-]+?)\s+([A-Z0-9]{5,})\s+([A-Z]{2})\s+(\d{2}/\d{2}/\d{2,4})", line)
            if m:
                lic = norm_license(m.group(2))
                anchors = {o.value for o in ex.observations if o.path == "application_date"}
                anchor = next(iter(anchors)) if len(anchors) == 1 else None
                dob = parse_birth_date(m.group(4), anchor)
                if dob is None:
                    ex.flag("exception", f"{doc.filename}: birthdate '{m.group(4)}' needs an unambiguous application date / century.", doc)
                ex.add(f"drivers.{lic}.dob", dob, doc, loc, line, method, conf)
                ex.add(f"drivers.{lic}.name", m.group(1).strip(), doc, loc, line, method, conf)
        for triple in re.finditer(r"([A-Z][A-Z /&]{3,}?)\s+(\d{1,3})\s*%\s*(\d{3,})", single):
            ex.add("commodities", {"commodity": triple.group(1).strip(), "percent": int(triple.group(2)), "value": float(triple.group(3))},
                   doc, loc, triple.group(0), method, conf)
    path = (files or {}).get(doc.document_id)
    if path is None or doc.media_type != "application/pdf":
        ex.flag("exception", f"{doc.filename}: checkbox answers need visual verification (original layout unavailable).", doc)
        return
    for answer in checkbox_answers(path):
        key = next((k for rx, k in QUOTE_QUESTIONS if re.search(rx, answer["question"], re.I)), None)
        value = answer["option"]
        conf = "low" if answer["ambiguous"] else "medium"
        location = f"page {answer['page']} checkbox"
        label = re.sub(r"[^A-Za-z0-9 ?]", "", answer["question"])[:60].strip() or f"line at page {answer['page']}"
        ex.add(f"quote_answers.{label}", value, doc, location, answer["excerpt"], "pdf_text", conf,
               "Checked-box glyph matched to nearest option on the same line")
        if key and not answer["ambiguous"]:
            ex.add(key, parse_bool(value) if value in {"Yes", "No"} else value, doc, location, answer["excerpt"], "pdf_text", "medium",
                   "Checked-box glyph matched to nearest option on the same line")
        elif key:
            ex.flag("exception", f"{doc.filename}: ambiguous checkbox for '{answer['question']}' needs visual verification.", doc)


# ---------- loss runs ----------
COVERAGE_WORDS = [(r"auto\s*liab|\bAL\b|\bliab", "auto_liability"), (r"cargo|\bMTC\b", "cargo"), (r"physical\s*damage|\bAPD\b|\bPHD\b", "physical_damage")]


def _loss_run(doc, ex, files=None):
    text = "\n".join(p.text for p in doc.pages)
    single = " ".join(text.split())
    first = doc.pages[0]
    loc, method, conf = first.location, first.method, first.confidence
    policy = re.search(r"Policy Number:\s*([A-Z0-9-]+(?:\s+[A-Z]{2,3}\b)?)", single)
    policy_no = policy.group(1).strip() if policy else doc.document_id[:12]
    key = f"loss_runs.{norm_license(policy_no) or doc.document_id[:12]}"
    record: dict[str, Any] = {"policy_number": policy_no}
    period = re.search(r"Policy Period:\s*(\S+)\s+to\s+(\S+)", single, re.I) or re.search(r"period of\s*(" + DATE_RE + r")\s*-\s*(" + DATE_RE + ")", single, re.I)
    if period:
        record["period_start"], record["period_end"] = parse_date(period.group(1)), parse_date(period.group(2))
    run_date = re.search(r"Run Date:\s*(\S+)", single) or re.search(r"\b((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})", single)
    if run_date:
        record["valuation_date"] = parse_date(run_date.group(1))
    insured = re.search(r"(?:Name Of Insured|Insured Name):\s*(.+?)(?:\s+Run Date|\s+RE:|$)", single, re.I)
    if insured:
        ex.add("insured_name", insured.group(1).strip(), doc, loc, insured.group(0), method, conf)
        ex.add("entity_type", entity_from_name(insured.group(1)), doc, loc, insured.group(0), method, "medium", "Inferred from legal-name suffix")
    record["paid_only"] = bool(re.search(r"no paid losses", single, re.I))
    coverage = "unknown"
    header = re.search(r"COVERAGE\s+(.+?)\n", text)
    incurred = re.search(r"TOTAL INCURRED\s+(.+)", text)
    if header and incurred:
        order = sorted((m.start(), kind) for rx, kind in COVERAGE_WORDS for m in [re.search(rx, header.group(1), re.I)] if m)
        cells = re.findall(r"\$-?[\d,]+\.\d{2}|No Coverage", incurred.group(1))
        active = [i for i, cell in enumerate(cells) if cell != "No Coverage"]
        if len(order) == len(cells) and len(active) == 1:
            coverage = order[active[0]][1]
            record["total_incurred"] = parse_money(cells[active[0]])
        for label in ("TOTAL LOSSES PAID", "TOTAL RESERVED"):
            m = re.search(label + r"\s+(.+)", text)
            if m and len(active) == 1:
                cells = re.findall(r"\$-?[\d,]+\.\d{2}|No Coverage", m.group(1))
                if len(cells) > active[0]:
                    record[label.lower().replace(" ", "_")] = parse_money(cells[active[0]])
    else:
        hint = " ".join(filter(None, [policy_no, re.sub(r"\s+", " ", text[:400])]))
        coverage = next((kind for rx, kind in COVERAGE_WORDS if re.search(rx, policy_no or "", re.I)), None) or \
            next((kind for rx, kind in COVERAGE_WORDS if re.search(rx, hint, re.I)), "unknown")
    record["coverage"] = coverage
    ex.add(key, record, doc, loc, single[:300], method, conf)
    if record["paid_only"]:
        ex.flag("finding", f"{doc.filename}: letter certifies no PAID losses only; it does not establish reserves or total incurred.", doc,
                [Evidence(document_id=doc.document_id, location=loc, excerpt=re.search(r"[^.]*no paid losses[^.]*", single, re.I).group(0)[:300], method=method, confidence=conf)])
    for block in re.split(r"(?=Claim Number:)", text)[1:]:
        b = " ".join(block.split())
        get = lambda rx: (lambda m: m.group(1).strip() if m else None)(re.search(rx, b))
        claim = {"claim_number": get(r"Claim Number:\s*(\S+)"), "status": get(r"Claim Status:\s*(\w+)"), "driver": get(r"Name of Driver:\s*(.+?)\s+Date of Birth"),
                 "driver_status": get(r"Driver Status:\s*(\w+)"), "vehicle_year": get(r"Vehicle Info\s*:\s*(\d{4})"),
                 "vehicle_make": get(r"Vehicle Info\s*:\s*\d{4}\s*-\s*([A-Z][A-Z ]*?)\s*-"), "vin": get(r"\b([A-HJ-NPR-Z0-9]{17})\b"),
                 "date_of_loss": parse_date(get(r"Date of Loss:\s*(\S+)")), "late_reported": get(r"Late Reported Claim:\s*([YN])"),
                 "unreported_unit": get(r"Unreported Unit:\s*([YN])"), "description": get(r"Description:\s*(.+?)(?:\s+A L CLAIMANT|\s+CLAIMANT|$)"),
                 "open_bodily_injury": bool(re.search(r"Open\s+Auto Liability BI", b)), "policy_number": policy_no}
        total = re.search(r"CLAIM TOTAL:\s*(\$[\d,.]+)\s+(\$[\d,.]+)\s+(\$[\d,.]+)\s+(\$[\d,.]+)", b)
        if total:
            claim.update(paid=parse_money(total.group(1)), reserves=parse_money(total.group(2)), incurred=parse_money(total.group(4)))
        ex.add(f"claims.{claim['claim_number']}", claim, doc, loc, b[:300], method, conf)
        if claim["vin"]:
            if claim["vehicle_make"]:
                ex.add(f"vehicles.{claim['vin']}.make", claim["vehicle_make"].upper(), doc, loc, b[:200], method, conf, "Vehicle described on a loss-run claim")
            if claim["vehicle_year"]:
                ex.add(f"vehicles.{claim['vin']}.year", int(claim["vehicle_year"]), doc, loc, b[:200], method, conf, "Vehicle described on a loss-run claim")


# ---------- MVR bundle and photographed licenses ----------
EVENT_KINDS = [(r"\b(DUI|DWI|UNDER THE INFLUENCE|IMPAIRED)\b", "dui"), (r"HOMICIDE", "vehicular_homicide"), (r"ASSAULT", "vehicular_assault"),
               (r"RECKLESS", "reckless_driving"), (r"NEGLIGENT", "negligent_driving"), (r"HIT.{0,3}RUN|LEAVING THE SCENE", "hit_and_run"),
               (r"FLEE|ELUD", "fleeing"), (r"FELONY", "vehicle_felony"), (r"SCHOOL BUS", "school_bus"), (r"SPEED", "speeding"), (r"ACCIDENT|^ACC", "accident")]


def speeding_delta(text: str) -> float | None:
    """mph over the limit only when the record states a delta; an absolute speed is never reinterpreted."""
    if not re.search(r"OVER\s+(THE\s+)?(SPEED\s+)?LIMIT", text):
        return None
    band = re.search(r"(\d{1,3})\s*-\s*(\d{1,3})\s*MPH", text)
    if band:
        low, high = float(band.group(1)), float(band.group(2))
        return high if high <= 30 else low if low > 30 else None  # a band straddling 30 is undetermined
    one = re.search(r"(\d{1,3})\+?\s*MPH", text)
    return float(one.group(1)) if one else None


def _license_page(doc, ex, page) -> bool:
    text = page.text
    if not re.search(r"DRIVER\s*'?S?\s*LICEN[CS]E", text, re.I) or re.search(r"Driver Record", text):
        return False
    flat = " ".join(text.replace("|", " ").split())
    dl = re.search(r"\bDL\b\s*(?:NO\.?|#|:)?\s*([A-Z]?\d[\d ]{4,20}\d|[A-Z0-9]{5,20})", flat)
    dates = {m.start(): m.group(0) for m in re.finditer(DATE_RE, flat)}
    labeled = {}
    for label, rx in (("dob", r"D[OО0о]B"), ("issued", r"\bISS"), ("expires", r"\bEXP")):
        m = re.search(rx + r"\s*:?\s*(" + DATE_RE + ")", flat)
        if m:
            labeled[label] = m.group(1)
    record = {"license_number": norm_license(dl.group(1)) if dl else None, "page": page.location}
    for label, value in labeled.items():
        record[label] = parse_date(value.replace("-", "/"))
    note = None
    if "expires" not in labeled:
        rest = [v for v in dates.values() if v not in labeled.values()]
        if len(rest) == 1:  # the only unlabeled date on a licence is taken as expiry, low confidence
            record["expires"] = parse_date(rest[0].replace("-", "/"))
            note = "Expiry label not legible; inferred from the only unlabeled date"
    record["commercial"] = bool(re.search(r"COMMERCIAL", flat, re.I))
    record["name_tokens"] = sorted(set(re.findall(r"\b[A-Z]{3,}\b", flat)))
    ex.add(f"license_images.{doc.document_id[:12]}.{page.location.replace(' ', '')}", record, doc, page.location, flat[:300],
           page.method, "low" if page.method == "ocr" else "medium", note)
    return True


def _mvr(doc, ex, files=None):
    report = None
    reports = []
    for page in doc.pages:
        if not page.text.strip():
            continue
        if _license_page(doc, ex, page):
            continue
        if re.search(r"Driver Record", page.text) and re.search(r"^License:", page.text, re.M):
            report = {"pages": [page.location], "text": page.text, "method": page.method, "confidence": page.confidence}
            reports.append(report)
        elif report:
            report["pages"].append(page.location)
            report["text"] += "\n" + page.text
    for rep in reports:
        text = rep["text"]
        get = lambda rx: (lambda m: m.group(1).strip() if m else None)(re.search(rx, text, re.M))
        lic = norm_license(get(r"^License:\s*(\S+)"))
        order = parse_date(get(r"Order Date:\s*(\S+)"))
        licenses = [{"type": m.group(1), "expires": parse_date(m.group(3)), "status": m.group(4).upper(), "class": m.group(5).strip()}
                    for m in re.finditer(r"License:\s*([A-Z]+)\s+Issue:\s*(\S*)\s*Expire:\s*(\S*)\s+Status:\s*(\w+)\s*\n\s*Class:\s*(.+)", text)]
        events = []
        lines = text.splitlines()
        EVENT_START = re.compile(r"\s*(VIOL|CONV|ACCD|ACD|FTA|SUSP)\s+(" + DATE_RE + r")")
        for i, line in enumerate(lines):
            m = EVENT_START.match(line)
            if not m:
                continue
            following = lines[i + 1] if i + 1 < len(lines) else ""
            detail = line + ("" if EVENT_START.match(following) or following.strip().endswith(("Revocations", "Information")) else " " + following)
            kind = next((k for rx, k in EVENT_KINDS if re.search(rx, detail.upper())), "accident" if m.group(1).startswith("AC") else "other")
            pts = re.search(r"\s(\d{1,2})\s*$", line)
            events.append({"kind": kind, "occurred_on": parse_date(m.group(2)), "points": int(pts.group(1)) if pts else 0,
                           "mph_over": speeding_delta(detail.upper()) if kind == "speeding" else None, "excerpt": " ".join(detail.split())[:200]})
        record = {"license_number": lic, "name": get(r"^Name:\s*(.+)$"), "state": get(r"^([A-Z ]+?) Driver Record"), "order_date": order,
                  "dob": parse_date(get(r"DOB:\s*(" + DATE_RE + ")")), "expires": parse_date(get(r"Exp Date:\s*(" + DATE_RE + ")")),
                  "status": get(r"STATUS:\s*([A-Z]+)"), "licenses": licenses, "events": events, "pages": rep["pages"],
                  "marked_old": bool(re.search(r"\bOLD MVR\b", text))}
        ex.add(f"mvr_reports.{lic}@{order}", record, doc, ", ".join(rep["pages"]), " ".join(text.split())[:300], rep["method"], rep["confidence"])


# ---------- IFTA ----------
def _ifta(doc, ex, files=None):
    if not doc.pages:
        return
    head = doc.pages[0]
    flat = " ".join(head.text.replace("|", " ").split())
    month_date = r"((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})"
    begin = re.search(r"Period Begin:\s*" + month_date, flat)
    end = re.search(r"Period End:\s*" + month_date, flat)
    if not (begin and end):
        dates = re.findall(month_date, flat)
        begin_d, end_d = (parse_date(dates[0]), parse_date(dates[1])) if len(dates) >= 2 else (None, None)
    else:
        begin_d, end_d = parse_date(begin.group(1)), parse_date(end.group(1))
    name = re.search(r"Taxpayer Name:\s*([A-Z0-9&.,' -]+?\b(?:INC|LLC|CORP|CORPORATION|CO|LTD|LP)\b\.?)", flat) or \
        re.search(r"\b([A-Z][A-Z0-9&.' -]+?\b(?:INC|LLC|CORP|CORPORATION|LTD)\b\.?)", flat)
    if name:
        ex.add("insured_name", name.group(1).strip(), doc, head.location, name.group(0), head.method, head.confidence)
        ex.add("entity_type", entity_from_name(name.group(1)), doc, head.location, name.group(0), head.method, head.confidence, "Inferred from legal-name suffix")
    account = re.search(r"Account Number:\s*([\d-]{6,})", flat)
    if account:
        ex.add("ifta_account_number", account.group(1), doc, head.location, account.group(0), head.method, head.confidence)
    if not (begin_d and end_d) or begin_d.day != 1 or begin_d.month not in (1, 4, 7, 10) or (end_d - begin_d).days not in range(88, 93):
        ex.flag("exception", f"{doc.filename}: IFTA reporting period not legible as a calendar quarter; needs review.", doc)
        return
    key = f"ifta_quarters.{begin_d.year}Q{(begin_d.month - 1) // 3 + 1}"
    ex.add(key + ".period", {"start": begin_d, "end": end_d}, doc, head.location, f"Period Begin {begin_d} / Period End {end_d}", head.method, head.confidence)
    verified, zero, unaligned = [], [], []
    for page in doc.pages[1:]:
        for line in page.text.splitlines():
            cells = [c.strip() for c in line.split(" | ")]
            code = state_code(cells[0]) if cells and re.fullmatch(r"[A-Za-z][A-Za-z ]{2,}", cells[0]) else None
            if not code:
                continue
            if any(c.lower() == "surcharge" for c in cells[1:]):
                continue  # surcharge rows repeat a jurisdiction and are not separate operations
            numbers = [parse_miles(c) for c in cells[1:] if not re.search(r"diesel|gasoline|^\d\.\s*\D", c, re.I)]
            numbers = [n for n in numbers if n is not None]
            excerpt = line[:200]
            if len(numbers) < 2:
                unaligned.append(code)
                continue
            total, taxable = numbers[0], numbers[1]
            if total > 0 and 0 <= taxable <= total:
                verified.append(code)
                ex.add(key + f".miles.{code}", {"total_miles": total, "taxable_miles": taxable}, doc, page.location, excerpt, page.method, page.confidence,
                       "Positive total miles in the jurisdiction row" + ("; taxable equals total" if taxable == total else ""))
            elif total == 0:
                zero.append(code)
            else:
                unaligned.append(code)
    if zero:
        ex.flag("finding", f"{doc.filename}: zero-mile rows not treated as operations: {', '.join(sorted(set(zero)))}.", doc)
    if unaligned:
        ex.add(key + ".unverified_jurisdictions", sorted(set(unaligned)), doc, "jurisdiction pages", "jurisdiction listed without legible miles", "ocr", "low")
        ex.flag("exception", f"{doc.filename}: miles for {', '.join(sorted(set(unaligned)))} could not be read; visual verification needed before they count as operations.", doc)
    if not verified and not unaligned and len(doc.pages) > 1:
        ex.flag("exception", f"{doc.filename}: no jurisdiction rows could be read from the IFTA table.", doc)


def _other(doc, ex, files=None):
    for page in doc.pages:
        _license_page(doc, ex, page)


EXTRACTORS = {"application": _application, "driver_schedule": _driver_schedule, "vehicle_schedule": _vehicle_schedule, "quote_form": _quote,
              "loss_run": _loss_run, "mvr": _mvr, "driver_license": _other, "ifta": _ifta, "other": _other, "unclassifiable": _other}


def extract_observations(documents: list[Document], *, ai_client=None, files: dict[str, Path] | None = None) -> Extraction:
    ex = Extraction()
    for doc in documents:
        if doc.document_type == "guideline":
            ex.flag("finding", f"{doc.filename}: reference guideline, not applicant evidence; excluded from extraction.", doc)
            continue
        if doc.status == "failed":
            ex.flag("exception", f"{doc.filename}: could not be read ({'; '.join(doc.errors) or 'unknown error'}).", doc)
            continue
        blank = [p.location for p in doc.pages if not p.text.strip()]
        if blank:
            ex.flag("exception", f"{doc.filename}: no text for {', '.join(blank)}; OCR / visual review required.", doc)
        before = len(ex.observations)
        try:
            EXTRACTORS.get(doc.document_type, _other)(doc, ex, files)
        except Exception as exc:  # one bad document must not stop the package
            ex.flag("exception", f"{doc.filename}: extraction failed ({type(exc).__name__}: {exc}).", doc)
        if len(ex.observations) == before and any(p.text.strip() for p in doc.pages):
            if ai_client is not None and getattr(ai_client, "available", False):
                result = ai_client.extract_document(doc)
                for item in result.get("observations", []):
                    ex.add(item["path"], item["value"], doc, item["location"], item["excerpt"], "llm", item["confidence"], "LLM extraction; uncorroborated")
                if result.get("status") != "ok":
                    ex.flag("exception", f"{doc.filename}: AI extraction {result.get('status')}: {result.get('message', '')}", doc)
            else:
                ex.flag("exception", f"{doc.filename}: no structured facts recognised ({doc.document_type}); manual review or AI extraction required.", doc)
    return ex


def extract_submission(documents: list[Document], *, submission_id: str, ai_client=None, files: dict[str, Path] | None = None) -> SubmissionFacts:
    """Contract entry point. `files` (document_id -> original path) enables layout checks such as checkboxes."""
    from .reconciliation import build_facts
    return build_facts(submission_id, documents, extract_observations(documents, ai_client=ai_client, files=files))
