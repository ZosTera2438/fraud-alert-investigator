"""Architecture comparison on the live model: two agents (Strands Graph), one agent, and a framework-free loop.

    uv run python evals/compare.py                              # 3 screening alerts x 3 variants = 9 live alerts
    uv run python evals/compare.py --variants two,single        # 6 live alerts
    uv run python evals/compare.py --cases GLD-007,GLD-019      # pick the alerts

Every alert is a live call to the configured model (FRAUD_MODEL_PROVIDER, normally Cloudflare Workers AI). The free
Workers AI allocation covers about 15 DeepSeek alerts a day, so keep the case list short.
Writes evals/reports/comparison.md and comparison.json.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from fraud_investigator.baseline.raw_agent_loop import RawAgentLoop
from fraud_investigator.baseline.single_agent import SingleAgentPipeline
from fraud_investigator.evaluation import load_cases, run_suite, scorecard
from fraud_investigator.graph import InvestigationPipeline
from fraud_investigator.settings import load_settings, project_root

ROOT = project_root()
SRC = ROOT / "src" / "fraud_investigator"
SCREEN = "GLD-007,GLD-019,GLD-043"  # one block, one escalate, one allow
VARIANTS = {
    "two": (
        "two agents (Strands Graph)",
        InvestigationPipeline,
        [SRC / "graph.py", SRC / "agents", SRC / "hooks", SRC / "tools/readonly.py", SRC / "tools/decision.py"],
    ),
    "single": (
        "single agent (Strands)",
        SingleAgentPipeline,
        [SRC / "baseline/single_agent.py", SRC / "hooks", SRC / "tools/readonly.py", SRC / "tools/decision.py"],
    ),
    "loop": ("framework-free loop", RawAgentLoop, [SRC / "baseline/raw_agent_loop.py"]),
}


def loc(*paths: Path) -> int:
    total = 0
    for p in paths:
        for f in [p] if p.is_file() else p.rglob("*.py"):
            total += sum(
                1
                for line in f.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            )
    return total


def architectures(cases: list[dict], keys: list[str]) -> list[dict]:
    os.environ["FRAUD_MODEL_FALLBACK"] = "none"  # each row must belong to one model
    settings = load_settings()
    rows = []
    for key in keys:
        name, cls, files = VARIANTS[key]
        card = scorecard(run_suite(cases, settings=settings, trials=1, pipeline_cls=cls), name)
        rows.append(
            {
                "variant": name,
                "loc": loc(*files),
                "model": settings.model_id,
                "cases": card["scored_runs"],
                "accuracy": card["decision_accuracy"],
                "required_tools": card["required_tools"],
                "tokens_mean": card["tokens_mean"],
                "latency_ms_p50": card["latency_ms_p50"],
                "cost_aud_per_alert": card["cost_aud_per_alert"],
                "errors": card["errors"],
            }
        )
    return rows


def table(rows: list[dict]) -> str:
    if not rows:
        return "_not run_\n"
    keys = list(dict.fromkeys(k for r in rows for k in r))
    lines = ["| " + " | ".join(keys) + " |", "|" + " --- |" * len(keys)]
    lines += ["| " + " | ".join(str(r.get(k, "")) for k in keys) + " |" for r in rows]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", default=SCREEN, help="comma separated golden case IDs")
    parser.add_argument("--variants", default="two,single,loop", help="any of: two, single, loop")
    args = parser.parse_args()
    wanted = set(args.cases.split(","))
    cases = [c for c in load_cases(ROOT / "evals" / "cases" / "golden.jsonl") if c["case_id"] in wanted]
    keys = [k for k in args.variants.split(",") if k in VARIANTS]
    print(f"{len(cases)} cases x {len(keys)} variants = {len(cases) * len(keys)} live alerts")
    result = {"generated_at": datetime.now(UTC).isoformat(), "architectures": architectures(cases, keys)}
    out = ROOT / "evals" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    (out / "comparison.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    md = (
        f"# Architecture comparison\n\nGenerated {result['generated_at'][:16]} UTC on the live model, "
        f"cases {', '.join(sorted(wanted))}.\n\n{table(result['architectures'])}"
    )
    (out / "comparison.md").write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
