# arrow MSI Build Script
# This script generates a WiX configuration and builds the MSI installer.
# Lives in build_pipeline/; all project paths are derived from $ProjectRoot.

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$AppName = "arrow"
$DistDir = Join-Path $ProjectRoot "dist\arrow"
$WxsFile = Join-Path $PSScriptRoot "arrow.wxs"
# Installer artifacts (arrow.msi + arrow.wixpdb) stay inside build_pipeline/
$MsiFile = Join-Path $PSScriptRoot "arrow.msi"
$SpecFile = Join-Path $PSScriptRoot "LoOperApp.spec"
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }
$AppExe = Join-Path $DistDir "arrow.exe"
$ReqFile = Join-Path $PSScriptRoot "requirements.txt"

# --- Code signing (self-signed) --------------------------------------------
# Signs the exe and MSI so they are not "NotSigned".  The cert is self-signed,
# so SmartScreen still shows "Unknown publisher" - this gives integrity /
# tamper-evidence only.  Create the cert once with
#   pwsh build_pipeline/create_signing_cert.ps1
function Sign-File([string]$Path) {
  if (-not (Test-Path $Path)) { return }
  $cert = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert |
          Where-Object { $_.Subject -eq "CN=Arrow" } |
          Select-Object -First 1
  if (-not $cert) {
    Write-Warning "No Arrow code-signing cert - $Path left UNSIGNED (run build_pipeline\create_signing_cert.ps1)"
    return
  }
  Set-AuthenticodeSignature -Certificate $cert -FilePath $Path -HashAlgorithm SHA256 | Out-Null
  $sig = Get-AuthenticodeSignature $Path
  # A self-signed cert verifies its own signature (so it IS signed), but the
  # root is untrusted, so the status reads "UnknownError", not "Valid".
  # "NotSigned" is the only real failure.
  if ($sig.SignerCertificate) {
    Write-Host "  Signed $Path (self-signed: $($sig.Status))" -ForegroundColor Green
  } else {
    Write-Warning "  Signing failed for ${Path}: $($sig.Status)"
  }
}

# --- installer launcher (Arrow_setup.exe) -----------------------------------
# arrow.msi is Scope="perUser": it installs into %LOCALAPPDATA% without asking
# for admin, so its post-install firewall step (a machine-wide netsh rule) can
# only self-elevate from a hidden PowerShell that appears AFTER the wizard has
# closed - easy to miss, easy to cancel.  Arrow_setup.exe carries a
# requireAdministrator manifest instead, so the UAC prompt is the first thing a
# user sees and msiexec runs elevated: same per-user install, working firewall
# rule, one prompt.  See arrow_setup_launcher.cs / arrow_setup.manifest.
function Build-Launcher {
  $Csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
  $Src = Join-Path $PSScriptRoot "arrow_setup_launcher.cs"
  $Manifest = Join-Path $PSScriptRoot "arrow_setup.manifest"
  $Out = Join-Path $PSScriptRoot "Arrow_setup.exe"
  $Icon = Join-Path $ProjectRoot "LoOper\LoOper.ico"
  if (-not (Test-Path $Csc)) {
    Write-Error "csc.exe not found - cannot build Arrow_setup.exe (needs .NET Framework 4)"
    return $false
  }
  foreach ($f in @($Src, $Manifest)) {
    if (-not (Test-Path $f)) { Write-Error "Missing $f - cannot build Arrow_setup.exe"; return $false }
  }
  $CscArgs = @('/nologo', '/target:winexe', '/platform:x64', "/out:$Out",
               "/win32manifest:$Manifest", '/reference:System.dll',
               '/reference:System.Windows.Forms.dll', $Src)
  if (Test-Path $Icon) { $CscArgs = @("/win32icon:$Icon") + $CscArgs }
  & $Csc @CscArgs
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Out)) {
    Write-Error "csc failed to build $Out"
    return $false
  }
  Sign-File $Out
  $LauncherMB = [math]::Round((Get-Item $Out).Length / 1KB, 0)
  Write-Host "  $Out ($LauncherMB KB, requireAdministrator)" -ForegroundColor Green
  return $true
}

Write-Host "--- arrow MSI Builder ---" -ForegroundColor Cyan

if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment (.venv)..." -ForegroundColor Green
    Push-Location $ProjectRoot
    python -m venv ".venv"
    $VenvExitCode = $LASTEXITCODE
    Pop-Location
    if ($VenvExitCode -ne 0 -or -not (Test-Path $VenvPython)) {
        Write-Error "Failed to create .venv"
        exit 1
    }
    $PythonExe = $VenvPython
}

if (Test-Path $ReqFile) {
    Write-Host "Installing Python dependencies into .venv..." -ForegroundColor Green
    & $PythonExe -m pip install --upgrade pip
    # Remove the stale looperv2 editable install (previously pulled from the
    # OLD remote repo by requirements.txt).  Its meta-path finder maps `LoOper`
    # to an old clone and can shadow the local working tree during PyInstaller
    # analysis -- the build must ship THIS tree, not the online repo.
    & $PythonExe -m pip uninstall -y looperv2 2>$null | Out-Null
    & $PythonExe -m pip install -r $ReqFile
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to install Python dependencies from $ReqFile"
        exit 1
    }
}

