@echo off
setlocal

:: ============================================================================
::  arrow / LoOper - one-shot bootstrap + launcher
:: ----------------------------------------------------------------------------
::  Clone the repo and run this file on a freshly-imaged Windows PC.  It will:
::    0. PULL the latest source from the remote repo (skipped when git missing)
::    0b. INSTALL prerequisites up-front: Python 3.11 (winget, else python.org)
::        and - when llama.cpp still has to be built - the C++ toolchain
::        (CMake + VS Build Tools).  No manual steps for the user.
::    0c. INSTALL phone-client build prerequisites: Node.js, JDK 17, GitHub CLI,
::        Gradle, Android Studio, Android SDK command-line tools + platform 35
::        + NDK 27.2.12479018, and persist JAVA_HOME / ANDROID_HOME.
::        Set SKIP_PHONE=1 to skip.
::    1. create the Python virtual environment and install dependencies
::    2. provide the llama.cpp engine: reuse an existing build, else build
::       LoOper\utils\llama.cpp (installing CMake + VS Build Tools when absent), else
::       download a prebuilt llama.cpp release - so no compiler is ever required
::    3. DOWNLOAD the base models + browser the app needs:
::         Laya decision engine, EmbeddingGemma, Llama-3.2-3B, LFM2.5-VL,
::         LocateAnything, PaddleOCR (det/rec/cls), Vosk STT, Piper TTS,
::         Chrome for Testing + matching chromedriver (web automation)
::    4. set up the RDP sandbox session (OPTIONAL - needs Administrator)
::    5. ask Debug vs Normal, then launch LoOper\main.py
::  Elevation is NOT required for steps 0-3 and 5.
:: ============================================================================

:: ---- Elevation is OPTIONAL -------------------------------------------------
:: Everything except the RDP sandbox runs per-user with no admin rights, so we
:: do NOT force a UAC relaunch (that also broke launches from paths with
:: spaces).  The RDP step below self-skips when not elevated.
net session >nul 2>&1
if %errorlevel% equ 0 (set "IS_ADMIN=1") else (set "IS_ADMIN=")

set "ROOT=%~dp0"
set "VENV_DIR=%ROOT%.venv"
set "PYTHON=python"
set "AI_BIN=%ROOT%LoOper\AI\bin"
set "AI_MODELS=%ROOT%LoOper\AI\models"
set "LAY_DIR=%AI_MODELS%\laya-GGUF"
set "LFM_DIR=%AI_MODELS%\LFM2.5-VL-450M-GGUF"
set "DATA_DIR=%ROOT%LoOper\data"
set "VOSK_DIR=%DATA_DIR%\vosk_models"
set "PIPER_DIR=%DATA_DIR%\piper_voices"

:: ============================================================================
::  0. Pull the latest source from the remote repo
:: ============================================================================
pushd "%ROOT%"
where git >nul 2>&1
if errorlevel 1 (
  echo [git] git not found on PATH - skipping update.
) else (
  git rev-parse --is-inside-work-tree >nul 2>&1
  if errorlevel 1 (
    echo [git] "%ROOT%" is not a git repository - skipping update.
  ) else (
    echo [git] Pulling latest from remote...
    git pull
    if errorlevel 1 (
      echo [git] git pull FAILED - see the error above; continuing with existing source.
    ) else (
      echo [git] git pull OK - source is up to date.
    )
  )
)
popd

:: ============================================================================
::  0b. Bootstrap EVERY prerequisite up-front - Python 3.11, and the C++
::      toolchain (CMake + VS Build Tools) whenever llama.cpp must be built -
::      so nothing is left for the user to install by hand.
:: ============================================================================
call :ensure_prereqs

:: ============================================================================
::  0c. Phone-client build prerequisites (LoOper/phone_client - Pear/Bare app)
::      Node.js, JDK 17, GitHub CLI, Android SDK 35 + NDK, and persisted
::      JAVA_HOME / ANDROID_HOME.  Skipped entirely when SKIP_PHONE=1.
:: ============================================================================
call :ensure_phone_prereqs

:: ============================================================================
::  1. Virtual environment + Python dependencies
:: ============================================================================
if not exist "%VENV_DIR%\Scripts\python.exe" (
  echo [setup] Creating virtual environment...
  "%PYTHON%" -m venv "%VENV_DIR%"
)

call "%VENV_DIR%\Scripts\activate.bat"

echo [setup] Installing Python dependencies (pip install -e .)...
python -m pip install --upgrade pip
pushd "%ROOT%"
python -m pip install -e .
:: The editable install alone omits part of the runtime set (web automation,
:: piper-tts, pyqtgraph, lap).  Install the authoritative pinned lock too so a
:: fresh clone gets the exact environment the MSI build ships.
python -m pip install -r "%ROOT%build_pipeline\requirements.txt"
set "PIP_RC=%errorlevel%"
popd
if not "%PIP_RC%"=="0" (
  echo [error] pip install failed - fix the error above and re-run.
  pause
  exit /b 1
)

:: ============================================================================
::  1b. Apply vendored library patches (pip install drops the stock wheels)
:: ============================================================================
call :apply_patches

:: ============================================================================
::  2. Provide the llama.cpp engine (existing build, source build, or prebuilt)
:: ============================================================================
call :build_llamacpp

:: ============================================================================
::  3. Download the base models (existing files are skipped)
:: ============================================================================
call :download_models

:: ============================================================================
::  4. RDP sandbox session setup  (OPTIONAL - needs Administrator)
:: ============================================================================
if not defined IS_ADMIN (
  echo [rdp] Not elevated - skipping the optional RDP sandbox setup.
  echo       ^(Re-run this file "as Administrator" only if you need the RDP agent sandbox.^)
  goto :after_rdp
)
set "RDPWRAP_BIN=%ROOT%LoOper\utils\rdpwrap\bin"
set "AGENT_USER=LoOperAgent"
set "AGENT_PASS=LoOperPassword123!"

