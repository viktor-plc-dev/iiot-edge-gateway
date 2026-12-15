import json
import struct
import pytest
from pathlib import Path
from src.plc_profile import AuxDevicesManager, PLCProfile, decode_register_value


def _float_to_regs(value: float, word_swap: bool = False) -> list[int]:
    raw = struct.pack(">f", value)
    r0, r1 = struct.unpack(">HH", raw)
    return [r1, r0] if word_swap else [r0, r1]


def _dint_to_regs(value: int, word_swap: bool = False) -> list[int]:
    raw = struct.pack(">i", value)
    r0, r1 = struct.unpack(">HH", raw)
    return [r1, r0] if word_swap else [r0, r1]


def test_decode_all_data_types_and_scaling():
    # 1. UINT16 + scale
    assert decode_register_value([245], 0, "UINT16", scale=0.1, round_digits=1) == 24.5

    # 2. INT16 отрицательное значение (-150 -> -15.0)
    neg_raw = struct.unpack(">H", struct.pack(">h", -150))[0]
    assert decode_register_value([neg_raw], 0, "INT16", scale=0.1, round_digits=1) == -15.0

    # 3. FLOAT32 стандартный и с word_swap
    regs_std = _float_to_regs(50.25, word_swap=False)
    assert decode_register_value(regs_std, 0, "FLOAT32", word_swap=False) == 50.25

    regs_swap = _float_to_regs(380.4, word_swap=True)
    assert decode_register_value(regs_swap, 0, "FLOAT32", word_swap=True) == 380.4

    # 4. DINT (32-битное знаковое целое)
    dint_regs = _dint_to_regs(125_400, word_swap=False)
    assert decode_register_value(dint_regs, 0, "DINT") == 125_400


def test_decode_unsupported_type_raises():
    with pytest.raises(ValueError, match="Неподдерживаемый тип данных"):
        decode_register_value([10], 0, "STRING64")


def test_plc_profile_parsing_and_forced_alarm_state(tmp_path: Path):
    profile_data = {
        "profile_name": "Test_INVT_IVC1L",
        "polling": {
            "function_code": 3,
            "start_address": 0,
            "register_count": 6,
            "word_swap": False,
        },
        "telemetry_map": {
            "status": {"address": 0, "type": "UINT16"},
            "speed_bpm": {"address": 1, "type": "UINT16"},
            "temperature_c": {"address": 2, "type": "INT16", "scale": 0.1, "round": 1},
            "bottles_count": {"address": 3, "type": "DINT"},
            "alarm_mask": {"address": 5, "type": "UINT16"},
        },
        "alarms": {
            "force_alarm_state_on_nonzero": True,
            "alarm_state_code": 2,
            "bits": {
                "0": "Перегрев запайщика",
                "2": "Обрыв этикетки",
            },
        },
    }
    cfg_file = tmp_path / "plc_test.json"
    cfg_file.write_text(json.dumps(profile_data, ensure_ascii=False), encoding="utf-8")

    profile = PLCProfile.from_file(cfg_file)
    dint_r0, dint_r1 = _dint_to_regs(45000)

    # Случай 1: штатная работа (alarm_mask = 0)
    regs_normal = [1, 120, 238, dint_r0, dint_r1, 0]
    parsed_ok = profile.parse_telemetry_registers(regs_normal)
    assert parsed_ok["status"] == 1
    assert parsed_ok["speed_bpm"] == 120
    assert parsed_ok["temperature_c"] == 23.8
    assert parsed_ok["bottles_count"] == 45000
    assert parsed_ok["active_alarms"] == []

    # Случай 2: сработали биты 0 и 2 (mask = 1 + 4 = 5) -> статус принудительно становится 2 (ALARM)
    regs_alarm = [1, 120, 295, dint_r0, dint_r1, 5]
    parsed_err = profile.parse_telemetry_registers(regs_alarm)
    assert parsed_err["status"] == 2
    assert parsed_err["active_alarms"] == ["Перегрев запайщика", "Обрыв этикетки"]


def test_plc_profile_out_of_bounds_register():
    profile = PLCProfile({
        "polling": {"start_address": 0, "register_count": 2},
        "telemetry_map": {"bad_field": {"address": 10, "type": "UINT16"}},
    })
    with pytest.raises(IndexError, match="выходит за границы"):
        profile.parse_telemetry_registers([1, 2])


def test_aux_devices_manager_parsing():
    mgr = AuxDevicesManager(
        inter_frame_delay_sec=0.01,
        devices=[
            {
                "device_id": "meter_1",
                "name": "Счётчик Меркурий",
                "slave_id": 2,
                "enabled": True,
                "start_address": 0,
                "metrics": {
                    "voltage_l1": {"address": 0, "type": "FLOAT32", "unit": "В"},
                    "power_kw": {"address": 2, "type": "UINT16", "scale": 0.01, "round": 2, "unit": "кВт"},
                },
            },
            {
                "device_id": "disabled_dev",
                "slave_id": 9,
                "enabled": False,
            },
        ],
    )
    assert len(mgr.devices) == 1
    v0, v1 = _float_to_regs(231.5)
    parsed = mgr.parse_device_registers(mgr.devices[0], [v0, v1, 1450])
    assert parsed["voltage_l1"] == {"value": 231.5, "unit": "В"}
    assert parsed["power_kw"] == {"value": 14.5, "unit": "кВт"}
