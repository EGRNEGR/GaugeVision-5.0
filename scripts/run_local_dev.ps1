[CmdletBinding()]
param(
    [string]$Python = 'C:\C1\GaugeVS\.venv\Scripts\python.exe',
    [ValidateRange(1, 65535)][int]$GatewayPort = 8000,
    [ValidateRange(1, 65535)][int]$GaugeCvPort = 8443,
    [ValidateRange(1, 65535)][int]$SafetyCvPort = 8002,
    [ValidateRange(1, 65535)][int]$DocRagPort = 8003
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Data = Join-Path $Root 'gateway\data\local-dev'
$Crops = Join-Path $Data 'crops'
$Logs = Join-Path $Data 'logs'
$Cert = Join-Path $Data 'certs\cert.pem'
$Key = Join-Path $Data 'certs\key.pem'
$GatewayUrl = "https://127.0.0.1:$GatewayPort"

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python not found at $Python"
}
$ports = @($GatewayPort, $GaugeCvPort, $SafetyCvPort, $DocRagPort)
if (($ports | Select-Object -Unique).Count -ne 4) {
    throw 'Each service needs a distinct port.'
}
foreach ($port in $ports) {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $port)
    try { $listener.Start() } catch { throw "Loopback port $port is already in use or unavailable." }
    finally { $listener.Stop() }
}

$null = New-Item -ItemType Directory -Force -Path $Logs, $Crops
$incidentDb = Join-Path $Data 'incidents.db'

# Detect local MQTT broker (e.g. docker compose up -d mosquitto) for live gauge_cv/safety_cv -> gateway delivery
$mqttHost = $env:MQTT_HOST
if (-not $mqttHost) { $mqttHost = '127.0.0.1' }
$mqttUser = $env:MQTT_USERNAME
$mqttPassword = $env:MQTT_PASSWORD
if ($mqttHost -in @('127.0.0.1', 'localhost') -and -not $mqttUser -and -not $mqttPassword) {
    $mqttUser = 'gaugevision'
    $mqttPassword = 'gv-local-dev'
}
$mqttPort = 1883
if ($env:MQTT_PORT -and ($env:MQTT_PORT -as [int])) { $mqttPort = [int]$env:MQTT_PORT }
$mqttReachable = $false
$mqttProbe = [Net.Sockets.TcpClient]::new()
try {
    $ar = $mqttProbe.BeginConnect($mqttHost, $mqttPort, $null, $null)
    if ($ar.AsyncWaitHandle.WaitOne(250, $false) -and $mqttProbe.Connected) {
        $mqttProbe.EndConnect($ar)
        $mqttReachable = $true
    }
} catch {
    $mqttReachable = $false
} finally {
    $mqttProbe.Dispose()
}

