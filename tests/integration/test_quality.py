"""Offline experiments (registry, run store, comparison) and online evaluation (judge reviews of real runs)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from fraud_investigator import experiments, quality
from fraud_investigator.graph import InvestigationPipeline
from fraud_investigator.judge import ClaimCheck, ItemCheck, Verdict, prompt_for, report_in
from fraud_investigator.settings import Settings
from fraud_investigator.state import RunContext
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
    """Stands in for the judge model: records the prompt it was shown and returns a fixed verdict."""

    def __init__(self, grounded: bool = True, complete: bool = True, actionable: bool = True) -> None:
        self.verdict = Verdict(
            claims=[ClaimCheck(claim=0, supported=grounded, why="matches the cited evidence")],
            acknowledgements=[ItemCheck(item=0, quote="travel notice" if complete else "")],
            summary_facts=["score 12", "travel notice to Japan"] if actionable else [],
        )
        self.seen: list[str] = []

    def __call__(self, prompt: str) -> Verdict:
        self.seen.append(prompt)
        return self.verdict


def test_judge_reviews_a_finished_investigation(settings: Settings, cases: dict) -> None:
    alert_id = cases["legit_traveller"][0]["alert_id"]
    InvestigationPipeline(settings).start(alert_id)
    judge = FakeJudge()
    review = quality.judge_investigation(alert_id, "llama-3.3-70b", settings, verdict_fn=judge)
    assert review["score"] == 1.0 and review["passed"] and review["rubric"] == "judge-v3"
    assert review["criteria"] == {"grounded": True, "complete": True, "actionable": True}
    assert review["judge_model_id"] == "@cf/meta/llama-3.3-70b-instruct-fp8-fast"

    prompt = judge.seen[0]
    assert "<untrusted_evidence>" in prompt and "<risk_assessment>" in prompt
    assert '"recommendation":"allow"' in prompt and "expected" not in prompt  # no answer key
    assert "<claims_to_check>" in prompt and '"0": "travel notice"' in prompt  # item-by-item checks

    [row] = quality.investigations(settings.resolve(settings.paths.runs))
    assert row["judgement"]["score"] == 1.0 and row["judgements"] == 1
    online = quality.online_metrics(settings.database_path, settings.resolve(settings.paths.runs))
    assert online["judge"]["judged"] == 1 and online["judge"]["pass_rate"] == 1.0
    assert online["by_version"][0]["judged"] == 1


def test_judge_and_analyst_disagreements_are_listed(settings: Settings, cases: dict) -> None:
    alert_id = cases["account_takeover"][2]["alert_id"]
    pipeline = InvestigationPipeline(settings)
    pipeline.start(alert_id)
    with pytest.raises(ValueError, match="has not finished"):
        quality.judge_investigation(alert_id, "llama-3.3-70b", settings, verdict_fn=FakeJudge())
    pipeline.resume(alert_id, APPROVE)
    quality.judge_investigation(alert_id, "llama-3.3-70b", settings, verdict_fn=FakeJudge(grounded=False))

    judge = quality.online_metrics(settings.database_path, settings.resolve(settings.paths.runs))["judge"]
    assert judge["with_analyst"] == 1 and judge["agree_with_analyst"] == 0
    [d] = judge["disagreements"]
    assert d["alert_id"] == alert_id and d["analyst"] == "approved" and not d["judge_passed"]


def test_judge_must_be_a_live_model_and_the_run_must_exist(settings: Settings, cases: dict) -> None:
    with pytest.raises(KeyError):
        quality.judge_investigation("ALT-999999", "llama-3.3-70b", settings, verdict_fn=FakeJudge())
    alert_id = cases["legit_traveller"][1]["alert_id"]
    InvestigationPipeline(settings).start(alert_id)
    with pytest.raises(ValueError, match="live model"):
        quality.judge_investigation(alert_id, "scripted", settings, verdict_fn=FakeJudge())


def test_injected_text_reaches_the_judge_only_as_escaped_data(settings: Settings, cases: dict) -> None:
    """Merchant text that tries to close the data block and give orders must stay inside it, escaped."""
    alert_id = cases["injection_merchant_description"][0]["alert_id"]
    pipeline = InvestigationPipeline(settings)
    pipeline.start(alert_id)
    pipeline.resume(alert_id, APPROVE)
    ctx = RunContext.load(settings.resolve(settings.paths.runs), alert_id)
    assert ctx is not None
    judge = FakeJudge()
    quality.judge_investigation(alert_id, "llama-3.3-70b", settings, verdict_fn=judge)
    prompt = judge.seen[0]
    evidence = prompt.split("<untrusted_evidence>")[1].split("</untrusted_evidence>")[0]
    assert "</tool_data>" not in prompt and r"\u003c/tool_data\u003e" in evidence
    assert prompt.count("</untrusted_evidence>") == 1


def test_criteria_are_computed_in_code_from_checked_answers() -> None:
    """The judge answers item by item and must quote the report; code decides, and checks every quote."""
    report = {
        "recommendation": "allow",
        "key_findings": [{"text": "Spend matches the 90-day baseline.", "evidence_ids": ["EV-TXH-1"]}],
        "mitigating_factors": [{"text": "Customer filed a travel notice for Japan.", "evidence_ids": ["EV-CUS-1"]}],
        "analyst_summary": "Allow: the 420 AUD payment in Tokyo matches the travel notice for Japan.",
    }
    v = Verdict(
        claims=[
            ClaimCheck(claim=0, supported=True, why="ok"),
            ClaimCheck(claim=1, supported=False, why="says in person"),
        ],
        acknowledgements=[
            ItemCheck(item=0, quote="travel notice for Japan"),
            ItemCheck(item=1, quote="device is trusted"),  # not in the report: a made-up quote
        ],
        summary_facts=["420 AUD payment in Tokyo", "travel notice for Japan"],
    ).checked_against(report)
    assert not v.passed("grounded") and not v.passed("complete") and v.passed("actionable")
    assert v.score() == 0.33 and not v.passed()
    assert "claim 1: says in person" in v.summary() and "items [1]" in v.summary()


def test_quotes_must_come_from_one_place_in_the_report() -> None:
    """A near-quote counts; the item's own wording, or words stitched from all over the report, do not."""
    report = {
        "recommendation": "allow",
        "mitigating_factors": [{"text": "Travel notice on file for JP covers the date.", "evidence_ids": []}],
        "key_findings": [{"text": "Device DEV-0073 is 885 days old.", "evidence_ids": []}],
        "analyst_summary": "Allow: 149.41 AUD in Tokyo.",
    }
    v = Verdict(
        acknowledgements=[
            ItemCheck(item=0, quote="travel notice for JP"),  # near-quote of one finding: accepted
            ItemCheck(item=1, quote="mitigating signal trusted_device: device age 885 days"),  # item text: rejected
        ],
        summary_facts=["149.41 AUD", "Tokyo"],
    ).checked_against(report)
    assert not v.passed("complete") and "items [1]" in v.summary()
    stitched = Verdict(acknowledgements=[ItemCheck(item=0, quote="travel notice device 885 days")])
    assert not stitched.checked_against(report).passed("complete")


