"""Authenticated Streamlit boundary and default redacted review experience."""
from pathlib import Path
from hashlib import sha256
import base64
import html
import json
import os
import time
import streamlit as st
import pandas as pd

from .security import bootstrap
from .storage import Store
from .review_service import ReviewService


@st.cache_resource
def profile(implementation: str):
    base=Path(implementation)
    vault,auth,private=bootstrap(base,os.environ.get("KNIGHT_PRIVATE_DIR") or None)
    root=Path(os.environ.get("KNIGHT_SECURE_DATA_DIR") or base/"secure_runs").resolve()
    anchor=private/("audit-"+sha256(str(root).encode()).hexdigest()[:16]+".anchor")
    store=Store(root,vault=vault,audit_anchor=anchor)
    return vault,auth,store,private


def login(auth,store):
    current=time.time()
    username=st.session_state.get("auth_user")
    principal=auth.user(username) if username else None
    expired=(current-st.session_state.get("auth_last",0)>900 or current-st.session_state.get("auth_started",0)>3600)
    if principal and not expired:
        st.session_state.auth_last=current
        return principal
    if username:
        store.audit(username,"session_expired")
        st.session_state.clear()
    st.title("Knight Intake · Sign in")
    st.caption("Protected local review. Accounts have viewer, reviewer or administrator permissions.")
    with st.form("sign_in"):
        username=st.text_input("Username",max_chars=64)
        password=st.text_input("Password",type="password",max_chars=256)
        submitted=st.form_submit_button("Sign in",type="primary")
    if submitted:
        principal=auth.authenticate(username.strip(),password)
        store.audit(principal.username if principal else "anonymous","login_success" if principal else "login_failed")
        if principal:
            st.session_state.auth_user=principal.username
            st.session_state.auth_started=st.session_state.auth_last=current
            st.rerun()
        else:
            st.error("Sign-in failed or temporarily locked. Check your credentials and try again later.")
    st.stop()


def access_panel(service):
    p=service.principal
    st.sidebar.caption(f"Signed in: {p.username} · {p.role}")
    if st.sidebar.button("Sign out"):
        service.record("logout")
        st.session_state.clear()
        st.rerun()
    until=st.session_state.get("reveal_until",0)
    if until and until<=time.time():
        service.record("sensitive_view_expired")
        st.session_state.pop("reveal_until",None)
        st.session_state.pop("prepared_export",None)
        until=0
    revealed=until>time.time() and p.can("view_sensitive")
    if revealed:
        st.sidebar.info("Sensitive source access is active for this session (five-minute grant).")
        if st.sidebar.button("Return to redacted view"):
            service.record("sensitive_view_closed")
            st.session_state.pop("reveal_until",None)
            st.session_state.pop("prepared_export",None)
            st.rerun()
    elif p.can("view_sensitive"):
        with st.sidebar.expander("Request sensitive source access"):
            reason=st.text_input("Reason for accessing personal information",max_chars=300)
            if st.button("Unlock source review for five minutes"):
                try:
                    service.reveal(reason)
                    st.session_state.reveal_until=time.time()+300
                    st.rerun()
                except (ValueError,PermissionError) as exc:
                    st.error(str(exc))
    return revealed


def download_link(data: bytes,filename: str,label: str):
    # Inline data avoids unauthenticated Streamlit media/download endpoints.
    encoded=base64.b64encode(data).decode()
    st.markdown(f'<a download="{html.escape(filename,quote=True)}" href="data:application/json;base64,{encoded}">{html.escape(label)}</a>',unsafe_allow_html=True)


