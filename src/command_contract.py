import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

# Контракт MQTT-топиков управления
TOPIC_PLC_CMD = "plc/cmd"
TOPIC_PLC_ACK = "plc/ack"

# Разрешённые действия и их коды для ПЛК
ALLOWED_ACTIONS = {"LINE_START", "LINE_STOP", "RESET_ALARM", "SET_SPEED"}

ACTION_TO_CMD_CODE: dict[str, int] = {
    "LINE_START": 1,
    "LINE_STOP": 2,
    "RESET_ALARM": 4,
}

DEFAULT_TTL_SEC = 5.0
MIN_SPEED_BPM = 20
MAX_SPEED_BPM = 180


@dataclass
class CommandRequest:
    """Контракт запроса на управление оборудованием (публикуется в plc/cmd с retain=False)."""
    actor: str
    role: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    cmd_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    ts: float = field(default_factory=time.time)
    ttl_sec: float = DEFAULT_TTL_SEC

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CommandRequest":
        return cls(
            cmd_id=str(data["cmd_id"]),
            ts=float(data["ts"]),
            ttl_sec=float(data.get("ttl_sec", DEFAULT_TTL_SEC)),
            actor=str(data["actor"]),
            role=str(data["role"]),
            action=str(data["action"]).upper(),
            params=dict(data.get("params") or {}),
        )

    def validate(self, now_ts: Optional[float] = None) -> tuple[bool, str, str]:
        """
        Проверяет актуальность и корректность команды.
        Возвращает: (валидна_ли, код_статуса, описание_ошибки).
        """
        current = now_ts if now_ts is not None else time.time()

        # 1. Защита от устаревших команд (Replay / задержка брокера)
        age = current - self.ts
        if age > self.ttl_sec:
            return False, "EXPIRED", f"Команда устарела ({age:.1f} сек > TTL {self.ttl_sec} сек)"

        if age < -5.0:
            return False, "REJECTED", "Некорректная метка времени (из будущего)"

        # 2. Проверка разрешённого действия
        if self.action not in ALLOWED_ACTIONS:
            return False, "REJECTED", f"Неизвестное действие: {self.action}"

        # 3. Валидация параметров для уставки скорости
        if self.action == "SET_SPEED":
            raw_speed = self.params.get("speed_bpm")
            if raw_speed is None or not isinstance(raw_speed, (int, float)):
                return False, "REJECTED", "Не указан числовой параметр speed_bpm"
            speed = int(raw_speed)
            if not (MIN_SPEED_BPM <= speed <= MAX_SPEED_BPM):
                return False, "REJECTED", f"Скорость {speed} вне границ [{MIN_SPEED_BPM}..{MAX_SPEED_BPM}]"

        return True, "VALID", ""


@dataclass
class CommandAck:
    """Контракт подтверждения выполнения команды (публикуется в plc/ack с retain=False)."""
    cmd_id: str
    status: str  # SUCCESS | REJECTED | EXPIRED | PLC_ERROR
    action: str
    readback_value: Optional[int] = None
    error: Optional[str] = None
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
