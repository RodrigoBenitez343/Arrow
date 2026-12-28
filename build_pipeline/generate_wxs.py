import os
import re
import uuid
import shutil
import zipfile
import xml.etree.ElementTree as ET
from xml.dom import minidom

def generate_guid():
    return str(uuid.uuid4()).upper()

def app_version():
    """The released build version: APP_VERSION from LoOper/version.py, or ''.

    That file is the single source of truth - the desktop build bumps it before
    packaging and publish_release.py announces the same number.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "LoOper", "version.py")
    try:
        with open(path, "r", encoding="utf-8") as f:
            match = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', f.read())
        return match.group(1).strip() if match else ""
    except Exception:
        return ""

def msi_version(version):
    """Coerce a release version into an MSI ProductVersion (major.minor.build).

    Windows Installer compares only the first three numeric fields (each
    <= 65535) and rejects any other text, so "1.2.21-beta" has to become
    "1.2.21".
    """
    numbers = []
    for part in re.split(r"[.\-+_]", str(version or "").strip()):
        if not part.isdigit():
            break
        numbers.append(min(int(part), 65535))
    while len(numbers) < 3:
        numbers.append(0)
    return ".".join(str(n) for n in numbers[:3])

def download_and_extract_rdpwrap(extract_to):
    rdpwrap_bin = os.path.join(extract_to, "RDPWrap")
    if os.path.exists(rdpwrap_bin):
        return rdpwrap_bin

    os.makedirs(rdpwrap_bin, exist_ok=True)
    zip_path = os.path.join(extract_to, "RDPWrap-v1.6.2.zip")

    if not os.path.exists(zip_path):
        import urllib.request
        url = "https://github.com/stascorp/rdpwrap/releases/download/v1.6.2/RDPWrap-v1.6.2.zip"
        print(f"Downloading RDPWrap from {url}...")
        urllib.request.urlretrieve(url, zip_path)
        print("Download complete.")

    print(f"Extracting RDPWrap to {rdpwrap_bin}...")
    with zipfile.ZipFile(zip_path, 'r') as zip_ref:
        zip_ref.extractall(rdpwrap_bin)

    os.remove(zip_path)

    bin_dir = os.path.join(rdpwrap_bin, "bin")
    if os.path.exists(bin_dir):
        for f in os.listdir(bin_dir):
            src = os.path.join(bin_dir, f)
            dst = os.path.join(rdpwrap_bin, f)
            if not os.path.exists(dst):
                shutil.move(src, dst)
        if os.path.exists(bin_dir) and not os.listdir(bin_dir):
            os.rmdir(bin_dir)

    return rdpwrap_bin

# The background updater is started by the APP, not at login.
#
# It used to be written into the Startup folder so a closed Arrow kept seeding.
# That is also what made an update impossible: a live ArrowUpdater.exe owns its
# exe and the peer tree under _internal\release_peer, and the installer cannot
# replace files a running process holds. The updater now lives exactly as long
# as the session that spawned it (see release_peer/main.js - it exits when its
# last client goes away), so there is no shortcut to write, and any left behind
# by an older install is removed by StopBackgroundUpdater below.


def create_wxs(dist_dir, output_file, app_name, version, manufacturer):
    # Ensure install_dependencies.ps1 is in the dist directory
    script_src = os.path.join(os.path.dirname(__file__), "install_dependencies.ps1")
    script_dest = os.path.join(dist_dir, "install_dependencies.ps1")
    if os.path.exists(script_src):
        os.makedirs(dist_dir, exist_ok=True)
        shutil.copy2(script_src, script_dest)

    # install_big_model.ps1 is bundled next to the app and runs post-install to
    # copy the >= 2 GB GGUFs (too large for a single MSI file) from the install
    # source into the app models dir.
    big_model_script = os.path.join(os.path.dirname(__file__), "install_big_model.ps1")
    if os.path.exists(big_model_script):
        shutil.copy2(big_model_script, os.path.join(dist_dir, "install_big_model.ps1"))

    # install_firewall.ps1 registers the peer/app firewall exceptions post-install.
    firewall_script = os.path.join(os.path.dirname(__file__), "install_firewall.ps1")
    if os.path.exists(firewall_script):
        shutil.copy2(firewall_script, os.path.join(dist_dir, "install_firewall.ps1"))

    product_code = generate_guid()
    upgrade_code = "77E1E624-9B5A-4B6A-8A1E-8B5B4E6C7D8E" # Persistent upgrade code
    
    wix = ET.Element("Wix", xmlns="http://wixtoolset.org/schemas/v4/wxs", 
                     **{"xmlns:ui": "http://wixtoolset.org/schemas/v4/wxs/ui"})
    package = ET.SubElement(wix, "Package", 
                            Name=app_name, 
                            Manufacturer=manufacturer, 
                            Version=version, 
                            UpgradeCode=upgrade_code,
                            Language="1033",
                            Scope="perUser")
    
    # Upgrades.  Schedule="afterInstallInitialize" removes the previous product
    # inside the EXECUTE sequence instead of during InstallValidate: with the
    # default (afterInstallValidate) the UI-phase costing has to plan the
    # removal of ~31k installed files as well as the new payload, which is the
    # "computing space requirements" stall users hit when installing over an
    # existing copy.
    # AllowSameVersionUpgrades: a rebuilt installer that carries the version
    # already installed (same ProductVersion, fresh ProductCode) still replaces
    # it instead of registering a second product beside it.
    ET.SubElement(package, "MajorUpgrade",
                  Schedule="afterInstallInitialize",
                  AllowSameVersionUpgrades="yes",
                  DowngradeErrorMessage="A newer version of arrow is already installed.")

    # MSIFASTINSTALL skips the phases that dominate a ~3 GB, ~31k-file package:
    #   0x1 - no System Restore point
    #   0x2 - no file costing (the slow "Computing space requirements" scan)
    #   0x4 - no custom-action sequencing overhead for the costing pass
    # Disk space is therefore not pre-validated; the app installs per-user into
    # LocalAppData, where the space is already known to exist.
    ET.SubElement(package, "Property", Id="MSIFASTINSTALL", Value="7")
    
    # Media template for packaging files.  Windows Installer cannot read a
    # single cabinet past 2 GB, and this payload is ~7 GB (bundled GGUF models
    # included) with ~31k files (a single CAB is also hard-capped at 65,535
    # files - light errors LGHT0306 otherwise).
    # EmbedCab="no" emits the payload as external cab{0}.cab files beside the
    # MSI; MaximumUncompressedMediaSize (MB) starts a new cabinet at 1800 MB,
    # so the payload is ~4 cabinets and none approaches the 2 GB ceiling
    # (WiX's own maximum for this attribute is 2048 - staying under it leaves
    # room for a cab header).  The per-cab file cap is safe because llama.cpp
    # ships as ONE zip instead of ~38k loose files (that was what overflowed
    # 65,535 files per cab).
    # Ship the .msi together with every *.cab file.
    ET.SubElement(package, "MediaTemplate",
                  EmbedCab="no",
                  CabinetTemplate="cab{0}.cab",
                  MaximumUncompressedMediaSize="1800")

    # --- UI Configuration ---
    # Use standard WiX UI
    ui_ref = ET.SubElement(package, "ui:WixUI", Id="WixUI_InstallDir", InstallDirectory="INSTALLFOLDER")
    
    # Custom Images and License
    # WixUI_Bmp_Banner (Top banner) - 493x58
    # WixUI_Bmp_Dialog (Welcome/Exit background) - 493x312
    # WixUI_Ico_Install (Wizard Icon)
    # Both bitmaps are DARK (app canvas black, node-canvas art on the left strip,
    # app icon top-right in the banner) and are generated by
    # build_pipeline/make_wix_art.py.  Windows Installer only renders bitmaps -
    # no animation - and WixUI's dialog text colours live inside the UI
    # extension's own Dialog rows, so the text pane must stay light: black body
    # text over dark art would be unreadable.
    # WiX resolves source paths relative to the .wxs file, so every asset is
    # emitted as a path relative to the .wxs output directory.
    wxs_dir = os.path.dirname(os.path.abspath(output_file))
    project_root = os.path.abspath(os.path.join(wxs_dir, os.pardir))

    dialog_img = os.path.relpath(os.path.join(project_root, "LoOper", "WixUIDialog.bmp"), wxs_dir).replace(os.sep, '/')
    banner_img = os.path.relpath(os.path.join(project_root, "LoOper", "WixUIBanner.bmp"), wxs_dir).replace(os.sep, '/')
    app_icon = os.path.relpath(os.path.join(project_root, "LoOper", "LoOper.ico"), wxs_dir).replace(os.sep, '/')
    license_rtf = os.path.relpath(os.path.join(project_root, "License.rtf"), wxs_dir).replace(os.sep, '/')

    ET.SubElement(package, "WixVariable", Id="WixUIBannerBmp", Value=banner_img)
    ET.SubElement(package, "WixVariable", Id="WixUIDialogBmp", Value=dialog_img)
    ET.SubElement(package, "WixVariable", Id="WixUILicenseRtf", Value=license_rtf)
    
    # Set the wizard icon
    ET.SubElement(package, "Icon", Id="WizardIcon", SourceFile=app_icon)
    ET.SubElement(package, "Property", Id="ARPPRODUCTICON", Value="WizardIcon")
    
    # Add a custom text on the welcome or a new dialog to show status
    # In WiX 4, we can use WixUI_InstallDir and customize the sequence
    # For simplicity, we'll use a Property to drive the message

    # Icons and properties
    # icon_path = os.path.join(dist_dir, "LoOper.ico")
    # if os.path.exists(icon_path):
    #     ET.SubElement(package, "Icon", Id="AppIcon", SourceFile=icon_path)
    #     ET.SubElement(package, "Property", Id="ARPPRODUCTICON", Value="AppIcon")

    # Directory structure
    standard_directory = ET.SubElement(package, "StandardDirectory", Id="LocalAppDataFolder")
    install_dir = ET.SubElement(standard_directory, "Directory", Id="INSTALLFOLDER", Name=app_name)
    
    # Shortcut directory
    start_menu_dir = ET.SubElement(package, "StandardDirectory", Id="ProgramMenuFolder")
    app_start_menu_dir = ET.SubElement(start_menu_dir, "Directory", Id="InstallProgramMenuFolder", Name=app_name)
    
    # Desktop directory
    desktop_dir = ET.SubElement(package, "StandardDirectory", Id="DesktopFolder")

    components = []

    def add_files(current_dir, parent_element, relative_path="", output_file_rel_base=None):
        nonlocal components
        if output_file_rel_base is None:
            output_file_rel_base = os.path.dirname(output_file)
        for item in os.listdir(current_dir):
            item_path = os.path.join(current_dir, item)
            item_rel_path = os.path.join(relative_path, item)

            if os.path.isdir(item_path):
                if item in ("__pycache__", ".git"):
                    continue
                dir_id = "dir_" + generate_guid().replace("-", "_")
                new_dir = ET.SubElement(parent_element, "Directory", Id=dir_id, Name=item)
                add_files(item_path, new_dir, item_rel_path, output_file_rel_base)
            else:
                if item.lower().endswith(('.lib', '.pdb', '.obj', '.exp', '.ilk', '.log', '.wixpdb')):
                    continue

                # Windows Installer caps a single file at 2 GB (WIX0263); those
                # files are delivered beside the .msi instead: build_msi.ps1
                # copies every >= 2 GB *.gguf out of dist into the folder the
                # installer runs from ([SourceDir]), and install_big_model.ps1
                # copies it into <install>\AI\models after InstallFinalize.
                try:
                    if os.path.getsize(item_path) >= 2147483648:
                        print(f"SKIP >=2GB file (loose beside the .msi, copied post-install): {item_rel_path}")
                        continue
                except OSError:
                    pass

                comp_id = "comp_" + generate_guid().replace("-", "_")
                file_id = "file_" + generate_guid().replace("-", "_")

                source_rel_path = os.path.relpath(item_path, output_file_rel_base).replace(os.sep, '/')
                comp = ET.SubElement(parent_element, "Component", Id=comp_id, Guid=generate_guid())
                file_node = ET.SubElement(comp, "File", Id=file_id, Source=source_rel_path, KeyPath="yes")

                # The Windows Firewall exceptions for the main exe and the peer
                # runtime (bare.exe) are NOT declared here.  WiX emits them as a
                # deferred, no-impersonate custom action that is fatal on
                # failure: this package installs Scope="perUser" (no elevation),
                # so the rule write dies with E_ACCESSDENIED (0x80070005) and
                # InstallFinalize aborts the whole install with 1603 "Setup
                # Wizard ended prematurely".  install_firewall.ps1 registers the
                # same rules from the post-install sequence instead - already
                # elevated, because the release is installed through
                # Arrow_setup.exe (see build_msi.ps1 / arrow_setup_launcher.cs).

                if item.lower() in ("arrow.exe", "looper.exe") and relative_path == "":
                    ET.SubElement(comp, "Shortcut",
                                             Id="MainShortcut",
                                             Name=app_name,
                                             Description=f"Launch {app_name}",
                                             Directory="InstallProgramMenuFolder",
                                             Target=f"[#{file_id}]",
                                             WorkingDirectory="INSTALLFOLDER")

                    ET.SubElement(comp, "Shortcut",
                                             Id="DesktopShortcut",
                                             Name=app_name,
                                             Description=f"Launch {app_name}",
                                             Directory="DesktopFolder",
                                             Target=f"[#{file_id}]",
                                             WorkingDirectory="INSTALLFOLDER")

                if item.lower() == "arrowupdater.exe" and relative_path == "":
                    pass

                components.append(comp_id)

    add_files(dist_dir, install_dir)

    # The background updater is payload, never an optional extra.  Without
    # ArrowUpdater.exe there is no login autostart, and without the JS tree the
    # exe has nothing to run - a package missing either one installs an app that
    # can only be updated by hand, which is the thing the updater exists to end.
    # lib/pool.js is the compute pool: the same tree carries it, so an installer
    # built from a tree that predates the pool must fail here instead of
    # shipping an app whose AI Settings tab shows an empty pool forever.
    updater_exe = os.path.join(dist_dir, "ArrowUpdater.exe")
    updater_js = os.path.join(dist_dir, "_internal", "release_peer", "main.js")
    pool_js = os.path.join(dist_dir, "_internal", "release_peer", "lib", "pool.js")
    missing = [p for p in (updater_exe, updater_js, pool_js)
               if not os.path.exists(p)]
    if missing:
        raise SystemExit(
            "refusing to write an installer without the background updater; missing: "
            + ", ".join(missing)
            + "\n  stage it with `python build_pipeline/build_updater.py --silent-copy "
              "<bare.exe> <dist>\\ArrowUpdater.exe` and mirror LoOper/release_peer "
              "into <dist>\\_internal\\release_peer")
    print("Updater payload: ArrowUpdater.exe + _internal/release_peer "
          "(installed, autostarted, compute pool included)")
    
    # Feature
    feature = ET.SubElement(package, "Feature", Id="MainFeature", Title=app_name, Level="1")
    for comp_id in components:
        ET.SubElement(feature, "ComponentRef", Id=comp_id)
    
    # Add ProgramMenuFolder component for shortcut cleanup
    cleanup_comp_id = "CleanupShortcut"
    cleanup_comp = ET.SubElement(app_start_menu_dir, "Component", Id=cleanup_comp_id, Guid=generate_guid())
    ET.SubElement(cleanup_comp, "RemoveFolder", Id="RemoveInstallProgramMenuFolder", On="uninstall")
    ET.SubElement(cleanup_comp, "RegistryValue", Root="HKCU", Key=f"Software\\{manufacturer}\\{app_name}", Name="installed", Type="integer", Value="1", KeyPath="yes")
    ET.SubElement(feature, "ComponentRef", Id=cleanup_comp_id)

    # Custom Action to run dependency installer
    # We run it at the end of the installation
    custom_action_id = "RunDependencyInstaller"
    ET.SubElement(package, "CustomAction",
                  Id=custom_action_id,
                  Directory="INSTALLFOLDER",
                  ExeCommand='powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden -File "[INSTALLFOLDER]install_dependencies.ps1"',
                  Execute="immediate",
                  Return="asyncNoWait")

    # Custom Action to install the GGUF models too large for a cabinet (>=
    # 2 GB): copied from the install source ([SourceDir] - the folder the MSI
    # was run from, i.e. where Arrow_setup.exe and arrow.msi live) into the
    # app models dir after files are in place.  Runs synchronously so the
    # model is present before the app's first launch.
    big_model_action_id = "InstallBigModel"
    ET.SubElement(package, "CustomAction",
                  Id=big_model_action_id,
                  Directory="INSTALLFOLDER",
                  ExeCommand=('powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden '
                              '-File "[INSTALLFOLDER]install_big_model.ps1" '
                              '-SourceDir "[SourceDir]" -AppDir "[INSTALLFOLDER]"'),
                  Execute="immediate",
                  Return="check")

    # No license gate: arrow installs and runs without a license.bin.

    # Custom Action to install RDPWrap.
    #
    # NO NETWORK.  This used to Invoke-WebRequest a newer rdpwrap.ini from
    # raw.githubusercontent.com on every install - the last download left in
    # the desktop installer, and a dead call on an air-gapped site.  RDPWInst
    # -i -o already lays down its own ini; that shipped copy is used as-is and
    # only restored when the Program Files one is missing.  To pick up a newer
    # ini, replace dist\arrow\RDPWrap\rdpwrap.ini in the build instead.
    rdpwrap_install_action_id = "InstallRDPWrap"
    ET.SubElement(package, "CustomAction",
                  Id=rdpwrap_install_action_id,
                  Directory="INSTALLFOLDER",
                  ExeCommand='powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden -Command "& { if (Test-Path \\"[INSTALLFOLDER]RDPWrap\\") { \\"& \\"[INSTALLFOLDER]RDPWrap\\RDPWInst.exe\\" -i -o; & \\"[INSTALLFOLDER]RDPWrap\\RDPWInst.exe\\" -w; if (-not (Test-Path \\"C:\\Program Files\\RDP Wrapper\\rdpwrap.ini\\") -and (Test-Path \\"[INSTALLFOLDER]RDPWrap\\rdpwrap.ini\\")) { Copy-Item \\"[INSTALLFOLDER]RDPWrap\\rdpwrap.ini\\" \\"C:\\Program Files\\RDP Wrapper\\rdpwrap.ini\\" -Force }; Stop-Service TermService -ErrorAction SilentlyContinue; Start-Service TermService -ErrorAction SilentlyContinue } }"',
                  Execute="immediate",
                  Return="asyncNoWait")

    # Custom Action to register the Windows Firewall exceptions (see
    # install_firewall.ps1).  asyncNoWait + its own elevation attempt keep a
    # refused/denied rule write from failing the install; the script reports it.
    # It exits immediately when the rules are already in place, so an upgrade
    # costs neither a prompt nor a netsh call.
    # No -AppDir argument: `-File` parsing treats the `\"` in a quoted
    # "...\arrow\" path as an escaped quote, so the value arrived as
    # 'C:\...\arrow"' and the script bailed with "install dir not found".
    # $PSScriptRoot already is the install folder.
    firewall_action_id = "InstallFirewallRules"
    ET.SubElement(package, "CustomAction",
                  Id=firewall_action_id,
                  Directory="INSTALLFOLDER",
                  ExeCommand=('powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden '
                              '-File "[INSTALLFOLDER]install_firewall.ps1"'),
                  Execute="immediate",
                  Return="asyncNoWait")

    # Stop any updater left over from an earlier session or an earlier version,
    # and remove the Startup shortcut those versions wrote.
    #
    # The updater now lives and dies with the app, but a process that is still
    # running (a previous install's, or one an older build started at login)
    # owns ArrowUpdater.exe and the peer tree under _internal\release_peer: the
    # installer cannot replace those files while it is alive, which is exactly
    # the update that failed.  This runs on install, upgrade AND uninstall.
    # Return="ignore" - a refused kill must never abort an install.
    stop_updater_id = "StopBackgroundUpdater"
    ET.SubElement(package, "CustomAction",
                  Id=stop_updater_id,
                  Directory="INSTALLFOLDER",
                  ExeCommand=(
                      'powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden -Command '
                      '"Get-Process ArrowUpdater -ErrorAction SilentlyContinue | '
                      'Stop-Process -Force; '
                      'Remove-Item (Join-Path ([Environment]::GetFolderPath(\'Startup\')) '
                      '\'ArrowUpdater.lnk\') -Force -ErrorAction SilentlyContinue"'),
                  Execute="immediate",
                  Return="ignore")

    install_exec_seq = ET.SubElement(package, "InstallExecuteSequence")
    ET.SubElement(install_exec_seq, "Custom", Action=custom_action_id, After="InstallFinalize", Condition="NOT Installed")
    ET.SubElement(install_exec_seq, "Custom", Action=big_model_action_id, After="InstallFinalize", Condition="NOT Installed")
    ET.SubElement(install_exec_seq, "Custom", Action=rdpwrap_install_action_id, After="RunDependencyInstaller", Condition="NOT Installed")
    ET.SubElement(install_exec_seq, "Custom", Action=firewall_action_id, After="InstallRDPWrap", Condition="NOT Installed")
    ET.SubElement(install_exec_seq, "Custom", Action=stop_updater_id, Before="InstallValidate")

    # Pretty print
    xml_str = ET.tostring(wix, encoding='utf-8')
    reparsed = minidom.parseString(xml_str)
    with open(output_file, "w", encoding='utf-8') as f:
        f.write(reparsed.toprettyxml(indent="  "))

if __name__ == "__main__":
    pipeline_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.abspath(os.path.join(pipeline_dir, os.pardir))
    dist_path = os.path.join(project_root, "dist", "arrow")
    output_wxs = os.path.join(pipeline_dir, "arrow.wxs")

    print("Preparing RDPWrap for installer...")
    rdpwrap_src = download_and_extract_rdpwrap(os.path.dirname(dist_path))
    rdpwrap_dest = os.path.join(dist_path, "RDPWrap")
    if os.path.exists(rdpwrap_dest):
        shutil.rmtree(rdpwrap_dest)
    shutil.copytree(rdpwrap_src, rdpwrap_dest)
    print(f"RDPWrap prepared at {rdpwrap_dest}")

    # MSI ProductVersion: LoOper/version.py APP_VERSION - the version the build
    # actually ships.  Reading pyproject.toml here pinned EVERY installer at the
    # packaging version (1.1.0) while the app shipped 1.2.x: WiX's MajorUpgrade
    # found no older product to replace, so each build registered another
    # "arrow" beside the previous ones instead of upgrading in place.
    raw_version = app_version()
    if not raw_version:
        try:
            import tomllib
            with open(os.path.join(project_root, "pyproject.toml"), "rb") as f:
                raw_version = tomllib.load(f).get("project", {}).get("version", "")
        except Exception:
            raw_version = ""
    version = msi_version(raw_version or "1.0.0")
    print(f"  installer ProductVersion {version} (app {raw_version or '?'})")
    create_wxs(dist_path, output_wxs, "arrow", version, "Rodrigo David Benitez")
    print(f"Generated {output_wxs}")