# 2.3b. Re-apply the vendored library patches (LoOper\patches mirrors site-packages).
#       `pip install` above just restored the STOCK wheels, and PyInstaller
#       compiles whatever sits in site-packages into the bundle's PYZ archive --
#       so an unpatched venv ships a frozen app whose canvas nodes lose the
#       LoOper look (title bar, overlapping port labels, ports off the card)
#       plus the paint/teardown crash guards.  Same script the app and
#       Arrow_setup.bat run; idempotent.
$PatchScript = Join-Path $ProjectRoot "LoOper\patches\apply_patches.py"
$PatchWasStale = $false
if (Test-Path $PatchScript) {
    Write-Host "Applying vendored library patches (NodeGraphQt)..." -ForegroundColor Green
    & $PythonExe $PatchScript --check | Out-Null
    $PatchWasStale = ($LASTEXITCODE -ne 0)
    & $PythonExe $PatchScript
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to apply vendored library patches from $PatchScript"
        exit 1
    }
} else {
    Write-Warning "Vendored patch script not found: $PatchScript (canvas nodes will ship with the stock layout)"
}

# Remove PyQt5's bundled (stale) VC++ runtime DLLs from PyQt5/Qt5/bin.
# The PyQt5-Qt5 wheel ships its own msvcp140/vcruntime140 copies, built for
# an older toolset than torch 2.9.1 requires.  PyInstaller 6.x imports every
# collected package (Qt bindings first) in one isolated analysis subprocess;
# once PyQt5 loads, torch/onnxruntime later bind to that stale CRT in-process
# and die with STATUS_ACCESS_VIOLATION ("Windows fatal exception: access
# violation" in torch._load_dll_libraries).  Removing the bundled copies makes
# Qt resolve the runtime from System32 (newest), which the spec already
# bundles for the dist.  Self-healing: reapplies after venv recreation or a
# PyQt5(-Qt5) reinstall.
$PyQt5CrtDir = Join-Path (Join-Path (Split-Path $VenvPython -Parent) "Lib\site-packages") "PyQt5\Qt5\bin"
if (Test-Path $PyQt5CrtDir) {
    foreach ($dll in @('msvcp140.dll', 'msvcp140_1.dll', 'msvcp140_2.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')) {
        $crtPath = Join-Path $PyQt5CrtDir $dll
        if (Test-Path $crtPath) {
            Remove-Item $crtPath -Force
            Write-Host "  Removed stale PyQt5 CRT: $dll" -ForegroundColor Gray
        }
    }
}

# 2.4. Stage llama.cpp binaries for PyInstaller bundling into _internal/bin/
#      The spec (LoOperApp.spec) bundles from LoOper/AI/bin/ during the build.
#      Sources (priority): (1) fork rebuilt with CUDA (build-cuda),
#      (2) fork rebuilt with Vulkan (build-vulkan), (3) CPU-only source build,
#      (4) WinGet system install.
Write-Host "Staging llama.cpp binaries for PyInstaller bundling..." -ForegroundColor Green
$LlamaAiBinDir = Join-Path $ProjectRoot "LoOper\AI\bin"
$WinGetRoot = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"

function Get-LlamaBinSourceDir {
    param([string]$ProjectRoot)
    # Priority 1+2: local fork builds (CUDA-capable build-cuda first, then Vulkan)
    $candidates = @(
        (Join-Path $ProjectRoot "LoOper\utils\llama.cpp\build-cuda\bin\Release"),
        (Join-Path $ProjectRoot "LoOper\utils\llama.cpp\build-vulkan\bin\Release"),
        (Join-Path $ProjectRoot "LoOper\utils\llama.cpp\build\bin\Release")
    )
    foreach ($dir in $candidates) {
        if (Test-Path (Join-Path $dir "llama-server.exe")) {
            return $dir
        }
    }
    # Priority 3: WinGet official release (Vulkan + CPU backends)
    if (Test-Path $WinGetRoot) {
        $pkgDirs = Get-ChildItem $WinGetRoot -Directory -Filter "ggml.llamacpp*" -ErrorAction SilentlyContinue
        foreach ($pkgDir in $pkgDirs) {
            if (Test-Path (Join-Path $pkgDir.FullName "llama-server.exe")) {
                return $pkgDir.FullName
            }
        }
    }
    return $null
}

function Sync-LlamaBinaries {
    param([string]$SourceDir, [string]$DestDir)
    if (-not (Test-Path $DestDir)) {
        New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    }
    # Remove stale llama/ggml/mtmd files so a previous (CPU-only) build's
    # DLLs never mix with the new set (PyInstaller bundles the whole dir).
    Get-ChildItem $DestDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^(llama|ggml|mtmd)' } |
        Remove-Item -Force -ErrorAction SilentlyContinue
    # Remove a stale cloudflared.exe (Agent Mode no longer bundles a tunnel).
    $StaleCloudflared = Join-Path $DestDir "cloudflared.exe"
    if (Test-Path $StaleCloudflared) {
        Remove-Item $StaleCloudflared -Force -ErrorAction SilentlyContinue
    }
    # Copy the FULL set (exes + DLLs, incl. ggml-vulkan.dll).
    foreach ($f in Get-ChildItem $SourceDir -File -ErrorAction SilentlyContinue) {
        if ($f.Extension -in @('.exe', '.dll')) {
            Copy-Item $f.FullName (Join-Path $DestDir $f.Name) -Force
        }
    }
}

