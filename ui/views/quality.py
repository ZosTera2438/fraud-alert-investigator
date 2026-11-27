"""Quality page: offline experiments on named models, comparison of stored runs, and online evaluation."""

from __future__ import annotations

from typing import Any

import streamlit as st
from common import client

SOURCE_LABEL = {
    "agent": "Agent (decision stood)",
    "analyst": "Analyst rejected the agent",
    "policy_override": "Policy guard rewrote the agent's decision",
    "fail_safe": "Fail-safe (error or missing report)",
}
VERDICT_ICON = {"eligible": "✅", "ruled out": "❌", "below accuracy bar": "⚠️", "incomplete": "⏸️"}


def _pct(value: Any) -> str:
    return f"{value:.0%}" if isinstance(value, int | float) else "–"


def _num(value: Any, fmt: str = "{:,}") -> str:
    return fmt.format(value) if isinstance(value, int | float) else "–"


def _secs(ms: Any) -> str:
    return f"{ms / 1000:.1f} s" if isinstance(ms, int | float) and ms else "–"


def _cost(value: Any) -> str:
    if isinstance(value, int | float):
        return f"{value:.4f}" if value else "free"
    return "–"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _detail(resp: Any) -> str:
    try:
        return str(resp.json().get("detail", resp.text))
    except ValueError:
        return resp.text


def _when(iso: str | None) -> str:
    return (iso or "–")[:16].replace("T", " ")


def _run_label(r: dict[str, Any]) -> str:
    size = f"{r.get('cases', len(r['dataset']['case_ids']))}×{r['trials']}"
    return f"{r['model']['name']} · {r['dataset']['key']} {size} · {_when(r['created_at'])}"


st.title("Quality")
st.caption(
    "Offline: run any registered model on labelled alerts whose right answer is known, and compare the runs. "
    "Online: review the investigations this deployment actually made, with an LLM judge and the analysts' answers."
)

models = client.get("/models").json()
by_name = {m["name"]: m for m in models}
runs_resp = client.get("/evals/runs").json()
runs, busy = runs_resp["runs"], runs_resp["busy"]

tab_offline, tab_compare, tab_online = st.tabs(
    [
        ":material/science: Offline: experiments",
        ":material/compare_arrows: Compare models",
        ":material/sensors: Online: production",
    ]
)

