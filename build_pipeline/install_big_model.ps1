# install_big_model.ps1
# Post-install helper: copies the GGUF models that cannot ride inside the MSI
# (Windows Installer refuses a single file >= 2 GB, WIX0263) from beside the
# .msi / the launcher's [SourceDir] into the app's models folder.
#
# Every *.gguf in $SourceDir at or above 2 GB is copied, so an oversized model
# needs no edit here - generate_wxs.py skips exactly the same files, which is
# what keeps the two rules from drifting apart.
#
# Destination is <AppDir>\AI\models, NOT _internal: model_downloads
# ._resolve_models_dir() checks the folder beside arrow.exe FIRST, so a copy
# under _internal is one the app never looks at.
param(
    [string]$SourceDir = "",
    [string]$AppDir = ""
)
# A quoted "D:\...\release\" argument reaches `powershell -File` with the
# backslash escaping the closing quote, so the value can arrive with a stray
# trailing quote - strip it before it is joined into a path.
$SourceDir = $SourceDir.Trim().Trim('"')
$AppDir = $AppDir.Trim().Trim('"')
if (-not $SourceDir -or -not $AppDir) { exit 0 }
if (-not (Test-Path -LiteralPath $SourceDir)) { exit 0 }

$DstDir = Join-Path $AppDir "AI\models"
$Limit = 2GB
try {
    New-Item -ItemType Directory -Path $DstDir -Force | Out-Null
    foreach ($f in Get-ChildItem -LiteralPath $SourceDir -File -Filter "*.gguf" -ErrorAction SilentlyContinue) {
        if ($f.Length -lt $Limit) { continue }
        $dst = Join-Path $DstDir $f.Name
        if ((Test-Path -LiteralPath $dst) -and ((Get-Item -LiteralPath $dst).Length -eq $f.Length)) {
            Write-Host "Already installed: $($f.Name)"
            continue
        }
        Write-Host "Installing $($f.Name) ($([math]::Round($f.Length / 1MB)) MB)..."
        Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
    }
} catch {
    Write-Error "Failed to install the oversized models: $_"
    exit 1
}
exit 0
