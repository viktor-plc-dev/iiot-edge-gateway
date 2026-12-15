import time
from dataclasses import dataclass
from typing import Optional, Union

import serial
from pymodbus.client import ModbusSerialClient, ModbusTcpClient
from pymodbus.exceptions import ModbusException

from src.logger import setup_logger
from src.plc_profile import PLCProfile, decode_register_value

logger = setup_logger(name="MODBUS_DRV")


@dataclass
class LineTelemetry:
    status: int
    speed_bpm: int
    temperature_c: float
    pressure_bar: float
    bottles_count: int
    alarm_mask: int
    active_alarms: list[str]
    heartbeat: int = 0
    speed_setpoint: int = 0


def registers_to_float(registers: list[int], word_swap: bool = True) -> float:
    """Обратная совместимость: склеивает два 16-битных регистра в FLOAT32."""
    return float(decode_register_value(registers, 0, "FLOAT32", word_swap=word_swap, round_digits=2))


def registers_to_dint(registers: list[int], word_swap: bool = True) -> int:
    """Обратная совместимость: склеивает два 16-битных регистра в DINT."""
    return int(decode_register_value(registers, 0, "DINT", word_swap=word_swap))


class BottlingPLCDriver:
    """Универсальный отказоустойчивый Modbus TCP/RTU драйвер на базе JSON-профиля."""

    def __init__(
        self,
        mode: str = "TCP",
        host: str = "127.0.0.1",
        port: int = 502,
        serial_port: str = "COM7",
        baudrate: int = 9600,
        parity: str = "N",
        stopbits: int = 1,
        bytesize: int = 8,
        slave_id: int = 1,
        timeout: float = 2.0,
        verify_delay_sec: float = 0.025,
        profile: Optional[PLCProfile] = None,
    ) -> None:
        self.mode = mode.upper()
        self.host = host
        self.port = port
        self.serial_port = serial_port
        self.baudrate = baudrate
        self.parity = parity
        self.stopbits = stopbits
        self.bytesize = bytesize
        self.timeout = timeout
        self.slave_id = slave_id
        self.verify_delay_sec = verify_delay_sec
        self.profile = profile or PLCProfile.from_file("configs/plc_profile.json")
        self._is_connected = False

        if self.mode == "RTU":
            self.target = f"{serial_port} ({baudrate} 8-{parity}-{stopbits})"
        else:
            self.target = f"{host}:{port}"

        self.client: Union[ModbusTcpClient, ModbusSerialClient] = self._create_client()

    def _create_client(self) -> Union[ModbusTcpClient, ModbusSerialClient]:
        """Создает свежий экземпляр клиента Modbus."""
        if self.mode == "RTU":
            return ModbusSerialClient(
                port=self.serial_port,
                baudrate=self.baudrate,
                parity=self.parity,
                stopbits=self.stopbits,
                bytesize=self.bytesize,
                timeout=0.8,
                retries=1,
            )
        return ModbusTcpClient(host=self.host, port=self.port, timeout=self.timeout)

    def connect(self) -> bool:
        """Устанавливает соединение с ПЛК (штатный connect pymodbus с патчем CH340)."""
        if self.mode == "RTU":
            sock = getattr(self.client, "socket", None)
            if self._is_connected and sock is not None and getattr(sock, "is_open", False):
                return True

            self.close()
            self.client = self._create_client()

            orig_reconfigure = serial.Serial._reconfigure_port
            serial.Serial._reconfigure_port = lambda self_ser: None
            try:
                connected = self.client.connect()
            finally:
                serial.Serial._reconfigure_port = orig_reconfigure

            if connected:
                sock = getattr(self.client, "socket", None)
                if sock is not None:
                    time.sleep(0.3)
                    sock.reset_input_buffer()
                    sock.reset_output_buffer()
                logger.info(f"Связь с ПЛК [RTU] {self.target} установлена (профиль: {self.profile.profile_name}).")
                self._is_connected = True
                return True

            if self._is_connected:
                logger.error(f"Потеряна связь с ПЛК [RTU] {self.target}!")
            self._is_connected = False
            return False

        if self.client.connected:
            return True

        connected = self.client.connect()
        if connected and not self._is_connected:
            logger.info(f"Связь с ПЛК [{self.mode}] {self.target} установлена (профиль: {self.profile.profile_name}).")
            self._is_connected = True
        elif not connected:
            if self._is_connected:
                logger.error(f"Потеряна связь с ПЛК [{self.mode}] {self.target}!")
            self._is_connected = False
        return connected

    def read_telemetry(self) -> Optional[LineTelemetry]:
        """Читает блок регистров согласно профилю и возвращает структурированную телеметрию."""
        if not self.connect():
            return None

        try:
            if self.profile.function_code == 4:
                response = self.client.read_input_registers(
                    address=self.profile.start_address,
                    count=self.profile.register_count,
                    device_id=self.slave_id,
                )
            else:
                response = self.client.read_holding_registers(
                    address=self.profile.start_address,
                    count=self.profile.register_count,
                    device_id=self.slave_id,
                )

            if response.isError():
                logger.warning(f"ПЛК вернул ошибку Modbus при чтении: {response}")
                self.close()
                return None

            parsed = self.profile.parse_telemetry_registers(list(response.registers))

            return LineTelemetry(
                status=int(parsed.get("status", 0)),
                speed_bpm=int(parsed.get("speed_bpm", 0)),
                temperature_c=float(parsed.get("temperature_c", 0.0)),
                pressure_bar=float(parsed.get("pressure_bar", 0.0)),
                bottles_count=int(parsed.get("bottles_count", 0)),
                alarm_mask=int(parsed.get("alarm_mask", 0)),
                active_alarms=list(parsed.get("active_alarms", [])),
                heartbeat=int(parsed.get("heartbeat", 0)),
                speed_setpoint=int(parsed.get("speed_setpoint", 0)),
            )

        except (ModbusException, OSError, IndexError, ValueError) as err:
            logger.error(f"Сбой при чтении/парсинге данных с ПЛК: {err}")
            self.close()
            return None

    def read_device_registers(
        self,
        slave_id: int,
        start_address: int,
        count: int,
        function_code: int = 3,
    ) -> Optional[list[int]]:
        """
        Универсальное чтение блока регистров для любого Slave ID на общей шине.
        Не сбрасывает соединение при таймауте отдельного ведомого устройства.
        """
        if not self.connect():
            return None

        try:
            if function_code == 4:
                response = self.client.read_input_registers(
                    address=start_address, count=count, device_id=slave_id
                )
            else:
                response = self.client.read_holding_registers(
                    address=start_address, count=count, device_id=slave_id
                )

            if response.isError():
                logger.warning(f"[Slave ID={slave_id}] Ошибка ответа Modbus: {response}")
                return None

            return list(response.registers)

        except (ModbusException, OSError) as err:
            logger.warning(f"[Slave ID={slave_id}] Таймаут или сбой шины: {err}")
            return None

    def write_register_verified(
        self,
        address: int,
        value: int,
        allow_zero_readback: bool = False,
    ) -> tuple[bool, str]:
        """Запись одного регистра (Modbus 0x06) с контрольным чтением (Write-then-Readback)."""
        if not (0 <= value <= 0xFFFF):
            return False, f"Значение {value} выходит за пределы UINT16 (0..65535)"

        if not self.connect():
            return False, f"Нет связи с ПЛК ({self.target})"

        try:
            write_resp = self.client.write_register(
                address=address, value=value, device_id=self.slave_id
            )
            if write_resp.isError():
                msg = f"Ошибка Modbus 0x06 при записи D{address}={value}: {write_resp}"
                logger.error(msg)
                self.close()
                return False, msg

            time.sleep(self.verify_delay_sec)

            read_resp = self.client.read_holding_registers(
                address=address, count=1, device_id=self.slave_id
            )
            if read_resp.isError():
                msg = f"Ошибка контрольного чтения D{address} после записи: {read_resp}"
                logger.error(msg)
                self.close()
                return False, msg

            actual = read_resp.registers[0]
            if actual == value or (allow_zero_readback and actual == 0):
                logger.debug(f"Write-then-Readback OK: D{address} <- {value} (прочитано {actual})")
                return True, f"D{address} подтвержден (записано={value}, в ПЛК={actual})"

            msg = f"Несовпадение Write-then-Readback для D{address}: ожидалось {value}, прочитано {actual}"
            logger.warning(msg)
            return False, msg

        except (ModbusException, OSError) as err:
            msg = f"Исключение шины при записи D{address}={value}: {err}"
            logger.error(msg)
            self.close()
            return False, msg

    def send_heartbeat(self, counter: int) -> tuple[bool, str]:
        """Обновляет Watchdog-счетчик по адресу из профиля."""
        hb_cfg = self.profile.get_control_register("heartbeat")
        safe_counter = (counter % 65535) + 1
        return self.write_register_verified(
            address=int(hb_cfg["address"]),
            value=safe_counter,
            allow_zero_readback=bool(hb_cfg.get("allow_zero_readback", False)),
        )

    def send_command_word(self, cmd_code: int) -> tuple[bool, str]:
        """Отправляет командное слово по адресу из профиля."""
        cmd_cfg = self.profile.get_control_register("command_word")
        allowed_codes = set(cmd_cfg.get("commands", {}).values())
        if allowed_codes and cmd_code not in allowed_codes:
            return False, f"Неизвестный код команды CMD_WORD: {cmd_code} (допустимы: {allowed_codes})"
        return self.write_register_verified(
            address=int(cmd_cfg["address"]),
            value=cmd_code,
            allow_zero_readback=bool(cmd_cfg.get("allow_zero_readback", True)),
        )

    def set_speed_setpoint(self, speed_bpm: int) -> tuple[bool, str]:
        """Задает уставку скорости с проверкой границ из профиля."""
        sp_cfg = self.profile.get_control_register("speed_setpoint")
        min_sp = int(sp_cfg.get("min", 20))
        max_sp = int(sp_cfg.get("max", 180))
        if not (min_sp <= speed_bpm <= max_sp):
            return (
                False,
                f"Уставка скорости {speed_bpm} вне допустимого диапазона ({min_sp}..{max_sp})",
            )
        return self.write_register_verified(
            address=int(sp_cfg["address"]),
            value=speed_bpm,
            allow_zero_readback=bool(sp_cfg.get("allow_zero_readback", False)),
        )

    def write_registers_verified(
        self,
        address: int,
        values: list[int],
    ) -> tuple[bool, str]:
        """Пакетная запись регистров (Modbus 0x10) с контрольным чтением (Write-then-Readback)."""
        if not values:
            return False, "Пустой список значений для записи"

        for val in values:
            if not (0 <= val <= 0xFFFF):
                return False, f"Значение {val} выходит за пределы UINT16 (0..65535)"

        if not self.connect():
            return False, f"Нет связи с ПЛК ({self.target})"

        try:
            write_resp = self.client.write_registers(
                address=address, values=values, device_id=self.slave_id
            )
            if write_resp.isError():
                msg = f"Ошибка Modbus 0x10 при записи D{address}..D{address + len(values) - 1}: {write_resp}"
                logger.error(msg)
                self.close()
                return False, msg

            time.sleep(self.verify_delay_sec)

            read_resp = self.client.read_holding_registers(
                address=address, count=len(values), device_id=self.slave_id
            )
            if read_resp.isError():
                msg = f"Ошибка контрольного чтения D{address}..D{address + len(values) - 1}: {read_resp}"
                logger.error(msg)
                self.close()
                return False, msg

            actual = list(read_resp.registers)
            if actual == values:
                logger.debug(f"Write-then-Readback 0x10 OK: D{address}..D{address + len(values) - 1} = {actual}")
                return True, f"Блок D{address}..D{address + len(values) - 1} подтвержден: {actual}"

            msg = f"Несовпадение Write-then-Readback 0x10 в D{address}: ожидалось {values}, прочитано {actual}"
            logger.warning(msg)
            return False, msg

        except (ModbusException, OSError) as err:
            msg = f"Исключение шины при пакетной записи D{address}: {err}"
            logger.error(msg)
            self.close()
            return False, msg

    def close(self) -> None:
        """Корректно закрывает соединение и сбрасывает дескриптор."""
        was_connected = self._is_connected
        try:
            sock = getattr(self.client, "socket", None)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                self.client.socket = None
            self.client.close()
        except Exception:
            pass
        self._is_connected = False
        if was_connected:
            logger.info("Соединение с ПЛК закрыто.")
