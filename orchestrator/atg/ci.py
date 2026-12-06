"""`atg ci`: CI files for the generated project, on a `ci/...` branch for a person to merge.

The files run `mvn test -Denv=<env>` and hand every `${NAME}` the credentials files use to the build as
a secret of the same name, so the committed credentials hold placeholders and the CI system the values.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from atg.generate import git, tracked_changes, uncommitted_message

TARGETS = ("docker", "jenkins", "github", "gitlab")
DEFAULT_TARGETS = ("docker", "jenkins", "github")
RESOURCES = Path("src/test/resources")
MAVEN_IMAGE = "maven:3.9-eclipse-temurin-17"
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class CiError(RuntimeError):
    """The project cannot get CI files, e.g. it has uncommitted changes."""


@dataclass
class CiReport:
    branch: str | None = None
    written: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    """Files that already existed and were left alone (use --force to replace them)."""
    environments: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)


def environments(project: Path) -> list[str]:
    """Environments with a config file: `qa` for `qa.properties`."""
    folder = Path(project) / RESOURCES
    return sorted(p.stem for p in folder.glob("*.properties") if not p.stem.startswith("credentials-"))


def secrets(project: Path) -> list[str]:
    """Every `${NAME}` in the credentials files."""
    names: set[str] = set()
    for path in (Path(project) / RESOURCES).glob("credentials-*.properties"):
        names.update(_PLACEHOLDER.findall(path.read_text(encoding="utf-8")))
    return sorted(names)


def ci(project: Path, targets: tuple[str, ...] = DEFAULT_TARGETS, default_env: str | None = None,
       force: bool = False) -> CiReport:
    project = Path(project)
    unknown = set(targets) - set(TARGETS)
    if unknown:
        raise CiError(f"unknown targets {', '.join(sorted(unknown))}; choose from {', '.join(TARGETS)}")
    envs = environments(project)
    if not envs:
        raise CiError(f"{project} has no environment config in {RESOURCES.as_posix()}; run atg init first")
    changes = tracked_changes(project)
    if changes:
        raise CiError(uncommitted_message(changes, "commit or stash them, then run again"))
    env = default_env or ("qa" if "qa" in envs else envs[0])
    if env not in envs:
        raise CiError(f"no environment {env}; the project has {', '.join(envs)}")

    report = CiReport(environments=envs, secrets=secrets(project))
    files = {}
    for target in targets:
        files.update(_FILES[target](envs, env, report.secrets))
    files["CI.md"] = _guide(targets, envs, env, report.secrets)

    report.branch = _free_branch(project, f"ci/{datetime.now():%Y%m%d-%H%M%S}")
    git(project, "checkout", "-b", report.branch)
    for name, content in files.items():
        path = project / name
        if path.exists() and not force:
            report.kept.append(name)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        report.written.append(name)
    if report.written:
        git(project, "add", "--", *report.written)
        git(project, "commit", "-q", "-m", "Add CI files\n\n" + "\n".join(report.written))
    else:
        git(project, "checkout", "-q", "-")
        git(project, "branch", "-D", report.branch)
        report.branch = None
    return report


def _free_branch(project: Path, name: str) -> str:
    taken = set(git(project, "branch", "--list", name + "*", "--format=%(refname:short)").split())
    candidate, number = name, 2
    while candidate in taken:
        candidate, number = f"{name}-{number}", number + 1
    return candidate


# --- the files -------------------------------------------------------------------------------

def _docker(envs, env, names) -> dict[str, str]:
    dockerfile = f"""\
# API tests in a container: docker build -t api-tests . && docker run --rm {_docker_env(names)}api-tests
# Pick another environment with: docker run --rm api-tests -Denv=<{'|'.join(envs)}>
FROM {MAVEN_IMAGE}
WORKDIR /tests
COPY pom.xml .
RUN mvn -B -q dependency:go-offline
COPY src ./src
ENTRYPOINT ["mvn", "-B", "test"]
CMD ["-Denv={env}"]
"""
    return {"Dockerfile": dockerfile, ".dockerignore": "target/\n.git/\n.idea/\n"}


def _docker_env(names) -> str:
    return "".join(f"-e {name} " for name in names)


def _jenkins(envs, env, names) -> dict[str, str]:
    credentials = "".join(f"        {name} = credentials('{name}')\n" for name in names)
    environment = f"    environment {{\n{credentials}    }}\n" if names else ""
    choices = ", ".join(f"'{e}'" for e in [env] + [e for e in envs if e != env])
    return {"Jenkinsfile": f"""\
