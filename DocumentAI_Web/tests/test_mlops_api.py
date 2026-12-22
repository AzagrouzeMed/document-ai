"""Tests Pytest MLOps (API, /health, /metrics Prometheus et endpoints ML)."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as web
from performance.check_results import valider_resultats

client = TestClient(web.app)


def test_home():
    response = client.get("/")
    assert response.status_code == 200


def test_health_up():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "UP"


def test_api_health_details():
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["statut"] == "ok"
    assert body["ml_doublons"]["disponible"] is True
    assert body["ml_reranker_rag"]["disponible"] is True


def test_metrics_prometheus_exposed():
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "http_requests_total" in response.text or "process_" in response.text


def test_metrics_accepts_docker_prometheus_host():
    response = client.get("/metrics", headers={"Host": "host.docker.internal:8000"})
    assert response.status_code == 200


def test_ml_metriques_endpoints():
    r_dup = client.get("/api/ml/doublons/metriques")
    assert r_dup.status_code == 200
    assert r_dup.json()["comparaison_modeles"]["random_forest"]["f1"] >= 0.90

    r_rag = client.get("/api/ml/rag/metriques")
    assert r_rag.status_code == 200
    assert r_rag.json()["comparaison_modeles"]["random_forest"]["mrr"] >= 0.90


def test_invalid_rag_question_returns_422():
    response = client.post(
        "/api/rag/question",
        headers={"X-DocumentAI-Token": web.TOKEN},
        json={},
    )
    assert response.status_code == 422


def test_missing_csrf_token_returns_403():
    response = client.post("/api/rag/question", json={"question": "bonjour"})
    assert response.status_code == 403


def test_dashboard_endpoint_isolated():
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(web, "DATA", Path(tmp)):
            response = client.get("/api/dashboard")
            assert response.status_code == 200
            body = response.json()
            assert body["resume"]["nombre_factures"] == 0
            assert "suivi_decision" in body


def test_check_results_jmeter_thresholds():
    with tempfile.TemporaryDirectory() as tmp:
        ok_jtl = Path(tmp) / "ok.jtl"
        ok_jtl.write_text(
            "timeStamp,elapsed,label,responseCode,success\n"
            "1,42,GET /health,200,true\n"
            "2,85,GET /health,200,true\n"
            "3,120,GET /api/dashboard,200,true\n",
            encoding="utf-8",
        )
        res = valider_resultats(ok_jtl)
        assert res["requests"] == 3
        assert res["error_rate"] == 0.0
        assert res["p95_ms"] <= 500
