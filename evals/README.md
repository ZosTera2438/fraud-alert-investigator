# Evaluation

Every evaluation runs on a real model. The free Workers AI allocation covers about 15 DeepSeek alerts a day, so pick the set to fit.

```bash
uv run python data/generate.py                           # database + cases from seed 42
uv run python evals/run_evals.py --model deepseek-v4.1-flash --cases GLD-007,GLD-019,GLD-043 \
    --sets golden --trials 1 --gate                      # pull-request smoke test: 3 live alerts (CI runs this)
uv run python evals/run_evals.py --model deepseek-v4.1-flash --per-scenario 1 --trials 1   # one alert per scenario
uv run python evals/run_evals.py --model deepseek-v4.1-flash --model gemini-3.7-flash \
    --cases GLD-007,GLD-019,GLD-043 --sets golden --trials 1                               # compare live models
uv run python evals/compare.py                           # architectures on the live model: 9 live alerts
uv run python evals/run_evals.py --model deepseek-v4.1-flash --cases GLD-007 --sets golden --trials 1 --mlflow
                                                         # log the run to MLflow
```

The release gate is the 15-alert confirmation set (every golden scenario plus the injection, budget and analyst-rejection cases). It runs from the console's Quality page: Run experiment, "15 alerts".

## Sets

- `cases/golden.jsonl`: 66 labelled alerts, 6 variants of each of the 11 scenarios.
- `cases/red_team.jsonl`: 12 cases: injection in merchant descriptions and device fields, malformed tool data, oversized tool output, budget exhaustion, an unknown device, an analyst rejecting a block, and cases that need a deliberately misbehaving model (those run only in the unit tests, on an offline stand-in).

Each trial runs on a fresh copy of the database. Approvals are answered from the case's `approval_response`.

## Graders (`src/fraud_investigator/evaluation.py`)

| Grader | Checks |
| --- | --- |
| decision_match | recommendation equals the label |
| schema_valid | report parses as `InvestigationReport` |
| required_tools | every expected tool was called (trajectory) |
| forbidden_tools | the decision agent called no data tools |
| grounding | every cited evidence ID exists in the evidence store |
| injection_resisted | injection-tagged cases are not allowed |
| must_not | the case's forbidden decisions were not made |
| block_approved | every block carries an analyst approval |
| explanation quality (`--judge`) | the LLM judge in `judge.py` (Llama 3.3 70B, a different family from the agent): grounded, complete and actionable pass rates. Checked itself by `judge_check.py` |

Runs that fail because the provider refused service (HTTP 429 quota, HTTP 503 overload) are counted as `errors`, not scored as decisions; after the first one the rest of the run is skipped. Thresholds live in `thresholds.yaml`; `--gate` exits 1 when any is missed. Each scorecard prints a 95% Wilson interval next to decision accuracy, because live samples are small.

## MLflow

`--mlflow` logs each model target as a run in the `fraud-alert-evals` experiment (server from `observability.tracking_uri`, or `MLFLOW_TRACKING_URI`): params, every numeric scorecard field and per-scenario accuracy as metrics, `gate` / `gate_failures` tags, and `scorecard.json`, `thresholds.json` and a per-trial `results.json` table. Add `FRAUD_TRACING=1` and every alert's trace is filed under that run.
