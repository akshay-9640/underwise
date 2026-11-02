"""Local underwriter review interface.  Run:  .venv/bin/streamlit run app.py

Recommendations only: this prototype never approves, prices, quotes or binds.
"""
from pathlib import Path
import json
import base64
import pandas as pd
import streamlit as st
from knight_intake.ai import AIClient, load_env_file
from knight_intake.models import SubmissionFacts
from knight_intake.ocr import render_page_png
from knight_intake.pipeline import correct, data_dir, export_trace, ingest, ingest_sample, process, rerun
from knight_intake.reconciliation import correctable_paths
from knight_intake.storage import Store
from knight_intake.review_service import ReviewService
from knight_intake.secure_ui import profile, login, access_panel, redacted_review, download_link, retention_panel

load_env_file(Path(__file__).with_name(".env"))
st.set_page_config(page_title="Knight Intake Review", layout="wide")


vault, auth, store, private = profile(str(Path(__file__).resolve().parent))
principal = login(auth, store)
service = ReviewService(store, principal)
revealed = access_panel(service)
new_ai = lambda: AIClient(store.root / "ai_cache", vault=vault, privacy_enforced=True)
OUTCOME = {"decline": "🔴 Decline recommended", "refer": "🟠 Refer to underwriter", "route": "🟢 Route to underwriting team"}
AI_STATUS = {"live": "🟢 Live model result", "cached": "🔵 Cached replay (not a new call)", "unavailable": "⚪ AI unavailable",
             "refused": "🟠 Model refused", "incomplete": "🟠 Incomplete model output", "failed": "🔴 AI call failed",
             "invalid": "🔴 Invalid model output", "budget_exceeded": "🟠 AI call budget reached", "not_run": "⚪ Not run"}

# ---------------- sidebar: simulated email intake ----------------
with st.sidebar:
    st.header("Simulated email intake")
    if st.button("Load canonical sample package", type="primary", width="stretch", disabled=not principal.can("ingest")):
        with st.spinner("Ingesting and processing the sample (OCR on first run takes ~15 s)…"):
            sid = service.ingest_sample(new_ai())
        st.session_state.sid = sid
    with st.form("upload", clear_on_submit=True):
        st.subheader("New email")
        sender = st.text_input("From", "broker@example.com")
        subject = st.text_input("Subject", "Commercial auto submission")
        body = st.text_area("Body", "Please see attached.", height=68)
        uploads = st.file_uploader("Attachments (PDF, XLSX, images, ZIP)", accept_multiple_files=True)
        if st.form_submit_button("Receive email and process",disabled=not principal.can("ingest")) and uploads:
            with st.spinner("Processing…"):
                sid = service.ingest_files([(u.name, u.getvalue()) for u in uploads],
                             {"source": "simulated email (upload)", "sender": sender, "subject": subject, "body": body,
                              "recipient": "submissions@knight-casestudy.example"},new_ai())
            st.session_state.sid = sid
    subs = store.submissions()
    if subs:
        ids = [s["id"] for s in subs]
        current = st.session_state.get("sid", ids[0])
        st.session_state.sid = st.selectbox("Submission", ids, index=ids.index(current) if current in ids else 0,
                                            format_func=lambda i: f"{i} · {next(s['subject'] for s in subs if s['id'] == i)}" if revealed else i)
    reveal = revealed

sid = st.session_state.get("sid")
if not sid:
    st.info("Load the sample package or receive a new email from the sidebar.")
    st.stop()
if not revealed:
    redacted_review(service,sid)
    st.stop()
principal.require("view_sensitive")
st.title("Commercial auto intake review")
st.caption("Authorized source review. Recommendation only: the system never approves, prices, quotes or binds.")

runs = [r for r in store.runs(sid)]
complete = [r for r in runs if r["status"] == "complete"]
if not complete:
    st.error("No completed run for this submission. See History for stage failures.")
    for r in runs:
        st.dataframe(pd.DataFrame(store.stages(r["id"])), hide_index=True)
    st.stop()
