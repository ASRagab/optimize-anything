# Changelog

## v0.9.0 - 2026-12-10

### Runtime and subscription backends
- Simplified the optimization runtime and refreshed the user, agent, and evaluator protocol guides
- Select the authenticated Codex account's catalog default when no model is specified, and report unavailable models without exposing provider error text
- Confirm that the Claude process group has disappeared after an `EPERM` cleanup error without repeating a destructive group signal

### Verification limits
- Live provider, paid fallback, and subscription checks cover the tested paths. They do not establish complete semantic equivalence for the runtime rewrite
- The first observed Claude seedless failure did not retain its error output. A later cleanup failure was reproduced and fixed, but the original cause remains unverified

## v0.8.0 - 2026-11-11

### Fixes
- `optimize` now exits 1 with `Error: all N proposer call(s) failed` when every proposer call fails, for example from a bad key, a misrouted `--api-base`, or an unreachable endpoint. Before, GEPA swallowed the errors and the run exited 0 with the unchanged seed, which looked the same as "no improvement found". The summary, run dir, and `-o` output are still written. Partial proposer failures still exit 0
- `validate` now counts a provider whose judge call failed as failed: `score: null`, and the score is left out of `mean`/`stddev`/`min`/`max`. Before, the judge's fallback `0.0` counted as a successful score

### Documentation and verification
- Recorded a judge comparison against task-accuracy ground truth in `docs/verification/jev-judge-ab-2026-10-17.md`. In that test, rubric `levels` did not beat Jev's generic scale, and the README, `intake` command doc, and `optimization-guide` skill now say so
- Restored the full optimize flag table in `CLAUDE.md`, including the backend, `--no-parallel`, and `--proposals-per-iteration` flags, and listed `validate` among the documented CLI commands
- Added the project-local `verify-optimize-anything` skill, which drives the real CLI offline against a local OpenAI-compatible stub

## v0.7.0 - 2026-10-17

### Jev evaluator
- Added `--jev-model` to `optimize` and `score`: TypeSafe Jev as the evaluator, scoring every quality dimension and hard constraint in one request. Jev only scores, so `--model` still selects the proposer. Requires `TYPESAFE_API_KEY`
- Added `[evaluator] jev_model` as a spec-file key
- Jev calls retry on 429 and 5xx, honor `retry-after`, and return a 0.0 score with an `error` key on any failure, as the LLM judge does
- Added optional per-dimension `levels` to intake (2 to 10 rubric strings, lowest to highest). Jev uses them as that dimension's scale; dimensions without `levels` use a generic four-level scale. The LLM judge ignores `levels`

### Known limits
- Jev and the LLM judge can disagree on which candidate is best. In the recorded run, Jev ranked a hand-written domain prompt above both optimizer winners and `gpt-5.6-luna` ranked the winners above it
- Jev scores saturate near the top of a rubric. A rubric whose top level a good prompt fully meets scores it about 0.99; add a harder top level to keep headroom
- Results come from one seed, one objective, and budget 5. See `docs/verification/jev-judge-ab-2026-10-17.md`

### Documentation and verification
- Documented `--jev-model`, `TYPESAFE_API_KEY`, and `levels` in the README, command docs, `optimization-guide` skill, and protocol notes
- Corrected the README intake example, which used a dimension format the normalizer rejects
- Added drift tests that tie the docs to `--help` and the intake limits
- Added live Jev integration tests and a `jev` entry in the CI integration matrix (needs the `TYPESAFE_API_KEY` repo secret)

## v0.6.0 - 2026-09-27

### Plugin and documentation repairs
- Made shared skills use the bundled runtime in plugin installs, including the compatible Codex SDK extra
- Fixed the default installer on macOS Bash 3.2 and repaired dataset and LiteLLM evaluator examples
- Clarified subscription backend prerequisites, API fallback behavior, evaluator generation, and current smoke gates across active guides
- Aligned Python, Claude Code, and Codex plugin metadata at 0.6.0

### Subscription-backed LLM backends
- Added support for Codex and Claude as subscription-backed proposer, judge, analysis, score, and validation roles
- Integrated optional `codex` extras with secure auth isolation and no API key exposure on host
- Claude support marked experimental and local-only, with child-process isolation and all tools/MCP disabled
- Added CLI flags `--proposer-backend`, `--judge-backend`, `--analysis-backend` for per-role backend selection
- Added `--subscription-concurrency` flag for concurrent subscription requests in parallel mode
- Added `--no-api-fallback` flag to disable fallback to API-key auth, and `--openai-api-fallback-model` and `--anthropic-api-fallback-model` flags to override fallback model selection
- Added optional `[optimization.proposer_backend]`, `[optimization.judge_backend]`, and `[optimization.analysis_backend]` TOML role tables for spec defaults
- Versioned generated evaluator runtime (`evaluator_runtime` field) for backward-compatible schema changes in judge and composite evaluators
- Run-scoped coordination with same-vendor conservative fallback (Codex falls back to OpenAI, Claude to Anthropic)
- Provenance field (`llm_provenance`) in evaluation results capturing backend, auth class, and fallback decisions
- Opt-in live gates for subscription backend verification with no impact on default CI or offline workflows

