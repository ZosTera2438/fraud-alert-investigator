"""Alerts page: pick an alert, run the investigation, review evidence, approve or reject a block."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx
import streamlit as st
from common import API, client

# Alert status in the database → (label, colour). Colours are Streamlit's named palette, so they work in both themes.
STATUS = {
    "open": ("Open", "blue"),
    "escalated": ("Escalated", "orange"),
    "closed_blocked": ("Blocked", "red"),
    "closed_allowed": ("Allowed", "green"),
}
DECISION_COLOR = {"allow": "green", "escalate": "orange", "block": "red"}
CHANNEL = {"card_not_present": "Online", "card_present": "In person"}
TOOL_STATUS = {"success": "✅ ok", "error": "❌ error", "cancelled": "⛔ cancelled"}
BANDS = "allow under 40 · escalate 40–74 · block 75+"
RETRIED_LABEL = "↻ schema check, retried"


# ---------------------------------------------------------------- helpers
def _detail(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("detail", resp.text))
    except ValueError:
        return resp.text


def _queue_answer(approved: bool) -> None:
    """Button callback: runs before the next script run, so the answer is sent exactly once."""
    st.session_state["answer"] = {
        "approved": approved,
        "approver": st.session_state.get("approver") or "analyst",
        "note": st.session_state.get("note", ""),
    }


def _status(status: str) -> tuple[str, str]:
    return STATUS.get(status, (status.replace("_", " ").capitalize(), "gray"))


def _humanize(rule: str) -> str:
    return rule.replace("_", " ").capitalize()


def _when(value: str | None) -> str:
    if not value:
        return "–"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d %b %Y, %H:%M UTC")
    except ValueError:
        return value


def _retried(rows: list[tuple[str | None, str]]) -> set[int]:
    """Indexes of failed ReportDraft attempts that a later attempt fixed.

    The report draft is structured output: when the model's draft breaks the schema, Strands sends the
    validation error back and the model tries again. A failure followed by a success is a retry, not an error.
    """
    done = False
    fixed: set[int] = set()
    for i in range(len(rows) - 1, -1, -1):
        tool, status = rows[i]
        if tool != "ReportDraft":
            continue
        if status == "success":
            done = True
        elif status == "error" and done:
            fixed.add(i)
    return fixed


def _ids(ids: list[str]) -> str:
    return " ".join(f"`{e}`" for e in ids)


def _findings(container: Any, title: str, findings: list[dict[str, Any]], empty: str) -> None:
    container.markdown(f"**{title}**")
    if not findings:
        container.caption(empty)
    for f in findings:
        container.markdown(f"- {f['text']}" + (f"  \n  {_ids(f['evidence_ids'])}" if f["evidence_ids"] else ""))


# ---------------------------------------------------------------- data
try:
    health = client.get("/health").json()
except httpx.HTTPError:
    st.error(f"API not reachable at {API}. Start it with `uv run uvicorn fraud_investigator.api.app:app`.")
    st.stop()
pending = client.get("/approvals").json()
alerts = client.get("/alerts").json()
by_id = {a["id"]: a for a in alerts}

# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.markdown(f"### :material/gavel: Approval queue ({len(pending)})")
    if not pending:
        st.caption("Nothing is waiting for an analyst.")
    for p in pending:
        req = p.get("request") or {}
        amount = f"{req['amount']:,.2f} {req.get('currency', '')}" if req.get("amount") is not None else ""
        if st.button(
            f"{p['alert_id']} · {req.get('decision', '?')} · score {p.get('risk_score')} · {amount}",
            key=f"p-{p['alert_id']}",
            icon=":material/priority_high:",
            use_container_width=True,
        ):
            st.session_state["alert_id"] = p["alert_id"]

    st.divider()
    st.markdown("### :material/filter_list: Alerts")
    counts = {key: sum(1 for a in alerts if a["status"] == key) for key in STATUS}
    # Options are stable keys; only the displayed label carries the count, which changes as alerts close.
    choice = st.radio(
        "Status",
        ["all", *STATUS],
        format_func=lambda k: f"All ({len(alerts)})" if k == "all" else f"{STATUS[k][0]} ({counts[k]})",
        key="status_filter",
        label_visibility="collapsed",
    )
    query = st.text_input("Search", placeholder="Alert ID, rule or amount", key="query").strip().lower()

    st.divider()
    st.caption(
        f"Model: **{health['model_provider']}** · `{health['model_id']}`  \n"
        f"Tools over **{health['tool_transport']}** · API `{API}`"
    )

# ---------------------------------------------------------------- alert picker
st.title("Fraud alert console")
st.caption("Investigate a card fraud alert, review the evidence, and approve or reject what the agent recommends.")

ids = [
    a["id"]
    for a in alerts
    if (choice == "all" or a["status"] == choice)
    and (not query or query in f"{a['id']} {a['trigger_rule']} {a['amount']:.2f}".lower())
]
# A queue click jumps to that alert even if the current filter hides it.
if (jump := st.session_state.pop("alert_id", None)) in by_id:
    if jump not in ids:
        ids.insert(0, jump)
    st.session_state["alert_select"] = jump
if not ids:
    st.info("No alerts match this filter.")
    st.stop()


def _label(alert_id: str) -> str:
    a = by_id[alert_id]
    return f"{a['id']} · {_humanize(a['trigger_rule'])} · {a['amount']:,.2f} AUD · {_status(a['status'])[0]}"


# Options are alert IDs (stable); the label shows the status, which changes after an approval. Keying the
# widget on labels would reset the selection to the first alert whenever a status changed.
alert_id = st.selectbox("Alert", ids, format_func=_label, key="alert_select")
alert = client.get(f"/alerts/{alert_id}").json()
txn = alert["transaction"]
summary = by_id[alert_id]

# ---------------------------------------------------------------- alert card
existing = client.get(f"/runs/{alert_id}")
paused = existing.status_code == 200 and existing.json().get("status") == "awaiting_approval"
with st.container(border=True):
    head, amount_col, facts, actions = st.columns([2.2, 1.4, 3.2, 1.6], vertical_alignment="center")
    label, color = ("Awaiting approval", "orange") if paused else _status(summary["status"])
    head.markdown(f"#### {alert_id}")
    head.markdown(f":{color}-badge[{label}] :gray-badge[{_humanize(alert['trigger_rule'])}]")
    amount_col.metric("Amount", f"{txn['amount']:,.2f} {txn['currency']}")
    facts.markdown(
        f"**Customer** `{alert['customer_id']}` · **Merchant** `{txn['merchant_id']}`  \n"
        f"**Channel** {CHANNEL.get(txn['channel'], txn['channel'])} · **Country** {txn['country']}"
        + (f" · **Device** `{txn['device_id']}`" if txn.get("device_id") else "")
        + f"  \n**When** {_when(txn['timestamp'])}"
    )
    investigate = actions.button(
        "Investigate again" if existing.status_code == 200 else "Investigate",
        type="primary",
        icon=":material/search:",
        use_container_width=True,
    )
    if actions.button("Refresh", icon=":material/refresh:", use_container_width=True):
        st.rerun()

if flash := st.session_state.pop("flash", None):
    getattr(st, flash[0])(flash[1])

run = None
if investigate:
    with st.spinner("Investigating: two agents gather evidence, then code scores it (20 to 30 seconds live)..."):
        resp = client.post(f"/alerts/{alert_id}/investigate")
    if resp.status_code != 200:
        st.error(_detail(resp))
        st.stop()
    run = resp.json()
elif existing.status_code == 200:
    run = existing.json()

if not run:
    st.info(
        "Not investigated yet. **Investigate** runs the investigator agent over five read-only tools, scores the "
        "evidence in code, and asks the decision agent for a recommendation.",
        icon=":material/info:",
    )
    st.stop()

# ---------------------------------------------------------------- decision banner and numbers
risk = run.get("risk") or {}
report = run.get("report")
metrics = run.get("metrics") or {}
score, band = risk.get("score"), risk.get("band", "–")
awaiting = run["status"] == "awaiting_approval"
req = run.get("pending_approval") or {}

with st.container(border=True):
    if awaiting:
        decision = req.get("decision", "?")
        st.markdown(
            f"### :orange[:material/hourglass_top:] The agent recommends :{DECISION_COLOR.get(decision, 'gray')}"
            f"[**{decision.upper()}**]"
        )
        st.caption("Nothing happens to the card until an analyst approves. Review the evidence, then decide below.")
    elif report:
        rec = report["recommendation"]
        st.markdown(f"### Recommendation: :{DECISION_COLOR.get(rec, 'gray')}[**{rec.upper()}**]")
        source = report["decision_source"].replace("_", " ")
        st.markdown(
            f":gray-badge[{report['confidence']} confidence] :gray-badge[decided by: {source}]"
            + (f" :gray-badge[case {run['case_id']}]" if run.get("case_id") else "")
        )
    else:
        st.markdown(f"### Status: {run['status']}")
    if score is not None:
        st.progress(min(max(score, 0), 100) / 100, text=f"Risk score **{score}** / 100 · **{band}** band ({BANDS})")
    if risk.get("incomplete"):
        missing = ", ".join(risk.get("missing_sources", []) + risk.get("failed_sources", []))
        st.warning(
            f"Evidence is incomplete ({missing}), so escalate is the only allowed decision.", icon=":material/report:"
        )

evidence = run.get("evidence") or {}
ok_sources = sum(1 for e in evidence.values() if e["status"] == "ok")
cost = metrics.get("cost_aud")
m = st.columns(5)
m[0].metric("Risk score", "–" if score is None else f"{score}/100", border=True)
m[1].metric(
    "Evidence",
    f"{ok_sources}/{len(evidence)} ok",
    border=True,
    help="Evidence records returned by the tools; failed lookups count against the total.",
)
m[2].metric("Tool calls", metrics.get("tool_calls", len(run.get("tool_calls", []))), border=True)
m[3].metric("Latency", f"{metrics['latency_ms'] / 1000:.1f} s" if metrics.get("latency_ms") else "–", border=True)
m[4].metric(
    "Cost",
    "unknown" if cost is None else f"{cost:.4f} AUD",
    border=True,
    help="List price of the tokens used. Unknown when the model has no price in settings.yaml.",
)

# ---------------------------------------------------------------- approval
if awaiting:
    with st.container(border=True):
        st.markdown("#### :material/gavel: Analyst decision")
        st.markdown(f"> {req.get('rationale', '')}")
        if req.get("cited_evidence_ids"):
            st.markdown(f"Cited evidence: {_ids(req['cited_evidence_ids'])}")
        answer = st.session_state.pop("answer", None)
        busy = answer is not None  # inputs stay disabled while the answer is being processed
        n1, n2 = st.columns([1, 2])
        n1.text_input("Your name", value="analyst", key="approver", disabled=busy)
        n2.text_input("Note", key="note", disabled=busy, placeholder="Optional: why you approve or reject")
        b1, b2, _ = st.columns([1, 1, 2])
        decision = req.get("decision", "?")
        b1.button(
            f"Approve {decision}",
            type="primary",
            icon=":material/check:",
            on_click=_queue_answer,
            args=(True,),
            disabled=busy,
            use_container_width=True,
        )
        b2.button(
            "Reject (escalate instead)",
            icon=":material/close:",
            on_click=_queue_answer,
            args=(False,),
            disabled=busy,
            use_container_width=True,
        )
        st.caption("Reject sends the alert to the escalation queue with your note; it never blocks the card.")
        if answer:
            verb = "Approving" if answer["approved"] else "Rejecting"
            wait = f"{verb}: the decision agent is finishing the report (10 to 30 seconds on a live model)..."
            with st.spinner(wait):
                resp = client.post(f"/runs/{alert_id}/approval", json=answer)
            if resp.status_code == 200:
                done = resp.json()
                final = (done.get("report") or {}).get("recommendation", "?")
                message = f"Answer recorded. Final decision: {final}, case {done['case_id']}."
                st.session_state["flash"] = ("success", message)
            else:
                st.session_state["flash"] = ("error", f"Answer not applied: {_detail(resp)}")
            st.rerun()

# ---------------------------------------------------------------- details
tab_report, tab_score, tab_tools, tab_audit, tab_metrics = st.tabs(
    [
        ":material/description: Report",
        ":material/bar_chart: Score breakdown",
        ":material/build: Tool calls",
        ":material/history: Audit log",
        ":material/speed: Metrics",
    ]
)

with tab_report:
    if report:
        st.markdown(report["analyst_summary"])
        left, right = st.columns(2, gap="large")
        _findings(left, "Key findings", report["key_findings"], "No findings recorded.")
        _findings(right, "Mitigating factors", report["mitigating_factors"], "None found.")
        for n in report.get("notes", []):
            st.caption(f":material/info: {n}")
    elif awaiting:
        st.info("The full report is written after the analyst answers. Meanwhile, this is what drove the score.")
        for s in sorted((s for s in risk.get("signals", []) if s["fired"]), key=lambda s: -abs(s["points"])):
            st.markdown(
                f"- **{s['name'].replace('_', ' ')}** ({s['points']:+d}): {s['detail']}"
                + (f"  `{s['evidence_id']}`" if s.get("evidence_id") else "")
            )
    if run.get("errors"):
        with st.expander("Errors during the run"):
            for e in run["errors"]:
                st.code(e)

with tab_score:
    signals = risk.get("signals", [])
    show_all = st.toggle("Show signals that did not fire", key="show_all_signals")
    rows = [
        {
            "Signal": s["name"].replace("_", " "),
            "Kind": s["kind"],
            "Points": s["points"],
            "Evidence": s.get("evidence_id") or "",
            "Detail": s["detail"],
            "Fired": s["fired"],
        }
        for s in signals
        if show_all or s["fired"]
    ]
    if rows:
        st.dataframe(
            rows,
            hide_index=True,
            use_container_width=True,
            column_config={
                "Points": st.column_config.NumberColumn(format="%+d", width="small"),
                "Fired": st.column_config.CheckboxColumn(width="small"),
                "Kind": st.column_config.TextColumn(width="small"),
                "Detail": st.column_config.TextColumn(width="large"),
            },
        )
    else:
        st.caption("No signals fired.")
    st.caption(
        f"Scoring rules {risk.get('scoring_version', '')} from config/scoring.yaml. Bands: {BANDS}. "
        "The score comes from code reading raw tool data, never from the model."
    )

with tab_tools:
    calls = run.get("tool_calls", [])
    retried = _retried([(c["tool"], c["status"]) for c in calls])
    st.dataframe(
        [
            {
                "Agent": c["agent"],
                "Tool": c["tool"],
                "Status": RETRIED_LABEL if i in retried else TOOL_STATUS.get(c["status"], c["status"]),
                "Evidence": ", ".join(c.get("evidence_ids") or []),
                "ms": c.get("duration_ms"),
                "Arguments": c.get("arguments"),
            }
            for i, c in enumerate(calls)
        ],
        hide_index=True,
        use_container_width=True,
        column_config={
            "Status": st.column_config.TextColumn(width="medium"),
            "Evidence": st.column_config.TextColumn(width="medium"),
            "ms": st.column_config.NumberColumn("Duration (ms)", format="%.0f", width="small"),
            "Arguments": st.column_config.JsonColumn(width="large"),
        },
    )
    st.caption("The investigator only has read-only tools. The decision agent's only tool is submit_decision.")
    if retried:
        st.caption(
            f"{RETRIED_LABEL}: the report draft broke the report schema (for example a summary over 800 "
            "characters), so it was sent back to the model, which fixed it on the next attempt."
        )

with tab_audit:
    audit = client.get(f"/audit/{alert_id}").json()
    # The audit log keeps every run of this alert; a retry only counts within the same run, so restart the
    # scan at each intake row.
    starts = [i for i, r in enumerate(audit) if r["step"] == "intake"] or [0]
    audit_retried: set[int] = set()
    for a, b in zip(starts, [*starts[1:], len(audit)], strict=True):
        audit_retried |= {a + i for i in _retried([(r["tool"], r["result_status"]) for r in audit[a:b]])}
    st.dataframe(
        [
            {
                "Time": _when(r["timestamp"]),
                "Step": r["step"],
                "Tool": r["tool"] or "",
                "Status": "error, retried" if i in audit_retried else r["result_status"],
                "Detail": r["detail"] or "",
                "Trace": r.get("trace_id") or "",
            }
            for i, r in enumerate(audit)
        ],
        hide_index=True,
        use_container_width=True,
        column_config={"Detail": st.column_config.TextColumn(width="large")},
    )

with tab_metrics:
    c = st.columns(4)
    c[0].metric("Input tokens", f"{metrics.get('input_tokens', 0):,}")
    c[1].metric("Output tokens", f"{metrics.get('output_tokens', 0):,}")
    c[2].metric("Policy rejections", metrics.get("policy_rejections", 0))
    c[3].metric("Budget breached", metrics.get("budget_breached") or "no")
    st.caption(
        f"Model `{metrics.get('model_id', '–')}`"
        + (" · fell back to the second model" if metrics.get("model_fallback") else "")
        + (" · traces " + ", ".join(f"`{t}`" for t in run.get("trace_ids", [])) if run.get("trace_ids") else "")
    )
    events = run.get("guardrail_events") or []
    if events:
        st.markdown("**Controls that fired**")
        st.dataframe(
            [{"Time": _when(e["at"]), "Control": e["name"], "Detail": e["detail"]} for e in events],
            hide_index=True,
            use_container_width=True,
            column_config={"Detail": st.column_config.TextColumn(width="large")},
        )
    with st.expander("All metrics (raw)"):
        st.json(metrics)
