"""FastAPI service: investigate alerts, list pending approvals, approve or reject, read cases, quality views.

uv run uvicorn fraud_investigator.api.app:app --reload
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .. import experiments, quality
from ..db import ensure_audit_trace_column, session
from ..evaluation import load_thresholds
from ..graph import InvestigationPipeline, RunBusyError
from ..settings import get_settings
from ..state import RunContext

# FastAPI's built-in OpenTelemetry would trace every HTTP request once MLflow sets a global tracer, burying the
# alert traces under the console's polling. The pipeline traces each investigation and approval itself.
app = FastAPI(title="Fraud Alert Investigator", version="0.1.0", telemetry={"tracing": False})


@lru_cache(maxsize=1)
def pipeline() -> InvestigationPipeline:
    return InvestigationPipeline(get_settings())


class ApprovalIn(BaseModel):
    approved: bool
    approver: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


class ExperimentIn(BaseModel):
    models: list[str] = Field(min_length=1, max_length=8)
    dataset: Literal["screen", "scenarios", "confirm", "full"] = "screen"
    trials: int = Field(default=1, ge=1, le=3)


class CompareIn(BaseModel):
    run_ids: list[str] = Field(min_length=2, max_length=8)


class JudgeIn(BaseModel):
    judge: str


def _run_view(ctx: RunContext) -> dict[str, Any]:
    return {
        "alert_id": ctx.alert_id,
        "status": ctx.status,
        "case_id": ctx.case_id,
        "risk": ctx.assessment.model_dump() if ctx.assessment else None,
        "pending_approval": ctx.pending_approval,
        "report": ctx.report.model_dump(mode="json") if ctx.report else None,
        "tool_calls": [t.model_dump() for t in ctx.tool_calls],
        "evidence": {eid: {"source": r.source, "status": r.status} for eid, r in ctx.evidence.records.items()},
        "approval": ctx.approval.model_dump(mode="json") if ctx.approval else None,
        "actions": ctx.actions,
        "metrics": ctx.metrics,
        "errors": ctx.errors,
        "guardrail_events": [e.model_dump(mode="json") for e in ctx.guardrail_events],
        "trace_id": ctx.trace_id,
        "trace_ids": ctx.trace_ids,
    }


@app.get("/health")
def health() -> dict[str, Any]:
    s = get_settings()
    return {
        "status": "ok",
        "model_provider": s.model.provider,
        "model_id": s.model_id,
        "tool_transport": s.tools.transport,
    }


@app.get("/alerts")
def list_alerts(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    return pipeline().backend.list_alerts(status, limit)


@app.get("/alerts/{alert_id}")
def get_alert(alert_id: str) -> dict[str, Any]:
    try:
        return pipeline().backend.load_alert(alert_id)
    except KeyError as exc:
        raise HTTPException(404, f"alert {alert_id} not found") from exc


@app.post("/alerts/{alert_id}/investigate")
def investigate(alert_id: str) -> dict[str, Any]:
    try:
        outcome = pipeline().start(alert_id)
    except KeyError as exc:
        raise HTTPException(404, f"alert {alert_id} not found") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RunBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _run_view(outcome.context)


@app.get("/runs/{alert_id}")
def get_run(alert_id: str) -> dict[str, Any]:
    ctx = RunContext.load(pipeline().runs_dir, alert_id)
    if ctx is None:
        raise HTTPException(404, f"no run for {alert_id}")
    return _run_view(ctx)


@app.get("/approvals")
def pending_approvals() -> list[dict[str, Any]]:
    p = pipeline()
    pending = []
    for path in sorted(p.runs_dir.glob("*.json")) if p.runs_dir.exists() else []:
        ctx = RunContext.load(p.runs_dir, path.stem)
        if ctx and ctx.status == "awaiting_approval":
            pending.append(
                {
                    "alert_id": ctx.alert_id,
                    "request": ctx.pending_approval,
                    "risk_score": ctx.assessment.score if ctx.assessment else None,
                }
            )
    return pending


@app.post("/runs/{alert_id}/approval")
def answer_approval(alert_id: str, body: ApprovalIn) -> dict[str, Any]:
    try:
        outcome = pipeline().resume(alert_id, body.model_dump())
    except KeyError as exc:  # already answered, or never paused
        raise HTTPException(409, exc.args[0] if exc.args else str(exc)) from exc
    except RunBusyError as exc:  # another answer for this alert is still running
        raise HTTPException(409, str(exc)) from exc
    return _run_view(outcome.context)


@app.get("/cases")
def list_cases(limit: int = 100) -> list[dict[str, Any]]:
    with session(pipeline().db_path) as conn:
        rows = conn.execute(
            "SELECT id, alert_id, decision, risk_score, approver, created_at FROM cases "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/audit/{alert_id}")
def audit(alert_id: str) -> list[dict[str, Any]]:
    with session(pipeline().db_path) as conn:
        ensure_audit_trace_column(conn)  # databases generated before audit rows carried a trace ID
        rows = conn.execute(
            "SELECT step, tool, arguments_hash, result_status, detail, timestamp, trace_id FROM audit_log "
            "WHERE alert_id=? ORDER BY id",
            (alert_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- offline experiments
@app.get("/models")
def list_models() -> list[dict[str, Any]]:
    """The model registry (config/models.yaml), with each model's role in this deployment."""
    return experiments.registry_view()


