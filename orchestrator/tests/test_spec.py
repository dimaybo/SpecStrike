import copy
from pathlib import Path

import pytest
import yaml

from atg.spec import SpecError, load_spec, parse_document

FIXTURES = Path(__file__).parent / "fixtures"


def test_swagger2_petstore_endpoints_are_keyed_by_method_and_normalized_path():
    spec = load_spec(FIXTURES / "petstore-v2.json")

    pet_keys = {e.key for e in spec.endpoints if e.tag == "pet"}

    assert pet_keys == {
        "POST /pet",
        "PUT /pet",
        "GET /pet/findByStatus",
        "GET /pet/findByTags",
        "GET /pet/{}",
        "POST /pet/{}",
        "DELETE /pet/{}",
        "POST /pet/{}/uploadImage",
    }


def endpoint(spec, key):
    return next(e for e in spec.endpoints if e.key == key)


def test_oas3_request_and_response_schemas_are_resolved_through_nested_refs():
    spec = load_spec(FIXTURES / "shop-oas3.yaml")

    create = endpoint(spec, "POST /orders").definition

    assert create["request_body"]["content_types"] == ["application/json"]
    order = create["request_body"]["schema"]
    assert order["required"] == ["quantity", "customer"]
    assert order["properties"]["customer"]["properties"]["email"]["format"] == "email"
    assert create["responses"]["201"]["properties"]["quantity"]["minimum"] == 1
    assert create["responses"]["400"] is None


def test_oas3_path_level_parameters_apply_to_each_operation():
    spec = load_spec(FIXTURES / "shop-oas3.yaml")

    get = endpoint(spec, "GET /orders/{}").definition

    assert get["parameters"] == [
        {"name": "orderId", "in": "path", "required": True, "schema": {"type": "integer", "format": "int64"}}
    ]


def test_swagger2_body_and_form_parameters_become_request_bodies():
    spec = load_spec(FIXTURES / "petstore-v2.json")

    create = endpoint(spec, "POST /pet").definition
    form_update = endpoint(spec, "POST /pet/{}").definition

    assert create["request_body"]["content_types"] == ["application/json", "application/xml"]
    assert create["request_body"]["schema"]["properties"]["category"]["properties"]["name"]["type"] == "string"
    assert [p["name"] for p in create["parameters"]] == []
    assert form_update["request_body"]["content_types"] == ["application/x-www-form-urlencoded"]
    assert set(form_update["request_body"]["schema"]["properties"]) == {"name", "status"}
    assert [p["name"] for p in form_update["parameters"]] == ["petId"]
    assert endpoint(spec, "GET /pet/{}").definition["responses"]["200"]["required"] == ["name", "photoUrls"]


def test_recursive_schema_is_cut_at_the_cycle():
    spec = load_spec(FIXTURES / "shop-oas3.yaml")

    tree = endpoint(spec, "GET /categories").definition["responses"]["200"]

    assert tree["items"]["properties"]["children"]["items"] == {"$recursive": "Category"}


def shop_document():
    return yaml.safe_load((FIXTURES / "shop-oas3.yaml").read_text(encoding="utf-8"))


def hashes(document):
    return {e.key: e.hash for e in parse_document(document).endpoints}


def test_hash_ignores_key_order():
    document = shop_document()
    reordered = copy.deepcopy(document)
    order = reordered["components"]["schemas"]["Order"]
    reordered["components"]["schemas"]["Order"] = dict(reversed(list(order.items())))

    assert hashes(reordered) == hashes(document)


def test_hash_ignores_documentation_only_changes():
    document = shop_document()
    edited = copy.deepcopy(document)
    edited["paths"]["/orders"]["post"]["summary"] = "Create an order"
    edited["paths"]["/orders"]["post"]["responses"]["400"]["description"] = "Bad input"
    edited["components"]["schemas"]["Customer"]["properties"]["email"]["description"] = "Where we write"
    edited["components"]["schemas"]["Customer"]["properties"]["email"]["example"] = "a@b.c"

    assert hashes(edited) == hashes(document)


def test_nested_dto_change_changes_the_hash_of_every_endpoint_using_it():
    document = shop_document()
    edited = copy.deepcopy(document)
    edited["components"]["schemas"]["Customer"]["properties"]["email"]["maxLength"] = 254

    before, after = hashes(document), hashes(edited)

    assert after["POST /orders"] != before["POST /orders"]
    assert after["GET /orders/{}"] != before["GET /orders/{}"]
    assert after["GET /categories"] == before["GET /categories"]


def test_external_ref_fails_loudly():
    document = shop_document()
    document["paths"]["/orders"]["post"]["requestBody"]["content"]["application/json"]["schema"] = {
        "$ref": "common.yaml#/Order"
    }

    with pytest.raises(SpecError, match="common.yaml"):
        parse_document(document)


def test_property_named_like_a_documentation_keyword_still_counts():
    document = shop_document()
    edited = copy.deepcopy(document)
    edited["components"]["schemas"]["Customer"]["properties"]["description"] = {"type": "string"}

    assert hashes(edited)["POST /orders"] != hashes(document)["POST /orders"]


@pytest.mark.parametrize("content", ['[project]\nname = "atg"\nversion = "0.1.0"\n',"just: a mapping\n", "- a list\n"])
def test_file_that_is_not_a_spec_raises_spec_error(tmp_path, content):
    path = tmp_path / "not-a-spec.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(SpecError, match="not-a-spec.yaml"):
        load_spec(path)


def test_missing_file_raises_spec_error(tmp_path):
    with pytest.raises(SpecError, match="missing.json"):
        load_spec(tmp_path / "missing.json")


def tags_by_key(document):
    return {e.key: e.tag for e in parse_document(document).endpoints}


def test_untagged_spec_groups_endpoints_by_first_path_segment():
    document = shop_document()
    for path_item in document["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict):
                operation.pop("tags", None)

    assert tags_by_key(document) == {
        "POST /orders": "orders",
        "GET /orders/{}": "orders",
        "GET /categories": "categories",
    }


def test_single_catch_all_tag_groups_endpoints_by_first_path_segment():
    document = shop_document()
    for path_item in document["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict) and "responses" in operation:
                operation["tags"] = ["api"]

    assert set(tags_by_key(document).values()) == {"orders", "categories"}


def test_security_requirements_carry_normalized_scheme_types():
    petstore = {e.key: e for e in load_spec(FIXTURES / "petstore-v2.json").endpoints}
    shop = {e.key: e for e in load_spec(FIXTURES / "shop-oas3.yaml").endpoints}

    assert petstore["GET /pet/{}"].definition["security"] == [{"name": "api_key", "type": "apiKey"}]
    assert petstore["POST /pet"].definition["security"] == [{"name": "petstore_auth", "type": "oauth2"}]
    assert shop["GET /categories"].definition["security"] == [{"name": "bearerAuth", "type": "bearer"}]
    assert shop["POST /orders"].definition["security"] == []
