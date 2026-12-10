import struct
import time
from dataclasses import dataclass
from typing import Optional, Union

import serial
from pymodbus.client import ModbusSerialClient, ModbusTcpClient
from pymodbus.exceptions import ModbusException

from src.logger import setup_logger

logger = setup_logger(name="MODBUS_DRV")

# Карта управляющих регистров ПЛК INVT IVC1L (D10..D13)
REG_HEARTBEAT = 10   # D10: Watchdog счетчик (пишет SCADA, читает ПЛК)
REG_CMD_WORD = 11    # D11: Командное слово (пишет SCADA, ПЛК исполняет и обнуляет)
REG_SPEED_SP = 12    # D12: Уставка скорости 20..180 бут/мин (пишет SCADA, читает ПЛК)
REG_LINE_STATE = 13  # D13: Состояние линии: 0=STOP, 1=RUN, 2=ALARM (пишет ПЛК, читает SCADA)

# Коды команд для D11 (CMD_WORD)
CMD_NONE = 0
CMD_START = 1
CMD_STOP = 2
CMD_RESET_ALARM = 4

# Допустимый диапазон скорости
MIN_SPEED_BPM = 20
MAX_SPEED_BPM = 180

ALARM_BITS: dict[int, str] = {
    0: "Аварийный стоп (E-Stop)",
    1: "Перегрев двигателя конвейера",
    2: "Падение давления в магистрали розлива",
    3: "Затор бутылок на выходе",
    4: "Потеря связи с SCADA (Watchdog Timeout)",
}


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
    """Склеивает два 16-битных регистра обратно в FLOAT32."""
    r0, r1 = (registers[1], registers[0]) if word_swap else (registers[0], registers[1])
    raw_bytes = struct.pack(">HH", r0, r1)
    return round(struct.unpack(">f", raw_bytes)[0], 2)


def registers_to_dint(registers: list[int], word_swap: bool = True) -> int:
    """Склеивает два 16-битных регистра в 32-битное целое DINT."""
    r0, r1 = (registers[1], registers[0]) if word_swap else (registers[0], registers[1])
    raw_bytes = struct.pack(">HH", r0, r1)
    return struct.unpack(">i", raw_bytes)[0]


def decode_alarm_mask(mask: int) -> list[str]:
    """Разбирает 16-битную маску на список активных аварий."""
    alarms = []
    for bit, description in ALARM_BITS.items():
        if mask & (1 << bit):
            alarms.append(description)
    return alarms


