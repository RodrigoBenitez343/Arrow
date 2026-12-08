"""Build the standalone Arrow updater: a background peer you can ship alone.

Why this exists
---------------
The updater used to live INSIDE the app bundle, so testing the peer network meant
waiting out a 20-minute PyInstaller/MSI build of a 1.2 GB app - and every app
release was also a network release. Worse, a machine running an old app bundle
could never be fixed remotely, because the broken peer was part of the app.

So the updater is its own program: the Bare runtime + this JS tree in one folder.

    build/updater/
        ArrowUpdater.exe      the Bare runtime, renamed
        main.js, control.js   the peer + control channel
        lib/                  the peer, manifest and runtime bridge
        node_modules/         everything it requires
        arrow-channel.json    the channel identity (driveKey + signer)

Deliberately NOT under release/.  release/ holds exactly what a user downloads -
Arrow_setup.zip plus the odd .apk - and the updater now travels INSIDE that
installer's cabinets (dist/ArrowUpdater.exe + _internal/release_peer, harvested
by generate_wxs.py).  A loose 350 MB copy beside the zip would be a second,
stale updater that nobody installs; this build is a dev/standalone artifact.

Build time is a few seconds (it is a copy + a size report), so the network layer
can be iterated without touching the app build at all.

Note on packing: `bare-pack --linked` produces a 2 MB bundle, but native addons
(sodium-native, udx-native, bare-path...) cannot live inside a JS bundle - the
result dies with `CANNOT_LOAD: Cannot load addon 'linked:bare-path-3.1.2.dll'`.
Until that is offloaded properly, the tree is copied whole. It is ~350 MB on
disk, still an eighth of the app and, crucially, built in seconds.

Usage:
    python build_pipeline/build_updater.py [--out build\\updater] [--zip]

--zip is the opt-in path for handing the updater to a machine that cannot
self-update: it writes ArrowUpdater.zip beside --out, still outside release/.
"""
import argparse
import os
import shutil
import struct
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Never under release/: that folder is what the user downloads (Arrow_setup.zip,
# the .apk), and the updater ships inside the installer's cabinets.
DEFAULT_OUT = os.path.join(ROOT, "build", "updater")
PEER = os.path.join(ROOT, "LoOper", "release_peer")
CHANNEL = os.path.join(ROOT, "arrow-channel.json")
BARE = os.path.join(PEER, "node_modules", "bare-runtime-win32-x64", "bin", "bare.exe")

# Only the sources travel; the rest of the tree is node_modules, which is copied
# verbatim so `require` resolves exactly as it does in development.
SOURCES = ["main.js", "control.js", "package.json"]
SOURCE_DIRS = ["lib"]

# Offset of the Subsystem field inside the PE optional header (same for PE32
# and PE32+, and the runtime we copy is PE32+).
SUBSYSTEM_OFFSET = 68
GUI = 2
CONSOLE = 3


def make_silent(src, dst):
    """Copy a Windows executable and flip it to the GUI subsystem.

    A console-subsystem program started from the Startup folder opens a black
    window at every login and keeps it. The updater must not: it is a background
    service with a loopback control channel and a file log, so it has nothing to
    say on a console. Flipping the subsystem flag gives exactly that - no
    window, no console, and the peer code is unchanged (it already guards every
    write to stdout).

    Returns True when the patch was applied, so the build can say so instead of
    shipping a silent console window.
    """
    shutil.copy2(src, dst)
    try:
        with open(dst, "r+b") as fh:
            data = bytearray(fh.read())
            if data[:2] != b"MZ":
                return False
            e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
            if data[e_lfanew:e_lfanew + 4] != b"PE\0\0":
                return False
            offset = e_lfanew + 4 + 20 + SUBSYSTEM_OFFSET
            if struct.unpack_from("<H", data, offset)[0] != CONSOLE:
                return False
            struct.pack_into("<H", data, offset, GUI)
            fh.seek(0)
            fh.write(data)
            fh.truncate()
        return True
    except OSError:
        return False


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024


def copy_peer(out):
    os.makedirs(out, exist_ok=True)
    try:
        _copy_peer_trees(out)
    except OSError as exc:
        # Overwhelmingly this is a daemon started from this very folder: Windows
        # will not replace a running exe or the node_modules it has loaded. Say
        # what is wrong and how to clear it - a traceback would send the reader
        # looking for a broken build instead of a running process.
        raise SystemExit(
            f"cannot write {exc.filename or out}: {exc.strerror or exc}\n"
            "  an updater started from this folder is probably still running; stop it:\n"
            "    Get-Process ArrowUpdater, bare -ErrorAction SilentlyContinue | "
            "Stop-Process -Force\n"
            "  (a build never has to fight the daemon: the MSI ships its own copy "
            "under the install dir)"
        )
    return _stage_exe_and_channel(out)


def _copy_peer_trees(out):
    for name in SOURCES:
        shutil.copy2(os.path.join(PEER, name), os.path.join(out, name))
    for name in SOURCE_DIRS:
        src = os.path.join(PEER, name)
        dst = os.path.join(out, name)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        # Tests stay in the source tree: they need node:test, which bare does
        # not provide, and nothing at runtime requires them.
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("*.test.js"))

    # node_modules is the bulk of it and the reason this runs at all.
    src_modules = os.path.join(PEER, "node_modules")
    dst_modules = os.path.join(out, "node_modules")
    if os.path.isdir(dst_modules):
        shutil.rmtree(dst_modules)
    shutil.copytree(src_modules, dst_modules, symlinks=True)


