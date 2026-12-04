import copy
from pathlib import Path

import pytest
import yaml

from atg.repository import SqliteRepository
from atg.sync import sync

FIXTURES = Path(__file__).parent / "fixtures"
PETSTORE = FIXTURES / "petstore-v2.json"


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    yield repository
    repository.close()


def statuses(repo):
    return {e.key: e.status for e in repo.endpoints()}


def test_first_sync_marks_every_endpoint_new(repo):
    report = sync(PETSTORE, repo)

    assert len(report.new) == 20
    assert "GET /store/order/{}" in report.new
    assert report.stale == report.removed == report.unchanged == []
    assert set(statuses(repo).values()) == {"new"}


def test_identical_second_sync_changes_nothing(repo):
    sync(PETSTORE, repo)
    repo.mark_generated("POST /pet")

    report = sync(PETSTORE, repo)

    assert report.new == report.stale == report.removed == []
    assert len(report.unchanged) == 20
    assert statuses(repo)["POST /pet"] == "generated"
    assert statuses(repo)["PUT /pet"] == "new"


def petstore_variant(tmp_path, change):
    document = yaml.safe_load(PETSTORE.read_text(encoding="utf-8"))
    change(document)
    path = tmp_path / "petstore-variant.json"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def test_nested_dto_change_marks_generated_endpoints_stale(repo, tmp_path):
    sync(PETSTORE, repo)
    repo.mark_generated("POST /pet")
    repo.mark_generated("GET /pet/{}")
    repo.mark_generated("DELETE /pet/{}")

    def limit_category_name(document):
        document["definitions"]["Category"]["properties"]["name"]["maxLength"] = 50

    report = sync(petstore_variant(tmp_path, limit_category_name), repo)

    assert sorted(report.stale) == ["GET /pet/{}", "POST /pet"]
    assert sorted(report.updated) == ["GET /pet/findByStatus", "GET /pet/findByTags", "PUT /pet"]
    assert statuses(repo)["POST /pet"] == "stale"
    assert statuses(repo)["PUT /pet"] == "new"
    assert statuses(repo)["DELETE /pet/{}"] == "generated"
    assert repo.endpoint("PUT /pet").definition["request_body"]["schema"]["properties"]["category"][
        "properties"]["name"]["maxLength"] == 50


def drop_pet_delete_and_find_by_tags(document):
    del document["paths"]["/pet/{petId}"]["delete"]
    del document["paths"]["/pet/findByTags"]


def test_endpoints_missing_from_the_spec_are_marked_removed(repo, tmp_path):
    sync(PETSTORE, repo)
    repo.mark_generated("DELETE /pet/{}")

    report = sync(petstore_variant(tmp_path, drop_pet_delete_and_find_by_tags), repo)

    assert sorted(report.removed) == ["DELETE /pet/{}", "GET /pet/findByTags"]
    assert statuses(repo)["DELETE /pet/{}"] == "removed"
    assert statuses(repo)["GET /pet/findByTags"] == "removed"
    assert len(report.unchanged) == 18


def test_removed_endpoint_that_returns_unchanged_gets_its_status_back(repo, tmp_path):
    sync(PETSTORE, repo)
    repo.mark_generated("DELETE /pet/{}")
    sync(petstore_variant(tmp_path, drop_pet_delete_and_find_by_tags), repo)

    report = sync(PETSTORE, repo)

    assert sorted(report.restored) == ["DELETE /pet/{}", "GET /pet/findByTags"]
    assert statuses(repo)["DELETE /pet/{}"] == "generated"
    assert statuses(repo)["GET /pet/findByTags"] == "new"


def test_path_rename_with_identical_definition_is_flagged_as_possible_rename(repo, tmp_path):
    sync(PETSTORE, repo)

    def rename_find_by_tags(document):
        document["paths"]["/pet/searchByTags"] = document["paths"].pop("/pet/findByTags")

    report = sync(petstore_variant(tmp_path, rename_find_by_tags), repo)

    assert report.new == ["GET /pet/searchByTags"]
    assert report.removed == ["GET /pet/findByTags"]
    assert report.possible_renames == [("GET /pet/findByTags", "GET /pet/searchByTags")]
    assert repo.endpoint("GET /pet/searchByTags").rename_of == "GET /pet/findByTags"


def test_spec_change_reverted_before_regeneration_is_no_longer_stale(repo, tmp_path):
    sync(PETSTORE, repo)
    repo.mark_generated("POST /pet")

    def limit_category_name(document):
        document["definitions"]["Category"]["properties"]["name"]["maxLength"] = 50

    sync(petstore_variant(tmp_path, limit_category_name), repo)
    report = sync(PETSTORE, repo)

    assert "POST /pet" not in report.stale
    assert statuses(repo)["POST /pet"] == "generated"
