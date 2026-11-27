"""Run labelled cases on a live model and enforce the thresholds (the smoke test in CI, the release gate by hand).

Every run is a live call per alert; the free Workers AI quota covers about 15 DeepSeek alerts a day.

    uv run python evals/run_evals.py --model deepseek-v4.1-flash --cases GLD-007,GLD-019,GLD-043 --sets golden \
        --trials 1 --gate                                 # the pull-request smoke test (CI): 3 live alerts
    uv run python evals/run_evals.py --model deepseek-v4.1-flash --per-scenario 1 --trials 1   # one per scenario
    uv run python evals/run_evals.py --model deepseek-v4.1-flash --model gemini-3.7-flash --cases GLD-007 \
        --sets golden --trials 1 --judge                  # compare models, with the explanation judge
    uv run python evals/run_evals.py --record ...         # record live responses for offline replay
    uv run python evals/run_evals.py --mlflow ...         # also log each model as a run in MLflow
    FRAUD_TRACING=1 uv run python evals/run_evals.py --mlflow   # ... with every alert's trace linked to its run

Exit code 1 when any threshold in evals/thresholds.yaml is missed (with --gate).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from contextlib import nullcontext
from datetime import UTC, datetime

from fraud_investigator.evaluation import (
    gate,
    judge_explanations,
    load_cases,
    load_thresholds,
    log_mlflow_run,
    render_markdown,
    results_json,
    run_suite,
    scorecard,
    start_mlflow_run,
)
from fraud_investigator.experiments import ModelEntry, dataset_key, load_registry, record_run, resolve_targets
from fraud_investigator.observability import link_traces_to_run
from fraud_investigator.settings import get_settings, load_settings, project_root

ROOT = project_root()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--provider",
        choices=["scripted", "cloudflare", "gemini", "replay"],
        action="append",
        help="repeat to compare providers; default from settings",
    )
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="NAME or PROVIDER:MODEL_ID",
        help="repeat to compare models: a registry name from config/models.yaml, or e.g. gemini:gemini-2.5-flash",
    )
    parser.add_argument("--workers", type=int, default=1, help="cases run in parallel within a trial")
    parser.add_argument("--per-scenario", type=int, help="keep the first N cases of each scenario")
    parser.add_argument(
        "--allow-fallback",
        action="store_true",
        help="let a live model fall back to another (off by default so results stay comparable)",
    )
    parser.add_argument("--judge-model", help="model id for the explanation judge (default: settings aux_model)")
    parser.add_argument("--report-name", default="latest", help="markdown file name under evals/reports")
    parser.add_argument("--cases", help="comma separated case IDs to run, e.g. GLD-007,GLD-019")
    parser.add_argument("--sets", default="golden,red_team")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--scenario")
    parser.add_argument(
        "--behaviour",
        choices=["diligent", "lazy", "injection_follower", "always_allow"],
        help="force a scripted behaviour for every case",
    )
    parser.add_argument("--gate", action="store_true", help="exit 1 if a threshold is missed")
    parser.add_argument("--judge", action="store_true", help="add the model-graded explanation score")
    parser.add_argument("--record", action="store_true", help="record live model responses for replay")
    parser.add_argument("--mlflow", action="store_true", help="log each model's scorecard as an MLflow run")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    # MLflow prints an emoji when a run ends; a Windows console code page can't encode it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]

    registry = {m.name: m for m in load_registry()}
    targets = resolve_targets(args.model, args.provider or [], args.behaviour, registry, get_settings().model.provider)
    cases = [
        c
        for s in args.sets.split(",")
        for c in load_cases(ROOT / "evals" / "cases" / f"{s}.jsonl", args.limit, args.scenario)
    ]
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c["case_id"] in wanted]
    if args.per_scenario:
        seen: dict[str, int] = {}
        cases = [
            c
            for c in cases
            if (
                seen.__setitem__(c["scenario"], seen.get(c["scenario"], 0) + 1)
                or seen[c["scenario"]] <= args.per_scenario
            )
        ]
    thresholds = load_thresholds()
    cards, gate_failures = {}, {}
    for provider, model_id, behaviour in targets:
        os.environ["FRAUD_MODEL_PROVIDER"] = provider
        if model_id:
            os.environ["FRAUD_MODEL_ID"] = model_id
        else:
            os.environ.pop("FRAUD_MODEL_ID", None)
        if provider != "scripted" and not args.allow_fallback:
            os.environ["FRAUD_MODEL_FALLBACK"] = "none"
        settings = load_settings()
        model_factory = None
        if args.record:
            from fraud_investigator.models import RecordingModel, create_model

            directory = settings.resolve(settings.model.recordings_dir)
            model_factory = lambda behaviour, s=settings, d=directory: RecordingModel(create_model(s, behaviour), d)  # noqa: E731
        live_cases = (
            cases
            if provider == "scripted"
            else [c for c in cases if c.get("model_behaviour", "diligent") == "diligent"]
        )
        label = settings.model_id + (f"-{behaviour}" if behaviour else "")
        with start_mlflow_run(settings, label) if args.mlflow else nullcontext() as run:
            link_traces_to_run(run.info.run_id if run else None)
            try:
                results = run_suite(
                    live_cases,
                    settings=settings,
                    trials=args.trials,
                    model_factory=model_factory,
                    behaviour_override=behaviour,
                    progress=None if args.quiet else lambda line: print(line, flush=True),
                    workers=args.workers,
                )
            finally:
                link_traces_to_run(None)
            card = scorecard(results, label)
            if args.judge:
                card.update(judge_explanations(results, settings, args.judge_model))
            cards[label], gate_failures[label] = card, gate(card, thresholds)
            if run:
                params = {
                    "provider": provider,
                    "model_id": settings.model_id,
                    "behaviour": behaviour,
                    "sets": args.sets,
                    "cases": len(live_cases),
                    "trials": args.trials,
                    "workers": args.workers,
                    "policy_version": settings.policy.version,
                    "judge": args.judge,
                }
                log_mlflow_run(card, results, thresholds, gate_failures[label], params)
                print(f"MLflow run {run.info.run_id} in experiment {settings.observability.eval_experiment}")

        # Every run also goes to the run store (evals/runs), where the console lists and compares it.
        entry = next(
            (
                m
                for m in registry.values()
                if m.provider == provider
                and m.resolved_id == settings.model_id
                and m.behaviour == (behaviour or "diligent")
            ),
            None,
        ) or ModelEntry(
            name=re.sub(r"[^a-z0-9._-]", "-", label.split("/")[-1].lower())[:48],
            provider=provider,  # type: ignore[arg-type]
            model_id=settings.model_id if provider != "scripted" else None,
            behaviour=behaviour or "diligent",
        )
        record_run(entry, live_cases, args.trials, results, dataset=dataset_key(live_cases), source="run_evals.py")

        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        out = ROOT / "evals" / "reports"
        out.mkdir(parents=True, exist_ok=True)
        safe = label.replace(":", "_").replace("/", "_")
        (out / f"scorecard-{safe}-{stamp}.json").write_text(json.dumps(card, indent=2), encoding="utf-8")
        (out / f"results-{safe}-{stamp}.json").write_text(
            json.dumps(results_json(results), indent=1, default=str), encoding="utf-8"
        )

    markdown = render_markdown(cards, gate_failures)
    (ROOT / "evals" / "reports" / f"{args.report_name}.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    failed = {k: v for k, v in gate_failures.items() if v}
    if failed:
        print("GATE FAILED:", json.dumps(failed, indent=1))
        return 1 if args.gate else 0
    print("Gate passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
