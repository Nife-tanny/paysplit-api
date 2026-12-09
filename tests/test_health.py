from fastapi.testclient import TestClient


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"
    assert "version" in body and "time" in body


def test_health_does_not_leak_configuration(client: TestClient) -> None:
    text = client.get("/health").text.lower()
    for word in ("key", "secret", "database", "password", "postgres"):
        assert word not in text


def test_openapi_schema_is_served(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert "/health" in response.json()["paths"]
