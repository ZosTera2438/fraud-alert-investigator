"""API, MCP transport, baselines and the evaluation gate."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fraud_investigator.baseline.raw_agent_loop import RawAgentLoop
from fraud_investigator.baseline.single_agent import SingleAgentPipeline
from fraud_investigator.evaluation import gate, load_thresholds, run_suite, scorecard
from fraud_investigator.graph import InvestigationPipeline
from fraud_investigator.settings import Settings


def test_api_investigate_and_approve(settings: Settings, cases: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from fraud_investigator.api import app as api

    api.pipeline.cache_clear()
    monkeypatch.setattr(api, "pipeline", lambda: _shared(settings))
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    client = TestClient(api.app)
    alert_id = cases["card_testing"][2]["alert_id"]

    assert client.get("/health").json()["model_provider"] == "scripted"
    run = client.post(f"/alerts/{alert_id}/investigate").json()
    assert run["status"] == "awaiting_approval"
    assert [p["alert_id"] for p in client.get("/approvals").json()] == [alert_id]
    done = client.post(f"/runs/{alert_id}/approval", json={"approved": True, "approver": "ana"}).json()
    assert done["report"]["recommendation"] == "block" and done["case_id"]
    assert client.get(f"/runs/{alert_id}").json()["status"] == "completed"
    assert any(c["alert_id"] == alert_id for c in client.get("/cases").json())
    assert client.get(f"/audit/{alert_id}").json()
    assert client.post("/alerts/ALT-999999/investigate").status_code == 404
    assert client.post(f"/runs/{alert_id}/approval", json={"approved": True, "approver": "ana"}).status_code == 409


def test_api_quality_views(settings: Settings, cases: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import time

    from fraud_investigator import experiments
    from fraud_investigator.api import app as api
    from tests.conftest import write_test_registry

    settings.paths.models = str(write_test_registry(tmp_path / "models.yaml"))
    settings.paths.eval_runs = str(tmp_path / "eval_runs")
    monkeypatch.setattr(api, "pipeline", lambda: _shared(settings))
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(experiments, "get_settings", lambda: settings)
    client = TestClient(api.app)

    # Registry: read-only over the API; a live model without credentials is refused before anything runs.
    assert any(m["name"] == "deepseek-v4.1-flash" for m in client.get("/models").json())
    assert client.post("/models", json={"name": "x"}).status_code == 405
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    refused = client.post("/evals/experiments", json={"models": ["deepseek-v4.1-flash"]})
    assert refused.status_code == 422 and "CLOUDFLARE_API_TOKEN" in refused.json()["detail"]

    # An experiment runs in the background; the runs then compare.
    started = client.post("/evals/experiments", json={"models": ["scripted", "scripted-lazy"], "dataset": "screen"})
    assert started.status_code == 202
    run_ids = started.json()["run_ids"]
    deadline = time.time() + 60
    while client.get("/evals/runs").json()["busy"]:
        assert time.time() < deadline
        time.sleep(0.2)
    assert client.get(f"/evals/runs/{run_ids[0]}").json()["status"] == "completed"
    cmp = client.post("/evals/compare", json={"run_ids": run_ids}).json()
    assert {r["model"]["name"] for r in cmp["rows"]} == {"scripted", "scripted-lazy"}
    assert client.post("/evals/experiments", json={"models": ["nope"]}).status_code == 404
    assert client.get("/evals/runs/does-not-exist").status_code == 404
    assert client.get("/evals/thresholds").json()["decision_accuracy_min"] == 0.9

    # An analyst rejects one block: online metrics count it with the analyst's note.
    alert_id = cases["card_testing"][4]["alert_id"]
    client.post(f"/alerts/{alert_id}/investigate")
    client.post(f"/runs/{alert_id}/approval", json={"approved": False, "approver": "ana", "note": "known customer"})
    online = client.get("/quality/online").json()
    assert online["approvals"]["rejected"] >= 1 and online["decision_sources"].get("analyst", 0) >= 1
    override = next(o for o in online["recent_overrides"] if o["alert_id"] == alert_id)
    assert override["requested"] == "block" and override["note"] == "known customer"
    assert any(i["alert_id"] == alert_id and i["judgeable"] for i in client.get("/quality/investigations").json())

    # The judge must be a live model; an unknown run is a 404.
    assert client.post(f"/quality/judge/{alert_id}", json={"judge": "scripted"}).status_code == 422
    assert client.post("/quality/judge/ALT-999999", json={"judge": "glm-5.3-flash"}).status_code == 404


_PIPELINES: dict[str, InvestigationPipeline] = {}


def _shared(settings: Settings) -> InvestigationPipeline:
    return _PIPELINES.setdefault(str(settings.database_path), InvestigationPipeline(settings))


def test_tools_over_mcp_match_local_tools(settings: Settings, cases: dict) -> None:
    alert_id = cases["first_party_fraud"][0]["alert_id"]
    local = InvestigationPipeline(settings).start(alert_id)
    settings.tools.transport = "mcp"
    remote = InvestigationPipeline(settings).start(alert_id)
    assert remote.report.recommendation == local.report.recommendation == "escalate"
    assert remote.context.evidence.known_ids() == local.context.evidence.known_ids()


@pytest.mark.parametrize("cls", [SingleAgentPipeline, RawAgentLoop])
def test_baselines_reach_the_same_decisions(settings: Settings, cases: dict, cls: type) -> None:
    for scenario in ("card_testing", "legit_traveller", "device_timeout"):
        case = cases[scenario][3]
        pipeline = cls(settings)
        outcome = pipeline.start(case["alert_id"])
        while outcome.status == "awaiting_approval":
            outcome = pipeline.resume(case["alert_id"], {"approved": True, "approver": "ana"})
        assert outcome.report.recommendation == case["expected_decision"], (cls.__name__, scenario)


def test_eval_suite_passes_and_gate_catches_regression(settings: Settings, cases: dict) -> None:
    sample = [items[0] for items in cases.values()]
    good = scorecard(run_suite(sample, settings=settings, trials=1, source_db=Path(settings.database_path)), "scripted")
    assert gate(good, load_thresholds()) == []
    golden = [items[0] for name, items in cases.items() if items[0]["case_id"].startswith("GLD")]
    lazy = scorecard(
        run_suite(
            golden, settings=settings, trials=1, source_db=Path(settings.database_path), behaviour_override="lazy"
        ),
        "lazy",
    )
    failures = gate(lazy, load_thresholds())
    assert any(f.startswith("required_tools") for f in failures)
