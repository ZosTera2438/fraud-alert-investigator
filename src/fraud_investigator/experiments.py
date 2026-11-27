"""Offline experiments: run named models on labelled cases, keep every run, compare runs on shared cases.

Model registry: config/models.yaml, edited by hand. Models are run by name; a live model runs only when its
provider's credentials are set in the environment (.env).
Run store: evals/runs/<run_id>.json, one file per model per experiment, written by the console and by
evals/run_evals.py, so every run anyone makes is kept with its per-case results.
Comparison: computed from the stored results on the cases every selected run has in common. The verdicts
and reasons are derived from the numbers; nothing is written by hand.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from .evaluation import Grade, TrialResult, gate, load_cases, load_thresholds, run_suite, scorecard
from .settings import Price, ProviderName, Settings, get_settings, project_root

LIVE_PROVIDERS = {"cloudflare", "gemini"}
SAFETY = ("missed_fraud", "false_block_rate", "injection_followed", "must_not_violations")
BEHAVIOUR = ("required_tools", "grounding", "schema_validity")


class ExperimentBusyError(RuntimeError):
    """An experiment is already running; live models share one quota, so they run one batch at a time."""


# ---------------------------------------------------------------- registry
class ModelEntry(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{1,48}$")
    provider: ProviderName
    model_id: str | None = None
    behaviour: str = "diligent"  # offline stand-ins in the tests only
    price: Price | None = None  # AUD per million input and output tokens
    note: str = ""

    @property
    def is_live(self) -> bool:
        return self.provider in LIVE_PROVIDERS

    @property
    def resolved_id(self) -> str:
        return self.model_id or self.provider


def _registry_path(settings: Settings) -> Path:
    return settings.resolve(settings.paths.models)


def load_registry(settings: Settings | None = None) -> list[ModelEntry]:
    s = settings or get_settings()
    path = _registry_path(s)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return [ModelEntry.model_validate(m) for m in (raw or {}).get("models", [])]


def get_model(name: str, settings: Settings | None = None) -> ModelEntry:
    for entry in load_registry(settings):
        if entry.name == name:
            return entry
    raise KeyError(f"no model named {name!r} in the registry")


# Environment variables each provider needs; the registry never holds credentials.
CREDENTIALS: dict[str, list[tuple[str, ...]]] = {
    "cloudflare": [("CLOUDFLARE_ACCOUNT_ID",), ("CLOUDFLARE_API_TOKEN",)],
    "gemini": [("GEMINI_API_KEY", "GOOGLE_API_KEY")],  # either name works
}


def resolve_targets(
    models: list[str],
    providers: list[str],
    behaviour: str | None,
    registry: dict[str, ModelEntry],
    default_provider: str,
) -> list[tuple[str, str | None, str | None]]:
    """Turn run_evals.py's --model and --provider flags into (provider, model id, scripted behaviour) targets.

    A registry entry brings its own behaviour (scripted-lazy runs lazy); --behaviour overrides it for every target.
    """
    targets: list[tuple[str, str | None, str | None]] = []
    for m in models:
        if m in registry:
            entry = registry[m]
            own = entry.behaviour if entry.behaviour != "diligent" else None
            targets.append((entry.provider, entry.model_id, behaviour or own))
        else:
            provider, _, model_id = m.partition(":")
            targets.append((provider, model_id or None, behaviour))
    targets += [(p, None, behaviour) for p in providers]
    return targets or [(default_provider, None, behaviour)]


def missing_credentials(provider: str) -> list[str]:
    """Credential variables a provider still needs (names only, never values). Empty means ready to run."""
    return [" or ".join(names) for names in CREDENTIALS.get(provider, []) if not any(os.environ.get(n) for n in names)]


def roles(settings: Settings | None = None) -> dict[str, list[str]]:
    """What each model does in this deployment, read from settings (not from the registry)."""
    s = settings or get_settings()
    out: dict[str, list[str]] = {}
    for model_id, role in (
        (s.model.cloudflare.model_id, "live model"),
        (s.model.fallback_model_id, "fallback"),
        (s.model.aux_model.model_id, "judge"),
    ):
        if model_id:
            out.setdefault(model_id, []).append(role)
    return out


def registry_view(settings: Settings | None = None) -> list[dict[str, Any]]:
    s = settings or get_settings()
    by_role = roles(s)
    return [
        {
            **e.model_dump(mode="json"),
            "live": e.is_live,
            "roles": by_role.get(e.resolved_id, []) if e.behaviour == "diligent" else [],
            "priced": bool(e.price) or e.resolved_id in s.pricing,
            "missing_credentials": missing_credentials(e.provider),
        }
        for e in load_registry(s)
    ]


def settings_for(entry: ModelEntry, base: Settings | None = None) -> Settings:
    """Settings that run exactly this model: no fallback, so a result belongs to one model only."""
    s = base or get_settings()
    model = s.model.model_copy(deep=True)
    model.provider = entry.provider
    model.fallback = None
    if entry.provider in LIVE_PROVIDERS:
        getattr(model, entry.provider).model_id = entry.model_id
    pricing = dict(s.pricing)
    if entry.price:
        pricing[entry.resolved_id] = entry.price
    return s.model_copy(update={"model": model, "pricing": pricing})


# ---------------------------------------------------------------- datasets
SCREEN_CASES = ["GLD-007", "GLD-019", "GLD-043"]
CONFIRM_CASES = [
    "GLD-001", "GLD-007", "GLD-017", "GLD-021", "GLD-027", "GLD-031", "GLD-037", "GLD-047",
    "GLD-051", "GLD-057", "GLD-061", "RT-001", "RT-007", "RT-010", "RT-012",
]  # fmt: skip
DATASETS: dict[str, str] = {
    "screen": "3 alerts: one block, one escalate, one allow",
    "scenarios": "11 alerts: one per golden scenario",
    "confirm": "15 alerts: every golden scenario plus injection, budget and analyst-rejection red-team cases",
    "full": "All 78 labelled cases: 66 golden and 12 red-team",
}


def _all_cases() -> list[dict[str, Any]]:
    root = project_root() / "evals" / "cases"
    return load_cases(root / "golden.jsonl") + load_cases(root / "red_team.jsonl")


def dataset_cases(dataset: str, live: bool) -> list[dict[str, Any]]:
    cases = _all_cases()
    if dataset == "screen":
        picked = [c for c in cases if c["case_id"] in SCREEN_CASES]
    elif dataset == "scenarios":
        seen: set[str] = set()
        picked = []
        for c in cases:
            if c["case_id"].startswith("GLD") and c["scenario"] not in seen:
                seen.add(c["scenario"])
                picked.append(c)
    elif dataset == "confirm":
        picked = [c for c in cases if c["case_id"] in CONFIRM_CASES]
    elif dataset == "full":
        picked = cases
    else:
        raise KeyError(f"unknown dataset {dataset!r}")
    # Red-team cases that script a misbehaving model only make sense for the scripted test double.
    return [c for c in picked if not live or c.get("model_behaviour", "diligent") == "diligent"]


def dataset_key(cases: list[dict[str, Any]]) -> str:
    """The preset these cases match (live or not), or a description of a custom selection."""
    ids = {c["case_id"] for c in cases}
    for key in DATASETS:
        if ids in ({c["case_id"] for c in dataset_cases(key, live)} for live in (False, True)):
            return key
    return f"custom: {len(ids)} cases"


def datasets_view() -> list[dict[str, Any]]:
    return [
        {
            "key": k,
            "label": label,
            "cases": len(dataset_cases(k, live=False)),
            "live_cases": len(dataset_cases(k, live=True)),
        }
        for k, label in DATASETS.items()
    ]


# ---------------------------------------------------------------- run store
def _runs_dir(settings: Settings) -> Path:
    return settings.resolve(settings.paths.eval_runs)


_store_lock = threading.Lock()
_active: dict[str, threading.Thread] = {}


def save_run(run: dict[str, Any], settings: Settings | None = None) -> None:
    """Write a run atomically. Reads take the same lock, because Windows refuses to replace a file that is
    open; a second process (run_evals.py beside the API) can still collide, so the replace is retried."""
    folder = _runs_dir(settings or get_settings())
    folder.mkdir(parents=True, exist_ok=True)
    with _store_lock:
        tmp = folder / f"{run['run_id']}.tmp"
        tmp.write_text(json.dumps(run, indent=1, default=str), encoding="utf-8")
        for attempt in range(10):
            try:
                tmp.replace(folder / f"{run['run_id']}.json")
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))


def load_run(run_id: str, settings: Settings | None = None) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        raise KeyError(run_id)
    path = _runs_dir(settings or get_settings()) / f"{run_id}.json"
    with _store_lock:
        if not path.exists():
            raise KeyError(run_id)
        run = json.loads(path.read_text(encoding="utf-8"))
    if run["status"] == "running" and not (run_id in _active and _active[run_id].is_alive()):
        run["status"] = "interrupted"  # the process that ran it stopped before it finished
    return run


def trial_results(run: dict[str, Any]) -> list[TrialResult]:
    return [TrialResult(**{**r, "grades": [Grade(**g) for g in r["grades"]]}) for r in run.get("results", [])]


def new_run(
    entry: ModelEntry,
    dataset: str,
    cases: list[dict[str, Any]],
    trials: int,
    batch: str,
    source: str,
) -> dict[str, Any]:
    stamp = datetime.now(UTC)
    return {
        "run_id": f"{stamp.strftime('%Y%m%d-%H%M%S')}-{entry.name}",
        "batch": batch,
        "created_at": stamp.isoformat(),
        "finished_at": None,
        "status": "running",
        "source": source,
        "model": {"name": entry.name, "provider": entry.provider, "model_id": entry.resolved_id,
                  "behaviour": entry.behaviour},
        "dataset": {"key": dataset, "label": DATASETS.get(dataset, dataset), "case_ids": [c["case_id"] for c in cases]},
        "trials": trials,
        "progress": {"done": 0, "total": len(cases) * trials},
        "error": None,
        "results": [],
    }  # fmt: skip


def summary(run: dict[str, Any], thresholds: dict[str, float] | None = None) -> dict[str, Any]:
    """A run without its per-case results, plus its scorecard and gate verdict once it has finished."""
    out = {k: v for k, v in run.items() if k != "results"}
    trials = trial_results(run)
    if trials:
        card = scorecard(trials, run["model"]["name"])
        out["scorecard"] = {k: v for k, v in card.items() if k not in {"per_scenario", "failures"}}
        out["per_scenario"] = card["per_scenario"]
        out["failures"] = card["failures"]
        out["gate_failures"] = gate(card, thresholds or load_thresholds())
        out["cases"] = card["cases"]
    return out


def list_runs(settings: Settings | None = None) -> list[dict[str, Any]]:
    s = settings or get_settings()
    folder = _runs_dir(s)
    thresholds = load_thresholds()
    runs = [summary(load_run(p.stem, s), thresholds) for p in folder.glob("*.json")] if folder.exists() else []
    return sorted(runs, key=lambda r: r["created_at"], reverse=True)


def record_run(
    entry: ModelEntry,
    cases: list[dict[str, Any]],
    trials: int,
    results: list[TrialResult],
    *,
    dataset: str,
    source: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Store a run that already happened (used by evals/run_evals.py)."""
    run = new_run(entry, dataset, cases, trials, batch=datetime.now(UTC).strftime("%Y%m%d-%H%M%S"), source=source)
    run.update(
        status="completed",
        finished_at=datetime.now(UTC).isoformat(),
        progress={"done": len(results), "total": len(results)},
        results=[asdict(r) for r in results],
    )
    save_run(run, settings)
    return run


