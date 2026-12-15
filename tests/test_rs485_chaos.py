import threading
from unittest.mock import MagicMock
from src.plc_node import PLCNodeService
from src.plc_profile import AuxDevicesManager, PLCProfile


def _build_chaos_plc_node(aux_devices: list[dict], read_side_effect) -> tuple[PLCNodeService, list[tuple[str, dict]]]:
    """Собирает экземпляр PLCNodeService без реального COM-порта и MQTT-брокера."""
    node = PLCNodeService.__new__(PLCNodeService)
    node.modbus_lock = threading.Lock()
    node.stop_event = threading.Event()
    node.profile = PLCProfile({})
    node.aux_manager = AuxDevicesManager(inter_frame_delay_sec=0.001, devices=aux_devices)

    published_messages: list[tuple[str, dict]] = []
    node.bus = MagicMock()
    node.bus.publish_json.side_effect = lambda topic, payload, **kwargs: published_messages.append((topic, payload))

    node.plc = MagicMock()
    node.plc.read_device_registers.side_effect = read_side_effect

    return node, published_messages


def test_rs485_partial_device_timeout_isolation():
    """
    Chaos-тест: Slave ID=2 отвечает таймаутом (None), но Slave ID=3
    на той же шине RS-485 продолжает штатно опрашиваться и отдавать метрики.
    """
    devices = [
        {
            "device_id": "oven_mv110",
            "name": "ОВЕН МВ110 (Зависший)",
            "slave_id": 2,
            "enabled": True,
            "start_address": 0,
            "register_count": 4,
            "metrics": {"temp_1": {"address": 0, "type": "INT16", "scale": 0.1}},
        },
        {
            "device_id": "power_meter",
            "name": "Электросчётчик (Исправный)",
            "slave_id": 3,
            "enabled": True,
            "start_address": 0,
            "register_count": 2,
            "metrics": {"current_a": {"address": 0, "type": "UINT16", "scale": 0.1, "unit": "А"}},
        },
    ]

    def simulated_rs485_bus(slave_id: int, start_address: int, count: int, function_code: int):
        if slave_id == 2:
            # Имитация таймаута устройства на шине RS-485
            return None
        if slave_id == 3:
            # Исправное устройство возвращает ток 12.5 А (raw = 125)
            return [125, 0]
        return None

    node, published = _build_chaos_plc_node(devices, simulated_rs485_bus)
    node._poll_aux_devices()

    assert len(published) == 1
    topic, payload = published[0]
    assert topic == "plc/aux"

    # Зависшее устройство помечено offline=False без падения цикла
    assert payload["oven_mv110"]["online"] is False
    assert payload["oven_mv110"]["metrics"] == {}

    # Исправное устройство на той же шине успешно прочитано
    assert payload["power_meter"]["online"] is True
    assert payload["power_meter"]["metrics"]["current_a"] == {"value": 12.5, "unit": "А"}


def test_rs485_lock_prevents_bus_collision():
    """Проверяет, что _poll_aux_devices захватывает modbus_lock при обращении к шине."""
    lock_states_during_read: list[bool] = []

    devices = [
        {
            "device_id": "dev_1",
            "slave_id": 2,
            "enabled": True,
            "start_address": 0,
            "register_count": 1,
            "metrics": {"val": {"address": 0, "type": "UINT16"}},
        }
    ]

    def check_lock_side_effect(slave_id: int, start_address: int, count: int, function_code: int):
        lock_states_during_read.append(node.modbus_lock.locked())
        return [42]

    node, _ = _build_chaos_plc_node(devices, check_lock_side_effect)
    node._poll_aux_devices()

    assert lock_states_during_read == [True]
    assert node.modbus_lock.locked() is False
