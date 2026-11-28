# Install OMLi for this Windows user: the dashboard, a local Qwen model, and a desktop icon.
#
# Run it from a checkout (setup\Install-OMLi.cmd), or download just this file and run:
#   powershell -NoProfile -ExecutionPolicy Bypass -File Install-OMLi.ps1
# It asks for what it needs: the install folder, an admin username and password, which agent
# subscriptions (Claude, Grok, Codex) to use if any, and an icon name.
# Re-running it is safe: finished steps are checked and skipped.
#
# Everything lands under the install folder: the code, Python, the model runtime and model, keys
# and logs. Downloads come from their official sources and are checked against pinned SHA256s.
# The local model runs on this machine and listens on 127.0.0.1 only. Agent subscriptions are
# optional; when chosen, those tools talk to their own vendors under your own sign-in.
#
# Windows PowerShell 5.1 compatible. Keep this file ASCII.
[CmdletBinding()]
param(
    [string]$InstallRoot,
    # A local folder to copy the code from instead of cloning (for testing a checkout).
    [string]$Source,
    [string]$RepoUrl = 'https://github.com/travmcwilliams/omli-core.git',
    [string]$Branch = 'main',
    [string]$ShortcutName,
    [switch]$NoShortcut,
    # Agent subscriptions to use without asking: any of claude, grok, codex (comma-separated),
    # 'all' or 'none'. Given this way, setup does not offer to sign in.
    [string]$Engines
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# ---- Pinned downloads (official sources) ------------------------------------------------------
$Pins = @{
    uv = @{
        Url    = 'https://github.com/astral-sh/uv/releases/download/0.13.10/uv-x86_64-pc-windows-msvc.zip'
        Sha256 = '297B3881FE1ADFB922BECC2C1613202ABB41DC83EA5FF43D472AA087CA1F8683'
        File   = 'tools\uv-0.13.10.zip'
    }
    koboldcpp = @{
        Url    = 'https://github.com/LostRuins/koboldcpp/releases/download/v1.125.1/koboldcpp-nocuda.exe'
        Sha256 = 'EB2BF8F8EF81745592C8A3D6032676871FFE708E17C6CD3E6698484B8605C5F4'
        File   = 'runtime\koboldcpp-nocuda.exe'
    }
    model = @{
        Url    = 'https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/resolve/f6d5376be1edb4d416d56da11e5397a961aca8ae/Qwen3.5-2B-Q4_K_M.gguf'
        Sha256 = 'AAF42C8B7C3CAB2BF3D69C355048D4A0EE9973D48F16C731C0520EE914699223'
        File   = 'models\Qwen3.5-2B-Q4_K_M.gguf'
    }
}
# The model id and port must match the local-qwen35-2b entry in packs/backlog/registry.yaml.
$ModelId = 'local-qwen35-2b'
$ModelPort = 5011
$DashboardPort = 8087
$PythonVersion = '3.12'
$NeedFreeGB = 6

function Write-Step([string]$text) { Write-Host ''; Write-Host "== $text" -ForegroundColor Cyan }
function Write-Ok([string]$text) { Write-Host "   $text" -ForegroundColor Green }

function Read-Default([string]$prompt, [string]$default) {
    $answer = Read-Host "$prompt [$default]"
    if ([string]::IsNullOrWhiteSpace($answer)) { return $default }
    return $answer.Trim()
}

function Get-Sha256([string]$path) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToUpper() }