if not exist "%RDPWRAP_BIN%\RDPWInst.exe" (
  echo Downloading RDPWrap release package...
  powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ErrorActionPreference='Stop';" ^
    "$zip=Join-Path $env:TEMP 'RDPWrap-v1.6.2.zip';" ^
    "Invoke-WebRequest -Uri 'https://github.com/stascorp/rdpwrap/releases/download/v1.6.2/RDPWrap-v1.6.2.zip' -OutFile $zip;" ^
    "$tmp=Join-Path $env:TEMP ('RDPWrapExtract_' + [guid]::NewGuid().ToString('N'));" ^
    "New-Item -ItemType Directory -Path $tmp | Out-Null;" ^
    "Expand-Archive -Path $zip -DestinationPath $tmp -Force;" ^
    "Get-ChildItem -Path $tmp -Recurse -Filter '*.exe' | ForEach-Object { Copy-Item -Path $_.FullName -Destination '%RDPWRAP_BIN%' -Force };" ^
    "Remove-Item -Path $zip -Force;" ^
    "Remove-Item -Path $tmp -Recurse -Force;"
)

if exist "%RDPWRAP_BIN%\RDPWInst.exe" (
  echo Installing RDPWrap...
  "%RDPWRAP_BIN%\RDPWInst.exe" -i -o
  "%RDPWRAP_BIN%\RDPWInst.exe" -w

  if exist "C:\Program Files\RDP Wrapper" (
    echo Fetching latest community rdpwrap.ini...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "try { Invoke-WebRequest -Uri 'https://raw.githubusercontent.com/sebaxakerhtc/rdpwrap.ini/master/rdpwrap.ini' -OutFile 'C:\Program Files\RDP Wrapper\rdpwrap.ini' -UseBasicParsing } catch { }"
    net stop TermService /y >nul 2>&1
    net start TermService >nul 2>&1
  )
) else (
  echo RDPWInst.exe not found; skipping RDPWrap install.
)

net user "%AGENT_USER%" >nul 2>&1
if %errorlevel% neq 0 (
  echo Creating local agent user "%AGENT_USER%"...
  net user "%AGENT_USER%" "%AGENT_PASS%" /add /passwordchg:no /expires:never >nul
)

echo Adding "%AGENT_USER%" to Remote Desktop Users...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$u='%AGENT_USER%';" ^
  "$sid=New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-555');" ^
  "$g=$sid.Translate([System.Security.Principal.NTAccount]).Value.Split('\')[-1];" ^
  "cmd /c ('net localgroup ' + ('\"' + $g + '\"') + ' ' + $u + ' /add') | Out-Null"

echo Adding "%AGENT_USER%" to Administrators...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$u='%AGENT_USER%';" ^
  "$sid=New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544');" ^
  "$g=$sid.Translate([System.Security.Principal.NTAccount]).Value.Split('\')[-1];" ^
  "cmd /c ('net localgroup ' + ('\"' + $g + '\"') + ' ' + $u + ' /add') | Out-Null"

echo Enabling alternate shell support...
reg add "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Terminal Server\TSAppAllowList" /v fDisabledAllowList /t REG_DWORD /d 1 /f >nul 2>&1

echo Enabling Windows Firewall rules for Remote Desktop...
netsh advfirewall firewall set rule group="remote desktop" new enable=Yes >nul 2>&1

cmdkey /generic:TERMSRV/127.0.0.2 /user:%AGENT_USER% /pass:%AGENT_PASS% >nul 2>&1

:after_rdp

:: ============================================================================
::  5. Launch - pick Debug (terminal visible) or Normal (no console)
:: ============================================================================
cd /d "%ROOT%"
echo.
echo   How do you want to start arrow?
echo     [D] Debug  - LoOper\main.py with the terminal visible (logs / tracebacks)
echo     [N] Normal - LoOper\main.py without a console window
choice /C DN /N /M "   Choose [D]ebug or [N]ormal: "
if errorlevel 2 goto launch_normal
goto launch_debug

:launch_debug
echo [run] Debug mode - terminal visible. Close this window to stop the app.
set "PYTHONFAULTHANDLER=1"
set "PYTHONUNBUFFERED=1"
"%VENV_DIR%\Scripts\python.exe" "%ROOT%LoOper\main.py"
echo.
echo [run] LoOper exited with code %errorlevel%.
pause
goto :eof

:launch_normal
echo [run] Normal mode - launching without a console window...
start "LoOper" "%VENV_DIR%\Scripts\pythonw.exe" "%ROOT%LoOper\main.py"
goto :eof


:: ============================================================================
::  :build_llamacpp - provide the local inference engine.  Reuses an existing
::  fork build; else builds LoOper\utils\llama.cpp (its CMake + VS Build Tools
::  toolchain was already ensured up-front by :ensure_prereqs); else downloads
::  a prebuilt llama.cpp release.  Binaries are staged into LoOper\AI\bin AND
::  left in LoOper\utils\llama.cpp\build\bin (where the app looks in SOURCE mode).
:: ============================================================================
:build_llamacpp
set "LLAMA_SRC=%ROOT%LoOper\utils\llama.cpp"
set "LLAMA_BUILD=%LLAMA_SRC%\build"
set "LLAMA_BIN=%LLAMA_BUILD%\bin"
set "LLAMA_VK_BIN=%LLAMA_SRC%\build-vulkan\bin\Release"

:: Already built? stage and done.
if exist "%LLAMA_VK_BIN%\llama-server.exe" (
  echo [llama] Existing Vulkan build found - staging binaries.
  call :stage_llama "%LLAMA_VK_BIN%"
  exit /b 0
)
if exist "%LLAMA_BIN%\Release\llama-server.exe" (
  echo [llama] Existing build found - staging binaries.
  call :stage_llama "%LLAMA_BIN%\Release"
  exit /b 0
)
if exist "%LLAMA_BIN%\llama-server.exe" (
  echo [llama] Existing build found - staging binaries.
  call :stage_llama "%LLAMA_BIN%"
  exit /b 0
)

if not exist "%LLAMA_SRC%\CMakeLists.txt" (
  echo [llama] Source not found at "%LLAMA_SRC%" - using a prebuilt release.
  call :get_prebuilt_llama
  exit /b 0
)

:: Toolchain was already ensured up-front by :ensure_prereqs; re-check here.
call :refresh_path
where cmake >nul 2>&1
if errorlevel 1 (
  echo [llama] CMake unavailable - using a prebuilt llama.cpp release instead.
  call :get_prebuilt_llama
  exit /b 0
)