run = st.selectbox("Run", complete[::-1], format_func=lambda r: f"Run {r['seq']} · {r['trigger']} · {r['created_at']} · {r['outcome']}")
rid = run["id"]
if st.session_state.get("audited_source_run") != rid:
    service.record("sensitive_run_viewed",rid)
    st.session_state.audited_source_run=rid
is_latest = rid == complete[-1]["id"]
facts = SubmissionFacts.model_validate(store.load(rid, "facts"))
decision = store.load(rid, "decision")
docs_art = store.load(rid, "documents")
extraction = store.load(rid, "extraction")
notes = extraction["notes"] + (store.load(rid, "notes") or [])
missing = store.load(rid, "missing") or []
ai_result = store.load(rid, "ai_analysis") or {"status": "not_run"}
doc_names = {d["document_id"]: d["filename"] for d in docs_art["documents"]}
doc_names["human-review"] = "Reviewer correction"


def mask(value) -> str:
    s = "" if value is None else str(value)
    return s if reveal or len(s) <= 4 else "•" * (len(s) - 4) + s[-4:]


def evidence_table(evidence: list[dict]):
    if evidence:
        st.dataframe(pd.DataFrame([{"Document": doc_names.get(e["document_id"], e["document_id"][:12]), "Location": e["location"],
                                    "Excerpt": e["excerpt"], "Method": e["method"], "Confidence": e["confidence"]} for e in evidence]),
                     hide_index=True, width="stretch")
    else:
        st.caption("No source evidence attached.")


fdump = facts.model_dump(mode="json")
c1, c2, c3, c4 = st.columns(4)
c1.metric("Applicant", facts.insured_name or "Not established")
c2.metric("Rule outcome", OUTCOME[decision["outcome"]])
c3.metric("Team route (provisional)", decision["route"] or "Not determined")
c4.metric("Open conflicts", sum(not c.resolved for c in facts.conflicts))
st.caption(f"Run {rid} · rules {decision['rule_version']} · facts SHA256 {decision['facts_sha256'][:16]}… · evaluation date {decision['evaluation_date']}")

tabs = st.tabs(["Overview", "Documents", "Applicant & schedules", "Missing & conflicts", "AI analysis", "Rules", "Review & correct", "History & export"])

with tabs[0]:
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Recommended next actions (rules)")
        for action in decision["next_actions"]:
            st.markdown(f"- {action}")
        if ai_result.get("output"):
            st.subheader("AI-suggested actions")
            st.caption(AI_STATUS.get(ai_result["status"], ai_result["status"]) + " · advisory only")
            for a in ai_result["output"]["next_actions"]:
                st.markdown(f"- **{a['action']}** ({a['owner']}, confidence {a['confidence']}) — {a['rationale']}")
    with right:
        st.subheader("Processing stages")
        st.dataframe(pd.DataFrame(store.stages(rid))[["stage", "status", "detail"]], hide_index=True, width="stretch")
        st.subheader("Review notes")
        for n in sorted(notes, key=lambda n: n["kind"] != "exception"):
            (st.warning if n["kind"] == "exception" else st.info)(n["message"])

with tabs[1]:
    meta = docs_art["meta"]
    rows = []
    for d in docs_art["documents"]:
        m = meta.get(d["document_id"], {})
        rows.append({"File (presentation only)": d["filename"], "Detected type": d["document_type"], "Type confidence": d["classification_confidence"],
                     "Status": d["status"], "Reading methods": ", ".join(sorted({p["method"] for p in d["pages"]})) or "—",
                     "Pages": len(d["pages"]), "OCR engine": m.get("ocr_engine") or "—", "Duplicate copies ingested once": len(m.get("duplicate_names", [])),
                     "SHA256": d["document_id"][:16] + "…", "Errors": "; ".join(d["errors"])})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption("Types come from content, not file names. 'ready' means text is available, not that facts are verified.")
    pick = st.selectbox("Inspect document", docs_art["documents"], format_func=lambda d: f"{d['filename']} ({d['document_type']})")
    for page in pick["pages"]:
        with st.expander(f"{page['location']} · {page['method']} · {page['confidence']} confidence", expanded=page["method"] == "ocr"):
            if page["method"] == "ocr" and page["location"].startswith("page "):
                img_col, txt_col = st.columns(2)
                try:
                    raw = store.read_blob(meta[pick["document_id"]]["sha256"])
                    number = int(page["location"].split()[1])
                    png = raw if not raw.startswith(b"%PDF") else render_page_png(raw, number, 1.6)
                    encoded=base64.b64encode(png).decode()
                    img_col.markdown(f'<img src="data:image/png;base64,{encoded}" style="width:100%" alt="Authorized source scan">',unsafe_allow_html=True)
                    img_col.caption(f"Original scan, {page['location']} — compare with the OCR text")
                except Exception as exc:
                    img_col.warning(f"Preview unavailable: {exc}")
                txt_col.text(page["text"] or "(no text)")
            else:
                st.text(page["text"][:6000] or "(no text)")

