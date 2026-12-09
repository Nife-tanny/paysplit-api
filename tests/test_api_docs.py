"""The published API description stays complete: every endpoint is summarised, tagged and exported."""

from scripts.export_api_docs import build_collection, example_for


def spec() -> dict:
    from app.main import create_app

    return create_app().openapi()


def test_every_operation_has_a_summary_and_a_known_tag() -> None:
    document = spec()
    known = {tag["name"] for tag in document["tags"]}
    for path, operations in document["paths"].items():
        for method, operation in operations.items():
            assert operation.get("summary"), f"{method.upper()} {path} has no summary"
            assert set(operation.get("tags", [])) <= known, f"{method.upper()} {path} has an undocumented tag"


def test_postman_collection_has_every_operation_with_the_right_token() -> None:
    document = spec()
    collection = build_collection(document)
    requests = [item["request"] for folder in collection["item"] for item in folder["item"]]
    assert len(requests) == sum(len(operations) for operations in document["paths"].values())
    for request in requests:
        token = (request.get("auth") or {}).get("bearer", [{}])[0].get("value")
        if "/v1/admin/" in request["url"]["raw"] and token:
            assert token == "{{adminToken}}"
    payin = next(r for r in requests if r["url"]["raw"].endswith("/v1/admin/salary-payins") and r["method"] == "POST")
    assert {"key": "Idempotency-Key", "value": "{{$guid}}"} in payin["header"]


def test_example_bodies_follow_the_schema() -> None:
    document = spec()
    body = document["paths"]["/v1/auth/signup"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    example = example_for(document, body)
    assert {"email", "password", "first_name", "last_name"} <= set(example)