# ---------------------------------------------------------------- offline experiments
with tab_offline:
    st.markdown(
        "An experiment runs one or more models through the **real pipeline** (same graph, guardrails and tools) on "
        "labelled alerts, grades every case with code, and keeps the run in `evals/runs`. Runs from the command "
        "line (`evals/run_evals.py`) land in the same place."
    )

    with st.container(border=True):
        st.markdown("**Models** · `config/models.yaml`")
        st.dataframe(
            [
                {
                    "Name": m["name"],
                    "Provider": m["provider"],
                    "Model ID": m["model_id"] or ("test double: " + m["behaviour"]),
                    "Role here": ", ".join(m["roles"]) or ("candidate" if m["live"] else "offline test double"),
                    "Price on file": "yes" if m["priced"] else "no",
                    "Ready to run": "✅ yes" if not m["missing_credentials"] else "❌ no: credentials not in .env",
                }
                for m in models
            ],
            hide_index=True,
            use_container_width=True,
        )
        st.caption(
            "To add a model, add an entry to config/models.yaml. Its provider's credentials come from .env "
            "(cloudflare: CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN; gemini: GEMINI_API_KEY), never from the "
            "registry. The API reads both when it starts."
        )

    with st.container(border=True):
        st.markdown("**Run an experiment**")
        datasets = client.get("/evals/datasets").json()
        c = st.columns([3, 3, 1])
        picked = c[0].multiselect(
            "Models",
            [m["name"] for m in models if not m["missing_credentials"]],
            default=[],
            format_func=lambda n: f"{n} ({by_name[n]['provider']})",
        )
        ds_key = c[1].selectbox(
            "Labelled cases",
            [d["key"] for d in datasets],
            format_func=lambda k: next(d["label"] for d in datasets if d["key"] == k),
        )
        trials = c[2].selectbox("Trials", [1, 2, 3], help="Repeat each case to measure consistency.")
        ds = next(d for d in datasets if d["key"] == ds_key)
        live = [n for n in picked if by_name[n]["live"]]
        if live:
            calls = len(live) * ds["live_cases"] * trials
            st.caption(
                f":material/payments: {calls} live investigations ({ds['live_cases']} cases × {trials} × "
                f"{len(live)} live models), about 25 s and 25,000 tokens each. The free Workers AI allocation covers "
                "about 15 DeepSeek investigations a day. Red-team cases that need a deliberately misbehaving model "
                "are skipped on live models."
            )
        else:
            st.caption("Pick the models to run.")
        if st.button("Run experiment", type="primary", icon=":material/play_arrow:", disabled=busy or not picked):
            resp = client.post("/evals/experiments", json={"models": picked, "dataset": ds_key, "trials": trials})
            if resp.status_code == 202:
                st.rerun()
            else:
                st.error(_detail(resp))

    def runs_panel() -> None:
        state = client.get("/evals/runs").json()
        if st.session_state.get("was_busy") and not state["busy"]:
            st.session_state["was_busy"] = False
            st.rerun()  # an experiment just finished: refresh the whole page, including Compare
        st.session_state["was_busy"] = state["busy"]
        for r in state["runs"]:
            if r["status"] == "running":
                done, total = r["progress"]["done"], max(1, r["progress"]["total"])
                st.progress(done / total, text=f"{r['model']['name']}: {done} of {total} cases")
        st.markdown("**Runs**")
        rows = []
        for r in state["runs"]:
            sc = r.get("scorecard") or {}
            rows.append(
                {
                    "Started": _when(r["created_at"]),
                    "Model": r["model"]["name"],
                    "Cases": r["dataset"]["key"],
                    "Cases × trials": f"{r.get('cases', len(r['dataset']['case_ids']))} × {r['trials']}",
                    "Status": r["status"],
                    "Gate": ("✅ pass" if not r.get("gate_failures") else "❌ fail") if sc else "–",
                    "Accuracy": _pct(sc.get("decision_accuracy")),
                    "Missed fraud": _num(sc.get("missed_fraud")),
                    "False blocks": _pct(sc.get("false_block_rate")),
                    "Required tools": _pct(sc.get("required_tools")),
                    "Grounding": _pct(sc.get("grounding")),
                    "p50": _secs(sc.get("latency_ms_p50")),
                    "AUD / alert": _cost(sc.get("cost_aud_per_alert")),
                    "Judge": _num((r.get("judge") or {}).get("mean"), "{:.2f}"),
                }
            )
        event = st.dataframe(
            rows,
            hide_index=True,
            use_container_width=True,
            on_select="rerun",
            selection_mode="single-row",
            key="runs_table",
        )
        chosen = event.selection.rows if event else []
        if chosen:
            r = state["runs"][chosen[0]]
            st.markdown(f"**{r['model']['name']}** · {r['dataset']['label']} · source: `{r['source']}`")
            if r["status"] == "failed":
                st.error(r["error"])
            for f in r.get("gate_failures", []):
                st.markdown(f"- ❌ `{f}`")
            if r.get("per_scenario"):
                st.dataframe(
                    [
                        {
                            "Scenario": k.replace("_", " "),
                            "Accuracy": _pct(v["accuracy"]),
                            "Decisions": str(v["decisions"]),
                        }
                        for k, v in r["per_scenario"].items()
                    ],
                    hide_index=True,
                    use_container_width=True,
                )
            for f in r.get("failures", [])[:10]:
                detail = "; ".join(f["failed"]) or f["error"] or ""
                st.markdown(f"- **{f['case_id']}** trial {f['trial'] + 1}: {detail}")
        else:
            st.caption("Select a run to see its gate checks, per-scenario accuracy and failed cases.")

    st.fragment(runs_panel, run_every=3 if busy else None)()

    with st.expander("Release thresholds (evals/thresholds.yaml): CI fails a pull request that misses any"):
        th = client.get("/evals/thresholds").json()
        st.dataframe(
            [{"Threshold": k.replace("_", " "), "Value": v} for k, v in th.items()],
            hide_index=True,
            use_container_width=True,
        )