:: Backends: enable Vulkan when the SDK is present, else CPU-only build.
set "BACKEND_FLAGS="
if defined VULKAN_SDK (
  echo [llama] Vulkan SDK detected - enabling the Vulkan backend.
  set "BACKEND_FLAGS=-DGGML_VULKAN=ON"
) else (
  echo [llama] No Vulkan SDK - building CPU-only ^(works everywhere^).
)

:: CPU instruction set: llama.cpp DEFAULTS GGML_AVX2/FMA/F16C=ON, and on MSVC
:: that bakes /arch:AVX2 into ggml-cpu.dll.  Such a binary dies with
:: STATUS_ILLEGAL_INSTRUCTION (0xC000001D) on any CPU WITHOUT AVX2 (VMs, older
:: or low-power CPUs) - the "llama-server cannot start" failure seen on fresh
:: PCs.  Build ALL CPU variants instead, so a dispatcher picks the best ISA the
:: target CPU actually supports (down to SSE4.2): runs everywhere, still fast
:: where AVX2/AVX512 exist.  Fallback if variants are unavailable: an SSE4.2
:: baseline via -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_FMA=OFF -DGGML_F16C=OFF
set "CPU_FLAGS=-DGGML_NATIVE=OFF -DGGML_CPU_ALL_VARIANTS=ON"

:: Architecture: x64 (default) or arm64.
set "ARCH_FLAG="
if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "ARCH_FLAG=-A arm64"

echo [llama] Configuring...
cmake -S "%LLAMA_SRC%" -B "%LLAMA_BUILD%" -DCMAKE_BUILD_TYPE=Release %BACKEND_FLAGS% %CPU_FLAGS% %ARCH_FLAG% -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF
if errorlevel 1 (
  echo [llama] CMake configure failed - falling back to a prebuilt llama.cpp release.
  call :get_prebuilt_llama
  exit /b 0
)

echo [llama] Building (this can take several minutes)...
cmake --build "%LLAMA_BUILD%" --config Release --parallel
if errorlevel 1 echo [llama] Build reported errors - continuing.

if exist "%LLAMA_BIN%\Release\llama-server.exe" (
  call :stage_llama "%LLAMA_BIN%\Release"
  exit /b 0
)
if exist "%LLAMA_BIN%\llama-server.exe" (
  call :stage_llama "%LLAMA_BIN%"
  exit /b 0
)
echo [llama] Build produced no llama-server.exe - falling back to a prebuilt release.
call :get_prebuilt_llama
exit /b 0

:stage_llama
if not exist "%AI_BIN%" mkdir "%AI_BIN%" >nul 2>&1
echo [llama] Staging EXE/DLL from %~1 -^> %AI_BIN%
for %%F in ("%~1\*.exe") do copy /Y "%%~F" "%AI_BIN%" >nul 2>&1
for %%F in ("%~1\*.dll") do copy /Y "%%~F" "%AI_BIN%" >nul 2>&1
exit /b 0


:: ============================================================================
::  :apply_patches - copy the vendored library patches over site-packages.
::  pip install always drops the STOCK wheels; the fixes live in
::  LoOper\patches (mirroring site-packages) and must be re-applied after
::  every install.  Idempotent - safe to run on every setup.
:: ============================================================================
:apply_patches
echo.
echo [patch] Applying vendored library patches...
"%VENV_DIR%\Scripts\python.exe" "%ROOT%LoOper\patches\apply_patches.py"
if errorlevel 1 echo [warn] patch step reported stale files - see LoOper\patches.
exit /b 0


:: ============================================================================
::  :download_models - fetch the base models the app needs
:: ============================================================================
:download_models
echo.
echo [models] Fetching base models...

:: -- Laya System-1 decision engine (models + engine binary) ------------------
:: NOTE: every Hugging Face download below is pinned to a specific revision
:: (commit sha) so an upstream repo update can never silently change the model.
call :getfile "https://huggingface.co/mys/laya-GGUF/resolve/713ae6f6e39fb54835e010485656e4484e5ec411/laya_english_ud_q4_k_m.gguf" "%LAY_DIR%\laya_english_ud_q4_k_m.gguf"
call :getfile "https://huggingface.co/mys/laya-GGUF/resolve/713ae6f6e39fb54835e010485656e4484e5ec411/laya_english_q8_0.gguf" "%LAY_DIR%\laya_english_q8_0.gguf"
call :get_laya_exe

:: -- EmbeddingGemma (offline embeddings / RAG) --------------------------------
call :getfile "https://huggingface.co/unsloth/embeddinggemma-300m-GGUF/resolve/6661a6504c30d8304af13455cb4a5d4f5bc6011f/embeddinggemma-300M-Q8_0.gguf" "%AI_MODELS%\embeddinggemma-300M-Q8_0.gguf"

:: -- Llama-3.2-3B-Instruct (default chat / chain-router model) ---------------
::    Same model the installer bundles (build_pipeline/LoOperApp.spec); saved
::    under the lowercase name the workspaces/configs refer to.
call :getfile "https://huggingface.co/unsloth/Llama-3.2-3B-Instruct-GGUF/resolve/e7d0997e49c9cb00d88b4c1a6a16aa894b0bbc31/Llama-3.2-3B-Instruct-Q8_0.gguf" "%AI_MODELS%\llama-3.2-3b-instruct-q8_0.gguf"

:: -- LFM2.5-VL (vision understanding) + vision projector ----------------------
call :getfile "https://huggingface.co/LiquidAI/LFM2.5-VL-450M-GGUF/resolve/1abed04b6fe71314d8c446a1371c03d7c332266d/LFM2.5-VL-450M-Q8_0.gguf" "%LFM_DIR%\LFM2.5-VL-450M-Q8_0.gguf"
call :getfile "https://huggingface.co/LiquidAI/LFM2.5-VL-450M-GGUF/resolve/1abed04b6fe71314d8c446a1371c03d7c332266d/mmproj-LFM2.5-VL-450m-Q8_0.gguf" "%LFM_DIR%\mmproj-LFM2.5-VL-450m-Q8_0.gguf"