# Download to <file>.part, check the hash, then move into place. A finished, verified file is kept.
function Get-Pinned([hashtable]$pin, [string]$root) {
    $dest = Join-Path $root $pin.File
    $name = Split-Path $dest -Leaf
    if ((Test-Path -LiteralPath $dest) -and ((Get-Sha256 $dest) -eq $pin.Sha256)) { Write-Ok "$name already downloaded and verified"; return $dest }
    New-Item -ItemType Directory -Force -Path (Split-Path $dest -Parent) | Out-Null
    $part = "$dest.part"
    Write-Host "   downloading $name ..."
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -L --fail --retry 3 --retry-delay 5 -C - -o $part $pin.Url
        if ($LASTEXITCODE -ne 0) { throw "Download failed for $name (curl exit $LASTEXITCODE). Re-run to resume." }
    } else {
        Invoke-WebRequest -Uri $pin.Url -OutFile $part -UseBasicParsing
    }
    $got = Get-Sha256 $part
    if ($got -ne $pin.Sha256) {
        Remove-Item -LiteralPath $part -Force
        throw "Checksum mismatch for $name (got $got). The file was deleted; nothing was installed."
    }
    Move-Item -LiteralPath $part -Destination $dest -Force
    Write-Ok "$name verified"
    return $dest
}

# Run a program whose stderr may carry harmless notes: in PowerShell 5.1 a redirected stderr line
# becomes an error record, which $ErrorActionPreference = 'Stop' would turn into a failure.
function Invoke-Quiet([scriptblock]$block) {
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try { & $block 2>$null } finally { $ErrorActionPreference = $old }
}

