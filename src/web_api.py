import asyncio
import hmac
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from report_generator import generate_shift_report

from src.command_contract import (
    ALLOWED_ACTIONS,
    TOPIC_PLC_ACK,
    TOPIC_PLC_CMD,
    CommandRequest,
)
from src.config import load_config
from src.database import DatabaseManager
from src.logger import setup_logger
from src.mqtt_bus import IndustrialMQTTClient

logger = setup_logger(name="WEB_API")
cfg = load_config()
db = DatabaseManager(db_path=cfg.db_path)

STATIC_DIR = Path(__file__).parent / "web_static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

mqtt_bus = IndustrialMQTTClient(
    client_id="web_operator_panel",
    broker_host=cfg.mqtt_broker,
    broker_port=cfg.mqtt_port,
    base_topic=cfg.mqtt_base_topic,
)

pending_acks: Dict[str, asyncio.Future] = {}
api_loop: Optional[asyncio.AbstractEventLoop] = None
latest_aux_devices: Dict[str, Any] = {}

DEFAULT_PIN_USERS = [
    ("pin:1111", "Наблюдатель смены", "VIEWER"),
    ("pin:2222", "Оператор линии №1", "OPERATOR"),
    ("pin:3333", "Инженер-технолог", "ENGINEER"),
    ("pin:9999", "Главный администратор", "ADMIN"),
]