with tabs[2]:
    st.subheader("Applicant facts")
    keys = ["insured_name", "entity_type", "application_date", "requested_effective_date", "fein", "mc_number", "garaging_state", "operating_states",
            "interstate_general_freight", "new_venture", "physical_damage_requested", "auto_liability_deductible", "prohibited_exposures",
            "automobile_hauler", "mexico_border_within_50_miles", "texas_north_i10", "serious_safer_violation", "proposed_premium"]
    st.dataframe(pd.DataFrame([{"Field": k, "Value": "Not established" if fdump[k] is None else str(fdump[k]),
                                "Sources": "; ".join(sorted({f"{doc_names.get(e['document_id'], '?')} {e['location']}" for e in fdump['evidence'].get(k, [])}))[:300]}
                               for k in keys]), hide_index=True, width="stretch")
    st.subheader("Drivers")
    st.dataframe(pd.DataFrame([{"Driver": d["name"], "Licence": mask(d["driver_id"]), "DOB": mask(d["dob"]) if d["dob"] else "Unresolved / missing",
                                "Licence expiry": d["license_expiry"] or "Unresolved / missing",
                                "Role": d["role"], "CDL years": d["cdl_years_us_canada"], "MVR date": d["mvr"] and d["mvr"]["report_date"],
                                "Valid licence": d["mvr"] and d["mvr"]["valid_us_license"], "Valid CDL": d["mvr"] and d["mvr"]["valid_cdl"],
                                "Points 12m / 3y": d["mvr"] and f"{d['mvr']['points_12_months']} / {d['mvr']['points_3_years']}",
                                "Events": d["mvr"] and "; ".join(f"{e['kind']} {e['occurred_on']} (mph over: {e['mph_over']})" for e in d["mvr"]["events"])}
                               for d in fdump["drivers"]]), hide_index=True, width="stretch")
    st.subheader("Vehicles")
    st.dataframe(pd.DataFrame([{k: v[k] for k in ("vehicle_id", "kind", "year", "make", "vin", "cost_new", "stated_value")} | {"VIN length": len(v["vin"] or "")}
                               for v in fdump["vehicles"]]), hide_index=True, width="stretch")
    st.caption("Cost New is shown separately and is never used as Stated Value.")
    a, b = st.columns(2)
    a.subheader("Loss runs")
    a.dataframe(pd.DataFrame([{k: r[k] for k in ("coverage", "period_start", "period_end", "valuation_date", "paid_only")} for r in fdump["loss_runs"]]), hide_index=True)
    b.subheader("Prior terms (quote form)")
    b.dataframe(pd.DataFrame([{k: t[k] for k in ("start", "end", "coverage", "confirmed")} for t in fdump["prior_terms"]]), hide_index=True)
    claims = [o["value"] for o in extraction["observations"] if o["path"].startswith("claims.")]
    if claims:
        st.subheader("Loss-run claims")
        st.dataframe(pd.DataFrame(claims), hide_index=True, width="stretch")
    st.subheader("IFTA quarters (states with positive-mile rows)")
    st.dataframe(pd.DataFrame([{"Quarter": f"{q['year']} Q{q['quarter']}", "States": ", ".join(q["states"]), "Count": len(q["states"]),
                                "Evidence method": ", ".join(sorted({e["method"] + "/" + e["confidence"] for e in q["evidence"]}))} for q in fdump["ifta_quarters"]]),
                 hide_index=True, width="stretch")

