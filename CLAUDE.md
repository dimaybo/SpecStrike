# API test generator

A Python CLI that turns a Swagger/OpenAPI spec into a Java/TestNG/RestAssured test suite, written by a Claude agent and tracked in SQLite. The full design, including every decision and its reason, is in the design doc: https://claude.ai/artifact/8ieEHFb7EVnn8DXPTbNHyd. Read it before changing behaviour; when code and doc disagree, ask which one is right.

## Layout

| Path | What |
| --- | --- |
| `template/` | Maven project copied into every generated suite. Its core files are read-only for the agent; changes here change every future suite |
| `agent/test-writer.md` | System prompt for the per-tag code-writing sessions |
| `orchestrator/` | Python CLI (`init`, `sync`, `plan`, `generate`, `run`, `report`, `all`) — not started |

`template/` was extracted from the reference framework `D:\pet-store\pet-store-api`, which stays the style example and is never modified.

## Principles

- Deterministic code does every step it can (parsing, diffing, hashing, conformance checks, environment-error detection, reports); the agent only writes and fixes test code and diagnoses failures.
- The orchestrator talks to the database only through the repository layer, so SQLite can be swapped for Postgres.
- Agent prompts are documents for agents: edit them with the `writing-for-agents` skill.

## Build order

1. Template + test-writer instructions — done
2. Spike: generate Petstore's `pet` tag by hand with `agent/test-writer.md`, judge the output, tune the instructions — done (`spikes/`, gitignored; run 2 = 0 test bugs, all failures are Petstore diverging from its spec)
3. `sync` → 4. `plan` → 5. `generate` → 6. `run` → 7. `report`, then `init` with auth detection