$overrides = @{
    PYTHONDONTWRITEBYTECODE = '1'
    PYTHONUTF8 = '1'
    GV5_LOCAL_STATE_DIR = $Data
    SQLITE_DB_PATH = $incidentDb
    CROP_ROOT = $Crops
    INCIDENTS_DB_PATH = $incidentDb
    GATEWAY_URL = $GatewayUrl
    GATEWAY_ALLOW_DEFAULT_PASSWORDS = '1'
    SSL_CERT_FILE = $Cert
    GATEWAY_CA_FILE = $Cert
    GAUGE_CV_CA_FILE = $Cert
    GAUGE_CV_URL = "https://127.0.0.1:$GaugeCvPort"
    SAFETY_CV_URL = "http://127.0.0.1:$SafetyCvPort"
    SAFETY_CV_OUTBOX_DB = (Join-Path $Data 'safety_outbox.sqlite3')
    DOC_RAG_URL = "http://127.0.0.1:$DocRagPort"
    VLM_BACKEND = 'mock'
    GAUGEVISION_DB = (Join-Path $Data 'gauge-demo.db')
    GAUGEVISION_SF_DB = (Join-Path $Data 'store_forward.db')
    GAUGEVISION_HARD_CASES_DIR = (Join-Path $Data 'hard_cases')
    GAUGEVISION_VIDEOS_DIR = (Join-Path $Data 'videos')
    GAUGEVISION_DEMO = '1'
    GAUGEVISION_LAN_IP = '127.0.0.1'
    GAUGEVISION_PORT = "$GaugeCvPort"
    GAUGEVISION_AUTH_REQUIRED = '0'
    GAUGEVISION_MQTT_ENABLED = $(if ($mqttReachable) { '1' } else { '0' })
    GAUGEVISION_MQTT_HOST = $(if ($mqttReachable) { $mqttHost } else { '127.0.0.1' })
    GAUGEVISION_MQTT_PORT = "$mqttPort"
    GAUGEVISION_MQTT_USERNAME = $mqttUser
    GAUGEVISION_MQTT_PASSWORD = $mqttPassword
    GAUGEVISION_MQTT_TOPIC_PREFIX = 'gaugevision/v1'
    GAUGEVISION_MQTT_ALLOW_PLAINTEXT = '1'
    GAUGEVISION_MODBUS_ENABLED = '0'
    GAUGEVISION_VISION_PROFILE = 'legacy'
    GAUGEVISION_YOLO = (Join-Path $Data 'no-yolo.pt')
    MQTT_HOST = $(if ($mqttReachable) { $mqttHost } else { $null })
    MQTT_PORT = "$mqttPort"
    MQTT_USERNAME = $mqttUser
    MQTT_PASSWORD = $mqttPassword
    MQTT_TOPIC_PREFIX = 'gaugevision/v1'
    LLM_BACKEND = 'mock'
    RAG_LLM_BACKEND = 'mock'
    RAG_MODE = 'development'
    RAG_ALLOW_FALLBACK = 'true'
    RAG_MODEL_DEVICE = 'cpu'
    RAG_DOCUMENT_ROOT = (Join-Path $Data 'documents')
    RAG_QDRANT_PATH = (Join-Path $Data 'rag-index')
    RAG_EMBEDDING_MODEL_PATH = (Join-Path $Data 'no-embedding')
    RAG_RERANKER_MODEL_PATH = (Join-Path $Data 'no-reranker')
    RAG_NLI_MODEL_PATH = (Join-Path $Data 'no-nli')
}

function Start-LocalService([string]$Name, [string]$Directory, [string[]]$Arguments, [int]$Port) {
    $process = Start-Process -FilePath $Python -WorkingDirectory $Directory -ArgumentList $Arguments `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $Logs "$Name.out.log") `
        -RedirectStandardError (Join-Path $Logs "$Name.err.log")
    $processes.Add($process)
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    do {
        if ($process.HasExited) { break }
        $connection = [Net.Sockets.TcpClient]::new()
        try {
            $connection.Connect('127.0.0.1', $Port)
            return $process
        } catch [Net.Sockets.SocketException] {
            Start-Sleep -Milliseconds 250
        } finally {
            $connection.Dispose()
        }
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "$Name failed to start. See $(Join-Path $Logs "$Name.err.log")."
}

function Wait-GatewayHealth([string]$HealthUrl, [string]$CaFile, [System.Diagnostics.Process]$Process) {
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    $code = @"
import json, ssl, sys, urllib.request
ctx = ssl.create_default_context(cafile=sys.argv[2])
with urllib.request.urlopen(sys.argv[1], context=ctx, timeout=2) as resp:
    data = json.loads(resp.read().decode('utf-8'))
    sys.exit(0 if resp.status == 200 and data.get('status') == 'ok' else 1)
"@
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($Process.HasExited) {
            throw "gateway exited prematurely. See $(Join-Path $Logs 'gateway.err.log')."
        }
        $code | & $Python - $HealthUrl $CaFile 2>$null
        if ($LASTEXITCODE -eq 0) {
            return
        }
        Start-Sleep -Milliseconds 300
    }
    throw "gateway /health did not become ready at $HealthUrl. See $(Join-Path $Logs 'gateway.err.log')."
}

