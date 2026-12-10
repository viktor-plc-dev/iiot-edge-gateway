import asyncio
import time
from datetime import datetime
from typing import Any, Dict

from aiogram.types import Message, FSInputFile
from report_generator import generate_shift_report
from aiogram import Bot, Dispatcher, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command

from src.config import load_config
from src.database import DatabaseManager
from src.logger import setup_logger

logger = setup_logger(name="TG_BOT")
cfg = load_config()

BOT_TOKEN = cfg.tg_bot_token
ADMIN_CHAT_ID = cfg.tg_admin_chat_id
COOLDOWN_SEC = cfg.tg_alarm_cooldown_sec
DB_PATH = cfg.db_path
LINE_NAME = cfg.line_name
PROXY_URL = cfg.tg_proxy_url


# -------------------------------------------------------------------------
# Менеджер антиспама для каждого кода аварии
# -------------------------------------------------------------------------
class MultiAlarmAntiSpam:
    """Контролирует уведомления по каждому alarm_code независимо."""

    def __init__(self, cooldown_sec: int = 300):
        self.cooldown_sec = cooldown_sec
        # {alarm_code: {"name": str, "start_time": str, "last_notified": float}}
        self.notified_alarms: Dict[int, Dict[str, Any]] = {}

    def evaluate(self, active_alarms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Сравнивает текущие активные аварии из БД с кэшем отправленных уведомлений.
        Возвращает список событий для отправки: TRIGGER, REMIND, RECOVER.
        """
        now = time.time()
        events: list[dict[str, Any]] = []
        current_map = {int(a["alarm_code"]): a for a in active_alarms}

        # 1. Проверяем новые и продолжающиеся аварии
        for code, alarm in current_map.items():
            if code not in self.notified_alarms:
                # Переход 0 -> 1 (Новая авария)
                self.notified_alarms[code] = {
                    "name": alarm["alarm_name"],
                    "start_time": alarm["start_time"],
                    "last_notified": now,
                }
                events.append({"type": "TRIGGER", "code": code, **alarm})
            else:
                # Авария все еще активна -> проверяем cooldown для напоминания
                elapsed_notify = now - self.notified_alarms[code]["last_notified"]
                if elapsed_notify >= self.cooldown_sec:
                    self.notified_alarms[code]["last_notified"] = now
                    events.append({"type": "REMIND", "code": code, **alarm})

        # 2. Проверяем закрытые аварии (были в кэше, но исчезли из active_alarms)
        resolved_codes = [code for code in self.notified_alarms if code not in current_map]
        for code in resolved_codes:
            info = self.notified_alarms.pop(code)
            events.append({
                "type": "RECOVER",
                "code": code,
                "alarm_name": info["name"],
                "start_time": info["start_time"],
            })

        return events

from urllib.parse import urlsplit


def mask_proxy_url(proxy_url: str | None) -> str:
    """Скрывает логин и пароль из URL прокси при выводе в логи."""
    if not proxy_url:
        return "не используется"
    parsed = urlsplit(proxy_url)
    host_port = parsed.hostname or ""
    if parsed.port:
        host_port = f"{host_port}:{parsed.port}"
    return f"{parsed.scheme}://***:***@{host_port}" if parsed.username else f"{parsed.scheme}://{host_port}"

# -------------------------------------------------------------------------
# Инициализация компонентов
# -------------------------------------------------------------------------
db = DatabaseManager(db_path=DB_PATH)
antispam = MultiAlarmAntiSpam(cooldown_sec=COOLDOWN_SEC)
dp = Dispatcher()


def format_duration(seconds: float) -> str:
    """Переводит секунды в читаемый формат (мин/сек)."""
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec} сек."
    mins, rem = divmod(sec, 60)
    return f"{mins} мин. {rem} сек."


# -------------------------------------------------------------------------
# Обработчики команд
# -------------------------------------------------------------------------
@dp.message(Command("start", "help"))
async def cmd_start(message: types.Message) -> None:
    text = (
        f"🏭 <b>Пульт мониторинга: {LINE_NAME}</b>\n\n"
        "Доступные команды оператора:\n"
        "📊 /status — текущая телеметрия и состояние линии\n"
        "🚨 /alarms — активные аварии и история за сегодня\n"
        "📑 /report — сменная статистика выпуска и брака"
    )
    await message.answer(text)


@dp.message(Command("status"))
async def cmd_status(message: types.Message) -> None:
    telemetry = db.get_latest_telemetry()
    active_alarms = db.get_active_alarms()

    if not telemetry:
        await message.answer("⚠️ <b>Телеметрия в БД пока отсутствует.</b> Запустите драйвер линии.")
        return

    if active_alarms:
        state_str = f"🔴 <b>АВАРИЯ ({len(active_alarms)} акт.)</b>"
    elif telemetry.get("is_running"):
        state_str = "🟢 <b>В РАБОТЕ</b>"
    else:
        state_str = "🟡 <b>ОСТАНОВЛЕНА</b>"

    weight = telemetry.get("bottle_weight")
    weight_str = f"{weight:.1f} г" if weight is not None else "нет данных"

    text = (
        f"📊 <b>Статус линии ({LINE_NAME})</b>\n"
        f"🕒 Срез: <code>{telemetry['timestamp']}</code>\n"
        f"⚙️ Режим: {state_str}\n\n"
        f"⚡ Скорость: <code>{telemetry['line_speed']:.1f} бут/мин</code>\n"
        f"🌡 Температура: <code>{telemetry['temperature']:.1f} °C</code>\n"
        f"⚖️ Вес бутылки: <code>{weight_str}</code>\n"
        f"❌ Счетчик брака: <code>{telemetry['defect_count']} шт.</code>"
    )
    await message.answer(text)


@dp.message(Command("alarms"))
async def cmd_alarms(message: types.Message) -> None:
    active = db.get_active_alarms()

    with db._get_connection() as conn:
        recent_closed = conn.execute(
            """
            SELECT alarm_code, alarm_name, start_time, duration_sec 
            FROM alarms WHERE is_active = 0 
            ORDER BY id DESC LIMIT 5
            """
        ).fetchall()

    lines = [f"🚨 <b>Журнал аварий ({LINE_NAME})</b>\n"]

    if active:
        lines.append("<b>🔴 Активные прямо сейчас:</b>")
        for a in active:
            lines.append(f"• [Код {a['alarm_code']}] <b>{a['alarm_name']}</b> (с {a['start_time'][11:]})")
    else:
        lines.append("🟢 <b>Активных аварий нет.</b>")

    lines.append("\n<b>📋 Последние 5 устранённых:</b>")
    if recent_closed:
        for row in recent_closed:
            dur = format_duration(row["duration_sec"] or 0)
            lines.append(
                f"• [Код {row['alarm_code']}] {row['alarm_name']} — "
                f"<i>{row['start_time'][11:]}</i> (простой: <code>{dur}</code>)"
            )
    else:
        lines.append("<i>Записей пока нет.</i>")

    await message.answer("\n".join(lines))


@dp.message(Command("report"))
async def cmd_report(message: Message):
    wait_msg = await message.answer("⏳ Формирую сменный Excel-отчет, подождите...")

    try:
        # Запускаем генерацию файла в отдельном потоке, чтобы не блокировать бота
        report_path = await asyncio.to_thread(generate_shift_report, DB_PATH, 12)
        document = FSInputFile(report_path)

        await message.answer_document(
            document=document,
            caption=(
                f"📊 <b>Сменный отчет по линии розлива</b>\n"
                f"Сформирован: {datetime.now().strftime('%d.%m.%Y %H:%M')}"
            ),
            parse_mode="HTML"
        )
        await wait_msg.delete()
    except Exception as e:
        logger.error(f"Ошибка при формировании Excel-отчета: {e}")
        await wait_msg.edit_text(f"⚠️ Не удалось сформировать отчет: {e}")

# -------------------------------------------------------------------------
import asyncio
import json
import time
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from report_generator import generate_shift_report
from src.command_contract import (
    MAX_SPEED_BPM,
    MIN_SPEED_BPM,
    TOPIC_PLC_ACK,
    TOPIC_PLC_CMD,
    CommandRequest,
)
from src.config import load_config
from src.database import DatabaseManager
from src.logger import setup_logger
from src.mqtt_bus import IndustrialMQTTClient

logger = setup_logger(name="TG_BOT")
cfg = load_config()

BOT_TOKEN = cfg.tg_bot_token
ADMIN_CHAT_ID = cfg.tg_admin_chat_id
COOLDOWN_SEC = cfg.tg_alarm_cooldown_sec
DB_PATH = cfg.db_path
LINE_NAME = cfg.line_name
PROXY_URL = cfg.tg_proxy_url


# -------------------------------------------------------------------------
# Менеджер антиспама для каждого кода аварии
# -------------------------------------------------------------------------
class MultiAlarmAntiSpam:
    """Контролирует уведомления по каждому alarm_code независимо."""

    def __init__(self, cooldown_sec: int = 300):
        self.cooldown_sec = cooldown_sec
        self.notified_alarms: Dict[int, Dict[str, Any]] = {}

    def evaluate(self, active_alarms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = time.time()
        events: list[dict[str, Any]] = []
        current_map = {int(a["alarm_code"]): a for a in active_alarms}

        for code, alarm in current_map.items():
            if code not in self.notified_alarms:
                self.notified_alarms[code] = {
                    "name": alarm["alarm_name"],
                    "start_time": alarm["start_time"],
                    "last_notified": now,
                }
                events.append({"type": "TRIGGER", "code": code, **alarm})
            else:
                elapsed_notify = now - self.notified_alarms[code]["last_notified"]
                if elapsed_notify >= self.cooldown_sec:
                    self.notified_alarms[code]["last_notified"] = now
                    events.append({"type": "REMIND", "code": code, **alarm})

        resolved_codes = [code for code in self.notified_alarms if code not in current_map]
        for code in resolved_codes:
            info = self.notified_alarms.pop(code)
            events.append({
                "type": "RECOVER",
                "code": code,
                "alarm_name": info["name"],
                "start_time": info["start_time"],
            })

        return events


def mask_proxy_url(proxy_url: str | None) -> str:
    if not proxy_url:
        return "не используется"
    parsed = urlsplit(proxy_url)
    host_port = parsed.hostname or ""
    if parsed.port:
        host_port = f"{host_port}:{parsed.port}"
    return f"{parsed.scheme}://***:***@{host_port}" if parsed.username else f"{parsed.scheme}://{host_port}"


def format_duration(seconds: float) -> str:
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec} сек."
    mins, rem = divmod(sec, 60)
    return f"{mins} мин. {rem} сек."


# -------------------------------------------------------------------------
# Инициализация компонентов (БД + MQTT шлюз команд)
# -------------------------------------------------------------------------
db = DatabaseManager(db_path=DB_PATH)
antispam = MultiAlarmAntiSpam(cooldown_sec=COOLDOWN_SEC)
dp = Dispatcher()

mqtt_bus = IndustrialMQTTClient(
    client_id="tg_operator_panel",
    broker_host=cfg.mqtt_broker,
    broker_port=cfg.mqtt_port,
    base_topic=cfg.mqtt_base_topic,
)
pending_acks: Dict[str, asyncio.Future] = {}
bot_loop: Optional[asyncio.AbstractEventLoop] = None


def _on_mqtt_ack(topic: str, payload: dict[str, Any]) -> None:
    """Коллбэк из потока paho-mqtt: передает CommandAck в asyncio-цикл бота."""
    cmd_id = str(payload.get("cmd_id", ""))
    if not cmd_id or bot_loop is None:
        return

    def _resolve() -> None:
        fut = pending_acks.pop(cmd_id, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    bot_loop.call_soon_threadsafe(_resolve)


def build_control_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="▶️ Пуск линии", callback_data="cmd:LINE_START"),
                InlineKeyboardButton(text="⏹ Стоп линии", callback_data="cmd:LINE_STOP"),
            ],
            [
                InlineKeyboardButton(text="🔄 Сброс аварии", callback_data="cmd:RESET_ALARM"),
            ],
            [
                InlineKeyboardButton(text="⚡ 60 бут/м", callback_data="spd:60"),
                InlineKeyboardButton(text="⚡ 120 бут/м", callback_data="spd:120"),
                InlineKeyboardButton(text="⚡ 160 бут/м", callback_data="spd:160"),
            ],
        ]
    )


async def execute_plc_command(
    user: types.User,
    action: str,
    params: Optional[dict[str, Any]] = None,
) -> str:
    """
    Проверяет RBAC, отправляет CommandRequest в MQTT и ждет CommandAck от ПЛК.
    Возвращает готовый HTML-текст ответа для оператора.
    """
    params = params or {}
    subject_id = str(user.id)
    actor_label = f"tg:{subject_id}"

    # 1. Проверка прав доступа (RBAC)
    allowed, role = db.check_permission(subject_id, action)
    if not allowed:
        db.log_audit_event(
            cmd_id="rbac-denied",
            actor=actor_label,
            role=role,
            action=action,
            status="DENIED_RBAC",
            params_json=json.dumps(params, ensure_ascii=False),
            details=f"Запрещено политикой RBAC для роли {role}",
        )
        logger.warning(f"[RBAC] Отказ в доступе: {actor_label} (role={role}) -> {action}")
        return (
            f"⛔ <b>Доступ запрещён (RBAC)</b>\n"
            f"Ваша роль: <code>{role}</code>\n"
            f"Команда <code>{action}</code> недоступна для этого уровня прав."
        )

    # 2. Формирование контракта команды и регистрация Future для ожидания ACK
    req = CommandRequest(
        actor=actor_label,
        role=role,
        action=action,
        params=params,
    )

    loop = asyncio.get_running_loop()
    ack_future: asyncio.Future = loop.create_future()
    pending_acks[req.cmd_id] = ack_future

    mqtt_bus.publish_json(TOPIC_PLC_CMD, req.to_dict(), qos=1, retain=False)
    logger.info(f"[TG->MQTT] Отправлена команда {req.action} {params} (cmd_id={req.cmd_id[:8]}...)")

    # 3. Ожидание подтверждения от ПЛК (таймаут 6.0 сек > TTL 5.0 сек)
    try:
        ack = await asyncio.wait_for(ack_future, timeout=6.0)
    except asyncio.TimeoutError:
        pending_acks.pop(req.cmd_id, None)
        return (
            f"⏳ <b>Нет ответа от узла ПЛК (таймаут 6 сек)</b>\n"
            f"Команда: <code>{action}</code>\n"
            f"ID: <code>{req.cmd_id[:8]}</code>"
        )

    status = ack.get("status", "UNKNOWN")
    readback = ack.get("readback_value")
    error = ack.get("error")

    if status == "SUCCESS":
        rb_str = f" (readback: <code>{readback}</code>)" if readback is not None else ""
        return (
            f"✅ <b>Команда выполнена ПЛК</b>\n"
            f"Действие: <code>{action}</code>{rb_str}\n"
            f"Исполнитель: <code>{user.full_name}</code> [<code>{role}</code>]"
        )

    return (
        f"❌ <b>Команда отклонена ({status})</b>\n"
        f"Действие: <code>{action}</code>\n"
        f"Причина: <i>{error or 'неизвестная ошибка'}</i>"
    )


# -------------------------------------------------------------------------
# Обработчики команд Telegram
# -------------------------------------------------------------------------
@dp.message(Command("start", "help"))
async def cmd_start(message: types.Message) -> None:
    uid = str(message.from_user.id) if message.from_user else "0"
    _, role = db.check_permission(uid, "LINE_START")
    text = (
        f"🏭 <b>Пульт SCADA: {LINE_NAME}</b>\n"
        f"👤 Ваш ID: <code>{uid}</code> | Роль: <code>{role}</code>\n\n"
        "<b>Управление и мониторинг:</b>\n"
        "🎛 /control — пульт управления линией (Пуск / Стоп / Сброс / Скорость)\n"
        "⚡ /speed <code>&lt;20..180&gt;</code> — задать уставку скорости конвейера\n"
        "📊 /status — текущая телеметрия и состояние ПЛК\n"
        "🚨 /alarms — активные аварии и история простоев\n"
        "🛡 /audit — журнал аудита команд управления\n"
        "📑 /report — сменный Excel-отчет\n"
        "🔑 /grant <code>&lt;id&gt; &lt;ROLE&gt;</code> — управление правами (для ADMIN)"
    )
    await message.answer(text)


@dp.message(Command("control"))
async def cmd_control(message: types.Message) -> None:
    if not message.from_user:
        return
    uid = str(message.from_user.id)
    _, role = db.check_permission(uid, "LINE_START")
    await message.answer(
        f"🎛 <b>Пульт управления ({LINE_NAME})</b>\n"
        f"Ваша роль: <code>{role}</code>\n"
        "Выберите действие:",
        reply_markup=build_control_keyboard(),
    )


@dp.callback_query(F.data.startswith("cmd:"))
async def cb_plc_command(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    action = callback.data.split(":", 1)[1]
    await callback.answer(f"Отправка {action}...")
    result_text = await execute_plc_command(callback.from_user, action=action)
    await callback.message.answer(result_text)

@dp.callback_query(F.data.startswith("spd:"))
async def cb_plc_speed(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    speed_val = int(callback.data.split(":", 1)[1])
    await callback.answer(f"Установка скорости {speed_val}...")
    result_text = await execute_plc_command(
        callback.from_user,
        action="SET_SPEED",
        params={"speed_bpm": speed_val},
    )
    await callback.message.answer(result_text)


@dp.message(Command("speed"))
async def cmd_speed(message: types.Message) -> None:
    if not message.from_user or not message.text:
        return
    parts = message.text.strip().split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer(
            f"ℹ️ Использование: <code>/speed &lt;{MIN_SPEED_BPM}..{MAX_SPEED_BPM}&gt;</code>\n"
            "Например: <code>/speed 135</code>"
        )
        return

    speed_val = int(parts[1])
    result_text = await execute_plc_command(
        message.from_user,
        action="SET_SPEED",
        params={"speed_bpm": speed_val},
    )
    await message.answer(result_text)


@dp.message(Command("grant"))
async def cmd_grant(message: types.Message) -> None:
    if not message.from_user or not message.text:
        return
    admin_id = str(message.from_user.id)
    allowed, role = db.check_permission(admin_id, "MANAGE_USERS")
    if not allowed:
        await message.answer(f"⛔ Команда <code>/grant</code> доступна только роли <code>ADMIN</code> (ваша роль: <code>{role}</code>).")
        return

    parts = message.text.strip().split()
    valid_roles = {"VIEWER", "OPERATOR", "ENGINEER", "ADMIN"}
    if len(parts) != 3 or parts[2].upper() not in valid_roles:
        await message.answer(
            "ℹ️ Использование: <code>/grant &lt;telegram_id&gt; &lt;ROLE&gt;</code>\n"
            "Доступные роли: <code>VIEWER</code>, <code>OPERATOR</code>, <code>ENGINEER</code>, <code>ADMIN</code>"
        )
        return

    target_id = parts[1]
    new_role = parts[2].upper()
    db.upsert_user_role(subject_id=target_id, display_name=f"User {target_id}", role=new_role)
    db.log_audit_event(
        cmd_id="rbac-grant",
        actor=f"tg:{admin_id}",
        role=role,
        action="MANAGE_USERS",
        status="SUCCESS",
        params_json=json.dumps({"target_id": target_id, "new_role": new_role}),
        details=f"Назначена роль {new_role} для {target_id}",
    )
    await message.answer(f"✅ Пользователю <code>{target_id}</code> назначена роль <code>{new_role}</code>.")


@dp.message(Command("audit"))
async def cmd_audit(message: types.Message) -> None:
    records = db.get_recent_audit(limit=10)
    if not records:
        await message.answer("🛡 <b>Журнал аудита пока пуст.</b>")
        return

    lines = [f"🛡 <b>Последние 10 событий аудита ({LINE_NAME})</b>\n"]
    for r in records:
        ts_short = r["timestamp"][11:]
        lines.append(
            f"• <code>{ts_short}</code> | <b>{r['action']}</b> -> <code>{r['status']}</code>\n"
            f"  👤 <code>{r['actor']}</code> [{r['role']}] — <i>{r['details']}</i>"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("status"))
async def cmd_status(message: types.Message) -> None:
    telemetry = db.get_latest_telemetry()
    active_alarms = db.get_active_alarms()

    if not telemetry:
        await message.answer("⚠️ <b>Телеметрия в БД пока отсутствует.</b> Запустите драйвер линии.")
        return

    if active_alarms:
        state_str = f"🔴 <b>АВАРИЯ ({len(active_alarms)} акт.)</b>"
    elif telemetry.get("is_running"):
        state_str = "🟢 <b>В РАБОТЕ</b>"
    else:
        state_str = "🟡 <b>ОСТАНОВЛЕНА</b>"

    weight = telemetry.get("bottle_weight")
    weight_str = f"{weight:.1f} г" if weight is not None else "нет данных"

    text = (
        f"📊 <b>Статус линии ({LINE_NAME})</b>\n"
        f"🕒 Срез: <code>{telemetry['timestamp']}</code>\n"
        f"⚙️ Режим: {state_str}\n\n"
        f"⚡ Скорость: <code>{telemetry['line_speed']:.1f} бут/мин</code>\n"
        f"🌡 Температура: <code>{telemetry['temperature']:.1f} °C</code>\n"
        f"⚖️ Вес бутылки: <code>{weight_str}</code>\n"
        f"❌ Счетчик брака: <code>{telemetry['defect_count']} шт.</code>"
    )
    await message.answer(text)


@dp.message(Command("alarms"))
async def cmd_alarms(message: types.Message) -> None:
    active = db.get_active_alarms()

    with db._get_connection() as conn:
        recent_closed = conn.execute(
            """
            SELECT alarm_code, alarm_name, start_time, duration_sec 
            FROM alarms WHERE is_active = 0 
            ORDER BY id DESC LIMIT 5
            """
        ).fetchall()

    lines = [f"🚨 <b>Журнал аварий ({LINE_NAME})</b>\n"]

    if active:
        lines.append("<b>🔴 Активные прямо сейчас:</b>")
        for a in active:
            lines.append(f"• [Код {a['alarm_code']}] <b>{a['alarm_name']}</b> (с {a['start_time'][11:]})")
    else:
        lines.append("🟢 <b>Активных аварий нет.</b>")

    lines.append("\n<b>📋 Последние 5 устранённых:</b>")
    if recent_closed:
        for row in recent_closed:
            dur = format_duration(row["duration_sec"] or 0)
            lines.append(
                f"• [Код {row['alarm_code']}] {row['alarm_name']} — "
                f"<i>{row['start_time'][11:]}</i> (простой: <code>{dur}</code>)"
            )
    else:
        lines.append("<i>Записей пока нет.</i>")

    await message.answer("\n".join(lines))


@dp.message(Command("report"))
async def cmd_report(message: Message):
    wait_msg = await message.answer("⏳ Формирую сменный Excel-отчет, подождите...")

    try:
        report_path = await asyncio.to_thread(generate_shift_report, DB_PATH, 12)
        document = FSInputFile(report_path)

        await message.answer_document(
            document=document,
            caption=(
                f"📊 <b>Сменный отчет по линии розлива</b>\n"
                f"Сформирован: {datetime.now().strftime('%d.%m.%Y %H:%M')}"
            ),
            parse_mode="HTML",
        )
        await wait_msg.delete()
    except Exception as e:
        logger.error(f"Ошибка при формировании Excel-отчета: {e}")
        await wait_msg.edit_text(f"⚠️ Не удалось сформировать отчет: {e}")


# -------------------------------------------------------------------------
# Фоновый цикл мониторинга аварий
# -------------------------------------------------------------------------
async def alarm_monitor_loop(bot: Bot) -> None:
    logger.info(f"Запущен сторож аварий (интервал: 2 сек, антиспам cooldown: {COOLDOWN_SEC} сек)")
    while True:
        try:
            active_alarms = db.get_active_alarms()
            events = antispam.evaluate(active_alarms)

            for ev in events:
                if not ADMIN_CHAT_ID:
                    continue

                if ev["type"] == "TRIGGER":
                    msg = (
                        f"🚨 <b>АВАРИЯ НА ЛИНИИ ({LINE_NAME})!</b>\n"
                        f"Код: <code>{ev['code']}</code> — <b>{ev['alarm_name']}</b>\n"
                        f"Время начала: <code>{ev['start_time']}</code>"
                    )
                    await bot.send_message(ADMIN_CHAT_ID, msg)
                    logger.warning(f"TG-алерт [TRIGGER] отправлен: код {ev['code']}")

                elif ev["type"] == "REMIND":
                    start_dt = datetime.fromisoformat(ev["start_time"])
                    ongoing_sec = (datetime.now() - start_dt).total_seconds()
                    msg = (
                        f"⏳ <b>НАПОМИНАНИЕ ОБ АВАРИИ ({LINE_NAME})</b>\n"
                        f"Код: <code>{ev['code']}</code> — <b>{ev['alarm_name']}</b>\n"
                        f"Длится уже: <code>{format_duration(ongoing_sec)}</code>"
                    )
                    await bot.send_message(ADMIN_CHAT_ID, msg)
                    logger.info(f"TG-алерт [REMIND] отправлен: код {ev['code']}")

                elif ev["type"] == "RECOVER":
                    with db._get_connection() as conn:
                        closed = conn.execute(
                            "SELECT duration_sec FROM alarms WHERE alarm_code = ? AND is_active = 0 ORDER BY id DESC LIMIT 1",
                            (ev["code"],),
                        ).fetchone()
                    dur_str = format_duration(closed["duration_sec"]) if closed and closed["duration_sec"] else "неизвестно"

                    msg = (
                        f"✅ <b>АВАРИЯ УСТРАНЕНА ({LINE_NAME})</b>\n"
                        f"Код: <code>{ev['code']}</code> — {ev['alarm_name']}\n"
                        f"Итоговый простой: <code>{dur_str}</code>"
                    )
                    await bot.send_message(ADMIN_CHAT_ID, msg)
                    logger.info(f"TG-алерт [RECOVER] отправлен: код {ev['code']} (простой {dur_str})")

        except Exception as e:
            logger.error(f"Ошибка в цикле мониторинга аварий: {e}")

        await asyncio.sleep(2.0)


async def main() -> None:
    global bot_loop
    if not BOT_TOKEN or ADMIN_CHAT_ID == 0:
        logger.error("Не заполнены TG_BOT_TOKEN или TG_ADMIN_CHAT_ID в файле .env!")
        return

    # Авторегистрация администратора из .env в таблице RBAC
    db.upsert_user_role(subject_id=str(ADMIN_CHAT_ID), display_name="Main Admin", role="ADMIN")

    bot_loop = asyncio.get_running_loop()
    mqtt_bus.subscribe(TOPIC_PLC_ACK, _on_mqtt_ack)
    mqtt_bus.connect()

    session = AiohttpSession(proxy=PROXY_URL) if PROXY_URL else None
    if PROXY_URL:
        logger.info(f"Подключение к Telegram через прокси: {mask_proxy_url(PROXY_URL)}")

    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    monitor_task = asyncio.create_task(alarm_monitor_loop(bot))
    try:
        while True:
            try:
                logger.info("Попытка запуска Telegram-бота...")
                await dp.start_polling(bot)
                break
            except Exception as e:
                logger.error(f"Сбой подключения к Telegram ({e}). Повтор через 10 сек...")
                await asyncio.sleep(10)
    finally:
        monitor_task.cancel()
        mqtt_bus.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
