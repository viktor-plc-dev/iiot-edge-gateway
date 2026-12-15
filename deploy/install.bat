@echo off
chcp 65001 > nul
echo ====================================================
echo   Установка IIoT SCADA Edge Gateway
echo ====================================================

cd /d "%~dp0\.."

if not exist "venv" (
    echo [1/4] Создание виртуального окружения Python...
    python -m venv venv
)

echo [2/4] Установка зависимостей...
call venv\Scripts\pip.exe install --upgrade pip
call venv\Scripts\pip.exe install -r requirements.txt

echo [3/4] Регистрация автозапуска при включении ПК...
schtasks /create /tn "IIoT_SCADA_Gateway" /tr "cmd /c cd /d %CD% && %CD%\venv\Scripts\pythonw.exe -m run_system" /sc onstart /ru SYSTEM /f

echo [4/4] Запуск службы SCADA...
schtasks /run /tn "IIoT_SCADA_Gateway"

echo.
echo Готово! Система запущена и добавлена в автозагрузку.
echo Пульт оператора доступен в браузере: http://127.0.0.1:8000
pause