:: -- LocateAnything (UI grounding / Handle node) + projector ------------------
call :getfile "https://huggingface.co/sabafallah/LocateAnything-3B-GGUF/resolve/aac6aefe07703a6c994fab05828cfa5524609380/locateanything-3b-q8_0.gguf" "%AI_MODELS%\LocateAnything-3B-Q8_0.gguf"
call :getfile "https://huggingface.co/sabafallah/LocateAnything-3B-GGUF/resolve/aac6aefe07703a6c994fab05828cfa5524609380/mmproj-locateanything-3b-bf16.gguf" "%AI_MODELS%\mmproj-LocateAnything-3B-BF16.gguf"

:: -- PaddleOCR models, Vosk STT model, Piper TTS voices -----------------------
call :get_paddle_models
call :get_vosk_model
call :get_piper_voices

:: -- Chrome for Testing + matching chromedriver (web automation) --------------
call :get_chrome

echo [models] Base models ready.
exit /b 0


:: ---- Laya engine binary (ggmlc release; Vulkan build with CPU fallback) -----
:get_laya_exe
if exist "%AI_BIN%\laya.exe" (
  echo   [skip] %AI_BIN%\laya.exe
  exit /b 0
)
call :getfile "https://github.com/monatis/ggmlc/releases/download/v0.9.6/laya-windows-x86_64-vulkan.zip" "%TEMP%\laya-win.zip"
if not exist "%TEMP%\laya-win.zip" exit /b 0
if not exist "%AI_BIN%" mkdir "%AI_BIN%" >nul 2>&1
echo   [pkg ] extracting laya.exe
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$d=Join-Path $env:TEMP 'laya_extract';" ^
  "if (Test-Path $d) { Remove-Item $d -Recurse -Force };" ^
  "Expand-Archive -Path (Join-Path $env:TEMP 'laya-win.zip') -DestinationPath $d -Force;" ^
  "$exe=Get-ChildItem -Path $d -Recurse -Filter 'laya.exe' | Select-Object -First 1;" ^
  "if ($exe) { Copy-Item $exe.FullName '%AI_BIN%\laya.exe' -Force }"
exit /b 0


:: ---- Vosk STT model --------------------------------------------------------
:get_vosk_model
if exist "%VOSK_DIR%\vosk-model-small-en-us-0.15" (
  echo   [skip] %VOSK_DIR%\vosk-model-small-en-us-0.15
  exit /b 0
)
call :getfile "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip" "%TEMP%\vosk-model-small-en-us-0.15.zip"
if not exist "%TEMP%\vosk-model-small-en-us-0.15.zip" exit /b 0
echo   [pkg ] extracting Vosk model
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "Expand-Archive -Path (Join-Path $env:TEMP 'vosk-model-small-en-us-0.15.zip') -DestinationPath '%VOSK_DIR%' -Force"
exit /b 0


:: ---- Piper TTS voices ------------------------------------------------------
:get_piper_voices
call :getfile "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/lessac/medium/en_US-lessac-medium.onnx" "%PIPER_DIR%\en_US-lessac-medium.onnx"
call :getfile "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json" "%PIPER_DIR%\en_US-lessac-medium.onnx.json"
call :getfile "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/es/es_ES/carlfm/x_low/es_ES-carlfm-x_low.onnx" "%PIPER_DIR%\es_ES-carlfm-x_low.onnx"
call :getfile "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/es/es_ES/carlfm/x_low/es_ES-carlfm-x_low.onnx.json" "%PIPER_DIR%\es_ES-carlfm-x_low.onnx.json"
exit /b 0


:: ---- Chrome for Testing + matching chromedriver (web automation) ------------
:: Deterministic browser for the WebSequence nodes (no dependence on a system
:: Chrome).  Lands as the bundle the app/spec expect:
::   LoOper\AI\bin\chrome\chrome.exe  +  chromedriver.exe  +  .chrome-version
:get_chrome
set "CHROME_DIR=%AI_BIN%\chrome"
if exist "%CHROME_DIR%\chrome.exe" if exist "%CHROME_DIR%\chromedriver.exe" (
  echo   [skip] %CHROME_DIR%
  exit /b 0
)

:: PINNED version - undetected_chromedriver requires the Chrome binary and the
:: chromedriver to match EXACTLY, and this is the version the web nodes are
:: tested against.  Bump this one line to upgrade both together.
set "CFT_VER=153.0.8010.48"
echo   [info] Chrome for Testing %CFT_VER% ^(pinned^)
set "CFT_BASE=https://storage.googleapis.com/chrome-for-testing-public/%CFT_VER%/win64"

call :getfile "%CFT_BASE%/chrome-win64.zip" "%TEMP%\cft-chrome-win64.zip"
if not exist "%TEMP%\cft-chrome-win64.zip" (
  echo   [warn] Chrome for Testing download failed - skipping.
  exit /b 0
)
call :getfile "%CFT_BASE%/chromedriver-win64.zip" "%TEMP%\cft-chromedriver-win64.zip"

if not exist "%AI_BIN%" mkdir "%AI_BIN%" >nul 2>&1
echo   [pkg ] extracting Chrome for Testing
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$d=Join-Path $env:TEMP 'cft_chrome'; if (Test-Path $d) { Remove-Item $d -Recurse -Force };" ^
  "Expand-Archive -Path (Join-Path $env:TEMP 'cft-chrome-win64.zip') -DestinationPath $d -Force;" ^
  "$dir='%CHROME_DIR%'; if (Test-Path $dir) { Get-ChildItem $dir -Force | Remove-Item -Recurse -Force } else { New-Item -ItemType Directory -Force -Path $dir | Out-Null };" ^
  "Copy-Item -Path (Join-Path $d 'chrome-win64\*') -Destination $dir -Recurse -Force;"

if exist "%TEMP%\cft-chromedriver-win64.zip" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$d=Join-Path $env:TEMP 'cft_driver'; if (Test-Path $d) { Remove-Item $d -Recurse -Force };" ^
    "Expand-Archive -Path (Join-Path $env:TEMP 'cft-chromedriver-win64.zip') -DestinationPath $d -Force;" ^
    "Copy-Item -Path (Join-Path $d 'chromedriver-win64\chromedriver.exe') -Destination (Join-Path '%CHROME_DIR%' 'chromedriver.exe') -Force;"
)
> "%CHROME_DIR%\.chrome-version" echo %CFT_VER%
echo   [pkg ] Chrome for Testing staged at %CHROME_DIR%
exit /b 0


