"""Regression tests: eval target behaviour, read-only data tools, and the accuracy interval."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from fraud_investigator.db import session
from fraud_investigator.evaluation import wilson_interval
from fraud_investigator.experiments import ModelEntry, resolve_targets
from fraud_investigator.tools.backend import DataBackend

REGISTRY = {
    "scripted": ModelEntry(name="scripted", provider="scripted"),
    "scripted-lazy": ModelEntry(name="scripted-lazy", provider="scripted", behaviour="lazy"),
    "deepseek": ModelEntry(name="deepseek", provider="cloudflare", model_id="@cf/deepseek"),
}


def test_registry_behaviour_reaches_the_run() -> None:
    # Before the fix, --model scripted-lazy ran the diligent test model and the gate passed.
    assert resolve_targets(["scripted-lazy"], [], None, REGISTRY, "scripted") == [("scripted", None, "lazy")]


def test_behaviour_flag_overrides_every_target() -> None:
    targets = resolve_targets(["scripted-lazy", "deepseek"], ["scripted"], "always_allow", REGISTRY, "scripted")
    assert [t[2] for t in targets] == ["always_allow"] * 3


def test_provider_model_pairs_and_default() -> None:
    assert resolve_targets(["gemini:gemini-x"], [], None, REGISTRY, "scripted") == [("gemini", "gemini-x", None)]
    assert resolve_targets(["deepseek"], [], None, REGISTRY, "scripted") == [("cloudflare", "@cf/deepseek", None)]
    assert resolve_targets([], [], None, REGISTRY, "cloudflare") == [("cloudflare", None, None)]


def test_read_only_session_refuses_writes(workdir: Path) -> None:
    with session(workdir / "fraud.db", read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] > 0
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE cards SET status='blocked'")


def test_data_tools_still_read_through_read_only_connections(workdir: Path) -> None:
    backend = DataBackend(workdir / "fraud.db", retry_wait_seconds=0)
    alerts = backend.list_alerts(limit=1)
    assert alerts
    assert backend.load_alert(alerts[0]["id"])["alert_id"] == alerts[0]["id"]


def test_wilson_interval() -> None:
    assert wilson_interval(14, 15) == [0.7, 0.99]
    assert wilson_interval(78, 78) == [0.95, 1.0]
    assert wilson_interval(0, 0) is None
