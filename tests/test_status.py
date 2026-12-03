import importlib.metadata

import httpx
import pytest
from fastapi.testclient import TestClient

from temdb_proxy.app import app, get_temdb_client
from temdb_proxy.client import TEMdbUseKeyClient


API_KEY = "secret"
MODELS_VERSION = importlib.metadata.version("temdb-models")


@pytest.fixture
def remote():
    state = {
        "requests": [],
        "models_version": MODELS_VERSION,
        "health_status": 200,
    }

    def handle_request(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        if request.headers.get("x-api-key") != API_KEY:
            return httpx.Response(403, json={"message": "Forbidden"})
        if request.url.path == "/api/v2/contract":
            return httpx.Response(
                200,
                json={
                    "api": "v2",
                    "server_version": "4.0.1",
                    "models_version": state["models_version"],
                },
            )
        if request.url.path == "/health":
            return httpx.Response(state["health_status"], json={"status": "ok"})
        return httpx.Response(404, json={"detail": "Not found"})

    client = TEMdbUseKeyClient(
        "https://temdb.example", transport=httpx.MockTransport(handle_request)
    )
    app.dependency_overrides[get_temdb_client] = lambda: client
    try:
        with TestClient(app) as test_client:
            yield test_client, state
    finally:
        app.dependency_overrides.clear()


def test_contract_returns_remote_contract_using_caller_key(remote):
    test_client, state = remote

    response = test_client.get("/contract", headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    assert response.json() == {
        "api": "v2",
        "server_version": "4.0.1",
        "models_version": MODELS_VERSION,
    }
    assert state["requests"][-1].headers["x-api-key"] == API_KEY


def test_contract_without_key_returns_remote_error(remote):
    test_client, _ = remote

    response = test_client.get("/contract")

    assert response.status_code == 403


def test_contract_with_incompatible_models_version_fails(remote):
    test_client, state = remote
    state["models_version"] = "999.0.0"

    response = test_client.get("/contract", headers={"X-API-Key": API_KEY})

    assert response.status_code == 500
    assert "Contract check failed" in response.json()["detail"]


def test_health_reports_remote_and_proxy_status(remote):
    test_client, state = remote

    response = test_client.get(
        "/health",
        headers={"Authorization": f"Bearer {API_KEY}", "X-API-Key": API_KEY},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "proxy_status": "ok"}
    assert state["requests"][-1].url.path == "/health"
    assert state["requests"][-1].headers["authorization"] == f"Bearer {API_KEY}"


@pytest.mark.parametrize(
    "headers, status_code", [({}, 403), ({"X-API-Key": API_KEY}, 503)]
)
def test_health_returns_remote_error_status(remote, headers, status_code):
    test_client, state = remote
    state["health_status"] = 503

    response = test_client.get("/health", headers=headers)

    assert response.status_code == status_code
