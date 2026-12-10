import json
import time
from datetime import datetime
from typing import Any
from src.logger import setup_logger
from src.mqtt_bus import IndustrialMQTTClient
from src.database import DatabaseManager

logger = setup_logger(name="DB_ARCHIVER")

from src.config import load_config
cfg = load_config()
db = DatabaseManager(cfg.db_path)

ALARM_MAP = {
    0: "Аварийный стоп (Бит 0)",
    1: "Перегрев узла запайки (Бит 1)",
    2: "Затор / обрыв этикетки (Бит 2)",
    3: "Низкое давление воздуха (Бит 3)",
    4: "Потеря связи с SCADA / Watchdog (Бит 4)",
}

current_state = {
    "line_speed": 0.0,
    "temperature": 0.0,
    "bottle_weight": None,
    "defect_count": 0,
    "is_running": True,
}

last_bottles_count: int | None = None

# Кэш метаданных команд для склейки plc/cmd и plc/ack по cmd_id
# Формат: {cmd_id: {"actor": str, "role": str, "params_json": str, "created_at": float}}
pending_commands: dict[str, dict[str, Any]] = {}
CMD_CACHE_TTL_SEC = 300.0


def _cleanup_command_cache() -> None:
    """Удаляет из оперативного кэша старые cmd_id, на которые не пришёл ответ."""
    now = time.time()
    expired_ids = [
        cid for cid, meta in pending_commands.items()
        if (now - meta["created_at"]) > CMD_CACHE_TTL_SEC
    ]
    for cid in expired_ids:
        pending_commands.pop(cid, None)


def get_shift_info() -> tuple[str, str]:
    """Возвращает (дату, название смены): День 08:00-20:00, Ночь 20:00-08:00."""
    now = datetime.now()
    shift_name = "Смена 1 (День)" if 8 <= now.hour < 20 else "Смена 2 (Ночь)"
    return now.strftime("%Y-%m-%d"), shift_name


def _handle_command_request(payload: dict[str, Any]) -> None:
    """Фиксирует отправку команды (plc/cmd) в audit_log и кэширует метаданные."""
    _cleanup_command_cache()

    cmd_id = str(payload.get("cmd_id", "unknown"))
    actor = str(payload.get("actor", "unknown"))
    role = str(payload.get("role", "UNKNOWN"))
    action = str(payload.get("action", "UNKNOWN"))
    params_json = json.dumps(payload.get("params") or {}, ensure_ascii=False)

    pending_commands[cmd_id] = {
        "actor": actor,
        "role": role,
        "params_json": params_json,
        "created_at": time.time(),
    }

    db.log_audit_event(
        cmd_id=cmd_id,
        actor=actor,
        role=role,
        action=action,
        status="SENT",
        params_json=params_json,
        details="Команда опубликована в MQTT (plc/cmd)",
    )
    logger.info(f"[AUDIT:SENT] cmd_id={cmd_id[:8]}... | {actor} ({role}) -> {action} {params_json}")


def _handle_command_ack(payload: dict[str, Any]) -> None:
    """Фиксирует подтверждение/отказ ПЛК (plc/ack) в audit_log со связкой по cmd_id."""
    cmd_id = str(payload.get("cmd_id", "unknown"))
    status = str(payload.get("status", "UNKNOWN"))
    action = str(payload.get("action", "UNKNOWN"))
    readback = payload.get("readback_value")
    error = payload.get("error")

    meta = pending_commands.pop(cmd_id, None)
    actor = meta["actor"] if meta else "unknown"
    role = meta["role"] if meta else "UNKNOWN"
    params_json = meta["params_json"] if meta else "{}"

    if status == "SUCCESS":
        details = f"Подтверждено ПЛК (readback={readback})"
    else:
        details = f"Отказ/ошибка: {error or 'без описания'}"

    db.log_audit_event(
        cmd_id=cmd_id,
        actor=actor,
        role=role,
        action=action,
        status=status,
        params_json=params_json,
        details=details,
    )
    logger.info(f"[AUDIT:{status}] cmd_id={cmd_id[:8]}... | {actor} ({role}) -> {action} | {details}")


