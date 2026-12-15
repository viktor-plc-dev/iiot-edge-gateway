# Запуск от имени Администратора!
# Предварительно скачайте nssm.exe и положите его в C:\nssm\nssm.exe (или укажите свой путь)

$ServiceName = "IIoT_SCADA_Gateway"
$ProjectDir = "C:\Temp\iiot_edge_gateway"
$PythonExe = "$ProjectDir\venv\Scripts\python.exe"
$NssmExe = "C:\nssm\nssm.exe"

if (-Not (Test-Path $NssmExe)) {
    Write-Error "Не найден $NssmExe. Скачайте NSSM и распакуйте в C:\nssm\"
    exit 1
}

& $NssmExe install $ServiceName $PythonExe "-m run_system"
& $NssmExe set $ServiceName AppDirectory $ProjectDir
& $NssmExe set $ServiceName DisplayName "IIoT SCADA Edge Gateway (INVT + Web HMI)"
& $NssmExe set $ServiceName Description "Промышленный шлюз сбора данных Modbus RTU/TCP, MQTT, Web HMI и Telegram-уведомлений"
& $NssmExe set $ServiceName Start SERVICE_AUTO_START
& $NssmExe set $ServiceName AppStdout "$ProjectDir\logs\service_stdout.log"
& $NssmExe set $ServiceName AppStderr "$ProjectDir\logs\service_stderr.log"
& $NssmExe set $ServiceName AppRotateFiles 1
& $NssmExe set $ServiceName AppRotateBytes 5242880

Write-Host "Служба $ServiceName успешно установлена! Запуск..." -ForegroundColor Green
& $NssmExe start $ServiceName
