from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.core.errors import AppError, register_error_handlers
from app.core.middleware import RequestIdMiddleware


def _app_with_test_routes() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)

    class Body(BaseModel):
        amount_kobo: int
        password: str

    @app.post("/echo")
    def echo(body: Body) -> dict[str, int]:
        return {"amount_kobo": body.amount_kobo}

    @app.get("/business-error")
    def business_error() -> None:
        raise AppError("insufficient_funds", "Not enough funds.", status_code=409)

    @app.get("/crash")
    def crash() -> None:
        raise RuntimeError("secret internal detail")

    return app


def test_unknown_route_uses_standard_error_shape(client: TestClient) -> None:
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_validation_error_lists_fields_but_never_echoes_input() -> None:
    client = TestClient(_app_with_test_routes())
    response = client.post("/echo", json={"amount_kobo": "lots", "password": "hunter2-secret"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"][0]["field"] == "body.amount_kobo"
    assert "hunter2-secret" not in response.text  # submitted values are not reflected back


def test_app_error_maps_to_its_status_and_code() -> None:
    client = TestClient(_app_with_test_routes())
    response = client.get("/business-error")
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "insufficient_funds",
        "message": "Not enough funds.",
        "request_id": response.headers["X-Request-ID"],
    }


def test_unexpected_error_hides_internal_details() -> None:
    client = TestClient(_app_with_test_routes(), raise_server_exceptions=False)
    response = client.get("/crash")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret internal detail" not in response.text


def test_client_request_id_is_reused_when_safe(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "abc-123"})
    assert response.headers["X-Request-ID"] == "abc-123"


def test_unsafe_client_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "bad id\nwith newline"})
    assert response.headers["X-Request-ID"] != "bad id\nwith newline"
    assert len(response.headers["X-Request-ID"]) == 32
