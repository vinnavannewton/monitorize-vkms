"""CLI entry point for monitorize-vkms."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
from typing import Any

from monitorize_vkms import __version__
from monitorize_vkms.configfs import CONFIGFS_INSTANCE
from monitorize_vkms.compositor import detect_compositor
from monitorize_vkms.drm import (
    find_monitorize_card,
    monitorize_drm_connectors,
)
from monitorize_vkms.edid import generate_edid
from monitorize_vkms.errors import (
    MonitorizeVkmsError,
    EdidError,
    HelperError,
    ManagedDisplayError,
    PolkitDenied,
)
from monitorize_vkms.helper_client import HELPER_PATH, helper_response
from monitorize_vkms.mode import parse_mode
from monitorize_vkms.names import validate_name
from monitorize_vkms.secure_boot import check_secure_boot_trust


def _json_out(data: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(data, indent=2))
    return exit_code


def _json_error(message: str, error_type: str = "error", exit_code: int = 1) -> int:
    print(json.dumps({"success": False, "error_type": error_type, "message": message}, indent=2))
    return exit_code


def cmd_create(args: argparse.Namespace) -> int:
    try:
        validate_name(args.name)
        width, height, refresh = parse_mode(args.mode)
    except ValueError as exc:
        if args.json:
            return _json_error(str(exc), "invalid_mode")
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not args.json:
        print(f"Creating virtual display {width}x{height}@{refresh:g}Hz...")

    try:
        generate_edid(width, height, refresh)
    except EdidError as exc:
        if args.json:
            return _json_error(str(exc), "edid_error")
        print(f"Error generating EDID: {exc}", file=sys.stderr)
        return 1

    try:
        helper_res = helper_response("create-named", mode=(width, height, refresh), name=validate_name(args.name))
    except PolkitDenied as exc:
        if args.json:
            return _json_error(str(exc), "polkit_denied")
        print(f"Authentication Error: {exc}", file=sys.stderr)
        return 1
    except HelperError as exc:
        if args.json:
            return _json_error(str(exc), "helper_error")
        print(f"Helper Error: {exc}", file=sys.stderr)
        return 1

    drm_conn = monitorize_drm_connectors().get(helper_res.get("connector"), {})
    desktop = helper_res.get("compositor")
    comp_details = helper_res.get("compositor_details", {})
    comp_msg = ""

    result = {
        "success": True,
        "width": width,
        "height": height,
        "refresh_rate": refresh,
        "drm_connector": helper_res.get("connector", drm_conn.get("name", "unknown")),
        "drm_card": helper_res.get("card", drm_conn.get("card", "unknown")),
        "drm_path": drm_conn.get("path", ""),
        "compositor": desktop,
        "compositor_details": comp_details,
        "status": "active",
        "created": helper_res.get("created", True),
        "display": args.name,
        "name": args.name,
        "slot": helper_res.get("slot"),
        "generation": helper_res.get("generation"),
    }

    if args.json and (not args.foreground or not helper_res.get("created", True)):
        return _json_out(result)

    if not args.json:
        print(f"Virtual display created successfully!")
        print(f"  Display   : {result['display']}")
        print(f"  Connector : {result['drm_card']}-{result['drm_connector']}")
        print(f"  Mode      : {width}x{height}@{refresh:g}Hz")
        print(f"  Compositor: {desktop or 'None (DRM-only)'}")
        if comp_msg:
            print(f"  Status    : {comp_msg}")

    if args.foreground and helper_res.get("created", True):
        if args.json:
            # Print initial json line then block
            print(json.dumps(result))
            sys.stdout.flush()
        else:
            print("\nRunning in foreground mode. Press Ctrl+C or send EOF to exit...")

        cleaned_up = False

        def _cleanup():
            nonlocal cleaned_up
            if cleaned_up:
                return
            cleaned_up = True
            if not args.json:
                print("\nCleaning up virtual display...")
            try:
                response = helper_response("destroy-named", generation=helper_res.get("generation"), name=args.name)
                if not response.get("success", True):
                    raise HelperError(str(response.get("results", {})))
            except Exception as exc:
                print(f"VKMS disconnect failed: {exc}", file=sys.stderr)
                return False
            return True

        def _stop_from_signal(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGINT, _stop_from_signal)
        signal.signal(signal.SIGTERM, _stop_from_signal)

        try:
            while True:
                ready, _, _ = select.select([sys.stdin], [], [], 0.5)
                if ready:
                    line = sys.stdin.readline()
                    if not line or line.strip() == "quit":
                        break
        except KeyboardInterrupt:
            pass
        finally:
            cleanup_ok = _cleanup()
        if not cleanup_ok:
            return 1

    return 0


def cmd_remove_managed(args: argparse.Namespace) -> int:
    try:
        try:
            helper_res = helper_response("destroy" if args.display else "destroy-all", slot=args.display)
        except ManagedDisplayError:
            from monitorize_vkms.remote_login_client import remove_reserved
            helper_res = remove_reserved()
        outcomes = helper_res.get("results", {})
        if outcomes.get("mon1", {}).get("error_kind") == "protected_display":
            from monitorize_vkms.remote_login_client import remove_reserved
            try:
                managed = remove_reserved()
                outcomes["mon1"] = {"changed": bool(managed.get("changed"))}
            except HelperError as error:
                outcomes["mon1"] = {"error": str(error)}
            helper_res["success"] = all("error" not in item for item in outcomes.values())
            helper_res["changed"] = any(item.get("changed") for item in outcomes.values())
    except ValueError as exc:
        if args.json:
            return _json_error(str(exc), "removal_failed")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except PolkitDenied as exc:
        if args.json:
            return _json_error(str(exc), "polkit_denied")
        print(f"Authentication Error: {exc}", file=sys.stderr)
        return 1
    except HelperError as exc:
        if args.display != 'mon2' and 'reserved' in str(exc).lower():
            helper_res={'success':False,'changed':False,'results':{'mon1':{'error':str(exc)}}}
        else:
            if args.json:
                return _json_error(str(exc), "helper_error")
            print(f"Helper Error: {exc}", file=sys.stderr)
            return 1

    reserved=helper_res.get('results',{}).get('mon1',{}).get('error','')
    if args.display != 'mon2' and 'reserved' in reserved.lower():
        from monitorize_vkms.remote_login_client import remove_reserved
        try:
            managed=remove_reserved()
            if not managed.get('success'):raise HelperError(managed.get('message','Managed removal failed.'))
            helper_res.setdefault('results',{})['mon1']={'changed':managed.get('changed',False)}
            helper_res['changed']=bool(helper_res.get('changed') or managed.get('changed'))
            helper_res['success']=not any('error' in result for result in helper_res['results'].values())
        except HelperError as error:
            helper_res['results']['mon1']={'error':str(error)}

    changed = helper_res.get("changed", False)
    data = {
        "success": helper_res.get("success", True),
        "removed": changed,
        "results": helper_res.get("results", {}),
        "message": ("Some displays were removed; others need attention."
                    if not helper_res.get("success", True) and changed else
                    "Virtual display removed." if changed else
                    "Virtual display removal failed; see details below." if not helper_res.get("success",True) else
                    "No active virtual display was found."),
    }
    if args.json:
        return _json_out(data, 0 if data["success"] else 1)

    print(data["message"])
    for slot, outcome in data["results"].items():
        if "error" in outcome:
            print(f"{slot}: {outcome['error']}", file=sys.stderr)
    return 0 if data["success"] else 1


def cmd_remove(args: argparse.Namespace) -> int:
    if getattr(args, 'managed', False):
        return cmd_remove_managed(args)
    try:
        kwargs = {'name': validate_name(args.display)} if args.display is not None else {}
        response = helper_response('destroy-named' if args.display is not None else 'destroy-all-named', **kwargs)
    except (HelperError, PolkitDenied, ValueError) as error:
        if args.json:return _json_error(str(error), 'removal_failed')
        print(f'Error: {error}', file=sys.stderr)
        return 1
    changed = response.get('changed', False)
    success = response.get('success', True)
    value = dict(success=success, removed=changed, results=response.get('results', {}),
                 message='Virtual displays removed.' if success and changed else
                         'No named virtual displays were found.' if success else 'Some displays could not be removed.')
    if args.json:return _json_out(value, 0 if success else 1)
    print(value['message'])
    for name, result in value['results'].items():
        print(f"  {name}: " + (str(result['error']) if 'error' in result else 'removed' if result.get('changed') else 'unchanged'))
    return 0 if success else 1


def cmd_list(args: argparse.Namespace) -> int:
    try:
        response = helper_response('list-named')
    except (HelperError, PolkitDenied) as error:
        if args.json:return _json_error(str(error), 'list_failed')
        print(f'Error: {error}', file=sys.stderr)
        return 1
    displays = response.get('displays', [])
    if args.json:
        return _json_out(dict(success=True, displays=displays))
    if not displays:
        print('No Monitorize VKMS displays found for your user.')
    for display in displays:
        mode = display.get('mode')
        mode_text = f'{mode[0]}x{mode[1]}@{mode[2]:g}' if mode else 'unknown mode'
        managed = ' [managed; protected from ordinary remove]' if display.get('managed') else ''
        print(f"{display['name']} — {mode_text} — {display.get('state', 'unknown')}{managed}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    module_loaded = Path("/sys/module/monitorize_vkms").is_dir()
    configfs_dev = CONFIGFS_INSTANCE
    device_enabled = (
        (configfs_dev / "enabled").read_text().strip() == "1"
        if (configfs_dev / "enabled").is_file()
        else False
    )
    connector_enabled = (
        (configfs_dev / "connectors/connector0/enabled").read_text().strip() == "1"
        if (configfs_dev / "connectors/connector0/enabled").is_file()
        else False
    )
    connector_status = (
        (configfs_dev / "connectors/connector0/status").read_text().strip()
        if (configfs_dev / "connectors/connector0/status").is_file()
        else ""
    )
    connector_connected = connector_status == "1"
    edid_enabled = (
        (configfs_dev / "connectors/connector0/edid_enabled").read_text().strip() == "1"
        if (configfs_dev / "connectors/connector0/edid_enabled").is_file()
        else False
    )
    second_path = configfs_dev / "connectors/connector1"
    second_enabled = (second_path / "enabled").is_file() and (second_path / "enabled").read_text().strip() == "1"
    second_connected = (second_path / "status").is_file() and (second_path / "status").read_text().strip() == "1"
    card = find_monitorize_card()
    connectors = monitorize_drm_connectors()
    desktop = detect_compositor()

    status_data = {
        "success": True,
        "version": __version__,
        "kernel_module": {
            "name": "monitorize_vkms",
            "loaded": module_loaded,
        },
        "topology": {
            "configfs_path": str(configfs_dev),
            "device_enabled": device_enabled,
            "connector0_enabled": connector_enabled,
            "connector0_registered": connector_enabled,
            "connector0_connected": connector_connected,
            "connector0_edid_enabled": edid_enabled,
            "connector1_enabled": second_enabled,
            "connector1_registered": second_enabled,
            "connector1_connected": second_connected,
        },
        "drm": {
            "card": card.name if card else None,
            "card_path": str(card) if card else None,
            "active_connectors": list(connectors.values()),
        },
        "compositor": desktop,
    }

    if args.json:
        return _json_out(status_data)

    print(f"Monitorize VKMS Status (v{__version__}):")
    print(f"  Kernel Module   : {'Loaded' if module_loaded else 'NOT loaded'}")
    print(f"  ConfigFS Device : {'Enabled' if device_enabled else 'Disabled / Missing'}")
    print(f"  Connector0      : {'Registered' if connector_enabled else 'NOT registered'}")
    print(f"  Connector1      : {'Registered' if second_enabled else 'NOT registered'}")
    print(f"  Display State   : {'Connected' if connector_connected else 'Disconnected (ready)'}")
    print(f"  Custom EDID     : {'Enabled' if edid_enabled else 'Disabled'}")
    print(f"  DRM Card        : {card.name if card else 'None'}")
    print(f"  Desktop Session : {desktop or 'Unknown / None'}")
    if connectors:
        print("  Active Displays :")
        for name, info in connectors.items():
            print(f"    - {name}: status={info['status']}, modes={len(info['modes'])}")
    else:
        print("  Active Displays : None")

    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = []

    def check(name: str, passed: bool, detail: str = "", remedy: str = ""):
        checks.append({
            "name": name,
            "status": "PASS" if passed else "FAIL",
            "detail": detail,
            "remedy": remedy if not passed else "",
        })

    # 1. Kernel module
    mod_path = Path("/sys/module/monitorize_vkms")
    check(
        "Kernel module 'monitorize_vkms' loaded",
        mod_path.is_dir(),
        f"Path: {mod_path}" if mod_path.is_dir() else "Module not loaded in kernel",
        "Run: sudo ./install.sh and reboot, or run: sudo modprobe monitorize_vkms create_default_dev=0",
    )

    # 1b. Secure Boot MOK trust (read-only)
    module_file = ""
    try:
        modinfo = subprocess.run(
            ["modinfo", "-k", os.uname().release, "-n", "monitorize_vkms"],
            capture_output=True, text=True, check=False, timeout=3,
        )
        if modinfo.returncode == 0:
            module_file = modinfo.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    sb_trust = check_secure_boot_trust(module_file)
    if sb_trust["applicable"]:
        check(
            "Secure Boot MOK trust",
            sb_trust["passed"],
            sb_trust["detail"],
            sb_trust["remedy"],
        )

    # 2. ConfigFS mounted
    configfs = Path("/sys/kernel/config")
    check(
        "ConfigFS filesystem mounted",
        configfs.is_dir(),
        f"Path: {configfs}",
        "Mount configfs: sudo mount -t configfs none /sys/kernel/config",
    )

    # 3. Topology bootstrapped
    instance = CONFIGFS_INSTANCE
    bootstrap_ok = (
        instance.is_dir()
        and (instance / "enabled").is_file()
        and (instance / "enabled").read_text().strip() == "1"
        and (instance / "connectors/connector0/enabled").is_file()
        and (instance / "connectors/connector0/enabled").read_text().strip() == "1"
        and (instance / "connectors/connector1/enabled").is_file()
        and (instance / "connectors/connector1/enabled").read_text().strip() == "1"
    )
    check(
        "Persistent VKMS topology bootstrapped",
        bootstrap_ok,
        f"Device and persistent connector registered at {instance}"
        if bootstrap_ok
        else "Topology missing, disabled, or connector not registered",
        "Reinstall monitorize-vkms and reboot so KWin discovers the complete KMS card.",
    )

    # 5. Both registered connectors need per-display EDID support.
    edid_ok = all((instance / f"connectors/connector{index}/edid").is_file()
                  and (instance / f"connectors/connector{index}/edid_enabled").is_file()
                  for index in (0, 1))
    check(
        "Both connectors expose custom EDID attributes",
        edid_ok,
        "edid and edid_enabled files present in configfs" if edid_ok else "Missing custom EDID attributes",
        "Module does not support custom EDID. Ensure monitorize-vkms 0.2.1+ is installed.",
    )

    # 6. DRM Card identified
    card = find_monitorize_card()
    check(
        "Monitorize DRM card recognized in sysfs",
        card is not None,
        f"DRM Card: {card.name}" if card else "No /faux/monitorize card found in /sys/class/drm",
        "Check dmesg for driver errors or restart the bootstrap service.",
    )

    # 7. Helper binary
    helper_ok = HELPER_PATH.is_file() and os.access(HELPER_PATH, os.X_OK)
    check(
        "Privileged helper binary installed",
        helper_ok,
        f"Path: {HELPER_PATH}" if helper_ok else f"Missing or not executable: {HELPER_PATH}",
        "Run: sudo ./install.sh",
    )

    # 8. Polkit pkexec
    pkexec_path = shutil.which("pkexec")
    check(
        "Polkit 'pkexec' utility available",
        pkexec_path is not None,
        f"Path: {pkexec_path}" if pkexec_path else "pkexec not found in PATH",
        "Install polkit package on your distribution.",
    )

    # 9. Polkit policy
    polkit_policy = Path(
        "/usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize-vkms.policy"
    )
    check(
        "Polkit policy installed",
        polkit_policy.is_file(),
        f"Path: {polkit_policy}" if polkit_policy else "Policy file missing",
        "Run: sudo ./install.sh",
    )

    # 10. Compositor
    desktop = detect_compositor()
    headless_drm = (desktop is None and not os.environ.get("WAYLAND_DISPLAY")
                    and not os.environ.get("DISPLAY")
                    and os.environ.get("XDG_SESSION_TYPE") not in {"wayland", "x11"})
    check(
        "Desktop compositor detected",
        desktop is not None or headless_drm,
        f"Detected: {desktop}" if desktop else ("No compositor; DRM-only mode" if headless_drm else "Unknown display session"),
        "Use GNOME, KDE Plasma, Cinnamon/X11, Niri, or a headless DRM session.",
    )

    create_backends = {"gnome", "kde", "cinnamon", "niri", "hyprland", "x11"}
    create_supported = (desktop in create_backends or headless_drm) and (
        desktop != "cinnamon" or os.environ.get("XDG_SESSION_TYPE") == "x11"
    )
    check(
        "Create backend is enabled",
        create_supported,
        ("Hyprland: experimental lifecycle via wlr-randr; requires Aquamarine 0.15.1+; requested mode needs live verification"
         if desktop == "hyprland" else f"Detected backend: {desktop or 'headless DRM'}"),
        "Use GNOME, KDE Plasma, Cinnamon/X11, Niri, or a headless DRM session; other compositor adapters are disabled until mode verification is implemented.",
    )
    if desktop == "niri":
        try:
            from monitorize_vkms.niri_output import outputs
            outputs()
            niri_ok, detail = True, "Niri IPC output queries succeeded"
        except MonitorizeVkmsError as exc:
            niri_ok, detail = False, str(exc)
        check("Niri IPC connection available", niri_ok, detail,
              "Run from a terminal inside Niri with NIRI_SOCKET set and a Polkit agent running.")
    remove_supported = create_supported
    check(
        "Live removal backend is enabled",
        remove_supported,
        f"Live removal backend: {desktop or 'headless DRM'}",
        "Live removal is disabled for COSMIC and unvalidated compositors because protocol acknowledgement does not prove renderer teardown.",
    )
    has_systemd = bool(shutil.which("loginctl") and shutil.which("systemctl")
                       and Path("/run/systemd/system").is_dir())
    check(
        "systemd/logind lifecycle support",
        has_systemd,
        "loginctl and systemctl are available" if has_systemd else "This source installer requires systemd and systemd-logind",
        "Use a systemd-based distribution or install through a separately maintained service-manager adapter.",
    )

    all_passed = all(c["status"] == "PASS" for c in checks)
    from monitorize_vkms.protocols import installed_capabilities
    remote_protocols = installed_capabilities()

    if args.json:
        return _json_out({
            "success": all_passed,
            "all_passed": all_passed,
            "checks": checks,
            "remote_login_protocols": remote_protocols,
        }, exit_code=0 if all_passed else 1)

    print(f"Monitorize VKMS Doctor (v{__version__}):\n")
    for c in checks:
        icon = "✓" if c["status"] == "PASS" else "✗"
        print(f"  [{icon}] {c['name']}")
        if c["detail"]:
            print(f"      {c['detail']}")
        if c["remedy"]:
            print(f"      Remedy: {c['remedy']}")

    print("\nRemote-login host protocols: " + ("installed; boot/display-manager validation is separate" if remote_protocols
          else "not installed; ordinary display checks are independent"))
    print("\nResult: " + ("All ordinary display checks passed!" if all_passed else "Some checks failed. See remedies above."))
    return 0 if all_passed else 1


def cmd_rebuild(args: argparse.Namespace) -> int:
    from monitorize_vkms import kernel_build, terminal_ui
    from monitorize_vkms.kernel_headers import format_missing_headers_notice, inspect_kernel_headers

    if os.geteuid() != 0:
        msg = "Administrator privileges are required. Run: sudo monitorize-vkms rebuild"
        if args.json:
            return _json_error(msg, "permission_denied")
        print(f"Error: {msg}", file=sys.stderr)
        return 1

    try:
        fd = kernel_build.maintenance_lock(wait_seconds=10.0)
    except BlockingIOError:
        msg = "Another monitorize-vkms kernel build is already running; retry shortly."
        if args.json:
            return _json_error(msg, "busy")
        print(f"Error: {msg}", file=sys.stderr)
        return 1

    try:
        kernel_build.trusted_directory(kernel_build.SOURCE)
        targets = kernel_build.ordered_kernels() if args.all_kernels else [args.kernel or os.uname().release]
        results = []
        all_ok = True
        built_kernels: list[str] = []
        for kernel in targets:
            kernel_build.validate_kernel_name(kernel)
            header_info = inspect_kernel_headers(kernel, version=__version__)
            if not args.json and header_info['headers_present']:
                with terminal_ui.BuildProgress(
                    f"Building monitorize_vkms v{__version__} for kernel {kernel}",
                    stream=sys.stdout,
                ) as progress:
                    res = kernel_build.prepare(
                        kernel, replace_older=True, retry_failed=True,
                        force=bool(getattr(args, "force", False)),
                    ) or {}
                    state = res.get("state", "")
                    built_now = bool(res.get("built_now"))
                    if state == "prepared":
                        if built_now:
                            progress.finish(f"Built and installed monitorize_vkms for kernel {kernel}.", ok=True)
                        else:
                            progress.finish(f"monitorize_vkms is already built and installed for kernel {kernel}.", ok=True)
                    else:
                        progress.finish(f"Kernel {kernel}: {state}", ok=False)
            else:
                res = kernel_build.prepare(
                    kernel, replace_older=True, retry_failed=True,
                    force=bool(getattr(args, "force", False)),
                ) or {}
            results.append(res)
            state = res.get("state", "")
            built_now = bool(res.get("built_now"))
            if state != "prepared":
                all_ok = False
            elif built_now:
                built_kernels.append(kernel)
            if not args.json:
                if state == "prepared":
                    if not header_info['headers_present']:
                        if built_now:
                            print(f"[Monitorize VKMS] Built and installed monitorize_vkms for kernel {kernel}.")
                        else:
                            print(f"[Monitorize VKMS] monitorize_vkms is already built and installed for kernel {kernel}.")
                elif state == "waiting_headers":
                    print(format_missing_headers_notice(header_info), file=sys.stderr)
                else:
                    print(f"[Monitorize VKMS] Kernel {kernel}: {state} — {res.get('detail', '')}", file=sys.stderr)
        if args.json:
            return _json_out({"success": all_ok, "results": results}, exit_code=0 if all_ok else 1)
        if all_ok and built_kernels:
            banner_kernel = built_kernels[0] if len(built_kernels) == 1 else None
            terminal_ui.print_reboot_banner(sys.stdout, kernel=banner_kernel)
            terminal_ui.prompt_reboot()
        return 0 if all_ok else 1
    except (OSError, ValueError, RuntimeError) as exc:
        if args.json:
            return _json_error(str(exc), "rebuild_failed")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        os.close(fd)


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="monitorize-vkms",
        description="Manage standalone Monitorize VKMS virtual displays.",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    p_update = subparsers.add_parser(
        "update", help="Update the source checkout and run the installer with sudo"
    )
    p_update.add_argument("--source", metavar="PATH", help="Original Git checkout (overrides saved location)")

    p_reinstall = subparsers.add_parser(
        "reinstall", help="Run the installer from the existing source checkout without pulling"
    )
    p_reinstall.add_argument("--source", metavar="PATH", help="Original Git checkout (overrides saved location)")

    p_uninstall = subparsers.add_parser('uninstall', help='Run the source uninstaller without pulling')
    p_uninstall.add_argument('--source', metavar='PATH', help='Original source checkout if its location changed')

    # create
    p_create = subparsers.add_parser(
        "create", usage="%(prog)s [-h] [-f] [--json] name mode",
        help="Create a virtual display with specified resolution and refresh rate"
    )
    p_create.add_argument("name", type=validate_name, help='Display name; quote names containing spaces')
    p_create.add_argument(
        "mode", nargs="?",
        help="Resolution and refresh rate (e.g. 1920x1080, 2340x1080@60, 2560x1440@120)",
    )
    p_create.add_argument(
        "-f",
        "--foreground",
        action="store_true",
        help="Run in foreground and automatically destroy virtual display when exited or on stdin EOF",
    )
    p_create.add_argument(
        "--json",
        action="store_true",
        help="Output result as machine-readable JSON",
    )

    # remove
    p_remove = subparsers.add_parser(
        "remove", help="Remove a named display, or all your named displays when no name is given"
    )
    p_remove.add_argument("display", nargs="?", help="Display name; omit to remove your named displays one by one")
    p_remove.add_argument('--managed', action='store_true', help=argparse.SUPPRESS)
    p_remove.add_argument(
        "--json",
        action="store_true",
        help="Output result as machine-readable JSON",
    )

    # list
    p_list = subparsers.add_parser(
        "list", help="List your named and app-managed Monitorize VKMS displays"
    )
    p_list.add_argument(
        "--json",
        action="store_true",
        help="Output result as machine-readable JSON",
    )

    # status
    p_status = subparsers.add_parser(
        "status", help="Show system status and VKMS topology"
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Output result as machine-readable JSON",
    )

    p_verify = subparsers.add_parser("verify", help="Verify the installed VKMS system without changes")
    p_verify.add_argument("--json", action="store_true")

    p_rebuild = subparsers.add_parser(
        "rebuild",
        help="Build and install the monitorize_vkms DKMS module for the running or specified kernel (requires root)",
    )
    p_rebuild.add_argument("--kernel", metavar="RELEASE", help="Target kernel release (default: running kernel)")
    p_rebuild.add_argument("--all", action="store_true", dest="all_kernels", help="Build for all installed kernels")
    p_rebuild.add_argument("--force", action="store_true", help="Force DKMS rebuild and re-sign even if current version is installed")
    p_rebuild.add_argument("--json", action="store_true", help="Output result as machine-readable JSON")

    # doctor
    p_doc = subparsers.add_parser(
        "doctor", help="Diagnose environment and configuration issues"
    )
    p_doc.add_argument(
        "--json",
        action="store_true",
        help="Output result as machine-readable JSON",
    )

    parsed = parser.parse_args(args)
    if not parsed.command:
        parser.print_help()
        return 0

    if parsed.command == "update":
        from monitorize_vkms.update import update
        return update(parsed.source)
    elif parsed.command == "uninstall":
        from monitorize_vkms.update import update
        return update(parsed.source, uninstall=True)
    elif parsed.command == "reinstall":
        from monitorize_vkms.update import update
        return update(parsed.source, reinstall=True)
    elif parsed.command == "create":
        if parsed.mode is None:
            try:
                parse_mode(parsed.name)
            except ValueError:
                p_create.error("the following arguments are required: mode")
            p_create.error("the following arguments are required: name (display name before mode)")
        return cmd_create(parsed)
    elif parsed.command == "remove":
        return cmd_remove(parsed)
    elif parsed.command == "list":
        return cmd_list(parsed)
    elif parsed.command == "status":
        return cmd_status(parsed)
    elif parsed.command == "verify":
        from monitorize_vkms.verification import main as verify_main
        return verify_main(["--json"] if parsed.json else [])
    elif parsed.command == "rebuild":
        return cmd_rebuild(parsed)
    elif parsed.command == "doctor":
        return cmd_doctor(parsed)

    return 0


if __name__ == "__main__":
    sys.exit(main())