@app.get("/evals/datasets")
def eval_datasets() -> list[dict[str, Any]]:
    return experiments.datasets_view()


@app.get("/evals/thresholds")
def eval_thresholds() -> dict[str, float]:
    return load_thresholds()


@app.post("/evals/experiments", status_code=202)
def start_experiment(body: ExperimentIn) -> dict[str, Any]:
    """Run the chosen models on a labelled dataset in the background; poll /evals/runs for progress."""
    try:
        return {"run_ids": experiments.start_experiment(body.models, body.dataset, body.trials)}
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:  # a model whose provider has no credentials
        raise HTTPException(422, str(exc)) from exc
    except experiments.ExperimentBusyError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/evals/runs")
def eval_runs() -> dict[str, Any]:
    return {"runs": experiments.list_runs(), "busy": experiments.busy(), "default_compare": experiments.latest_batch()}


@app.get("/evals/runs/{run_id}")
def eval_run(run_id: str) -> dict[str, Any]:
    try:
        return experiments.summary(experiments.load_run(run_id))
    except KeyError as exc:
        raise HTTPException(404, f"no run {run_id}") from exc


@app.post("/evals/compare")
def eval_compare(body: CompareIn) -> dict[str, Any]:
    try:
        return experiments.compare(body.run_ids)
    except KeyError as exc:
        raise HTTPException(404, f"no run {exc}") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


# ---------------------------------------------------------------- online evaluation
@app.get("/quality/online")
def quality_online() -> dict[str, Any]:
    """Metrics from real use of this deployment: decisions, analyst agreement, judge reviews, controls, cost."""
    p = pipeline()
    return quality.online_metrics(p.db_path, p.runs_dir)


@app.get("/quality/investigations")
def quality_investigations() -> list[dict[str, Any]]:
    return quality.investigations(pipeline().runs_dir)


@app.post("/quality/judge/{alert_id}")
def quality_judge(alert_id: str, body: JudgeIn) -> dict[str, Any]:
    """Have a judge model review one finished investigation (a live call to the judge model)."""
    try:
        return quality.judge_investigation(alert_id, body.judge, get_settings())
    except KeyError as exc:
        raise HTTPException(404, exc.args[0] if exc.args else str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:  # missing credentials for the judge's provider
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # the judge model failed: quota, timeout, retired model, bad response
        payload = getattr(exc, "body", None)  # provider SDKs carry the provider's own message here
        errors = payload.get("errors", []) if isinstance(payload, dict) else []
        message = "; ".join(str(e.get("message", "")) for e in errors if isinstance(e, dict))
        raise HTTPException(502, f"judge call failed: {message or exc}"[:500]) from exc