# The engine (llama*/ggml*/mtmd*) is BUNDLED from LoOper\AI\bin by the spec (and
# re-staged into dist below for incremental MSI builds), so the installer carries
# the exact engine the source app runs.  Nothing is built or downloaded on the
# target machine any more.

# Stage the LOCAL Chrome (the same binary the source app drives) + its
# matching chromedriver for PyInstaller bundling.  player/web/session.py
# launches THIS chrome in frozen builds, so the compiled app runs the exact
# same browser version as the source app on this machine - no downloads, no
# version drift.  Copies the install stub (chrome.exe / chrome_proxy.exe)
# plus the newest versioned folder (chrome.dll + resources) into
# LoOper/AI/bin/chrome/ and the chromedriver uc already cached for that
# version next to it.  The spec bundles the dir to _internal/bin/chrome/.
# Re-runs skip the copy while the staged version is unchanged (marker file).
Write-Host "Staging local Chrome for web automation..." -ForegroundColor Green
$ChromeStageDir = Join-Path $LlamaAiBinDir "chrome"

function Get-ChromeInstallRoot {
    # Where the web engine finds Chrome in source mode (uc.find_chrome_executable
    # resolves the same places: app paths first, then common install roots).
    $roots = @()
    try {
        $appPaths = Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe" -ErrorAction SilentlyContinue
        if ($appPaths -and $appPaths.'(default)') { $roots += (Split-Path $appPaths.'(default)') }
    } catch {}
    try {
        $appPaths = Get-ItemProperty "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe" -ErrorAction SilentlyContinue
        if ($appPaths -and $appPaths.'(default)') { $roots += (Split-Path $appPaths.'(default)') }
    } catch {}
    $roots += @(
        (Join-Path ${env:ProgramFiles} "Google\Chrome\Application"),
        (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application"),
        (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application")
    )
    foreach ($root in ($roots | Select-Object -Unique)) {
        if (Test-Path (Join-Path $root "chrome.exe")) { return $root }
    }
    return $null
}

function Get-NewestChromeVersionDir([string]$InstallRoot) {
    # The versioned folder (chrome.dll + resources) Chrome actually runs from.
    $dirs = Get-ChildItem $InstallRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+$' }
    if (-not $dirs) { return $null }
    $sorted = $dirs | Sort-Object -Property @{
        Expression = { [version]$_.Name }
        Descending = $true
    }
    return $sorted[0].FullName
}

function Get-MatchingDriver([string]$Path, [string]$ChromeVersion) {
    # Chrome and its driver are a PAIR: a driver built for another Chrome refuses
    # every session ("This version of ChromeDriver only supports Chrome version
    # N").  A cache entry is only usable when its version EQUALS the staged
    # Chrome's - a merely same-major driver can still be rejected.
    if (-not (Test-Path $Path)) { return $false }
    try {
        $fv = (Get-Item $Path).VersionInfo.FileVersion
        return [bool]($fv -and $fv.StartsWith("$ChromeVersion"))
    } catch { return $false }
}

function Get-UcDriverPath([string]$ChromeVersion) {
    # The exact chromedriver for the Chrome being staged; any stale cached copy
    # is replaced by a download of the matching version.
    $cached = Join-Path $env:APPDATA "undetected_chromedriver\undetected_chromedriver.exe"
    if (Get-MatchingDriver $cached $ChromeVersion) { return $cached }
    $cacheDir = Join-Path $PSScriptRoot "chrome-cft"
    $dl = Join-Path $cacheDir "chromedriver-win64\chromedriver.exe"
    if (Get-MatchingDriver $dl $ChromeVersion) { return $dl }
    Write-Host "  Downloading chromedriver $ChromeVersion (matches staged Chrome)..." -ForegroundColor Gray
    try {
        $ProgressPreference = 'SilentlyContinue'
        New-Item -ItemType Directory -Path $cacheDir -Force | Out-Null
        $zip = Join-Path $cacheDir "chromedriver.zip"
        Invoke-WebRequest -Uri "https://storage.googleapis.com/chrome-for-testing-public/$ChromeVersion/win64/chromedriver-win64.zip" -OutFile $zip -UseBasicParsing
        if (Test-Path (Join-Path $cacheDir "chromedriver-win64")) {
            Remove-Item (Join-Path $cacheDir "chromedriver-win64") -Recurse -Force -ErrorAction SilentlyContinue
        }
        Expand-Archive -Path $zip -DestinationPath $cacheDir -Force
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        if (Get-MatchingDriver $dl $ChromeVersion) { return $dl }
        Write-Warning "Downloaded chromedriver does not report version $ChromeVersion"
    } catch {
        Write-Warning "chromedriver download failed: $_"
    }
    return $null
}

function Stop-StagedBrowserHolders {
    # Windows will not overwrite a binary another process is running.  A web
    # session - the app's own browser, or a headless Chrome left behind - keeps
    # chrome.exe and chromedriver.exe open inside the stage dir, and the copy
    # then dies with "The process cannot access the file ... because it is being
    # used by another process".  That failure is worse than it reads: staging
    # stops halfway, leaving a NEW Chrome beside the OLD driver, a pair every
    # later run rejects as a version mismatch.
    #
    # Only three things are ever stopped: chrome.exe running from the stage dir,
    # any chromedriver.exe (it exists solely to drive the browser this build
    # bundles) and the compiled app that spawns them (arrow.exe / LoOper.exe from
    # dist).  A python dev run is never touched, and neither is the user's own
    # Chrome installation.
    $stopped = @()
    $stageFull = [System.IO.Path]::GetFullPath($ChromeStageDir)
    $distFull = [System.IO.Path]::GetFullPath((Split-Path $AppExe -Parent))
    $procs = @()
    try { $procs = @(Get-Process -Name chrome, chromedriver, arrow, LoOper -ErrorAction SilentlyContinue) } catch { }
    foreach ($p in $procs) {
        if (-not $p) { continue }
        $path = ''
        try { $path = [string]$p.Path } catch { $path = '' }
        $ours = $false
        switch ($p.ProcessName) {
            'chromedriver' { $ours = $true }
            'chrome'       { $ours = $path -and $path.StartsWith($stageFull, [StringComparison]::OrdinalIgnoreCase) }
            default        { $ours = $path -and $path.StartsWith($distFull, [StringComparison]::OrdinalIgnoreCase) }
        }
        if (-not $ours) { continue }
        try {
            Stop-Process -Id $p.Id -Force -ErrorAction Stop
            $stopped += "$($p.ProcessName) (pid $($p.Id))"
        } catch {
            Write-Warning "  could not stop $($p.ProcessName) pid $($p.Id): $($_.Exception.Message)"
        }
    }
    if ($stopped.Count -gt 0) {
        Write-Host "  Stopped browser holders: $($stopped -join ', ')" -ForegroundColor Gray
        # A browser releases its image sections just after the process is gone.
        Start-Sleep -Milliseconds 600
    }
    return $stopped.Count
}

function Copy-StagedFile([string]$Source, [string]$Destination, [string]$Label, [switch]$Recurse) {
    # Retry rather than abort: the commonest cause of a locked file here is a
    # browser that is exiting with the build, not a real collision.  Three tries
    # over ~1.5 s covers that; a genuine failure ends the build with the file
    # name and the reason instead of an IOException from mid-pipeline.
    for ($i = 1; $i -le 3; $i++) {
        try {
            Copy-Item $Source $Destination -Recurse:$Recurse -Force -ErrorAction Stop
            return $true
        } catch [System.IO.IOException] {
            if ($i -eq 3) {
                Write-Error "$Label is still locked after $i attempts: $($_.Exception.Message)  Close the app (and every Chrome it opened), then re-run."
                exit 1
            }
            Stop-StagedBrowserHolders | Out-Null
            Start-Sleep -Milliseconds 500
        }
    }
}

function Stage-UpdaterPayload([string]$Src, [string]$Dest, [string]$Channel, [string]$ExePath) {
    # The payload the installer CARRIES (harvested from dist into cab{N}.cab): the
    # exe, the JS tree, node_modules and the channel descriptor.  All of it is
    # required - "copy only when missing" once left a peer without node_modules in
    # dist, the app could not run it, and the updater became a folder users
    # dropped into the install dir by hand.
    if (-not (Test-Path (Join-Path $Src "main.js"))) {
        throw "release peer missing at $Src - the installer would ship no updater"
    }
    # Replace, never merge: a tree left in dist by an older build (one without
    # node_modules, or with an obsolete peer) must not be harvested into the cabs.
    if (Test-Path $Dest) { Remove-Item $Dest -Recurse -Force }
    New-Item -ItemType Directory -Path (Split-Path $Dest -Parent) -Force | Out-Null
    Copy-Item $Src $Dest -Recurse -Force
    if ($Channel -and (Test-Path $Channel)) {
        Copy-StagedFile $Channel (Join-Path $Dest "arrow-channel.json") "arrow-channel.json" | Out-Null
    }
    $bare = Join-Path $Dest "node_modules\bare-runtime-win32-x64\bin\bare.exe"
    if (-not (Test-Path $bare)) { throw "Bare runtime missing at $bare - cannot build ArrowUpdater.exe" }

    # The GUI-subsystem exe is normally emitted by the spec during a full
    # PyInstaller build.  An incremental MSI build reuses dist, so it has to be
    # produced here or the package ships no exe and nothing to run the peer tree
    # the cabs carry.
    $needs = -not (Test-Path $ExePath)
    if (-not $needs) { $needs = (Get-Item $bare).LastWriteTime -gt (Get-Item $ExePath).LastWriteTime }
    if ($needs) {
        # Captured, not echoed: a function's return value is its output, and the
        # build's "staged N MB" line would otherwise arrive as two values.
        $copied = & $PythonExe (Join-Path $PSScriptRoot "build_updater.py") --silent-copy $bare $ExePath 2>&1
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $ExePath)) {
            throw "Failed to build $ExePath from $bare`: $($copied -join ' ')"
        }
        Write-Host "  Built ArrowUpdater.exe -> $ExePath" -ForegroundColor Gray
    }
    return [math]::Round(((Get-ChildItem $Dest -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB, 0)
}

$LocalChromeRoot = Get-ChromeInstallRoot
$LocalChromeVersionDir = if ($LocalChromeRoot) { Get-NewestChromeVersionDir $LocalChromeRoot } else { $null }
if (-not $LocalChromeRoot -or -not $LocalChromeVersionDir) {
    Write-Warning "Chrome not found on this machine - web nodes will use the system Chrome on target machines"
} else {
    # Stop the browser first: whatever is running it holds chrome.exe and
    # chromedriver.exe inside the stage dir, and the copies below would fail
    # halfway - leaving the mismatched Chrome/driver pair that this whole block
    # exists to prevent.
    Stop-StagedBrowserHolders | Out-Null
    $chromeVersion = Split-Path $LocalChromeVersionDir -Leaf
    $MarkerFile = Join-Path $ChromeStageDir ".chrome-version"
    $marker = if (Test-Path $MarkerFile) { (Get-Content $MarkerFile -Raw -ErrorAction SilentlyContinue).Trim() } else { '' }
    if ($marker -eq $chromeVersion -and (Test-Path (Join-Path $ChromeStageDir "chrome.exe"))) {
        Write-Host "  Chrome $chromeVersion already staged (unchanged)" -ForegroundColor Gray
    } else {
        Write-Host "  Staging Chrome $chromeVersion from $LocalChromeRoot ..." -ForegroundColor Gray
        New-Item -ItemType Directory -Path $ChromeStageDir -Force | Out-Null
        Get-ChildItem $ChromeStageDir -Force | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        foreach ($rootFile in @("chrome.exe", "chrome_proxy.exe")) {
            $rf = Join-Path $LocalChromeRoot $rootFile
            if (Test-Path $rf) { Copy-StagedFile $rf (Join-Path $ChromeStageDir $rootFile) $rootFile | Out-Null }
        }
        Copy-StagedFile $LocalChromeVersionDir (Join-Path $ChromeStageDir $chromeVersion) $chromeVersion -Recurse | Out-Null
        Set-Content -Path $MarkerFile -Value $chromeVersion
    }
    $driver = Get-UcDriverPath -ChromeVersion $chromeVersion
    if ($driver) {
        Copy-StagedFile $driver (Join-Path $ChromeStageDir "chromedriver.exe") "chromedriver.exe" | Out-Null
        $stagedDriverVersion = (Get-Item (Join-Path $ChromeStageDir 'chromedriver.exe')).VersionInfo.FileVersion
        Write-Host "  Staged chromedriver $stagedDriverVersion" -ForegroundColor Gray
        if (-not $stagedDriverVersion.StartsWith("$chromeVersion")) {
            Write-Error "Staged chromedriver $stagedDriverVersion does not match Chrome $chromeVersion - web nodes would fail at runtime.  Delete $ChromeStageDir, $env:APPDATA\undetected_chromedriver and $(Join-Path $PSScriptRoot 'chrome-cft'), then re-run."
            exit 1
        }
    } else {
        Write-Warning "No chromedriver matching Chrome $chromeVersion - the bundled browser will fetch its own driver at runtime"
    }
}
$ChromeStageExe = Join-Path $ChromeStageDir "chrome.exe"
if (Test-Path $ChromeStageExe) {
    $chromeSizeMB = [math]::Round(((Get-ChildItem $ChromeStageDir -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB, 0)
    Write-Host "  Staged local Chrome ($chromeSizeMB MB) at $ChromeStageDir" -ForegroundColor Gray
}

# The incremental path reuses dist\arrow\arrow.exe.  That exe is the ONLY
# carrier of the app's Python code (everything is compiled into its PYZ), so
# a source edit newer than the exe would be silently left out of the
# installer - the build would "succeed" while shipping the previous code.
# Compare the app tree against the exe and rebuild when the code is newer.
$SourceRoots = @(
    (Join-Path $ProjectRoot "LoOper")
) | Where-Object { Test-Path $_ }
$NewestSource = $SourceRoots | ForEach-Object {
    Get-ChildItem -Path $_ -Recurse -File -Filter *.py -ErrorAction SilentlyContinue
} | Measure-Object LastWriteTime -Maximum
$ExeStale = $false
if ((Test-Path $AppExe) -and $NewestSource.Count -and
    ((Get-Item $AppExe).LastWriteTime -lt $NewestSource.Maximum)) {
    $ExeStale = $true
    Write-Host ("arrow.exe is older than the source ($((Get-Item $AppExe).LastWriteTime) < " +
        "$($NewestSource.Maximum)) - rebuilding instead of reusing it") -ForegroundColor Yellow
}

if ((-not (Test-Path $AppExe)) -or $ExeStale) {
    if (-not (Test-Path $SpecFile)) {
        Write-Error "Spec file not found: $SpecFile"
        exit 1
    }
    Write-Host "Building arrow executable (PyInstaller)..." -ForegroundColor Green
    Push-Location $ProjectRoot
    & $PythonExe -m PyInstaller -y $SpecFile --distpath (Join-Path $ProjectRoot "dist") --workpath (Join-Path $ProjectRoot "build")
    $BuildExitCode = $LASTEXITCODE
    Pop-Location
    if ($BuildExitCode -ne 0 -or -not (Test-Path $AppExe)) {
        Write-Error "Failed to build arrow.exe into $DistDir"
        exit 1
    }
} elseif ($PatchWasStale) {
    # The patches were stale in site-packages, so the existing arrow.exe was
    # compiled WITHOUT them; the incremental path reuses it and the MSI would
    # ship the stock canvas.  Not deleted automatically - a full PyInstaller
    # rebuild is expensive - but never silent.
    Write-Warning "$AppExe was built before the vendored library patches were applied, so the installer would ship the STOCK NodeGraphQt canvas (wrong node cards, floating ports). Delete $DistDir and re-run this script to rebuild with the patches."
}

# Stage web node resources into dist for WiX bundling.  A full PyInstaller
# rebuild puts inject JS + the local Chrome in _internal via the spec; this
# keeps incremental MSI builds (arrow.exe exists, PyInstaller skipped) from
# producing an installer that is missing them.
Write-Host "Staging web node resources into dist..." -ForegroundColor Green
$WebInjectSrc = Join-Path $ProjectRoot "LoOper\player\web\inject"
foreach ($injDest in @(
        (Join-Path $DistDir "_internal\player\web\inject"),
        (Join-Path $DistDir "_internal\LoOper\player\web\inject")
    )) {
    if ((Test-Path (Join-Path $WebInjectSrc "locators.js")) -and -not (Test-Path (Join-Path $injDest "locators.js"))) {
        New-Item -ItemType Directory -Path $injDest -Force | Out-Null
        Copy-Item (Join-Path $WebInjectSrc "*") $injDest -Force
        Write-Host "  Staged web inject JS -> $injDest" -ForegroundColor Gray
    }
}
$ChromeDistDest = Join-Path $DistDir "_internal\bin\chrome"
if ((Test-Path $ChromeStageExe) -and -not (Test-Path (Join-Path $ChromeDistDest "chrome.exe"))) {
    New-Item -ItemType Directory -Path $ChromeDistDest -Force | Out-Null
    Copy-Item (Join-Path $ChromeStageDir "*") $ChromeDistDest -Recurse -Force
    Write-Host "  Staged local Chrome -> $ChromeDistDest" -ForegroundColor Gray
}

# Stage the BUNDLED GGUF MODELS into dist for WiX bundling.  A full
# PyInstaller rebuild puts them in via LoOperApp.spec; this keeps incremental
# MSI builds (arrow.exe exists, PyInstaller skipped) from producing an installer
# with no models and, worse, an app that would try to reach the network for
# them - AI/model_downloads.py refuses to download in an offline build.
# Missing source model = broken payload, so fail here rather than on a
# customer's air-gapped machine.
Write-Host "Staging bundled GGUF models into dist..." -ForegroundColor Green
$BundledModels = @(
    "BitNet-b1.58-2B-4T\ggml-model-i2_s.gguf",
    "laya-GGUF\laya_english_ud_q4_k_m.gguf",
    "laya-GGUF\laya_english_q8_0.gguf",
    "LFM2.5-VL-450M-GGUF\LFM2.5-VL-450M-Q8_0.gguf",
    "LFM2.5-VL-450M-GGUF\mmproj-LFM2.5-VL-450m-Q8_0.gguf",
    "LocateAnything-3B-Q8_0.gguf",
    "mmproj-LocateAnything-3B-BF16.gguf",
    "embeddinggemma-300M-Q8_0.gguf",
    "llama-3.2-3b-instruct-q8_0.gguf"
)
$ModelsSrcDir = Join-Path $ProjectRoot "LoOper\AI\models"
$ModelsDistDir = Join-Path $DistDir "AI\models"
$MissingModels = @()
$ModelMB = 0
foreach ($rel in $BundledModels) {
    $src = Join-Path $ModelsSrcDir $rel
    if (-not (Test-Path $src)) { $MissingModels += $rel; continue }
    $dst = Join-Path $ModelsDistDir $rel
    $NeedCopy = -not (Test-Path $dst)
    if (-not $NeedCopy) { $NeedCopy = (Get-Item $dst).Length -ne (Get-Item $src).Length }
    if ($NeedCopy) {
        New-Item -ItemType Directory -Path (Split-Path $dst -Parent) -Force | Out-Null
        Copy-Item $src $dst -Force
    }
    $ModelMB += [math]::Round((Get-Item $src).Length / 1MB, 0)
}
if ($MissingModels.Count -gt 0) {
    Write-Error "Installer would ship without bundled models - missing under ${ModelsSrcDir}: $($MissingModels -join ', ')"
    exit 1
}
Write-Host "  Staged $($BundledModels.Count) GGUF models ($ModelMB MB) -> dist\AI\models" -ForegroundColor Gray

# PyInstaller nests data files under _internal, so the spec's model entries land
# in dist\arrow\_internal\AI\models while every reader resolves
# dist\arrow\AI\models (AI/config_loader.get_models_dir - the folder beside
# arrow.exe).  Shipping both is what produced two model trees in an installed
# app: the picker listed one, the engine loaded the other, and any model that
# only existed in the second one failed.  Fold anything the staging step above
# did not already place, then delete the duplicate tree so the MSI carries ONE
# AI\models folder.
$InternalModelsDir = Join-Path $DistDir "_internal\AI\models"
if (Test-Path $InternalModelsDir) {
    $FoldedCount = 0
    foreach ($f in Get-ChildItem $InternalModelsDir -Recurse -File) {
        $rel = $f.FullName.Substring($InternalModelsDir.Length).TrimStart('\')
        $dst = Join-Path $ModelsDistDir $rel
        if (Test-Path $dst) { continue }
        New-Item -ItemType Directory -Path (Split-Path $dst -Parent) -Force | Out-Null
        Move-Item $f.FullName $dst
        $FoldedCount++
    }
    Remove-Item $InternalModelsDir -Recurse -Force
    Write-Host "  Folded _internal\AI\models into AI\models ($FoldedCount moved; duplicate tree removed)" -ForegroundColor Gray
}

# Stage the bundled llama.cpp ENGINE into dist for WiX bundling (incremental
# path - a full PyInstaller rebuild bundles it via LoOperApp.spec).  Source is
# the fork build in LoOper\AI\bin; Sync-LlamaBinaries drops stale engine files
# first so two engine sets can never mix in one _internal\bin.
Write-Host "Staging bundled llama.cpp engine into dist..." -ForegroundColor Green
$EngineSrcDir = Join-Path $ProjectRoot "LoOper\AI\bin"
if (Test-Path $EngineSrcDir) {
    Sync-LlamaBinaries -SourceDir $EngineSrcDir -DestDir (Join-Path $DistDir "_internal\bin")
    $EngineStaged = Get-ChildItem (Join-Path $DistDir "_internal\bin") -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^(llama|ggml|mtmd)' }
    $EngineMB = [math]::Round((($EngineStaged | Measure-Object Length -Sum).Sum) / 1MB, 0)
    Write-Host "  Staged $($EngineStaged.Count) engine files ($EngineMB MB) -> _internal\bin" -ForegroundColor Gray
} else {
    Write-Error "llama.cpp engine missing at $EngineSrcDir - the installer would ship without local inference"
    exit 1
}

# Stage the peer auto-update runtime into dist for WiX bundling.
Write-Host "Staging peer auto-update runtime into dist..." -ForegroundColor Green
$ReleasePeerSrc = Join-Path $ProjectRoot "LoOper\release_peer"
$ReleasePeerDest = Join-Path $DistDir "_internal\release_peer"
$UpdaterExe = Join-Path $DistDir "ArrowUpdater.exe"
try {
    $PeerMB = Stage-UpdaterPayload -Src $ReleasePeerSrc -Dest $ReleasePeerDest `
        -Channel (Join-Path $ProjectRoot "arrow-channel.json") -ExePath $UpdaterExe
} catch {
    Write-Error $_.Exception.Message
    exit 1
}
Write-Host "  Staged release_peer -> $ReleasePeerDest ($PeerMB MB)" -ForegroundColor Gray
# A PyInstaller build from before this staging step also put a copy under
# _internal.  Two files named ArrowUpdater.exe in one package is 44 MB of dead
# weight: updater.py and the app both run dist\ArrowUpdater.exe - the one beside
# arrow.exe.
$StrayUpdater = Join-Path $DistDir "_internal\ArrowUpdater.exe"
if (Test-Path $StrayUpdater) {
    Remove-Item $StrayUpdater -Force -ErrorAction SilentlyContinue
    Write-Host "  Removed the duplicate _internal\ArrowUpdater.exe (ships once, at the install root)" -ForegroundColor Gray
}
$BareExe = Join-Path $ReleasePeerDest "node_modules\bare-runtime-win32-x64\bin\bare.exe"

# 2.5. Sign the built executables (self-signed; skipped with a warning when
#       the cert has not been created yet).
Write-Host "Signing desktop binaries..." -ForegroundColor Green
Sign-File $AppExe

# 2.6. The llama.cpp SOURCE tree is no longer shipped and no engine is built on
#      the target machine: the fork engine itself is bundled (spec + the staging
#      step above), so the installer carries a known-good engine and never
#      downloads or compiles one after the fact.  setup_llama_engine.ps1 stays in
#      the repo for manual/dev rebuilds but is not part of the payload.

# 3. Check for WiX Toolset
Write-Host "Checking for WiX Toolset..."
$WixInstalled = Get-Command wix -ErrorAction SilentlyContinue

if (-not $WixInstalled) {
    Write-Host "WiX Toolset (v4+) not found." -ForegroundColor Yellow
    Write-Host "You can install it using dotnet tool:"
    Write-Host "  dotnet tool install --global wix"
    Write-Host ""
    Write-Host "If you don't have .NET SDK, please install it from: https://dotnet.microsoft.com/download"
    Write-Host "Or download WiX binaries from: https://wixtoolset.org/releases/"
    
    $Choice = Read-Host "Would you like to try installing WiX now? (Y/N)"
    if ($Choice -eq 'Y' -or $Choice -eq 'y') {
        dotnet tool install --global wix
        $WixInstalled = Get-Command wix -ErrorAction SilentlyContinue
    }
}

if (-not $WixInstalled) {
    Write-Warning "WiX not found. I will still generate the .wxs file for you."
}

# 2.7. The updater is part of the payload, so a package WITHOUT it is a broken
#      package: no peer for the session, no update funnel, and every other
#      machine loses a seeder.  Check every part the cabs must carry
#      before WiX runs, and fail here rather than on a user's machine.
Write-Host "Verifying the updater payload..." -ForegroundColor Green
$UpdaterPayload = [ordered]@{
    "dist\ArrowUpdater.exe"                                      = (Join-Path $DistDir "ArrowUpdater.exe")
    "_internal\release_peer\main.js"                             = (Join-Path $ReleasePeerDest "main.js")
    "_internal\release_peer\control.js"                          = (Join-Path $ReleasePeerDest "control.js")
    "_internal\release_peer\lib\peer.js"                         = (Join-Path $ReleasePeerDest "lib\peer.js")
    # The compute pool rides the same tree: without it the released app has an
    # AI Settings tab that can never announce or count anything.
    "_internal\release_peer\lib\pool.js"                         = (Join-Path $ReleasePeerDest "lib\pool.js")
    "_internal\release_peer\arrow-channel.json"                  = (Join-Path $ReleasePeerDest "arrow-channel.json")
    "_internal\release_peer\node_modules\bare-runtime-win32-x64\bin\bare.exe" = $BareExe
}
$UpdaterMissing = @()
foreach ($entry in $UpdaterPayload.GetEnumerator()) {
    if (-not (Test-Path $entry.Value)) { $UpdaterMissing += $entry.Key }
}
if ($UpdaterMissing.Count -gt 0) {
    Write-Error "Installer would ship without a working updater - missing: $($UpdaterMissing -join ', ')"
    exit 1
}
# Present exactly ONCE, at the install root: a second copy under _internal is
# an old PyInstaller layout that wastes 44 MB inside the cabs.
if (Test-Path (Join-Path $DistDir "_internal\ArrowUpdater.exe")) {
    Write-Error "Installer would carry ArrowUpdater.exe twice (dist root + _internal) - remove dist\_internal\ArrowUpdater.exe and re-run"
    exit 1
}
$UpdaterPayloadMB = [math]::Round(((Get-ChildItem $ReleasePeerDest -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB, 0)
Write-Host "  Updater payload complete ($UpdaterPayloadMB MB under _internal\release_peer + ArrowUpdater.exe)" -ForegroundColor Gray

# 3. Generate .wxs file using Python
Write-Host "Generating WiX source file (.wxs)..."
Push-Location $PSScriptRoot
& $PythonExe generate_wxs.py
$GenerateExitCode = $LASTEXITCODE
Pop-Location
if ($GenerateExitCode -ne 0) {
    Write-Error "Failed to generate .wxs file."
    exit 1
}

# 4. Build MSI
if ($WixInstalled) {
    Write-Host "Building MSI..." -ForegroundColor Green
    # Cabinets from an EARLIER build (one with more cabs, or with models that
    # are no longer bundled) would otherwise stay in this folder and be
    # shipped alongside the new package - the MSI's Media table only references
    # the cabs WiX just wrote, so the leftovers are dead weight at best.
    Get-ChildItem $PSScriptRoot -File -Filter "cab*.cab" -ErrorAction SilentlyContinue | Remove-Item -Force
    wix eula accept wix7 *> $null
    wix extension add -g WixToolset.UI.wixext *> $null
    Push-Location $PSScriptRoot
    wix build -acceptEula wix7 -arch x64 $WxsFile -ext WixToolset.UI.wixext -o $MsiFile
    $WixExitCode = $LASTEXITCODE
    Pop-Location
    if ($WixExitCode -eq 0) {
        Write-Host "Successfully created $MsiFile" -ForegroundColor Green
        # Sign the MSI after WiX builds it (self-signed).
        Sign-File $MsiFile
        # The elevated entry point users are meant to double-click.  Built only
        # after the MSI exists so the release always carries a matching pair.
        if (-not (Build-Launcher)) { exit 1 }
        # EmbedCab="no": payload ships as external cabinets next to the MSI.
        # Windows Installer starts a new cabinet at 1800 MB (see generate_wxs.py)
        # and hard-caps a single cabinet at 2 GB, so the bundled models spread
        # over several cabs - every one of them must ship beside arrow.msi.
        $CabFiles = Get-ChildItem $PSScriptRoot -File -Filter "cab*.cab" -ErrorAction SilentlyContinue
        if ($CabFiles) {
            $cabMB = [math]::Round((($CabFiles | Measure-Object Length -Sum).Sum) / 1MB, 0)
            Write-Host "  Payload cabinets ($($CabFiles.Count) files, $cabMB MB) - distribute with arrow.msi:" -ForegroundColor Cyan
            $CabFiles | ForEach-Object { Write-Host "    $($_.Name)" -ForegroundColor Gray }
        }
        # Models >= 2 GB cannot be a single MSI file (WIX0263), so
        # generate_wxs.py leaves them out of the cabs; they travel beside the
        # .msi and install_big_model.ps1 copies them from [SourceDir] into
        # <install>\AI\models after InstallFinalize.  Still a single offline
        # install - just one extra file in the folder.
        $LooseModels = @(Get-ChildItem $ModelsDistDir -File -Filter "*.gguf" -ErrorAction SilentlyContinue |
            Where-Object { $_.Length -ge 2GB })
        foreach ($m in $LooseModels) {
            Copy-Item $m.FullName (Join-Path $PSScriptRoot $m.Name) -Force
            Write-Host "  Staged >=2GB model beside the MSI: $($m.Name) ($([math]::Round($m.Length / 1MB)) MB)" -ForegroundColor Gray
        }
        Write-Host ""
        Write-Host "DISTRIBUTE as a folder: Arrow_setup.exe + arrow.msi + all *.cab and *.gguf above" -ForegroundColor Cyan
        Write-Host "(Windows Installer caps a single file and a single cab at 2 GB, so the" -ForegroundColor Cyan
        Write-Host "largest models ship loose; the MSI copies them into the app models dir" -ForegroundColor Cyan
        Write-Host "during install - nothing is downloaded at runtime.)" -ForegroundColor Cyan
    } else {
        Write-Error "Failed to build MSI."
    }
} else {
    Write-Host "Please install WiX and run: wix build $WxsFile -o $MsiFile" -ForegroundColor Cyan
}

Write-Host "Done."
