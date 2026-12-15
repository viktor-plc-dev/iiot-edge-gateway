import json
import struct
from pathlib import Path
from typing import Any


def decode_register_value(
    registers: list[int],
    offset: int,
    data_type: str,
    word_swap: bool = False,
    scale: float = 1.0,
    round_digits: int | None = None,
) -> int | float:
    """Извлекает и декодирует значение нужного типа из массива 16-битных регистров."""
    dtype = data_type.upper()

    if dtype == "UINT16":
        val: int | float = registers[offset]
    elif dtype == "INT16":
        raw_bytes = struct.pack(">H", registers[offset])
        val = struct.unpack(">h", raw_bytes)[0]
    elif dtype == "FLOAT32":
        r0, r1 = (
            (registers[offset + 1], registers[offset])
            if word_swap
            else (registers[offset], registers[offset + 1])
        )
        raw_bytes = struct.pack(">HH", r0, r1)
        val = struct.unpack(">f", raw_bytes)[0]
    elif dtype == "DINT":
        r0, r1 = (
            (registers[offset + 1], registers[offset])
            if word_swap
            else (registers[offset], registers[offset + 1])
        )
        raw_bytes = struct.pack(">HH", r0, r1)
        val = struct.unpack(">i", raw_bytes)[0]
    elif dtype == "UDINT":
        r0, r1 = (
            (registers[offset + 1], registers[offset])
            if word_swap
            else (registers[offset], registers[offset + 1])
        )
        raw_bytes = struct.pack(">HH", r0, r1)
        val = struct.unpack(">I", raw_bytes)[0]
    else:
        raise ValueError(f"Неподдерживаемый тип данных регистра: {data_type}")

    if scale != 1.0:
        val = val * scale

    if round_digits is not None and isinstance(val, float):
        val = round(val, round_digits)
    elif dtype == "FLOAT32" and round_digits is None:
        val = round(float(val), 2)

    return val


class PLCProfile:
    """Модель конфигурации карты регистров и правил ПЛК."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.raw = data
        self.profile_name: str = data.get("profile_name", "Generic_PLC")

        polling = data.get("polling", {})
        self.function_code: int = int(polling.get("function_code", 3))
        self.start_address: int = int(polling.get("start_address", 0))
        self.register_count: int = int(polling.get("register_count", 14))
        self.global_word_swap: bool = bool(polling.get("word_swap", False))

        self.telemetry_map: dict[str, dict[str, Any]] = data.get("telemetry_map", {})
        self.control_registers: dict[str, dict[str, Any]] = data.get("control_registers", {})

        alarms_cfg = data.get("alarms", {})
        self.force_alarm_state: bool = bool(alarms_cfg.get("force_alarm_state_on_nonzero", True))
        self.alarm_state_code: int = int(alarms_cfg.get("alarm_state_code", 2))
        self.alarm_bits: dict[int, str] = {
            int(bit): str(desc) for bit, desc in alarms_cfg.get("bits", {}).items()
        }

    @classmethod
    def from_file(cls, path: str | Path) -> "PLCProfile":
        file_path = Path(path)
        if not file_path.exists():
            raise FileNotFoundError(f"Файл профиля ПЛК не найден: {file_path.resolve()}")
        with file_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return cls(data)

    def decode_alarms(self, mask: int) -> list[str]:
        """Разбирает битовую маску аварий согласно профилю."""
        return [desc for bit, desc in self.alarm_bits.items() if mask & (1 << bit)]

    def parse_telemetry_registers(self, registers: list[int]) -> dict[str, Any]:
        """Преобразует сырой блок регистров в словарь полей телеметрии."""
        result: dict[str, Any] = {}

        for field_name, cfg in self.telemetry_map.items():
            if "address" not in cfg:
                result[field_name] = cfg.get("default", 0)
                continue

            addr = int(cfg["address"])
            offset = addr - self.start_address
            if offset < 0 or offset >= len(registers):
                raise IndexError(
                    f"Адрес D{addr} для поля '{field_name}' выходит за границы "
                    f"прочитанного блока D{self.start_address}..D{self.start_address + len(registers) - 1}"
                )

            dtype = str(cfg.get("type", "UINT16"))
            word_swap = bool(cfg.get("word_swap", self.global_word_swap))
            scale = float(cfg.get("scale", 1.0))
            round_digits = cfg.get("round")

            val = decode_register_value(
                registers=registers,
                offset=offset,
                data_type=dtype,
                word_swap=word_swap,
                scale=scale,
                round_digits=int(round_digits) if round_digits is not None else None,
            )

            # Приводим целочисленные поля без дробного масштаба к int
            if dtype in ("UINT16", "INT16", "DINT", "UDINT") and scale == 1.0:
                val = int(val)

            result[field_name] = val

        # Обработка аварий и принудительного статуса ALARM
        alarm_mask = int(result.get("alarm_mask", 0))
        result["alarm_mask"] = alarm_mask
        result["active_alarms"] = self.decode_alarms(alarm_mask)

        if self.force_alarm_state and alarm_mask != 0:
            result["status"] = self.alarm_state_code

        return result

    def get_control_register(self, name: str) -> dict[str, Any]:
        if name not in self.control_registers:
            raise KeyError(f"Управляющий регистр '{name}' не описан в профиле {self.profile_name}")
        return self.control_registers[name]

class AuxDevicesManager:
    """Управляет конфигурацией и декодированием дополнительных устройств на шине RS-485."""

    def __init__(self, inter_frame_delay_sec: float, devices: list[dict[str, Any]]) -> None:
        self.inter_frame_delay_sec = inter_frame_delay_sec
        self.devices = [d for d in devices if d.get("enabled", True)]

    @classmethod
    def from_file(cls, path: str | Path) -> "AuxDevicesManager":
        file_path = Path(path)
        if not file_path.exists():
            return cls(inter_frame_delay_sec=0.035, devices=[])
        with file_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return cls(
            inter_frame_delay_sec=float(data.get("inter_frame_delay_sec", 0.035)),
            devices=list(data.get("devices", [])),
        )

    def parse_device_registers(self, device_cfg: dict[str, Any], registers: list[int]) -> dict[str, Any]:
        start_addr = int(device_cfg.get("start_address", 0))
        global_swap = bool(device_cfg.get("word_swap", False))
        parsed_metrics: dict[str, Any] = {}

        for metric_name, m_cfg in device_cfg.get("metrics", {}).items():
            addr = int(m_cfg["address"])
            offset = addr - start_addr
            if offset < 0 or offset >= len(registers):
                continue

            dtype = str(m_cfg.get("type", "UINT16"))
            word_swap = bool(m_cfg.get("word_swap", global_swap))
            scale = float(m_cfg.get("scale", 1.0))
            round_digits = m_cfg.get("round")

            val = decode_register_value(
                registers=registers,
                offset=offset,
                data_type=dtype,
                word_swap=word_swap,
                scale=scale,
                round_digits=int(round_digits) if round_digits is not None else None,
            )
            if dtype in ("UINT16", "INT16", "DINT", "UDINT") and scale == 1.0:
                val = int(val)

            parsed_metrics[metric_name] = {
                "value": val,
                "unit": m_cfg.get("unit", ""),
            }

        return parsed_metrics
