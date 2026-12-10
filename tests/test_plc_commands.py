import json
import time
import uuid
import paho.mqtt.client as mqtt

from src.command_contract import TOPIC_PLC_ACK, TOPIC_PLC_CMD, CommandRequest

BASE_TOPIC = "factory/line1"
FULL_CMD_TOPIC = f"{BASE_TOPIC}/{TOPIC_PLC_CMD}"
FULL_ACK_TOPIC = f"{BASE_TOPIC}/{TOPIC_PLC_ACK}"


def on_connect(client, userdata, flags, reason_code, properties):
    print(f"[TEST] Подключено к брокеру (rc={reason_code}). Подписка на {FULL_ACK_TOPIC}")
    client.subscribe(FULL_ACK_TOPIC, qos=1)


def on_message(client, userdata, msg):
    payload = json.loads(msg.payload.decode("utf-8"))
    print(
        f"  <-- [ACK] cmd_id={payload.get('cmd_id')[:8]}... | "
        f"action={payload.get('action')} | status={payload.get('status')} | "
        f"readback={payload.get('readback_value')} | error={payload.get('error')}"
    )


def send_cmd(client: mqtt.Client, req: CommandRequest) -> None:
    print(f"\n--> [CMD] Отправка {req.action} params={req.params} (id={req.cmd_id[:8]}...)")
    client.publish(FULL_CMD_TOPIC, json.dumps(req.to_dict()), qos=1, retain=False)
    time.sleep(1.2)


def main() -> None:
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="test_cmd_sender",
    )
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect("127.0.0.1", 1883, keepalive=15)
    client.loop_start()
    time.sleep(0.5)

    # 1. Валидная уставка скорости (150 бут/мин)
    send_cmd(
        client,
        CommandRequest(actor="admin", role="ADMIN", action="SET_SPEED", params={"speed_bpm": 150}),
    )

    # 2. Невалидная скорость (вне диапазона 20..180)
    send_cmd(
        client,
        CommandRequest(actor="admin", role="ADMIN", action="SET_SPEED", params={"speed_bpm": 999}),
    )

    # 3. Пуск линии (D11 = 1)
    send_cmd(
        client,
        CommandRequest(actor="operator1", role="OPERATOR", action="LINE_START"),
    )
    time.sleep(2.0)  # Даем линии поработать пару секунд

    # 4. Останов линии (D11 = 2)
    send_cmd(
        client,
        CommandRequest(actor="operator1", role="OPERATOR", action="LINE_STOP"),
    )

    # 5. Сброс аварии (D11 = 4)
    send_cmd(
        client,
        CommandRequest(actor="operator1", role="OPERATOR", action="RESET_ALARM"),
    )

    # 6. Просроченная команда (Replay / TTL > 5 сек)
    expired_req = CommandRequest(
        actor="hacker",
        role="OPERATOR",
        action="LINE_START",
        ts=time.time() - 10.0,
    )
    send_cmd(client, expired_req)

    time.sleep(1.0)
    client.loop_stop()
    client.disconnect()
    print("\n[TEST] Тестирование завершено.")


if __name__ == "__main__":
    main()
