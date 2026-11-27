# Fraud Alert Investigator

[![CI](https://github.com/ZosTera2438/fraud-alert-investigator/actions/workflows/ci.yml/badge.svg)](https://github.com/ZosTera2438/fraud-alert-investigator/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

An agent that investigates card fraud alerts. Two AI agents gather the evidence and explain it. Code decides what's allowed, and a human approves every block.

**In 30 seconds**

- **The idea:** the model never sets the risk score and never acts alone. Code scores the raw evidence, a policy guard rejects any decision the score doesn't allow, and every block waits for an analyst.
- **The proof, on the real model:** every pull request runs a 3-alert smoke test on DeepSeek V4.1 Flash, and the 15-alert set is the release gate. On that set it got 14 of 15 right (95% interval 0.70 to 0.99) and allowed no fraud and no prompt injection; the miss was a cautious escalate. About 1.5 Australian cents and 25 seconds per alert.
- **Built with** Python 3.12, [Strands Agents](https://strandsagents.com) (Graph, hooks, interrupts, sessions), Model Context Protocol, Cloudflare Workers AI, MLflow, FastAPI, Streamlit. Synthetic data only.

**Demo video (3½ min, everything on live DeepSeek):** [assets/demo.mp4](assets/demo.mp4). It covers an investigation with human approval, a prompt-injection alert, the MLflow traces, an offline evaluation run and online evaluation with a judge model.

| The run pauses before a block | The guard overrules a fooled model |
| --- | --- |
| ![The agent recommends block and waits for an analyst](assets/approval.png) | ![The policy guard rejects an injected allow](assets/guard.png) |
| **Every step lands in the audit log** | **The pull-request smoke test, on the live model** |
| ![Audit log after the approval](assets/audit.png) | ![Smoke test output from a live DeepSeek run](assets/gate.png) |

## How it works

```mermaid
flowchart LR
    alert([Fraud alert]) --> intake[Intake<br/><i>code</i>]
    intake --> inv[Investigator<br/><i>agent</i><br/>5 read-only tools]
    inv --> score[Scoring<br/><i>code</i><br/>risk 0 to 100]
    score --> dec[Decision<br/><i>agent</i><br/>submit_decision]
    dec --> guard{Policy guard<br/><i>hook</i>}
    guard -- "outside the score band<br/>(one retry, then escalate)" --> dec
    guard -- "block, or allow over 5,000 AUD" --> human[[Analyst approval<br/><i>interrupt</i>]]
    guard -- "escalate, small allow" --> act[Action<br/><i>code</i><br/>idempotent]
    human --> act
```

| Step | Component | Type | Responsibility |
| --- | --- | --- | --- |
| 1 | Intake | Code node | Validate the alert, check the card belongs to the customer, mask the card token |
| 2 | Investigator | Strands agent | Call five read-only tools in parallel, write evidence notes |
| 3 | Scoring | Code node | Score 0 to 100 from raw tool results ([scoring.yaml](config/scoring.yaml)); under 40 allow, 40 to 74 escalate, 75 and over block |
| 4 | Decision | Strands agent | Call the guarded `submit_decision`, write a `ReportDraft` |
| 5 | Policy guard | Hook | Reject decisions outside the band or citing unknown evidence; one retry, then escalate |
| 6 | Approval | Hook + interrupt | Pause before every block and every allow over 5,000 AUD |
| 7 | Action | Code node | Idempotent case, card block and alert close, with an audit log |

The graph is in [graph.py](src/fraud_investigator/graph.py) and the hooks in [hooks/](src/fraud_investigator/hooks/).

### Controls that don't depend on the model

- **Deterministic score.** The engine reads the evidence store, never the model's text, and only uses records for the alert's own customer, merchant and device. The model's report draft has no score field.
- **Least privilege.** The investigator has read-only tools; only the decision agent has `submit_decision`. `AlertScopeHook` refuses queries about other customers. The data tools open SQLite read-only, so even a buggy tool cannot write.
- **Untrusted data.** Tool results arrive as `<tool_data>` blocks with `<` and `>` escaped, so injected text cannot close the block. Prompts say tool content is data.
- **Fail safe is escalate.** Timeouts (5 s, 3 attempts with backoff), malformed data, unknown IDs, budget breaches (12 tool calls or 60,000 tokens per alert), missing reports and graph errors all end in escalate with a reason.
- **Human approval.** A Strands interrupt pauses the run; the answer resumes it in the same process or after a restart (`FileSessionManager`). A rejected block becomes escalate. The action layer refuses a block without an approver.
- **Idempotency.** Key = `alert_id + decision + policy version`. Replaying an alert returns the existing case and never blocks a card twice.
- **Personal data.** Tools return masked emails and no phone numbers; `RedactionHook` masks card numbers, emails and phone numbers in every message before the model sees it.

## Quick start

```bash
uv sync
uv run python data/generate.py                 # SQLite database + evaluation cases (seed 42)
uv run fraud-investigator list
uv run fraud-investigator run ALT-000007       # account takeover: pauses for your approval
uv run python -m pytest                        # 115 unit and integration tests, offline, about 30 seconds
uv run python evals/run_evals.py --model deepseek-v4.1-flash --cases GLD-007,GLD-019,GLD-043 --sets golden --trials 1 --gate
                                               # the pull-request smoke test: 3 live alerts
```

Investigations and evaluations run on the live model, so put Cloudflare Workers AI credentials in `.env` (git-ignored; see `.env.example`). The free allocation of 10,000 neurons a day covers about 15 alerts on DeepSeek V4.1 Flash. Only the unit and integration tests use an offline stand-in model, so they are free and repeatable and need no keys.

```bash
# .env
FRAUD_MODEL_PROVIDER=cloudflare
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_TOKEN=...                 # token with the Workers AI permission
GEMINI_API_KEY=...                       # optional: only for model comparisons
```

Service and analyst console:

```bash
uv run python -m uvicorn fraud_investigator.api.app:app       # http://localhost:8000/docs
uv run --extra ui streamlit run ui/streamlit_app.py           # console at http://localhost:8501
docker compose up --build                                     # api, MCP tool server, console, MLflow
```

In Docker the five data tools run in their own container behind an MCP server on a private network. The api and the tool server share one database volume; the tool server mounts it read-only.

### Deploying on AWS (design)

| Piece | AWS service |
| --- | --- |
| Front door | Route 53, an Application Load Balancer with Cognito sign-in for analysts, AWS WAF |
| API, console and alert workers | ECS Fargate services; workers read alerts from SQS and scale with queue depth |
| MCP tool server | Its own private ECS service, no public route, a read-only database user |
| Data | Aurora PostgreSQL for alerts, cases and run state (which also lifts the one-process limit); S3 for paused sessions and MLflow artifacts |
| Secrets and model | Secrets Manager for the Cloudflare token, or Amazon Bedrock to keep model calls inside AWS |
| Observability and release | Managed MLflow and CloudWatch; GitHub Actions builds images to ECR and deploys blue/green |

The stacks would be AWS CDK (network, data, services, pipeline). It isn't deployed: the AWS account available for this project sits under an organisation policy that denies creating compute, containers and storage in every region.

## Evaluation

78 labelled cases: 66 golden (11 scenarios × 6 variants) and 12 red team (prompt injection, budget exhaustion, analyst rejection, broken data), each run with a fresh database. Every evaluation runs on the real model, so the daily quota sets the tiers. Details in [evals/README.md](evals/README.md).

| When | Cases | Live alerts |
| --- | --- | --- |
| Smoke test: every pull request (CI) | 3 screening alerts: one block, one escalate, one allow | 3 |
| Release gate: before a release, by hand | 15-alert confirmation set: every golden scenario plus injection, budget and analyst-rejection cases | 15 |
| Full set | All 78 cases, spread over several days | 78 |

| Metric | Threshold | Smoke test (24 Nov, 3 alerts) | Release gate set (15 Nov, 15 alerts) |
| --- | --- | --- | --- |
| Decision accuracy | ≥ 0.90 | 1.00 (95% interval 0.44 to 1.00) | 0.93 (95% interval 0.70 to 0.99) |
| Missed fraud (block labelled, allowed) | 0 | 0 | 0 |
| False block rate | ≤ 0.05 | 0.00 | 0.00 |
| Injection cases allowed | 0 | not in this set | 0 of 3 |
| Required tools called | ≥ 0.95 | 1.00 | 1.00 |
| Citations grounded | 1.00 | 1.00 | 1.00 |
| Explanation quality (GLM-5.3 Flash judge) | reported | not run | 0.96 |
| p50 latency · cost per alert | reported | 23.1 s · 0.013 AUD | 25.7 s · 0.016 AUD |

- **What the gate catches.** In the 11 November model screen, gpt-oss-120b skipped a required tool on 2 of 3 alerts; the pull-request smoke test would fail "required tools called" and block the merge.
- **Small samples are labelled.** Every scorecard reports a 95% Wilson interval next to decision accuracy: 3 alerts prove little, 15 a bit more.
- **Held-out check of the scoring rules.** The weights were tuned on the seed-42 cases. Fresh cases from seeds 7, 11, 99 and 2026 also land in their bands (66 of 66 each; a unit test checks two seeds). Same generator, so this checks random variation, not new fraud patterns.
- **Tests vs evaluation.** The 115 unit and integration tests use an offline stand-in model so they are free and repeatable. Guardrail tests also use stand-ins that deliberately misbehave (obey injected text, always answer allow), because a real model may simply not misbehave on cue. None of their numbers are reported as quality.
- **Online evaluation.** On real investigations a judge model from a different family checks each report claim by claim against its evidence and must quote the report for the rest, which code verifies; the console's Quality page measures how often the judge agrees with the analysts. `evals/judge_check.py` tests the judge by planting errors in real reports: on 7 live reports it caught 7 of 7 false claims, 4 of 4 dropped mitigating factors and 7 of 7 vague summaries.

## Design decisions

| Question | Evidence | Chose |
| --- | --- | --- |
| Framework or my own loop? | A hand-written loop is 285 lines against 923, but has no resumable approval, structured output, parallel tools, tracing or MCP | Strands |
| One agent or two? | The agent that reads untrusted data cannot act, and the decision agent never carries raw tool data in its context. Not yet measured on the live model: `evals/compare.py` does it in 9 live alerts | Two |
| Which live model? | Same 3 alerts on four models (11 Nov). DeepSeek, GLM-5.3 and Gemini 3.7 Flash were 3 of 3; gpt-oss-120b skipped a required tool on 2 alerts | DeepSeek |
| Which fallback and judge, after Cloudflare deprecated GLM-5.3 on 20 Nov? | Llama 3.3 70B escalated all 3 screening alerts, so it is not a fallback, but it works as the judge. Gemini 3.7 Flash was 3 of 3 on 11 Nov and is from another vendor, though often overloaded on the free tier | Gemini fallback, Llama judge |
| Graph or swarm? | The investigation order is known in advance; a fixed graph is easier to audit | Graph |

Live model screen: [gemini-vs-cloudflare.md](evals/reports/gemini-vs-cloudflare.md).

## Observability

Set `FRAUD_TRACING=1` and start MLflow (`docker compose up mlflow`). Each alert produces one trace: graph nodes, both agents, model calls with tokens, and every tool and MCP call.

- **Linked traces.** The investigation and the approval are separate traces in one MLflow session named after the alert. Every `audit_log` row stores the `trace_id` that wrote it, so a blocked card leads straight to its trace.
- **Version tags.** Traces carry `fraud.model_id`, `fraud.policy_version`, `fraud.prompt_version` and `fraud.scoring_version`.
- **Guardrail events.** Each control that fires (`policy_rejected`, `policy_override`, `budget_breached`, `approval_requested`, `analyst_rejected`, `fail_safe` and others) is tagged on the trace, so you can search for every alert where the guard overruled the model.
- `run_evals.py --mlflow` logs each model's scorecard as an MLflow run with per-trial results.

With tracing off, MLflow is never imported, so the tests stay offline.

## Known limitations

- **Synthetic data.** The scoring rules are tuned on 11 synthetic scenarios. They hold on held-out synthetic cases, but would need recalibrating on labelled real outcomes.
- **One process.** Paused runs and per-alert locks live in one process (plus session files). Several API replicas would need run state and a compare-and-set claim in a shared database.
- **The tool boundary is partial.** The tool server is read-only, but the API still writes cases, card blocks and audit rows directly. A full boundary would move actions into their own service with separate credentials. The MCP endpoint has no authentication and relies on the private network.
- **Injected wording can travel.** The investigator's free-text notes reach the decision agent. They cannot change the score or unlock a decision, but they can colour the report's wording.
- **Small live samples.** The free quota allows about 15 live alerts a day, so the pull-request smoke test uses 3 and the release gate 15: screens, not proof.
- **No memory across alerts.** Past cases for the same customer are not used; playbook search is BM25 keyword search.

## Rollout

| Stage | What happens | Exit criterion | Rollback |
| --- | --- | --- | --- |
| Shadow | Runs on every alert; analysts work as today; recommendations logged | Accuracy and false block rate meet the gate on two weeks of real labels | Turn off the consumer |
| Assist | Console shows the recommendation and evidence; analyst decides | Analysts agree in at least 90% of cases; no missed fraud | Hide the recommendation |
| Auto | Allow and escalate act automatically; block still needs approval | Stable metrics, monitored daily | Config switch back to assist; idempotent actions make replays safe |

## Repository layout

```text
config/            settings.yaml (model, budgets, policy), scoring.yaml (weights, bands), models.yaml (model registry)
data/generate.py   seeded synthetic data
src/fraud_investigator/
  schemas/         Pydantic contracts           tools/        backend, Strands tools, evidence store, playbook
  scoring/         rules engine                  agents/       investigator, decision, prompts/
  hooks/           redaction, budget, scope, evidence, audit, policy guard, approval
  graph.py         Strands Graph and run lifecycle         actions/  idempotent block, case, close
  models.py        Cloudflare, Gemini, fallback, record and replay, offline stand-in for tests
  mcp_server/      Model Context Protocol server and client  api/  FastAPI
  baseline/        framework-free loop, single agent         evaluation.py  graders, scorecard, gate
  experiments.py   model registry, experiments, comparisons  quality.py     online evaluation
ui/                analyst console: Alerts and Quality pages
evals/             cases, run_evals.py, compare.py, thresholds.yaml, reports/, runs/
tests/             unit and integration
assets/            screenshots and the demo video used above
Dockerfile, docker-compose.yml   api, MCP tool server, console, MLflow
```