with tabs[3]:
    st.subheader("Missing information")
    st.dataframe(pd.DataFrame(missing), hide_index=True, width="stretch") if missing else st.success("Nothing missing from the tracked list.")
    st.subheader("Conflicts (all values kept with their sources)")
    for c in fdump["conflicts"]:
        state = f"✅ resolved → {c['resolution']}" if c["resolved"] else "⛔ open — canonical value left empty"
        with st.expander(f"{c['path']} · {state}", expanded=not c["resolved"]):
            st.write(c["description"][:600])
            cols = st.columns(len(c["alternatives"]))
            for col, alt in zip(cols, c["alternatives"]):
                with col:
                    shown = mask(alt["value"]) if c["path"].endswith(("dob", "license_number")) else alt["value"]
                    st.markdown(f"**Value: {shown}**")
                    evidence_table(alt["evidence"])

with tabs[4]:
    st.subheader("AI analysis")
    st.caption("AI-generated advice for review. Citation IDs are checked; a reviewer must verify that each explanation matches its sources.")
    st.markdown(f"**Status:** {AI_STATUS.get(ai_result.get('status'), ai_result.get('status'))}" +
                (" — ⚠️ stale: facts changed after this analysis" if ai_result.get("stale_from_run") else ""))
    st.caption(f"{ai_result.get('message', '')} · provider {ai_result.get('provider', 'openai')} · model {ai_result.get('model') or '—'} · prompt {ai_result.get('prompt_version', '—')}")
    if not is_latest:
        st.info("This is a historical run. Select the latest completed run to refresh analysis or make corrections.")
    if st.button("Run / refresh AI analysis for current facts", disabled=not is_latest):
        with st.spinner("Calling the configured model (cached results are reused)…"):
            service.analyze(sid,new_ai())
        st.rerun()
    analysis_run = ai_result.get("run_id") or rid
    sources = store.load(analysis_run, "ai_sources") or {}  # local E-id -> original evidence; never sent
    sent = store.load(analysis_run, "ai_input")
    if sent:
        with st.expander("Exactly what was sent to the provider (pseudonymized allowlist)"):
            st.json(sent, expanded=False)
    out = ai_result.get("output")
    if not out:
        st.info("No AI findings for this run. All deterministic extraction, conflicts and rule results above remain valid without AI.")
    else:
        st.markdown("#### Summary")
        st.write(out["summary"])
        st.markdown("#### Concerns (evidence-linked)")
        st.caption("The model received citation IDs with document aliases, page or cell references and confidence, never source excerpts. "
                   "The source rows below are restored locally from the encrypted run record for this authorized review.")
        for item in out["concerns"]:
            label = "" if item["supported"] else " · ⚠️ no valid citation — unsupported model opinion"
            with st.expander(f"[{item['severity']}] {item['title']} · confidence {item['confidence']}{label}"):
                st.write(item["detail"])
                ids = [i for i in item.get("evidence_ids", []) if i in sources]
                if ids:
                    st.dataframe(pd.DataFrame([{"Citation": i, "Document": sources[i]["document"], "Location": sources[i]["location"],
                                                "Excerpt": sources[i]["excerpt"], "Method": sources[i]["method"], "Confidence": sources[i]["confidence"]}
                                               for i in ids]), hide_index=True, width="stretch")
                else:
                    evidence_table([{"document_id": e["document"], **{k: e[k] for k in ("location", "excerpt", "method", "confidence")}} for e in item["evidence"]])
                    if item["evidence"]:
                        st.caption("Original sources were not stored for this older analysis; only the aliases sent to the model are shown.")
        st.markdown("#### Inconsistencies")
        for item in out["inconsistencies"]:
            st.markdown(f"- {item['description']} (confidence {item['confidence']}{'' if item['supported'] else ', unsupported'})")
        st.markdown("#### Recommended next actions — advisory")
        for a in out["next_actions"]:
            st.markdown(f"- **{a['action']}** ({a['owner']}, confidence {a['confidence']}) — {a['rationale']}")
        st.markdown("#### Industry context — general knowledge, not applicant facts and not Knight rules")
        for n in out["industry_context"]:
            st.markdown(f"- **{n['topic']}:** {n['consideration']}  \n  _Assumptions:_ {n['assumptions']}  \n  _Uncertainty:_ {n['uncertainty']}")
        st.markdown("#### Broker follow-up draft (not sent)")
        st.text_area("Draft", out["broker_followup_draft"], height=200)