function Test-PortFree([int]$port) {
    -not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

# ---- 1. Where to install ------------------------------------------------------------------------
Write-Host 'OMLi setup' -ForegroundColor Cyan
Write-Host 'This installs the OMLi dashboard and a local AI model for this Windows user.'
Write-Host 'About 3 GB is downloaded. Nothing you type is sent anywhere.'

if (-not $InstallRoot) {
    $defaultRoot = if (Test-Path 'D:\') { 'D:\OMLi-user' } else { Join-Path $env:USERPROFILE 'OMLi' }
    $InstallRoot = Read-Default 'Install folder' $defaultRoot
}
$InstallRoot = [IO.Path]::GetFullPath($InstallRoot)
$drive = (Split-Path -Qualifier $InstallRoot).TrimEnd(':')
$freeGB = [math]::Round((Get-PSDrive -Name $drive).Free / 1GB, 1)
$repoDir = Join-Path $InstallRoot 'omli-core'
$fresh = -not (Test-Path (Join-Path $repoDir 'pyproject.toml'))
if ($fresh -and $freeGB -lt $NeedFreeGB) {
    throw "Drive ${drive}: has $freeGB GB free; setup needs about $NeedFreeGB GB. Pick another folder."
}
foreach ($d in 'tools', 'runtime', 'models', 'config', 'logs', 'temp') {
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallRoot $d) | Out-Null
}
# Keep every temporary and cache file on the install drive (the system drive may be small).
$env:TEMP = Join-Path $InstallRoot 'temp'
$env:TMP = $env:TEMP
$env:UV_CACHE_DIR = Join-Path $InstallRoot 'tools\uv-cache'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $InstallRoot 'tools\python'
$env:UV_NO_CONFIG = '1'
Write-Ok "installing into $InstallRoot ($freeGB GB free on ${drive}:)"

# ---- 2. The code ----------------------------------------------------------------------------------
Write-Step 'Getting the OMLi code'
if (-not $fresh) {
    Write-Ok "code already present at $repoDir (left as is)"
} elseif ($Source) {
    $Source = [IO.Path]::GetFullPath($Source)
    if (-not (Test-Path (Join-Path $Source 'pyproject.toml'))) { throw "$Source is not an OMLi checkout." }
    robocopy $Source $repoDir /E /NFL /NDL /NJH /NJS /NP /XD .git .venv venv var __pycache__ '*.egg-info' | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Copying from $Source failed (robocopy $LASTEXITCODE)." }
    Write-Ok "copied from $Source"
} elseif (Get-Command git -ErrorAction SilentlyContinue) {
    git clone --branch $Branch --depth 1 $RepoUrl $repoDir
    if ($LASTEXITCODE -ne 0) { throw "git clone failed for $RepoUrl." }
    Write-Ok "cloned $RepoUrl ($Branch)"
} else {
    # No git: take the branch as a zip from GitHub.
    $zipUrl = ($RepoUrl -replace '\.git$', '') + "/archive/refs/heads/$Branch.zip"
    $zip = Join-Path $env:TEMP 'omli-core.zip'
    Invoke-WebRequest -Uri $zipUrl -OutFile $zip -UseBasicParsing
    $unz = Join-Path $env:TEMP 'omli-core-unzip'
    if (Test-Path $unz) { Remove-Item -Recurse -Force $unz }
    Expand-Archive -LiteralPath $zip -DestinationPath $unz
    Move-Item -LiteralPath (Get-ChildItem $unz -Directory | Select-Object -First 1).FullName -Destination $repoDir
    Remove-Item -Force $zip; Remove-Item -Recurse -Force $unz
    Write-Ok "downloaded $zipUrl (git was not found)"
}

# ---- 3. Python and the dashboard's packages ------------------------------------------------------
Write-Step "Setting up Python $PythonVersion (private to this install)"
$uvZip = Get-Pinned $Pins.uv $InstallRoot
$uvDir = Join-Path $InstallRoot 'tools\uv'
$uv = Join-Path $uvDir 'uv.exe'
if (-not (Test-Path $uv)) { Expand-Archive -LiteralPath $uvZip -DestinationPath $uvDir -Force }
$venv = Join-Path $InstallRoot 'venv'
$python = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $python)) {
    # --no-bin / --no-registry: nothing outside the install folder (no PATH shim, no registry entry).
    & $uv python install $PythonVersion --no-bin --no-registry
    if ($LASTEXITCODE -ne 0) { throw 'Installing Python failed.' }
    & $uv venv --python $PythonVersion --managed-python $venv
    if ($LASTEXITCODE -ne 0) { throw 'Creating the Python environment failed.' }
}
Write-Host '   installing the dashboard packages (a few minutes the first time) ...'
# NumPy 2.4 and later need SSE4.2 (x86-64-v2). On an older CPU their DLL fails to load, so cap it.
Add-Type -Namespace OMLiSetup -Name Cpu -MemberDefinition '[DllImport("kernel32.dll")] public static extern bool IsProcessorFeaturePresent(uint feature);'
$pipExtra = @()
if (-not [OMLiSetup.Cpu]::IsProcessorFeaturePresent(38)) {
    $constraints = Join-Path $InstallRoot 'config\cpu-constraints.txt'
    Set-Content -LiteralPath $constraints -Value 'numpy<2.4' -Encoding ASCII
    $pipExtra = @('--constraint', $constraints)
    Write-Ok 'this CPU has no SSE4.2: using NumPy 2.3 (newer versions need it)'
}
& $uv pip install --python $python -e "$repoDir[dashboard]" @pipExtra --quiet
if ($LASTEXITCODE -ne 0) { throw 'Installing the dashboard packages failed.' }
$importErr = Join-Path $env:TEMP 'import-check.txt'
$old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
& $python -c "import omli.viz.server" 2> $importErr | Out-Null
$importCode = $LASTEXITCODE; $ErrorActionPreference = $old
if ($importCode -ne 0) {
    Get-Content -LiteralPath $importErr | Select-Object -Last 15 | ForEach-Object { Write-Host "   $_" -ForegroundColor Yellow }
    throw 'The dashboard does not import; the last lines of the error are shown above.'
}
Write-Ok 'Python and packages ready'

# ---- 4. Local model ------------------------------------------------------------------------------
Write-Step 'Downloading the local model (KoboldCpp runtime + Qwen 3.5 2B, about 1.4 GB)'
$kobold = Get-Pinned $Pins.koboldcpp $InstallRoot
$gguf = Get-Pinned $Pins.model $InstallRoot
$adapter = Join-Path $InstallRoot 'config\qwen-no-thinking.json'
Copy-Item -LiteralPath (Join-Path $repoDir 'setup\qwen-no-thinking.json') -Destination $adapter -Force

