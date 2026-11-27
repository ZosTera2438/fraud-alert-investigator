"""Traces, guardrail events and the audit log joined by trace ID.

Uses a throwaway MLflow file store, so these tests run offline like the rest of the suite.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fraud_investigator.db import session
from fraud_investigator.graph import InvestigationPipeline
from fraud_investigator.hooks import write_audit
from fraud_investigator.settings import Settings

APPROVE = {"approved": True, "approver": "ana", "note": "confirmed"}


@pytest.fixture
def traced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Tracing on, into a local file store; restored afterwards."""
    import mlflow

    from fraud_investigator import observability

    monkeypatch.setenv("MLFLOW_ALLOW_FILE_STORE", "true")
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri((tmp_path / "mlruns").as_uri())
    mlflow.set_experiment("fraud-test")
    monkeypatch.setattr(observability, "_configured", True)
    yield mlflow
    mlflow.set_tracking_uri(previous)


def _trace(mlflow: Any, trace_id: str) -> Any:
    flush = getattr(mlflow, "flush_trace_async_logging", None)
    if flush is not None:
        flush()
    trace = mlflow.get_trace(trace_id)
    assert trace is not None, trace_id
    return trace


def _audit(db: Path, alert_id: str) -> list[sqlite3.Row]:
    with session(db) as conn:
        return conn.execute(
            "SELECT step, result_status, trace_id FROM audit_log WHERE alert_id=? ORDER BY id", (alert_id,)
        ).fetchall()


def test_investigation_and_approval_are_linked_traces(traced: Any, settings: Settings, cases: dict) -> None:
    alert_id = cases["account_takeover"][0]["alert_id"]
    pipeline = InvestigationPipeline(settings)
    pipeline.start(alert_id)
    done = pipeline.resume(alert_id, APPROVE)

    first, second = done.context.trace_ids
    assert done.context.trace_id == second
    investigate, resume = _trace(traced, first), _trace(traced, second)

    # One session per alert, and the resume trace points back at the investigation.
    for trace in (investigate, resume):
        assert trace.info.trace_metadata["mlflow.trace.session"] == alert_id
        assert trace.info.tags["fraud.alert_id"] == alert_id
    assert investigate.info.tags["fraud.phase"] == "investigate"
    assert resume.info.tags["fraud.phase"] == "resume"
    assert resume.info.tags["fraud.previous_trace_id"] == first

    # Versions that change behaviour between releases.
    tags = investigate.info.tags
    assert tags["fraud.policy_version"] == settings.policy.version
    assert tags["fraud.prompt_version"] == "v1"
    assert tags["fraud.model_id"] == done.context.model_id
    assert tags["fraud.scoring_version"]

    # The approval request is a control firing on the first trace; the outcome is on the second.
    assert investigate.info.tags["fraud.guardrail.approval_requested"] == "true"
    root = next(s for s in investigate.data.spans if s.name == "investigate_alert")
    assert "guardrail.approval_requested" in {e.name for e in root.events}
    assert resume.info.tags["fraud.decision"] == "block"
    assert resume.info.tags["fraud.case_id"] == done.context.case_id

    # Every audit row joins to the trace of the segment that wrote it.
    rows = _audit(settings.database_path, alert_id)
    assert rows and all(r["trace_id"] in {first, second} for r in rows)
    by_step = {(r["step"], r["result_status"]): r["trace_id"] for r in rows}
    assert by_step[("intake", "ok")] == first
    assert by_step[("approval", "requested")] == first
    assert by_step[("approval", "answered")] == second
    assert by_step[("action", "ok")] == second


def test_policy_rejection_is_searchable(traced: Any, settings: Settings, cases: dict) -> None:
    alert_id = cases["account_takeover"][1]["alert_id"]
    outcome = InvestigationPipeline(settings, behaviour="always_allow").start(alert_id)
    assert outcome.report is not None and outcome.report.recommendation == "escalate"

    trace_id = outcome.context.trace_id
    assert trace_id is not None
    trace = _trace(traced, trace_id)
    assert trace.info.tags["fraud.guardrail.policy_rejected"] == "true"
    assert "policy_rejected" in trace.info.tags["fraud.guardrails"].split(",")
    root = next(s for s in trace.data.spans if s.name == "investigate_alert")
    rejected = [e for e in root.events if e.name == "guardrail.policy_rejected"]
    assert rejected and "allow" in rejected[0].attributes["detail"]

    found = traced.search_traces(filter_string="tags.`fraud.guardrail.policy_rejected` = 'true'", return_type="list")
    assert trace_id in {t.info.trace_id for t in found}


def test_second_invalid_decision_records_policy_override(settings: Settings, cases: dict) -> None:
    from fraud_investigator.hooks import PolicyGuardHook

    alert_id = cases["account_takeover"][1]["alert_id"]
    pipeline = InvestigationPipeline(settings)
    ctx = pipeline._intake_context(alert_id)
    ctx.assessment = pipeline.engine.score(ctx.alert, ctx.evidence)
    guard = PolicyGuardHook(ctx, max_retries=1)

    class Event:
        def __init__(self) -> None:
            self.tool_use = {"name": "submit_decision", "input": {"alert_id": alert_id, "decision": "allow"}}
            self.cancel_tool: str | bool = False

    guard.on_tool(Event())  # first: rejected back to the model
    second = Event()
    guard.on_tool(second)  # second: rewritten to escalate
    assert second.tool_use["input"]["decision"] == "escalate"
    assert [e.name for e in ctx.guardrail_events] == ["policy_rejected", "policy_override"]


def test_guardrail_events_are_kept_on_the_run_with_tracing_off(settings: Settings, cases: dict) -> None:
    case = cases["budget_exhausted"][0]
    outcome = InvestigationPipeline(settings, overrides=case["overrides"]).start(case["alert_id"])
    ctx = outcome.context
    assert ctx.trace_id is None and ctx.trace_ids == []
    assert "budget_breached" in {e.name for e in ctx.guardrail_events}
    assert all(r["trace_id"] is None for r in _audit(settings.database_path, case["alert_id"]))


def test_audit_log_gains_trace_column_on_old_databases(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with session(db) as conn:
        conn.execute(
            "CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, alert_id TEXT NOT NULL, step TEXT NOT NULL, "
            "tool TEXT, arguments_hash TEXT, result_status TEXT NOT NULL, detail TEXT, timestamp TEXT NOT NULL)"
        )
    write_audit(db, "ALT-1", "intake", "ok", trace_id="tr-abc")
    assert [tuple(r) for r in _audit(db, "ALT-1")] == [("intake", "ok", "tr-abc")]