with tabs[5]:
    st.subheader("Rule outcomes (every entry shown; one rule can emit several)")
    st.caption("Rules read only validated structured facts. AI text is never an input. Outcomes are recommendations: decline / refer / route.")
    for r in decision["results"]:
        icon = {"pass": "✅", "refer": "🟠", "decline": "🔴"}[r["status"]]
        with st.expander(f"{icon} {r['rule_id']} · {r['status']} · {r['reason'][:140]}"):
            st.write(r["reason"])
            st.caption("Affected fields: " + ", ".join(r["affected_fields"]))
            evidence_table(r["evidence"][:40])

with tabs[6]:
    st.subheader("Structured correction")
    st.caption("Updates the actual fact, keeps the original observations and prior run, then re-runs reconciliation and rules.")
    paths = correctable_paths(facts)
    open_paths = [c.path for c in facts.conflicts if not c.resolved]
    path = st.selectbox("Field", open_paths + [p for p in paths if p not in open_paths],
                        format_func=lambda p: ("⛔ conflict: " if p in open_paths else "") + p)
    conflict = next((c for c in facts.conflicts if c.path == path), None)
    if conflict:
        st.write("Alternatives: " + " | ".join(str(a.value) for a in conflict.alternatives))
    with st.form("correction"):
        value = st.text_input("Corrected value", help="Dates as YYYY-MM-DD; true / false; lists comma-separated (e.g. state codes).")
        reviewer = st.text_input("Reviewer",value=principal.username,disabled=True)
        reason = st.text_area("Reason / source of the correction")
        if st.form_submit_button("Apply correction and rerun rules", disabled=not is_latest):
            parsed = value.strip()
            if parsed.lower() in {"true", "false"}:
                parsed = parsed.lower() == "true"
            elif parsed.lower() in {"none", "null", ""}:
                parsed = None
            try:
                new_rid = service.correct(sid,path,parsed,reason,new_ai(),expected_run_id=rid)
                st.rerun()
            except Exception as exc:
                st.error(f"Correction rejected: {exc}")
    history = store.corrections(sid)
    if history:
        st.subheader("Correction history")
        st.dataframe(pd.DataFrame(history), hide_index=True, width="stretch")

with tabs[7]:
    st.subheader("Run history")
    st.dataframe(pd.DataFrame(runs), hide_index=True, width="stretch")
    st.subheader(f"Stages for {rid}")
    st.dataframe(pd.DataFrame(store.stages(rid)), hide_index=True, width="stretch")
    st.subheader("Intake")
    st.json(store.submission(sid), expanded=False)
    st.dataframe(pd.DataFrame(store.attachments(sid)), hide_index=True, width="stretch")
    events = store.events(sid)
    if events:
        st.dataframe(pd.DataFrame(events), hide_index=True, width="stretch")
    if principal.can("export_redacted") and st.button("Prepare redacted review export"):
        download_link(service.export(sid),f"{sid}-redacted.json","Download redacted review")
    if principal.can("export_sensitive"):
        export_reason=st.text_input("Reason for full decision trace export",max_chars=300)
        if st.button("Prepare sensitive decision trace"):
            try:
                download_link(service.export(sid,sensitive=True,reason=export_reason),f"{sid}-trace.json","Download sensitive decision trace")
            except (ValueError,PermissionError) as exc:
                st.error(str(exc))
    st.caption("Encrypted sensitive fields and files. HMAC-linked audit with an anchor outside the database; local key owners remain trusted.")
    retention_panel(service)
