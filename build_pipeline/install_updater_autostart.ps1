# install_updater_autostart.ps1
# Remove (or inspect) the old login autostart of the background updater.
#
# The updater used to be registered in the Startup folder so a closed Arrow kept
# seeding the release channel.  That is also the process that made installers
# fail: a live ArrowUpdater.exe owns its own exe and the peer tree beside it, and
# no MSI can replace a file a running process holds.  The updater is now started
# by the app and exits when the app does (release_peer/main.js - idle-exit
# watchdog), so there is nothing to register at login any more.
#
# Kept as a cleanup helper, because machines that installed an older build still
# have the shortcut and, very likely, a leftover process:
#
#   .\install_updater_autostart.ps1 -Status   # what is registered / running now
#   .\install_updater_autostart.ps1 -Remove   # delete the shortcut, stop a stray
#   .\install_updater_autostart.ps1           # same as -Remove (the default)
#
# Nothing is elevated: the shortcut lives in the current user's Startup folder
# and the tool installs per-user.
param(
    [switch]$Remove,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'
$ShortcutPath = Join-Path ([Environment]::GetFolderPath('Startup')) 'ArrowUpdater.lnk'
$DataRoot = Join-Path $env:LOCALAPPDATA 'Arrow\release-peer'

function Show-State {
    if (Test-Path $ShortcutPath) {
        $sh = New-Object -ComObject WScript.Shell
        $lnk = $sh.CreateShortcut($ShortcutPath)
        Write-Host "autostart : $ShortcutPath"
        Write-Host "  target  : $($lnk.TargetPath)"
        Write-Host "  args    : $($lnk.Arguments)"
    } else {
        Write-Host "autostart : not registered"
    }
    $proc = Get-Process ArrowUpdater -ErrorAction SilentlyContinue
    if ($proc) {
        Write-Host "running   : ArrowUpdater pid $(($proc | ForEach-Object { $_.Id }) -join ', ')"
    } else {
        Write-Host "running   : no updater process"
    }
    $control = Join-Path $DataRoot 'control.json'
    if (Test-Path $control) {
        Write-Host "control   : $control"
    } else {
        Write-Host "control   : none yet (the app has not started one)"
    }
}

if ($Status) { Show-State; exit 0 }

if (Test-Path $ShortcutPath) {
    Remove-Item $ShortcutPath -Force
    Write-Host "removed $ShortcutPath"
} else {
    Write-Host "autostart : not registered"
}

# Stop a stray updater from an older build: it holds the peer tree open, and the
# app starts its own for the session anyway.
$proc = Get-Process ArrowUpdater -ErrorAction SilentlyContinue
if ($proc) {
    $proc | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-Host "stopped ArrowUpdater pid $(($proc | ForEach-Object { $_.Id }) -join ', ')"
} else {
    Write-Host "running   : no updater process"
}

Write-Host ""
Write-Host "The updater now runs only while Arrow is open - nothing to register."