:: ---- PaddleOCR det/rec/cls models -> %USERPROFILE%\.paddleocr\whl -----------
:get_paddle_models
set "PADDLE_WHL=%USERPROFILE%\.paddleocr\whl"
set "PD_DET=%PADDLE_WHL%\det\en\en_PP-OCRv3_det_infer"
set "PD_REC=%PADDLE_WHL%\rec\en\en_PP-OCRv4_rec_infer"
set "PD_CLS=%PADDLE_WHL%\cls\ch_ppocr_mobile_v2.0_cls_infer"

if not exist "%PD_DET%" (
  call :getfile "https://paddleocr.bj.bcebos.com/PP-OCRv3/english/en_PP-OCRv3_det_infer.tar" "%TEMP%\en_PP-OCRv3_det_infer.tar"
  if exist "%TEMP%\en_PP-OCRv3_det_infer.tar" (
    if not exist "%PADDLE_WHL%\det\en" mkdir "%PADDLE_WHL%\det\en" >nul 2>&1
    echo   [pkg ] extracting en_PP-OCRv3_det_infer
    call :untar "%TEMP%\en_PP-OCRv3_det_infer.tar" "%PADDLE_WHL%\det\en"
  )
)
if not exist "%PD_REC%" (
  call :getfile "https://paddleocr.bj.bcebos.com/PP-OCRv4/english/en_PP-OCRv4_rec_infer.tar" "%TEMP%\en_PP-OCRv4_rec_infer.tar"
  if exist "%TEMP%\en_PP-OCRv4_rec_infer.tar" (
    if not exist "%PADDLE_WHL%\rec\en" mkdir "%PADDLE_WHL%\rec\en" >nul 2>&1
    echo   [pkg ] extracting en_PP-OCRv4_rec_infer
    call :untar "%TEMP%\en_PP-OCRv4_rec_infer.tar" "%PADDLE_WHL%\rec\en"
  )
)
if not exist "%PD_CLS%" (
  call :getfile "https://paddleocr.bj.bcebos.com/dygraph_v2.0/ch/ch_ppocr_mobile_v2.0_cls_infer.tar" "%TEMP%\ch_ppocr_mobile_v2.0_cls_infer.tar"
  if exist "%TEMP%\ch_ppocr_mobile_v2.0_cls_infer.tar" (
    if not exist "%PADDLE_WHL%\cls" mkdir "%PADDLE_WHL%\cls" >nul 2>&1
    echo   [pkg ] extracting ch_ppocr_mobile_v2.0_cls_infer
    call :untar "%TEMP%\ch_ppocr_mobile_v2.0_cls_infer.tar" "%PADDLE_WHL%\cls"
  )
)
exit /b 0


:: ============================================================================
::  :getfile <url> <dest>  - resumable download via a .part file, skipped when
::  dest already exists.  A failed transfer keeps the .part so a re-run RESUMES
::  instead of restarting the (multi-GB) download.
:: ============================================================================
:getfile
if exist "%~2" (
  for %%A in ("%~2") do if %%~zA GTR 0 (
    echo   [skip] %~nx2
    exit /b 0
  )
)
echo   [get ] %~2
if not exist "%~dp2." mkdir "%~dp2" >nul 2>&1
where curl >nul 2>&1
if not errorlevel 1 (
  curl.exe -L --fail --retry 5 --retry-delay 2 --retry-connrefused --connect-timeout 30 -C - -o "%~2.part" "%~1"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -Uri '%~1' -OutFile '%~2.part' -UseBasicParsing } catch { exit 1 }"
)
if errorlevel 1 (
  echo   [warn] download interrupted: %~1
  echo          partial kept at %~2.part - re-run this file to resume.
  exit /b 0
)
move /Y "%~2.part" "%~2" >nul 2>&1
exit /b 0


:: ============================================================================
::  :untar <archive.tar> <dest>  - extract with Python so we never depend on a
::  system tar.exe (missing on some Windows images).
:: ============================================================================
:untar
if not exist "%~2" mkdir "%~2" >nul 2>&1
"%VENV_DIR%\Scripts\python.exe" -c "import sys,tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2])" "%~1" "%~2"
exit /b 0


:: ============================================================================
::  :refresh_path - re-add well-known tool dirs to PATH after an install
::  (a fresh install only updates the registry, not this process).
:: ============================================================================
:refresh_path
set "PATH=%PATH%;%ROOT%.tools\cmake\bin\;%ROOT%.tools\gradle\bin\;%LocalAppData%\Programs\Python\Python311\;%LocalAppData%\Programs\Python\Python311\Scripts\;C:\Program Files\CMake\bin\;%LocalAppData%\Microsoft\WindowsApps;C:\Program Files\nodejs\;%ProgramFiles%\GitHub CLI\;%LOCALAPPDATA%\Android\Sdk\platform-tools;%LOCALAPPDATA%\Android\Sdk\cmdline-tools\latest\bin"
exit /b 0


:: ============================================================================
::  :ensure_prereqs / :find_python / :install_python - guarantee Python 3.11
::  exists before the venv is created.  Per-user, no forced elevation.
:: ============================================================================
:ensure_prereqs
call :refresh_path
call :find_python
if not defined PYTHON (
  echo [prereq] Python not found - installing Python 3.11...
  call :install_python
  call :refresh_path
  call :find_python
)
if not defined PYTHON if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PYTHON=%LocalAppData%\Programs\Python\Python311\python.exe"
if not defined PYTHON (
  echo [error] Python could not be installed automatically.
  echo         Install "Python 3.11 (x64)" from https://www.python.org/downloads/
  echo         ^(tick "Add python.exe to PATH"^), then re-run this file.
  pause
  exit /b 1
)
echo [prereq] Using Python: %PYTHON%

:: C++ toolchain: only required when llama.cpp still has to be built locally.
call :find_llama_build
if defined LLAMA_BUILT (
  echo [prereq] llama.cpp already built - C++ toolchain not required.
) else if defined LLAMA_NEEDS_BUILD (
  call :ensure_toolchain
) else (
  echo [prereq] llama.cpp source absent - a prebuilt engine will be used.
)
exit /b 0

