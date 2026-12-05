from pathlib import Path

from atg.login import LoginEndpoint, find_login_endpoints
from atg.spec import read_document

FIXTURES = Path(__file__).parent / "fixtures"


def oas3(paths):
    return {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": paths}


def json_body(properties, content_type="application/json"):
    return {"required": True, "content": {content_type: {"schema": {
        "type": "object", "properties": {name: {"type": "string"} for name in properties}}}}}


def returns(schema):
    return {"200": {"description": "ok", "content": {"application/json": {"schema": schema}}}}


TOKEN_OBJECT = {"type": "object", "properties": {"accessToken": {"type": "string"},
                                                 "refreshToken": {"type": "string"}}}


def test_json_login_returning_an_access_token():
    document = oas3({"/auth/login": {"post": {"requestBody": json_body(["username", "password"]),
                                              "responses": returns(TOKEN_OBJECT)}}})

    assert find_login_endpoints(document) == [
        LoginEndpoint("POST", "/auth/login", "json", "username", "password", "accessToken")]


def test_form_login_with_email_and_a_nested_token():
    nested = {"type": "object", "properties": {"data": {"type": "object", "properties": {
        "access_token": {"type": "string"}}}}}
    document = oas3({"/sessions": {"post": {
        "requestBody": json_body(["email", "password"], "application/x-www-form-urlencoded"),
        "responses": returns(nested)}}})

    assert find_login_endpoints(document) == [
        LoginEndpoint("POST", "/sessions", "form", "email", "password", "data.access_token")]


def test_petstore_query_login_returns_the_token_as_the_whole_body():
    candidates = find_login_endpoints(read_document(FIXTURES / "petstore-v2.json"))

    assert candidates == [LoginEndpoint("GET", "/user/login", "query", "username", "password", "")]


def test_a_named_token_field_ranks_above_a_plain_string_body_and_user_creation_is_not_a_login():
    document = oas3({
        "/auth/token": {"get": {"parameters": [
            {"name": "user", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "secret", "in": "query", "required": True, "schema": {"type": "string"}}],
            "responses": returns({"type": "string"})}},
        "/auth/login": {"post": {"requestBody": json_body(["login", "pass"]), "responses": returns(TOKEN_OBJECT)}},
        "/users": {"post": {"requestBody": json_body(["username", "password"]), "responses": returns(TOKEN_OBJECT)}},
    })

    assert [(c.method, c.path) for c in find_login_endpoints(document)] == [
        ("POST", "/auth/login"), ("GET", "/auth/token")]


def test_no_credentials_means_no_candidates():
    assert find_login_endpoints(read_document(FIXTURES / "crm-oas3.yaml")) == []
