"""Offline experiments (registry, run store, comparison) and online evaluation (judge reviews of real runs)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from strands_evals.types import EvaluationOutput

from fraud_investigator import experiments, quality
from fraud_investigator.graph import InvestigationPipeline
from fraud_investigator.settings import Settings
from tests.conftest import write_test_registry

APPROVE = {"approved": True, "approver": "ana", "note": ""}


@pytest.fixture
def lab(settings: Settings, tmp_path: Path) -> Settings:
    """Settings whose registry and run store are scratch copies, so tests never touch the committed ones."""
    settings.paths.models = str(write_test_registry(tmp_path / "models.yaml"))
    settings.paths.eval_runs = str(tmp_path / "eval_runs")
    return settings


def _wait(timeout: float = 120) -> None:
    deadline = time.time() + timeout
    while experiments.busy():
        assert time.time() < deadline, "experiment did not finish"
        time.sleep(0.2)


# ---------------------------------------------------------------- registry
def test_registry_names_models_and_their_roles(lab: Settings) -> None:
    view = {m["name"]: m for m in experiments.registry_view(lab)}
    assert view["deepseek-v4.1-flash"]["roles"] == ["live model"]
    assert view["gemini-3.7-flash"]["roles"] == ["fallback"]
    assert view["llama-3.3-70b"]["roles"] == ["judge"]
    assert view["glm-5.3-flash"]["roles"] == []  # deprecated by Cloudflare on 2026-11-20
    assert view["scripted"]["roles"] == [] and not view["scripted"]["live"]  # test-only stand-in

    s = experiments.settings_for(experiments.get_model("gpt-oss-120b", lab), lab)
    assert s.model.provider == "cloudflare" and s.model.cloudflare.model_id == "@cf/openai/gpt-oss-120b"
    assert s.model.fallback is None  # a result must belong to one model


def test_live_models_need_their_providers_credentials(lab: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    view = {m["name"]: m for m in experiments.registry_view(lab)}
    assert view["scripted"]["missing_credentials"] == []  # offline test doubles always run
    assert view["deepseek-v4.1-flash"]["missing_credentials"] == ["CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"]
    assert view["gemini-3.7-flash"]["missing_credentials"] == ["GEMINI_API_KEY or GOOGLE_API_KEY"]
    with pytest.raises(ValueError, match=r"set CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN in .env"):
        experiments.start_experiment(["scripted", "deepseek-v4.1-flash"], "screen", 1, lab)
    assert not experiments.busy() and experiments.list_runs(lab) == []  # nothing started, nothing stored

    monkeypatch.setenv("GOOGLE_API_KEY", "set")
    assert experiments.missing_credentials("gemini") == []


def test_datasets_skip_scripted_misbehaviour_for_live_models() -> None:
    sizes = {d["key"]: d for d in experiments.datasets_view()}
    assert sizes["screen"]["cases"] == 3 and sizes["scenarios"]["cases"] == 11
    assert sizes["full"]["cases"] == 78 and sizes["full"]["live_cases"] < 78
    assert sizes["confirm"]["live_cases"] == 15
    assert experiments.dataset_key(experiments.dataset_cases("confirm", live=True)) == "confirm"


# ---------------------------------------------------------------- experiments and comparison
def test_experiment_runs_named_models_and_comparison_is_computed(lab: Settings) -> None:
    run_ids = experiments.start_experiment(["scripted", "scripted-lazy"], "scenarios", 1, lab)
    with pytest.raises(experiments.ExperimentBusyError):
        experiments.start_experiment(["scripted"], "screen", 1, lab)
    _wait()

    runs = {r["model"]["name"]: r for r in experiments.list_runs(lab)}
    assert {r["run_id"] for r in runs.values()} == set(run_ids)
    healthy, lazy = runs["scripted"], runs["scripted-lazy"]
    assert healthy["status"] == lazy["status"] == "completed"
    assert healthy["progress"] == {"done": 11, "total": 11}
    assert healthy["gate_failures"] == [] and lazy["gate_failures"]
    assert set(experiments.latest_batch(lab)) == set(run_ids)

    cmp = experiments.compare(run_ids, lab)
    rows = {r["model"]["name"]: r for r in cmp["rows"]}
    assert cmp["shared_cases"] == 11 and not cmp["case_sets_differ"]
    assert rows["scripted"]["verdict"] == "eligible" and rows["scripted"]["rank"] == 1
    assert rows["scripted-lazy"]["verdict"] == "ruled out"
    assert "required_tools" in rows["scripted-lazy"]["reason"]
    assert cmp["recommendation"].startswith("scripted passes every safety and behaviour check")
    assert len(cmp["matrix"]) == 11 and all(m[run_ids[0]]["passed"] for m in cmp["matrix"])


def test_comparison_of_the_recorded_model_screen() -> None:
    """The committed 11 November runs: the verdicts come out of the numbers, not out of written text."""
    names = ("deepseek-v4.1-flash", "glm-5.3-flash", "gpt-oss-120b", "gemini-3.7-flash")
    cmp = experiments.compare([f"20261111-110800-{n}" for n in names])
    rows = {r["model"]["name"]: r for r in cmp["rows"]}
    assert cmp["shared_cases"] == 3
    assert rows["deepseek-v4.1-flash"]["rank"] == 1  # fastest of the models that pass
    assert rows["gpt-oss-120b"]["verdict"] == "ruled out"
    assert "required_tools" in rows["gpt-oss-120b"]["reason"]
    assert "right decision through a flawed investigation" in rows["gpt-oss-120b"]["reason"]
    assert any("get_customer_profile" in e for e in rows["gpt-oss-120b"]["examples"])


def test_comparison_needs_two_completed_runs(lab: Settings) -> None:
    with pytest.raises(ValueError, match="at least two"):
        experiments.compare(["20261111-110800-gpt-oss-120b"])
    with pytest.raises(KeyError):
        experiments.load_run("../etc/passwd", lab)


# ---------------------------------------------------------------- online judge
class FakeJudge:
    """Stands in for the judge model: records what it was shown and returns a fixed review."""

    def __init__(self, score: float, passed: bool) -> None:
        self.score, self.passed = score, passed
        self.seen: list[Any] = []

    def __call__(self, rubric: str, /) -> FakeJudge:
        assert "no answer key" in rubric.lower()
        return self

    def evaluate(self, data: Any) -> list[EvaluationOutput]:
        self.seen.append(data)
        return [EvaluationOutput(score=self.score, test_pass=self.passed, reason="cites the evidence it relies on")]


def test_judge_reviews_a_finished_investigation(settings: Settings, cases: dict) -> None:
    alert_id = cases["legit_traveller"][0]["alert_id"]
    InvestigationPipeline(settings).start(alert_id)
    judge = FakeJudge(0.9, True)
    review = quality.judge_investigation(alert_id, "llama-3.3-70b", settings, evaluator_factory=judge)
    assert review["score"] == 0.9 and review["passed"]
    assert review["judge_model_id"] == "@cf/meta/llama-3.3-70b-instruct-fp8-fast"

    data = judge.seen[0]
    assert '"evidence"' in data.input and '"risk_assessment"' in data.input
    assert '"recommendation": "allow"' in data.actual_output and data.expected_output is None  # no answer key

    [row] = quality.investigations(settings.resolve(settings.paths.runs))
    assert row["judgement"]["score"] == 0.9 and row["judgements"] == 1
    online = quality.online_metrics(settings.database_path, settings.resolve(settings.paths.runs))
    assert online["judge"]["judged"] == 1 and online["judge"]["pass_rate"] == 1.0
    assert online["by_version"][0]["judged"] == 1


def test_judge_and_analyst_disagreements_are_listed(settings: Settings, cases: dict) -> None:
    alert_id = cases["account_takeover"][2]["alert_id"]
    pipeline = InvestigationPipeline(settings)
    pipeline.start(alert_id)
    with pytest.raises(ValueError, match="has not finished"):
        quality.judge_investigation(alert_id, "llama-3.3-70b", settings, evaluator_factory=FakeJudge(1, True))
    pipeline.resume(alert_id, APPROVE)
    quality.judge_investigation(alert_id, "llama-3.3-70b", settings, evaluator_factory=FakeJudge(0.4, False))

    judge = quality.online_metrics(settings.database_path, settings.resolve(settings.paths.runs))["judge"]
    assert judge["with_analyst"] == 1 and judge["agree_with_analyst"] == 0
    [d] = judge["disagreements"]
    assert d["alert_id"] == alert_id and d["analyst"] == "approved" and not d["judge_passed"]


def test_judge_must_be_a_live_model_and_the_run_must_exist(settings: Settings, cases: dict) -> None:
    with pytest.raises(KeyError):
        quality.judge_investigation("ALT-999999", "llama-3.3-70b", settings, evaluator_factory=FakeJudge(1, True))
    alert_id = cases["legit_traveller"][1]["alert_id"]
    InvestigationPipeline(settings).start(alert_id)
    with pytest.raises(ValueError, match="live model"):
        quality.judge_investigation(alert_id, "scripted", settings, evaluator_factory=FakeJudge(1, True))
