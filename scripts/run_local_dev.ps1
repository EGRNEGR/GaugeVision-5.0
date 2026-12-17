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

$null = New-Item -ItemType Directory -Force -Path $Logs
$incidentDb = Join-Path $Data 'incidents.db'
$overrides = @{
    PYTHONDONTWRITEBYTECODE = '1'
    PYTHONUTF8 = '1'
    GV5_LOCAL_STATE_DIR = $Data
    SQLITE_DB_PATH = $incidentDb
    CROP_ROOT = $Data
    INCIDENTS_DB_PATH = $incidentDb
    GAUGE_CV_CA_FILE = $Cert
    GAUGE_CV_URL = "https://127.0.0.1:$GaugeCvPort"
    SAFETY_CV_URL = "http://127.0.0.1:$SafetyCvPort"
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
    GAUGEVISION_MQTT_ENABLED = '0'
    GAUGEVISION_MODBUS_ENABLED = '0'
    GAUGEVISION_VISION_PROFILE = 'legacy'
    GAUGEVISION_YOLO = (Join-Path $Data 'no-yolo.pt')
    MQTT_HOST = $null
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
    $gaugeArgs = @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$GaugeCvPort") + $tls
    $safetyArgs = @('-m', 'uvicorn', 'services.safety_cv.api:app', '--host', '127.0.0.1', '--port', "$SafetyCvPort")
    $ragArgs = @('-m', 'uvicorn', 'services.doc_rag.api:app', '--host', '127.0.0.1', '--port', "$DocRagPort")
    $gatewayArgs = @('-m', 'uvicorn', 'gateway.main:app', '--host', '127.0.0.1', '--port', "$GatewayPort") + $tls
    $gaugeProcess = Start-LocalService 'gauge_cv' (Join-Path $Root 'services\gauge_cv') $gaugeArgs $GaugeCvPort
    $safetyProcess = Start-LocalService 'safety_cv' $Root $safetyArgs $SafetyCvPort
    $ragProcess = Start-LocalService 'doc_rag' $Root $ragArgs $DocRagPort
    $gatewayProcess = Start-LocalService 'gateway' $Root $gatewayArgs $GatewayPort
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

Write-Host "GaugeVision 5.0 running (LLM_BACKEND=mock). Logs: $Logs"
Write-Host 'On first use, accept the local HTTPS certificate in the browser.'
foreach ($path in @('/login', '/operator', '/supervisor', '/reduced', '/docs')) {
    Write-Host "$GatewayUrl$path"
}
Write-Host "Safety CV Swagger: http://127.0.0.1:$SafetyCvPort/docs"
Write-Host "FactRAG Swagger: http://127.0.0.1:$DocRagPort/docs"
Write-Host "To stop: Stop-Process -Id $($gaugeProcess.Id),$($safetyProcess.Id),$($ragProcess.Id),$($gatewayProcess.Id)"