## v0.5.1 - 2026-07-28

### Prompt optimization workflow
- Added the `optimize-prompt` skill for inline prompts, files, embedded prompt regions, and independent batches
- Separated fast prompt-quality scoring from rigorous task-output evaluation with deterministic hard gates and held-out acceptance
- Kept repository sources unchanged during search and limited accepted edits to the recorded prompt destination

### Plugin distribution
- Added a self-locating locked-runtime launcher used by every packaged Claude command
- Added native Codex plugin and marketplace metadata over the same canonical skill tree
- Aligned Python, Claude, and Codex release metadata at 0.5.1

### Documentation and verification
- Documented LLM provider authentication in the README
- Added offline launcher, evaluator, workflow-fixture, documentation, manifest, and release-version contracts

## v0.5.0 - 2026-07-28

### Model defaults
- Updated the default proposer model to `openai/gpt-5.6-sol`
- Updated the default evaluator model to `openai/gpt-5.6-luna`
- Centralized project-owned model defaults across the CLI, evaluator generation, judge flows, and operational scripts
- Preserved proposer precedence as explicit CLI model, then `OPTIMIZE_ANYTHING_MODEL`, then the project default

### Provider compatibility
- Let providers apply their own sampling defaults unless a judge temperature is explicitly supplied
- Removed hard-coded sampling parameters from generated judge and composite evaluators

### Documentation and verification
- Modernized runnable examples, command guidance, protocol docs, skills, and integration tooling for current model identifiers
- Added drift coverage for model defaults, CLI help and resolution, generated evaluators, and judge request payloads
- Synchronized package, plugin, and marketplace release versions

## v0.4.0 - 2026-07-27

### New features
- Added opt-in `--proposals-per-iteration N` and `[optimization].proposals_per_iteration` controls backed by GEPA's `SameParentSampling`
- Kept proposal fan-out independent from evaluator concurrency controls and preserved one proposal per iteration by default

### Dependency compatibility
- Upgraded GEPA to `0.1.4` within the compatible `0.1` release line
- Constrained LiteLLM to GEPA's supported `>=1.83.0,<1.92` range while retaining compromised-version exclusions
- Disabled unused best-validation-output retention to preserve bounded output memory

### Documentation and skills
- Documented fan-out cost, repeated-minibatch behavior, final-iteration budget overshoot, and forward-only state migration
- Aligned the packaged optimization guide and added contract coverage for the GEPA 0.1.4 guidance
- Synchronized package, plugin, and marketplace release versions

### Verification
- Full offline project gate, dependency compatibility checks, documentation contracts, and strict OpenSpec validation pass

## v0.3.5 - 2026-03-20

### Structural refactor
- Extracted `cli.py` monolith (1,639 lines) into 4 focused modules:
  - `preflight.py` — evaluator preflight validation checks
  - `persist.py` — run-directory persistence, diff output, artifact writing
  - `cli_optimize.py` — optimize subcommand implementation
  - `cli_tools.py` — score, validate, analyze, explain, budget, intake, generate-evaluator subcommands
- `cli.py` reduced to ~500 lines: argparse dispatcher + shared utilities

### New features
- Added `budget_utilization` section to optimize output contract with `requested`, `evaluator_calls`, `candidates_accepted`, and `efficiency` fields for transparent budget tracking

### Verification
- All 307 unit tests pass
- Doc contract and score check gates pass
- No circular import issues with extracted modules

## v0.3.2 - 2026-03-09

### Improvements
- Reduced CLI complexity with semantic helper extraction across core optimize/validate flows
- Eliminated remaining mypy errors across the source tree
- Improved internal typing and separation of responsibilities in `cli.py`, `spec_loader.py`, `llm_judge.py`, `result_contract.py`, `intake.py`, `evaluator_generator.py`, `evaluators.py`, and `stop.py`
- Preserved public CLI help surfaces while making internal command orchestration easier to maintain

### Verification
- `pytest` passes
- `mypy` reports no issues in 11 source files
- CLI smoke checks pass for top-level, `optimize`, and `validate` help

## v0.3.0 - 2026-03-03

### New features
- Dataset / valset workflows for multi-task optimization and generalization checks
- Parallel execution controls
- Run/result caching
- Early-stop behavior for budget efficiency
- Seedless optimization mode support
- Score-range handling improvements
- Task-model support
- `validate` command for multi-provider scoring checks
- `quick` and `compare` commands
- `evaluator-patterns` skill with ready-to-run evaluator templates

### Breaking changes
- Default generator behavior changed to judge-first flow
- Protocol v2 adds optional keys to evaluator/result payloads

### Migration notes
- Existing evaluators continue to work
- To preserve older generator-style behavior, use `--evaluator-type command`
