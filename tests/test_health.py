"""Health endpoints — the app boots and reports status."""

from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)


def test_health_returns_status_and_services():
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert "status" in body
    assert "ollama" in body["services"]
    # Redis was removed; the cache is now reported instead.
    assert "cache" in body["services"]
    assert "redis" not in body["services"]


def test_ready_probe_has_ready_flag():
    resp = client.get("/health/ready")
    # 200 when Ollama is up, 503 when it is not — both are valid here.
    assert resp.status_code in (200, 503)
    assert "ready" in resp.json()