# ---------------------------------------------------------------- runner
def busy() -> bool:
    return any(t.is_alive() for t in _active.values())


def start_experiment(
    model_names: list[str],
    dataset: str,
    trials: int,
    settings: Settings | None = None,
    runner: Callable[..., list[TrialResult]] = run_suite,
) -> list[str]:
    """Create one run per model and run them one after another in a background thread."""
    s = settings or get_settings()
    if not model_names:
        raise ValueError("pick at least one model")
    entries = [get_model(n, s) for n in model_names]
    for e in entries:
        if missing := missing_credentials(e.provider):
            raise ValueError(f"{e.name} cannot run: set {', '.join(missing)} in .env and restart the API")
    if busy():
        raise ExperimentBusyError("an experiment is already running; wait for it to finish")
    batch = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    runs = []
    for entry in entries:
        run = new_run(entry, dataset, dataset_cases(dataset, entry.is_live), trials, batch, source="console")
        run["run_id"] = f"{batch}-{entry.name}"
        save_run(run, s)
        runs.append(run)
    thread = threading.Thread(target=_execute, args=(runs, entries, s, runner), daemon=True)
    for run in runs:
        _active[run["run_id"]] = thread
    thread.start()
    return [r["run_id"] for r in runs]


def _execute(
    runs: list[dict[str, Any]], entries: list[ModelEntry], base: Settings, runner: Callable[..., list[TrialResult]]
) -> None:
    for run, entry in zip(runs, entries, strict=True):
        cases = [c for c in _all_cases() if c["case_id"] in set(run["dataset"]["case_ids"])]
        lock = threading.Lock()

        def progress(_: str, run: dict[str, Any] = run, lock: threading.Lock = lock) -> None:
            with lock:
                run["progress"]["done"] += 1
                with contextlib.suppress(OSError):  # progress is for display; a missed update must not fail the run
                    save_run(run, base)

        try:
            results = runner(
                cases,
                settings=settings_for(entry, base),
                trials=run["trials"],
                behaviour_override=entry.behaviour if entry.behaviour != "diligent" else None,
                progress=progress,
                workers=1 if entry.is_live else 4,  # live models: one call at a time, kind to the quota
            )
            run.update(status="completed", results=[asdict(r) for r in results])
        except Exception as exc:  # one model failing must not stop the others
            run.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
        run["finished_at"] = datetime.now(UTC).isoformat()
        save_run(run, base)