class WSConnectionManager:
    """Управляет активными WebSocket-клиентами HMI."""

    def __init__(self) -> None:
        self.active_connections: List[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active_connections.append(ws)
        logger.info(f"[WS] Подключен клиент HMI (всего: {len(self.active_connections)})")

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active_connections:
            self.active_connections.remove(ws)
            logger.info(f"[WS] Отключен клиент HMI (осталось: {len(self.active_connections)})")

    async def broadcast_json(self, message: dict[str, Any]) -> None:
        if not self.active_connections:
            return
        dead: List[WebSocket] = []
        for ws in list(self.active_connections):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


ws_manager = WSConnectionManager()


def _seed_default_pins() -> None:
    with db._get_connection() as conn:
        for subject_id, name, role in DEFAULT_PIN_USERS:
            exists = conn.execute(
                "SELECT 1 FROM users_rbac WHERE subject_id = ?", (subject_id,)
            ).fetchone()
            if not exists:
                db.upsert_user_role(subject_id=subject_id, display_name=name, role=role)


def _build_live_snapshot() -> dict[str, Any]:
    today = datetime.now().strftime("%Y-%m-%d")
    return {
        "type": "STATE_UPDATE",
        "server_time": datetime.now().strftime("%H:%M:%S"),
        "line_name": cfg.line_name,
        "mqtt_connected": mqtt_bus.client.is_connected(),
        "telemetry": db.get_latest_telemetry(),
        "active_alarms": db.get_active_alarms(),
        "aux_devices": latest_aux_devices,
        "shift_stats": db.get_shift_stats(today),
        "audit": db.get_recent_audit(limit=12),
    }


async def _ws_broadcast_loop() -> None:
    """Фоновая рассылка телеметрии и журнала аудита по WebSocket раз в 1.0 сек."""
    while True:
        try:
            if ws_manager.active_connections:
                snapshot = await asyncio.to_thread(_build_live_snapshot)
                await ws_manager.broadcast_json(snapshot)
        except Exception as exc:
            logger.error(f"[WS] Ошибка рассылки состояния: {exc}")
        await asyncio.sleep(1.0)


def _on_mqtt_aux(topic: str, payload: dict[str, Any]) -> None:
    global latest_aux_devices
    latest_aux_devices = payload


def _on_mqtt_ack(topic: str, payload: dict[str, Any]) -> None:
    cmd_id = str(payload.get("cmd_id", ""))
    if not cmd_id or api_loop is None:
        return

    def _resolve() -> None:
        fut = pending_acks.pop(cmd_id, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    api_loop.call_soon_threadsafe(_resolve)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global api_loop
    _seed_default_pins()
    api_loop = asyncio.get_running_loop()
    mqtt_bus.subscribe(TOPIC_PLC_ACK, _on_mqtt_ack)
    mqtt_bus.subscribe("plc/aux", _on_mqtt_aux)
    mqtt_bus.connect()

    ws_task = asyncio.create_task(_ws_broadcast_loop())
    logger.info(f"Web HMI + WebSocket сервер запущен для линии: {cfg.line_name}")
    yield
    ws_task.cancel()
    mqtt_bus.stop()
    logger.info("Web HMI сервер остановлен.")


app = FastAPI(
    title=f"IIoT SCADA Web HMI — {cfg.line_name}",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class LoginRequest(BaseModel):
    pin: str = Field(..., min_length=4, max_length=16)


class PLCCommandBody(BaseModel):
    action: str
    params: dict[str, Any] = Field(default_factory=dict)


def _get_operator_by_pin(pin: Optional[str]) -> tuple[str, str, str]:
    if not pin:
        raise HTTPException(status_code=401, detail="Не передан заголовок X-Operator-Pin")

    subject_id = f"pin:{pin.strip()}"
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT subject_id, display_name, role, is_active FROM users_rbac WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()

    if not row or not row["is_active"]:
        raise HTTPException(status_code=401, detail="Неверный или заблокированный PIN-код")

    return row["subject_id"], row["display_name"], row["role"]


@app.get("/", include_in_schema=False)
async def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Файл src/web_static/index.html не найден")
    return FileResponse(index_file)


@app.websocket("/ws/live")
async def websocket_live(ws: WebSocket):
    await ws_manager.connect(ws)
    try:
        # Сразу отправляем начальный снимок при подключении
        snapshot = await asyncio.to_thread(_build_live_snapshot)
        await ws.send_json(snapshot)
        while True:
            # Держим соединение открытым (принимаем ping от клиента)
            await ws.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


@app.get("/api/health")
async def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "line_name": cfg.line_name,
        "mqtt_connected": mqtt_bus.client.is_connected(),
        "ws_clients": len(ws_manager.active_connections),
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }


@app.post("/api/auth/login")
async def operator_login(body: LoginRequest) -> dict[str, Any]:
    subject_id, display_name, role = _get_operator_by_pin(body.pin)
    permissions = sorted(list(db.ROLE_PERMISSIONS.get(role, set())))
    logger.info(f"[WEB_AUTH] Вход оператора: {display_name} ({subject_id}, role={role})")
    return {
        "authenticated": True,
        "subject_id": subject_id,
        "display_name": display_name,
        "role": role,
        "permissions": permissions,
    }


@app.get("/api/state")
async def get_line_state() -> dict[str, Any]:
    return _build_live_snapshot()


@app.get("/api/audit")
async def get_audit_log(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    records = db.get_recent_audit(limit=limit)
    return {"count": len(records), "items": records}


@app.post("/api/command")
async def send_plc_command(
    body: PLCCommandBody,
    x_operator_pin: Optional[str] = Header(default=None, alias="X-Operator-Pin"),
) -> dict[str, Any]:
    subject_id, display_name, role = _get_operator_by_pin(x_operator_pin)
    action = body.action.upper().strip()

    if action not in ALLOWED_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Неизвестная команда: {action}")

    allowed, checked_role = db.check_permission(subject_id, action)
    if not allowed:
        db.log_audit_event(
            cmd_id="web-rbac-denied",
            actor=f"web:{subject_id}",
            role=checked_role,
            action=action,
            status="DENIED_RBAC",
            params_json=json.dumps(body.params, ensure_ascii=False),
            details=f"Запрещено политикой RBAC для роли {checked_role} ({display_name})",
        )
        raise HTTPException(
            status_code=403,
            detail=f"Недостаточно прав: роль {checked_role} не может выполнять {action}",
        )

    req = CommandRequest(
        actor=f"web:{subject_id}",
        role=checked_role,
        action=action,
        params=body.params,
    )

    loop = asyncio.get_running_loop()
    ack_future: asyncio.Future = loop.create_future()
    pending_acks[req.cmd_id] = ack_future

    mqtt_bus.publish_json(TOPIC_PLC_CMD, req.to_dict(), qos=1, retain=False)
    logger.info(f"[WEB->MQTT] {display_name} ({checked_role}) -> {action} {body.params} (id={req.cmd_id[:8]}...)")

    try:
        ack = await asyncio.wait_for(ack_future, timeout=6.0)
    except asyncio.TimeoutError:
        pending_acks.pop(req.cmd_id, None)
        raise HTTPException(status_code=504, detail="Таймаут ожидания ответа от узла ПЛК (6 сек)")

    # Немедленно обновляем все подключенные вкладки браузера
    snapshot = await asyncio.to_thread(_build_live_snapshot)
    await ws_manager.broadcast_json(snapshot)

    return {
        "cmd_id": req.cmd_id,
        "operator": display_name,
        "role": checked_role,
        "ack": ack,
    }

@app.get("/api/history")
async def get_telemetry_history(
    hours: int = Query(default=8, ge=1, le=72),
) -> dict[str, Any]:
    """Возвращает агрегированные тренды скорости, температуры и простоев за N часов."""
    points = await asyncio.to_thread(db.get_telemetry_history, hours, 240)
    today = datetime.now().strftime("%Y-%m-%d")
    downtime_reasons = await asyncio.to_thread(db.get_downtime_by_reason, today)

    return {
        "hours": hours,
        "points_count": len(points),
        "points": points,
        "downtime_reasons": downtime_reasons,
    }


@app.get("/api/report/download")
async def download_excel_report(
    hours: int = Query(default=12, ge=1, le=168),
):
    """Генерирует и отдаёт Excel-отчёт за указанное количество часов."""
    try:
        report_path = await asyncio.to_thread(
            generate_shift_report, db_path=cfg.db_path, hours=hours
        )
    except Exception as exc:
        logger.error(f"Ошибка генерации Excel-отчёта: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Не удалось сформировать отчёт: {exc}")

    if not report_path.exists():
        raise HTTPException(status_code=404, detail="Файл отчёта не был создан")

    return FileResponse(
        path=report_path,
        filename=report_path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

# -------------------------------------------------------------------------
# Шлюз интеграции с 1С / ERP / МойСклад (REST API + Webhook)
# -------------------------------------------------------------------------


def verify_integration_api_key(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> str:
    """Проверяет заголовок X-API-Key для внешних учётных систем (1С, ERP)."""
    expected_key = cfg.integration_api_key
    if not expected_key:
        raise HTTPException(
            status_code=503,
            detail="Интеграционный API отключен: в .env не задан INTEGRATION_API_KEY",
        )
    if not x_api_key or not hmac.compare_digest(x_api_key.strip(), expected_key):
        logger.warning("[INTEGRATION] Попытка неавторизованного доступа к ERP API (неверный X-API-Key)")
        raise HTTPException(status_code=401, detail="Недействительный или отсутствующий заголовок X-API-Key")
    return x_api_key


def _send_webhook_sync(url: str, payload: dict[str, Any]) -> tuple[int, str]:
    """Отправляет JSON-пакет во внешний ERP/1С HTTP-сервис."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-API-Key": cfg.integration_api_key,
            "User-Agent": "IIoT-Edge-Gateway/1.1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body[:300]


@app.get("/api/integration/shift-summary", dependencies=[Depends(verify_integration_api_key)])
async def get_integration_shift_summary(
    date: Optional[str] = Query(
        default=None,
        description="Дата смены в формате YYYY-MM-DD (по умолчанию — текущая дата)",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    ),
    shift: Optional[str] = Query(
        default=None,
        description="Фильтр по названию смены (например: Смена 1 (День))",
    ),
) -> dict[str, Any]:
    """Возвращает агрегированную сводку выработки, брака и простоев для 1С / ERP."""
    target_date = date or datetime.now().strftime("%Y-%m-%d")
    erp_data = await asyncio.to_thread(db.get_erp_shift_summary, target_date, shift)

    logger.info(f"[INTEGRATION] Выгрузка сменной сводки в ERP за {target_date} (shift={shift or 'ALL'})")
    return {
        "status": "ok",
        "line_name": cfg.line_name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        **erp_data,
    }


@app.post("/api/integration/push-webhook", dependencies=[Depends(verify_integration_api_key)])
async def push_shift_summary_webhook(
    date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    shift: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Принудительно отправляет сменную сводку на ERP_WEBHOOK_URL из .env."""
    if not cfg.erp_webhook_url:
        raise HTTPException(status_code=400, detail="В .env не задан ERP_WEBHOOK_URL")

    target_date = date or datetime.now().strftime("%Y-%m-%d")
    erp_data = await asyncio.to_thread(db.get_erp_shift_summary, target_date, shift)
    payload = {
        "event": "SHIFT_SUMMARY",
        "line_name": cfg.line_name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        **erp_data,
    }

    try:
        http_status, resp_preview = await asyncio.to_thread(
            _send_webhook_sync, cfg.erp_webhook_url, payload
        )
    except Exception as exc:
        logger.error(f"[INTEGRATION] Ошибка отправки Webhook на {cfg.erp_webhook_url}: {exc}")
        raise HTTPException(status_code=502, detail=f"Ошибка доставки Webhook: {exc}")

    logger.info(f"[INTEGRATION] Webhook успешно доставлен ({http_status}) на {cfg.erp_webhook_url}")
    return {
        "status": "delivered",
        "webhook_url": cfg.erp_webhook_url,
        "remote_http_status": http_status,
        "remote_response_preview": resp_preview,
    }

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("src.web_api:app", host="0.0.0.0", port=8000, reload=False)
