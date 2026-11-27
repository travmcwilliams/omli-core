# Start OMLi: the local Qwen model (KoboldCpp, CPU) and the dashboard, then open the browser.
# The desktop icon made by Install-OMLi.ps1 runs this. Keep the window open while you use OMLi;
# closing it (or Ctrl+C) stops both. Both listen on 127.0.0.1 only.
#
# Windows PowerShell 5.1 compatible. Keep this file ASCII.
param(
    [Parameter(Mandatory = $true)][string]$Config,
    [switch]$Headless
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$c = Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json
$dashUrl = "http://127.0.0.1:$($c.dashboard_port)/"
$statePath = Join-Path $c.install_root 'config\running.json'
Set-Location -LiteralPath $c.repo
Write-Host 'Starting OMLi. The first model load can take a minute.'

# Already running from this install? Just open it.
$dashUp = Get-NetTCPConnection -LocalPort $c.dashboard_port -State Listen -ErrorAction SilentlyContinue
$modelUp = Get-NetTCPConnection -LocalPort $c.model_port -State Listen -ErrorAction SilentlyContinue
if ($dashUp -or $modelUp) {
    if ($dashUp -and $modelUp -and (Test-Path $statePath)) {
        $state = Get-Content $statePath -Raw | ConvertFrom-Json
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($state.supervisor_pid)" -ErrorAction SilentlyContinue
        if ($owner -and $owner.CommandLine -like "*$Config*") {
            if (-not $Headless) { Start-Process $dashUrl }
            Write-Host "OMLi is already running at $dashUrl"
            exit 0
        }
    }
    throw "Port $($c.dashboard_port) or $($c.model_port) is already in use by another program. Close it and try again."
}

Write-Host 'Checking the model runtime and model files...'
if ((Get-FileHash -LiteralPath $c.koboldcpp -Algorithm SHA256).Hash -ne $c.koboldcpp_sha256) { throw 'Model runtime checksum mismatch. Re-run setup.' }
if ((Get-FileHash -LiteralPath $c.model -Algorithm SHA256).Hash -ne $c.model_sha256) { throw 'Model file checksum mismatch. Re-run setup.' }

$secure = (Get-Content -LiteralPath $c.key -Raw).Trim() | ConvertTo-SecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $apiKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }

$env:TEMP = Join-Path $c.install_root 'temp'
$env:TMP = $env:TEMP
$env:OMLI_NO_AUTH = ''
$env:OMLI_LOG_COLLECT_INTERVAL = '0'
$env:OMLI_MINDMAP_MODEL = $c.model_id
$env:OMLI_MINDMAP_LADDER = $c.model_id
# Use the fastest CPU code path this processor supports: --failsafe (no AVX at all) is about
# ten times slower, so it is only for processors that need it.
Add-Type -Namespace OMLi -Name Cpu -MemberDefinition '[DllImport("kernel32.dll")] public static extern bool IsProcessorFeaturePresent(uint feature);'
if ([OMLi.Cpu]::IsProcessorFeaturePresent(40)) { $cpuMode = '' }              # AVX2
elseif ([OMLi.Cpu]::IsProcessorFeaturePresent(39)) { $cpuMode = '--noavx2 ' } # AVX only
else { $cpuMode = '--failsafe ' }
# Without AVX the model needs minutes to read a chat prompt: give the chat 300 s instead of the
# 60 s default, and every core instead of leaving two free.
$threads = $c.threads
$env:OMLI_CHAT_TIMEOUT_S = ''
if ($cpuMode -eq '--failsafe ') {
    $threads = [Environment]::ProcessorCount
    $env:OMLI_CHAT_TIMEOUT_S = '300'
    Write-Host "This CPU has no AVX, so answers are slow (a few minutes). Using all $threads cores."
}
$model = $null
$dashboard = $null
try {
    Write-Host 'Loading Qwen on the CPU and starting the dashboard...'
    $env:KCPP_PASSWORD = $apiKey
    $modelArgs = "--model `"$($c.model)`" --usecpu $cpuMode--gpulayers 0 --threads $threads " +
                 "--contextsize 2048 --host 127.0.0.1 --port $($c.model_port) " +
                 "--chatcompletionsadapter `"$($c.adapter)`" --defaultgenamt 64 --genlimit 128"
    $model = Start-Process -FilePath $c.koboldcpp -ArgumentList $modelArgs -WorkingDirectory $c.install_root `
        -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $c.logs 'model.out.txt') -RedirectStandardError (Join-Path $c.logs 'model.err.txt')
    $env:KCPP_PASSWORD = ''
    # The registry entry names this variable (api_key_env); the dashboard reads it per call.
    $env:LOCAL_QWEN_API_KEY = $apiKey
    $dashboard = Start-Process -FilePath $c.python -ArgumentList @('-m', 'omli.viz', '--host', '127.0.0.1', '--port', "$($c.dashboard_port)") `
        -WorkingDirectory $c.repo -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $c.logs 'dashboard.out.txt') -RedirectStandardError (Join-Path $c.logs 'dashboard.err.txt')
    $env:LOCAL_QWEN_API_KEY = ''

    $ready = $false
    for ($i = 0; $i -lt 120; $i++) {
        if ($model.HasExited -or $dashboard.HasExited) { throw "A service stopped during startup; see the logs in $($c.logs)." }
        try {
            $null = Invoke-WebRequest "${dashUrl}login" -UseBasicParsing -TimeoutSec 2
            $null = Invoke-RestMethod "http://127.0.0.1:$($c.model_port)/api/v1/model" -Headers @{ Authorization = "Bearer $apiKey" } -TimeoutSec 2
            $ready = $true
            break
        } catch { Start-Sleep -Seconds 2 }
    }
    if (-not $ready) { throw "Startup timed out; see the logs in $($c.logs)." }
    $apiKey = $null
    @{ supervisor_pid = $PID; model_pid = $model.Id; dashboard_pid = $dashboard.Id; started = (Get-Date -Format o) } |
        ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8
    if (-not $Headless) { Start-Process $dashUrl }
    Write-Host "OMLi is ready at $dashUrl"
    Write-Host 'The model runs locally on the CPU. Keep this window open; closing it stops OMLi.'
    while (-not $model.HasExited -and -not $dashboard.HasExited) { Start-Sleep -Seconds 2 }
    Write-Host 'A service stopped; shutting down.'
} finally {
    foreach ($p in @($dashboard, $model)) {
        if ($p) {
            Get-CimInstance Win32_Process -Filter "ParentProcessId=$($p.Id)" -ErrorAction SilentlyContinue |
                ForEach-Object { Stop-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
            Stop-Process -Id $p.Id -ErrorAction SilentlyContinue
        }
    }
    Remove-Item -LiteralPath $statePath -ErrorAction SilentlyContinue
    $env:LOCAL_QWEN_API_KEY = ''
    $env:KCPP_PASSWORD = ''
    $env:OMLI_CHAT_TIMEOUT_S = ''
    $apiKey = $null
}
