# install_firewall.ps1
# Post-install helper: registers a program-scoped Windows Firewall exception for
# the app (arrow.exe) and its peer runtime (bare.exe / ArrowUpdater.exe), so
# their DHT/replication sockets never trigger a "Allow access" prompt that a
# standard user on a managed machine cannot approve.
#
# Normally this runs already elevated: the desktop installer ships
# Arrow_setup.exe (requireAdministrator manifest, build_pipeline/
# arrow_setup_launcher.cs), so the UAC prompt happens when the user starts the
# setup, and msiexec - this custom action's parent - is elevated.
#
# It still self-elevates when arrow.msi is run directly (a per-user MSI never
# asks for admin), and does nothing at all when the rules are already in place:
# an upgrade then costs no prompt and no netsh calls.
#
# This is a SCRIPT, not the WiX firewall extension: that extension emits a
# deferred, no-impersonate custom action which is FATAL on failure.  The MSI is
# Scope="perUser", so the rule write can fail with E_ACCESSDENIED and the whole
# install would abort with 1603 "Setup Wizard ended prematurely".
# Here an un-elevated install asks for elevation once, and if that is refused it
# says so loudly instead of killing the install (the CA is asyncNoWait).
param(
    [string]$AppDir = ""
)

$ErrorActionPreference = 'Continue'
$LogFile = Join-Path $env:TEMP 'arrow_firewall_install.log'

function Write-Log([string]$Message) {
    try {
        "$(Get-Date -Format s) $Message" | Out-File -FilePath $LogFile -Append -Encoding utf8
    } catch {}
}

function Show-Error([string]$Text) {
    # Persisted outside chat: full sentences, actionable.
    try {
        Add-Type -AssemblyName PresentationFramework -ErrorAction Stop
        [System.Windows.MessageBox]::Show($Text, "arrow Setup", 'OK', 'Warning') | Out-Null
    } catch {}
}

function Test-Elevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal $identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

# An enabled inbound allow rule for this exact program IS the exception, whatever
# it is called.  Asked through the firewall COM object, which a standard user
# can read (Get-NetFirewallApplicationFilter needs admin) and which returns
# numbers instead of localized labels (netsh output does not).
# INET_FW_RULE_DIR_IN = 1, NET_FW_ACTION_ALLOW = 1.
function Test-Covered([string]$Program) {
    try {
        $policy = New-Object -ComObject HNetCfg.FwPolicy2
        foreach ($rule in $policy.Rules) {
            if ($rule.ApplicationName -and
                $rule.ApplicationName -ieq $Program -and
                $rule.Direction -eq 1 -and
                $rule.Action -eq 1 -and
                $rule.Enabled) {
                return $true
            }
        }
        return $false
    } catch {
        return $false
    }
}

if (-not $AppDir) { $AppDir = $PSScriptRoot }
# A quoted "...\arrow\" argument reaches `powershell -File` with the backslash
# escaping the closing quote, so the value can arrive as 'C:\...\arrow"'.
# Strip any stray quote before it is used as a path.
$AppDir = $AppDir.Trim().Trim('"')
if (-not (Test-Path $AppDir)) {
    Write-Log "install dir not found: $AppDir"
    exit 1
}

# Targets: the shell exe(s) next to the app, the background updater (the peer
# runtime under its own name - it is what actually holds the channel open when
# the app is closed) and the bundled peer runtime itself.
$Programs = @()
foreach ($exeName in @('arrow.exe', 'LoOper.exe', 'ArrowUpdater.exe')) {
    $candidate = Join-Path $AppDir $exeName
    if (Test-Path $candidate) { $Programs += (Get-Item $candidate).FullName }
}
$peerExe = Get-ChildItem (Join-Path $AppDir '_internal') -Recurse -File -Filter 'bare.exe' -ErrorAction SilentlyContinue |
           Select-Object -First 1
if ($peerExe) { $Programs += $peerExe.FullName }
$Programs = $Programs | Select-Object -Unique

if (-not $Programs) {
    Write-Log "no firewall targets found under $AppDir"
    exit 1
}

$Missing = @($Programs | Where-Object { -not (Test-Covered $_) })
if (-not $Missing) {
    Write-Log "all firewall rules already present ($($Programs.Count) programs)"
    exit 0
}

if (-not (Test-Elevated)) {
    Write-Log "not elevated - requesting elevation for the firewall rules"
    $scriptArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
                    '-File', "`"$PSCommandPath`"", '-AppDir', "`"$AppDir`"")
    try {
        Start-Process -FilePath 'powershell.exe' -ArgumentList $scriptArgs -Verb RunAs -Wait
    } catch {
        Write-Log "elevation refused: $_"
        Show-Error ("arrow could not register its Windows Firewall exception because the installer was not run as administrator. " +
                    "Incoming peer-to-peer traffic will be blocked until the exception exists. " +
                    "Re-run the arrow installer as administrator to register it. Log: $LogFile")
        exit 1
    }
    exit 0
}

$failed = @()
foreach ($program in $Missing) {
    $ruleName = "arrow - " + (Split-Path $program -Leaf)
    # Remove a stale rule first so a moved install path does not leave a dead one.
    & netsh advfirewall firewall delete rule name="$ruleName" *> $null
    & netsh advfirewall firewall add rule name="$ruleName" dir=in action=allow program="$program" enable=yes profile=any *> $null
    if ($LASTEXITCODE -ne 0) {
        $failed += $program
        Write-Log "netsh failed ($LASTEXITCODE) for $ruleName -> $program"
    } else {
        Write-Log "rule added: $ruleName -> $program"
    }
}

if ($failed) {
    Show-Error ("arrow failed to register its Windows Firewall exception for: " + ($failed -join ', ') + ". " +
                "Incoming peer-to-peer traffic is blocked until the exception exists. " +
                "Re-run the arrow installer as administrator. Log: $LogFile")
    exit 1
}

exit 0