# A per-install key so only this user's dashboard can call the model. Stored encrypted for this
# Windows user (DPAPI); never printed.
$keyPath = Join-Path $InstallRoot 'config\qwen-key.dpapi'
if (-not (Test-Path $keyPath)) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $plain = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
    ConvertTo-SecureString -String $plain -AsPlainText -Force | ConvertFrom-SecureString | Set-Content -LiteralPath $keyPath -Encoding ASCII
    $plain = $null; $bytes = $null
    Write-Ok 'model key created (encrypted for this Windows user)'
} else { Write-Ok 'model key already present' }

# ---- 5. Dashboard admin account ------------------------------------------------------------------
Write-Step 'Dashboard admin account'
Push-Location $repoDir
try {
    $existing = @(Invoke-Quiet { & $python -m omli.identity list })
    $admins = @($existing | Where-Object { $_ -match '\s(\S+)\s+admin' })
    if ($admins.Count -gt 0) {
        Write-Ok 'an admin account already exists (left as is)'
    } else {
        for ($ask = 1; ; $ask++) {
            if ($ask -gt 5) { throw 'No valid admin username was entered.' }
            $user = Read-Host 'Admin username (letters, digits, . _ -)'
            if ($user -match '^[A-Za-z0-9._-]{2,32}$') { break }
            Write-Host '   2 to 32 characters: letters, digits, dot, underscore or dash.' -ForegroundColor Yellow
        }
        Write-Host '   Choose a password. It is typed twice and not shown.'
        for ($try = 1; $try -le 3; $try++) {
            & $python -m omli.identity create-admin $user
            if ($LASTEXITCODE -eq 0) { break }
            if ($try -eq 3) { throw 'The admin account was not created.' }
            Write-Host '   Try again.' -ForegroundColor Yellow
        }
        Write-Ok "admin account $user created"
    }
} finally { Pop-Location }

# ---- 6. Agent subscriptions (optional) ---------------------------------------------------------
Write-Step 'Agent subscriptions (optional)'
Write-Host '   OMLi can also drive agent tools you already subscribe to: Claude, Grok and Codex.'
Write-Host '   They run agent terminals and agent tasks. The dashboard chat keeps using the local model.'
Write-Host '   OMLi tries Claude first, then Codex, then Grok, and skips any that is not installed or'
Write-Host '   not signed in.'
$engineInfo = [ordered]@{
    claude = @{ Name = 'Claude (Claude Code)'; Install = 'irm https://claude.ai/install.ps1 | iex'; Login = @('auth', 'login') }
    grok   = @{ Name = 'Grok (Grok CLI)'; Install = 'see https://x.ai/cli for the installer'; Login = @('login') }
    codex  = @{ Name = 'Codex (OpenAI Codex CLI)'; Install = 'npm install -g @openai/codex   (needs Node.js)'; Login = @('login') }
}
function ConvertTo-EngineList([string]$text) {
    $t = "$text".Trim().ToLower()
    if ($t -eq '' -or $t -eq 'none') { return ,@() }
    if ($t -eq 'all') { return ,@($engineInfo.Keys) }
    $names = @($t -split '[,\s]+' | Where-Object { $_ })
    foreach ($n in $names) { if (-not $engineInfo.Contains($n)) { return $null } }
    return ,@($engineInfo.Keys | Where-Object { $names -contains $_ })
}
$askLogin = -not $PSBoundParameters.ContainsKey('Engines')
if ($askLogin) {
    for ($ask = 1; ; $ask++) {
        if ($ask -gt 5) { Write-Host '   No valid answer; no agent subscriptions set up.' -ForegroundColor Yellow; $chosen = @(); break }
        $chosen = ConvertTo-EngineList (Read-Host 'Which do you have? Type claude, grok, codex (comma-separated), all, or press Enter for none')
        if ($null -ne $chosen) { break }
        Write-Host '   Use the names claude, grok and codex, or all, or none.' -ForegroundColor Yellow
    }
} else {
    $chosen = ConvertTo-EngineList $Engines
    if ($null -eq $chosen) { throw "-Engines takes claude, grok, codex (comma-separated), all or none; got '$Engines'." }
}
$engineState = [ordered]@{}
foreach ($e in $chosen) {
    $info = $engineInfo[$e]
    $cmd = Get-Command $e -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) {
        Write-Host "   $($info.Name) is not installed. Install it with:" -ForegroundColor Yellow
        Write-Host "      $($info.Install)"
        Write-Host '   then run setup again (finished steps are skipped).'
        $engineState[$e] = 'not installed'
        continue
    }
    Write-Ok "$($info.Name) found: $($cmd.Source)"
    $engineState[$e] = 'installed'
    if ($askLogin) {
        $yes = Read-Default "Sign in to $($info.Name) with your subscription now? (y/n)" 'y'
        if ($yes -match '^[Yy]') {
            $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
            & $cmd.Source @($info.Login)
            $code = $LASTEXITCODE; $ErrorActionPreference = $old
            if ($code -eq 0) { Write-Ok "$($info.Name): sign-in finished" }
            else { Write-Host "   $($info.Name): sign-in did not finish (exit $code). You can run '$e $($info.Login -join ' ')' later." -ForegroundColor Yellow }
        }
    }
}
if ($chosen.Count -eq 0) { Write-Ok 'none chosen; OMLi uses only the local model (run setup again to add one)' }

