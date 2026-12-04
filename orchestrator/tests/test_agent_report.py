import pytest

from atg.agent_report import ReportError, parse_report

SPIKE_REPORT = """\
All scenarios are implemented and the project compiles.

FILES:
D:\\x\\src\\main\\java\\api\\endpoint\\Endpoint.java
D:\\x\\src\\test\\java\\api\\tests\\pet\\PostPetTest.java

SCENARIOS:
SCN-1 -> PostPetTest#postPetHappyTest
SCN-2 -> PostPetTest#postPetRequiredFieldTest

SKIPPED:
SCN-21: core (multipart bodies are not supported)

CORE REQUESTS:
- SCN-21: ApiClient needs multipart/form-data support

SPEC DOUBTS:
- POST /pet documents no success response; assumed 200.
- SCN-15 expects 401 but auth.type is none.
"""


def test_parses_every_section_of_a_report():
    report = parse_report(SPIKE_REPORT)

    assert report.files == [
        "D:\\x\\src\\main\\java\\api\\endpoint\\Endpoint.java",
        "D:\\x\\src\\test\\java\\api\\tests\\pet\\PostPetTest.java",
    ]
    assert report.scenarios == {
        "SCN-1": "PostPetTest#postPetHappyTest",
        "SCN-2": "PostPetTest#postPetRequiredFieldTest",
    }
    assert report.skipped == {"SCN-21": "core (multipart bodies are not supported)"}
    assert report.core_requests == ["SCN-21: ApiClient needs multipart/form-data support"]
    assert report.spec_doubts == [
        "POST /pet documents no success response; assumed 200.",
        "SCN-15 expects 401 but auth.type is none.",
    ]


def test_none_and_inline_values_mean_empty_sections():
    report = parse_report("FILES: none\nSCENARIOS: SCN-3 -> GetPetTest#getPetHappyTest\n"
                          "SKIPPED: none\nCORE REQUESTS: none\nSPEC DOUBTS: none\n")

    assert report.files == []
    assert report.scenarios == {"SCN-3": "GetPetTest#getPetHappyTest"}
    assert report.skipped == {} and report.core_requests == [] and report.spec_doubts == []


def test_markdown_code_fence_around_the_report_is_ignored():
    report = parse_report("```\nFILES:\na.java\nSCENARIOS:\nSCN-1 -> A#b\nSKIPPED: none\n"
                          "CORE REQUESTS: none\nSPEC DOUBTS: none\n```")

    assert report.scenarios == {"SCN-1": "A#b"}


def test_report_without_scenarios_section_is_an_error():
    with pytest.raises(ReportError, match="SCENARIOS"):
        parse_report("I wrote some tests, see the files.")