$saved = @{}
$processes = [System.Collections.Generic.List[System.Diagnostics.Process]]::new()
Push-Location -LiteralPath $Root
try {
    # Reuse an existing local dependency directory when the supplied venv is missing gateway packages.
    $legacyDeps = Join-Path $Root 'gateway\.t08-check\packages'
    $saved['PYTHONPATH'] = [Environment]::GetEnvironmentVariable('PYTHONPATH', 'Process')
    foreach ($name in $overrides.Keys) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $overrides[$name], 'Process')
    }
    & $Python -c "import importlib.util, sys; sys.exit(not all(importlib.util.find_spec(name) for name in ('jwt', 'aiomqtt')))"
    if ($LASTEXITCODE -ne 0 -and (Test-Path -LiteralPath $legacyDeps -PathType Container)) {
        $env:PYTHONPATH = (@($legacyDeps, $saved['PYTHONPATH']) | Where-Object { $_ }) -join [IO.Path]::PathSeparator
    }
    & $Python -c 'import aiomqtt, aiosqlite, cryptography, cv2, docx, fastapi, httpx, jwt, uvicorn'
    if ($LASTEXITCODE -ne 0) { throw 'Required dependencies are missing from the supplied interpreter.' }

    @'
import os
from pathlib import Path
from services.gauge_cv.app import cert_gen, config

certs = Path(os.environ['GV5_LOCAL_STATE_DIR']) / 'certs'
config.CERT_FILE = certs / 'cert.pem'
config.KEY_FILE = certs / 'key.pem'
cert_gen.ensure_certs()
'@ | & $Python -
    if ($LASTEXITCODE -ne 0) { throw 'Could not prepare the loopback HTTPS certificate.' }

    $tls = @('--ssl-certfile', ('"{0}"' -f $Cert), '--ssl-keyfile', ('"{0}"' -f $Key))
    $gatewayArgs = @('-m', 'uvicorn', 'gateway.main:app', '--host', '127.0.0.1', '--port', "$GatewayPort") + $tls
    $ragArgs = @('-m', 'uvicorn', 'services.doc_rag.api:app', '--host', '127.0.0.1', '--port', "$DocRagPort")
    $gaugeArgs = @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$GaugeCvPort") + $tls
    $safetyArgs = @('-m', 'uvicorn', 'services.safety_cv.api:app', '--host', '127.0.0.1', '--port', "$SafetyCvPort")

    # 1. Start Gateway first and wait for /health so 001_init.sql creates the incidents table before doc_rag/safety_cv start.
    $gatewayProcess = Start-LocalService 'gateway' $Root $gatewayArgs $GatewayPort
    Wait-GatewayHealth "$GatewayUrl/health" $Cert $gatewayProcess

    # 2. Start downstream services.
    $ragProcess = Start-LocalService 'doc_rag' $Root $ragArgs $DocRagPort
    $gaugeProcess = Start-LocalService 'gauge_cv' (Join-Path $Root 'services\gauge_cv') $gaugeArgs $GaugeCvPort
    $safetyProcess = Start-LocalService 'safety_cv' $Root $safetyArgs $SafetyCvPort
} catch {
    foreach ($process in $processes) {
        if (-not $process.HasExited) { Stop-Process -InputObject $process -ErrorAction SilentlyContinue }
    }
    throw
} finally {
    foreach ($name in $saved.Keys) {
        [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')
    }
    Pop-Location
}

Write-Host "GaugeVision 5.0 running (LLM_BACKEND=mock, CROP_ROOT=$Crops). Logs: $Logs"
if ($mqttReachable) {
    Write-Host "Live MQTT delivery enabled: ${mqttHost}:${mqttPort} (prefix=gaugevision/v1)"
} else {
    Write-Host "MQTT broker not detected on ${mqttHost}:${mqttPort}; gauge_cv uses Store-and-Forward local bus (safety_cv delivers via HTTP to $GatewayUrl)."
}
Write-Host 'On first use, accept the local HTTPS certificate in the browser.'
foreach ($path in @('/login', '/operator', '/supervisor', '/reduced', '/docs')) {
    Write-Host "$GatewayUrl$path"
}
Write-Host "Safety CV Swagger: http://127.0.0.1:$SafetyCvPort/docs"
Write-Host "FactRAG Swagger: http://127.0.0.1:$DocRagPort/docs"
Write-Host "To stop: Stop-Process -Id $($gatewayProcess.Id),$($ragProcess.Id),$($gaugeProcess.Id),$($safetyProcess.Id)"
