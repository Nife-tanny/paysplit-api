"""Write the OpenAPI spec and a Postman collection generated from it (stage 12).

    python scripts/export_api_docs.py
    python scripts/export_api_docs.py --base-url https://paysplit-api-m3xg.onrender.com

Outputs (commit them after changing endpoints):
- docs/openapi.json                              the spec the running app serves at /openapi.json
- docs/postman/PaySplit.postman_collection.json  every endpoint, grouped like /docs, with example bodies

Why generate instead of hand-writing: the collection can never drift from the code. Example
bodies are built from each schema's `examples`, defaults and types.

Using the collection in Postman: Import the file, then set the collection variables
`baseUrl`, `accessToken` (from POST /v1/auth/login) and `adminToken` (from POST /v1/admin/auth/login).
Admin requests use {{adminToken}}, everything else {{accessToken}}. Money-moving POSTs carry an
`Idempotency-Key: {{$guid}}` header (a new random key per send; reuse one to see a replay).
No scripts are embedded (they would be JavaScript), so copy tokens by hand.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LIVE_URL = "https://paysplit-api-m3xg.onrender.com"


def resolve(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].split("/")[-1]]
    return schema


def example_for(spec: dict[str, Any], schema: dict[str, Any], depth: int = 0) -> Any:  # noqa: ANN401, PLR0911
    """A plausible example value for a JSON schema (good enough to edit in Postman)."""
    schema = resolve(spec, schema)
    if "examples" in schema and schema["examples"]:
        return schema["examples"][0]
    if "example" in schema:
        return schema["example"]
    if "default" in schema and schema["default"] is not None:
        return schema["default"]
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            options = [o for o in schema[key] if resolve(spec, o).get("type") != "null"]
            return example_for(spec, options[0], depth) if options else None
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        if depth > 3:
            return {}
        required = set(schema.get("required", []))
        props = schema.get("properties", {})
        return {
            name: example_for(spec, sub, depth + 1) for name, sub in props.items() if name in required or depth == 0
        }
    if kind == "array":
        return [example_for(spec, schema.get("items", {}), depth + 1)]
    if kind == "integer":
        return max(schema.get("minimum", 1), schema.get("exclusiveMinimum", 0) + 1)
    if kind == "number":
        return 1
    if kind == "boolean":
        return True
    fmt = schema.get("format")
    return {"uuid": "00000000-0000-0000-0000-000000000000", "email": "you@example.com", "date": "2026-12-01"}.get(
        fmt or "", "string"
    )


def to_postman_path(path: str) -> str:
    return path.replace("{", "{{").replace("}", "}}")


def build_collection(spec: dict[str, Any]) -> dict[str, Any]:
    folders: dict[str, list[dict[str, Any]]] = {tag["name"]: [] for tag in spec.get("tags", [])}
    path_vars: set[str] = set()
    for path, operations in spec["paths"].items():
        for method, op in operations.items():
            tag = (op.get("tags") or ["Other"])[0]
            headers = []
            for param in op.get("parameters", []):
                if param["in"] == "header":
                    value = "{{$guid}}" if param["name"].lower() == "idempotency-key" else "<value>"
                    headers.append({"key": param["name"], "value": value})
                if param["in"] == "path":
                    path_vars.add(param["name"])
            request: dict[str, Any] = {
                "method": method.upper(),
                "header": headers,
                "url": {
                    "raw": "{{baseUrl}}" + to_postman_path(path),
                    "host": ["{{baseUrl}}"],
                    "path": [p for p in to_postman_path(path).split("/") if p],
                },
                "description": op.get("description") or op.get("summary", ""),
            }
            queries = [p for p in op.get("parameters", []) if p["in"] == "query"]
            if queries:
                request["url"]["query"] = [
                    {"key": q["name"], "value": "", "disabled": not q.get("required", False)} for q in queries
                ]
            if op.get("security"):
                token = "{{adminToken}}" if path.startswith("/v1/admin") else "{{accessToken}}"
                request["auth"] = {"type": "bearer", "bearer": [{"key": "token", "value": token, "type": "string"}]}
            body = op.get("requestBody", {}).get("content", {}).get("application/json")
            if body:
                request["header"].append({"key": "Content-Type", "value": "application/json"})
                request["body"] = {"mode": "raw", "raw": json.dumps(example_for(spec, body["schema"]), indent=2)}
            folders.setdefault(tag, []).append(
                {"name": op.get("summary", f"{method.upper()} {path}"), "request": request}
            )
    variables = [
        {"key": "baseUrl", "value": LIVE_URL},
        {"key": "accessToken", "value": ""},
        {"key": "adminToken", "value": ""},
    ] + [{"key": name, "value": ""} for name in sorted(path_vars)]
    return {
        "info": {
            "name": "PaySplit API",
            "description": "Generated from docs/openapi.json by scripts/export_api_docs.py. "
            "Set baseUrl, accessToken and adminToken in the collection variables.",
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "variable": variables,
        "item": [{"name": tag, "item": items} for tag, items in folders.items() if items],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=LIVE_URL, help="the server URL written into the spec")
    args = parser.parse_args()
    # Settings are read once at import time: point the spec's `servers` at the chosen URL, and never
    # read a local .env (this script needs no secrets).
    os.environ["PUBLIC_BASE_URL"] = args.base_url
    os.environ.setdefault("ENVIRONMENT", "test")

    from app.main import create_app

    spec = create_app().openapi()
    (ROOT / "docs" / "postman").mkdir(parents=True, exist_ok=True)
    (ROOT / "docs" / "openapi.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n")
    collection = build_collection(spec)
    (ROOT / "docs" / "postman" / "PaySplit.postman_collection.json").write_text(
        json.dumps(collection, indent=2, ensure_ascii=False) + "\n"
    )
    count = sum(len(folder["item"]) for folder in collection["item"])
    print(f"Wrote docs/openapi.json ({len(spec['paths'])} paths) and a Postman collection with {count} requests.")


if __name__ == "__main__":
    main()
