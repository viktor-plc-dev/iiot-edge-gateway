import time
import pytest
from fastapi.testclient import TestClient

import src.web_api as web_api
from src.command_contract import (
    ACTION_TO_CMD_CODE,
    DEFAULT_TTL_SEC,
    MAX_SPEED_BPM,
    MIN_SPEED_BPM,
    CommandRequest,
)
from src.database import DatabaseManager


# =====================================================================
# ФИКСТУРЫ (Изолированная БД и клиент FastAPI без реального MQTT)
# =====================================================================

@pytest.fixture()
def temp_db(tmp_path):
    """Создает чистую БД SQLite в временной директории для каждого теста."""
    db_file = tmp_path / "test_scada_control.db"
    db = DatabaseManager(str(db_file))
    db.upsert_user_role("pin:1111", "Наблюдатель", "VIEWER")
    db.upsert_user_role("pin:2222", "Оператор", "OPERATOR")
    db.upsert_user_role("pin:3333", "Инженер", "ENGINEER")
    db.upsert_user_role("pin:9999", "Админ", "ADMIN")
    return db


@pytest.fixture()
def api_client(temp_db, monkeypatch):
    """Клиент FastAPI с подмененной БД и имитацией мгновенного ACK от ПЛК."""
    monkeypatch.setattr(web_api, "db", temp_db)

    # Мокаем MQTT-клиент, чтобы не требовался запущенный брокер во время unit-тестов
    monkeypatch.setattr(web_api.mqtt_bus, "connect", lambda: None)
    monkeypatch.setattr(web_api.mqtt_bus, "stop", lambda: None)
    monkeypatch.setattr(web_api.mqtt_bus, "subscribe", lambda *args, **kwargs: None)
    monkeypatch.setattr(web_api.mqtt_bus.client, "is_connected", lambda: True)

    def fake_publish_json(topic: str, payload: dict, qos: int = 1, retain: bool = False):
        cmd_id = payload.get("cmd_id")
        if cmd_id:
            web_api._on_mqtt_ack(
                "plc/ack",
                {
                    "cmd_id": cmd_id,
                    "status": "SUCCESS",
                    "action": payload.get("action"),
                    "readback_value": 1,
                },
            )

    monkeypatch.setattr(web_api.mqtt_bus, "publish_json", fake_publish_json)

    with TestClient(web_api.app) as client:
        yield client


# =====================================================================
# 1. ТЕСТЫ КОНТРАКТА КОМАНД (src/command_contract.py)
# =====================================================================

def test_contract_valid_commands():
    req_start = CommandRequest(actor="tg:100", role="OPERATOR", action="LINE_START")
    is_valid, status, err = req_start.validate()
    assert is_valid is True
    assert status == "VALID"
    assert err == ""
    assert ACTION_TO_CMD_CODE[req_start.action] == 1

    req_speed = CommandRequest(
        actor="tg:200",
        role="ENGINEER",
        action="SET_SPEED",
        params={"speed_bpm": MIN_SPEED_BPM},
    )
    assert req_speed.validate() == (True, "VALID", "")


@pytest.mark.parametrize("bad_speed", [MIN_SPEED_BPM - 1, 0, -50, MAX_SPEED_BPM + 1, 999])
def test_contract_speed_out_of_bounds(bad_speed):
    req = CommandRequest(
        actor="web:pin:3333",
        role="ENGINEER",
        action="SET_SPEED",
        params={"speed_bpm": bad_speed},
    )
    is_valid, status, err = req.validate()
    assert is_valid is False
    assert status == "REJECTED"
    assert "вне границ" in err


def test_contract_missing_or_non_numeric_speed():
    req_none = CommandRequest(actor="web:pin:3333", role="ENGINEER", action="SET_SPEED", params={})
    assert req_none.validate()[0] is False

    req_str = CommandRequest(
        actor="web:pin:3333", role="ENGINEER", action="SET_SPEED", params={"speed_bpm": "fast"}
    )
    assert req_str.validate()[0] is False


