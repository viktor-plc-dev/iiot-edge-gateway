from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient

import src.web_api as web_api
from src.database import DatabaseManager


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    """Создаёт изолированный FastAPI TestClient с временной БД и тестовым API-ключом."""
    test_db = DatabaseManager(db_path=str(tmp_path / "integration_test.db"))
    monkeypatch.setattr(web_api, "db", test_db)

    # Подменяем конфигурацию в модуле web_api
    fake_cfg = SimpleNamespace(
        line_name="Test_Line_01",
        db_path=str(tmp_path / "integration_test.db"),
        mqtt_broker="127.0.0.1",
        mqtt_port=1883,
        mqtt_base_topic="test/line1",
        integration_api_key="test_secret_api_key_123",
        erp_webhook_url="",
    )
    monkeypatch.setattr(web_api, "cfg", fake_cfg)

    # Отключаем реальное подключение к MQTT-брокеру при старте TestClient
    monkeypatch.setattr(web_api.mqtt_bus, "connect", lambda: None)
    monkeypatch.setattr(web_api.mqtt_bus, "stop", lambda: None)

    with TestClient(web_api.app) as client:
        yield client, test_db


def test_integration_api_security(api_client):
    client, _ = api_client

    # 1. Запрос без заголовка X-API-Key -> 401
    resp_no_key = client.get("/api/integration/shift-summary")
    assert resp_no_key.status_code == 401

    # 2. Запрос с неверным X-API-Key -> 401
    resp_bad_key = client.get(
        "/api/integration/shift-summary",
        headers={"X-API-Key": "wrong_key"},
    )
    assert resp_bad_key.status_code == 401


def test_integration_shift_summary_calculations(api_client):
    client, test_db = api_client
    target_date = "2026-12-15"

    # Заполняем тестовую БД статистикой двух смен и телеметрией
    test_db.update_shift_stats(
        shift_date=target_date,
        shift_name="Смена 1 (День)",
        bottles_delta=1000,
        defects_delta=20,
        downtime_delta=120.0,
    )
    test_db.update_shift_stats(
        shift_date=target_date,
        shift_name="Смена 2 (Ночь)",
        bottles_delta=500,
        defects_delta=10,
        downtime_delta=60.0,
    )
    test_db.insert_telemetry(line_speed=110.0, temperature=24.5, bottle_weight=500.0, defect_count=30)

    # Запрос общей сводки за день
    resp = client.get(
        f"/api/integration/shift-summary?date={target_date}",
        headers={"X-API-Key": "test_secret_api_key_123"},
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["status"] == "ok"
    assert data["line_name"] == "Test_Line_01"
    assert data["shift_date"] == target_date
    assert data["summary"]["produced_total"] == 1500
    assert data["summary"]["defect_units"] == 30
    assert data["summary"]["good_units"] == 1470
    assert data["summary"]["defect_rate_pct"] == 2.0
    assert data["summary"]["downtime_sec"] == 180.0
    assert data["summary"]["downtime_min"] == 3.0
    assert len(data["shifts_breakdown"]) == 2

    # Запрос с фильтром по конкретной смене
    resp_shift1 = client.get(
        f"/api/integration/shift-summary?date={target_date}&shift=Смена 1 (День)",
        headers={"X-API-Key": "test_secret_api_key_123"},
    )
    assert resp_shift1.status_code == 200
    s1 = resp_shift1.json()["summary"]
    assert s1["produced_total"] == 1000
    assert s1["good_units"] == 980


def test_history_endpoint(api_client):
    client, test_db = api_client
    test_db.insert_telemetry(line_speed=95.0, temperature=22.1, bottle_weight=499.5, defect_count=1)
    test_db.insert_telemetry(line_speed=105.0, temperature=23.9, bottle_weight=500.2, defect_count=2)

    resp = client.get("/api/history?hours=8")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["hours"] == 8
    assert payload["points_count"] >= 1
    assert len(payload["points"]) >= 1
