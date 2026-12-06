# API test generator

A Python CLI that turns a Swagger/OpenAPI spec into a Java/TestNG/RestAssured test suite, written by a Claude agent and tracked in SQLite. The full design, including every decision and its reason, is in the design doc: https://claude.ai/artifact/8ieEHFb7EVnn8DXPTbNHyd. Read it before changing behaviour; when code and doc disagree, ask which one is right.

## Layout

| Path | What |
| --- | --- |
| `template/` | Maven project copied into every generated suite. Its core files are read-only for the agent; changes here change every future suite. Its own core tests (`src/test/java/api/core`, `core-suite.xml`) stay out of copies; run them from `template/` with `mvn test -Dsuite=src/test/resources/testng/core-suite.xml` |
| `agent/plan-writer.md` | System prompt for the per-tag planning sessions (no tools; extra scenarios, dependencies, role permissions) |
| `agent/test-writer.md` | System prompt for the per-tag code-writing sessions |
| `agent/test-fixer.md` | System prompt for the per-tag fix sessions; `atg/fix.py:fixer_prompt` appends `test-writer.md`'s Reference section |
| `agent/failure-diagnoser.md` | System prompt for the read-only per-tag failure diagnosis sessions |
| `benchmark/` | `cases/*.yaml`: APIs + init answers + answer keys; `results/`: committed scorecards; `runs/`: gitignored working folders |
| `app/` | The SpecStrike desktop UI: React + TypeScript (Vite), builds into `orchestrator/atg/web/` (gitignored). Node is portable at `%LOCALAPPDATA%\Programs
ode-22` (not on PATH; in PowerShell prepend it to `$env:Path`). `npm run build` type-checks and builds; `npm run dev` proxies `/api` to `atg serve` on 8765. The screen lives in the URL fragment (`#/project/<id>/<step>`), the token arrives as `#token=...&route=...` |
| `orchestrator/` | Python CLI `atg` (`init`, `sync`, `plan`, `generate`, `run`, `report`, `all`); `atg/spec.py` parser, `atg/repository.py` SQLite, one module per command. Setup: `python -m venv .venv` then `.venv/Scripts/python -m pip install -e ".[dev]"`; tests: `.venv/Scripts/python -m pytest` |

`template/` was extracted from the reference framework `D:\pet-store\pet-store-api`, which stays the style example and is never modified.

## Principles

- Deterministic code does every step it can (parsing, diffing, hashing, conformance checks, environment-error detection, reports); the agent only writes and fixes test code and diagnoses failures.
- The orchestrator talks to the database only through the repository layer, so SQLite can be swapped for Postgres.
- Agent prompts are documents for agents: edit them with the `writing-for-agents` skill.

## Build order

