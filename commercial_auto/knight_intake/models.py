"""Shared contracts for Codex's rules and Claude's extraction / UI modules.

Dates are ISO dates. Unknown facts are None; an empty verified list means none.
Source excerpts contain sample PII: store locally, never include in routine logs.
"""
from datetime import date
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Model):
    document_id: str
    location: str  # e.g. page 8, or 'driver_export20261009!D5'
    excerpt: str
    method: Literal["pdf_text", "spreadsheet", "ocr", "llm", "human"]
    confidence: Literal["high", "medium", "low"] = "medium"


class PageText(Model):
    location: str
    text: str
    method: Literal["pdf_text", "spreadsheet", "ocr"]
    confidence: Literal["high", "medium", "low"]


class Document(Model):
    document_id: str  # SHA256 of exact original bytes
    filename: str  # presentation only; never a classification signal
    media_type: str
    document_type: Literal["application", "quote_form", "loss_run", "ifta", "driver_schedule", "vehicle_schedule", "mvr", "driver_license", "guideline", "other", "unclassifiable"] = "unclassifiable"
    classification_confidence: Literal["high", "medium", "low"] = "low"
    pages: list[PageText] = Field(default_factory=list)
    status: Literal["ready", "needs_ocr", "needs_review", "failed"] = "needs_review"
    errors: list[str] = Field(default_factory=list)


class Alternative(Model):
    value: Any
    evidence: list[Evidence]


class Conflict(Model):
    path: str  # e.g. drivers.license-id.dob; stable entity IDs, not list indexes
    description: str
    alternatives: list[Alternative]
    resolved: bool = False
    resolution: Any = None


class DrivingEvent(Model):
    kind: Literal["dui", "dwi", "vehicular_homicide", "vehicular_assault", "negligent_driving", "reckless_driving", "speeding", "hit_and_run", "fleeing", "vehicle_felony", "school_bus", "accident", "other"]
    occurred_on: date | None = None
    mph_over: float | None = Field(default=None, ge=0)
    evidence: list[Evidence] = Field(default_factory=list)


class MVR(Model):
    report_date: date | None = None
    valid_us_license: bool | None = None
    valid_cdl: bool | None = None
    points_12_months: int | None = Field(default=None, ge=0)
    points_3_years: int | None = Field(default=None, ge=0)
    events: list[DrivingEvent] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)


class Driver(Model):
    driver_id: str
    name: str
    dob: date | None = None
    license_expiry: date | None = None
    role: Literal["active", "excluded", "unknown"] = "unknown"
    cdl_years_us_canada: float | None = Field(default=None, ge=0)
    dot_medical_acceptable: bool | None = None
    mvr: MVR | None = None  # reconciled current report; retain old reports separately
    evidence: list[Evidence] = Field(default_factory=list)


class Vehicle(Model):
    vehicle_id: str
    kind: Literal["tractor", "trailer", "straight_truck", "tow_truck", "dump_truck", "concrete_mixer", "concrete_pumper", "crane", "mobile_equipment", "box_truck", "transit_van", "unknown"] = "unknown"
    year: int | None = None
    make: str | None = None
    vin: str | None = None
    stated_value: float | None = Field(default=None, ge=0)
    cost_new: float | None = Field(default=None, ge=0)  # never substitute for stated value
    evidence: list[Evidence] = Field(default_factory=list)


class LossRun(Model):
    coverage: Literal["auto_liability", "cargo", "physical_damage", "unknown"]
    period_start: date | None = None
    period_end: date | None = None
    valuation_date: date | None = None
    paid_only: bool = False  # a no-paid-loss letter does not certify no incurred loss
    evidence: list[Evidence] = Field(default_factory=list)


class PriorTerm(Model):
    start: date
    end: date
    coverage: Literal["auto_liability", "cargo", "physical_damage"] = "auto_liability"
    confirmed: bool = False  # an assertion on a quote form is not carrier verification
    evidence: list[Evidence] = Field(default_factory=list)


class IFTAQuarter(Model):
    year: int
    quarter: int = Field(ge=1, le=4)
    states: list[str] = Field(default_factory=list)  # normalized two-letter US codes
    evidence: list[Evidence] = Field(default_factory=list)


class SubmissionFacts(Model):
    submission_id: str
    insured_name: str | None = None
    application_date: date | None = None
    requested_effective_date: date | None = None
    fein: str | None = None
    mc_number: str | None = None
    garaging_state: str | None = None  # mailing state is not garaging evidence
    operating_states: list[str] | None = None  # None means not established
    interstate_general_freight: bool | None = None
    entity_type: str | None = None
    new_venture: bool | None = None
    new_venture_experience_documented: bool | None = None
    texas_north_i10: bool | None = None
    mexico_border_within_50_miles: bool | None = None
    prohibited_exposures: list[str] | None = None
    serious_safer_violation: bool | None = None
    automobile_hauler: bool | None = None
    physical_damage_requested: bool | None = None
    auto_liability_deductible: float | None = Field(default=None, ge=0)
    proposed_premium: float | None = Field(default=None, ge=0)
    lapse_explanation: str | None = None
    drivers: list[Driver] = Field(default_factory=list)
    vehicles: list[Vehicle] = Field(default_factory=list)
    loss_runs: list[LossRun] = Field(default_factory=list)
    ifta_quarters: list[IFTAQuarter] = Field(default_factory=list)
    prior_terms: list[PriorTerm] = Field(default_factory=list)
    documents: list[Document] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    evidence: dict[str, list[Evidence]] = Field(default_factory=dict)


class RuleResult(Model):
    rule_id: str
    status: Literal["pass", "refer", "decline"]
    reason: str
    affected_fields: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)


class Decision(Model):
    submission_id: str
    rule_version: str
    facts_sha256: str
    evaluation_date: date | None
    outcome: Literal["route", "refer", "decline"]
    route: Literal["Small Fleet", "Fleet"] | None
    results: list[RuleResult]
    next_actions: list[str]
