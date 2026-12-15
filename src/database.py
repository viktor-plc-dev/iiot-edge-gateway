import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from src.logger import setup_logger

logger = setup_logger(name="SQLITE_DB")


class DatabaseManager:
    """Менеджер промышленной БД SQLite с поддержкой WAL, расчетом простоев и аналитикой."""

    def __init__(self, db_path: str = "data/factory_line.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        """Создает подключение с WAL-режимом и доступом к полям по имени."""
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        """Создает таблицы и индексы при первом запуске."""
        with self._get_connection() as conn:
            # 1. Таблица высокочастотной телеметрии
            conn.execute("""
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    line_speed REAL NOT NULL,
                    temperature REAL NOT NULL,
                    bottle_weight REAL,
                    defect_count INTEGER DEFAULT 0,
                    is_running INTEGER DEFAULT 1
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_telemetry_ts 
                ON telemetry(timestamp)
            """)

            # 2. Журнал аварий с фиксацией начала, конца и длительности простоя
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alarms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alarm_code INTEGER NOT NULL,
                    alarm_name TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT,
                    duration_sec REAL,
                    is_active INTEGER NOT NULL DEFAULT 1
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_alarms_active 
                ON alarms(is_active, alarm_code)
            """)

            # 3. Агрегированная статистика по сменам
            conn.execute("""
                CREATE TABLE IF NOT EXISTS shift_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shift_date TEXT NOT NULL,
                    shift_name TEXT NOT NULL,
                    total_bottles INTEGER DEFAULT 0,
                    defect_bottles INTEGER DEFAULT 0,
                    total_downtime_sec REAL DEFAULT 0.0,
                    UNIQUE(shift_date, shift_name)
                )
            """)
                        # 4. Таблица прав доступа (RBAC)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users_rbac (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject_id TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('VIEWER', 'OPERATOR', 'ENGINEER', 'ADMIN')),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
            """)

            # 5. Неизменяемый журнал аудита команд управления
            conn.execute("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    cmd_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    params_json TEXT,
                    status TEXT NOT NULL,
                    details TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(timestamp)")

            conn.commit()
        logger.info(f"БД инициализирована (WAL-режим): {self.db_path}")
    # -------------------------------------------------------------------------
    # RBAC и Audit Log (управление безопасностью)
    # -------------------------------------------------------------------------

    ROLE_PERMISSIONS: dict[str, set[str]] = {
        "VIEWER": set(),
        "OPERATOR": {"LINE_START", "LINE_STOP", "RESET_ALARM"},
        "ENGINEER": {"LINE_START", "LINE_STOP", "RESET_ALARM", "SET_SPEED"},
        "ADMIN": {"LINE_START", "LINE_STOP", "RESET_ALARM", "SET_SPEED", "MANAGE_USERS"},
    }

    def upsert_user_role(self, subject_id: str, display_name: str, role: str) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO users_rbac (subject_id, display_name, role, is_active, created_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(subject_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    role = excluded.role,
                    is_active = 1
                """,
                (str(subject_id), display_name, role.upper(), now_iso),
            )

    def check_permission(self, subject_id: str, action: str) -> tuple[bool, str]:
        """Проверяет, имеет ли пользователь право на выполнение команды."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT role, is_active FROM users_rbac WHERE subject_id = ?",
                (str(subject_id),),
            ).fetchone()

        if not row or not row["is_active"]:
            return False, "UNKNOWN_OR_BLOCKED"

        role = row["role"]
        allowed = action in self.ROLE_PERMISSIONS.get(role, set())
        return allowed, role

    def log_audit_event(
        self,
        cmd_id: str,
        actor: str,
        role: str,
        action: str,
        status: str,
        params_json: str = "{}",
        details: str = "",
    ) -> None:
        """Записывает событие управления в журнал аудита."""
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (timestamp, cmd_id, actor, role, action, params_json, status, details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now_iso, cmd_id, actor, role, action, params_json, status, details),
            )

    def get_recent_audit(self, limit: int = 15) -> list[dict[str, Any]]:
        """Возвращает последние записи журнала аудита."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Запись данных (используется в db_archiver.py)
    # -------------------------------------------------------------------------

    def insert_telemetry(
        self,
        line_speed: float,
        temperature: float,
        bottle_weight: Optional[float] = None,
        defect_count: int = 0,
        is_running: bool = True,
    ) -> None:
        """Сохраняет срез телеметрии линии."""
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO telemetry 
                (timestamp, line_speed, temperature, bottle_weight, defect_count, is_running)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now_iso, line_speed, temperature, bottle_weight, defect_count, int(is_running)),
            )

    def handle_alarm_state(self, alarm_code: int, alarm_name: str, is_triggered: bool) -> Optional[str]:
        """
        Фиксирует фронты аварии:
        - 0 -> 1: открывает запись (start_time), возвращает 'OPENED'.
        - 1 -> 0: закрывает запись, считает duration_sec, возвращает 'CLOSED'.
        - Без изменений: возвращает None.
        """
        now = datetime.now()
        now_iso = now.isoformat(timespec="seconds")

        with self._get_connection() as conn:
            active_row = conn.execute(
                """
                SELECT id, start_time FROM alarms 
                WHERE alarm_code = ? AND is_active = 1 
                ORDER BY id DESC LIMIT 1
                """,
                (alarm_code,),
            ).fetchone()

            if is_triggered and active_row is None:
                conn.execute(
                    """
                    INSERT INTO alarms (alarm_code, alarm_name, start_time, is_active)
                    VALUES (?, ?, ?, 1)
                    """,
                    (alarm_code, alarm_name, now_iso),
                )
                logger.warning(f"[АВАРИЯ ОТКРЫТА] Код {alarm_code}: {alarm_name}")
                return "OPENED"

            if not is_triggered and active_row is not None:
                start_dt = datetime.fromisoformat(active_row["start_time"])
                duration = round((now - start_dt).total_seconds(), 2)

                conn.execute(
                    """
                    UPDATE alarms 
                    SET end_time = ?, duration_sec = ?, is_active = 0 
                    WHERE id = ?
                    """,
                    (now_iso, duration, active_row["id"]),
                )
                logger.info(f"[АВАРИЯ ЗАКРЫТА] Код {alarm_code}: {alarm_name} | Простой: {duration} сек.")
                return "CLOSED"

        return None

    def update_shift_stats(
        self,
        shift_date: str,
        shift_name: str,
        bottles_delta: int = 0,
        defects_delta: int = 0,
        downtime_delta: float = 0.0,
    ) -> None:
        """Атомарное пополнение счетчиков смены (UPSERT) с округлением простоев."""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO shift_stats (shift_date, shift_name, total_bottles, defect_bottles, total_downtime_sec)
                VALUES (?, ?, ?, ?, ROUND(?, 2))
                ON CONFLICT(shift_date, shift_name) DO UPDATE SET
                    total_bottles = total_bottles + excluded.total_bottles,
                    defect_bottles = defect_bottles + excluded.defect_bottles,
                    total_downtime_sec = ROUND(total_downtime_sec + excluded.total_downtime_sec, 2)
                """,
                (shift_date, shift_name, bottles_delta, defects_delta, downtime_delta),
            )

    # -------------------------------------------------------------------------
    # Чтение и аналитика (для Telegram-бота и Excel-отчетов)
    # -------------------------------------------------------------------------

    def get_active_alarms(self) -> list[dict[str, Any]]:
        """Список активных в данный момент аварий."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT alarm_code, alarm_name, start_time FROM alarms WHERE is_active = 1 ORDER BY id DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    def get_latest_telemetry(self) -> Optional[dict[str, Any]]:
        """Последний срез телеметрии."""
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM telemetry ORDER BY id DESC LIMIT 1").fetchone()
            return dict(row) if row else None

    def get_shift_stats(self, shift_date: str, shift_name: Optional[str] = None) -> list[dict[str, Any]]:
        """Итоги по сменам за указанную дату (YYYY-MM-DD)."""
        with self._get_connection() as conn:
            if shift_name:
                rows = conn.execute(
                    "SELECT * FROM shift_stats WHERE shift_date = ? AND shift_name = ?",
                    (shift_date, shift_name),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM shift_stats WHERE shift_date = ? ORDER BY id",
                    (shift_date,),
                ).fetchall()
            return [dict(row) for row in rows]

    def get_downtime_by_reason(self, shift_date: str) -> list[dict[str, Any]]:
        """Анализ Парето: группировка простоев по причинам за день."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT 
                    alarm_code,
                    alarm_name,
                    COUNT(*) AS incidents_count,
                    ROUND(SUM(duration_sec), 2) AS total_sec,
                    ROUND(AVG(duration_sec), 2) AS avg_sec
                FROM alarms
                WHERE start_time LIKE ? AND is_active = 0
                GROUP BY alarm_code, alarm_name
                ORDER BY total_sec DESC
                """,
                (f"{shift_date}%",),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_telemetry_summary(self, shift_date: str) -> dict[str, Any]:
        """Сводные показатели скорости, температуры и веса за день."""
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT 
                    COUNT(*) AS samples_count,
                    ROUND(AVG(line_speed), 1) AS avg_speed,
                    ROUND(MAX(temperature), 2) AS max_temp,
                    ROUND(AVG(bottle_weight), 2) AS avg_weight
                FROM telemetry
                WHERE timestamp LIKE ?
                """,
                (f"{shift_date}%",),
            ).fetchone()
            return dict(row) if row else {}

    def get_erp_shift_summary(
        self, shift_date: str, shift_name: Optional[str] = None
    ) -> dict[str, Any]:
        """Формирует сводку выработки, брака и простоев для выгрузки в 1С / ERP."""
        shifts = self.get_shift_stats(shift_date=shift_date, shift_name=shift_name)
        telemetry_avg = self.get_telemetry_summary(shift_date=shift_date)
        downtime_reasons = self.get_downtime_by_reason(shift_date=shift_date)

        total_produced = sum(int(s.get("total_bottles") or 0) for s in shifts)
        defect_units = sum(int(s.get("defect_bottles") or 0) for s in shifts)
        good_units = max(0, total_produced - defect_units)
        downtime_sec = round(sum(float(s.get("total_downtime_sec") or 0.0) for s in shifts), 2)
        defect_rate_pct = round((defect_units / total_produced) * 100, 2) if total_produced > 0 else 0.0

        return {
            "shift_date": shift_date,
            "shift_filter": shift_name or "ALL",
            "summary": {
                "produced_total": total_produced,
                "good_units": good_units,
                "defect_units": defect_units,
                "defect_rate_pct": defect_rate_pct,
                "downtime_sec": downtime_sec,
                "downtime_min": round(downtime_sec / 60.0, 1),
            },
            "telemetry_avg": {
                "avg_speed_bpm": telemetry_avg.get("avg_speed") or 0.0,
                "max_temperature_c": telemetry_avg.get("max_temp") or 0.0,
                "avg_bottle_weight_g": telemetry_avg.get("avg_weight") or 0.0,
            },
            "shifts_breakdown": [
                {
                    "shift_name": s["shift_name"],
                    "produced_total": int(s.get("total_bottles") or 0),
                    "good_units": max(0, int(s.get("total_bottles") or 0) - int(s.get("defect_bottles") or 0)),
                    "defect_units": int(s.get("defect_bottles") or 0),
                    "downtime_sec": float(s.get("total_downtime_sec") or 0.0),
                }
                for s in shifts
            ],
            "downtime_reasons": downtime_reasons,
        }

    def get_telemetry_history(self, hours: int = 8, max_points: int = 240) -> list[dict[str, Any]]:
        """
        Возвращает агрегированную историю телеметрии за последние N часов
        с даунсэмплингом до max_points точек для плавной отрисовки графиков.
        """
        cutoff_iso = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
        bucket_sec = max(1, int((hours * 3600) / max_points))

        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT 
                    MIN(timestamp) AS timestamp,
                    ROUND(AVG(line_speed), 1) AS line_speed,
                    ROUND(AVG(temperature), 2) AS temperature,
                    MIN(is_running) AS is_running,
                    MAX(defect_count) AS defect_count
                FROM telemetry
                WHERE timestamp >= ?
                GROUP BY CAST(strftime('%s', timestamp) / ? AS INTEGER)
                ORDER BY timestamp ASC
                """,
                (cutoff_iso, bucket_sec),
            ).fetchall()
            return [dict(row) for row in rows]

    def cleanup_old_telemetry(self, days_to_keep: int = 30) -> int:
        """Удаляет старую посекундную телеметрию старше N дней (журнал аварий и смен сохраняется)."""
        cutoff_iso = (datetime.now() - timedelta(days=days_to_keep)).isoformat(timespec="seconds")
        with self._get_connection() as conn:
            cursor = conn.execute("DELETE FROM telemetry WHERE timestamp < ?", (cutoff_iso,))
            deleted = cursor.rowcount
        if deleted > 0:
            logger.info(f"Ротация БД: удалено {deleted} старых записей телеметрии (старше {days_to_keep} дн.)")
        return deleted


# --- Локальный самотест модуля ---
if __name__ == "__main__":
    import time

    test_db = DatabaseManager("data/test_line.db")
    today = datetime.now().strftime("%Y-%m-%d")

    test_db.insert_telemetry(line_speed=120.0, temperature=21.5, bottle_weight=500.4, defect_count=0, is_running=True)
    test_db.handle_alarm_state(alarm_code=1, alarm_name="Перегрев узла запайки", is_triggered=True)
    time.sleep(1.2)
    test_db.handle_alarm_state(alarm_code=1, alarm_name="Перегрев узла запайки", is_triggered=False)
    test_db.update_shift_stats(shift_date=today, shift_name="Смена 1 (День)", bottles_delta=50, downtime_delta=1.2)

    print("Сводка за день:", test_db.get_telemetry_summary(today))
    print("Анализ аварий:", test_db.get_downtime_by_reason(today))
    print("Статистика смены:", test_db.get_shift_stats(today))