1. Template + test-writer instructions — done
2. Spike: generate Petstore's `pet` tag by hand with `agent/test-writer.md`, judge the output, tune the instructions — done (`spikes/`, gitignored; run 2 = 0 test bugs, all failures are Petstore diverging from its spec)
3. `sync` — done (tests at two seams: `load_spec` and `sync(source, repo)`)
4. `plan` — done: spec-derived scenarios, agent additions, dependency map, role matrix (`atg/plan_agent.py`; the agent only sees endpoints whose hash it hasn't planned); `--review` (`atg/review.py`): a YAML file to exclude or correct scenarios, change dependencies and confirm permissions; review decisions outlast re-plans. Review covers only new and stale endpoints, so role scenarios for already generated endpoints wait until they are planned again
5. `generate` — done (fake agent/build tests; real adapters: `atg/agent.py`, `atg/build.py`)
6. `run` — done: diagnosis (`agent/failure-diagnoser.md`), then fixing of test bugs and flaky tests (`atg/fix.py`, `agent/test-fixer.md` + the Reference section of `test-writer.md`) on a `fix/...` branch; a fix counts only when the affected classes pass 3 verification reruns with no regressions; `--no-fix` to diagnose only
7. `report` — done (Markdown; `build_report` + `render_markdown`)
8. `init` — done (`atg/init.py`, `atg/login.py`): API key, Basic and bearer (login endpoint with reusable or per-call tokens, or fixed tokens); OAuth2 not supported

## Next: SpecStrike

The tool becomes **SpecStrike**, a public desktop app (wizard + dashboard) beside the CLI, on one core. Every decision (licence, providers, keys, wizard steps, stack, installer) is in the design doc's sections "SpecStrike: desktop app and public release" through "SpecStrike build order"; read them before working on any step below.

1. Benchmark command — done: `atg benchmark` (`atg/benchmark.py`) runs init → plan → generate → run per case in `benchmark/cases/*.yaml` and scores it; the answer keys are rules checked by hand against `agent/failure-diagnoser.md`'s class definitions, so a diagnosis that disagrees is either wrong or shows a rule to correct; `--rescore` applies a changed key to an old run for free. Baseline to beat: `benchmark/results/20261206-1022-sdk-baseline.json` (Claude Agent SDK, Sonnet: 100% compiled and covered, 52/52 diagnoses agree, $3.14, 22 min)
2. Own agent loop with an Anthropic adapter, replacing the Claude Agent SDK only at benchmark parity — built, not yet benchmarked (needs `ANTHROPIC_API_KEY`): `atg/tools.py` (the six tools + schema check + `check_tool_use`), `atg/loop.py` (provider-neutral loop: turn and budget caps, `LoopAgent`/`LoopDiagnoser`/`LoopPlanner`), `atg/anthropic_provider.py` (Messages API, adaptive thinking, effort, automatic prompt caching, refusal fallbacks, pricing). Run with `atg benchmark --provider anthropic --baseline <sdk-baseline.json>`; the other commands still use the SDK
3. OpenAI adapter, passing the benchmark on at least one preset
4. Roles file and `ci` command — done: `atg init --roles roles.json` (`atg/roles.py`: accounts per role, `${NAME}` placeholders kept in the credentials file and read by `Config.getCredential` at test time, `allow`/`forbid` permission rules re-applied on every `plan` but never over a cell a person confirmed); `atg ci` (`atg/ci.py`: Dockerfile, Jenkinsfile, GitHub Actions, GitLab on a `ci/...` branch, one CI secret per placeholder; the Dockerfile was run for real against FakeRESTApi)
5. Backend server — done: `atg serve` (`atg/server.py`, FastAPI on 127.0.0.1, token in `X-ATG-Token` or `?token=`, Host must be local). Projects list and settings in `~/.specstrike`; `POST /api/projects` is the init wizard in one call (answers by question key, via `ScriptedPrompter`); operations (sync/plan/generate/run/ci) run in threads, one per project, with events over SSE and cancel. `atg/progress.py`: `plan`/`generate`/`run`/`fix` emit events and stop between tags (our own loop also between turns; SDK sessions only after they end); a cancelled tag is reset, finished tags stay. Agent factory moved to `atg/adapters.py`. Install with `pip install -e .[app]`
6. Wizard — done: `atg app` opens it in a pywebview window (server on a free port; native file pickers via `WindowApi`). Home, then 11 steps: Spec, Project, Environment (production-URL warning), Auth & roles (accounts and rules become a `roles.json` for init), AI (provider, key in Windows Credential Manager via `keyring`, privacy notice) create the project; Plan (AI planning, exclude scenarios, permission matrix), Generate, Accept (merge the tool's `gen/`/`fix/`/`ci/` branches into the project's own branch), Run, CI, Dashboard. Not yet: model presets and cost limits (the server has no per-step limit setting yet). Checked by driving headless Edge over DevTools (new project, CI, Accept)
7. Dashboard and test browser: done. The template records every HTTP exchange (`api/utils/ExchangeRecorder.java` RestAssured filter + `api/base/ExchangeListener.java` on `BaseApiTest`) to `target/atg-exchanges.jsonl`, tagged `Class#method` + invocation (or `setup` for config methods); `MavenRunner` reads it and `run` stores the first full run's exchanges (table `exchanges`). `atg/browser.py`: test list and detail, secrets masked unless revealed (credential values with `${NAME}` expanded, plus secret-looking header/param/JSON names), bash cURL (bodies kept byte-exact), Markdown bug report. `BasicAuthProvider` now sets the Authorization header itself so filters see it. Projects generated before this have no recorder until their core files are refreshed
8. Installer (PyInstaller + Inno Setup) and first public alpha — installer built and tested locally, not yet published: `packaging/build.ps1` builds the UI, stages the template, runs `packaging/specstrike.spec` (windowed, no bundled Claude Code CLI) and `packaging/specstrike.iss` (per-user, no admin) into `packaging/dist/SpecStrike-<version>-setup.exe`. `atg/paths.py`: bundled resources and app folders (`SPECSTRIKE_HOME`, `SPECSTRIKE_TOOLS`). `atg/toolchain.py`: every Maven/git call goes through `toolchain.command()`/`environment()`; missing Java 17/Maven/Git are downloaded (Temurin, Maven Central, MinGit) into `%LOCALAPPDATA%\SpecStrike\tools` with checksum checks, from the Home setup card. `atg/updates.py`: update notice from GitHub Releases, repo `dimaybo/SpecStrike` (`RELEASES_REPO`). The packaged app logs to `~/.specstrike/logs/app.log` and defaults to the `anthropic` provider. Public repo: https://github.com/dimaybo/SpecStrike
