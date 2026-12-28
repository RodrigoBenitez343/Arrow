"""Interactive Arrow build + release CLI.

Drives the existing pipeline scripts from one menu:

  * desktop  - build_msi.ps1       -> arrow.msi + cab*.cab (Windows installer)
  * phone    - build_phone_apk.ps1 -> the Android APK
  * release  - publish_release.py  -> announce on the peer channel (no web host)
  * all      - desktop, then phone, then release

After a build succeeds, the CLI stages the finished artifacts into release/
(Arrow_setup.zip for the desktop installer + cabinets, the .apk for the phone)
and THEN wipes the build outputs, so the repo stays clean and everything worth
releasing or backing up is in one folder.  Release publishes from release/.

Run:

    .\\.venv\\Scripts\\python.exe build_pipeline\\build_cli.py

The build scripts are PowerShell (Windows); the CLI shells out to them with
inherited stdio so their own prompts and colored output still work.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

PIPELINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(PIPELINE)
BUILD_MSI = os.path.join(PIPELINE, "build_msi.ps1")
BUILD_APK = os.path.join(PIPELINE, "build_phone_apk.ps1")
PUBLISH = os.path.join(PIPELINE, "publish_release.py")
PHONE_DIR = os.path.join(ROOT, "LoOper", "phone_client", "android")
RELEASE_DIR = os.path.join(ROOT, "release")

try:  # same directory when run as a script
    from publish_release import bump_version  # noqa: F401 - re-export for callers
except ImportError:  # imported as build_pipeline.build_cli
    from build_pipeline.publish_release import bump_version  # noqa: F401


def _powershell(script, *args):
    """Run a .ps1 build script, streaming output through to the console."""
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", script, *args]
    print(f"\n> powershell {os.path.basename(script)} {' '.join(args)}")
    return subprocess.run(cmd, cwd=ROOT).returncode


def _ask(prompt, default=None):
    if default:
        answer = input(f"{prompt} [{default}]: ").strip()
        return answer or default
    return input(f"{prompt}: ").strip()


def _ask_choice(prompt, options, default):
    label = "/".join(options)
    while True:
        answer = _ask(f"{prompt} ({label})", default).lower()
        for opt in options:
            if opt.lower() == answer:
                return opt
        print(f"  choose one of: {label}")


def _ask_yn(prompt, default=False):
    suffix = "Y/n" if default else "y/N"
    while True:
        answer = _ask(f"{prompt} ({suffix})", "y" if default else "n").lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("  answer y or n")


def _app_version():
    """The build version from LoOper/version.py, or None. Read fresh each call
    so a bump earlier in the run is seen by every later step (no import cache)."""
    path = os.path.join(ROOT, "LoOper", "version.py")
    try:
        text = open(path, "r", encoding="utf-8").read()
    except OSError:
        return None
    m = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', text)
    return m.group(1) if m else None


def _bump_version():
    """Increment the patch of LoOper/version.py APP_VERSION and return it.

    Bumped BEFORE the builds so the desktop exe and the phone update-config
    both bake the new version, and the release manifest matches them.  No
    version prompt - each run advances 1.2.0 -> 1.2.1 -> 1.2.2 ..."""
    cur = _app_version()
    if not cur:
        print("  cannot read APP_VERSION - leaving version.py unchanged.")
        return None
    parts = cur.split(".")
    if len(parts) == 3 and parts[2].isdigit():
        new = f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    else:
        new = cur + ".1"
    path = os.path.join(ROOT, "LoOper", "version.py")
    text = open(path, "r", encoding="utf-8").read()
    new_text = re.sub(r'APP_VERSION\s*=\s*["\'][^"\']*["\']',
                      f'APP_VERSION = "{new}"', text, count=1)
    open(path, "w", encoding="utf-8", newline="\n").write(new_text)
    return new


def _sdk_dir():
    """Android SDK root, same resolution as build_phone_apk.ps1."""
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            return os.environ[var]
    return os.path.join(os.path.expanduser("~"), "AppData", "Local",
                        "Android", "Sdk")


def _adb():
    return os.path.join(_sdk_dir(), "platform-tools", "adb.exe")


def _emulator():
    return os.path.join(_sdk_dir(), "emulator", "emulator.exe")


def _adb_state():
    """adb devices, one serial+state line each. None if adb is missing."""
    adb = _adb()
    if not os.path.isfile(adb):
        return None
    try:
        out = subprocess.run([adb, "devices"], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:
        return None
    return [ln.strip() for ln in out.splitlines()
            if ln.strip() and "List of devices" not in ln]


def _avds():
    em = _emulator()
    if not os.path.isfile(em):
        return []
    try:
        out = subprocess.run([em, "-list-avds"], capture_output=True, text=True,
                             timeout=20).stdout
    except Exception:
        return []
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def _wait_boot(adb, timeout=240):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            b = subprocess.run([adb, "shell", "getprop", "sys.boot_completed"],
                               capture_output=True, text=True,
                               timeout=10).stdout.strip()
        except Exception:
            b = ""
        if b == "1":
            return True
        time.sleep(3)
    return False


def _ensure_device():
    """Make sure an Android device is online, starting an AVD if needed.

    The CLI does not otherwise touch the emulator, so an `adb install` run with
    no device booted fails with 'no devices/emulators found' even though an AVD
    exists.  Start it here and wait for boot, so the build script's install step
    succeeds.
    """
    adb = _adb()
    if not os.path.isfile(adb):
        print("  adb not found - skip install.")
        return False
    state = _adb_state() or []
    if any(ln.endswith("device") and "\t" in ln for ln in state):
        return True
    if any("emulator-" in ln for ln in state):
        print("  emulator attached but not booted - waiting ...")
        subprocess.run([adb, "wait-for-device"], check=False)
        _wait_boot(adb)
        return True  # let the build script's install attempt decide
    avds = _avds()
    if not avds:
        print("  no device connected and no AVD - skip install.")
        return False
    avd = avds[0] if len(avds) == 1 else _ask_choice("AVD to start", avds, avds[0])
    print(f"  starting emulator '{avd}' ...")
    subprocess.Popen([_emulator(), "-avd", avd, "-no-snapshot-load",
                      "-no-boot-anim", "-gpu", "auto"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.DETACHED_PROCESS)
    if _wait_boot(adb):
        print("  emulator booted.")
    else:
        print("  emulator did not finish booting - install may fail.")
    return True


def _release_files():
    """The installer, its elevated launcher, the external cabinets and the
    models too large to ride inside one (WIX0263: a single MSI file cannot be
    >= 2 GB).

    build_msi.ps1 lifts every such *.gguf out of dist beside arrow.msi, and
    install_big_model.ps1 copies them back into <install>\\AI\\models from the
    folder the zip was extracted to - so they have to travel in the zip, or the
    installed app simply has no chat and no grounding model.
    """
    files = []
    launcher = os.path.join(PIPELINE, "Arrow_setup.exe")
    if os.path.isfile(launcher):
        files.append(launcher)
    msi = os.path.join(PIPELINE, "arrow.msi")
    if os.path.isfile(msi):
        files.append(msi)
    try:
        for name in sorted(os.listdir(PIPELINE)):
            low = name.lower()
            if (low.startswith("cab") and low.endswith(".cab")) or low.endswith(".gguf"):
                files.append(os.path.join(PIPELINE, name))
    except OSError:
        pass
    return files


def _rm_tree(path, label):
    if os.path.isdir(path):
        print(f"  rm -r  {label}")
        shutil.rmtree(path, ignore_errors=True)


def _rm_file(path, label):
    if os.path.isfile(path):
        print(f"  rm     {label}")
        try:
            os.remove(path)
        except OSError:
            pass


def clean_desktop():
    """Wipe the desktop build outputs: PyInstaller dist/ + build/, plus the
    WiX outputs in build_pipeline/ (arrow.msi, cab*.cab, arrow.wxs, arrow.wixpdb)
    and the compiled installer launcher (Arrow_setup.exe)."""
    print("\n=== Clean desktop artifacts ===")
    for name in ("dist", "build"):
        _rm_tree(os.path.join(ROOT, name), name)
    for name in ("arrow.msi", "arrow.wxs", "arrow.wixpdb", "Arrow_setup.exe"):
        _rm_file(os.path.join(PIPELINE, name), os.path.join("build_pipeline", name))
    try:
        for name in sorted(os.listdir(PIPELINE)):
            low = name.lower()
            if low.startswith("cab") and low.endswith(".cab"):
                _rm_file(os.path.join(PIPELINE, name), os.path.join("build_pipeline", name))
    except OSError:
        pass
    return 0


def clean_phone():
    """Wipe the phone build outputs: Gradle dirs + APK intermediates, plus the
    bare-link addons and bare-pack bundle (matches LoOper/phone_client/.gitignore)."""
    print("\n=== Clean phone artifacts ===")
    for rel in (".gradle", "build", "app/build", ".cxx", "captures",
                os.path.join("app", "src", "main", "addons")):
        _rm_tree(os.path.join(PHONE_DIR, rel), os.path.join("phone_client/android", rel))
    for rel in ("local.properties",
                os.path.join("app", "src", "main", "assets", "app.bundle")):
        _rm_file(os.path.join(PHONE_DIR, rel), os.path.join("phone_client/android", rel))
    return 0


def _stage_release_dir():
    os.makedirs(RELEASE_DIR, exist_ok=True)
    return RELEASE_DIR


def _prune_release_dir():
    """Keep release/ to what a user actually downloads.

    An unpacked `release/updater/` tree (~350 MB) used to be staged here beside
    Arrow_setup.zip.  The updater now travels INSIDE the installer's cabinets
    (dist/ArrowUpdater.exe + _internal/release_peer, harvested by
    generate_wxs.py) and is installed into the install dir, so a loose copy here
    is a second, stale updater nobody installs.  Remove it when an older tree
    left one behind, and say so.
    """
    for name in ("updater", "ArrowUpdater.zip"):
        path = os.path.join(RELEASE_DIR, name)
        if os.path.isdir(path):
            print(f"  rm -r  release/{name}  (the updater ships inside the MSI)")
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.isfile(path):
            print(f"  rm     release/{name}  (the updater ships inside the MSI)")
            try:
                os.remove(path)
            except OSError:
                pass


def stage_desktop():
    """Zip Arrow_setup.exe + arrow.msi + cab*.cab into release/Arrow_setup.zip.

    The zip's entry point is Arrow_setup.exe: it is the elevated launcher, so
    double-clicking it inside the extracted folder raises one UAC prompt and
    then installs.  arrow.msi stays beside it as the package itself.

    First install only. Peers update by replacing files, and publish_release.py
    publishes the built tree (dist/) itself rather than any archive of it.
    """
    files = _release_files()
    if not files:
        print("  No desktop build to stage (arrow.msi missing).")
        return 1
    if os.path.basename(files[0]).lower() != "arrow_setup.exe":
        print("  No Arrow_setup.exe in build_pipeline - the staged installer "
              "will only install per-user (no firewall rule).")
    if not any(f.lower().endswith(".gguf") for f in files):
        print("  WARNING: no >= 2 GB model beside arrow.msi - the zip would install "
              "without the chat and grounding models.")
    _stage_release_dir()
    _prune_release_dir()
    zip_path = os.path.join(RELEASE_DIR, "Arrow_setup.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.write(f, os.path.basename(f))
    print(f"  staged {zip_path} - run Arrow_setup.exe from it to install")
    return 0


def _find_apk():
    apk_dir = os.path.join(PHONE_DIR, "app", "build", "outputs", "apk")
    candidates = []
    if os.path.isdir(apk_dir):
        for root, _, names in os.walk(apk_dir):
            for n in names:
                if n.lower().endswith(".apk"):
                    candidates.append(os.path.join(root, n))
    return max(candidates, key=os.path.getmtime) if candidates else None


def stage_phone():
    """Copy the freshly built APK into release/."""
    apk = _find_apk()
    if not apk:
        print("  No APK found to stage.")
        return 1
    _stage_release_dir()
    dest = os.path.join(RELEASE_DIR, os.path.basename(apk))
    shutil.copy2(apk, dest)
    print(f"  staged {dest}")
    return 0


def stage_update_config():
    """Bake the release channel + version into the phone worklet's config.

    The phone checks the same channel as the desktop updater, so it needs the
    channel descriptor (driveKey + signer) and its own version baked into the
    packed bundle.  Runs before the phone build.
    """
    drive_key = ""
    signer = ""
    channel = os.path.join(ROOT, "arrow-channel.json")
    if os.path.isfile(channel):
        try:
            with open(channel, "r", encoding="utf-8") as f:
                data = json.load(f)
            drive_key = data.get("driveKey") or ""
            signer = data.get("signer") or ""
        except Exception:
            pass
    version = _app_version() or "1.0.0"
    dest = os.path.join(ROOT, "LoOper", "phone_client", "core", "update-config.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump({"driveKey": drive_key, "signer": signer, "version": version},
                  f, indent=2)
    if drive_key:
        print(f"  baked update-config: driveKey={drive_key[:12]}... "
              f"signer={signer[:12]}... version={version}")
    else:
        print(f"  baked update-config: version={version} "
              "(no channel descriptor yet - update disabled until first publish)")
    return 0


def build_desktop(bump=True):
    """Build the installer, bumping the version first.

    The bump has to happen BEFORE the build: PyInstaller bakes APP_VERSION into
    the exe, and option 3 publishes whatever version.py says. Re-announcing the
    version already installed on every machine is why a "release" never showed
    up as an update.
    """
    print("\n=== Build desktop (arrow.msi) ===")
    if bump:
        new_version = _bump_version()
        if new_version:
            print(f"  version -> {new_version}")
    rc = _powershell(BUILD_MSI)
    if rc == 0:
        stage_desktop()
    clean_desktop()
    return rc


def build_phone(interactive=True):
    print("\n=== Build phone (Android APK) ===")
    stage_update_config()
    if interactive:
        config = _ask_choice("Configuration", ["Debug", "Release"], "Debug")
        install = _ask_yn("adb install + pre-grant permissions after build?", False)
    else:
        # Non-interactive (option 4 "All"): a release APK, no test install.
        config = "Release"
        install = False
    args = ["-Configuration", config]
    if install:
        if _ensure_device():
            args.append("-Install")
        else:
            print("  Skipping install - no device available.")
    rc = _powershell(BUILD_APK, *args)
    if rc == 0:
        stage_phone()
    clean_phone()
    return rc


def release(interactive=True):
    print("\n=== Release to the peer channel ===")
    zip_path = os.path.join(RELEASE_DIR, "Arrow_setup.zip")
    if not os.path.isfile(zip_path):
        if not interactive:
            print("  No Arrow_setup.zip in release/ - cannot release.")
            return 1
        print("  No Arrow_setup.zip in release/ - build desktop first.")
        if _ask_yn("Build desktop first?", True):
            if build_desktop() != 0:
                print("  Desktop build failed - cannot release.")
                return 1
        if not os.path.isfile(zip_path):
            print("  Still no Arrow_setup.zip - aborting release.")
            return 1

    version = _app_version()
    if not version:
        print("  No APP_VERSION in LoOper/version.py - cannot release.")
        return 1
    # Testing the bridge must not require a build. The peer picks the next
    # version above the channel's highest, so every test run is a number no
    # machine has seen yet - that is what makes a check answer "available" and
    # actually move bytes. Bumping locally from version.py does not work here:
    # that number only moves when a BUILD runs, so the second test publish would
    # re-announce a version every peer already has and look dead.
    bump = False
    if interactive:
        bump = _ask_yn("  Publish the staged files as a NEW version (no rebuild)?",
                       False)

    # A manifest announcing a version the shipped artifacts do not contain makes
    # every machine re-download the same build forever, so say it out loud - but
    # only for a real release, where the number comes from version.py.
    if not bump:
        version_file = os.path.join(ROOT, "LoOper", "version.py")
        try:
            if os.path.getmtime(zip_path) < os.path.getmtime(version_file):
                print(f"  WARNING: {os.path.basename(zip_path)} is older than version.py - "
                      f"it is not a {version} build. Rebuild desktop first.")
        except OSError:
            pass

    notes = _ask("Notes") if interactive else (
        "test release" if bump else f"auto release {version}")

    # Release artifacts: the desktop zip + the newest APK (if any).  A stale
    # unpacked updater next to them is removed first: it is not an artifact.
    _prune_release_dir()
    artifacts = [zip_path]
    try:
        apks = sorted(
            (os.path.join(RELEASE_DIR, n) for n in os.listdir(RELEASE_DIR)
             if n.lower().endswith(".apk")),
            key=os.path.getmtime,
        )
    except OSError:
        apks = []
    if apks:
        artifacts.append(apks[-1])

    for f in artifacts:
        print(f"  {os.path.basename(f)}")

    if bump:
        cmd = [sys.executable, PUBLISH, "--bump", "patch", "--notes", notes, *artifacts]
        print("\n> publish_release.py --bump (staged artifacts, the peer picks the "
              "next version)")
    else:
        cmd = [sys.executable, PUBLISH, "--version", version, "--notes", notes, *artifacts]
        print(f"\n> {os.path.basename(sys.executable)} publish_release.py "
              f"--version {version} ...")
    print("  (Ctrl+C when at least one machine has downloaded the build.)")
    try:
        return subprocess.run(cmd, cwd=ROOT).returncode
    except KeyboardInterrupt:
        print("\n  Release publisher stopped.")
        return 0


def run_all():
    # build_desktop bumps the version, so both builds and the release manifest
    # carry the same new version (no double bump here).
    for step in ("desktop", "phone"):
        rc = build_desktop() if step == "desktop" else build_phone(interactive=False)
        if rc != 0:
            print(f"  {step} build failed - stopping before release.")
            return rc
    return release(interactive=False)


def menu():
    print("Arrow build + release CLI")
    while True:
        print()
        print("  1) Build desktop")
        print("  2) Build phone")
        print("  3) Release")
        print("  4) All (desktop -> phone -> release - no prompts)")
        print("  q) Quit")
        choice = _ask("Choice", "q").lower()
        if choice in ("q", "quit", "exit", ""):
            print("bye")
            return 0
        if choice == "1":
            build_desktop()
        elif choice == "2":
            build_phone()
        elif choice == "3":
            release()
        elif choice == "4":
            run_all()
        else:
            print("  pick 1-4 or q")


if __name__ == "__main__":
    sys.exit(menu())