def _stage_exe_and_channel(out):
    exe = os.path.join(out, "ArrowUpdater.exe")
    if not make_silent(BARE, exe):
        print("  WARNING: could not set the GUI subsystem - starting the updater "
              "from a shortcut would open a console window")

    if os.path.exists(CHANNEL):
        shutil.copy2(CHANNEL, os.path.join(out, "arrow-channel.json"))
    else:
        print("  WARNING: arrow-channel.json is missing - this updater cannot join "
              "the channel until the first publish writes it.")
    return exe


def write_readme(out):
    body = (
        "Arrow updater\n"
        "=============\n\n"
        "Run it (no console needed):\n\n"
        "  ArrowUpdater.exe main.js --root %LOCALAPPDATA%\\Arrow\\release-peer "
        "--channel arrow-channel.json --version <installed app version> "
        "--listen 0\n\n"
        "It joins the release channel, seeds every release it holds for other\n"
        "machines, and serves a control channel on 127.0.0.1 whose port and token\n"
        "land in <root>\\control.json. Nothing else is published: it is a reader.\n"
        "Its own log goes to <root>\\updater.log.\n\n"
        "It runs only while the app that started it is open: with no control\n"
        "client left it exits on its own (see the idle-exit watchdog in main.js),\n"
        "so a closed Arrow leaves no process holding files an update has to\n"
        "replace. Nothing starts it at login.\n\n"
        "The root matters: the app uses the same one, and only ONE process may own\n"
        "a corestore. The app therefore attaches to a running updater instead of\n"
        "starting its own peer, and starts this one when none answers.\n\n"
        "Stop it by sending {\"cmd\":\"quit\",\"token\":\"<token>\"} on the control\n"
        "port, or kill the process.\n"
    )
    with open(os.path.join(out, "README.txt"), "w", encoding="utf-8") as fh:
        fh.write(body)


def tree_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def make_zip(out, zip_path):
    if os.path.exists(zip_path):
        os.remove(zip_path)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for base, _dirs, files in os.walk(out):
            for name in files:
                full = os.path.join(base, name)
                zf.write(full, os.path.relpath(full, os.path.dirname(out)))
    return zip_path


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--zip", action="store_true",
                    help="also write ArrowUpdater.zip beside --out")
    # The MSI build needs the same exe without the rest of the tree (it already
    # ships release_peer under _internal), so expose the one step it reuses
    # instead of duplicating the PE patch in build_msi.ps1.
    ap.add_argument("--silent-copy", nargs=2, metavar=("SRC", "DST"),
                    help="copy an exe and flip it to the GUI subsystem, then exit")
    args = ap.parse_args()

    if args.silent_copy:
        src, dst = args.silent_copy
        if not os.path.isfile(src):
            sys.exit(f"missing runtime to copy: {src}")
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        if not make_silent(src, dst):
            sys.exit(f"could not set the GUI subsystem on {dst}")
        print(f"  {dst}  {human(os.path.getsize(dst))} (GUI subsystem)")
        return 0

    if not os.path.isfile(BARE):
        sys.exit(f"missing Bare runtime: {BARE}\n  run: npm --prefix LoOper/release_peer install")
    if not os.path.isfile(os.path.join(PEER, "main.js")):
        sys.exit(f"missing peer entry point in {PEER}")
    # lib/ is copied whole, so this can only be a missing file in the tree - and
    # an updater without the pool channel is a silently poolless install.
    pool_js = os.path.join(PEER, "lib", "pool.js")
    if not os.path.isfile(pool_js):
        sys.exit(f"missing compute-pool channel: {pool_js}\n"
                 "  the updater ships lib/ whole; restore it before building")

    out = os.path.abspath(args.out)
    release = os.path.join(ROOT, "release")
    try:
        in_release = os.path.commonpath([out, release]) == release
    except ValueError:  # different drives
        in_release = False
    if in_release:
        print("  note: this is under release/, which must hold only what users "
              "download\n        (the installer already carries the updater in its cabs)")
    started = time.time()
    print(f"building the updater -> {out}")
    exe = copy_peer(out)
    write_readme(out)
    elapsed = time.time() - started

    size = tree_size(out)
    print(f"  {os.path.basename(exe)}  {human(os.path.getsize(exe))}")
    print(f"  tree           {human(size)}")
    print(f"  built in       {elapsed:.1f} s")

    if args.zip:
        zip_path = os.path.join(os.path.dirname(out), "ArrowUpdater.zip")
        started = time.time()
        make_zip(out, zip_path)
        print(f"  zip            {human(os.path.getsize(zip_path))} "
              f"({time.time() - started:.1f} s) -> {zip_path}")

    print("\nsmoke test (prints the version it reports):")
    print(f'  "{exe}" main.js --help   # any command that exits immediately')
    return 0


if __name__ == "__main__":
    sys.exit(main())
