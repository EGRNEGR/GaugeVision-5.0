<#
GaugeVision AI — запуск сервиса под управлением диспетчера служб Windows (обёртка процесса).
Скрипт НЕ устанавливает службу: его вызывает обёртка службы (WinSW, см. gaugevision-service.xml).

  1. загружает профиль (deploy/profiles/<profile>.env) и файл секретов объекта (вне репозитория,
     доступ только учётной записи службы) в окружение процесса;
  2. задаёт защитные переменные процесса (OPENCV_IO_MAX_IMAGE_PIXELS, YOLO_OFFLINE) до импорта OpenCV;
  3. выполняет scripts/diagnose_env.py для профиля: ошибки конфигурации останавливают запуск с кодом 1
     (диспетчер служб фиксирует отказ, а не «тихий» запуск с небезопасными значениями);
  4. запускает run.py в текущем процессе (код выхода сервиса = код выхода run.py).

Пример ручной проверки без службы:
  powershell -ExecutionPolicy Bypass -File deploy\windows\run_service.ps1 -Profile edge -SecretsFile D:\gv\secrets.env -DryRun
#>
param(
    [ValidateSet("demo", "edge", "industrial")] [string]$Profile = "edge",
    [string]$SecretsFile = "",
    [string]$Python = "",
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $Python) { $Python = Join-Path $Root ".venv\Scripts\python.exe" }
if (-not (Test-Path $Python)) { throw "Не найден интерпретатор окружения сервиса: $Python" }

function Import-EnvFile([string]$Path) {
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith("#")) { continue }
        $i = $t.IndexOf("=")
        if ($i -lt 1) { throw "Строка без '=' в ${Path}: $t" }
        [Environment]::SetEnvironmentVariable($t.Substring(0, $i).Trim(), $t.Substring($i + 1).Trim(), "Process")
    }
}

Import-EnvFile (Join-Path $Root "deploy\profiles\$Profile.env")
if ($SecretsFile) {
    if (-not (Test-Path -LiteralPath $SecretsFile)) { throw "Файл секретов не найден: $SecretsFile" }
    Import-EnvFile $SecretsFile
}
if (-not $env:OPENCV_IO_MAX_IMAGE_PIXELS) { $env:OPENCV_IO_MAX_IMAGE_PIXELS = "16777216" }
$env:YOLO_OFFLINE = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"

Push-Location $Root
try {
    & $Python -B scripts\diagnose_env.py --profile $Profile --skip-device
    if ($LASTEXITCODE -ne 0) { Write-Error "Диагностика окружения нашла ошибки (код $LASTEXITCODE) — запуск остановлен"; exit 1 }
    if ($DryRun) { Write-Host "DryRun: диагностика пройдена, сервис не запускается"; exit 0 }
    $hostArg = if ($env:GAUGEVISION_HOST) { $env:GAUGEVISION_HOST } else { "0.0.0.0" }
    $portArg = if ($env:GAUGEVISION_PORT) { $env:GAUGEVISION_PORT } else { "8443" }
    & $Python -B run.py --host $hostArg --port $portArg
    exit $LASTEXITCODE
} finally { Pop-Location }
