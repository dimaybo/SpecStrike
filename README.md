# SpecStrike

Point SpecStrike at an OpenAPI spec and it builds an API test suite for you: it plans the test scenarios,
writes them as a Java project (TestNG + RestAssured) with AI, runs them against your test environment, and tells
you which failures are bugs in the API and which are problems in the tests.

> **Alpha.** Windows only for now, and the installer is not code-signed yet, so Windows SmartScreen will warn
> about an unknown publisher ("More info" → "Run anyway"). Expect rough edges, and please
> [open an issue](https://github.com/dimaybo/SpecStrike/issues) when you hit one.

## What you get

- **A real Java project** in a Git repository that you own and can keep using without SpecStrike: one test class
  per endpoint, shared request builders, configuration per environment, and accounts per role.
- **Coverage you can see**: every endpoint's scenarios (happy path, validation, auth, permissions per role), what is
  implemented, and what changed in the spec since the last run.
- **Diagnosed failures**: a failing test is rerun, then classified (API bug, test bug, environment, flaky) with the reason.
- **A test browser**: each test's actual requests and responses, with *Copy cURL* and *Copy as bug report*.
  Secrets are masked unless you choose to show them.
- **CI files** for GitHub Actions, GitLab, Jenkins and Docker, with one CI secret per credential.

## Install

1. Download `SpecStrike-<version>-setup.exe` from [Releases](https://github.com/dimaybo/SpecStrike/releases) and run it.
   It installs for your user only; no administrator rights are needed.
2. The generated tests need Java 17+, Maven and Git. If they aren't on your computer, SpecStrike offers to download
   them (Eclipse Temurin, Apache Maven, MinGit) into your user folder, each checked against its publisher's checksum.
3. You need an [Anthropic API key](https://console.anthropic.com/). It is stored in Windows Credential Manager,
   never in a file.

Requirements: Windows 10 or 11 (x64) with the Microsoft Edge WebView2 runtime, which Windows 11 includes.

## How it works

The app walks you through: **Spec → Project → Environment → Auth & roles → AI → Plan → Generate → Accept → Run → CI → Dashboard.**

The AI writes code on a separate branch (`gen/...`, `fix/...`, `ci/...`). Nothing lands on your branch until you
review it and press *Accept*.

## Privacy

- SpecStrike runs on your computer. Its window talks to a local server bound to `127.0.0.1`, protected by a
  per-session token.
- Your spec, the project's files and test output are sent to the AI provider you choose (Anthropic) to plan, write
  and diagnose tests. That includes test-account credentials saved in the project
  (`credentials-<env>.properties`). To keep a secret out, enter it as a `${NAME}` placeholder and set the
  environment variable `NAME` where the tests run; the tests read it at run time.
- Tests send real requests to the environment you configure. Point it at a test environment, not production;
  the app warns when a URL looks like production.
- The only other network calls are the optional tool downloads and a check of this repository's Releases for a
  newer version.

## Command line

The engine is also a CLI, `atg` (Python 3.11+):

```
cd orchestrator
pip install -e .[app]
atg init --spec openapi.json     # set up a project: spec, environment, auth
atg plan                         # derive test scenarios
atg generate                     # write the tests
atg run                          # run, rerun failures, diagnose
atg report                       # coverage, last run, spec drift as Markdown
atg ci                           # CI files on a ci/... branch
atg app                          # the desktop app
```

`atg <command> --help` lists every option.

## Building from source

- `orchestrator/`: the Python engine, local server and CLI (`pytest` runs the tests).
- `app/`: the React UI (Vite).
- `template/`: the Java project skeleton that generated tests build on.
- `agent/`: the instructions the AI agents follow.

To build the installer, run `powershell -ExecutionPolicy Bypass -File packaging\build.ps1`. It needs Node.js,
the `orchestrator` virtual environment with PyInstaller, and [Inno Setup](https://jrsoftware.org/isinfo.php).

## License

[Apache License 2.0](LICENSE)