def retention_panel(service):
    if not service.principal.can("retention"):
        return
    with st.expander("Administrator · retention and legal holds"):
        st.caption("Preview first. Only expired submissions without a legal hold can be deleted. No automatic deletion is enabled.")
        if st.session_state.get("retention_notice"):
            st.success(st.session_state.pop("retention_notice"))
        days=st.number_input("Retention period (days)",min_value=1,max_value=3650,value=30)
        ids=service.retention_preview(int(days))
        st.write(f"Eligible expired submissions: {len(ids)}")
        if ids:
            st.write(ids)
        subs=[s["id"] for s in service.store.submissions()]
        if subs:
            sid=st.selectbox("Submission for legal hold",subs)
            cols=st.columns(2)
            if cols[0].button("Place legal hold"):
                service.legal_hold(sid,True);st.rerun()
            if cols[1].button("Remove legal hold"):
                service.legal_hold(sid,False);st.rerun()
        confirmation=st.text_input("Type DELETE EXPIRED to confirm")
        reason=st.text_input("Deletion reason",max_chars=300)
        if st.button("Delete the eligible expired submissions",disabled=not ids):
            try:
                count=service.purge_expired(ids,int(days),confirmation=confirmation,reason=reason)
                st.session_state.pop("sid",None)
                st.session_state.retention_notice=f"Deleted {count} expired submission(s) and cleared derived caches."
                st.rerun()
            except (ValueError,PermissionError) as exc:
                st.error(str(exc))
        st.write("Audit integrity:","Verified" if service.store.verify_audit() else "FAILED")


def redacted_review(service,sid):
    st.title("Commercial auto intake review")
    st.caption("Redacted view. Original documents, personal identifiers and raw exports require additional permission.")
    safe=service.safe_view(sid)
    if not safe:
        st.info("No completed run is available.")
        return
    p=safe["payload"]
    cols=st.columns(4)
    for col,label,value in zip(cols,["Rule outcome","Provisional team","Documents","AI status"],
                               [safe["rule_outcome"],safe["route"],safe["document_count"],safe["ai_status"]]):
        col.metric(label,value)
    tabs=st.tabs(["Protected facts","Documents","Rules","AI findings","AI input preview","Security"])
    with tabs[0]:
        st.subheader("Drivers (pseudonymized)")
        st.dataframe(pd.DataFrame(p["drivers"])[["driver_ref","role","age_at_application","cdl_years"]],hide_index=True)
        st.subheader("Vehicles (pseudonymized)")
        st.dataframe(pd.DataFrame(p["vehicles"]),hide_index=True)
        st.subheader("Conflicts awaiting review")
        st.json(p["conflicts"],expanded=False)
        st.subheader("Missing information")
        st.write(p["missing_fields"])
    with tabs[1]:
        st.dataframe(pd.DataFrame(safe["document_inventory"]),hide_index=True,width="stretch")
        st.info("Names, file names, scans and OCR text are restricted to authorized source review.")
    with tabs[2]:
        st.dataframe(pd.DataFrame(p["rules"]["results"]),hide_index=True,width="stretch")
    with tabs[3]:
        out=safe.get("ai_output")
        st.caption(f"Provider: {safe.get('ai_provider') or 'Not run'} · Model: {safe.get('ai_model') or 'Not run'}")
        st.caption("Advisory output generated from the pseudonymized view below. It cannot change facts, conflicts or rule outcomes."
                   +(" Stale: facts changed after this analysis." if safe.get("ai_stale") else ""))
        if not out:
            st.info("No AI findings for this run. Deterministic facts, conflicts and rule outcomes do not depend on AI.")
        else:
            st.write(out["summary"])
            for item in out["concerns"]:
                refs=", ".join(sorted({f"{e['document']} {e['location']}" for e in item.get("evidence",[])})) or "no valid citation"
                st.markdown(f"- **[{item['severity']}] {item['title']}** · confidence {item['confidence']} · cites {refs}"
                            +("" if item.get("supported") else " · ⚠️ unsupported model opinion"))
    with tabs[4]:
        st.caption("This is the allowlisted view used for AI analysis. Names, full identifiers, filenames, source excerpts and raw scans are excluded.")
        st.json({"payload":p,"evidence_catalogue":safe["source_catalogue"]},expanded=False)
    with tabs[5]:
        st.write("Encrypted originals, sensitive database fields, OCR cache and AI cache.")
        st.write("Roles enforced server-side; sensitive access and export preparation are audited.")
        st.write("Audit integrity:","Verified" if service.store.verify_audit() else "FAILED")
        st.caption("The local key is protected by OS permissions. Someone controlling this OS account and key can still access the data. Production needs external key management and identity controls.")
        if service.principal.can("export_redacted") and st.button("Prepare redacted export"):
            data=service.export(sid)
            download_link(data,"redacted-review.json","Download redacted review")
        retention_panel(service)
