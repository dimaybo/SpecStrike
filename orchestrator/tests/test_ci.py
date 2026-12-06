import subprocess

import pytest
import yaml

from atg.ci import CiError, ci, environments, secrets
from test_init import git_identity  # noqa: F401

RESOURCES = "src/test/resources"


def git(project, *args):
    return subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "tests"
    (root / RESOURCES).mkdir(parents=True)
    (root / "pom.xml").write_text("<project/>", encoding="utf-8")
    (root / RESOURCES / "qa.properties").write_text("base.url=https://qa.example\n", encoding="utf-8")
    (root / RESOURCES / "staging.properties").write_text("base.url=https://staging.example\n", encoding="utf-8")
    (root / RESOURCES / "credentials-qa.properties").write_text(
        "role.admin.password=${QA_ADMIN_PASSWORD}\nrole.viewer.password=plain\n", encoding="utf-8")
    (root / RESOURCES / "credentials-staging.properties").write_text(
        "role.admin.password=${STAGING_ADMIN_PASSWORD}\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def read(project, name):
    return (project / name).read_text(encoding="utf-8")


def test_environments_and_secrets_come_from_the_resources(project):
    assert environments(project) == ["qa", "staging"]
    assert secrets(project) == ["QA_ADMIN_PASSWORD", "STAGING_ADMIN_PASSWORD"]


def test_default_targets_are_written_and_committed_on_a_ci_branch(project):
    report = ci(project)

    assert report.branch.startswith("ci/") and git(project, "branch", "--show-current").strip() == report.branch
    assert sorted(report.written) == [".dockerignore", ".github/workflows/api-tests.yml", "CI.md", "Dockerfile",
                                      "Jenkinsfile"]
    assert git(project, "status", "--porcelain") == ""
    assert 'CMD ["-Denv=qa"]' in read(project, "Dockerfile")
    jenkins = read(project, "Jenkinsfile")
    assert "QA_ADMIN_PASSWORD = credentials('QA_ADMIN_PASSWORD')" in jenkins
    assert 'sh "mvn -B test -Denv=${params.ENV}"' in jenkins and "choices: ['qa', 'staging']" in jenkins
    assert "`STAGING_ADMIN_PASSWORD`" in read(project, "CI.md")


def test_github_and_gitlab_files_are_valid_yaml_that_pass_the_secrets(project):
    ci(project, ("github", "gitlab"), default_env="staging")

    workflow = yaml.safe_load(read(project, ".github/workflows/api-tests.yml"))
    step = next(s for s in workflow["jobs"]["test"]["steps"] if s.get("name") == "API tests")
    assert step["env"] == {"QA_ADMIN_PASSWORD": "${{ secrets.QA_ADMIN_PASSWORD }}",
                           "STAGING_ADMIN_PASSWORD": "${{ secrets.STAGING_ADMIN_PASSWORD }}"}
    assert workflow[True]["workflow_dispatch"]["inputs"]["env"]["options"] == ["staging", "qa"]  # `on` parses as True
    assert "staging" in step["run"]
    gitlab = yaml.safe_load(read(project, ".gitlab-ci.yml"))
    assert gitlab["variables"]["TEST_ENV"] == "staging"
    assert gitlab["api-tests"]["artifacts"]["reports"]["junit"] == "target/surefire-reports/TEST-*.xml"


def test_existing_files_are_kept_unless_forced(project):
    (project / "Jenkinsfile").write_text("// mine\n", encoding="utf-8")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "own Jenkinsfile")

    kept = ci(project, ("jenkins",))
    forced = ci(project, ("jenkins",), force=True)

    assert kept.kept == ["Jenkinsfile"] and kept.written == ["CI.md"]
    assert forced.written == ["Jenkinsfile", "CI.md"] and forced.branch != kept.branch
    assert "pipeline {" in read(project, "Jenkinsfile")


def test_nothing_to_write_leaves_no_branch(project):
    first = ci(project, ("docker",))
    git(project, "checkout", "-q", first.branch)

    again = ci(project, ("docker",))

    assert again.branch is None and sorted(again.kept) == [".dockerignore", "CI.md", "Dockerfile"]
    assert git(project, "branch", "--show-current").strip() == first.branch
    assert "ci/" not in git(project, "branch", "--list", "ci/*").replace(first.branch, "")


@pytest.mark.parametrize("change, kwargs, message", [
    (lambda p: (p / "pom.xml").write_text("<changed/>", encoding="utf-8"), {}, "uncommitted changes"),
    (None, {"default_env": "prod"}, "no environment prod"),
    (None, {"targets": ("travis",)}, "unknown targets travis"),
])
def test_refusals_change_nothing(project, change, kwargs, message):
    if change:
        change(project)

    with pytest.raises(CiError, match=message):
        ci(project, **kwargs)

    assert not (project / "Jenkinsfile").exists()
