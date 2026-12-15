import threading
from src.plc_profile import PLCProfile
from dataclasses import asdict
from typing import Any
import time
from src.plc_profile import AuxDevicesManager, PLCProfile

from src.command_contract import (
    ACTION_TO_CMD_CODE,
    TOPIC_PLC_ACK,
    TOPIC_PLC_CMD,
    CommandAck,
    CommandRequest,
)
from src.config import load_config
from src.logger import setup_logger
from src.modbus_driver import BottlingPLCDriver
from src.mqtt_bus import IndustrialMQTTClient

logger = setup_logger(name="PLC_NODE")

HEARTBEAT_INTERVAL_SEC = 1.0


class PLCNodeService:
    """Потокобезопасный узел сопряжения ПЛК INVT IVC1L с шиной MQTT."""

    def __init__(self) -> None:
        self.config = load_config()
        self.modbus_lock = threading.Lock()
        self.stop_event = threading.Event()

        self.profile = PLCProfile.from_file(self.config.plc_profile_path)
        self.aux_manager = AuxDevicesManager.from_file("configs/aux_devices.json")
        if self.aux_manager.devices:
            names = [f"{d['name']} (ID={d['slave_id']})" for d in self.aux_manager.devices]
            logger.info(f"На шине настроены доп. устройства: {', '.join(names)}")

        self.plc = BottlingPLCDriver(
            mode=self.config.plc_mode,
            host=self.config.plc_host,
            port=self.config.plc_port,
            serial_port=self.config.plc_serial_port,
            baudrate=self.config.plc_baudrate,
            parity=self.config.plc_parity,
            stopbits=self.config.plc_stopbits,
            bytesize=self.config.plc_bytesize,
            slave_id=self.config.plc_slave_id,
            profile=self.profile,
        )
        self.bus = IndustrialMQTTClient(
            client_id="plc_line1_driver",
            broker_host=self.config.mqtt_broker,
            broker_port=self.config.mqtt_port,
            base_topic=self.config.mqtt_base_topic,
        )

        self._heartbeat_counter: int = 0
        self._last_alarm_mask: int | None = None
        self._last_link_state: bool | None = None

        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="PLC-Heartbeat-Thread",
            daemon=True,
        )

    def _publish_ack(self, ack: CommandAck) -> None:
        """Публикует подтверждение выполнения команды в plc/ack (QoS 1, retain=False)."""
        self.bus.publish_json(TOPIC_PLC_ACK, ack.to_dict(), qos=1, retain=False)
        logger.info(
            f"[ACK] cmd_id={ack.cmd_id} | action={ack.action} | "
            f"status={ack.status} | readback={ack.readback_value} | err={ack.error}"
        )

    def _on_mqtt_command(self, topic: str, payload: dict[str, Any]) -> None:
        """Обработчик входящих команд из топика factory/line1/plc/cmd."""
        # 1. Десериализация CommandRequest
        try:
            cmd = CommandRequest.from_dict(payload)
        except (KeyError, ValueError, TypeError) as err:
            raw_id = str(payload.get("cmd_id", "unknown"))
            raw_action = str(payload.get("action", "UNKNOWN"))
            self._publish_ack(
                CommandAck(
                    cmd_id=raw_id,
                    status="REJECTED",
                    action=raw_action,
                    error=f"Некорректный формат пакета команды: {err}",
                )
            )
            return

        logger.info(
            f"[CMD] Получена команда cmd_id={cmd.cmd_id} от {cmd.actor} ({cmd.role}): "
            f"{cmd.action} {cmd.params}"
        )

        # 2. Проверка TTL и технологических границ параметров
        is_valid, status_code, error_msg = cmd.validate()
        if not is_valid:
            self._publish_ack(
                CommandAck(
                    cmd_id=cmd.cmd_id,
                    status=status_code,
                    action=cmd.action,
                    error=error_msg,
                )
            )
            return

        # 3. Потокобезопасная запись в регистры ПЛК по шине Modbus
        try:
            with self.modbus_lock:
                if cmd.action == "SET_SPEED":
                    target_speed = int(cmd.params["speed_bpm"])
                    ok, msg = self.plc.set_speed_setpoint(target_speed)
                    readback = target_speed if ok else None
                else:
                    cmd_code = ACTION_TO_CMD_CODE[cmd.action]
                    ok, msg = self.plc.send_command_word(cmd_code)
                    readback = cmd_code if ok else None

            if ok:
                self._publish_ack(
                    CommandAck(
                        cmd_id=cmd.cmd_id,
                        status="SUCCESS",
                        action=cmd.action,
                        readback_value=readback,
                    )
                )
            else:
                self._publish_ack(
                    CommandAck(
                        cmd_id=cmd.cmd_id,
                        status="PLC_ERROR",
                        action=cmd.action,
                        error=msg,
                    )
                )
        except Exception as exc:
            logger.error(f"Непредвиденная ошибка при исполнении {cmd.cmd_id}: {exc}", exc_info=True)
            self._publish_ack(
                CommandAck(
                    cmd_id=cmd.cmd_id,
                    status="PLC_ERROR",
                    action=cmd.action,
                    error=str(exc),
                )
            )

    def _heartbeat_loop(self) -> None:
        """Фоновый поток обновления Watchdog-счетчика D10 (каждую 1.0 сек)."""
        logger.info(f"Запущен поток Heartbeat (интервал {HEARTBEAT_INTERVAL_SEC} сек).")
        while not self.stop_event.is_set():
            try:
                with self.modbus_lock:
                    ok, err_msg = self.plc.send_heartbeat(self._heartbeat_counter)
                if ok:
                    self._heartbeat_counter = (self._heartbeat_counter + 1) % 65535
                else:
                    logger.warning(f"Сбой отправки Heartbeat (D10): {err_msg}")
            except Exception as exc:
                logger.error(f"Исключение в потоке Heartbeat: {exc}")

            self.stop_event.wait(HEARTBEAT_INTERVAL_SEC)

    def _poll_telemetry_once(self) -> None:
        """Опрос регистров D0..D13 и публикация телеметрии/аварий в MQTT."""
        with self.modbus_lock:
            telemetry = self.plc.read_telemetry()

        if telemetry is not None:
            if self._last_link_state is not True:
                self.bus.publish_json("plc/link", {"plc_connected": True}, qos=1, retain=True)
                self._last_link_state = True

            data = asdict(telemetry)

            # 1. Общая телеметрия (быстрый поток, QoS 0)
            self.bus.publish_json("plc/telemetry", data, qos=0, retain=False)
            logger.info(
                f"[INVT IVC1L] State={telemetry.status} | Бут={telemetry.bottles_count} | "
                f"Spd={telemetry.speed_bpm}/{telemetry.speed_setpoint} | "
                f"T={telemetry.temperature_c}°C | HB={telemetry.heartbeat} | "
                f"Alarms={telemetry.alarm_mask}"
            )

            # 2. Аварии публикуем ТОЛЬКО при изменении маски (QoS 1, retain=True)
            if telemetry.alarm_mask != self._last_alarm_mask:
                alarm_payload = {
                    "alarm_mask": telemetry.alarm_mask,
                    "active_alarms": telemetry.active_alarms,
                    "is_alarm": telemetry.alarm_mask > 0,
                }
                self.bus.publish_json("plc/alarms", alarm_payload, qos=1, retain=True)
                self._last_alarm_mask = telemetry.alarm_mask
                logger.warning(f"Изменение статуса аварий ПЛК: {alarm_payload}")
        else:
            if self._last_link_state is not False:
                self.bus.publish_json("plc/link", {"plc_connected": False}, qos=1, retain=True)
                self._last_link_state = False

    def _poll_aux_devices(self) -> None:
        """Последовательно опрашивает дополнительные Slave ID на общей шине через единый Lock."""
        if not self.aux_manager.devices:
            return

        aux_snapshot: dict[str, Any] = {}

        for dev in self.aux_manager.devices:
            # Межкадровая пауза RS-485 перед запросом к следующему устройству
            time.sleep(self.aux_manager.inter_frame_delay_sec)

            dev_id = str(dev["device_id"])
            slave_id = int(dev["slave_id"])
            start_addr = int(dev.get("start_address", 0))
            reg_count = int(dev.get("register_count", 8))
            func_code = int(dev.get("function_code", 3))

            with self.modbus_lock:
                regs = self.plc.read_device_registers(
                    slave_id=slave_id,
                    start_address=start_addr,
                    count=reg_count,
                    function_code=func_code,
                )

            if regs is not None:
                metrics = self.aux_manager.parse_device_registers(dev, regs)
                aux_snapshot[dev_id] = {
                    "name": dev.get("name", dev_id),
                    "slave_id": slave_id,
                    "online": True,
                    "metrics": metrics,
                }
                logger.info(f"[{dev.get('name', dev_id)} | ID={slave_id}] OK: {metrics}")
            else:
                aux_snapshot[dev_id] = {
                    "name": dev.get("name", dev_id),
                    "slave_id": slave_id,
                    "online": False,
                    "metrics": {},
                }

        self.bus.publish_json("plc/aux", aux_snapshot, qos=0, retain=True)

    def run(self) -> None:
        """Запускает MQTT-подписки, поток Heartbeat и основной цикл опроса ПЛК."""
        self.bus.subscribe(TOPIC_PLC_CMD, self._on_mqtt_command)
        self.bus.connect()
        self._hb_thread.start()

        try:
            while not self.stop_event.is_set():
                self._poll_telemetry_once()
                self._poll_aux_devices()
                self.stop_event.wait(self.config.poll_interval_sec)
        except KeyboardInterrupt:
            logger.info("Получен сигнал остановки узла ПЛК (Ctrl+C)...")
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """Корректно останавливает потоки и закрывает соединения."""
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        self._hb_thread.join(timeout=2.0)

        with self.modbus_lock:
            self.plc.close()
        self.bus.stop()
        logger.info("Узел ПЛК остановлен.")


def main() -> None:
    service = PLCNodeService()
    service.run()


if __name__ == "__main__":
    main()