// API tests. Each secret below is a Jenkins "Secret text" credential with the same ID.
pipeline {{
    agent {{
        docker {{ image '{MAVEN_IMAGE}' }}
    }}
    parameters {{
        choice(name: 'ENV', choices: [{choices}], description: 'Environment to test')
    }}
{environment}    options {{
        timeout(time: 60, unit: 'MINUTES')
    }}
    stages {{
        stage('API tests') {{
            steps {{
                sh "mvn -B test -Denv=${{params.ENV}}"
            }}
        }}
    }}
    post {{
        always {{
            junit allowEmptyResults: true, testResults: 'target/surefire-reports/*.xml'
            archiveArtifacts allowEmptyArchive: true, artifacts: 'target/surefire-reports/**'
        }}
    }}
}}
"""}


def _github(envs, env, names) -> dict[str, str]:
    options = "".join(f"          - {e}\n" for e in [env] + [e for e in envs if e != env])
    secret_env = "".join(f"          {name}: ${{{{ secrets.{name} }}}}\n" for name in names)
    secret_block = f"        env:\n{secret_env}" if names else ""
    return {".github/workflows/api-tests.yml": f"""\
# API tests. Each secret below is a repository secret with the same name (Settings > Secrets and variables).
name: API tests

on:
  workflow_dispatch:
    inputs:
      env:
        description: Environment to test
        type: choice
        options:
{options}  push:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: '17'
          cache: maven
      - name: API tests
        run: mvn -B test -Denv=${{{{ inputs.env || '{env}' }}}}
{secret_block}      - name: Test reports
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: surefire-reports
          path: target/surefire-reports/
"""}


def _gitlab(envs, env, names) -> dict[str, str]:
    return {".gitlab-ci.yml": f"""\
# API tests. Each secret ({', '.join(names) or 'none'}) is a masked CI/CD variable with the same name.
# Run another environment from Build > Pipelines > Run pipeline with TEST_ENV={'|'.join(envs)}.
variables:
  TEST_ENV: "{env}"

api-tests:
  image: {MAVEN_IMAGE}
  script:
    - mvn -B test -Denv=$TEST_ENV
  artifacts:
    when: always
    reports:
      junit: target/surefire-reports/TEST-*.xml
    paths:
      - target/surefire-reports/
"""}


_FILES = {"docker": _docker, "jenkins": _jenkins, "github": _github, "gitlab": _gitlab}


def _guide(targets, envs, env, names) -> str:
    lines = ["# Running the API tests in CI", "",
             f"Every job runs `mvn test -Denv=<env>`; environments: {', '.join(envs)} (default {env}).", ""]
    if names:
        lines += ["## Secrets", "",
                  "The credentials files hold placeholders; the tests read these environment variables when they "
                  "run. Create each one in your CI system with the same name:", ""]
        lines += [f"- `{name}`" for name in names]
        lines += ["", "To run locally, set them in your shell first, e.g. `set NAME=value` (Windows) or "
                      "`export NAME=value`.", ""]
    where = {"docker": "`Dockerfile`: `docker build -t api-tests .` then `docker run --rm "
                       + "".join(f"-e {n} " for n in names) + "api-tests`",
             "jenkins": "`Jenkinsfile`: a pipeline job from this repository; secrets are Secret text credentials",
             "github": "`.github/workflows/api-tests.yml`: runs on pushes to main and from the Actions tab; "
                       "secrets are repository secrets",
             "gitlab": "`.gitlab-ci.yml`: secrets are masked CI/CD variables"}
    lines += ["## Files", ""] + [f"- {where[t]}" for t in targets]
    return "\n".join(lines) + "\n"