class BottlingPLCDriver:
    """Отказоустойчивый Modbus TCP/RTU драйвер линии розлива с проверкой записи."""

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
        self._is_connected = False

        if self.mode == "RTU":
            self.target = f"{serial_port} ({baudrate} 8-{parity}-{stopbits})"
        else:
            self.target = f"{host}:{port}"

        self.client: Union[ModbusTcpClient, ModbusSerialClient] = self._create_client()

    def _create_client(self) -> Union[ModbusTcpClient, ModbusSerialClient]:
        """Создает свежий экземпляр клиента Modbus (критично при переподключении USB-UART в Windows)."""
        if self.mode == "RTU":
            return ModbusSerialClient(
                port=self.serial_port,
                baudrate=self.baudrate,
                parity=self.parity,
                stopbits=self.stopbits,
                bytesize=self.bytesize,
                timeout=self.timeout,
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

            # Глобальный обход ошибки Win32 #31 (SetCommState) на драйвере CH340 в Windows 11
            # Позволяет штатному self.client.connect() корректно инициализировать фреймер pymodbus
            orig_reconfigure = serial.Serial._reconfigure_port
            serial.Serial._reconfigure_port = lambda self_ser: None
            try:
                connected = self.client.connect()
            finally:
                serial.Serial._reconfigure_port = orig_reconfigure

            if connected:
                sock = getattr(self.client, "socket", None)
                if sock is not None:
                    time.sleep(0.15)
                    sock.reset_input_buffer()
                    sock.reset_output_buffer()
                logger.info(f"Связь с ПЛК [RTU] {self.target} установлена.")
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
            logger.info(f"Связь с ПЛК [{self.mode}] {self.target} установлена.")
            self._is_connected = True
        elif not connected:
            if self._is_connected:
                logger.error(f"Потеряна связь с ПЛК [{self.mode}] {self.target}!")
            self._is_connected = False
        return connected

        if self.client.connected:
            return True

        connected = self.client.connect()
        if connected and not self._is_connected:
            logger.info(f"Связь с ПЛК [{self.mode}] {self.target} установлена.")
            self._is_connected = True
        elif not connected:
            if self._is_connected:
                logger.error(f"Потеряна связь с ПЛК [{self.mode}] {self.target}!")
            self._is_connected = False
        return connected

    def read_telemetry(self) -> Optional[LineTelemetry]:
        """Читает блок регистров D0..D13 и возвращает структурированную телеметрию."""
        if not self.connect():
            return None

        try:
            count = 14 if self.mode == "RTU" else 8
            response = self.client.read_holding_registers(
                address=0, count=count, device_id=self.slave_id
            )
            if response.isError():
                logger.warning(f"ПЛК вернул ошибку Modbus при чтении: {response}")
                self.close()
                return None

            regs = response.registers

            if self.mode == "RTU":
                alarm_mask = regs[6]        # D6 <- MOV K4X0 D6 (+ бит 4 Watchdog из ПЛК)
                heartbeat = regs[10]        # D10
                speed_sp = regs[12]         # D12
                line_state = regs[13]       # D13 (0=STOP, 1=RUN, 2=ALARM)

                if alarm_mask != 0:
                    line_state = 2

                return LineTelemetry(
                    status=line_state,
                    speed_bpm=regs[2],
                    temperature_c=registers_to_float(regs[0:2], word_swap=False),
                    pressure_bar=3.5,
                    bottles_count=registers_to_dint(regs[4:6], word_swap=False),
                    alarm_mask=alarm_mask,
                    active_alarms=decode_alarm_mask(alarm_mask),
                    heartbeat=heartbeat,
                    speed_setpoint=speed_sp,
                )

            alarm_mask = regs[7]
            return LineTelemetry(
                status=regs[0],
                speed_bpm=regs[1],
                temperature_c=registers_to_float(regs[2:4], word_swap=False),
                pressure_bar=registers_to_float(regs[4:6], word_swap=False),
                bottles_count=regs[6],
                alarm_mask=alarm_mask,
                active_alarms=decode_alarm_mask(alarm_mask),
            )

        except (ModbusException, OSError) as err:
            logger.error(f"Сбой при чтении данных с ПЛК: {err}")
            self.close()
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

    def send_heartbeat(self, counter: int) -> tuple[bool, str]:
        """Обновляет Watchdog-счетчик в D10 (1..65535)."""
        safe_counter = (counter % 65535) + 1
        return self.write_register_verified(REG_HEARTBEAT, safe_counter, allow_zero_readback=False)

    def send_command_word(self, cmd_code: int) -> tuple[bool, str]:
        """Отправляет команду в D11 (1=START, 2=STOP, 4=RESET_ALARM)."""
        if cmd_code not in (CMD_START, CMD_STOP, CMD_RESET_ALARM):
            return False, f"Неизвестный код команды CMD_WORD: {cmd_code}"
        return self.write_register_verified(REG_CMD_WORD, cmd_code, allow_zero_readback=True)

    def set_speed_setpoint(self, speed_bpm: int) -> tuple[bool, str]:
        """Задает уставку скорости в D12 с проверкой технологических границ 20..180."""
        if not (MIN_SPEED_BPM <= speed_bpm <= MAX_SPEED_BPM):
            return (
                False,
                f"Уставка скорости {speed_bpm} вне допустимого диапазона ({MIN_SPEED_BPM}..{MAX_SPEED_BPM})",
            )
        return self.write_register_verified(REG_SPEED_SP, speed_bpm, allow_zero_readback=False)

    def read_control_registers(self) -> Optional[dict[str, int]]:
        """Читает блок управляющих регистров D10..D13 для диагностики."""
        if not self.connect():
            return None
        try:
            resp = self.client.read_holding_registers(
                address=REG_HEARTBEAT, count=4, device_id=self.slave_id
            )
            if resp.isError():
                logger.warning(f"Ошибка чтения D10..D13: {resp}")
                self.close()
                return None
            r = resp.registers
            return {
                "D10_heartbeat": r[0],
                "D11_cmd_word": r[1],
                "D12_speed_sp": r[2],
                "D13_line_state": r[3],
            }
        except (ModbusException, OSError) as err:
            logger.error(f"Сбой чтения D10..D13: {err}")
            self.close()
            return None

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

