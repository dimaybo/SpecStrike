from pathlib import Path

import pytest

from atg.results import DiagnosisError, parse_diagnosis, parse_results

FIXTURE = Path(__file__).parent / "fixtures" / "testng-results.xml"


def test_each_test_run_is_identified_by_class_method_and_position():
    results = parse_results(FIXTURE.read_text(encoding="utf-8"))

    assert [(t.test_class, t.method, t.invocation, t.scenario_id, t.status) for t in results.tests] == [
        ("api.tests.pet.DeletePetTest", "deletePetHappyTest", 0, "SCN-1", "PASS"),
        ("api.tests.pet.DeletePetTest", "deletePetWrongIdTypeTest", 0, "SCN-2", "FAIL"),
        ("api.tests.pet.DeletePetTest", "deletePetWrongIdTypeTest", 1, "SCN-2", "FAIL"),
        ("api.tests.pet.GetPetTest", "getPetHappyTest", 0, "SCN-13", "SKIP"),
        ("api.tests.pet.GetPetTest", "getPetNonExistingIdTest", 0, "SCN-15", "SKIP"),
    ]


def test_failures_carry_params_exception_and_message():
    wrong_id = parse_results(FIXTURE.read_text(encoding="utf-8")).tests[1]

    assert wrong_id.params == ["abc"]
    assert wrong_id.exception == "java.lang.AssertionError"
    assert wrong_id.message.startswith("Unexpected response status code. Expected: 400, actual: 404")


def test_failed_setup_methods_are_reported_per_class():
    results = parse_results(FIXTURE.read_text(encoding="utf-8"))

    assert [(c.test_class, c.method, c.message) for c in results.config_failures] == [
        ("api.tests.pet.GetPetTest", "createSharedPet",
         "Unexpected response status code. Expected: 200, actual: 500"),
    ]


def test_parses_one_line_per_scenario_diagnosis():
    text = """Looked at both tests.

SCN-2: api-bug - the API answers 404 for a malformed id instead of the documented 400
SCN-30: test-bug - the decimal id is built from a random value, so cleanup misses it
SCN-16: spec-mismatch - api_key is declared but the API does not enforce it
"""
    assert parse_diagnosis(text) == {
        "SCN-2": ("api-bug", "the API answers 404 for a malformed id instead of the documented 400"),
        "SCN-30": ("test-bug", "the decimal id is built from a random value, so cleanup misses it"),
        "SCN-16": ("spec-mismatch", "api_key is declared but the API does not enforce it"),
    }


def test_diagnosis_with_unknown_class_is_an_error():
    with pytest.raises(DiagnosisError, match="SCN-2"):
        parse_diagnosis("SCN-2: probably-fine - looks ok")
