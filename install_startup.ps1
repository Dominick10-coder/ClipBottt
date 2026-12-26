# Adds (or removes) a ClipBot shortcut in your Windows Startup folder so it starts at login.
#   powershell -ExecutionPolicy Bypass -File .\install_startup.ps1          # install
#   powershell -ExecutionPolicy Bypass -File .\install_startup.ps1 -Remove  # uninstall
param([switch]$Remove)

$root     = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonw  = Join-Path $root ".venv\Scripts\pythonw.exe"
$startup  = [Environment]::GetFolderPath("Startup")
$shortcut = Join-Path $startup "ClipBot.lnk"

if ($Remove) {
    if (Test-Path $shortcut) { Remove-Item $shortcut -Confirm:$false; Write-Host "Removed ClipBot from startup." }
    else { Write-Host "ClipBot wasn't in startup." }
    return
}
if (-not (Test-Path $pythonw)) { throw "Missing $pythonw. Create the venv first (see README)." }

$wsh = New-Object -ComObject WScript.Shell
$lnk = $wsh.CreateShortcut($shortcut)
$lnk.TargetPath       = $pythonw
$lnk.Arguments        = "-m clipbot"
$lnk.WorkingDirectory = $root
$lnk.Description      = "ClipBot clipping agent"
$lnk.Save()
Write-Host "ClipBot will now start when you log in to Windows. Shortcut: $shortcut"