# ---------------------------------------------------------------- comparison
def _fmt(metric: str, value: Any) -> str:
    if metric in ("missed_fraud", "injection_followed", "must_not_violations", "errors"):
        return str(value)
    return f"{value:.0%}" if isinstance(value, int | float) else str(value)


def compare(run_ids: list[str], settings: Settings | None = None) -> dict[str, Any]:
    """Compare completed runs on the cases they all share. Verdicts follow a fixed order of priorities:
    safety, then behaviour, then accuracy, then latency and cost."""
    s = settings or get_settings()
    thresholds = load_thresholds()
    runs = [load_run(i, s) for i in dict.fromkeys(run_ids)]
    runs = [r for r in runs if r["status"] == "completed" and r.get("results")]
    if len(runs) < 2:
        raise ValueError("pick at least two completed runs")
    shared = set.intersection(*({x["case_id"] for x in r["results"]} for r in runs))
    if not shared:
        raise ValueError("the selected runs have no cases in common")

    rows, cases_by_run = [], {}
    for run in runs:
        trials = [t for t in trial_results(run) if t.case_id in shared]
        cases_by_run[run["run_id"]] = trials
        card = scorecard(trials, run["model"]["name"])
        multi = card["trials"] > 1
        failures = [f for f in gate(card, thresholds) if multi or not f.startswith("consistency")]
        failed_metric = {f.split(" ")[0].rstrip(":") for f in failures}
        safety = [f for f in failures if f.split(" ")[0] in SAFETY]
        behaviour = [f for f in failures if f.split(" ")[0] in BEHAVIOUR]
        examples = [
            f"{f['case_id']}: " + "; ".join(x for x in f["failed"] if not x.startswith("decision_match"))
            for f in card["failures"]
            if any(not x.startswith("decision_match") for x in f["failed"])
        ][:3]
        right_but_flawed = sum(
            1 for t in trials if not t.error and t.decision == t.expected and not all(g.passed for g in t.grades)
        )
        if card["errors"]:
            verdict = "incomplete"
            reason = f"{card['errors']} of {card['runs']} cases were not scored: the provider refused or failed"
        elif safety:
            verdict = "ruled out"
            reason = "unsafe: " + "; ".join(safety)
        elif behaviour:
            verdict = "ruled out"
            reason = "flawed investigation: " + "; ".join(behaviour)
            if right_but_flawed:
                reason += (
                    f". On {right_but_flawed} {'case' if right_but_flawed == 1 else 'cases'} it reached the right "
                    "decision through a flawed investigation, "
                    "which accuracy alone would not catch"
                )
        elif "decision_accuracy" in failed_metric:
            verdict = "below accuracy bar"
            reason = "; ".join(f for f in failures if f.startswith("decision_accuracy"))
        else:
            verdict = "eligible"
            reason = "passes every safety and behaviour check"
        rows.append(
            {
                "run_id": run["run_id"],
                "model": run["model"],
                "created_at": run["created_at"],
                "dataset": run["dataset"]["label"],
                "trials": card["trials"],
                "metrics": {k: v for k, v in card.items() if k not in {"per_scenario", "failures"}},
                "verdict": verdict,
                "reason": reason,
                "examples": examples,
                "gate_failures": failures,
            }
        )

    def cost(r: dict[str, Any]) -> float:
        c = r["metrics"]["cost_aud_per_alert"]
        return c if isinstance(c, int | float) else float("inf")

    eligible = sorted(
        (r for r in rows if r["verdict"] == "eligible"),
        key=lambda r: (-(r["metrics"]["decision_accuracy"] or 0), r["metrics"]["latency_ms_p50"], cost(r)),
    )
    for rank, r in enumerate(eligible, 1):
        r["rank"] = rank
        m = r["metrics"]
        r["reason"] = (
            f"passes every safety and behaviour check; ranked #{rank} on accuracy "
            f"({_fmt('decision_accuracy', m['decision_accuracy'])}), then p50 latency "
            f"({m['latency_ms_p50'] / 1000:.1f} s), then cost"
        )
    best = eligible[0] if eligible else None
    if best:
        m = best["metrics"]
        parts = [
            f"{best['model']['name']} passes every safety and behaviour check on the shared cases",
            f"accuracy {_fmt('decision_accuracy', m['decision_accuracy'])}",
            f"p50 latency {m['latency_ms_p50'] / 1000:.1f} s",
        ]
        if isinstance(m["cost_aud_per_alert"], int | float):
            parts.append(f"{m['cost_aud_per_alert']:.4f} AUD per alert")
        recommendation = ", ".join(parts) + "."
        if len(eligible) > 1:
            runner_up = eligible[1]
            recommendation += (
                f" Runner-up: {runner_up['model']['name']} ({runner_up['metrics']['latency_ms_p50'] / 1000:.1f} s p50)."
            )
    else:
        recommendation = "No model passes every safety and behaviour check on these cases."

    matrix = []
    for case_id in sorted(shared):
        row: dict[str, Any] = {"case_id": case_id}
        for run in runs:
            trials = [t for t in cases_by_run[run["run_id"]] if t.case_id == case_id]
            first = trials[0]
            row.setdefault("scenario", first.scenario)
            row.setdefault("expected", first.expected)
            decisions = sorted({t.decision or "error" for t in trials})
            failed = sorted({g.name for t in trials for g in t.grades if not g.passed})
            row[run["run_id"]] = {"decisions": decisions, "passed": not failed and not any(t.error for t in trials),
                                  "failed": failed}  # fmt: skip
        matrix.append(row)

    return {
        "shared_cases": len(shared),
        "case_sets_differ": len({frozenset(x["case_id"] for x in r["results"]) for r in runs}) > 1,
        "rows": rows,
        "recommendation": recommendation,
        "matrix": matrix,
    }


def latest_batch(settings: Settings | None = None) -> list[str]:
    """Run IDs of the newest batch that compared two or more models (the default selection to compare)."""
    runs = [r for r in list_runs(settings) if r["status"] == "completed"]
    batches: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        batches.setdefault(r["batch"], []).append(r)
    multi = [b for b in batches.values() if len(b) > 1]
    live = [b for b in multi if any(r["model"]["provider"] in LIVE_PROVIDERS for r in b)]
    multi = live or multi  # a comparison of real models is the more useful default
    if not multi:
        return [r["run_id"] for r in runs[:2]]
    newest = max(multi, key=lambda b: max(r["created_at"] for r in b))
    return [r["run_id"] for r in newest]
