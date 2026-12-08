# install_dependencies.ps1
# Post-install step: runs the app's own asset checker via
# `arrow.exe --install-deps`.  Every asset (GGUF models, llama.cpp engine,
# laya.exe, Chrome, Vosk, Piper, PaddleOCR) ships INSIDE the installer, so this
# only verifies them and logs anything missing - AI/model_downloads.py refuses
# to download in a shipping build (Air-gapped installs are the target).

Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName System.Windows.Forms

function Show-Notification($Title, $Text) {
    $balloon = New-Object System.Windows.Forms.NotifyIcon
    $balloon.Icon = [System.Drawing.Icon]::ExtractAssociatedIcon((Get-Process -Id $PID).Path)
    $balloon.BalloonTipIcon = "Info"
    $balloon.BalloonTipText = $Text
    $balloon.BalloonTipTitle = $Title
    $balloon.Visible = $true
    $balloon.ShowBalloonTip(5000)
    return $balloon
}

# ---------------------------------------------------------------------------
# 0. The llama.cpp engine is BUNDLED with the app (LoOperApp.spec copies
#    LoOper/AI/bin into _internal/bin, and build_msi.ps1 re-stages it for
#    incremental builds).  Nothing is built or downloaded here any more: the
#    installer ships the exact fork build the source app runs.
#    setup_llama_engine.ps1 remains in the repo for manual/dev rebuilds only.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 1. VERIFY every runtime asset.  `arrow.exe --install-deps` runs the SAME
#    provisioner the app uses at startup - it reports what is missing and
#    (with ARROW_ALLOW_ASSET_DOWNLOADS=1, dev machines only) could fetch it
#    from the single download implementation in LoOper/AI/model_downloads.py.
#    A shipping build never opens a socket.
# ---------------------------------------------------------------------------
$LoOperExe = Join-Path $PSScriptRoot "arrow.exe"
if (-not (Test-Path $LoOperExe)) {
    $LoOperExe = Join-Path $PSScriptRoot "LoOper.exe"
}
if (Test-Path $LoOperExe) {
    $balloon = Show-Notification "arrow Setup" "Verifying AI models and utilities..."
    try {
        Start-Process -FilePath $LoOperExe -ArgumentList "--install-deps" -Wait -NoNewWindow
    } catch {
        # Ignore errors - the app re-runs provisioning on next launch anyway.
    } finally {
        $balloon.Dispose()
    }
}
