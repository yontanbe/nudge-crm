# Nudge CRM installer for Windows (PowerShell). Experimental: written without a Windows test machine.
# Usage:  powershell -ExecutionPolicy Bypass -File .\install.ps1            (asks before optional parts)
#         powershell -ExecutionPolicy Bypass -File .\install.ps1 -Minimal   (no linked device)
# On Windows the CRM reads WhatsApp through a linked device (QR), because WhatsApp Desktop for Windows
# does not keep a database this CRM can read. Uninstall: .\uninstall.ps1
param([switch]$Yes, [switch]$Minimal)
$ErrorActionPreference = "Stop"
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
function Say($m)  { Write-Host "`n> $m" -ForegroundColor Green }
function Warn($m) { Write-Host "! $m" -ForegroundColor Yellow }
function Ask($q)  { if ($Minimal) { return $false }; if ($Yes) { return $true }; return ((Read-Host "$q [y/N]") -match '^[Yy]') }

Say "Nudge CRM, installing in $Dir"
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = (Get-Command py -ErrorAction SilentlyContinue).Source }
if (-not $py) { Warn "Python 3 is missing. Install it with: winget install Python.Python.3.12  then run this again."; exit 1 }
& $py -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)"
if ($LASTEXITCODE -ne 0) { Warn "Python 3.9 or newer is needed."; exit 1 }
if (Get-Command claude -ErrorAction SilentlyContinue) { Write-Host "OK Claude Code found" } else { Warn "Claude Code CLI not found. The CRM works without it, but with no AI summaries, drafts or reports. https://claude.com/claude-code" }

New-Item -ItemType Directory -Force -Path "$Dir\data\memory", "$Dir\data\linked" | Out-Null
# keep data private to the current user
icacls "$Dir\data" /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null

$node = (Get-Command node -ErrorAction SilentlyContinue).Source
$bridge = $false
if ($node -and (Ask "Install the linked device (QR) for reading and sending, about 40MB from npm? It is an unofficial connection and carries a risk of the number being blocked")) {
  $npm = Join-Path (Split-Path $node) "npm.cmd"
  Push-Location "$Dir\bridge"; & $npm install --omit=dev --no-audit --no-fund; Pop-Location
  $bridge = $true
  & $node --no-warnings -e "require('node:sqlite')" 2>$null
  if ($LASTEXITCODE -ne 0) { Warn "Node is older than 22.13: the linked device can send but will not store messages for reading. Install a newer Node: winget install OpenJS.NodeJS" }
} elseif (-not $node) { Warn "Node.js 22.13+ is missing, so the linked device cannot be installed. winget install OpenJS.NodeJS, then run this again. Without it the CRM has no source for messages on Windows." }

if ((-not (Get-Command whisper-cli -ErrorAction SilentlyContinue)) -and (Ask "Voice transcription needs whisper-cli and ffmpeg. Show how to install?")) {
  Write-Host "  winget install Gyan.FFmpeg"
  Write-Host "  Download whisper.cpp for Windows from https://github.com/ggml-org/whisper.cpp/releases, put whisper-cli.exe on PATH,"
  Write-Host "  and put the model ggml-large-v3-turbo.bin in $Dir\models"
}

Say "Registering auto-start (Task Scheduler, current user)"
$pyw = $py -replace 'python\.exe$', 'pythonw.exe'; if (-not (Test-Path $pyw)) { $pyw = $py }
$act = New-ScheduledTaskAction -Execute $pyw -Argument "`"$Dir\start_crm.py`" --silent" -WorkingDirectory $Dir
$trg = @((New-ScheduledTaskTrigger -AtLogOn), (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)))
$set = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "NudgeCRM Watchdog" -Action $act -Trigger $trg -Settings $set -Force | Out-Null
if ($bridge) {
  $bact = New-ScheduledTaskAction -Execute $node -Argument "`"$Dir\bridge\index.mjs`"" -WorkingDirectory "$Dir\bridge"
  $bset = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
  Register-ScheduledTask -TaskName "NudgeCRM Bridge" -Action $bact -Trigger (New-ScheduledTaskTrigger -AtLogOn) -Settings $bset -Force | Out-Null
  Start-ScheduledTask -TaskName "NudgeCRM Bridge"
}

Say "Desktop shortcut"
$sh = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\Nudge CRM.lnk")
$sh.TargetPath = $pyw; $sh.Arguments = "`"$Dir\start_crm.py`""; $sh.WorkingDirectory = $Dir; $sh.Save()

Say "Starting"
& $py "$Dir\start_crm.py"
Write-Host "`nInstalled. Always open the CRM through the Nudge CRM shortcut on the desktop. Opening the address directly shows a lock screen on purpose."
Write-Host "Link a device: open the Connections page and scan the QR with the phone. Messages load from the phone within a few minutes."