# ---- 7. Settings + desktop icon ------------------------------------------------------------------
Write-Step 'Saving settings'
$threads = [math]::Max(1, [math]::Min(8, [Environment]::ProcessorCount - 2))
$config = [ordered]@{
    install_root   = $InstallRoot
    repo           = $repoDir
    python         = $python
    koboldcpp      = $kobold
    koboldcpp_sha256 = $Pins.koboldcpp.Sha256
    model          = $gguf
    model_sha256   = $Pins.model.Sha256
    adapter        = $adapter
    key            = $keyPath
    model_id       = $ModelId
    model_port     = $ModelPort
    dashboard_port = $DashboardPort
    threads        = $threads
    logs           = (Join-Path $InstallRoot 'logs')
    engines        = $engineState
}
$configPath = Join-Path $InstallRoot 'config\omli-install.json'
$config | ConvertTo-Json | Set-Content -LiteralPath $configPath -Encoding UTF8
Write-Ok "settings saved to $configPath"

$launcher = Join-Path $repoDir 'setup\Start-OMLi.ps1'
if (-not $NoShortcut) {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $shell = New-Object -ComObject WScript.Shell
    if (-not $ShortcutName) { $ShortcutName = 'OMLi' }
    while ($true) {
        $lnkPath = Join-Path $desktop "$ShortcutName.lnk"
        if (-not (Test-Path $lnkPath)) { break }
        if ($shell.CreateShortcut($lnkPath).Arguments -like "*$launcher*") { break }  # ours: refresh it
        Write-Host "   A different '$ShortcutName' icon is already on the desktop; it is left alone." -ForegroundColor Yellow
        $ShortcutName = Read-Default 'Name for the new icon' 'OMLi (new)'
    }
    $lnk = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`" -Config `"$configPath`""
    $lnk.WorkingDirectory = $repoDir
    $lnk.IconLocation = (Join-Path $env:SystemRoot 'System32\shell32.dll') + ',13'
    $lnk.Description = 'Start OMLi (dashboard + local model)'
    $lnk.Save()
    Write-Ok "desktop icon: $ShortcutName"
}

Write-Step 'Done'
if ($NoShortcut) { Write-Host "Start OMLi with: powershell -NoProfile -ExecutionPolicy Bypass -File `"$launcher`" -Config `"$configPath`"" }
else { Write-Host "Double-click the '$ShortcutName' icon to start OMLi. The first start loads the model (about a minute)." }
Write-Host "The dashboard opens at http://127.0.0.1:$DashboardPort/ ; sign in with the admin account you just made."
foreach ($p in $DashboardPort, $ModelPort) {
    if (-not (Test-PortFree $p)) { Write-Host "Note: port $p is in use right now; close whatever holds it before starting OMLi." -ForegroundColor Yellow }
}
