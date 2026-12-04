from pathlib import Path

import pytest
import yaml

from atg.plan import plan
from atg.report import build_report, render_markdown
from atg.repository import SqliteRepository
from atg.results import TestRun
from atg.sync import sync

CRM = Path(__file__).parent / "fixtures" / "crm-oas3.yaml"
# CRM plan: POST /invoices 4 scenarios (billing); POST /customers 2 and GET /customers/{} 3 (customers).


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(CRM, repository)
    plan(repository)
    yield repository
    repository.close()


def scenario(repo, endpoint_key, type_):
    return next(s.id for s in repo.scenarios(endpoint_key) if s.type == type_)


def implement(repo, endpoint_key, *types):
    for type_ in types:
        repo.mark_scenario_implemented(scenario(repo, endpoint_key, type_), "SomeTest#method")
    repo.mark_generated(endpoint_key)


def record_run(repo, outcomes, diagnoses):
    run_id = repo.start_run("D:/project", "abc123")
    repo.add_results(run_id, 1, [TestRun("api.tests.X", f"m{i}", 0, scn, status)
                                 for i, (scn, status) in enumerate(outcomes.items())])
    for scn, (class_, reason) in diagnoses.items():
        repo.add_diagnosis(run_id, scn, class_, reason)
    return run_id


def test_coverage_per_tag_counts_automated_endpoints_and_implemented_scenarios(repo):
    implement(repo, "POST /customers", "happy")
    implement(repo, "GET /customers/{}", "happy")

    report = build_report(repo)

    assert [(c.tag, c.endpoints, c.automated, c.scenarios, c.implemented) for c in report.coverage] == [
        ("billing", 1, 0, 4, 0),
        ("customers", 2, 2, 5, 2),
    ]
    total = report.total
    assert (total.endpoints, total.automated, total.scenarios, total.implemented) == (3, 2, 9, 2)
    assert report.by_type["happy"] == (2, 3)
    assert report.by_type["required-field"] == (0, 2)


def test_removed_endpoints_and_retired_scenarios_leave_the_totals_and_show_as_drift(repo, tmp_path):
    implement(repo, "GET /customers/{}", "happy")
    spec = yaml.safe_load(CRM.read_text(encoding="utf-8"))
    del spec["paths"]["/invoices"]
    del spec["paths"]["/customers/{customerId}"]["get"]["responses"]["404"]  # retires the 404 scenario
    changed = tmp_path / "crm-changed.yaml"
    changed.write_text(yaml.safe_dump(spec), encoding="utf-8")
    sync(changed, repo)
    plan(repo)

    report = build_report(repo)

    assert (report.total.endpoints, report.total.scenarios) == (2, 4)
    assert report.drift == {"new": ["POST /customers"], "stale": ["GET /customers/{}"],
                            "removed": ["POST /invoices"]}


def test_last_run_shows_failures_by_class_and_changes_since_the_previous_run(repo):
    a = scenario(repo, "POST /invoices", "happy")
    b = scenario(repo, "POST /invoices", "constraint")
    first = record_run(repo, {a: "FAIL", b: "PASS"}, {a: ("api-bug", "500 for a valid invoice")})
    second = record_run(repo, {a: "PASS", b: "FAIL"}, {b: ("test-bug", "sends amount as a string")})

    report = build_report(repo)

    run = report.run
    assert (run.id, run.previous_id, run.total, run.passed) == (second, first, 2, 1)
    assert run.failures == {"test-bug": [(b, "sends amount as a string")]}
    assert (run.newly_failing, run.newly_passing) == ([b], [a])
    assert build_report(repo, run_id=first).run.previous_id is None


def test_open_agent_notes_are_listed(repo):
    repo.replace_notes("billing", ["RestUtils cannot send custom headers"], ["POST /invoices documents no 409"])

    report = build_report(repo)

    assert [(n.tag, n.kind, n.text) for n in report.notes] == [
        ("billing", "core-request", "RestUtils cannot send custom headers"),
        ("billing", "spec-doubt", "POST /invoices documents no 409"),
    ]


def test_markdown_shows_each_section_with_content_and_omits_empty_ones(repo):
    implement(repo, "POST /customers", "happy")
    a = scenario(repo, "POST /invoices", "happy")
    record_run(repo, {a: "FAIL"}, {a: ("api-bug", "500 for a valid invoice")})

    markdown = render_markdown(build_report(repo))

    assert "## Coverage" in markdown
    assert "| customers | 1/2 (50%) | 1/5 (20%) |" in markdown
    assert "| **Total** | 1/3 (33%) | 1/9 (11%) |" in markdown
    assert "## Last run" in markdown and "0/1 test runs passed" in markdown
    assert f"- {a}: 500 for a valid invoice" in markdown
    assert "## Spec drift" in markdown and "POST /invoices" in markdown
    assert "## Open agent notes" not in markdown