def test_contract_ttl_expired_and_future_ts():
    now = time.time()

    # Устаревшая команда (Replay-атака или задержка сети > 5.0 сек)
    expired_req = CommandRequest(
        actor="tg:100",
        role="OPERATOR",
        action="LINE_STOP",
        ts=now - (DEFAULT_TTL_SEC + 0.5),
    )
    is_valid, status, _ = expired_req.validate(now_ts=now)
    assert is_valid is False
    assert status == "EXPIRED"

    # Метка из будущего (> 5.0 сек вперед)
    future_req = CommandRequest(
        actor="tg:100",
        role="OPERATOR",
        action="LINE_STOP",
        ts=now + 10.0,
    )
    is_valid_f, status_f, _ = future_req.validate(now_ts=now)
    assert is_valid_f is False
    assert status_f == "REJECTED"


def test_contract_unknown_action_rejected():
    req = CommandRequest(actor="tg:100", role="ADMIN", action="DROP_DATABASE")
    is_valid, status, _ = req.validate()
    assert is_valid is False
    assert status == "REJECTED"


# =====================================================================
# 2. ТЕСТЫ МАТРИЦЫ RBAC И AUDIT LOG (src/database.py)
# =====================================================================

def test_rbac_matrix_permissions(temp_db):
    # VIEWER не может ничего
    assert temp_db.check_permission("pin:1111", "LINE_START") == (False, "VIEWER")
    assert temp_db.check_permission("pin:1111", "SET_SPEED") == (False, "VIEWER")

    # OPERATOR может пуск/стоп/сброс, но не скорость и не управление пользователями
    assert temp_db.check_permission("pin:2222", "LINE_START") == (True, "OPERATOR")
    assert temp_db.check_permission("pin:2222", "RESET_ALARM") == (True, "OPERATOR")
    assert temp_db.check_permission("pin:2222", "SET_SPEED") == (False, "OPERATOR")
    assert temp_db.check_permission("pin:2222", "MANAGE_USERS") == (False, "OPERATOR")

    # ENGINEER может менять скорость, но не управлять пользователями
    assert temp_db.check_permission("pin:3333", "SET_SPEED") == (True, "ENGINEER")
    assert temp_db.check_permission("pin:3333", "MANAGE_USERS") == (False, "ENGINEER")

    # ADMIN может всё
    assert temp_db.check_permission("pin:9999", "MANAGE_USERS") == (True, "ADMIN")

    # Неизвестный субъект
    assert temp_db.check_permission("pin:0000", "LINE_START") == (False, "UNKNOWN_OR_BLOCKED")


# =====================================================================
# 3. ТЕСТЫ WEB API БЕЗОПАСНОСТИ И АВТОРИЗАЦИИ (src/web_api.py)
# =====================================================================

def test_web_api_login_success_and_fail(api_client):
    ok = api_client.post("/api/auth/login", json={"pin": "3333"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["authenticated"] is True
    assert body["role"] == "ENGINEER"
    assert "SET_SPEED" in body["permissions"]

    bad = api_client.post("/api/auth/login", json={"pin": "0000"})
    assert bad.status_code == 401


def test_web_api_missing_pin_header_rejected(api_client):
    resp = api_client.post("/api/command", json={"action": "LINE_START"})
    assert resp.status_code == 401


def test_web_api_rbac_enforcement_and_audit_logging(api_client, temp_db):
    # VIEWER (1111) пытается запустить линию -> 403 + запись DENIED_RBAC в audit_log
    resp_viewer = api_client.post(
        "/api/command",
        headers={"X-Operator-Pin": "1111"},
        json={"action": "LINE_START"},
    )
    assert resp_viewer.status_code == 403

    # OPERATOR (2222) пытается изменить скорость -> 403 + запись DENIED_RBAC в audit_log
    resp_op = api_client.post(
        "/api/command",
        headers={"X-Operator-Pin": "2222"},
        json={"action": "SET_SPEED", "params": {"speed_bpm": 120}},
    )
    assert resp_op.status_code == 403

    audit_rows = temp_db.get_recent_audit(limit=5)
    denied_events = [r for r in audit_rows if r["status"] == "DENIED_RBAC"]
    assert len(denied_events) == 2
    assert denied_events[0]["actor"] == "web:pin:2222"
    assert denied_events[1]["actor"] == "web:pin:1111"


def test_web_api_engineer_command_success(api_client):
    resp = api_client.post(
        "/api/command",
        headers={"X-Operator-Pin": "3333"},
        json={"action": "SET_SPEED", "params": {"speed_bpm": 140}},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["role"] == "ENGINEER"
    assert data["ack"]["status"] == "SUCCESS"
    assert data["ack"]["action"] == "SET_SPEED"
