<#
.SYNOPSIS
    Launch Freefall on Windows with Drive mode, Thai/English push-to-talk voice,
    local faster-whisper STT (RTX 3050 int8) with Groq fallback, and OpenCode Go brain.

.EXAMPLE
    # Default: Voice Drive mode (hold Ctrl+Shift+Space to talk, Esc twice to stop)
    .\scripts\start-freefall-drive.ps1

    # Single text test in dry-run mode
    .\scripts\start-freefall-drive.ps1 -Mode dry-run -Text "open Notepad"

    # Private single-app Drive test with Notepad
    .\scripts\start-freefall-drive.ps1 -Mode drive -Private notepad -Text "type hello"
#>
param(
    [ValidateSet("drive", "background", "dry-run", "guide")]
    [string]$Mode = "drive",
    [string]$Text = "",
    [string]$Private = "",
    [string]$PttHotkey = "alt",
    [switch]$HandsFree,
    [switch]$Live,
    [string]$LiveProvider = "",
    [switch]$LiveSpeak,
    [int]$Seconds = 90,
    [int]$BrainPort = 8765,
    [int]$WhisperPort = 8178,
    [switch]$SkipLocalStt,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$BrainPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$SttPython = Join-Path $RepoRoot ".venv-stt\Scripts\python.exe"
$ClientExe = if ($env:FREEFALL_CLIENT_EXE -and (Test-Path $env:FREEFALL_CLIENT_EXE)) {
    $env:FREEFALL_CLIENT_EXE
} else {
    @(
        (Join-Path $RepoRoot "clients\target\release\freefall-windows.exe"),
        (Join-Path $RepoRoot "dist\freefall-windows.exe"),
        "C:\ft\release\freefall-windows.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $ClientExe) {
    $ClientExe = Join-Path $RepoRoot "clients\target\release\freefall-windows.exe"
}

# Load saved Settings UI preferences (~/.config/freefall/launcher.json) for any
# parameter the caller did not explicitly pass on the command line.
$LauncherJsonPath = Join-Path $env:USERPROFILE ".config\freefall\launcher.json"
if (Test-Path $LauncherJsonPath) {
    try {
        $saved = Get-Content -Path $LauncherJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $PSBoundParameters.ContainsKey("Mode") -and $saved.mode) { $Mode = [string]$saved.mode }
        if (-not $PSBoundParameters.ContainsKey("PttHotkey") -and $saved.ptt_hotkey) { $PttHotkey = [string]$saved.ptt_hotkey }
        if (-not $PSBoundParameters.ContainsKey("HandsFree") -and -not $PSBoundParameters.ContainsKey("Live")) {
            if ($saved.voice_mode -eq "hands-free") { $HandsFree = $true }
            elseif ($saved.voice_mode -eq "live") { $Live = $true }
        }
        if ($Live) {
            if (-not $PSBoundParameters.ContainsKey("LiveProvider") -and $saved.live_provider) { $LiveProvider = [string]$saved.live_provider }
            if (-not $PSBoundParameters.ContainsKey("LiveSpeak") -and $saved.live_speak -eq $true) { $LiveSpeak = $true }
        }
        if (-not $PSBoundParameters.ContainsKey("SkipLocalStt") -and $saved.skip_local_stt -eq $true) { $SkipLocalStt = $true }
        if ($saved.mic -and [string]::IsNullOrEmpty($env:FREEFALL_MIC)) {
            $env:FREEFALL_MIC = [string]$saved.mic
        }
        if ($null -ne $saved.show_overlay_in_capture) {
            $env:FREEFALL_SHOW_OVERLAY_IN_CAPTURE = if ($saved.show_overlay_in_capture) { "1" } else { "0" }
        }
    } catch { }
}
if ([string]::IsNullOrEmpty($env:FREEFALL_SHOW_OVERLAY_IN_CAPTURE)) {
    $env:FREEFALL_SHOW_OVERLAY_IN_CAPTURE = "1"
}
$LogDir = Join-Path $RepoRoot "logs"
$SessionLogDir = Join-Path $LogDir "sessions"
New-Item -ItemType Directory -Path $SessionLogDir -Force | Out-Null
$RunStamp = Get-Date -Format "yyyyMMdd-HHmmss"
$BrainLog = Join-Path $LogDir "brain-$RunStamp.log"
$BrainOutLog = Join-Path $LogDir "brain-$RunStamp.out.log"
$WhisperLog = Join-Path $LogDir "whisper-$RunStamp.log"
$WhisperOutLog = Join-Path $LogDir "whisper-$RunStamp.out.log"
$ClientLog = Join-Path $LogDir "client-$RunStamp.log"

if (-not (Test-Path $BrainPython)) {
    throw "Brain venv not found at $BrainPython"
}
if (-not (Test-Path $ClientExe)) {
    throw "Release binary not found at $ClientExe. Run: `$env:CARGO_TARGET_DIR='C:\ft'; cargo build --release --manifest-path clients/Cargo.toml -p freefall-windows"
}

# Check active planner API key presence (never print its value)
$ConfigTomlEarly = Join-Path $env:USERPROFILE ".config\freefall\config.toml"
$activeProviderSpec = ""
if (Test-Path $ConfigTomlEarly) {
    try {
        $m = [regex]::Match((Get-Content -Path $ConfigTomlEarly -Raw -Encoding UTF8), '(?m)^\s*provider\s*=\s*"([^"]+)"')
        if ($m.Success) { $activeProviderSpec = $m.Groups[1].Value }
    } catch { }
}
if ($activeProviderSpec -like "gemini:*" -or $activeProviderSpec -like "google:*") {
    $hasGeminiKey = -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("GEMINI_API_KEY", "Process")) -or
                    -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("GEMINI_API_KEY", "User"))
    if (-not $hasGeminiKey) {
        Write-Warning "GEMINI_API_KEY is not set in your environment variables."
    } else {
        Write-Host "[launcher] Planner: $activeProviderSpec (Gemini Free Tier Auto-Fallback 10 models active)." -ForegroundColor Cyan
    }
} else {
    $hasPlannerKey = -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("OPENAI_COMPATIBLE_API_KEY", "Process")) -or
                     -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("OPENAI_COMPATIBLE_API_KEY", "User"))
    if (-not $hasPlannerKey) {
        Write-Warning "OPENAI_COMPATIBLE_API_KEY is not set in your environment variables."
        Write-Warning "Set it with:  setx OPENAI_COMPATIBLE_API_KEY `"<your-new-opencode-key>`"  (then open a new terminal)."
    }
}

$hasGroqKey = -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("GROQ_API_KEY", "Process")) -or
              -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("GROQ_API_KEY", "User"))
if (-not $hasGroqKey) {
    Write-Host "[launcher] Note: GROQ_API_KEY is not set (whisper-local will run alone without cloud fallback)." -ForegroundColor Yellow
}

$whisperProc = $null
$brainProc = $null

function Wait-HttpReady([string]$Url, [int]$TimeoutSec = 45) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -lt 400) { return $true }
        } catch { }
        Start-Sleep -Milliseconds 400
    }
    return $false
}

function Test-PortOpen([int]$Port) {
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $ar = $c.BeginConnect("127.0.0.1", $Port, $null, $null)
        $ok = $ar.AsyncWaitHandle.WaitOne(300, $false)
        if ($ok) { $c.EndConnect($ar) }
        $c.Close()
        return $ok
    } catch {
        return $false
    }
}

try {
    # 1. Start local faster-whisper STT server only if config.toml actually references whisper-local
    # (skips loading faster-whisper when using Hex local GPU Qwen3-ASR to save RTX 3050 VRAM)
    $ConfigTomlPath = Join-Path $env:USERPROFILE ".config\freefall\config.toml"
    $needsWhisperLocal = $true
    if (Test-Path $ConfigTomlPath) {
        try {
            $tomlText = Get-Content -Path $ConfigTomlPath -Raw -Encoding UTF8
            $sttMatch = [regex]::Match($tomlText, '(?m)^\s*stt\s*=\s*"([^"]+)"')
            $fbMatch  = [regex]::Match($tomlText, '(?m)^\s*stt_fallback\s*=\s*"([^"]*)"')
            $sttVal = if ($sttMatch.Success) { $sttMatch.Groups[1].Value } else { "" }
            $fbVal  = if ($fbMatch.Success)  { $fbMatch.Groups[1].Value }  else { "" }
            if ($sttVal -like "hex:*" -and $fbVal -notmatch "whisper-local") {
                $needsWhisperLocal = $false
                Write-Host "[launcher] Local Hex GPU STT active ($sttVal) - skipping faster-whisper server to preserve GPU VRAM." -ForegroundColor Green
            }
        } catch { }
    }
    if (-not $SkipLocalStt -and $needsWhisperLocal -and (Test-Path $SttPython)) {
        if (-not (Test-PortOpen $WhisperPort)) {
            Write-Host "[launcher] Starting faster-whisper fallback server on 127.0.0.1:$WhisperPort..." -ForegroundColor Cyan
            $env:FREEFALL_WHISPER_PORT = "$WhisperPort"
            $whisperProc = Start-Process -FilePath $SttPython `
                -ArgumentList "`"$RepoRoot\scripts\whisper_local_server.py`"" `
                -WorkingDirectory $RepoRoot -PassThru -WindowStyle Hidden `
                -RedirectStandardOutput $WhisperOutLog -RedirectStandardError $WhisperLog
            $waitSec = if ($hasGroqKey) { 3 } else { 60 }
            if (Wait-HttpReady "http://127.0.0.1:$WhisperPort/v1/models" $waitSec) {
                Write-Host "[launcher] faster-whisper is ready." -ForegroundColor Green
            } elseif ($hasGroqKey) {
                Write-Host "[launcher] Groq primary STT is active (faster-whisper loading in background as offline fallback)." -ForegroundColor Green
            } else {
                Write-Warning "[launcher] faster-whisper did not become ready in time."
            }
        } else {
            Write-Host "[launcher] Reusing existing whisper-local server on 127.0.0.1:$WhisperPort." -ForegroundColor Green
        }
    }

    # 2. Start Freefall Python brain (with fresh owner token + matching brain URL)
    $brainUrl = "ws://127.0.0.1:$BrainPort/v1/session"
    if (Test-PortOpen $BrainPort) {
        $activeClient = Get-Process -Name "freefall-windows" -ErrorAction SilentlyContinue
        if (-not $activeClient) {
            try {
                $listeners = Get-NetTCPConnection -LocalPort $BrainPort -State Listen -ErrorAction SilentlyContinue
                foreach ($l in $listeners) {
                    $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $($l.OwningProcess)" -ErrorAction SilentlyContinue
                    if ($procInfo -and $procInfo.CommandLine -match "freefall.*serve") {
                        Write-Host "[launcher] Cleaning up orphaned Freefall brain (PID $($l.OwningProcess))..." -ForegroundColor Yellow
                        Stop-Process -Id $l.OwningProcess -Force -ErrorAction SilentlyContinue
                        Start-Sleep -Milliseconds 400
                    }
                }
            } catch { }
        }
    }
    $ownerToken = & $BrainPython -c "import secrets; print(secrets.token_hex(32))"
    $env:FREEFALL_OWNER_TOKEN = $ownerToken.Trim()
    $env:FREEFALL_OWNER_BRAIN = $brainUrl
    if (-not (Test-PortOpen $BrainPort)) {
        Write-Host "[launcher] Starting Freefall brain on 127.0.0.1:$BrainPort..." -ForegroundColor Cyan
        $brainProc = Start-Process -FilePath $BrainPython `
            -ArgumentList "-m", "freefall", "serve", "--host", "127.0.0.1", "--port", "$BrainPort" `
            -WorkingDirectory $RepoRoot -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput $BrainOutLog -RedirectStandardError $BrainLog
        $deadline = (Get-Date).AddSeconds(30)
        while (-not (Test-PortOpen $BrainPort) -and (Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 300
        }
        if (-not (Test-PortOpen $BrainPort)) {
            throw "Freefall brain failed to start on port $BrainPort"
        }
        Write-Host "[launcher] Freefall brain is listening." -ForegroundColor Green
    } else {
        Write-Host "[launcher] Reusing existing Freefall brain on 127.0.0.1:$BrainPort." -ForegroundColor Yellow
        Remove-Item Env:\FREEFALL_OWNER_TOKEN -ErrorAction SilentlyContinue
        Remove-Item Env:\FREEFALL_OWNER_BRAIN -ErrorAction SilentlyContinue
    }

    # 3. Launch freefall-windows client
    $clientArgs = @(
        "--brain", "ws://127.0.0.1:$BrainPort/v1/session",
        "--mode", $Mode
    )
    if ($Mode -eq "drive") { $clientArgs += "--allow-drive" }
    if ($Private) { $clientArgs += @("--private", $Private) }
    if ($Yes) { $clientArgs += "--yes" }
    if ($Text) {
        $clientArgs += @("--seconds", "$Seconds", "--text", $Text)
    } else {
        $clientArgs += @("--voice", "--ptt-hotkey", $PttHotkey)
        if ($HandsFree) { $clientArgs += "--hands-free" }
        if ($Live) {
            $clientArgs += "--live"
            if ($LiveProvider) { $clientArgs += @("--live-provider", $LiveProvider) }
            if ($LiveSpeak) { $clientArgs += "--live-speak" }
        }
    }

    Write-Host "[launcher] Logs: $ClientLog | $BrainLog | $SessionLogDir" -ForegroundColor DarkCyan
    Write-Host "[launcher] Running: $ClientExe $($clientArgs -join ' ')" -ForegroundColor Cyan
    # PowerShell 5.1 treats native stderr lines as terminating errors under ErrorActionPreference=Stop
    # when 2>&1 is used; switch to Continue and stringify each line cleanly into Tee-Object.
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $ClientExe @clientArgs 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $ClientLog
    } finally {
        $ErrorActionPreference = $prevEap
    }
}
finally {
    if ($brainProc -and -not $brainProc.HasExited) {
        Write-Host "[launcher] Stopping Freefall brain..." -ForegroundColor DarkGray
        Stop-Process -Id $brainProc.Id -Force -ErrorAction SilentlyContinue
    }
    if ($whisperProc -and -not $whisperProc.HasExited) {
        Write-Host "[launcher] Stopping faster-whisper server..." -ForegroundColor DarkGray
        Stop-Process -Id $whisperProc.Id -Force -ErrorAction SilentlyContinue
    }
}
