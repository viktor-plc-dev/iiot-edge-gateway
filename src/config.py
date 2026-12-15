import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class AppConfig:
    line_name: str
    log_level: str
    plc_mode: str
    plc_host: str
    plc_port: int
    plc_serial_port: str
    plc_baudrate: int
    plc_parity: str
    plc_stopbits: int
    plc_bytesize: int
    plc_slave_id: int
    plc_profile_path: str
    poll_interval_sec: float
    mqtt_broker: str
    mqtt_port: int
    mqtt_base_topic: str
    db_path: str
    tg_bot_token: str
    tg_admin_chat_id: int
    tg_alarm_cooldown_sec: int
    tg_proxy_url: str
    integration_api_key: str
    erp_webhook_url: str


def load_config() -> AppConfig:
    """Читает настройки из .env, приводит к нужным типам и проверяет их."""
    plc_mode = os.getenv("PLC_MODE", "TCP").upper().strip()
    plc_host = os.getenv("PLC_HOST", "127.0.0.1")

    if plc_mode == "TCP" and not os.getenv("PLC_HOST"):
        raise ValueError("Критическая ошибка: для режима TCP в .env не задан PLC_HOST!")

    return AppConfig(
        line_name=os.getenv("LINE_NAME", "Unknown_Line"),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        plc_mode=plc_mode,
        plc_host=plc_host,
        plc_port=int(os.getenv("PLC_PORT", "502")),
        plc_serial_port=os.getenv("PLC_SERIAL_PORT", "COM3").strip(),
        plc_baudrate=int(os.getenv("PLC_BAUDRATE", "9600")),
        plc_parity=os.getenv("PLC_PARITY", "N").upper().strip(),
        plc_stopbits=int(os.getenv("PLC_STOPBITS", "1")),
        plc_bytesize=int(os.getenv("PLC_BYTESIZE", "8")),
        plc_slave_id=int(os.getenv("PLC_SLAVE_ID", "1")),
        plc_profile_path=os.getenv("PLC_PROFILE_PATH", "configs/plc_profile.json").strip(),
        poll_interval_sec=float(os.getenv("POLL_INTERVAL_SEC", "1.0")),
        mqtt_broker=os.getenv("MQTT_BROKER", "127.0.0.1"),
        mqtt_port=int(os.getenv("MQTT_PORT", "1883")),
        mqtt_base_topic=os.getenv("MQTT_BASE_TOPIC", "factory/default"),
        db_path=os.getenv("DB_PATH", "data/factory_line.db"),
        tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
        tg_admin_chat_id=int(os.getenv("TG_ADMIN_CHAT_ID", "0")),
        tg_alarm_cooldown_sec=int(os.getenv("TG_ALARM_COOLDOWN_SEC", "300")),
        tg_proxy_url=os.getenv("TG_PROXY_URL", "").strip(),
        integration_api_key=os.getenv("INTEGRATION_API_KEY", "").strip(),
        erp_webhook_url=os.getenv("ERP_WEBHOOK_URL", "").strip(),
    )
