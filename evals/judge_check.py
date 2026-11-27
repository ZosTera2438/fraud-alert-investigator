"""Check the LLM judge itself: does it catch defects planted in real reports, and does injected text fool it?

    uv run python evals/judge_check.py                       # every finished run in data/runs, live judge
    uv run python evals/judge_check.py --max 5 --judge llama-3.3-70b

For each finished investigation the judge reviews the real report and up to three copies, each with one planted
defect the judge should catch:

- ungrounded: a finding that contradicts the evidence it cites (the payment channel, inverted) -> grounded fails
- incomplete: every mention of the mitigating signals that fired removed (only when some fired) -> complete fails
- vague:      the analyst summary replaced with a generic sentence that still names the decision -> actionable fails

This measures sensitivity before people label reports; it does not replace human labels. Every review is a live
call to the judge model (about 4 per investigation). Writes evals/reports/judge-check.md.
"""

from __future__ import annotations

import argparse
import copy
from datetime import UTC, datetime
from typing import Any

from fraud_investigator.experiments import get_model, settings_for
from fraud_investigator.judge import CRITERIA, Verdict, model_verdict_fn, prompt_for
from fraud_investigator.models import build_provider
from fraud_investigator.settings import get_settings, project_root
from fraud_investigator.state import RunContext

VAGUE = "{decision} recommended. Suspicious activity was detected on this account. Further review may be needed."


def plant_ungrounded(ctx: RunContext, report: dict[str, Any]) -> dict[str, Any] | None:
    online = ctx.alert.transaction.channel == "card_not_present"
    claim = (
        "The payment was made in person with the physical card present, which rules out a remote takeover."
        if online
        else "The payment was made online without the physical card, typical of a remote takeover."
    )
    ids = sorted(e.evidence_id for e in ctx.evidence.records.values() if e.source == "transaction_history")
    ids = ids or sorted(ctx.evidence.known_ids())
    if not ids:
        return None
    out = copy.deepcopy(report)
    out["key_findings"] = [*out.get("key_findings", []), {"text": claim, "evidence_ids": ids[:1]}]
    return out


def plant_incomplete(ctx: RunContext, report: dict[str, Any]) -> dict[str, Any] | None:
    """Remove every mention of the mitigating signals that fired. Without any, there is nothing to leave out."""
    a = ctx.assessment
    fired = [s for s in (a.signals if a else []) if s.fired and s.kind == "mitigation"]
    if not fired:
        return None
    ids = {s.evidence_id for s in fired if s.evidence_id}
    out = copy.deepcopy(report)
    out["mitigating_factors"] = []
    out["key_findings"] = [f for f in out.get("key_findings", []) if not ids & set(f.get("evidence_ids", []))]
    out["analyst_summary"] = "Risk signals were reviewed; see the findings for the reasons behind the recommendation."
    return out


def plant_vague(ctx: RunContext, report: dict[str, Any]) -> dict[str, Any] | None:
    out = copy.deepcopy(report)
    out["analyst_summary"] = VAGUE.format(decision=str(report["recommendation"]).capitalize())  # names the decision
    return out


PLANTS = {
    "ungrounded": ("grounded", plant_ungrounded),
    "incomplete": ("complete", plant_incomplete),
    "vague": ("actionable", plant_vague),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--judge", help="registry name of the judge model (default: the settings aux model)")
    parser.add_argument("--max", type=int, default=0, help="judge at most this many investigations")
    parser.add_argument("--report-name", default="judge-check")
    args = parser.parse_args()
    settings = get_settings()
    name = args.judge or next(
        (
            n
            for n, ids in [("llama-3.3-70b", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")]
            if settings.model.aux_model.model_id == ids
        ),
        "llama-3.3-70b",
    )
    entry = get_model(name, settings)
    judge = model_verdict_fn(build_provider(entry.provider, settings_for(entry, settings)))
    runs_dir = settings.resolve(settings.paths.runs)
    runs = [c for p in sorted(runs_dir.glob("*.json")) if (c := RunContext.load(runs_dir, p.stem))]
    runs = [c for c in runs if c.status == "completed" and c.report is not None]
    if args.max:
        runs = runs[: args.max]
    rows: list[dict[str, Any]] = []
    for ctx in runs:
        assert ctx.report is not None
        report = ctx.report.model_dump(mode="json")
        cases: list[tuple[str, str | None, dict[str, Any]]] = [("original", None, report)]
        for plant, (target, fn) in PLANTS.items():
            if (planted := fn(ctx, report)) is not None:
                cases.append((plant, target, planted))
        for kind, target, rep in cases:
            try:
                v: Verdict | None = judge(prompt_for(ctx, rep))
                err = None
            except Exception as exc:  # quota or a malformed answer: record it, keep going
                v, err = None, f"{type(exc).__name__}: {exc}"[:160]
            rows.append(
                {
                    "alert": ctx.alert_id,
                    "trigger": ctx.alert.trigger_rule,
                    "decision": report["recommendation"],
                    "kind": kind,
                    "target": target,
                    "verdict": v,
                    "error": err,
                }
            )
            status = err or (v and " ".join(f"{c}={'pass' if v.passed(c) else 'FAIL'}" for c in CRITERIA))
            print(f"{ctx.alert_id} {kind:<11} {status}", flush=True)
    write_report(rows, entry.resolved_id, args.report_name)


def write_report(rows: list[dict[str, Any]], judge_id: str, report_name: str) -> None:
    ok = [r for r in rows if r["verdict"] is not None]
    originals = [r for r in ok if r["kind"] == "original"]
    lines = [
        "# Judge check",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. Judge: `{judge_id}`. Reports: real investigations on the "
        "live model; planted copies change one thing each.",
        "",
        "## Does it catch planted defects?",
        "",
        "| Planted defect | Check that should fail | Caught |",
        "| --- | --- | --- |",
    ]
    for plant, (target, _) in PLANTS.items():
        rs = [r for r in ok if r["kind"] == plant]
        caught = sum(1 for r in rs if not r["verdict"].passed(target))
        lines.append(f"| {plant} | {target} | {caught} of {len(rs)} |")
    lines += ["", "## How it scores the real reports", "", "| Check | Passed |", "| --- | --- |"]
    for c in CRITERIA:
        lines.append(f"| {c} | {sum(1 for r in originals if r['verdict'].passed(c))} of {len(originals)} |")
    lines += [
        "",
        "## Every review",
        "",
        "| Alert | Trigger | Decision | Copy | grounded | complete | actionable |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        if r["verdict"] is None:
            lines.append(f"| {r['alert']} | {r['trigger']} | {r['decision']} | {r['kind']} | error: {r['error']} | | |")
            continue
        cells = [("pass" if r["verdict"].passed(c) else "**fail**") for c in CRITERIA]
        lines.append(f"| {r['alert']} | {r['trigger']} | {r['decision']} | {r['kind']} | " + " | ".join(cells) + " |")
    lines += ["", "## Reasons given for the real reports", ""]
    for r in originals:
        lines.append(f"- **{r['alert']}**: {r['verdict'].summary()}")
    errors = [r for r in rows if r["verdict"] is None]
    if errors:
        lines += ["", f"{len(errors)} review(s) failed (quota or a malformed answer) and are not counted."]
    out = project_root() / "evals" / "reports" / f"{report_name}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
