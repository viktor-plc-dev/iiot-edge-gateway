import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "data/factory_line.db")
REPORTS_DIR = Path("reports")


def _style_header(ws, row_idx: int, col_count: int):
    """Оформление шапки таблицы в корпоративном стиле."""
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    thin_border = Border(
        left=Side(style="thin", color="D9D9D9"),
        right=Side(style="thin", color="D9D9D9"),
        top=Side(style="thin", color="D9D9D9"),
        bottom=Side(style="thin", color="D9D9D9"),
    )

    for col in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = thin_border


def _auto_fit_columns(ws):
    """Автоподбор ширины колонок под содержимое."""
    for col in ws.columns:
        max_length = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val = str(cell.value or "")
            if len(val) > max_length:
                max_length = len(val)
        ws.column_dimensions[col_letter].width = min(max_length + 4, 45)


def generate_shift_report(db_path: str = DB_PATH, hours: int = 12) -> Path:
    """
    Генерирует Excel-отчет за последние `hours` часов по схеме data/factory_line.db.
    """
    REPORTS_DIR.mkdir(exist_ok=True)
    now = datetime.now()
    shift_start = now - timedelta(hours=hours)
    shift_start_str = shift_start.strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:
        # 1. Аварии за период (фильтруем по start_time)
        alarms = conn.execute(
            """
            SELECT id, alarm_code, alarm_name, start_time, end_time, duration_sec, is_active
            FROM alarms
            WHERE start_time >= ? OR is_active = 1
            ORDER BY id ASC
            """,
            (shift_start_str,)
        ).fetchall()

        # 2. Телеметрия за период
        telemetry = conn.execute(
            """
            SELECT id, timestamp, line_speed, temperature, bottle_weight, defect_count, is_running
            FROM telemetry
            WHERE timestamp >= ?
            ORDER BY id DESC
            LIMIT 1000
            """,
            (shift_start_str,)
        ).fetchall()

        # 3. Сменная статистика (последние записи)
        shift_stats = conn.execute(
            "SELECT * FROM shift_stats ORDER BY id DESC LIMIT 5"
        ).fetchall()
    finally:
        conn.close()

    wb = Workbook()

    # ==========================================
    # ЛИСТ 1: СВОДКА СМЕНЫ
    # ==========================================
    ws_summary = wb.active
    ws_summary.title = "Сводка смены"

    ws_summary["A1"] = "ОТЧЕТ О РАБОТЕ ЛИНИИ РОЗЛИВА"
    ws_summary["A1"].font = Font(name="Calibri", size=14, bold=True, color="1F4E78")

    # Расчет суммарного простоя (включая активные незакрытые аварии)
    total_downtime_sec = 0.0
    active_alarms_count = 0

    for a in alarms:
        if a["is_active"]:
            active_alarms_count += 1
        if a["duration_sec"] is not None and not a["is_active"]:
            total_downtime_sec += float(a["duration_sec"])
        elif a["start_time"]:
            try:
                t_start = datetime.fromisoformat(str(a["start_time"]))
                t_end = (
                    datetime.fromisoformat(str(a["end_time"]))
                    if a["end_time"]
                    else now
                )
                total_downtime_sec += max(0.0, (t_end - t_start).total_seconds())
            except ValueError:
                pass

    total_downtime_min = round(total_downtime_sec / 60, 2)
    shift_duration_min = hours * 60
    availability_pct = round(max(0.0, (shift_duration_min - total_downtime_min) / shift_duration_min * 100), 1)

    # Расчет средней скорости и брака по телеметрии
    avg_speed = round(sum(r["line_speed"] for r in telemetry) / len(telemetry), 1) if telemetry else 0.0
    max_defects = max((r["defect_count"] for r in telemetry), default=0)

    summary_rows = [
        ("Показатель", "Значение"),
        ("Период отчета", f"{shift_start.strftime('%d.%m.%Y %H:%M')} — {now.strftime('%d.%m.%Y %H:%M')}"),
        ("Длительность периода (ч)", hours),
        ("Всего аварий за период", len(alarms)),
        ("Из них активных сейчас", active_alarms_count),
        ("Суммарное время простоев (мин)", total_downtime_min),
        ("Коэффициент доступности линии (%)", f"{availability_pct}%"),
        ("Средняя скорость линии (бут/мин)", avg_speed),
        ("Зафиксировано брака (счетчик)", max_defects),
        ("Записей телеметрии за период", len(telemetry)),
    ]

    for idx, (metric, value) in enumerate(summary_rows, start=3):
        ws_summary.cell(row=idx, column=1, value=metric)
        ws_summary.cell(row=idx, column=2, value=value)
        if idx == 3:
            _style_header(ws_summary, 3, 2)
        else:
            ws_summary.cell(row=idx, column=1).font = Font(bold=True)

    # Если есть данные в shift_stats — добавим их ниже на первый лист
    if shift_stats:
        start_row = len(summary_rows) + 5
        ws_summary.cell(row=start_row, column=1, value="СМЕННАЯ СТАТИСТИКА (shift_stats)").font = Font(
            name="Calibri", size=12, bold=True, color="1F4E78"
        )
        stat_headers = ["ID", "Дата смены", "Смена", "Всего бутылок", "Брак (шт)", "Простой (сек)"]
        ws_summary.append([])
        header_row_idx = start_row + 1
        for col_i, h in enumerate(stat_headers, start=1):
            ws_summary.cell(row=header_row_idx, column=col_i, value=h)
        _style_header(ws_summary, header_row_idx, len(stat_headers))

        for r_offset, st in enumerate(shift_stats, start=1):
            vals = [st["id"], st["shift_date"], st["shift_name"], st["total_bottles"], st["defect_bottles"], st["total_downtime_sec"]]
            for c_i, val in enumerate(vals, start=1):
                ws_summary.cell(row=header_row_idx + r_offset, column=c_i, value=val)

    _auto_fit_columns(ws_summary)

    # ==========================================
    # ЛИСТ 2: ЖУРНАЛ АВАРИЙ
    # ==========================================
    ws_alarms = wb.create_sheet(title="Журнал аварий")
    if alarms:
        headers = ["ID", "Код аварии", "Наименование", "Начало", "Окончание", "Длительность (сек)", "Статус"]
        ws_alarms.append(headers)
        _style_header(ws_alarms, 1, len(headers))

        active_fill = PatternFill(start_color="F8CBAD", end_color="F8CBAD", fill_type="solid")
        closed_fill = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")

        for row_idx, a in enumerate(alarms, start=2):
            status_text = "АКТИВНА" if a["is_active"] else "Устранена"
            end_text = a["end_time"] if a["end_time"] else "В работе..."
            dur_val = round(float(a["duration_sec"]), 1) if a["duration_sec"] is not None else "—"

            row_vals = [a["id"], a["alarm_code"], a["alarm_name"], a["start_time"], end_text, dur_val, status_text]
            ws_alarms.append(row_vals)

            fill_to_use = active_fill if a["is_active"] else closed_fill
            for col_idx in range(1, len(headers) + 1):
                ws_alarms.cell(row=row_idx, column=col_idx).fill = fill_to_use
    else:
        ws_alarms["A1"] = "За выбранный период аварий не зарегистрировано."

    _auto_fit_columns(ws_alarms)

    # ==========================================
    # ЛИСТ 3: ТЕЛЕМЕТРИЯ
    # ==========================================
    ws_tel = wb.create_sheet(title="Телеметрия")
    if telemetry:
        tel_headers = ["ID", "Время", "Скорость линии", "Температура (°C)", "Вес бутылки (г)", "Счетчик брака", "Статус работы"]
        ws_tel.append(tel_headers)
        _style_header(ws_tel, 1, len(tel_headers))

        for r in telemetry:
            ws_tel.append([
                r["id"],
                r["timestamp"],
                r["line_speed"],
                r["temperature"],
                r["bottle_weight"],
                r["defect_count"],
                "Работает" if r["is_running"] else "Остановлена",
            ])
    else:
        ws_tel["A1"] = "Данные телеметрии за выбранный период отсутствуют."

    _auto_fit_columns(ws_tel)

    filename = REPORTS_DIR / f"shift_report_{now.strftime('%Y%m%d_%H%M%S')}.xlsx"
    wb.save(filename)
    return filename


if __name__ == "__main__":
    report_path = generate_shift_report(hours=24)
    print(f"Отчет успешно сформирован: {report_path}")
