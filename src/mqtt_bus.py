import json
import time
from typing import Any, Callable
import paho.mqtt.client as mqtt
from src.logger import setup_logger

logger = setup_logger(name="MQTT_BUS")


class IndustrialMQTTClient:
    def __init__(
        self,
        client_id: str,
        broker_host: str = "127.0.0.1",
        broker_port: int = 1883,
        base_topic: str = "factory/line1",
    ):
        self.client_id = client_id
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.base_topic = base_topic.rstrip("/")
        self.status_topic = f"{self.base_topic}/status/{client_id}"

        self._on_message_callbacks: list[Callable[[str, dict], None]] = []
        self._subscribed_topics: set[str] = set()

        # Используем API v2 (актуально для paho-mqtt 2.x в Python 3.11+)
        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            clean_session=True,
        )

        # Настройка LWT ("Завещание" при обрыве связи)
        lwt_payload = json.dumps({"status": "offline", "node": client_id})
        self.client.will_set(self.status_topic, payload=lwt_payload, qos=1, retain=True)

        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            logger.info(f"[{self.client_id}] Подключен к MQTT {self.broker_host}:{self.broker_port}")
            online_payload = json.dumps({"status": "online", "node": self.client_id, "ts": time.time()})
            self.client.publish(self.status_topic, online_payload, qos=1, retain=True)

            # Автоматически восстанавливаем подписки после старта или реконнекта
            for topic in self._subscribed_topics:
                self.client.subscribe(topic, qos=1)
                logger.info(f"[{self.client_id}] Активна подписка на топик: {topic}")
        else:
            logger.error(f"[{self.client_id}] Ошибка подключения к MQTT, код: {reason_code}")

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        if reason_code != 0:
            logger.warning(f"[{self.client_id}] Неожиданный разрыв с брокером (код {reason_code}). Автопереподключение...")

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except json.JSONDecodeError:
            payload = {"raw": msg.payload.decode("utf-8", errors="replace")}

        for callback in self._on_message_callbacks:
            try:
                callback(msg.topic, payload)
            except Exception as exc:
                logger.error(f"[{self.client_id}] Ошибка в обработчике сообщения [{msg.topic}]: {exc}", exc_info=True)

    def connect(self):
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(self.broker_host, self.broker_port, keepalive=15)
        self.client.loop_start()

    def publish_json(self, subtopic: str, data: dict[str, Any], qos: int = 0, retain: bool = False):
        topic = f"{self.base_topic}/{subtopic.lstrip('/')}"
        data.setdefault("ts", round(time.time(), 3))
        payload = json.dumps(data, ensure_ascii=False)
        self.client.publish(topic, payload, qos=qos, retain=retain)

    def subscribe(self, subtopic_pattern: str, callback: Callable[[str, dict], None]):
        topic = f"{self.base_topic}/{subtopic_pattern.lstrip('/')}"
        self._on_message_callbacks.append(callback)
        self._subscribed_topics.add(topic)

        if self.client.is_connected():
            self.client.subscribe(topic, qos=1)
            logger.info(f"[{self.client_id}] Подписка на топик: {topic}")

    def stop(self):
        offline_payload = json.dumps({"status": "offline", "node": self.client_id, "ts": time.time()})
        self.client.publish(self.status_topic, offline_payload, qos=1, retain=True)
        self.client.loop_stop()
        self.client.disconnect()
        logger.info(f"[{self.client_id}] Штатное отключение от MQTT")
