# Nudge CRM uninstall for Windows. Keeps data\ unless -Purge is given. WhatsApp itself is never touched.
param([switch]$Purge)
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
foreach ($t in "NudgeCRM Watchdog", "NudgeCRM Bridge") { Unregister-ScheduledTask -TaskName $t -Confirm:$false -ErrorAction SilentlyContinue }
$py = (Get-Command python -ErrorAction SilentlyContinue).Source; if ($py) { & $py "$Dir\start_crm.py" --stop }
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'bridge\\index\.mjs' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Remove-Item "$([Environment]::GetFolderPath('Desktop'))\Nudge CRM.lnk" -ErrorAction SilentlyContinue
Write-Host "Auto-start removed."
if ($Purge -and ((Read-Host "Delete all CRM data in $Dir\data for good? [y/N]") -match '^[Yy]')) { Remove-Item -Recurse -Force "$Dir\data"; Write-Host "Data deleted." }
Write-Host "To remove the linked device from WhatsApp too: phone, Settings, Linked devices."
