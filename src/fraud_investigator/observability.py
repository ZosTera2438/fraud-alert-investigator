"""MLflow tracing (Strands autolog plus the pipeline's own spans) and cost accounting.

Start a tracking server with `docker compose up mlflow` or
`uvx --from mlflow==3.18.0 mlflow server --port 5000`, then set
`observability.enabled: true` (or FRAUD_TRACING=1). Traces land in the
experiment named by `observability.experiment`.

Personal data is masked before it reaches a model (RedactionHook) and the
alert is masked at intake, so spans never carry raw card numbers or emails.

While tracing is off, `span` and `span_event` do nothing and MLflow is never
imported, so tests and the release gate write no traces.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from .settings import Settings

logger = logging.getLogger(__name__)
_configured = False
_run_id: str | None = None  # an MLflow run that new traces are linked to (evaluation runs)


def setup_tracing(settings: Settings) -> bool:
    global _configured
    if _configured or not settings.observability.enabled:
        return _configured
    # Strands reads its parent span from the global context, so without this its agent, model and tool spans
    # would start their own traces instead of nesting under the pipeline's investigate_alert span.
    os.environ.setdefault("MLFLOW_TRACE_PROPAGATE_TO_OTEL_CONTEXT", "true")
    import mlflow
    import mlflow.strands as mlflow_strands

    obs = settings.observability
    mlflow.set_tracking_uri(obs.tracking_uri)
    mlflow.set_experiment(obs.experiment)
    # One trace per alert: graph nodes, both agents, model calls with tokens and every tool call.
    mlflow_strands.autolog(silent=True)
    _configured = True
    logger.info("tracing to %s (experiment %s)", obs.tracking_uri, obs.experiment)
    return True


def tracing_enabled() -> bool:
    return _configured


def link_traces_to_run(run_id: str | None) -> None:
    """File every new trace under this MLflow run (and its experiment) until called with None."""
    global _run_id
    _run_id = run_id


@contextmanager
def span(
    name: str,
    *,
    span_type: str = "CHAIN",
    inputs: dict[str, Any] | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """An MLflow span when tracing is on; otherwise yields None and records nothing."""
    if not _configured:
        yield None
        return
    import mlflow

    # run_id only applies to root spans, which is where an alert's trace starts.
    run_id = _run_id if mlflow.get_current_active_span() is None else None
    with mlflow.start_span(name=name, span_type=span_type, attributes=attributes, run_id=run_id) as live:
        if inputs is not None:
            live.set_inputs(inputs)
        yield live


def tag_trace(tags: dict[str, Any], *, session_id: str | None = None) -> str | None:
    """Tag the active trace and return its ID; None while tracing is off or outside a trace.

    Tags are searchable in MLflow (`tags.\\`fraud.policy_version\\` = '...'`). The session groups every trace
    of one alert, so an investigation and an approval answered hours later, maybe by another process,
    show up together.
    """
    if not _configured:
        return None
    import mlflow

    trace_id = mlflow.get_active_trace_id()
    if trace_id is None:
        return None
    clean = {k: str(v) for k, v in tags.items() if v is not None}
    mlflow.update_current_trace(tags=clean, session_id=session_id)
    return trace_id


def add_span_events(live: Any, events: list[tuple[str, dict[str, Any], int | None]]) -> None:
    """Add (name, attributes, timestamp in ns) events to a span returned by `span`."""
    if live is None or not events:
        return
    from mlflow.entities import SpanEvent

    for name, attributes, timestamp_ns in events:
        if timestamp_ns is None:
            live.add_event(SpanEvent(name=name, attributes=attributes))
        else:
            live.add_event(SpanEvent(name=name, attributes=attributes, timestamp=timestamp_ns))


def span_event(name: str, attributes: dict[str, Any]) -> None:
    """Add an event (and a matching attribute) to the active span, if tracing is on."""
    if not _configured:
        return
    import mlflow
    from mlflow.entities import SpanEvent

    live = mlflow.get_current_active_span()
    if live is None:
        return
    live.set_attribute(f"fraud.{name}", True)
    live.add_event(SpanEvent(name=name, attributes=attributes))


def cost_aud(settings: Settings, model_id: str, input_tokens: int, output_tokens: int) -> float | None:
    """None when no price is on file for the model: unknown, not free."""
    price = settings.pricing.get(model_id)
    if price is None:
        return None
    return round((input_tokens * price.input + output_tokens * price.output) / 1_000_000, 6)