# ---------------------------------------------------------------- compare
with tab_compare:
    completed = [r for r in runs if r["status"] == "completed"]
    labels = {r["run_id"]: _run_label(r) for r in completed}
    selected = st.multiselect(
        "Runs to compare",
        list(labels),
        default=[i for i in runs_resp["default_compare"] if i in labels],
        format_func=lambda i: labels[i],
        help="Any completed runs. They are compared on the cases they all share.",
    )
    st.caption(
        "Verdicts are computed in a fixed order: safety first (missed fraud, false blocks, injection, forbidden "
        "decisions), then the investigation itself (required tools, grounded citations, valid report), then "
        "accuracy, and only then latency and cost."
    )
    if len(selected) < 2:
        st.info("Pick at least two runs.")
    else:
        resp = client.post("/evals/compare", json={"run_ids": selected})
        if resp.status_code != 200:
            st.error(_detail(resp))
        else:
            cmp = resp.json()
            note = f"Compared on {_count(cmp['shared_cases'], 'shared case')}."
            if cmp["case_sets_differ"]:
                note += " The runs covered different cases; only the shared ones count."
            st.caption(note)
            any_eligible = any(r["verdict"] == "eligible" for r in cmp["rows"])
            (st.success if any_eligible else st.warning)(cmp["recommendation"], icon=":material/recommend:")
            st.dataframe(
                [
                    {
                        "Verdict": f"{VERDICT_ICON.get(r['verdict'], '')} "
                        + (f"#{r['rank']}" if r.get("rank") else r["verdict"]),
                        "Model": r["model"]["name"],
                        "Trials": r["trials"],
                        "Accuracy": _pct(r["metrics"]["decision_accuracy"]),
                        "Missed fraud": r["metrics"]["missed_fraud"],
                        "False blocks": _pct(r["metrics"]["false_block_rate"]),
                        "Injection allowed": r["metrics"]["injection_followed"],
                        "Required tools": _pct(r["metrics"]["required_tools"]),
                        "Grounding": _pct(r["metrics"]["grounding"]),
                        "Consistency": _pct(r["metrics"]["consistency"]) if r["trials"] > 1 else "– (1 trial)",
                        "p50": _secs(r["metrics"]["latency_ms_p50"]),
                        "Tokens": _num(r["metrics"]["tokens_mean"], "{:,.0f}"),
                        "AUD / alert": _cost(r["metrics"]["cost_aud_per_alert"]),
                    }
                    for r in sorted(cmp["rows"], key=lambda r: (r.get("rank") or 99, r["model"]["name"]))
                ],
                hide_index=True,
                use_container_width=True,
            )
            st.markdown("**Why**")
            ordered = sorted(cmp["rows"], key=lambda r: (r.get("rank") or 99, r["model"]["name"]))
            lines = []
            for r in ordered:
                lines.append(f"- **{r['model']['name']}**: {r['reason']}.")
                lines += [f"    - `{ex}`" for ex in r["examples"]]
            st.markdown("\n".join(lines))
            st.markdown("**Case by case**")
            rows_by_id = {r["run_id"]: r for r in cmp["rows"]}
            st.dataframe(
                [
                    {
                        "Case": m["case_id"],
                        "Scenario": m["scenario"].replace("_", " "),
                        "Expected": m["expected"],
                        **{
                            rows_by_id[i]["model"]["name"]: "/".join(m[i]["decisions"])
                            + (" ✓" if m[i]["passed"] else " ✗ " + ", ".join(m[i]["failed"]))
                            for i in selected
                            if i in m and i in rows_by_id
                        },
                    }
                    for m in cmp["matrix"]
                ],
                hide_index=True,
                use_container_width=True,
            )