:find_llama_build
set "LLAMA_SRC=%ROOT%LoOper\utils\llama.cpp"
set "LLAMA_BUILT="
set "LLAMA_NEEDS_BUILD="
if exist "%LLAMA_SRC%\build-vulkan\bin\Release\llama-server.exe" set "LLAMA_BUILT=1"
if exist "%LLAMA_SRC%\build\bin\Release\llama-server.exe" set "LLAMA_BUILT=1"
if exist "%LLAMA_SRC%\build\bin\llama-server.exe" set "LLAMA_BUILT=1"
if not defined LLAMA_BUILT if exist "%LLAMA_SRC%\CMakeLists.txt" set "LLAMA_NEEDS_BUILD=1"
exit /b 0

:ensure_toolchain
set "TOOLS_MISSING="
where cmake >nul 2>&1
if errorlevel 1 set "TOOLS_MISSING=1"
:: MSVC (Desktop C++) presence via vswhere, which ships with every VS install.
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
set "VS_CPP="
if exist "%VSWHERE%" for /f "usebackq tokens=*" %%P in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2^>nul`) do set "VS_CPP=1"
if not defined VS_CPP set "TOOLS_MISSING=1"
if not defined TOOLS_MISSING (
  echo [prereq] C++ toolchain already installed ^(CMake + MSVC^).
  exit /b 0
)
echo [prereq] Installing the C++ toolchain to build llama.cpp locally...
call :install_build_tools
call :refresh_path
exit /b 0

:find_python
set "PYTHON="
where python >nul 2>&1 && set "PYTHON=python"
if not defined PYTHON if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PYTHON=%LocalAppData%\Programs\Python\Python311\python.exe"
exit /b 0

:install_python
where winget >nul 2>&1
if not errorlevel 1 (
  echo [prereq] Installing Python 3.11 via winget...
  winget install --id Python.Python.3.11 -e --silent --accept-package-agreements --accept-source-agreements
  exit /b 0
)
echo [prereq] winget not found - using the python.org per-user installer.
call :getfile "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" "%TEMP%\python-3.11.9-amd64.exe"
if exist "%TEMP%\python-3.11.9-amd64.exe" (
  echo [prereq] Running the Python installer...
  "%TEMP%\python-3.11.9-amd64.exe" /quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1
)
exit /b 0


:: ============================================================================
::  :install_build_tools - CMake + VS Build Tools (Desktop C++ workload) so the
::  vendored llama.cpp fork can be built locally.  Needs admin (winget prompts).
:: ============================================================================
:install_build_tools
call :refresh_path
where winget >nul 2>&1
if errorlevel 1 goto :build_tools_direct
echo [prereq] Installing CMake + VS Build Tools via winget...
winget install --id Kitware.CMake -e --silent --accept-package-agreements --accept-source-agreements
winget install --id Microsoft.VisualStudio.2022.BuildTools -e --silent --accept-package-agreements --accept-source-agreements --override "--quiet --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
exit /b 0

:: No winget (stripped image): fetch CMake portable + the VS Build Tools
:: bootstrapper directly.  CMake lands per-user under .tools\cmake.
:build_tools_direct
echo [prereq] winget unavailable - downloading CMake + VS Build Tools directly.
if not exist "%ROOT%.tools\cmake\bin\cmake.exe" (
  call :getfile "https://github.com/Kitware/CMake/releases/download/v3.30.5/cmake-3.30.5-windows-x86_64.zip" "%TEMP%\cmake-portable.zip"
  if exist "%TEMP%\cmake-portable.zip" powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$d='%ROOT%.tools'; New-Item -ItemType Directory -Force -Path $d | Out-Null;" ^
    "Expand-Archive -Path '%TEMP%\cmake-portable.zip' -DestinationPath $d -Force;" ^
    "$sub=Get-ChildItem $d -Directory -Filter 'cmake-*' | Select-Object -First 1;" ^
    "if ($sub) { $t=Join-Path $d 'cmake'; if (Test-Path $t) { Remove-Item $t -Recurse -Force }; Rename-Item $sub.FullName 'cmake' }"
)
call :getfile "https://aka.ms/vs/17/release/vs_BuildTools.exe" "%TEMP%\vs_BuildTools.exe"
if exist "%TEMP%\vs_BuildTools.exe" (
  echo [prereq] Running the VS Build Tools installer ^(may prompt for admin^)...
  "%TEMP%\vs_BuildTools.exe" --quiet --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended
)
exit /b 0


:: ============================================================================
::  :get_prebuilt_llama - download a recent ggml-org/llama.cpp Windows build
::  (Vulkan, else CPU) and stage it where the app looks.  Requires no compiler.
::  NOTE: releases/latest now points at a source-only version tag (e.g. v0.5.0)
::  with NO binary assets; the Windows zips (incl. llama-mtmd-cli.exe) live on
::  the b#### nightly releases, which are pre-releases.  So we scan the release
::  list for the first one that actually ships the asset we need.
:: ============================================================================
:get_prebuilt_llama
echo [llama] Fetching a prebuilt llama.cpp release ^(no compiler needed^)...
set "LLAMA_PRE_ZIP=%TEMP%\llama-prebuilt.zip"
if exist "%LLAMA_PRE_ZIP%" del /q "%LLAMA_PRE_ZIP%" >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Stop';" ^
  "try {" ^
  "  $rels=Invoke-RestMethod -Uri 'https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=40' -Headers @{ 'User-Agent'='arrow-setup' };" ^
  "  $names=@('vulkan-x64','cpu-x64'); if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { $names=@('cpu-arm64') };" ^
  "  foreach ($n in $names) {" ^
  "    $asset=$null;" ^
  "    foreach ($r in $rels) { $a=$r.assets | Where-Object { $_.name -like ('*-bin-win-' + $n + '.zip') } | Select-Object -First 1; if ($a) { $asset=$a; break } };" ^
  "    if ($asset) { Write-Host ('[llama] ' + $asset.name); Invoke-WebRequest -Uri $asset.browser_download_url -OutFile '%LLAMA_PRE_ZIP%' -UseBasicParsing; break }" ^
  "  }" ^
  "} catch { Write-Host ('[llama] release lookup failed: ' + $_.Exception.Message); exit 1 }"
if not exist "%LLAMA_PRE_ZIP%" (
  echo [llama] Prebuilt download unavailable - the app can still fall back to Ollama.
  exit /b 0
)
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$d=Join-Path $env:TEMP 'llama-prebuilt'; if (Test-Path $d) { Remove-Item $d -Recurse -Force };" ^
  "Expand-Archive -Path '%LLAMA_PRE_ZIP%' -DestinationPath $d -Force;" ^
  "$src=$d; if (-not (Test-Path (Join-Path $d 'llama-server.exe'))) { $f=Get-ChildItem $d -Recurse -Filter 'llama-server.exe' | Select-Object -First 1; if ($f) { $src=$f.DirectoryName } };" ^
  "New-Item -ItemType Directory -Force -Path '%LLAMA_BIN%' | Out-Null;" ^
  "Copy-Item -Path (Join-Path $src '*') -Destination '%LLAMA_BIN%' -Recurse -Force;"
del /q "%LLAMA_PRE_ZIP%" >nul 2>&1
if exist "%LLAMA_BIN%\llama-server.exe" (
  echo [llama] Prebuilt staged at %LLAMA_BIN%
  call :stage_llama "%LLAMA_BIN%"
) else (
  echo [llama] Prebuilt extraction failed - llama.cpp unavailable ^(Ollama fallback still works^).
)
exit /b 0


:: ============================================================================
::  :ensure_phone_prereqs - everything needed to build LoOper/phone_client (the
::  cross-platform Pear/Bare Android app): Node.js, JDK 17, GitHub CLI, Gradle,
::  Android Studio, the Android SDK command-line tools + platform 35 + NDK, and
::  the project's gradle wrapper, plus persisted JAVA_HOME / ANDROID_HOME.
::  Idempotent; skipped when SKIP_PHONE=1.
:: ============================================================================
:ensure_phone_prereqs
if defined SKIP_PHONE (
  echo [phone] SKIP_PHONE set - skipping phone-client prerequisites.
  exit /b 0
)
echo.
echo [phone] Ensuring phone-client build prerequisites...

set "ANDROID_SDK=%LOCALAPPDATA%\Android\Sdk"
set "CMDLINE_TOOLS=%ANDROID_SDK%\cmdline-tools\latest\bin"
set "NDK_VER=27.2.12479018"
set "PLATFORM_VER=android-35"

call :refresh_path

:: --- Node.js (npm install + bare-link / bare-pack) -------------------------
where node >nul 2>&1
if errorlevel 1 (
  echo [phone] Node.js not found - installing Node.js LTS...
  call :winget_install "OpenJS.NodeJS.LTS" "Node.js LTS"
  call :refresh_path
) else (
  echo [phone] Node.js present.
)

:: --- Host sidecar deps (hyperdht/b4a for Agent Mode remote access) --------
call :ensure_agent_sidecar

:: --- JDK 17 ----------------------------------------------------------------
call :ensure_jdk17

:: --- GitHub CLI (fetches the bare-kit prebuild during the APK build) -------
where gh >nul 2>&1
if errorlevel 1 (
  echo [phone] GitHub CLI not found - installing...
  call :winget_install "GitHub.cli" "GitHub CLI"
  call :refresh_path
) else (
  echo [phone] GitHub CLI present.
)

:: --- Android SDK 35 + NDK --------------------------------------------------
call :ensure_android_sdk

:: --- Android Studio (IDE - lets you open the project with a GUI) -----------
if exist "%ProgramFiles%\Android\Android Studio\bin\studio64.exe" (
  echo [phone] Android Studio present.
) else (
  echo [phone] Android Studio not found - installing...
  call :winget_install "Google.AndroidStudio" "Android Studio"
  call :refresh_path
)

:: --- Gradle + the project's gradle wrapper --------------------------------
call :ensure_gradle

:: --- Persist JAVA_HOME / ANDROID_HOME for later builds ---------------------
call :persist_phone_env
exit /b 0


:: ---- winget install wrapper ----------------------------------------------
:winget_install
where winget >nul 2>&1
if errorlevel 1 (
  echo [phone] winget unavailable - install %~2 manually.
  exit /b 0
)
echo [phone] Installing %~2 via winget...
winget install --id %~1 -e --silent --accept-package-agreements --accept-source-agreements
exit /b 0


:: ---- locate a JDK 17 install (JAVA_HOME or a known vendor dir) -----------
:find_jdk17
set "JDK17_HOME="
if exist "%TEMP%\looper_jdk17.txt" del /q "%TEMP%\looper_jdk17.txt" >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$c=@();" ^
  "if ($env:JAVA_HOME) { $c += $env:JAVA_HOME };" ^
  "foreach ($b in @('C:\Program Files\Eclipse Adoptium','C:\Program Files\Java','C:\Program Files\Microsoft','C:\Program Files\Zulu')) {" ^
  "  if (Test-Path $b) { $c += (Get-ChildItem $b -Directory -ErrorAction SilentlyContinue | Where-Object Name -match '17' | ForEach-Object FullName) }" ^
  "}" ^
  "$found=$null;" ^
  "foreach ($h in $c) { $j=Join-Path $h 'bin\java.exe'; if (Test-Path $j) { $v=(& $j -version 2>&1 | Select-Object -First 1); if ($v -match '17') { $found=$h; break } } };" ^
  "if ($found) { Set-Content -Path (Join-Path $env:TEMP 'looper_jdk17.txt') -Value $found -Encoding ASCII }"
if exist "%TEMP%\looper_jdk17.txt" set /p JDK17_HOME=<"%TEMP%\looper_jdk17.txt"
exit /b 0


:ensure_jdk17
call :find_jdk17
if defined JDK17_HOME (
  echo [phone] JDK 17 present: %JDK17_HOME%
  exit /b 0
)
echo [phone] JDK 17 not found - installing Eclipse Temurin 17...
call :winget_install "EclipseAdoptium.Temurin.17.JDK" "Eclipse Temurin 17 (JDK)"
call :find_jdk17
exit /b 0


:: ---- Android command-line tools + platform 35 + NDK ----------------------
:ensure_android_sdk
if not exist "%ANDROID_SDK%" mkdir "%ANDROID_SDK%" >nul 2>&1
if not exist "%CMDLINE_TOOLS%\sdkmanager.bat" (
  echo [phone] Android command-line tools missing - downloading...
  call :getfile "https://dl.google.com/android/repository/commandlinetools-win-11076708_latest.zip" "%TEMP%\cmdline-tools.zip"
  if not exist "%TEMP%\cmdline-tools.zip" (
    echo [phone] command-line tools download failed - install Android Studio and add "Android SDK Platform 35" + "NDK %NDK_VER%".
    exit /b 0
  )
  powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$sdk='%ANDROID_SDK%'; New-Item -ItemType Directory -Force -Path $sdk | Out-Null;" ^
    "$d=Join-Path $env:TEMP 'cmdline_tools'; if (Test-Path $d) { Remove-Item $d -Recurse -Force };" ^
    "Expand-Archive -Path (Join-Path $env:TEMP 'cmdline-tools.zip') -DestinationPath $d -Force;" ^
    "$t=Join-Path $sdk 'cmdline-tools'; New-Item -ItemType Directory -Force -Path $t | Out-Null;" ^
    "$dest=Join-Path $t 'latest'; if (Test-Path $dest) { Remove-Item $dest -Recurse -Force };" ^
    "Move-Item -Path (Join-Path $d 'cmdline-tools') -Destination $dest"
)
if not exist "%CMDLINE_TOOLS%\sdkmanager.bat" (
  echo [phone] sdkmanager still unavailable - install the Android SDK manually.
  exit /b 0
)
if defined JDK17_HOME set "JAVA_HOME=%JDK17_HOME%"
echo [phone] Installing Android platform-tools + %PLATFORM_VER% + NDK %NDK_VER% ^(this can take a while^)...
( for /l %%i in (1,1,60) do @echo y ) | call "%CMDLINE_TOOLS%\sdkmanager.bat" --licenses >nul 2>&1
call "%CMDLINE_TOOLS%\sdkmanager.bat" "platform-tools" "platforms;%PLATFORM_VER%" "ndk;%NDK_VER%"
exit /b 0


:: ---- host-side Agent Mode sidecar deps (node; hyperdht + b4a) ------------
:ensure_agent_sidecar
where node >nul 2>&1
if errorlevel 1 exit /b 0
set "SIDECAR_DIR=%ROOT%LoOper\agent_sidecar"
if not exist "%SIDECAR_DIR%\node_modules\hyperdht" (
  echo [phone] Installing Agent Mode sidecar deps ^(hyperdht, b4a^)...
  pushd "%SIDECAR_DIR%"
  call npm install
  popd
)
exit /b 0


:: ---- Gradle: portable install if absent, then materialise the wrapper -----
:: winget ships no Gradle package, so - like the CMake fallback above - fetch
:: the official distribution into .tools\gradle and put it on PATH.
:ensure_gradle
if defined JDK17_HOME set "JAVA_HOME=%JDK17_HOME%"
set "GRADLE_VER=8.7"
set "GRADLE_HOME=%ROOT%.tools\gradle"
set "ANDROID_PROJ=%ROOT%LoOper\phone_client\android"

where gradle >nul 2>&1
if not errorlevel 1 goto :gradle_have

if not exist "%GRADLE_HOME%\bin\gradle.bat" (
  echo [phone] Gradle not found - downloading Gradle %GRADLE_VER% ^(portable^)...
  call :getfile "https://services.gradle.org/distributions/gradle-%GRADLE_VER%-bin.zip" "%TEMP%\gradle-bin.zip"
  if exist "%TEMP%\gradle-bin.zip" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$d=Join-Path '%ROOT%.tools' 'gradle_extract'; if (Test-Path $d) { Remove-Item $d -Recurse -Force };" ^
      "Expand-Archive -Path (Join-Path $env:TEMP 'gradle-bin.zip') -DestinationPath $d -Force;" ^
      "$sub=Get-ChildItem $d -Directory -Filter 'gradle-*' | Select-Object -First 1;" ^
      "$t='%GRADLE_HOME%'; if (Test-Path $t) { Remove-Item $t -Recurse -Force };" ^
      "if ($sub) { Move-Item $sub.FullName $t }"
  )
)

:gradle_have
set "PATH=%PATH%;%GRADLE_HOME%\bin"
where gradle >nul 2>&1
if errorlevel 1 (
  echo [phone] Gradle unavailable - run 'gradle wrapper' in %ANDROID_PROJ% later.
  exit /b 0
)

:: Materialise the wrapper so build_phone_apk.ps1 can use .\gradlew.bat.
if not exist "%ANDROID_PROJ%\gradlew.bat" (
  echo [phone] Generating the Gradle wrapper in %ANDROID_PROJ%...
  pushd "%ANDROID_PROJ%"
  call gradle wrapper
  popd
)
exit /b 0


:: ---- persist JAVA_HOME / ANDROID_HOME + USER PATH ------------------------
:persist_phone_env
if defined JDK17_HOME (
  setx JAVA_HOME "%JDK17_HOME%" >nul 2>&1
  echo [phone] JAVA_HOME -^> %JDK17_HOME%
)
setx ANDROID_HOME "%ANDROID_SDK%" >nul 2>&1
setx ANDROID_SDK_ROOT "%ANDROID_SDK%" >nul 2>&1
echo [phone] ANDROID_HOME -^> %ANDROID_SDK%
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$add=@((Join-Path '%ANDROID_SDK%' 'platform-tools'),(Join-Path '%ANDROID_SDK%' 'cmdline-tools\latest\bin'));" ^
  "$cur=[Environment]::GetEnvironmentVariable('Path','User'); if (-not $cur) { $cur='' };" ^
  "$parts=@($cur -split ';' | Where-Object { $_ -ne '' });" ^
  "foreach ($p in $add) { if ($parts -notcontains $p) { $parts += $p } };" ^
  "[Environment]::SetEnvironmentVariable('Path',($parts -join ';'),'User')"
set "PATH=%PATH%;%ANDROID_SDK%\platform-tools;%CMDLINE_TOOLS%"
exit /b 0