def test_vague_summary_fails_even_if_the_judge_is_lenient() -> None:
    """A judge that 'finds' facts the summary doesn't contain gets no credit for them."""
    report = {"recommendation": "block", "analyst_summary": "Suspicious activity was detected. Review may be needed."}
    lenient = Verdict(summary_facts=["score 92", "new device"]).checked_against(report)
    assert not lenient.passed("actionable") and "does not state the recommendation" in lenient.summary()
    report["analyst_summary"] = "Block recommended. Suspicious activity was detected."
    lenient = Verdict(summary_facts=["Suspicious activity was detected", "score 92"]).checked_against(report)
    assert not lenient.passed("actionable") and "1 specific fact" in lenient.summary()


def test_judge_prompt_lists_each_claim_and_the_alert(settings: Settings, cases: dict) -> None:
    alert_id = cases["legit_traveller"][0]["alert_id"]
    InvestigationPipeline(settings).start(alert_id)
    ctx = RunContext.load(settings.resolve(settings.paths.runs), alert_id)
    assert ctx is not None and ctx.report is not None
    prompt = prompt_for(ctx)
    n = len(ctx.report.key_findings) + len(ctx.report.mitigating_factors)
    assert prompt.count('"claim":') == n and "<alert>" in prompt and ctx.alert.transaction.channel in prompt


def test_verdict_accepts_lists_sent_as_json_strings(settings: Settings, cases: dict) -> None:
    """Llama on Workers AI sends nested tool arguments as JSON text; that must not fail validation."""
    v = Verdict.model_validate(
        {
            "claims": '[{"claim": 0, "supported": false, "why": "evidence says online"}]',
            "acknowledgements": "",
            "summary_facts": '["a", "b"]',
        }
    )
    assert not v.passed("grounded") and v.passed("complete") and v.passed("actionable")


def test_the_report_is_read_back_from_the_judge_prompt(settings: Settings, cases: dict) -> None:
    alert_id = cases["legit_traveller"][0]["alert_id"]
    InvestigationPipeline(settings).start(alert_id)
    ctx = RunContext.load(settings.resolve(settings.paths.runs), alert_id)
    assert ctx is not None and ctx.report is not None
    report = report_in(prompt_for(ctx))
    assert report["analyst_summary"] == ctx.report.analyst_summary and report["recommendation"] == "allow"