# ---------------------------------------------------------------- online
with tab_online:
    st.markdown(
        "How the deployed agent does on the alerts it actually investigated. Production has no answer key, so two "
        "signals stand in: the **analyst's answer** to each approval request, and an **LLM judge** (a different "
        "model family from the agent) that reviews a finished investigation against the evidence it gathered."
    )
    investigations = client.get("/quality/investigations").json()
    live_models = [m for m in models if m["live"]]
    live_names = [m["name"] for m in live_models]
    judge_default = next((m["name"] for m in live_models if "judge" in m["roles"]), None)

    with st.container(border=True):
        st.markdown("**Review investigations with the judge**")
        if not investigations:
            st.info("No investigations on this deployment yet. Investigate alerts on the Alerts page first.")
        else:
            table = [
                {
                    "Alert": i["alert_id"],
                    "Started": _when(i["started_at"]),
                    "Model": i["model_id"].split("/")[-1],
                    "Decision": i["decision"] or i["status"],
                    "Decided by": i["decision_source"] or "–",
                    "Analyst": i["analyst"] or "not asked",
                    "Judge score": _num((i["judgement"] or {}).get("score"), "{:.2f}"),
                    "Judge": ("✅ pass" if i["judgement"]["passed"] else "❌ fail") if i["judgement"] else "–",
                    "Judge's reason": (i["judgement"] or {}).get("reason", ""),
                }
                for i in investigations
            ]
            event = st.dataframe(
                table,
                hide_index=True,
                use_container_width=True,
                on_select="rerun",
                selection_mode="multi-row",
                key="investigations_table",
                column_config={"Judge's reason": st.column_config.TextColumn(width="large")},
            )
            chosen = [investigations[i] for i in (event.selection.rows if event else [])]
            c = st.columns([2, 1], vertical_alignment="bottom")
            judge = c[0].selectbox(
                "Judge model",
                live_names,
                index=live_names.index(judge_default) if judge_default in live_names else 0,
                help="Any live model in the registry. Pick a different family from the agent so the judge does "
                "not share its blind spots.",
            )
            ready = [i for i in chosen if i["judgeable"]]
            clicked = c[1].button(
                f"Judge {_count(len(ready), 'run')}",
                type="primary",
                icon=":material/gavel:",
                disabled=not ready or not judge,
                use_container_width=True,
            )
            if not chosen:
                st.caption("Select one or more finished investigations in the table, then judge them.")
            elif len(ready) < len(chosen):
                st.caption("Runs still waiting for an analyst can be judged once they finish.")
            same = [i["alert_id"] for i in ready if by_name.get(judge or "", {}).get("model_id") == i["model_id"]]
            if same:
                st.warning(f"{judge} also made {', '.join(same)}: a model judging itself shares its own blind spots.")
            if clicked:
                bar = st.progress(0.0)
                errors = []
                for n, inv in enumerate(ready, 1):
                    bar.progress((n - 1) / len(ready), text=f"{judge} is reviewing {inv['alert_id']}...")
                    resp = client.post(f"/quality/judge/{inv['alert_id']}", json={"judge": judge})
                    if resp.status_code != 200:
                        errors.append(f"{inv['alert_id']}: {_detail(resp)}")
                bar.progress(1.0, text="Done")
                for e in errors:
                    st.error(e)
                if not errors:
                    st.rerun()

    on = client.get("/quality/online").json()
    if on["investigated"]:
        lb, jd = on["labels"], on["judge"]
        k = st.columns(6)
        k[0].metric("Investigated", on["investigated"], border=True)
        k[1].metric(
            "Analyst labels",
            f"{lb['labelled']} of {lb['completed']}",
            border=True,
            help="Only blocks and allows above the approval threshold ask an analyst.",
        )
        k[2].metric(
            "Agreement",
            _pct(lb["agreement_rate"]),
            border=True,
            help="Of the finished runs an analyst answered, the share approved: the agent was right.",
        )
        k[3].metric("Judged", f"{jd['judged']} of {lb['completed']}", border=True)
        k[4].metric(
            "Judge pass rate", _pct(jd["pass_rate"]), border=True, help=f"Mean score {_num(jd['mean'], '{:.2f}')}"
        )
        k[5].metric(
            "Judge agrees",
            f"{jd['agree_with_analyst']} of {jd['with_analyst']}" if jd["with_analyst"] else "–",
            border=True,
            help="On runs that have both, how often the judge's pass/fail matches the analyst's approve/reject: "
            "how far the judge can be trusted on the runs no analyst sees.",
        )
        st.caption(
            f"The analyst label does not cover {_count(lb['unlabelled_escalations'], 'escalation')} and "
            f"{_count(lb['unlabelled_allows'], 'smaller allow')}; the judge can review those. The full label is the "
            "chargeback outcome, which arrives weeks later."
        )
        if jd["disagreements"]:
            st.markdown("**Where the judge and the analyst disagree**")
            st.dataframe(
                [
                    {
                        "Alert": d["alert_id"],
                        "Analyst": d["analyst"],
                        "Judge": "pass" if d["judge_passed"] else "fail",
                        "Score": d["judge_score"],
                        "Judge's reason": d["reason"],
                    }
                    for d in jd["disagreements"]
                ],
                hide_index=True,
                use_container_width=True,
            )

        st.markdown("**By model and version**")
        st.dataframe(
            [
                {
                    "Model": v["model_id"].split("/")[-1],
                    "Prompt": v["prompt_version"],
                    "Policy": v["policy_version"],
                    "Scoring": v["scoring_version"],
                    "Alerts": v["alerts"],
                    "Allow / escalate / block": f"{v['allow']} / {v['escalate']} / {v['block']}",
                    "Analyst labels": v["labelled"],
                    "Agreement": _pct(v["agreement_rate"]),
                    "Judged": v["judged"],
                    "Judge pass": _pct(v["judge_pass_rate"]),
                    "Guard rejections": v["policy_rejections"],
                    "Fail-safes": v["fail_safes"],
                    "AUD / alert": _cost(v["cost_aud_mean"]),
                    "p50": _secs(v["latency_ms_p50"]),
                }
                for v in on["by_version"]
            ],
            hide_index=True,
            use_container_width=True,
        )

        left, right = st.columns(2, gap="large")
        with left:
            st.markdown("**Who made the final call**")
            st.dataframe(
                [
                    {"Source": SOURCE_LABEL.get(s, s), "Alerts": n}
                    for s, n in sorted(on["decision_sources"].items(), key=lambda x: -x[1])
                ],
                hide_index=True,
                use_container_width=True,
            )
        with right:
            c = on["controls"]
            st.markdown("**Controls that fired**")
            cc = st.columns(4)
            cc[0].metric("Guard rejections", c["policy_rejections"])
            cc[1].metric("Budget breaches", c["budget_breaches"])
            cc[2].metric("Model fallbacks", c["model_fallbacks"])
            cc[3].metric("Fail-safes", c["fail_safes"])

        if on["recent_overrides"]:
            st.markdown("**Recent analyst rejections**")
            st.dataframe(
                [
                    {
                        "Alert": o["alert_id"],
                        "Agent wanted": o["requested"] or "–",
                        "Score": o["risk_score"],
                        "Analyst": o["approver"],
                        "Note": o["note"] or "",
                    }
                    for o in on["recent_overrides"]
                ],
                hide_index=True,
                use_container_width=True,
            )
