FROM python:3.11-slim

# Отключаем буферизацию вывода (логи сразу видны в docker logs) и .pyc файлы
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Moscow

WORKDIR /app

# Устанавливаем curl для healthcheck и tzdata для корректного времени смен
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Сначала ставим зависимости (кэшируется Docker-слоем при правках кода)
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Копируем исходный код и шаблоны конфигураций
COPY src/ ./src/
COPY configs/ ./configs/
COPY report_generator.py .
COPY run_system.py .

# Создаём рабочие директории для томов (БД, логи, Excel-отчёты)
RUN mkdir -p /app/data /app/logs /app/reports

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -f http://127.0.0 || exit 1

CMD ["python", "-m", "run_system"]