def on_mqtt_message(topic: str, payload: dict) -> None:
    global last_bottles_count

    if "/status/" in topic:
        return

    # 0. Журнал аудита команд управления (plc/cmd и plc/ack)
    if topic.endswith("/plc/cmd"):
        _handle_command_request(payload)
        return

    if topic.endswith("/plc/ack"):
        _handle_command_ack(payload)
        return

    # 0.1 Контроль физического канала связи с ПЛК (plc/link)
    if topic.endswith("/plc/link"):
        is_connected = bool(payload.get("plc_connected", False))
        db.handle_alarm_state(
            alarm_code=99,
            alarm_name="[RS-485] Потеря связи с ПЛК INVT IVC1L",
            is_triggered=not is_connected,
        )
        return

    shift_date, shift_name = get_shift_info()

    # 1. Аварии ПЛК-1 (INVT IVC1L) -> журнал alarms (коды 0..4)
    if topic.endswith("/plc/alarms"):
        mask = int(payload.get("alarm_mask", 0))
        for bit, name in ALARM_MAP.items():
            is_triggered = bool(mask & (1 << bit))
            db.handle_alarm_state(
                alarm_code=bit,
                alarm_name=f"[INVT IVC1L] {name}",
                is_triggered=is_triggered,
            )
        return

    # 1.1 Аварии ПЛК-2 (ОВЕН ПЛК110-60) -> журнал alarms со смещением кодов 100+
    if topic.endswith("/plc2/alarms"):
        mask = int(payload.get("alarm_mask", 0))
        for bit, name in ALARM_MAP.items():
            is_triggered = bool(mask & (1 << bit))
            db.handle_alarm_state(
                alarm_code=100 + bit,
                alarm_name=f"[ОВЕН ПЛК110] {name}",
                is_triggered=is_triggered,
            )
        return

    # 2. Весы -> обновление веса и учет брака по недоливу/переливу
    if topic.endswith("/scales/weight"):
        weight = payload.get("weight") or payload.get("weight_g")
        if weight is not None:
            current_state["bottle_weight"] = float(weight)

        if payload.get("is_reject"):
            current_state["defect_count"] += 1
            db.update_shift_stats(shift_date, shift_name, defects_delta=1)
        return

    # 3. Камера ОТК -> учет брака этикетки/крышки
    if topic.endswith("/cv/inspection"):
        if payload.get("is_defect"):
            current_state["defect_count"] += 1
            db.update_shift_stats(shift_date, shift_name, defects_delta=1)
        return

    # 4. Телеметрия ПЛК -> запись среза и подсчет выработки/простоя смены
    if topic.endswith("/plc/telemetry"):
        current_state["line_speed"] = float(payload.get("speed_bpm", 0.0))
        current_state["temperature"] = float(payload.get("temperature_c", 0.0))
        is_running = payload.get("status") in ("RUN", "RUNNING", 1, True)
        current_state["is_running"] = is_running

        downtime_sec = 0.0 if is_running else 1.0

        bottles = int(payload.get("bottles_count", 0))
        delta = 0
        if last_bottles_count is not None:
            delta = bottles - last_bottles_count if bottles >= last_bottles_count else bottles
        last_bottles_count = bottles

        if delta > 0 or downtime_sec > 0:
            db.update_shift_stats(
                shift_date,
                shift_name,
                bottles_delta=max(0, delta),
                downtime_delta=downtime_sec,
            )

        db.insert_telemetry(**current_state)
        logger.info(f"Срез БД | Бутылок: {bottles} | {current_state}")

    # 5. Телеметрия ПЛК-2 (ОВЕН ПЛК110-60)
    if topic.endswith("/plc2/telemetry"):
        logger.info(
            f"[ОВЕН ПЛК110] Скорость={payload.get('speed_bpm')} | "
            f"T={payload.get('temperature_c')}°C | "
            f"P={payload.get('pressure_bar')} бар | "
            f"Бут={payload.get('bottles_count')}"
        )
        return


if __name__ == "__main__":
    mqtt_client = IndustrialMQTTClient(
        client_id="db_archiver",
        broker_host=cfg.mqtt_broker,
        broker_port=cfg.mqtt_port,
        base_topic=cfg.mqtt_base_topic,
        )
    mqtt_client.connect()
    time.sleep(0.5)
    mqtt_client.subscribe("#", on_mqtt_message)

    logger.info("Архиватор БД запущен (ПЛК + Весы + Камера + Audit Log). Нажми Ctrl+C для выхода.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        mqtt_client.stop()
