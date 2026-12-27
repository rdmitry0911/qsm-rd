#!/usr/bin/env python3
"""PVE-authorized QEMU Display1 to browser-WebRTC terminal service.

This is the standalone direct transport. It has no pairing database, PIN,
external TLS endpoint, or PVE credential parser. PVE performs its ordinary authenticated
``VM.Console`` ACL check and gives this process exactly one VM-scoped SDP
offer over a root-only local Unix socket.  The response is the WebRTC answer;
media is DTLS-SRTP directly between the browser and this PVE node.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import ctypes
import json
import os
import re
import secrets
import shlex
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


PACKAGE_DIRECTORY = Path(__file__).resolve().parents[1]
if str(PACKAGE_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIRECTORY))

from browser_bridge.qsm_browser_bridge import (BrowserWebRtcBridge, BridgeError,
                                                AdaptiveVideoRate, SharedMediaIngress, UnixInputEgress)  # noqa: E402
from direct_guest.qsm_guest_channel import GuestChannelError, QsmGuestChannel  # noqa: E402
from direct_terminal.qsm_file_session import FileSession, FileSessionError  # noqa: E402
from direct_terminal.qsm_console_input import (CONSOLE_INPUT_KINDS, ConsoleInputRegistry,  # noqa: E402
                                               console_input_name)
from direct_guest.qsm_desktop_priority import DesktopPriority  # noqa: E402
from direct_terminal.qsm_direct_encoder_probe import (DirectEncoderProbeError,
                                                       DirectEncoderSelection,
                                                       select_auto_h264_encoder,
                                                       select_hardware_h264_encoder,
                                                       select_hardware_hevc_encoder)  # noqa: E402


MIN_VMID = 100
MAX_VMID = 999_999_999
MAX_SDP_BYTES = 128 * 1024
MAX_REQUEST_BYTES = MAX_SDP_BYTES + 4096
REQUEST_TIMEOUT_SECONDS = 15.0
SESSION_IDLE_SECONDS = 10 * 60
SESSION_NEGOTIATION_SECONDS = 20.0
SESSION_WATCH_SECONDS = 0.25
MAX_SESSIONS = 16
PVE_CONFIG_MAX_BYTES = 256 * 1024
PVE_CONFIG_RECONCILE_SECONDS = 0.25
PVE_OPERATION = "pve_acl_webrtc"
FILES_OPERATION = "pve_acl_files"
FILES_ATTACH_OPERATION = "files_attach"
_FILE_TOKEN_PATTERN = re.compile(r"\A[0-9a-f]{32}\Z")
# Each session is a process of about 34 MiB, with up to 24 MiB of queues. They share
# this service's cgroup with the media workers.
MAX_FILE_SESSIONS = 6
PROTOCOL_VERSION = 1
_NODE_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9.-]{0,62}\Z")
_SUBJECT_PATTERN = re.compile(r"\A[^\s\x00]{1,64}\Z")
_VMID_PATTERN = re.compile(r"\A[1-9][0-9]{1,8}\Z")
_ENCODER_PATTERN = re.compile(
    r"\A(?:auto|h264_nvenc|h264_qsv|h264_vaapi|h264_v4l2m2m|libx264|hevc_nvenc|hevc_qsv|hevc_vaapi|hevc_v4l2m2m)\Z")
_RENDER_NODE_PATTERN = re.compile(r"\A/dev/dri/renderD[0-9]{1,4}\Z")
_CODEC_PATTERN = re.compile(r"\A(?:auto|h264|hevc)\Z")
_ENCODER_MODE_PATTERN = re.compile(r"\A(?:auto|hardware|software)\Z")
_PVE_VM_CONFIG_PATTERN = re.compile(r"\A([1-9][0-9]{1,8})\.conf\Z")
_ENVIRONMENT_KEYS = frozenset({
    "QSM_DIRECT_QEMU_DBUS_ADDRESS",
    "QSM_DIRECT_BITRATE_KBPS",
    "QSM_DIRECT_CODEC",
    "QSM_DIRECT_ENCODER",
    "QSM_DIRECT_ENCODER_MODE",
    "QSM_DIRECT_VAAPI_RENDER_NODE",
    "QSM_DIRECT_SOUND_SOURCE",
})


class DirectTerminalError(RuntimeError):
    """A deliberately non-sensitive direct-terminal failure."""


class ContainerConsoleBusyError(DirectTerminalError):
    """Every console of a container is in use (the browser is told so)."""


def _valid_vmid(value: object) -> bool:
    return type(value) is int and MIN_VMID <= value <= MAX_VMID


def _read_root_file(path: Path, *, maximum: int = MAX_REQUEST_BYTES) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise DirectTerminalError("direct-terminal configuration is unavailable") from error
    try:
        metadata = os.fstat(descriptor)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or
                (os.geteuid() == 0 and metadata.st_uid != 0) or
                metadata.st_size < 0 or metadata.st_size > maximum):
            raise DirectTerminalError("direct-terminal configuration is unsafe")
        content = bytearray()
        while len(content) <= maximum:
            block = os.read(descriptor, maximum + 1 - len(content))
            if not block:
                break
            content.extend(block)
        if len(content) > maximum:
            raise DirectTerminalError("direct-terminal configuration is too large")
        return bytes(content)
    finally:
        os.close(descriptor)


def _video_bitrate_kbps(policy: dict[str, str]) -> int:
    raw = policy.get("QSM_DIRECT_BITRATE_KBPS", "8000")
    if not re.fullmatch(r"[0-9]{3,6}", raw) or not 500 <= int(raw) <= 100000:
        raise DirectTerminalError("direct-terminal video bitrate must be 500..100000 kbit/s")
    return int(raw)


def _load_instance(instance_directory: Path, vmid: int, vm_runtime_directory: Path,
                   shared_bus_directory: Path | None = None) -> dict[str, str]:
    if not _valid_vmid(vmid) or not instance_directory.is_absolute() or not vm_runtime_directory.is_absolute():
        raise DirectTerminalError("direct-terminal VM policy is invalid")
    content = _read_root_file(instance_directory / f"{vmid}.conf", maximum=16 * 1024)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DirectTerminalError("direct-terminal VM policy is invalid") from error
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise DirectTerminalError("direct-terminal VM policy is invalid")
        key, value = (part.strip() for part in line.split("=", 1))
        if key not in _ENVIRONMENT_KEYS or key in values or "\x00" in value or len(value) > 4096:
            raise DirectTerminalError("direct-terminal VM policy is invalid")
        values[key] = value
    expected_bus = f"unix:path={vm_runtime_directory}/{vmid}/qemu-display1.bus"
    if shared_bus_directory is not None:
        # A native display's address comes from the VMID, never from a policy
        # file or browser request. Ignore a legacy address left by an upgrade.
        values["QSM_DIRECT_QEMU_DBUS_ADDRESS"] = _shared_bus_address(shared_bus_directory, vmid)
    elif values.setdefault("QSM_DIRECT_QEMU_DBUS_ADDRESS", expected_bus) != expected_bus:
        # A policy only refines codec choices, so without an address the
        # private bus follows from the VMID, as with no policy file. The
        # Settings writer omits an address it did not find, and a VM moved
        # off the native shared display keeps such a file. Another address
        # is still refused.
        raise DirectTerminalError("direct-terminal VM has an invalid Display1 address")
    encoder = values.get("QSM_DIRECT_ENCODER", "")
    if encoder and not _ENCODER_PATTERN.fullmatch(encoder):
        raise DirectTerminalError("direct-terminal VM has an invalid encoder")
    codec = values.get("QSM_DIRECT_CODEC", "auto")
    if not _CODEC_PATTERN.fullmatch(codec):
        raise DirectTerminalError("direct-terminal VM has an unsupported browser codec")
    encoder_mode = values.get("QSM_DIRECT_ENCODER_MODE", "auto")
    if not _ENCODER_MODE_PATTERN.fullmatch(encoder_mode):
        raise DirectTerminalError("direct-terminal VM has an invalid encoder mode")
    render_node = values.get("QSM_DIRECT_VAAPI_RENDER_NODE", "")
    if render_node and not _RENDER_NODE_PATTERN.fullmatch(render_node):
        raise DirectTerminalError("direct-terminal VM has an invalid render node")
    if encoder in {"h264_vaapi", "hevc_vaapi"} and not render_node:
        raise DirectTerminalError("direct-terminal VA-API encoder lacks a render node")
    if encoder.startswith("h264_") or encoder == "libx264":
        if codec == "hevc":
            raise DirectTerminalError("direct-terminal encoder and browser codec disagree")
    if encoder.startswith("hevc_") and codec == "h264":
        raise DirectTerminalError("direct-terminal encoder and browser codec disagree")
    _video_bitrate_kbps(values)
    return values


def _load_optional_instance(instance_directory: Path, vmid: int,
                            vm_runtime_directory: Path,
                            shared_bus_directory: Path | None = None) -> dict[str, str]:
    """Load an optional root-owned codec policy, with a portable default.

    The PVE VM config is the source of truth for whether Display1 is enabled.
    A policy file only refines node-local encoder choices; requiring one before
    QEMU can start made the UI checkbox deceptively incomplete.
    """
    path = instance_directory / f"{vmid}.conf"
    try:
        path.lstat()
    except FileNotFoundError:
        return {
            "QSM_DIRECT_QEMU_DBUS_ADDRESS":
                (_shared_bus_address(shared_bus_directory, vmid) if shared_bus_directory is not None
                 else f"unix:path={vm_runtime_directory}/{vmid}/qemu-display1.bus"),
            "QSM_DIRECT_CODEC": "auto",
            "QSM_DIRECT_ENCODER_MODE": "auto",
            "QSM_DIRECT_ENCODER": "auto",
        }
    return _load_instance(instance_directory, vmid, vm_runtime_directory, shared_bus_directory)


def _shared_bus_address(directory: Path, vmid: int) -> str:
    if not directory.is_absolute() or not _valid_vmid(vmid):
        raise DirectTerminalError("shared display address is invalid")
    return f"unix:path={directory}/{vmid}.dbusdisplay"


def _shared_display_profile(config: str) -> str | None:
    """The running config opts in to qemu-server's common display bus."""
    lines = _current_section(config)
    enabled = [line.partition(":")[2].strip() for line in lines
               if line.startswith("dbus-display:")]
    if enabled != ["1"]:
        return None
    vga = _pve_vga_option(config)
    kind = (vga or {}).get("type", "std")
    if kind == "virtio-gl":
        return "virgl"
    if kind in {"std", "virtio", "vmware", "cirrus", "qxl", "qxl2", "qxl3", "qxl4"}:
        return "cpu"
    return None


def _require_shared_bus(directory: Path, vmid: int) -> None:
    path = directory / f"{vmid}.dbusdisplay"
    try:
        metadata = path.lstat()
        parent = directory.lstat()
    except OSError as error:
        raise DirectTerminalError("shared display bus is unavailable; stop and start the VM") from error
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o022 or
            not stat.S_ISSOCK(metadata.st_mode) or metadata.st_mode & 0o077 or
            (os.geteuid() == 0 and (metadata.st_uid != 0 or parent.st_uid != 0))):
        raise DirectTerminalError("shared display bus is unsafe")


def _read_pve_vm_config(path: Path) -> str | None:
    """Read one PVE-owned VM config without following a substituted path."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise DirectTerminalError("direct-terminal VM configuration is unavailable") from error
    try:
        metadata = os.fstat(descriptor)
        if (not stat.S_ISREG(metadata.st_mode) or
                (os.geteuid() == 0 and metadata.st_uid != 0) or
                metadata.st_mode & 0o002 or metadata.st_size < 0 or
                metadata.st_size > PVE_CONFIG_MAX_BYTES):
            raise DirectTerminalError("direct-terminal VM configuration is unsafe")
        content = bytearray()
        while len(content) <= PVE_CONFIG_MAX_BYTES:
            block = os.read(descriptor, PVE_CONFIG_MAX_BYTES + 1 - len(content))
            if not block:
                break
            content.extend(block)
        if len(content) > PVE_CONFIG_MAX_BYTES or b"\x00" in content:
            raise DirectTerminalError("direct-terminal VM configuration is unsafe")
        try:
            return bytes(content).decode("utf-8")
        except UnicodeDecodeError as error:
            raise DirectTerminalError("direct-terminal VM configuration is unsafe") from error
    finally:
        os.close(descriptor)


def _current_section(config: str) -> list[str]:
    """The lines of the running configuration of a PVE VM config.

    Snapshots and pending changes follow in ``[...]`` sections; a change to a
    running VM (say, an added Audio Device) sits in ``[PENDING]`` until the
    next start and must not be read as a second, conflicting setting.
    """
    lines: list[str] = []
    for line in config.splitlines():
        if line.startswith("["):
            break
        lines.append(line)
    return lines


def _pending_section(config: str) -> str:
    """The ``[PENDING]`` changes of a PVE VM config as config text ('' without any)."""
    lines: list[str] = []
    inside = False
    for line in config.splitlines():
        if line.startswith("["):
            inside = line.strip() == "[PENDING]"
            continue
        if inside:
            lines.append(line)
    return "\n".join(lines)


def _pve_vga_option(config: str) -> dict[str, str] | None:
    """The current ``vga:`` property string of a PVE VM config, parsed.

    Only the current section counts (snapshots and pending changes follow in
    ``[...]`` sections); the leading value without a key is ``type``.
    """
    for line in config.splitlines():
        if line.startswith("["):
            break
        if line.startswith("vga:"):
            result: dict[str, str] = {}
            for part in line[4:].strip().split(","):
                key, separator, value = part.partition("=")
                if separator:
                    result[key.strip()] = value.strip()
                elif part.strip():
                    result["type"] = part.strip()
            return result
    return None


# qdev-host runs each out-of-process PCI device of a VM as the unit
# qdev-host-device@VMID-ID with ``QDEV_ARGS`` from this directory (written by
# qdevctl from /etc/qdev-host/vms/VMID.json, or by a VM's own hook). With
# ``--display-bus`` the device serves org.qemu.Display1 itself, as ``org.qemu``
# on the VM's private bus: then it is the VM's display, and QEMU has none.
QDEV_HOST_UNIT_DIRECTORY = Path("/etc/qdev-host/units")
QDEV_HOST_UNIT_MAX_BYTES = 16 * 1024
_QDEV_VFIO_USER_SOCKET_PATTERN = re.compile(
    r"\A/run/qdev-host/([1-9][0-9]{1,8})-([A-Za-z][A-Za-z0-9_-]{0,31})/vfio\.sock\Z")
# A device with --display-p2p serves Display1 to each peer that connects to
# that socket instead (the panel profile below); --kms puts its scanout on a
# real screen; --plugin-args configures a device function (v-aux's console
# input bindings are read from it).
_QDEV_DISPLAY_P2P_PATTERN = re.compile(
    r"\A/run/qdev-host/([1-9][0-9]{1,8})-([A-Za-z][A-Za-z0-9_-]{0,31})/display\.sock\Z")
_QDEV_UNIT_OPTIONS = ("--socket", "--display-bus", "--display-name", "--display-p2p", "--kms", "--plugin-args")
_QDEV_UNIT_NAME_PATTERN = re.compile(r"\A([1-9][0-9]{1,8})-([A-Za-z][A-Za-z0-9_-]{0,31})\.env\Z")


def _qdev_host_unit_arguments(directory: Path, unit: str) -> list[str] | None:
    """``QDEV_ARGS`` of one qdev-host device unit, split as systemd splits ``$QDEV_ARGS``.

    The file must be root's, not writable by others, and hold exactly one
    unquoted ``QDEV_ARGS``; anything else is not read as a display declaration.
    """
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        parent = directory.lstat()
        descriptor = os.open(directory / f"{unit}.env", flags)
    except OSError:
        return None
    try:
        metadata = os.fstat(descriptor)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o022 or
                not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o022 or
                (os.geteuid() == 0 and (metadata.st_uid != 0 or parent.st_uid != 0)) or
                metadata.st_size > QDEV_HOST_UNIT_MAX_BYTES):
            return None
        content = os.read(descriptor, QDEV_HOST_UNIT_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if len(content) > QDEV_HOST_UNIT_MAX_BYTES or b"\x00" in content:
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return None
    values = [line.removeprefix("QDEV_ARGS=") for line in text.splitlines() if line.startswith("QDEV_ARGS=")]
    if len(values) != 1 or any(character in values[0] for character in "\"'\\$"):
        return None
    return values[0].split()


def _qdev_host_option_values(arguments: list[str]) -> dict[str, list[str]]:
    """The values of the options this profile reads (``--name value`` or ``--name=value``)."""
    values: dict[str, list[str]] = {name: [] for name in _QDEV_UNIT_OPTIONS}
    for index, argument in enumerate(arguments):
        name, separator, value = argument.partition("=")
        if name not in values:
            continue
        if separator:
            values[name].append(value)
        elif index + 1 < len(arguments):
            values[name].append(arguments[index + 1])
        else:
            values[name].append("")
    return values


def _qemu_device_driver_and_socket(value: str) -> tuple[str, str | None] | None:
    """Driver and Unix socket path of one ``-device`` value (QEMU's JSON or key=value form)."""
    if value.startswith("{"):
        try:
            device = json.loads(value)
        except ValueError:
            return None
        if not isinstance(device, dict) or not isinstance(device.get("driver"), str):
            return None
        endpoint = device.get("socket")
        path = (endpoint.get("path") if isinstance(endpoint, dict) and endpoint.get("type") == "unix" and
                isinstance(endpoint.get("path"), str) else None)
        return device["driver"], path
    fields = value.split(",")
    options = dict(field.split("=", 1) for field in fields[1:] if "=" in field)
    return fields[0], (options.get("socket.path") if options.get("socket.type") == "unix" else None)


# The external profile's sound: QEMU's dbus audiodev exists only with QEMU's own
# -display dbus, so such a VM carries an audio-only p2p display that names QSM's
# audiodev. It has no graphic console and no address of its own: its one client
# is the qdev-host unit (QMP add_client), which exports QEMU's Audio next to the
# device's console on the private bus.
EXTERNAL_AUDIO_DISPLAY = "dbus,p2p=yes,audiodev=qsm-direct-audio"
_EXTERNAL_AUDIO_DISPLAY_PATTERN = re.compile(rf"(?:^|\s)-display\s+{re.escape(EXTERNAL_AUDIO_DISPLAY)}(?=\s|$)")


def _qdev_display_devices(args: str) -> tuple[list[str], int, int] | None:
    """The vfio-user sockets of ``args`` and its QSM audio displays/backends, or None.

    None when ``args`` has a display of its own: a QEMU display other than
    the audio-only one, or a display adapter.
    """
    try:
        tokens = shlex.split(args)
    except ValueError:
        return None
    sockets: list[str] = []
    audio_display = audio_backend = 0
    for option, value in zip(tokens, tokens[1:] + [""]):
        if option == "-audiodev" and value.split(",", 1)[0] == "dbus" and "id=qsm-direct-audio" in value.split(",")[1:]:
            audio_backend += 1
        if option == "-display" and value == EXTERNAL_AUDIO_DISPLAY:
            audio_display += 1
            continue
        if option in {"-display", "-vga", "-spice", "-nographic"}:
            return None
        if option != "-device":
            continue
        device = _qemu_device_driver_and_socket(value)
        if device is None:
            return None
        driver, path = device
        if driver in OTHER_DISPLAY_DEVICES or driver in {"vhost-user-vga", "vhost-user-gpu-pci"}:
            return None
        if driver == "vfio-user-pci" and path is not None:
            sockets.append(path)
    return sockets, audio_display, audio_backend


def _external_display_unit(args: str, vmid: int, vm_runtime_directory: Path,
                           unit_directory: Path) -> str | None:
    """The one qdev-host vfio-user device of ``args`` that serves this VM's Display1 bus.

    Its unit runs ``qdev-host ... --socket <that device's vfio.sock>
    --display-bus unix:path=<VM runtime>/VMID/qemu-display1.bus`` with no other
    ``--display-name`` than ``org.qemu``. Any QEMU display or other display
    adapter in ``args`` refuses the profile, and so do two such devices: both
    would claim ``org.qemu``. The one exception is the audio-only display
    ``-display dbus,p2p=yes,audiodev=qsm-direct-audio`` next to exactly one
    ``-audiodev dbus,id=qsm-direct-audio``: it shows nothing (no console) and
    is the VM's sound, which the unit relays.
    """
    scan = _qdev_display_devices(args)
    if scan is None:
        return None
    sockets, audio_display, audio_backend = scan
    if audio_display > 1 or (audio_display and audio_backend != 1):
        return None  # the audio-only display names exactly QSM's one dbus audiodev
    expected_bus = f"unix:path={vm_runtime_directory}/{vmid}/qemu-display1.bus"
    units: list[str] = []
    for path in sockets:
        match = _QDEV_VFIO_USER_SOCKET_PATTERN.fullmatch(path)
        if match is None or int(match.group(1)) != vmid:
            continue
        unit = f"{vmid}-{match.group(2)}"
        arguments = _qdev_host_unit_arguments(unit_directory, unit)
        if arguments is None:
            continue
        options = _qdev_host_option_values(arguments)
        if not options["--display-bus"]:
            continue
        if (options["--display-bus"] != [expected_bus] or options["--socket"] != [path] or
                options["--display-name"] not in ([], ["org.qemu"])):
            return None  # a display declaration this profile does not own
        units.append(unit)
    return units[0] if len(units) == 1 else None


def _panel_display_unit(args: str, vmid: int, unit_directory: Path) -> tuple[str, Path] | None:
    """The one qdev-host device of ``args`` that serves Display1 peer to peer, and its socket.

    Its unit runs ``qdev-host ... --socket <that device's vfio.sock>
    --display-p2p /run/qdev-host/<VMID>-<ID>/display.sock`` (the device's
    own runtime directory) and joins no bus.  There is no QEMU display and
    no bus: the terminal connects to that socket for each console.  This is
    how a display that drives the node's screen (``--kms``) is served, as on
    a laptop whose panel shows the guest; the console then shows the same
    picture.  A device that joins the VM's bus (``--display-bus``) makes it
    the external profile instead, and two peer-to-peer displays are refused.
    """
    scan = _qdev_display_devices(args)
    if scan is None or scan[1] or scan[2]:
        return None  # no audio display here: the device has no QSM bus to relay it on
    found: list[tuple[str, Path]] = []
    for path in scan[0]:
        match = _QDEV_VFIO_USER_SOCKET_PATTERN.fullmatch(path)
        if match is None or int(match.group(1)) != vmid:
            continue
        unit = f"{vmid}-{match.group(2)}"
        arguments = _qdev_host_unit_arguments(unit_directory, unit)
        if arguments is None:
            continue
        options = _qdev_host_option_values(arguments)
        if options["--display-bus"]:
            return None
        if not options["--display-p2p"]:
            continue
        expected = f"/run/qdev-host/{unit}/display.sock"
        if options["--display-p2p"] != [expected] or options["--socket"] != [path]:
            return None  # a display declaration this profile does not own
        found.append((unit, Path(expected)))
    return found[0] if len(found) == 1 else None


def _qdev_unit_physical_output(unit_directory: Path, unit: str) -> bool:
    """The qdev-host display device scans out on a real screen (``--kms``)."""
    arguments = _qdev_host_unit_arguments(unit_directory, unit)
    return arguments is not None and bool(_qdev_host_option_values(arguments)["--kms"])


def _plugin_arguments(value: str) -> dict[str, str]:
    """A qdev-host plugin's ``key=value,...`` arguments (v-aux: a part without ``=`` continues the value before it)."""
    result: dict[str, str] = {}
    last: str | None = None
    for part in value.split(","):
        key, separator, item = part.partition("=")
        if separator:
            last = key.strip()
            result[last] = item
        elif last is not None:
            result[last] += "," + part
    return result


def _qdev_device_functions(unit_directory: Path) -> list[tuple[int, str, dict[str, str]]]:
    """(VMID, unit, plugin arguments) of every qdev-host device unit with plugin arguments."""
    try:
        entries = sorted(entry.name for entry in unit_directory.iterdir())
    except OSError:
        return []
    result: list[tuple[int, str, dict[str, str]]] = []
    for name in entries:
        match = _QDEV_UNIT_NAME_PATTERN.fullmatch(name)
        if match is None:
            continue
        unit = name.removesuffix(".env")
        arguments = _qdev_host_unit_arguments(unit_directory, unit)
        if arguments is None:
            continue
        values = _qdev_host_option_values(arguments)["--plugin-args"]
        if len(values) == 1:
            result.append((int(match.group(1)), unit, _plugin_arguments(values[0])))
    return result


def _console_input_declarations(unit_directory: Path, vmid: int,
                                functions: list[tuple[int, str, dict[str, str]]] | None = None) -> set[str]:
    """The console input devices one of this VM's device functions takes by name.

    A v-aux ``backend=keyboard`` or ``backend=trackpad`` function with
    ``match=qsm-console-<VMID>-<kind>``, ``grab=1`` (so the node itself
    never sees the console's input) and no ``dev=`` of its own.
    """
    declared: set[str] = set()
    for owner, _unit, plugin in (_qdev_device_functions(unit_directory) if functions is None else functions):
        kind = plugin.get("backend")
        if owner != vmid or kind not in CONSOLE_INPUT_KINDS:
            continue
        if (plugin.get("match") == console_input_name(vmid, kind) and plugin.get("grab") == "1" and
                plugin.get("dev", "auto") in {"", "auto"}):
            declared.add(kind)
    return declared


def _console_input_conflicts(unit_directory: Path, vmid: int, kind: str) -> list[str]:
    """Other VMs' device functions that would take this VM's console device too.

    A v-aux function without ``dev=`` takes every device of its kind whose
    name contains its ``match=`` text (all of them without one): grabbed by
    such a function of another VM, the console's input would reach that VM.
    """
    name = console_input_name(vmid, kind)
    conflicts: list[str] = []
    for owner, unit, plugin in _qdev_device_functions(unit_directory):
        if owner == vmid or plugin.get("backend") != kind or plugin.get("dev", "auto") not in {"", "auto"}:
            continue
        text = plugin.get("match", "")
        # A keyboard function takes every keyboard it matches; a trackpad
        # function only the first touchpad it finds, which is the node's own
        # unless its match= names this one.
        if (kind == "keyboard" and text in name) or (text and text in name):
            conflicts.append(unit)
    return conflicts


def _connect_panel_display(path: Path) -> socket.socket:
    """Connect to a qdev-host display's peer-to-peer Display1 socket (root's, in root's directory)."""
    try:
        parent = path.parent.lstat()
        metadata = path.lstat()
    except OSError as error:
        raise DirectTerminalError("direct-terminal VM display device is not running") from error
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o022 or not stat.S_ISSOCK(metadata.st_mode) or
            (os.geteuid() == 0 and (metadata.st_uid != 0 or parent.st_uid != 0))):
        raise DirectTerminalError("direct-terminal VM display socket is unsafe")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    try:
        connection.settimeout(2.0)
        connection.connect(str(path))
        connection.setblocking(True)
    except OSError as error:
        connection.close()
        raise DirectTerminalError("direct-terminal VM display device does not answer") from error
    return connection


def _managed_display_profile(config: str, vmid: int, vm_runtime_directory: Path,
                             qdev_unit_directory: Path = QDEV_HOST_UNIT_DIRECTORY) -> str | None:
    """Accept one explicitly owned Display1 profile from the PVE config.

    The VirGL profile owns its ``virtio-vga-gl`` adapter and needs ``gl=on``.
    The portable CPU profile intentionally owns no adapter in ``args``: PVE
    supplies Standard VGA or non-GL VirtIO VGA and Display1 uses ``gl=off``.
    The external profile has neither a PVE adapter (``vga: none``) nor a QEMU
    display: one qdev-host vfio-user device serves Display1 on the private bus
    (see ``_external_display_unit``), captured like the CPU profile.
    Keeping those forms exact prevents this service from attaching a private
    bus to an administrator's unrelated QEMU display configuration.
    """
    if not _valid_vmid(vmid):
        return None
    args: str | None = None
    vga: str | None = None
    for line in _current_section(config):
        if line.startswith("args:"):
            if args is not None:
                return None
            args = line.removeprefix("args:").strip()
        if line.startswith("vga:"):
            if vga is not None:
                return None
            vga = line.removeprefix("vga:").strip()
    if args is None or len(args) > 8192 or any(ord(value) < 0x20 or ord(value) == 0x7f for value in args):
        return None
    address = re.escape(f"unix:path={vm_runtime_directory}/{vmid}/qemu-display1.bus")
    # Optional audio: the overlay's own dbus audiodev (qsm-direct-audio).
    audio = r"(?:,audiodev=qsm-direct-audio)?"
    virgl_display = re.compile(
        rf"(?:^|\s)-display\s+dbus,addr={address},gl=on,rendernode=/dev/dri/renderD[0-9]{{1,4}}{audio}(?=\s|$)")
    cpu_display = re.compile(
        rf"(?:^|\s)-display\s+dbus,addr={address},gl=off{audio}(?=\s|$)")
    count = len(re.findall(r"(?:^|\s)-display(?:\s|$)", args))
    gpu = re.compile(r"(?:^|\s)-device\s+virtio-vga-gl(?:,[^\s]+)?(?=\s|$)")
    gpu_arguments = [value.strip() for value in gpu.findall(args)]
    if (count == 1 and len(gpu_arguments) == 1 and
            gpu_arguments[0] == "-device virtio-vga-gl,id=qsm-direct-gpu" and
            virgl_display.search(args) is not None):
        return "virgl"
    # qdev-host's virgl-gpu plugin replaces QSM's GPU with QEMU's out-of-process
    # vhost-user-gpu; the VirGL display shows it the same way.
    external = re.findall(r"(?:^|\s)-device\s+vhost-user-(?:vga|gpu-pci),id=[A-Za-z][A-Za-z0-9_-]{0,31},"
                          r"chardev=qdev-[^\s]+(?=\s|$)", args)
    if count == 1 and not gpu_arguments and len(external) == 1 and virgl_display.search(args) is not None:
        return "virgl"
    # PVE's implicit default is Standard VGA. An explicit vga line may carry a
    # stock non-GL 2D adapter — `std`, `virtio` (no GL) or `vmware` — each of
    # which renders to an ordinary QEMU console that the device-agnostic non-GL
    # Display1 captures the same way (verified with a VMware-SVGA macOS guest).
    vga_type = "std" if vga is None else vga.split(",", 1)[0]
    if vga_type.startswith("type="):
        vga_type = vga_type.removeprefix("type=")
    if (count == 1 and not gpu_arguments and vga_type in {"std", "virtio", "vmware"} and
            cpu_display.search(args) is not None):
        return "cpu"
    external_audio = 1 if _EXTERNAL_AUDIO_DISPLAY_PATTERN.search(args) else 0
    if (count == external_audio and not gpu_arguments and not external and vga in {"none", "type=none"} and
            _external_display_unit(args, vmid, vm_runtime_directory, qdev_unit_directory) is not None):
        return "external"
    if (count == 0 and not gpu_arguments and not external and vga in {"none", "type=none"} and
            _panel_display_unit(args, vmid, qdev_unit_directory) is not None):
        return "panel"
    return None


def _managed_display_enabled(config: str, vmid: int, vm_runtime_directory: Path,
                             qdev_unit_directory: Path = QDEV_HOST_UNIT_DIRECTORY) -> bool:
    return _managed_display_profile(config, vmid, vm_runtime_directory, qdev_unit_directory) is not None


def _capture_render_node(config: str, profile: str, *, managed: bool = False) -> str | None:
    """Use the running display configuration, independently of the encoder GPU.

    Called only after the transport's display profile has been validated.
    Shared/native Display1 uses PVE's VGA rendernode; the owned legacy
    profile puts it in its explicit -display argument.
    """
    if profile != "virgl":
        return None
    if managed:
        args = next((line[5:].strip() for line in _current_section(config)
                     if line.startswith("args:")), "")
        display = re.search(r"(?:^|\s)-display\s+dbus,([^\s]+)", args)
        properties = dict(part.split("=", 1) for part in display[1].split(",") if "=" in part) if display else {}
    else:
        properties = _pve_vga_option(config) or {}
    node = properties.get("rendernode")
    if node is not None and re.fullmatch(r"/dev/dri/renderD[0-9]{1,4}", node) is None:
        raise DirectTerminalError("direct-terminal QEMU capture render node is invalid")
    return node


def _managed_guest_channel_enabled(config: str, vmid: int, vm_runtime_directory: Path) -> bool:
    """Recognise the exact optional QSM virtio-serial guest channel.

    Display1 remains usable without guest tools.  A partial or foreign chardev
    is never claimed: clipboard and files simply remain unavailable until the
    VM is saved with the complete managed argument set and restarted.

    The serial controller may name its PCI place (``,bus=B,addr=0xNN``).  An
    arm64 virt VM needs it: QEMU creates key=value devices before JSON ones,
    so an unplaced controller takes the slot a JSON device names (VM 101 on
    A16, 2026-12-22: slot 2, its GPU's, and the VM did not start).
    """
    if not _valid_vmid(vmid):
        return False
    args = next((line.removeprefix("args:").strip() for line in _current_section(config)
                 if line.startswith("args:")), None)
    if args is None or len(args) > 8192 or any(ord(value) < 0x20 or ord(value) == 0x7f for value in args):
        return False
    expected = (
        re.escape(f"-chardev socket,id=qsm-direct-agent,path={vm_runtime_directory}/{vmid}/qsm-agent.sock,"
                  "server=on,wait=off"),
        re.escape("-device virtio-serial-pci,id=qsm-direct-serial") + GUEST_SERIAL_PLACEMENT,
        re.escape("-device virtserialport,chardev=qsm-direct-agent,name=org.qsm.direct.agent"),
    )
    return all(re.search(rf"(?:^|\s){argument}(?=\s|$)", args) for argument in expected)


# The guest channel's serial controller may carry its PCI place.
GUEST_SERIAL_PLACEMENT = r"(?:,bus=[A-Za-z][A-Za-z0-9._-]{0,31},addr=0x[0-9a-f]{1,2})?"


# A vhost-user-vga backend that publishes its GPU state (qdev-host's vhost-user-gpu
# guard, qdev-host 0.5.5 and later) writes gpu-state next to its socket:
# "state=running|stopping|stopped seq=N".  QEMU 11's side of that device crashes
# when a display client refreshes the console after a device reset, and spins on
# descriptor -1 when a client's GL update is acknowledged while the GPU socket is
# closed (VM start before the guest driver, reset, pause).  So the media worker
# attaches only while the GPU runs, and leaves within the backend's stop handshake:
# this service names itself in gpu-state.client and confirms in gpu-state.ack.
VHOST_USER_DISPLAY_WAIT_SECONDS = 12.0  # within the offer's REQUEST_TIMEOUT_SECONDS
VHOST_USER_DISPLAY_POLL_SECONDS = 0.02


# Display adapters QEMU may give a VM besides a vhost-user GPU; with none of them a
# vhost-user-gpu-pci is the VM's only, and so its first, display.
OTHER_DISPLAY_DEVICES = frozenset({
    "VGA", "secondary-vga", "cirrus-vga", "vmware-svga", "qxl", "qxl-vga", "ati-vga", "bochs-display",
    "ramfb", "virtio-vga", "virtio-vga-gl", "virtio-gpu-pci", "virtio-gpu-gl-pci", "virtio-gpu-device",
})


def _vhost_user_display_state_dir(pid_directory: Path, vmid: int) -> Path | None:
    """The state directory of the vhost-user GPU that is the VM's display, if it publishes one."""
    if not _valid_vmid(vmid):
        return None
    try:
        pid = int(_read_root_file(pid_directory / f"{vmid}.pid", maximum=32).decode("ascii").strip())
        arguments = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (DirectTerminalError, ValueError, UnicodeDecodeError, OSError):
        return None
    chardevs: dict[str, str] = {}
    displays: list[str] = []
    pci_displays: list[str] = []
    other_display = False
    for option, value in zip(arguments, arguments[1:]):
        fields = value.decode("utf-8", "replace").split(",")
        options = dict(field.split("=", 1) for field in fields[1:] if "=" in field)
        if option == b"-chardev" and fields[0] == "socket" and "id" in options and "path" in options:
            chardevs[options["id"]] = options["path"]
        elif option == b"-device" and fields[0] == "vhost-user-vga" and "chardev" in options:
            displays.append(options["chardev"])
        elif option == b"-device" and fields[0] == "vhost-user-gpu-pci" and "chardev" in options:
            pci_displays.append(options["chardev"])
        elif (option == b"-device" and fields[0] in OTHER_DISPLAY_DEVICES) or \
                (option == b"-vga" and fields[0] != "none"):
            other_display = True
    if not displays and not other_display and len(pci_displays) == 1:
        displays = pci_displays
    for chardev in displays:
        path = chardevs.get(chardev)
        if path and path.startswith("/run/"):
            directory = Path(path).parent
            if (directory / "gpu-state").is_file():
                return directory
    return None


def _vhost_user_display_state(directory: Path) -> tuple[str, int]:
    try:
        text = _read_root_file(directory / "gpu-state", maximum=128).decode("ascii")
        fields = dict(item.split("=", 1) for item in text.split() if "=" in item)
        return fields.get("state", ""), int(fields.get("seq", "-1"))
    except (DirectTerminalError, ValueError, UnicodeDecodeError):
        return "", -1


def _write_vhost_user_display_file(directory: Path, name: str, content: str) -> None:
    temporary = directory / f".{name}.{os.getpid()}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, content.encode("ascii"))
    finally:
        os.close(descriptor)
    os.replace(temporary, directory / name)


def _qemu_process_generation(pid_directory: Path, vmid: int) -> str | None:
    """Return the live PVE QEMU generation for ``vmid``.

    A Display1 D-Bus address is intentionally persistent across a terminal
    service restart: QEMU has no mechanism to reconnect to a replacement
    bus.  That persistence makes a VM restart subtly different.  The old
    encoder can remain connected to the old ``org.qemu`` peer and continue to
    feed a browser its final firmware frame, while its input is no longer
    consumed by the new QEMU process.

    PVE writes one root-owned PID file per running VM.  Combine that PID with
    Linux' non-reusable process start time, and verify the command still names
    the requested VM.  ``None`` is a normal state while a VM is stopped or
    between PVE's stop/start phases; callers must retire, never reuse, a
    capture bound to a previous generation in that case.
    """
    if not _valid_vmid(vmid) or not pid_directory.is_absolute():
        return None
    try:
        content = _read_root_file(pid_directory / f"{vmid}.pid", maximum=32)
    except DirectTerminalError:
        return None
    try:
        pid_text = content.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not pid_text.isdecimal() or (pid_text.startswith("0") and pid_text != "0"):
        return None
    pid = int(pid_text)
    if pid <= 1:
        return None
    try:
        stat_text = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii")
        command_line = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\x00")
    except (OSError, UnicodeDecodeError):
        return None
    # proc(5): field 2 (comm) may contain spaces, so split only after its last
    # closing parenthesis.  The remaining sequence starts at field 3; start
    # time is field 22, at index 19.
    separator = stat_text.rfind(") ")
    if separator < 1:
        return None
    fields = stat_text[separator + 2:].split()
    if len(fields) <= 19 or fields[0] == "Z" or not fields[19].isdecimal():
        return None
    argv = [part.decode("ascii", "ignore") for part in command_line if part]
    if not argv:
        return None
    executable = os.path.basename(argv[0])
    if executable not in {"kvm", "qemu-system-x86_64"} and not executable.startswith("qemu-system-"):
        return None
    try:
        identity_index = argv.index("-id")
    except ValueError:
        return None
    if identity_index + 1 >= len(argv) or argv[identity_index + 1] != str(vmid):
        return None
    return f"{pid}:{fields[19]}"


# --------------------------------------------------------------------------
# LXC container consoles
#
# A container has no QEMU Display1.  Its desktop session runs inside a headless
# wlroots compositor ("the display", sway) in the container; the media worker
# captures that compositor from the host through the container's root.  A
# container is enabled for the QSM console by a root-owned policy file in its
# own namespace, independent of the VM instance policies:
#   /etc/qsm-pve-direct/containers.d/<vmid>.conf
_CONTAINER_KEYS = frozenset({
    "QSM_DIRECT_LXC_UID",
    "QSM_DIRECT_LXC_DISPLAY",
    "QSM_DIRECT_LXC_SLOTS",
    "QSM_DIRECT_LXC_GRACE",
    "QSM_DIRECT_BITRATE_KBPS",
    "QSM_DIRECT_CODEC",
    "QSM_DIRECT_ENCODER_MODE",
    "QSM_DIRECT_ENCODER",
    "QSM_DIRECT_VAAPI_RENDER_NODE",
})
_LXC_UID_PATTERN = re.compile(r"\A[1-9][0-9]{0,4}\Z")
LXC_INFO = "/usr/bin/lxc-info"


def _load_container_instance(directory: Path, vmid: int) -> dict[str, str] | None:
    """Return the container console policy, or None when it is not enabled."""
    if not _valid_vmid(vmid) or not directory.is_absolute():
        return None
    path = directory / f"{vmid}.conf"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise DirectTerminalError("direct-terminal container policy is unavailable") from error
    content = _read_root_file(path, maximum=16 * 1024)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DirectTerminalError("direct-terminal container policy is invalid") from error
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise DirectTerminalError("direct-terminal container policy is invalid")
        key, value = (part.strip() for part in line.split("=", 1))
        if key not in _CONTAINER_KEYS or key in values or "\x00" in value or len(value) > 256:
            raise DirectTerminalError("direct-terminal container policy is invalid")
        values[key] = value
    values.setdefault("QSM_DIRECT_LXC_UID", "1000")
    # "slots": the container runs one console display per tty
    # (/run/qsm-display-N), each with its own login screen, like the ttys of
    # PVE's terminal console; "user": the original single per-user display of
    # QSM_DIRECT_LXC_UID.  QSM_DIRECT_LXC_GRACE: seconds a closed console's
    # desktop waits for its PVE user to come back before it is logged out.
    # QSM_DIRECT_LXC_SLOTS is obsolete (the running tty count is read) and
    # only still accepted in existing files.
    values.setdefault("QSM_DIRECT_LXC_DISPLAY", "user")
    values.setdefault("QSM_DIRECT_LXC_SLOTS", "1")
    values.setdefault("QSM_DIRECT_LXC_GRACE", "300")
    values.setdefault("QSM_DIRECT_CODEC", "auto")
    values.setdefault("QSM_DIRECT_ENCODER_MODE", "auto")
    values.setdefault("QSM_DIRECT_ENCODER", "auto")
    uid = values["QSM_DIRECT_LXC_UID"]
    if not _LXC_UID_PATTERN.fullmatch(uid) or int(uid) > 65533:
        raise DirectTerminalError("direct-terminal container has an invalid session user")
    if values["QSM_DIRECT_LXC_DISPLAY"] not in {"user", "slots"}:
        raise DirectTerminalError("direct-terminal container has an invalid display mode")
    if not re.fullmatch(r"[1-8]", values["QSM_DIRECT_LXC_SLOTS"]):
        raise DirectTerminalError("direct-terminal container has an invalid console count")
    if not re.fullmatch(r"[0-9]{1,5}", values["QSM_DIRECT_LXC_GRACE"]) or \
            int(values["QSM_DIRECT_LXC_GRACE"]) > 86400:
        raise DirectTerminalError("direct-terminal container has an invalid console grace period")
    if not _CODEC_PATTERN.fullmatch(values["QSM_DIRECT_CODEC"]):
        raise DirectTerminalError("direct-terminal container has an unsupported browser codec")
    if not _ENCODER_MODE_PATTERN.fullmatch(values["QSM_DIRECT_ENCODER_MODE"]):
        raise DirectTerminalError("direct-terminal container has an invalid encoder mode")
    encoder = values["QSM_DIRECT_ENCODER"]
    if encoder != "auto" and not _ENCODER_PATTERN.fullmatch(encoder):
        raise DirectTerminalError("direct-terminal container has an invalid encoder")
    render_node = values.get("QSM_DIRECT_VAAPI_RENDER_NODE")
    if render_node is not None and not _RENDER_NODE_PATTERN.fullmatch(render_node):
        raise DirectTerminalError("direct-terminal container has an invalid render node")
    _video_bitrate_kbps(values)
    return values


def _lxc_console_count(runtime_config_directory: Path, vmid: int) -> int:
    """How many consoles a running container has: its ttys, as it runs now.

    PVE writes /var/lib/lxc/<vmid>/config (root-owned) at every container
    start, so lxc.tty.max there is the tty count in effect -- a changed "tty"
    option applies, like for the terminal console, at the next start.
    """
    try:
        text = (runtime_config_directory / str(vmid) / "config").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 1
    match = re.search(r"^lxc\.tty\.max\s*=\s*([0-9]+)\s*$", text, re.M)
    return max(1, min(8, int(match.group(1)))) if match else 1


def _process_generation(pid: int) -> str | None:
    """``pid:starttime`` (non-reusable) for a live process, else None."""
    try:
        stat_text = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    separator = stat_text.rfind(") ")
    if separator < 1:
        return None
    fields = stat_text[separator + 2:].split()
    if len(fields) < 20 or not fields[19].isdecimal():
        return None
    return f"{pid}:{fields[19]}"


def _lxc_generation(vmid: int) -> str | None:
    """Live generation of a running PVE container (its init process), or None."""
    if not _valid_vmid(vmid):
        return None
    try:
        result = subprocess.run(
            [LXC_INFO, "-n", str(vmid), "-p", "-H"], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=5, check=False,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = result.stdout.decode("ascii", "replace").strip()
    if result.returncode != 0 or not text.isdecimal() or int(text) <= 1:
        return None
    return _process_generation(int(text))


def _container_clipboard_connector(init_pid: int, slot: int,
                                   name: str = "agent.sock") -> Callable[[float], socket.socket]:
    """Connect to the session agent of a container console.

    The agent (qsm-clipboard-agent, inside the logged-in user's session)
    listens in /run/qsm-login/clip-N in the container: agent.sock for the
    clipboard, audio.sock for desktop sound and microphone.  As for the
    control socket, every component is opened with O_NOFOLLOW below the
    container's root and the socket is connected through its O_PATH fd.
    """
    def connect(timeout: float) -> socket.socket:
        descriptors: list[int] = []
        try:
            current = os.open(f"/proc/{init_pid}/root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            descriptors.append(current)
            for part in ("run", "qsm-login", f"clip-{slot}"):
                current = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
                descriptors.append(current)
            agent = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
            descriptors.append(agent)
            if not stat.S_ISSOCK(os.fstat(agent).st_mode):
                raise OSError("the container clipboard agent socket is not a socket")
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                connection.settimeout(timeout)
                connection.connect(f"/proc/self/fd/{agent}")
            except OSError:
                connection.close()
                raise
            return connection
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    return connect


# The worker's PCM socket (--pcm-fd) carries records of one kind byte plus
# 48 kHz stereo s16le PCM, 20 ms each.
PCM_DESKTOP_SOUND = 1
PCM_MICROPHONE = 2
PCM_FRAME_BYTES = 960 * 4


class PcmLink:
    """The terminal's end of a worker's PCM socket.

    Audio is latest-state: a full socket drops the record rather than
    building latency or blocking the event loop.
    """

    def __init__(self, connection: socket.socket) -> None:
        connection.setblocking(False)
        self._connection: socket.socket | None = connection

    def send(self, kind: int, pcm: bytes) -> None:
        connection = self._connection
        if connection is None or not pcm:
            return
        try:
            connection.send(bytes((kind,)) + pcm)
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            self.close()

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()


# A VM's sound from a channel beside QEMU (v-aux's guest sound device) instead of
# Display1's audio: on Vilnius VM 104 (macOS 26) QEMU's usb-audio stopped passing
# any sound after a minute or two, while the guest went on playing (2026-12-25).
# /etc/qsm-pve-direct/instances.d/<vmid>.conf, QSM_DIRECT_SOUND_SOURCE:
#   display              QEMU's Display1 audio, encoded by the worker (the default)
#   socket:/abs/path     a UNIX stream of raw 48 kHz stereo s16le both ways, the
#                        protocol of a container session's audio.sock: the guest's
#                        sound in, the console's microphone out
#   pulse:SERVER#SOURCE  a PulseAudio source recorded through libpulse-simple, e.g.
#                        a null sink's monitor:
#                        pulse:unix:/run/qsm-pve-direct/104/sound/native#qsm-104.monitor
# Anything else keeps Display1's audio and says why.
def _vm_sound_source(policy: Mapping[str, str]) -> tuple[str, str, str] | None:
    value = (policy.get("QSM_DIRECT_SOUND_SOURCE") or "display").strip()
    if value == "display":
        return None
    if value.startswith("socket:"):
        path = value.removeprefix("socket:")
        if path.startswith("/") and "\0" not in path and len(path.encode()) < 108:
            return ("socket", path, "")
    elif value.startswith("pulse:"):
        server, separator, source = value.removeprefix("pulse:").partition("#")
        if server and separator and source and "\0" not in value and len(value) <= 512:
            return ("pulse", server, source)
    print(f"qsm-direct-terminal: QSM_DIRECT_SOUND_SOURCE={value!r} is not display, socket:/PATH or "
          "pulse:SERVER#SOURCE; using Display1 audio", file=sys.stderr, flush=True)
    return None


def _unix_stream_connector(path: str) -> Callable[[float], socket.socket]:
    def connect(timeout: float) -> socket.socket:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            connection.settimeout(timeout)
            connection.connect(path)
        except OSError:
            connection.close()
            raise
        return connection
    return connect


class TransportPcm:
    """The PCM link of a transport as it is now: a restarted worker gets a new one."""

    def __init__(self) -> None:
        self.transport: DirectVmTransport | None = None

    def send(self, kind: int, pcm: bytes) -> None:
        transport = self.transport
        link = transport.pcm if transport is not None else None
        if link is not None:
            link.send(kind, pcm)


class PulseSourceRelay:
    """A VM's sound from a PulseAudio source (QSM_DIRECT_SOUND_SOURCE=pulse:...).

    libpulse-simple records 20 ms blocks of 48 kHz stereo s16le (the server
    converts), and each block goes to the worker as desktop sound.  The server
    may start after the console, or restart: keep reconnecting every 2 s.
    Nothing goes back: the console's microphone stays on Display1.
    """

    RETRY_SECONDS = 2.0
    _STREAM_RECORD = 2      # pa_stream_direction_t PA_STREAM_RECORD
    _SAMPLE_S16LE = 3       # pa_sample_format_t PA_SAMPLE_S16LE
    _NO_VALUE = 0xFFFFFFFF  # (uint32_t) -1: the server's default

    class _SampleSpec(ctypes.Structure):
        _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]

    class _BufferAttr(ctypes.Structure):
        _fields_ = [("maxlength", ctypes.c_uint32), ("tlength", ctypes.c_uint32), ("prebuf", ctypes.c_uint32),
                    ("minreq", ctypes.c_uint32), ("fragsize", ctypes.c_uint32)]

    def __init__(self, server: str, source: str, pcm: PcmLink | TransportPcm,
                 library: str = "libpulse-simple.so.0") -> None:
        self._server = server
        self._source = source
        self._pcm = pcm
        self._library = library
        self._stopping = threading.Event()
        self.blocks = 0
        self.failures = 0
        self._thread = threading.Thread(target=self._run, name="qsm-vm-sound", daemon=True)
        self._thread.start()

    def _load(self) -> ctypes.CDLL:
        lib = ctypes.CDLL(self._library)
        lib.pa_simple_new.restype = ctypes.c_void_p
        lib.pa_simple_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                                      ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_int)]
        lib.pa_simple_read.restype = ctypes.c_int
        lib.pa_simple_read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                       ctypes.POINTER(ctypes.c_int)]
        lib.pa_simple_free.restype = None
        lib.pa_simple_free.argtypes = [ctypes.c_void_p]
        return lib

    def _run(self) -> None:
        try:
            lib = self._load()
        except (OSError, AttributeError) as error:
            print(f"qsm-direct-terminal: VM sound from PulseAudio unavailable: {error}", file=sys.stderr, flush=True)
            return
        spec = self._SampleSpec(self._SAMPLE_S16LE, 48000, 2)
        attr = self._BufferAttr(self._NO_VALUE, self._NO_VALUE, self._NO_VALUE, self._NO_VALUE, PCM_FRAME_BYTES)
        block = ctypes.create_string_buffer(PCM_FRAME_BYTES)
        reported = False
        while not self._stopping.is_set():
            error = ctypes.c_int(0)
            handle = lib.pa_simple_new(self._server.encode(), b"QSM Direct console", self._STREAM_RECORD,
                                       self._source.encode(), b"VM sound", ctypes.byref(spec), None,
                                       ctypes.byref(attr), ctypes.byref(error))
            if not handle:
                self.failures += 1
                if not reported:
                    print(f"qsm-direct-terminal: VM sound: cannot record {self._source} on {self._server} "
                          f"(PulseAudio error {error.value}); retrying every {self.RETRY_SECONDS:g} s",
                          file=sys.stderr, flush=True)
                    reported = True
                self._stopping.wait(self.RETRY_SECONDS)
                continue
            if reported:
                print(f"qsm-direct-terminal: VM sound: recording {self._source}", file=sys.stderr, flush=True)
                reported = False
            try:
                while not self._stopping.is_set():
                    if lib.pa_simple_read(handle, block, PCM_FRAME_BYTES, ctypes.byref(error)) < 0:
                        self.failures += 1
                        break
                    self.blocks += 1
                    self._pcm.send(PCM_DESKTOP_SOUND, block.raw)
            finally:
                lib.pa_simple_free(handle)
            self._stopping.wait(min(0.5, self.RETRY_SECONDS))

    def microphone(self, pcm: bytes) -> None:
        return

    def close(self) -> None:
        self._stopping.set()
        self._thread.join(timeout=1.0)


class MicrophoneRoute:
    """One microphone at a time for a console with several viewers.

    The browser that spoke last keeps the guest's microphone; another one
    takes over after half a second of its silence.
    """

    HANDOVER_SECONDS = 0.5

    def __init__(self, deliver: Callable[[bytes], None]) -> None:
        self._deliver = deliver
        self._owner: object | None = None
        self._last = 0.0
        self._lock = threading.Lock()

    def __call__(self, peer: object, pcm: bytes) -> None:
        now = time.monotonic()
        with self._lock:
            if self._owner is not peer and now - self._last < self.HANDOVER_SECONDS:
                return
            self._owner = peer
            self._last = now
        self._deliver(pcm)


class ContainerAudioRelay:
    """Desktop sound and microphone of one container console's session.

    The session agent's audio.sock is a raw duplex stream: it sends the
    session's sound (48 kHz stereo s16le) and plays what it receives into the
    session's microphone.  Sessions come and go with logins, so keep
    reconnecting like the clipboard channel.
    """

    def __init__(self, connector: Callable[[float], socket.socket], pcm: PcmLink) -> None:
        self._connector = connector
        self._pcm = pcm
        self._connection: socket.socket | None = None
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="qsm-container-audio", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                connection = self._connector(2.0)
            except OSError:
                self._stopping.wait(2.0)
                continue
            connection.settimeout(0.5)
            with self._lock:
                self._connection = connection
            pending = b""
            try:
                while not self._stopping.is_set():
                    try:
                        data = connection.recv(65536)
                    except TimeoutError:
                        continue
                    if not data:
                        break
                    pending += data
                    while len(pending) >= PCM_FRAME_BYTES:
                        self._pcm.send(PCM_DESKTOP_SOUND, pending[:PCM_FRAME_BYTES])
                        pending = pending[PCM_FRAME_BYTES:]
            except OSError:
                pass
            finally:
                with self._lock:
                    self._connection = None
                connection.close()

    def microphone(self, pcm: bytes) -> None:
        with self._lock:
            connection = self._connection
            if connection is None:
                return
            try:
                connection.send(pcm, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
            except (BlockingIOError, InterruptedError):
                pass
            except OSError:
                pass

    def close(self) -> None:
        self._stopping.set()
        with self._lock:
            connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._thread.join(timeout=2)


def _one_shot_connector(connection: socket.socket) -> Callable[[float], socket.socket]:
    """A guest-channel connector for an already connected stream (once)."""
    remaining = [connection]

    def connect(_timeout: float) -> socket.socket:
        if not remaining:
            raise OSError("the clipboard stream has ended")
        return remaining.pop()
    return connect


def _container_slot_command(init_pid: int, slot: int, request: dict[str, str],
                            timeout: float) -> dict[str, Any] | None:
    """Ask one console slot's login manager in a container (status/reset).

    The control socket /run/qsm-login/N/control lives in the container, which
    this root process does not trust: every path component is opened with
    O_NOFOLLOW below the container's root and the socket is connected through
    its own O_PATH descriptor, so a planted symlink cannot redirect us to a
    host socket.  None when the slot does not answer.
    """
    descriptors: list[int] = []
    try:
        current = os.open(f"/proc/{init_pid}/root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        descriptors.append(current)
        for part in ("run", "qsm-login", str(slot)):
            current = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
            descriptors.append(current)
        control = os.open("control", os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
        descriptors.append(control)
        if not stat.S_ISSOCK(os.fstat(control).st_mode):
            return None
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
            connection.settimeout(timeout)
            connection.connect(f"/proc/self/fd/{control}")
            connection.send(json.dumps(request).encode("ascii"))
            raw = connection.recv(4096)
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _safe_runtime_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        metadata = path.stat()
    except OSError as error:
        raise DirectTerminalError("direct-terminal runtime directory is unavailable") from error
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o077 or
            (os.geteuid() == 0 and metadata.st_uid != 0)):
        raise DirectTerminalError("direct-terminal runtime directory is unsafe")
    os.chmod(path, 0o700)


class DbusManager:
    """Own only the per-VM private Display1 buses required by QEMU."""

    def __init__(self, vm_runtime_directory: Path) -> None:
        self._root = vm_runtime_directory
        self._lock = threading.Lock()
        self._children: dict[int, subprocess.Popen[bytes]] = {}

    @staticmethod
    def _socket_is_live(path: Path) -> bool:
        """Return whether a root-owned Display1 socket still has a listener.

        QEMU connects once to its private D-Bus during VM startup and does not
        reconnect if the bus disappears.  A terminal service restart must
        therefore adopt a still-live, safe bus rather than unlink it beneath
        an already running VM.  A successful Unix ``connect`` is sufficient:
        no D-Bus message is sent and no peer-controlled input is involved.
        """
        connection: socket.socket | None = None
        try:
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(0.2)
            connection.connect(os.fspath(path))
            return True
        except OSError:
            return False
        finally:
            if connection is not None:
                connection.close()

    def ensure(self, vmid: int, address: str) -> None:
        expected = self._root / str(vmid) / "qemu-display1.bus"
        if address != f"unix:path={expected}":
            raise DirectTerminalError("direct-terminal VM has an invalid Display1 address")
        with self._lock:
            _safe_runtime_directory(self._root)
            directory = expected.parent
            _safe_runtime_directory(directory)
            previous = self._children.get(vmid)
            if previous is not None and previous.poll() is None:
                try:
                    metadata = expected.lstat()
                    if stat.S_ISSOCK(metadata.st_mode) and metadata.st_mode & 0o077 == 0:
                        return
                except OSError:
                    pass
                self._terminate(previous)
            self._children.pop(vmid, None)
            try:
                metadata = expected.lstat()
                if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_mode & 0o077:
                    raise DirectTerminalError("direct-terminal Display1 socket is unsafe")
                if self._socket_is_live(expected):
                    # It belongs to an earlier terminal process. Keep it
                    # alive so an already-running QEMU retains `org.qemu`;
                    # this manager will use the same root-only bus.
                    return
                expected.unlink()
            except FileNotFoundError:
                pass
            process = subprocess.Popen(
                ["/usr/bin/dbus-daemon", "--session", "--nofork", "--nopidfile",
                 f"--address=unix:path={expected}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
                close_fds=True, start_new_session=True,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise DirectTerminalError("direct-terminal Display1 bus did not start")
                try:
                    metadata = expected.lstat()
                    if stat.S_ISSOCK(metadata.st_mode):
                        os.chmod(expected, 0o700)
                        if expected.lstat().st_mode & 0o077 == 0:
                            self._children[vmid] = process
                            return
                except OSError:
                    pass
                time.sleep(0.05)
            self._terminate(process)
            raise DirectTerminalError("direct-terminal Display1 bus did not start")

    @staticmethod
    def _terminate(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass

    def close(self) -> None:
        # Each daemon is intentionally retained across terminal restarts.
        # The dedicated root-only runtime directory is a tmpfs cleared at
        # boot, while PVE owns VM stop/start. Killing a live bus here would
        # make QEMU's Display1 endpoint permanently unavailable until the VM
        # itself is restarted. The systemd unit uses KillMode=process and
        # SIGINT so this main process reaches its normal session cleanup.
        with self._lock:
            self._children.clear()


# The owner of a console whose desktop was found logged in with its owner lost.
ORPHAN_OWNER = "(unknown)"


@dataclass
class ContainerSlot:
    """One console of a container, bound to the PVE user who opened it.

    Like a tty of PVE's terminal console, a slot serves one Console at a time
    and starts at the container's login screen.  When that Console closes
    with a desktop still logged in, the slot waits ``grace`` seconds for the
    same PVE user to come back; after that the desktop is logged out.
    """

    vmid: int
    number: int
    owner: str
    generation: str
    grace: float
    detached_at: float | None = None  # monotonic time the last Console left
    releasing: bool = False


@dataclass
class DirectSession:
    vmid: int
    bridge: BrowserWebRtcBridge
    worker: subprocess.Popen[bytes]
    directory: Path
    expires_at: float
    remove_guest_listener: Callable[[], None] | None = None
    negotiation_expires_at: float = 0.0
    key: object = None  # its transport: the VMID, or (VMID, slot) for a container console
    subject: str = ""
    file_token: str = ""
    files: FileSession | None = None
    files_starting: bool = False

    def __post_init__(self) -> None:
        if self.key is None:
            self.key = self.vmid


@dataclass
class DirectVmTransport:
    """One Display1 worker and shared encoded stream for a VM."""

    vmid: int
    worker: subprocess.Popen[bytes]
    media: SharedMediaIngress
    input: UnixInputEgress
    directory: Path
    qemu_generation: str
    codec: str
    video_bitrate_kbps: int = 8000
    video_rate: AdaptiveVideoRate | None = None
    adaptive_video: bool = True
    hardware: bool = False
    guest: QsmGuestChannel | None = None
    kind: str = "vm"  # "vm" (QEMU Display1) or "lxc" (container wlroots display)
    # Attached by qemu-server (vga: ...,dbus=1, webrtcproxy) over a passed
    # peer-to-peer connection rather than this package's args/bus profile.
    attached_by_pve: bool = False
    pcm: PcmLink | None = None
    microphone: MicrophoneRoute | None = None
    audio_relay: ContainerAudioRelay | PulseSourceRelay | None = None
    remove_desktop_listener: Callable[[], None] | None = None
    # A container's file helper listens apart from its clipboard agent, per console.
    file_connector: Callable[[float], socket.socket] | None = None
    # The VM's vhost-user-vga backend state directory (see VHOST_USER_DISPLAY_*).
    gpu_state_dir: Path | None = None
    gpu_acked_seq: int = -1
    # While QEMU restarts the vhost-user GPU the worker is stopped and the browsers
    # stay connected; a new worker starts from these arguments (pcm fd at the index).
    display_paused: bool = False
    worker_arguments: list[str] | None = None
    worker_pcm_index: int = -1


class DirectSessionManager:
    """Keep each one-off browser offer on one dedicated asyncio loop."""

    def __init__(self, *, instance_directory: Path, runtime_directory: Path,
                 vm_runtime_directory: Path, pve_config_directory: Path,
                 local_node: str | None,
                 qemu_pid_directory: Path = Path("/run/qemu-server"),
                 container_instance_directory: Path = Path("/etc/qsm-pve-direct/containers.d"),
                 lxc_config_directory: Path | None = None,
                 lxc_runtime_config_directory: Path = Path("/var/lib/lxc"),
                 qdev_unit_directory: Path = QDEV_HOST_UNIT_DIRECTORY) -> None:
        self._instance_directory = instance_directory
        self._qdev_unit_directory = qdev_unit_directory
        self._runtime_directory = runtime_directory
        self._vm_runtime_directory = vm_runtime_directory
        self._pve_config_directory = pve_config_directory
        self._qemu_pid_directory = qemu_pid_directory
        self._container_instance_directory = container_instance_directory
        self._lxc_config_directory = lxc_config_directory or pve_config_directory.parent / "lxc"
        self._lxc_runtime_config_directory = lxc_runtime_config_directory
        self._local_node = local_node
        self._file_slots = threading.BoundedSemaphore(MAX_FILE_SESSIONS)
        self._file_tokens: dict[str, FileSession] = {}
        self._file_tokens_lock = threading.Lock()
        self._dbus = DbusManager(vm_runtime_directory)
        self._console_inputs = ConsoleInputRegistry()
        self._reconcile_stop = threading.Event()
        self._start_configured_display_buses()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="qsm-direct-webrtc", daemon=True)
        self._sessions: dict[str, DirectSession] = {}
        # QSM shares one capture/encoder worker among its browser viewers.
        # Other console services can independently join the common display bus.
        self._transports: dict[object, DirectVmTransport] = {}
        # Container consoles: (VMID, slot) -> the PVE user it belongs to.
        # Kept in the root-only runtime directory so a service restart (a
        # package upgrade) neither logs anybody out nor hands a desktop to
        # another user.
        self._slots: dict[tuple[int, int], ContainerSlot] = {}
        self._slots_path = runtime_directory / "lxc-slots.json"
        self._load_slots()
        # A positive probe is cached per codec.  The cache contains an actual
        # initialized encoder rather than a GPU-name guess, so heterogeneous
        # nodes naturally advertise HEVC only where it can be used.
        self._auto_encoders: dict[str, DirectEncoderSelection] = {}
        # Why the automatic HEVC lane was refused, probed once like a success.
        # Why HEVC is not offered, per selection ("hevc", "hevc:auto").
        self._hevc_unavailable: dict[str, str] = {}
        self._vm_locks: dict[int, asyncio.Lock] = {}
        self._closed = False
        self._transport_reconcile_future: Future[None] | None = None
        self._thread.start()
        self._reconcile_thread = threading.Thread(
            target=self._reconcile_configured_display_buses,
            name="qsm-direct-display-reconcile",
            daemon=True,
        )
        self._reconcile_thread.start()
        self._vhost_display_thread = threading.Thread(
            target=self._watch_vhost_user_displays,
            name="qsm-direct-vhost-display",
            daemon=True,
        )
        self._vhost_display_thread.start()

    async def _wait_for_vhost_user_display(self, vmid: int, directory: Path) -> None:
        deadline = time.monotonic() + VHOST_USER_DISPLAY_WAIT_SECONDS
        while True:
            state, _seq = _vhost_user_display_state(directory)
            if state == "running":
                return
            if time.monotonic() >= deadline:
                raise DirectTerminalError(
                    f"direct-terminal VM {vmid} GPU has no display yet (state {state or 'unknown'}); "
                    "reconnect once the guest has started its desktop")
            await asyncio.sleep(0.1)

    def _watch_vhost_user_displays(self) -> None:
        """Leave a vhost-user GPU's display while QEMU stops the device.

        The backend waits in QEMU's synchronous stop for gpu-state.ack; QEMU
        cannot run its main loop meanwhile, so the worker's D-Bus connection is
        gone before QEMU refreshes the console or completes a GL update again.
        """
        while not self._reconcile_stop.wait(VHOST_USER_DISPLAY_POLL_SECONDS):
            for key, transport in tuple(self._transports.items()):
                directory = transport.gpu_state_dir
                if directory is None:
                    continue
                state, seq = _vhost_user_display_state(directory)
                if state != "stopping" or seq == transport.gpu_acked_seq:
                    continue
                transport.gpu_acked_seq = seq
                restart = transport.worker_arguments is not None
                transport.display_paused = restart
                try:
                    os.killpg(transport.worker.pid, signal.SIGKILL)
                    transport.worker.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                if restart:
                    transport.input.replace_receiver()
                try:
                    _write_vhost_user_display_file(directory, "gpu-state.ack", f"seq={seq}\n")
                    (directory / "gpu-state.client").unlink(missing_ok=True)
                except OSError as error:
                    print(f"qsm-direct-terminal: vhost-user GPU handshake failed vmid={transport.vmid}: {error}",
                          file=sys.stderr, flush=True)
                if self._closed:
                    continue
                if restart:
                    print(f"qsm-direct-terminal: pausing VM media transport vmid={transport.vmid}: "
                          f"QEMU stops its vhost-user GPU (seq {seq})", file=sys.stderr, flush=True)
                    asyncio.run_coroutine_threadsafe(self._resume_vhost_user_display(key, transport), self._loop)
                else:
                    print(f"qsm-direct-terminal: retiring VM media transport vmid={transport.vmid}: "
                          f"QEMU stops its vhost-user GPU (seq {seq})", file=sys.stderr, flush=True)
                    asyncio.run_coroutine_threadsafe(self._close_vmid_sessions(key), self._loop)

    async def _resume_vhost_user_display(self, key: object, transport: DirectVmTransport) -> None:
        """Start a new media worker once the vhost-user GPU runs again; the browsers stay."""
        directory = transport.gpu_state_dir
        while not self._closed and self._transports.get(key) is transport:
            if _qemu_process_generation(self._qemu_pid_directory, transport.vmid) != transport.qemu_generation:
                return  # the transport reconcile retires it
            state, _seq = _vhost_user_display_state(directory) if directory is not None else ("", -1)
            if state == "running":
                break
            await asyncio.sleep(0.1)
        else:
            return
        pcm_ours, pcm_theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        arguments = list(transport.worker_arguments or ())
        arguments[transport.worker_pcm_index] = str(pcm_theirs.fileno())
        try:
            worker = subprocess.Popen(
                arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=None,
                env=self._child_environment(), close_fds=True, start_new_session=True,
                pass_fds=(pcm_theirs.fileno(),))
        except OSError as error:
            pcm_ours.close()
            pcm_theirs.close()
            print(f"qsm-direct-terminal: VM media transport vmid={transport.vmid} could not resume: {error}",
                  file=sys.stderr, flush=True)
            await self._close_vmid_sessions(key)
            return
        pcm_theirs.close()
        await asyncio.sleep(0.12)
        if worker.poll() is not None or self._transports.get(key) is not transport:
            pcm_ours.close()
            self._terminate_worker(worker)
            await self._close_vmid_sessions(key)
            return
        previous_pcm, transport.pcm = transport.pcm, PcmLink(pcm_ours)
        if previous_pcm is not None:
            previous_pcm.close()
        transport.worker = worker
        for session in self._sessions.values():
            if session.key == key:
                session.worker = worker
        transport.display_paused = False
        if directory is not None:
            try:
                _write_vhost_user_display_file(directory, "gpu-state.client", f"pid={os.getpid()}\n")
            except OSError:
                pass
        print(f"qsm-direct-terminal: VM media transport resumed vmid={transport.vmid} pid={worker.pid}",
              file=sys.stderr, flush=True)

    def _configured_vms(self) -> tuple[int, ...]:
        """Return VMIDs whose PVE config has our exact Display1 argument."""
        return tuple(self._configured_vm_profiles())

    def _configured_vm_profiles(self) -> dict[int, str]:
        """The managed Display1 profile of each configured VM."""
        try:
            entries = tuple(self._pve_config_directory.iterdir())
        except FileNotFoundError:
            return ()
        except OSError as error:
            raise DirectTerminalError("direct-terminal VM configuration is unavailable") from error
        result: dict[int, str] = {}
        for entry in sorted(entries, key=lambda item: item.name):
            match = _PVE_VM_CONFIG_PATTERN.fullmatch(entry.name)
            if match is None:
                continue
            vmid = int(match.group(1))
            if not _valid_vmid(vmid):
                continue
            config = _read_pve_vm_config(entry)
            profile = (_managed_display_profile(config, vmid, self._vm_runtime_directory, self._qdev_unit_directory)
                       if config is not None else None)
            if profile is not None:
                result[vmid] = profile
        return result

    def _container_policy(self, vmid: int) -> dict[str, str] | None:
        """Policy for an LXC container enabled for the QSM console, else None."""
        if not _valid_vmid(vmid):
            return None
        try:
            metadata = (self._lxc_config_directory / f"{vmid}.conf").lstat()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise DirectTerminalError("direct-terminal container configuration is unavailable") from error
        if not stat.S_ISREG(metadata.st_mode):
            return None
        return _load_container_instance(self._container_instance_directory, vmid)

    # ---------------------------------------------------------- container consoles
    def _load_slots(self) -> None:
        try:
            raw = json.loads(self._slots_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        now_wall, now = time.time(), time.monotonic()
        for entry in raw if isinstance(raw, list) else []:
            try:
                vmid, number = int(entry["vmid"]), int(entry["slot"])
                owner, generation = str(entry["owner"]), str(entry["generation"])
                grace = float(entry["grace"])
                left = entry.get("detached_wall")
            except (KeyError, TypeError, ValueError):
                continue
            if not (_valid_vmid(vmid) and 1 <= number <= 8 and _SUBJECT_PATTERN.fullmatch(owner)):
                continue
            # No Console survives a service restart: every slot now waits for
            # its owner (from when it was left, if it already was).
            detached = now - max(0.0, now_wall - float(left)) if isinstance(left, (int, float)) else now
            self._slots[(vmid, number)] = ContainerSlot(vmid, number, owner, generation, grace, detached)

    def _save_slots(self) -> None:
        now_wall, now = time.time(), time.monotonic()
        entries = [{"vmid": slot.vmid, "slot": slot.number, "owner": slot.owner,
                    "generation": slot.generation, "grace": slot.grace,
                    "detached_wall": None if slot.detached_at is None else now_wall - (now - slot.detached_at)}
                   for slot in self._slots.values()]
        temporary = self._slots_path.with_name(".lxc-slots.json.tmp")
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(entries, handle)
            os.replace(temporary, self._slots_path)
        except OSError as error:
            print(f"qsm-direct-terminal: container console state not saved: {error}", file=sys.stderr)

    def _claim_slot(self, vmid: int, subject: str, policy: dict[str, str], generation: str,
                    count: int, occupants: dict[int, str | None] | None = None) -> int:
        """The console slot for one new Console of a PVE user (vmid lock held).

        The user's own left desktop comes first (within its grace period);
        otherwise a free slot, which shows the login screen.  Another user's
        slot is never handed out, exactly as a tty in use is not.

        ``occupants`` is what the container itself says per console: the
        logged-in account, "" for a login screen, None when it cannot tell.
        A console without a known owner is handed out only when it shows its
        login screen: a desktop whose owner was lost (say, with the service
        state) is kept from everyone and logged out after the grace period.
        """
        for key in [key for key, slot in self._slots.items()
                    if slot.vmid == vmid and (slot.generation != generation or slot.number > count)]:
            del self._slots[key]  # the container restarted: nothing of that slot is left
        attached = {session.key for session in self._sessions.values()}
        own = [slot for slot in self._slots.values()
               if slot.vmid == vmid and slot.owner == subject and (vmid, slot.number) not in attached
               and not slot.releasing]
        if own:
            slot = max(own, key=lambda item: item.detached_at or 0.0)
            slot.detached_at = None
            self._save_slots()
            print(f"qsm-direct-terminal: {subject} resumes console {slot.number} of container {vmid}",
                  file=sys.stderr, flush=True)
            return slot.number
        for number in range(1, count + 1):
            if (vmid, number) not in self._slots and (vmid, number) not in attached:
                if occupants is not None:
                    account = occupants.get(number)
                    if account is None:
                        continue  # cannot tell who is there: not handed out
                    if account:
                        self._slots[(vmid, number)] = ContainerSlot(
                            vmid, number, ORPHAN_OWNER, generation,
                            float(policy["QSM_DIRECT_LXC_GRACE"]), time.monotonic())
                        self._save_slots()
                        print(f"qsm-direct-terminal: console {number} of container {vmid} has a desktop "
                              f"of {account} without a known owner; it is not handed out and is logged "
                              "out after the grace period", file=sys.stderr, flush=True)
                        continue
                self._slots[(vmid, number)] = ContainerSlot(
                    vmid, number, subject, generation, float(policy["QSM_DIRECT_LXC_GRACE"]))
                self._save_slots()
                print(f"qsm-direct-terminal: {subject} opens console {number} of container {vmid}",
                      file=sys.stderr, flush=True)
                return number
        raise ContainerConsoleBusyError(
            f"direct-terminal: all {count} consoles of container {vmid} are in use")

    async def _console_occupants(self, vmid: int, generation: str, count: int) -> dict[int, str | None]:
        """Ask the container who is on each console without a known owner."""
        init_pid = int(generation.split(":", 1)[0])
        loop = asyncio.get_running_loop()
        occupants: dict[int, str | None] = {}
        for number in range(1, count + 1):
            if (vmid, number) in self._slots:
                continue
            status = await loop.run_in_executor(
                None, _container_slot_command, init_pid, number, {"op": "status"}, 5.0)
            account = status.get("user") if isinstance(status, dict) else None
            occupants[number] = (account if isinstance(account, str) else "") if (
                isinstance(status, dict) and status.get("ok") is True and "user" in status
                and (account is None or isinstance(account, str) and bool(account))) else None
        return occupants

    def _slot_detached(self, key: object) -> None:
        slot = self._slots.get(key) if isinstance(key, tuple) else None
        if slot is None or slot.detached_at is not None:
            return
        slot.detached_at = time.monotonic()
        self._save_slots()
        if not self._closed:
            # Nobody logged in (the login screen was left): free it at once.
            asyncio.ensure_future(self._release_slot(key, only_if_idle=True), loop=self._loop)

    def _expire_container_slots(self) -> None:
        now = time.monotonic()
        for key, slot in tuple(self._slots.items()):
            if slot.detached_at is not None and not slot.releasing and now - slot.detached_at >= slot.grace:
                asyncio.ensure_future(self._release_slot(key), loop=self._loop)

    async def _release_slot(self, key: tuple[int, int], *, only_if_idle: bool = False) -> None:
        """Log a left console out, back to its login screen, and free it."""
        vmid, number = key
        async with self._vm_locks.setdefault(vmid, asyncio.Lock()):
            slot = self._slots.get(key)
            if slot is None or slot.detached_at is None or slot.releasing or \
                    any(session.key == key for session in self._sessions.values()):
                return  # resumed meanwhile (or already being released)
            slot.releasing = True
            try:
                init_pid = int(slot.generation.split(":", 1)[0])
                loop = asyncio.get_running_loop()
                if only_if_idle:
                    status = await loop.run_in_executor(
                        None, _container_slot_command, init_pid, number, {"op": "status"}, 5.0)
                    if status is None or status.get("user"):
                        return  # a desktop is logged in: it waits for its owner
                reply = await loop.run_in_executor(
                    None, _container_slot_command, init_pid, number, {"op": "reset"}, 40.0)
                if reply is None and not only_if_idle and _lxc_generation(vmid) == slot.generation:
                    print(f"qsm-direct-terminal: console {number} of container {vmid} did not confirm "
                          "the logout; retrying", file=sys.stderr, flush=True)
                    slot.detached_at = time.monotonic() - slot.grace + 30.0
                    return
                self._slots.pop(key, None)
                self._save_slots()
                print(f"qsm-direct-terminal: console {number} of container {vmid} released "
                      f"(was {slot.owner}{', logged out' if not only_if_idle else ''})",
                      file=sys.stderr, flush=True)
            finally:
                slot.releasing = False

    def _console_input_descriptors(self, vmid: int) -> dict[str, int]:
        """Descriptors of this VM's console input devices for one worker (the caller closes them).

        A device another VM's function would also take is withheld: its
        input could reach that VM.
        """
        declared = _console_input_declarations(self._qdev_unit_directory, vmid)
        self._console_inputs.reconcile_vm(vmid, declared)
        descriptors = self._console_inputs.duplicates(vmid)
        for kind in tuple(descriptors):
            conflicts = _console_input_conflicts(self._qdev_unit_directory, vmid, kind)
            if kind not in declared or conflicts:
                os.close(descriptors.pop(kind))
                if conflicts:
                    print(f"qsm-direct-terminal: VM {vmid} console {kind} not used: "
                          f"{', '.join(conflicts)} would take it too", file=sys.stderr, flush=True)
        return descriptors

    def _display_is_configured(self, vmid: int) -> bool:
        if not _valid_vmid(vmid):
            return False
        config = _read_pve_vm_config(self._pve_config_directory / f"{vmid}.conf")
        return config is not None and (_shared_display_profile(config) is not None or
                                      _managed_display_enabled(config, vmid, self._vm_runtime_directory,
                                                               self._qdev_unit_directory))

    def _start_configured_display_buses(self) -> tuple[int, ...]:
        """Create QEMU buses before the user starts a Display1-configured VM."""
        # The QSM guest channel's serial socket needs its directory before
        # QEMU starts.  A managed display's bus makes that directory below,
        # but a migrated VM's display bus belongs to qemu-server, and a panel
        # VM has no bus at all (VM 104 on A16, 2026-12-22: its clipboard
        # needs the channel, and QEMU cannot bind a socket in a directory
        # nobody made).  A channel added to a running VM sits in [PENDING]
        # until its next start, when QEMU binds the socket at once: its
        # directory is made already.
        try:
            entries = tuple(self._pve_config_directory.iterdir())
        except FileNotFoundError:
            entries = ()
        for entry in entries:
            match = _PVE_VM_CONFIG_PATTERN.fullmatch(entry.name)
            if match is None:
                continue
            vmid = int(match.group(1))
            if not _valid_vmid(vmid):
                continue
            config = _read_pve_vm_config(entry)
            if config is not None and any(_managed_guest_channel_enabled(text, vmid, self._vm_runtime_directory)
                                          for text in (config, _pending_section(config))):
                _safe_runtime_directory(self._vm_runtime_directory)
                _safe_runtime_directory(self._vm_runtime_directory / str(vmid))
        profiles = self._configured_vm_profiles()
        configured = tuple(profiles)
        # The console's own input devices exist from service start on, before
        # the guests boot, for every VM whose device functions take them.
        candidates = [vmid for vmid, profile in profiles.items() if profile in {"panel", "external"}]
        functions = _qdev_device_functions(self._qdev_unit_directory) if candidates else []
        self._console_inputs.reconcile({
            vmid: _console_input_declarations(self._qdev_unit_directory, vmid, functions) for vmid in candidates})
        for vmid, profile in profiles.items():
            if profile == "panel":
                continue  # its display device serves each console peer to peer: no bus
            try:
                policy = _load_optional_instance(
                    self._instance_directory, vmid, self._vm_runtime_directory)
            except DirectTerminalError as error:
                # One VM's bad policy must not stop the service, and with it
                # every other VM's and container's console.
                print(f"qsm-direct-terminal: VM {vmid} Display1 bus not prepared: {error}", file=sys.stderr)
                continue
            self._dbus.ensure(vmid, policy["QSM_DIRECT_QEMU_DBUS_ADDRESS"])
        return configured

    async def _reconcile_active_transports(self, configured: frozenset[int]) -> None:
        """Disconnect browser peers when their VM's Display1 owner changed.

        A live WebRTC channel cannot be transparently switched between QEMU
        processes.  Closing it is deliberate: the PVE Console retry/reload
        creates a fresh media worker, instead of exposing a stale picture and
        silently dead mouse to the user.
        """
        self._expire_container_slots()
        for key, transport in tuple(self._transports.items()):
            vmid = transport.vmid
            if transport.kind == "lxc":
                try:
                    enabled = self._container_policy(vmid) is not None
                except DirectTerminalError:
                    continue  # transient read problem: never tear down a live console for it
                if enabled and _lxc_generation(vmid) == transport.qemu_generation:
                    continue
                reason = "container console disabled" if not enabled else "container stopped or restarted"
                print(
                    f"qsm-direct-terminal: retiring container media transport vmid={vmid}: {reason}",
                    file=sys.stderr,
                    flush=True,
                )
                await self._close_vmid_sessions(key)
                continue
            generation = _qemu_process_generation(self._qemu_pid_directory, vmid)
            if transport.attached_by_pve and generation == transport.qemu_generation:
                continue  # its QEMU process still runs; its config is qemu-server's business
            if vmid in configured and generation == transport.qemu_generation:
                continue
            reason = "configuration changed" if vmid not in configured else "QEMU generation changed"
            print(
                f"qsm-direct-terminal: retiring VM media transport vmid={vmid}: {reason}",
                file=sys.stderr,
                flush=True,
            )
            await self._close_vmid_sessions(key)

    def _schedule_transport_reconcile(self, configured: tuple[int, ...]) -> None:
        if self._closed:
            return
        if self._transport_reconcile_future is not None and not self._transport_reconcile_future.done():
            return
        self._transport_reconcile_future = asyncio.run_coroutine_threadsafe(
            self._reconcile_active_transports(frozenset(configured)), self._loop)

    def _reconcile_configured_display_buses(self) -> None:
        """Pick up a saved Display setting without an operator service restart."""
        while not self._reconcile_stop.wait(PVE_CONFIG_RECONCILE_SECONDS):
            try:
                self._schedule_transport_reconcile(self._start_configured_display_buses())
            except DirectTerminalError as error:
                # A transient pmxcfs read while PVE updates a config must not
                # take down already running VMs or unrelated browser sessions.
                print(f"qsm-direct-terminal: Display1 reconcile deferred: {error}", file=sys.stderr)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    @staticmethod
    def _request_value(payload: Any, name: str, expected: type) -> Any:
        value = payload.get(name) if isinstance(payload, dict) else None
        if type(value) is not expected:
            raise DirectTerminalError("direct-terminal request is invalid")
        return value

    def _validate_request(self, payload: Any) -> tuple[int, str, str, int, int, int]:
        if not isinstance(payload, dict) or set(payload) != {
                "version", "op", "node", "vmid", "subject", "sdp", "sdp_type", "width", "height", "fps"}:
            raise DirectTerminalError("direct-terminal request is invalid")
        if (payload["version"] != PROTOCOL_VERSION or payload["op"] != PVE_OPERATION or
                type(payload["vmid"]) is not int or not _valid_vmid(payload["vmid"]) or
                not isinstance(payload["node"], str) or not _NODE_PATTERN.fullmatch(payload["node"]) or
                not isinstance(payload["subject"], str) or not _SUBJECT_PATTERN.fullmatch(payload["subject"]) or
                not isinstance(payload["sdp"], str) or not payload["sdp"].isascii() or
                not 1 <= len(payload["sdp"].encode("ascii")) <= MAX_SDP_BYTES or
                payload["sdp_type"] != "offer"):
            raise DirectTerminalError("direct-terminal request is invalid")
        if self._local_node is not None and payload["node"] != self._local_node:
            raise DirectTerminalError("direct-terminal request is not local")
        dimensions: list[int] = []
        for name, minimum, maximum in (("width", 64, 16384), ("height", 64, 16384), ("fps", 10, 240)):
            value = payload[name]
            if type(value) is not int or not minimum <= value <= maximum:
                raise DirectTerminalError("direct-terminal request is invalid")
            dimensions.append(value)
        if dimensions[0] % 2 or dimensions[1] % 2:
            raise DirectTerminalError("direct-terminal request is invalid")
        return payload["vmid"], payload["sdp"], payload["subject"], *dimensions

    @staticmethod
    def _child_environment() -> dict[str, str]:
        return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"}

    async def _create(self, vmid: int, sdp: str, width: int, height: int, fps: int,
                      subject: str = "", display_fd: int | None = None) -> dict[str, str]:
        # Do not retain a lock for an arbitrary VMID submitted by an
        # authenticated but otherwise invalid request.  Only a configured VM
        # may acquire the small, process-lifetime per-VM serialization entry.
        # (A request from qemu-server carries the display connection itself.)
        if display_fd is None and self._container_policy(vmid) is None and \
                not self._display_is_configured(vmid):
            raise DirectTerminalError("direct-terminal VM is not configured for Display1")
        lock = self._vm_locks.setdefault(vmid, asyncio.Lock())
        async with lock:
            return await self._create_locked(vmid, sdp, width, height, fps, subject, display_fd)

    async def _create_locked(self, vmid: int, sdp: str, width: int, height: int, fps: int,
                             subject: str = "", display_fd: int | None = None) -> dict[str, str]:
        self._collect_expired()
        container = None if display_fd is not None else self._container_policy(vmid)
        if display_fd is None and container is None and not self._display_is_configured(vmid):
            raise DirectTerminalError("direct-terminal VM is not configured for Display1")
        if len(self._sessions) >= MAX_SESSIONS:
            raise DirectTerminalError("direct-terminal session capacity is exhausted")
        if container is None:
            config = _read_pve_vm_config(self._pve_config_directory / f"{vmid}.conf")
            shared = config is not None and _shared_display_profile(config) is not None
            policy = _load_optional_instance(self._instance_directory, vmid, self._vm_runtime_directory,
                                            self._qemu_pid_directory if shared else None)
            if shared:
                _require_shared_bus(self._qemu_pid_directory, vmid)
            elif display_fd is None and (config is None or _managed_display_profile(
                    config, vmid, self._vm_runtime_directory, self._qdev_unit_directory) != "panel"):
                self._dbus.ensure(vmid, policy["QSM_DIRECT_QEMU_DBUS_ADDRESS"])
            current_generation = _qemu_process_generation(self._qemu_pid_directory, vmid)
        else:
            policy = container
            current_generation = _lxc_generation(vmid)
        key: object = vmid
        if container is not None and container.get("QSM_DIRECT_LXC_DISPLAY") == "slots":
            if current_generation is None:
                raise DirectTerminalError("direct-terminal container is not running")
            count = _lxc_console_count(self._lxc_runtime_config_directory, vmid)
            key = (vmid, self._claim_slot(vmid, subject, container, current_generation, count,
                                          await self._console_occupants(vmid, current_generation, count)))
        existing = self._transports.get(key)
        selection: DirectEncoderSelection | None = None
        if (existing is not None and existing.worker.poll() is None and
                existing.qemu_generation == current_generation):
            codec = existing.codec
            if not BrowserWebRtcBridge.offer_supports_codec(sdp, codec):
                raise DirectTerminalError(
                    f"direct-terminal VM is already streaming {codec.upper()} to another Console; "
                    "this browser does not support that codec")
        else:
            codec, selection = self._codec_for_offer(sdp, policy)
        if container is None:
            transport = await self._transport_for(vmid, policy, width, height, fps,
                                                  codec=codec, selection=selection, display_fd=display_fd)
        else:
            try:
                transport = await self._lxc_transport_for(vmid, policy, width, height, fps,
                                                          codec=codec, selection=selection, key=key)
            except BaseException:
                if not any(session.key == key for session in self._sessions.values()):
                    self._slot_detached(key)
                raise
        identifier = secrets.token_hex(16)
        directory = self._runtime_directory / f"vm-{vmid}" / identifier
        _safe_runtime_directory(directory.parent)
        _safe_runtime_directory(directory)

        def retire_browser_peer() -> None:
            # aiortc invokes connection-state callbacks on this manager's
            # event loop.  Schedule rather than await so a remote tab close
            # cannot re-enter RTCPeerConnection.close().  If a browser fails
            # during the small SDP-answer window the identifier is not yet in
            # _sessions; the post-answer terminal check below handles it.
            if not self._closed:
                self._loop.call_soon(self._schedule_browser_retirement, identifier)

        if transport.video_rate is None:
            transport.video_rate = AdaptiveVideoRate(
                transport.video_bitrate_kbps, transport.input.set_video_bitrate,
                enabled=transport.adaptive_video, hardware=transport.hardware)
        file_token = secrets.token_hex(16)
        bridge = BrowserWebRtcBridge(
            directory, fps=fps, expected_producer_uid=os.geteuid(), file_token=file_token,
            shared_media=transport.media, shared_input=transport.input,
            video_codec=transport.codec, video_bitrate_kbps=transport.video_bitrate_kbps,
            video_rate=transport.video_rate,
            guest_dispatch=transport.guest.dispatch if transport.guest is not None else None,
            on_microphone=transport.microphone,
            on_terminal=retire_browser_peer)
        remove_guest_listener = (transport.guest.add_clipboard_listener(bridge.notify_guest_clipboard)
                                 if transport.guest is not None else None)
        try:
            bridge.start_taps()
            answer = await bridge.answer_offer(sdp)
            if bridge.terminal:
                raise DirectTerminalError("direct-terminal browser peer ended during negotiation")
            self._sessions[identifier] = DirectSession(
                vmid=vmid, key=key, bridge=bridge, worker=transport.worker, directory=directory,
                expires_at=time.monotonic() + SESSION_IDLE_SECONDS,
                remove_guest_listener=remove_guest_listener,
                negotiation_expires_at=time.monotonic() + SESSION_NEGOTIATION_SECONDS,
                subject=subject, file_token=file_token)
            asyncio.create_task(self._watch_session(identifier))
            return answer
        except BaseException:
            if remove_guest_listener is not None:
                remove_guest_listener()
            await bridge.close()
            self._remove_directory(directory)
            if not any(session.key == key for session in self._sessions.values()):
                await self._close_transport(key)
            raise

    def _schedule_browser_retirement(self, identifier: str) -> None:
        """Release one closed browser peer and its producer if it was last."""
        if identifier in self._sessions and not self._closed:
            asyncio.create_task(self._close_session(identifier))

    def _select_encoder(self, codec: str, policy: dict[str, str], *,
                        automatic: bool = False) -> DirectEncoderSelection:
        """Resolve a verified encoder matching one negotiated browser codec.

        ``automatic``: the VM's codec policy is Automatic, so HEVC comes only
        from an encoder a browser has decoded (BROWSER_QUALIFIED_HEVC).
        """
        configured_encoder = policy.get("QSM_DIRECT_ENCODER") or "auto"
        encoder_mode = policy.get("QSM_DIRECT_ENCODER_MODE") or "auto"
        if codec not in {"h264", "hevc"}:
            raise DirectTerminalError("direct-terminal selected an invalid browser codec")
        if configured_encoder != "auto":
            matches = (configured_encoder.startswith(codec + "_") or
                       (codec == "h264" and configured_encoder == "libx264"))
            if not matches:
                raise DirectTerminalError("direct-terminal encoder and browser codec disagree")
            return DirectEncoderSelection(configured_encoder,
                                          policy.get("QSM_DIRECT_VAAPI_RENDER_NODE") or None)
        if codec == "hevc":
            if encoder_mode == "software":
                raise DirectTerminalError("direct-terminal HEVC requires a hardware encoder")
            key = "hevc:auto" if automatic else "hevc"
            cached = self._auto_encoders.get(key)
            if cached is not None:
                return cached
            unavailable = getattr(self, "_hevc_unavailable", None)
            if not isinstance(unavailable, dict):
                unavailable = self._hevc_unavailable = {}
            if key in unavailable:
                raise DirectTerminalError("direct-terminal has no usable hardware HEVC encoder")
            try:
                # HEVC deliberately has no software fallback: its automatic
                # selection promise means a working accelerator was verified.
                selection = select_hardware_hevc_encoder(browser_qualified=automatic)
            except DirectEncoderProbeError as error:
                # ``auto`` then streams H.264.  The refusal is a property of
                # this node's encoder stack, so it is decided (and named) once
                # instead of re-probing the accelerators on every Console.
                unavailable[key] = str(error)
                print(f"qsm-direct-terminal: {error}; HEVC is not offered"
                      + (" automatically" if automatic else ""), file=sys.stderr, flush=True)
                raise DirectTerminalError("direct-terminal has no usable hardware HEVC encoder") from error
            self._auto_encoders[key] = selection
            return selection
        if encoder_mode == "software":
            return DirectEncoderSelection("libx264")
        cached = self._auto_encoders.get("h264")
        if cached is not None and encoder_mode == "auto":
            return cached
        try:
            selection = (select_hardware_h264_encoder() if encoder_mode == "hardware"
                         else select_auto_h264_encoder())
        except DirectEncoderProbeError as error:
            detail = "hardware H.264 encoder" if encoder_mode == "hardware" else "H.264 encoder"
            raise DirectTerminalError(f"direct-terminal has no usable {detail}") from error
        if encoder_mode == "auto":
            self._auto_encoders["h264"] = selection
        return selection

    def _codec_for_offer(self, sdp: str, policy: dict[str, str]) -> tuple[str, DirectEncoderSelection]:
        """Choose the best mutually usable codec before spawning a worker.

        An offer is the only trustworthy statement of the current browser's
        decoder support.  ``auto`` prefers HEVC when the offer contains H.265
        and the node has a verified hardware HEVC encoder, then falls back to
        the H.264 lane.  This is qualified end to end against Chrome 151 on
        macOS with ``hevc_nvenc``: the answer must repeat the browser's own
        H265 payload type and profile/tier/level, which the bridge now does.
        A forced HEVC policy remains explicit.
        """
        preference = policy.get("QSM_DIRECT_CODEC") or "auto"
        if preference not in {"auto", "h264", "hevc"}:
            raise DirectTerminalError("direct-terminal VM has an unsupported browser codec")
        offered = BrowserWebRtcBridge.offered_video_codecs(sdp)
        if preference in {"auto", "hevc"} and "hevc" in offered:
            try:
                return "hevc", self._select_encoder("hevc", policy, automatic=preference == "auto")
            except DirectTerminalError:
                if preference == "hevc":
                    raise
        if preference == "hevc":
            raise DirectTerminalError("browser does not offer WebRTC HEVC")
        if "h264" not in offered:
            raise DirectTerminalError("browser does not offer WebRTC H.264")
        return "h264", self._select_encoder("h264", policy)

    async def _transport_for(self, vmid: int, policy: dict[str, str], width: int, height: int,
                             fps: int, *, codec: str,
                             selection: DirectEncoderSelection | None = None,
                             display_fd: int | None = None) -> DirectVmTransport:
        """Return the sole capture/encoder worker for this VM, starting it once.

        ``display_fd`` is a peer-to-peer D-Bus connection to the display that
        qemu-server attached for this Console (``vga: ...,dbus=1``, API call
        webrtcproxy); without it the worker joins the VM's package-owned bus.
        """
        generation = _qemu_process_generation(self._qemu_pid_directory, vmid)
        existing = self._transports.get(vmid)
        if existing is not None and existing.display_paused and generation == existing.qemu_generation:
            deadline = time.monotonic() + VHOST_USER_DISPLAY_WAIT_SECONDS
            while existing.display_paused and time.monotonic() < deadline and self._transports.get(vmid) is existing:
                await asyncio.sleep(0.1)
        if existing is not None and generation == existing.qemu_generation and existing.worker.poll() is None:
            if existing.codec != codec:
                raise DirectTerminalError("direct-terminal VM transport codec changed while active")
            existing.media.raise_if_failed()
            existing.input.raise_if_failed()
            return existing
        if existing is not None:
            # The old worker may still own a valid D-Bus connection, but it
            # belongs to a previous QEMU instance.  Retire every subscriber;
            # preserving one would retain a stale frame and dead input path.
            await self._close_vmid_sessions(vmid)
        if generation is None:
            raise DirectTerminalError("direct-terminal VM is not running")
        gpu_state_dir = _vhost_user_display_state_dir(self._qemu_pid_directory, vmid)
        if gpu_state_dir is not None:
            await self._wait_for_vhost_user_display(vmid, gpu_state_dir)

        directory = self._runtime_directory / f"vm-{vmid}" / "producer"
        _safe_runtime_directory(directory.parent)
        _safe_runtime_directory(directory)
        media = SharedMediaIngress(
            directory, self._loop, fps=fps, expected_producer_uid=os.geteuid())
        input_egress = UnixInputEgress(directory, expected_uid=os.geteuid())
        worker: subprocess.Popen[bytes] | None = None
        guest: QsmGuestChannel | None = None
        clipboard_ours: socket.socket | None = None
        clipboard_theirs: socket.socket | None = None
        pcm_ours, pcm_theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        panel_display: socket.socket | None = None
        console_fds: dict[str, int] = {}
        relay: ContainerAudioRelay | PulseSourceRelay | None = None
        try:
            media.start()
            input_egress.start()
            # Re-read the root-owned config immediately before spawning the
            # worker.  It is both the race-safe ownership check and the
            # profile source: CPU Display1 may expose a fixed Standard-VGA
            # scanout for which QEMU rejects SetUIInfo, while VirGL must keep
            # treating such a rejection as a real display failure.
            config = _read_pve_vm_config(self._pve_config_directory / f"{vmid}.conf")
            shared_profile = _shared_display_profile(config) if config is not None else None
            if shared_profile is not None:
                profile = shared_profile
                _require_shared_bus(self._qemu_pid_directory, vmid)
                # Recompute after the config read, rather than trusting the
                # request or an old encoder-policy file.
                policy = {**policy, "QSM_DIRECT_QEMU_DBUS_ADDRESS":
                          _shared_bus_address(self._qemu_pid_directory, vmid)}
            elif display_fd is not None:
                # qemu-server checked the VGA option; only its type matters here.
                vga = _pve_vga_option(config) if config is not None else None
                profile = "virgl" if vga is not None and vga.get("type") == "virtio-gl" else "cpu"
            else:
                profile = (_managed_display_profile(config, vmid, self._vm_runtime_directory,
                                                    self._qdev_unit_directory)
                           if config is not None else None)
            if profile is None:
                raise DirectTerminalError("direct-terminal VM Display1 configuration changed")
            # A display that drives a physical screen keeps that screen's
            # mode: the console scales its picture and never asks for a size.
            physical_display = False
            vm_args = next((line.removeprefix("args:").strip() for line in _current_section(config or "")
                            if line.startswith("args:")), "")
            if profile == "panel" and display_fd is None:
                panel = _panel_display_unit(vm_args, vmid, self._qdev_unit_directory)
                if panel is None:
                    raise DirectTerminalError("direct-terminal VM Display1 configuration changed")
                physical_display = _qdev_unit_physical_output(self._qdev_unit_directory, panel[0])
                panel_display = _connect_panel_display(panel[1])
            elif profile == "external" and display_fd is None and shared_profile is None:
                unit = _external_display_unit(vm_args, vmid, self._vm_runtime_directory, self._qdev_unit_directory)
                physical_display = unit is not None and _qdev_unit_physical_output(self._qdev_unit_directory, unit)
            # The console's own keyboard and clickpad, when the VM's device
            # functions take them (it has physical input devices of its own).
            if profile in {"panel", "external"} and display_fd is None and shared_profile is None:
                console_fds = self._console_input_descriptors(vmid)
            configured_encoder = policy.get("QSM_DIRECT_ENCODER") or "auto"
            encoder_mode = policy.get("QSM_DIRECT_ENCODER_MODE") or "auto"
            resolved = selection or self._select_encoder(codec, policy)
            encoder = resolved.encoder
            vaapi_device = resolved.vaapi_device
            # A display attached by qemu-server also carries QEMU's D-Bus
            # clipboard (qemu-vdagent + spice-vdagent in the guest): the worker
            # bridges it to this socketpair in the guest-agent protocol.
            companion = config is not None and _managed_guest_channel_enabled(
                config, vmid, self._vm_runtime_directory)
            if display_fd is not None or (shared_profile is not None and not companion):
                clipboard_ours, clipboard_theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            display_arguments = (["--dbus-fd", str(display_fd), "--clipboard-fd", str(clipboard_theirs.fileno())]
                                 if display_fd is not None and clipboard_theirs is not None
                                 else ["--dbus-fd", str(panel_display.fileno())] if panel_display is not None
                                 else ["--dbus-address", policy["QSM_DIRECT_QEMU_DBUS_ADDRESS"]])
            if shared_profile is not None and clipboard_theirs is not None:
                display_arguments += ["--clipboard-fd", str(clipboard_theirs.fileno())]
            arguments = [
                "/usr/lib/qsm-pve-direct/bin/qsm-direct-media-worker",
                *display_arguments,
                "--video-socket", f"unix:{media.video_path}",
                "--audio-socket", f"unix:{media.audio_path}",
                "--input-socket", f"unix:{input_egress.path}",
                "--pcm-fd", str(pcm_theirs.fileno()),
                "--codec", codec,
                "--encoder", encoder,
                "--fps", str(fps),
                "--video-bitrate-kbps", str(_video_bitrate_kbps(policy)),
                "--initial-size", f"{width}x{height}",
            ]
            if profile in {"cpu", "external", "panel"}:
                # The external and panel profiles are the same non-GL capture;
                # whether the device offers the guest a requested size is up
                # to its plugin.
                arguments.append("--allow-unsupported-ui-info")
            if physical_display:
                arguments.append("--fixed-display")
            sound = _vm_sound_source(policy)
            if sound is not None:
                arguments.extend(["--display-audio", "off"])
            for kind, fd in console_fds.items():
                arguments.extend([f"--console-{kind}-fd", str(fd)])
            capture_node = _capture_render_node(config or "", profile,
                managed=shared_profile is None and display_fd is None)
            if capture_node is not None:
                arguments.extend(["--capture-render-node", capture_node])
            # The probe proves a hardware encoder is usable at service start,
            # but a driver reset or a live VirGL scanout replacement can still
            # kill it after its first frames. Automatic policy may recover to
            # the package's in-process libx264; a hardware-only choice must
            # remain strict and report its failure instead.
            if (codec == "h264" and configured_encoder == "auto" and encoder_mode == "auto" and
                    encoder != "libx264"):
                arguments.extend(["--fallback-encoder", "libx264"])
            if encoder in {"h264_vaapi", "hevc_vaapi"}:
                if not vaapi_device:
                    raise DirectTerminalError("direct-terminal VA-API encoder lacks a render node")
                arguments.extend(["--vaapi-device", vaapi_device])
            # A worker on the VM's own bus can be started again with a new PCM socket.
            restart_arguments = (list(arguments) if display_fd is None and clipboard_theirs is None and
                                 panel_display is None and not console_fds else None)
            worker = subprocess.Popen(
                arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=None,
                env=self._child_environment(), close_fds=True, start_new_session=True,
                pass_fds=tuple(fd for fd in (
                    display_fd, clipboard_theirs.fileno() if clipboard_theirs is not None else None,
                    panel_display.fileno() if panel_display is not None else None,
                    *console_fds.values(), pcm_theirs.fileno()) if fd is not None),
            )
            pcm_theirs.close()
            # The worker holds its own copies of these now.
            if panel_display is not None:
                panel_display.close()
                panel_display = None
            for fd in console_fds.values():
                os.close(fd)
            console_fds = {}
            if clipboard_theirs is not None:
                clipboard_theirs.close()
            await asyncio.sleep(0.12)
            if worker.poll() is not None:
                raise DirectTerminalError(
                    f"direct-terminal media worker failed to start (exit code {worker.returncode})")
            if clipboard_ours is not None:
                guest = QsmGuestChannel(connector=_one_shot_connector(clipboard_ours))
                clipboard_ours = None  # owned by the channel now
                try:
                    guest.connect_now()
                except GuestChannelError:
                    pass
            else:
                guest = (QsmGuestChannel(self._vm_runtime_directory / str(vmid) / "qsm-agent.sock")
                         if config is not None and _managed_guest_channel_enabled(
                             config, vmid, self._vm_runtime_directory) else None)
            pcm = PcmLink(pcm_ours)
            sound_pcm = TransportPcm()
            if sound is not None and sound[0] == "socket":
                relay = ContainerAudioRelay(_unix_stream_connector(sound[1]), sound_pcm)
            elif sound is not None:
                relay = PulseSourceRelay(sound[1], sound[2], sound_pcm)
            transport = DirectVmTransport(
                vmid=vmid, worker=worker, media=media, input=input_egress, directory=directory,
                qemu_generation=generation, codec=codec, video_bitrate_kbps=_video_bitrate_kbps(policy),
                adaptive_video=encoder in {"libx264", "h264_nvenc", "hevc_nvenc",
                                           "h264_qsv", "hevc_qsv", "h264_vaapi", "hevc_vaapi",
                                           "h264_v4l2m2m", "hevc_v4l2m2m"},
                hardware=encoder != "libx264", guest=guest,
                attached_by_pve=display_fd is not None or shared_profile is not None, pcm=pcm,
                audio_relay=relay,
                microphone=(MicrophoneRoute(relay.microphone) if isinstance(relay, ContainerAudioRelay)
                            else MicrophoneRoute(lambda data: transport.pcm.send(PCM_MICROPHONE, data))),
                gpu_state_dir=gpu_state_dir, worker_arguments=restart_arguments,
                worker_pcm_index=(restart_arguments.index("--pcm-fd") + 1
                                  if restart_arguments is not None else -1))
            sound_pcm.transport = transport
            if sound is not None:
                print(f"qsm-direct-terminal: VM sound vmid={vmid} from {sound[0]}:{sound[1]}"
                      f"{'#' + sound[2] if sound[2] else ''}", file=sys.stderr, flush=True)
            if gpu_state_dir is not None:
                _, transport.gpu_acked_seq = _vhost_user_display_state(gpu_state_dir)
                _write_vhost_user_display_file(gpu_state_dir, "gpu-state.client", f"pid={os.getpid()}\n")
            self._attach_desktop_metadata(transport)
            self._transports[vmid] = transport
            print(
                f"qsm-direct-terminal: VM media transport started vmid={vmid} codec={codec} encoder={encoder} pid={worker.pid}",
                file=sys.stderr,
                flush=True,
            )
            return transport
        except BaseException:
            if relay is not None:
                relay.close()
            if guest is not None:
                guest.close()
            if worker is not None:
                self._terminate_worker(worker)
            if clipboard_ours is not None:
                clipboard_ours.close()
            if clipboard_theirs is not None:
                clipboard_theirs.close()
            pcm_ours.close()
            pcm_theirs.close()
            if panel_display is not None:
                panel_display.close()
            for fd in console_fds.values():
                os.close(fd)
            media.close()
            input_egress.close()
            self._remove_directory(directory)
            raise

    async def _lxc_transport_for(self, vmid: int, policy: dict[str, str], width: int, height: int,
                                 fps: int, *, codec: str,
                                 selection: DirectEncoderSelection | None = None,
                                 key: object = None) -> DirectVmTransport:
        """Return the sole capture/encoder worker for a container console.

        The worker runs on the host (host GPU encoder, host libraries) and
        reaches the container's headless compositor through the container's
        root, resolving that path inside the container so its symlinks cannot
        redirect it.  It drops to ``nobody`` once its sockets are connected,
        since the compositor it talks to is controlled by the container.
        """
        key = vmid if key is None else key
        slot = key[1] if isinstance(key, tuple) else None
        generation = _lxc_generation(vmid)
        existing = self._transports.get(key)
        if (existing is not None and existing.kind == "lxc" and generation == existing.qemu_generation and
                existing.worker.poll() is None):
            if existing.codec != codec:
                raise DirectTerminalError("direct-terminal container transport codec changed while active")
            existing.media.raise_if_failed()
            existing.input.raise_if_failed()
            return existing
        if existing is not None:
            await self._close_vmid_sessions(key)
        if generation is None:
            raise DirectTerminalError("direct-terminal container is not running")
        init_pid = int(generation.split(":", 1)[0])
        uid = policy["QSM_DIRECT_LXC_UID"]
        display_directory = (f"run/qsm-display-{slot}" if slot is not None
                             else f"run/user/{uid}/qsm-outer")

        directory = self._runtime_directory / f"vm-{vmid}" / (f"producer-{slot}" if slot is not None else "producer")
        _safe_runtime_directory(directory.parent)
        _safe_runtime_directory(directory)
        media = SharedMediaIngress(
            directory, self._loop, fps=fps, expected_producer_uid=os.geteuid())
        input_egress = UnixInputEgress(directory, expected_uid=os.geteuid())
        worker: subprocess.Popen[bytes] | None = None
        guest: QsmGuestChannel | None = None
        pcm_ours, pcm_theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            media.start()
            input_egress.start()
            configured_encoder = policy.get("QSM_DIRECT_ENCODER") or "auto"
            encoder_mode = policy.get("QSM_DIRECT_ENCODER_MODE") or "auto"
            resolved = selection or self._select_encoder(codec, policy)
            encoder = resolved.encoder
            arguments = [
                "/usr/lib/qsm-pve-direct/bin/qsm-direct-media-worker",
                "--wlroots-root", f"/proc/{init_pid}/root",
                "--wlroots-dir", display_directory,
                "--drop-privileges", "nobody",
                "--video-socket", f"unix:{media.video_path}",
                "--audio-socket", f"unix:{media.audio_path}",
                "--input-socket", f"unix:{input_egress.path}",
                "--pcm-fd", str(pcm_theirs.fileno()),
                "--codec", codec,
                "--encoder", encoder,
                "--fps", str(fps),
                "--video-bitrate-kbps", str(_video_bitrate_kbps(policy)),
                "--initial-size", f"{width}x{height}",
            ]
            if (codec == "h264" and configured_encoder == "auto" and encoder_mode == "auto" and
                    encoder != "libx264"):
                arguments.extend(["--fallback-encoder", "libx264"])
            if encoder in {"h264_vaapi", "hevc_vaapi"}:
                if not resolved.vaapi_device:
                    raise DirectTerminalError("direct-terminal VA-API encoder lacks a render node")
                arguments.extend(["--vaapi-device", resolved.vaapi_device])
            worker = subprocess.Popen(
                arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=None,
                env=self._child_environment(), close_fds=True, start_new_session=True,
                pass_fds=(pcm_theirs.fileno(),),
            )
            pcm_theirs.close()
            await asyncio.sleep(0.25)
            if worker.poll() is not None:
                raise DirectTerminalError(
                    "direct-terminal container display is not available "
                    f"(worker exit code {worker.returncode}; is the container session running?)")
            if slot is not None:
                # Native SDDM may have selected another keymap. The new virtual
                # keyboard uploads its initial US map while starting; restore
                # the seat's current map before exposing browser input.
                loop = asyncio.get_running_loop()
                status = await loop.run_in_executor(
                    None, _container_slot_command, init_pid, slot, {"op": "status"}, 5.0)
                if isinstance(status, dict) and status.get("keyboard_sync") is True:
                    synced = await loop.run_in_executor(
                        None, _container_slot_command, init_pid, slot, {"op": "input_ready"}, 8.0)
                    if not isinstance(synced, dict) or synced.get("ok") is not True:
                        raise DirectTerminalError("direct-terminal native keyboard is not ready")
            guest = (QsmGuestChannel(connector=_container_clipboard_connector(init_pid, slot), keep_connected=True)
                     if slot is not None else None)
            pcm = PcmLink(pcm_ours)
            relay = (ContainerAudioRelay(_container_clipboard_connector(init_pid, slot, "audio.sock"), pcm)
                     if slot is not None else None)
            transport = DirectVmTransport(
                vmid=vmid, worker=worker, media=media, input=input_egress, directory=directory,
                qemu_generation=generation, codec=codec, video_bitrate_kbps=_video_bitrate_kbps(policy),
                adaptive_video=encoder in {"libx264", "h264_nvenc", "hevc_nvenc",
                                           "h264_qsv", "hevc_qsv", "h264_vaapi", "hevc_vaapi",
                                           "h264_v4l2m2m", "hevc_v4l2m2m"},
                hardware=encoder != "libx264", guest=guest, kind="lxc", pcm=pcm,
                audio_relay=relay,
                microphone=MicrophoneRoute(relay.microphone) if relay is not None else None,
                file_connector=_container_clipboard_connector(init_pid, slot, "files.sock") if slot is not None else None)
            self._attach_desktop_metadata(transport)
            self._transports[key] = transport
            print(
                f"qsm-direct-terminal: container media transport started vmid={vmid} "
                f"console={slot if slot is not None else '-'} codec={codec} "
                f"encoder={encoder} pid={worker.pid}",
                file=sys.stderr,
                flush=True,
            )
            return transport
        except BaseException:
            if guest is not None:
                guest.close()
            if worker is not None:
                self._terminate_worker(worker)
            pcm_ours.close()
            pcm_theirs.close()
            media.close()
            input_egress.close()
            self._remove_directory(directory)
            raise

    @staticmethod
    def _attach_desktop_metadata(transport: DirectVmTransport) -> None:
        if transport.guest is not None:
            priority = DesktopPriority()
            transport.remove_desktop_listener = transport.guest.add_desktop_listener(
                lambda state: transport.input.set_desktop_hint(priority.update(state)))

    @staticmethod
    def _terminate_worker(worker: subprocess.Popen[bytes]) -> None:
        if worker.poll() is not None:
            return
        try:
            os.killpg(worker.pid, signal.SIGTERM)
            worker.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except OSError:
                pass

    @staticmethod
    def _remove_directory(directory: Path) -> None:
        # The directory is service-created beneath a root-only runtime parent.
        # Only known sockets/files are removed; never recurse through a path
        # supplied by PVE or the browser.
        try:
            for entry in directory.iterdir():
                metadata = entry.lstat()
                if stat.S_ISSOCK(metadata.st_mode) or stat.S_ISREG(metadata.st_mode):
                    entry.unlink()
            directory.rmdir()
        except (FileNotFoundError, OSError):
            pass

    async def _close_session(self, identifier: str) -> None:
        session = self._sessions.pop(identifier, None)
        if session is None:
            return
        if session.files is not None:
            await asyncio.get_running_loop().run_in_executor(None, session.files.close)
        await session.bridge.close()
        if session.remove_guest_listener is not None:
            session.remove_guest_listener()
        self._remove_directory(session.directory)
        if not any(other.key == session.key for other in self._sessions.values()):
            await self._close_transport(session.key)

    async def _close_transport(self, key: object) -> None:
        # The last Console of a container console left (closed, failed or
        # retired): its slot starts waiting for the owner to come back.
        self._slot_detached(key)
        transport = self._transports.pop(key, None)
        if transport is None:
            return
        if transport.remove_desktop_listener is not None:
            transport.remove_desktop_listener()
        self._terminate_worker(transport.worker)
        if transport.gpu_state_dir is not None and not any(
                other.gpu_state_dir == transport.gpu_state_dir for other in self._transports.values()):
            try:
                (transport.gpu_state_dir / "gpu-state.client").unlink(missing_ok=True)
            except OSError:
                pass
        transport.media.close()
        transport.input.close()
        if transport.guest is not None:
            transport.guest.close()
        if transport.audio_relay is not None:
            transport.audio_relay.close()
        if transport.pcm is not None:
            transport.pcm.close()
        self._remove_directory(transport.directory)

    async def _close_vmid_sessions(self, key: object) -> None:
        """Retire all subscribers after their shared VM transport has ended."""
        identifiers = tuple(
            identifier for identifier, session in self._sessions.items()
            if session.key == key)
        for identifier in identifiers:
            session = self._sessions.pop(identifier, None)
            if session is not None:
                if session.remove_guest_listener is not None:
                    session.remove_guest_listener()
                if session.files is not None:
                    await asyncio.get_running_loop().run_in_executor(None, session.files.close)
                await session.bridge.close()
                self._remove_directory(session.directory)
        await self._close_transport(key)

    async def _watch_session(self, identifier: str) -> None:
        while not self._closed:
            session = self._sessions.get(identifier)
            if session is None:
                return
            exit_code = self._session_worker_exit(session)
            if exit_code is not None:
                print(
                    f"qsm-direct-terminal: VM media transport ended vmid={session.vmid} "
                    f"exit_code={exit_code}",
                    file=sys.stderr,
                    flush=True,
                )
                await self._close_vmid_sessions(session.key)
                return
            now = time.monotonic()
            if session.bridge.connection_state == "connected":
                # SESSION_IDLE_SECONDS is an idle lease, not a lifetime: a
                # browser whose WebRTC peer is still connected is not idle.
                # Without this refresh every Console closed exactly ten
                # minutes after it opened and reported the VM as stopped.
                # The lease now runs from the last moment the peer was
                # connected, which still reclaims a browser that vanished
                # without an ICE failure.
                session.expires_at = now + SESSION_IDLE_SECONDS
            elif session.expires_at <= now:
                await self._close_session(identifier)
                return
            if (session.negotiation_expires_at and
                    session.bridge.connection_state != "connected" and
                    session.negotiation_expires_at <= now):
                print(
                    f"qsm-direct-terminal: WebRTC negotiation timed out vmid={session.vmid}",
                    file=sys.stderr,
                    flush=True,
                )
                await self._close_session(identifier)
                return
            await asyncio.sleep(SESSION_WATCH_SECONDS)

    def _session_worker_exit(self, session: DirectSession) -> int | None:
        """The exit code of the session's media worker; None while it runs or is being replaced."""
        transport = self._transports.get(session.key)
        if transport is not None and transport.kind == "vm":
            if transport.display_paused:
                return None
            return transport.worker.poll()
        return session.worker.poll()

    def _collect_expired(self) -> None:
        now = time.monotonic()
        for identifier, session in tuple(self._sessions.items()):
            if self._session_worker_exit(session) is not None:
                asyncio.create_task(self._close_vmid_sessions(session.key))
            elif session.expires_at <= now:
                asyncio.create_task(self._close_session(identifier))

    def answer(self, payload: Any) -> dict[str, str]:
        vmid, sdp, subject, width, height, fps = self._validate_request(payload)
        if self._closed:
            raise DirectTerminalError("direct-terminal is stopped")
        future: Future[dict[str, str]] = asyncio.run_coroutine_threadsafe(
            self._create(vmid, sdp, width, height, fps, subject), self._loop)
        try:
            return future.result(timeout=REQUEST_TIMEOUT_SECONDS)
        except BridgeError as error:
            future.cancel()
            # The PVE API intentionally returns only a generic failure to the
            # browser.  Preserve this bounded, locally generated bridge
            # reason for the root-only service journal: otherwise an absent
            # H.264/Opus offer is indistinguishable from ICE gathering or a
            # local producer failure and every operator sees the same useless
            # "Could not create" dialog.
            raise DirectTerminalError(
                f"direct-terminal WebRTC negotiation failed: {error}") from error
        except (TimeoutError, OSError, asyncio.TimeoutError) as error:
            future.cancel()
            # As above, this is emitted only to the root-owned journal. Keep
            # the browser response generic, but retain the exception class
            # and errno (where applicable) so an operator can distinguish a
            # local UDP/ICE bind problem from a signalling timeout without
            # logging SDP, an address from the offer, or PVE credentials.
            suffix = type(error).__name__
            if isinstance(error, OSError) and error.errno is not None:
                suffix += f" errno={error.errno}"
            raise DirectTerminalError(
                f"direct-terminal WebRTC negotiation failed: {suffix}") from error

    def answer_files(self, payload: Any) -> dict[str, str]:
        """Start the file session of one open console (docs/FILE_MANAGER.md).

        The answer holds the one-time token with which the browser connects to it.

        The signal service has checked the privileges behind ``rights``. The
        token came over that console's own control channel, so it names one
        console exactly, also in a container with several. This runs on a
        request thread: a file session must not hold the media loop.
        """
        if (not isinstance(payload, dict) or
                set(payload) != {"version", "op", "node", "vmid", "subject", "rights", "token"} or
                payload["version"] != PROTOCOL_VERSION or payload["op"] != FILES_OPERATION or
                payload["rights"] not in ("r", "rw") or
                not isinstance(payload["node"], str) or not _NODE_PATTERN.fullmatch(payload["node"]) or
                (self._local_node is not None and payload["node"] != self._local_node) or
                not _valid_vmid(payload["vmid"]) or
                not isinstance(payload["subject"], str) or not _SUBJECT_PATTERN.fullmatch(payload["subject"]) or
                not isinstance(payload["token"], str) or not _FILE_TOKEN_PATTERN.fullmatch(payload["token"])):
            raise DirectTerminalError("direct-terminal file request is invalid")
        if self._closed:
            raise DirectTerminalError("direct-terminal is stopped")
        vmid, subject, token = payload["vmid"], payload["subject"], payload["token"]

        abandoned = threading.Event()

        async def find() -> tuple[DirectSession, DirectVmTransport, FileSession | None]:
            if abandoned.is_set():
                raise DirectTerminalError("direct-terminal file request came too late")
            for session in self._sessions.values():
                if (session.vmid == vmid and session.subject == subject and
                        secrets.compare_digest(session.file_token, token)):
                    transport = self._transports.get(session.key)
                    if transport is not None:
                        # One at a time per console, or a burst of requests is a burst of processes.
                        if session.files_starting:
                            raise DirectTerminalError("direct-terminal file session is already starting")
                        session.files_starting = True
                        previous, session.files = session.files, None
                        return session, transport, previous
            raise DirectTerminalError("direct-terminal file request names no open console")

        finding = asyncio.run_coroutine_threadsafe(find(), self._loop)
        try:
            session, transport, previous = finding.result(timeout=5)
        except concurrent.futures.TimeoutError as error:
            # A stalled media loop runs this later, and nobody would then finish what it starts.
            abandoned.set()
            if not finding.done():
                raise DirectTerminalError("direct-terminal is busy") from error
            session, transport, previous = finding.result()
        files: FileSession | None = None
        try:
            if previous is not None:
                previous.close()
            if transport.file_connector is not None:
                link = QsmGuestChannel(connector=transport.file_connector, files=True)
            elif transport.guest is not None:
                link = transport.guest
            else:
                raise DirectTerminalError("direct-terminal guest has no agent channel")
            if not self._file_slots.acquire(blocking=False):
                if transport.file_connector is not None:
                    link.close()
                raise DirectTerminalError("direct-terminal file session capacity is exhausted")
            files = FileSession(link, payload["rights"], owns_link=transport.file_connector is not None,
                                on_end=self._file_slots.release)
            files.start()
            with self._file_tokens_lock:
                self._file_tokens[files.token] = files

            def forget_token(token: str = files.token) -> None:
                with self._file_tokens_lock:
                    self._file_tokens.pop(token, None)
            files.add_end_listener(forget_token)

            async def attach() -> None:
                if not any(value is session for value in self._sessions.values()):
                    raise DirectTerminalError("direct-terminal console ended during file negotiation")
                session.files = files
            asyncio.run_coroutine_threadsafe(attach(), self._loop).result(timeout=5)
        except BaseException as error:
            if files is not None:
                files.close()
            if isinstance(error, FileSessionError):
                raise DirectTerminalError(str(error)) from error
            raise
        finally:
            session.files_starting = False
        print(f"qsm-direct-terminal: {subject} opened files of guest {vmid} rights={payload['rights']}",
              file=sys.stderr, flush=True)
        return {"type": "files", "socket": files.token}

    def attach_files(self, payload: Any) -> socket.socket:
        """The peer's network side, for the one who presents the token from answer_files."""
        token = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not _FILE_TOKEN_PATTERN.fullmatch(token):
            raise DirectTerminalError("direct-terminal file attach is invalid")
        with self._file_tokens_lock:
            files = self._file_tokens.pop(token, None)
        network = files.take_network() if files is not None else None
        if network is None:
            raise DirectTerminalError("direct-terminal file attach names no session")
        return network

    def answer_webrtc(self, request: Any, display_fd: int | None = None) -> dict[str, str]:
        """Answer a PVE-authorized offer on the shared bus (protocol v2).

        The request comes from the webrtcproxy API call, which already
        authenticated the PVE user, checked VM.Console and attached the fd to
        the VM's display. Version 2 has no descriptor: the root-owned config
        and VMID select the existing qemu-server bus. Version 1 accepts the
        original p2p descriptor for compatibility with older installations.
        """
        if not isinstance(request, dict) or request.get("version") not in (1, 2) or \
                set(request) - {"kind"} != {"version", "vmid", "user", "offer"}:
            raise DirectTerminalError("direct-terminal webrtc request is invalid")
        kind = request.get("kind", "qemu")
        if kind not in ("qemu", "lxc") or (request["version"] == 1 and "kind" in request):
            raise DirectTerminalError("direct-terminal webrtc request is invalid")
        if (request["version"] == 1) != (display_fd is not None):
            raise DirectTerminalError("direct-terminal webrtc transport is invalid")
        vmid, user, offer = request["vmid"], request["user"], request["offer"]
        if (type(vmid) is not int or not _valid_vmid(vmid) or not isinstance(user, str) or
                not _SUBJECT_PATTERN.fullmatch(user) or not isinstance(offer, dict) or
                set(offer) - {"sdp", "width", "height", "fps"} or not isinstance(offer.get("sdp"), str) or
                not offer["sdp"].isascii() or not 1 <= len(offer["sdp"]) <= MAX_SDP_BYTES):
            raise DirectTerminalError("direct-terminal webrtc request is invalid")
        width, height, fps = (offer.get("width", 1920), offer.get("height", 1080), offer.get("fps", 60))
        for value, minimum, maximum in ((width, 64, 16384), (height, 64, 16384), (fps, 10, 240)):
            if type(value) is not int or not minimum <= value <= maximum:
                raise DirectTerminalError("direct-terminal webrtc request is invalid")
        width, height = width - width % 2, height - height % 2
        if kind == "lxc":
            if self._container_policy(vmid) is None:
                raise DirectTerminalError("container is not configured for a graphical console")
        elif request["version"] == 2:
            config = _read_pve_vm_config(self._pve_config_directory / f"{vmid}.conf")
            if config is None or _shared_display_profile(config) is None:
                raise DirectTerminalError("VM is not configured for the shared D-Bus display")
            _require_shared_bus(self._qemu_pid_directory, vmid)
        if self._closed:
            raise DirectTerminalError("direct-terminal is stopped")
        future: Future[dict[str, str]] = asyncio.run_coroutine_threadsafe(
            self._create(vmid, offer["sdp"], width, height, fps, user, display_fd), self._loop)
        try:
            return future.result(timeout=REQUEST_TIMEOUT_SECONDS)
        except BridgeError as error:
            future.cancel()
            raise DirectTerminalError(f"direct-terminal WebRTC negotiation failed: {error}") from error
        except (TimeoutError, OSError, asyncio.TimeoutError) as error:
            future.cancel()
            raise DirectTerminalError(
                f"direct-terminal WebRTC negotiation failed: {type(error).__name__}") from error

    def webrtc_settings(self, request: Any) -> dict[str, Any]:
        """Codec policy on the root-only API service socket.

        The PVE API checks VM.Console for reads and VM.Config.Options for
        writes. No ticket or browser-selected file path reaches this service.
        """
        if (not isinstance(request, dict) or set(request) - {"kind"} != {"version", "vmid", "user", "settings"}
                or request.get("version") != 2 or not _valid_vmid(request.get("vmid"))
                or not isinstance(request.get("user"), str)
                or not _SUBJECT_PATTERN.fullmatch(request["user"])):
            raise DirectTerminalError("invalid WebRTC settings request")
        kind = request.get("kind", "qemu")
        if kind not in ("qemu", "lxc"):
            raise DirectTerminalError("invalid WebRTC settings request")
        if kind == "lxc":
            if self._container_policy(request["vmid"]) is None:
                raise DirectTerminalError("container is not configured for a graphical console")
        else:
            config = _read_pve_vm_config(self._pve_config_directory / f"{request['vmid']}.conf")
            if config is None or _shared_display_profile(config) is None:
                raise DirectTerminalError("VM is not configured for the shared D-Bus display")
        try:
            from signal_service.qsm_direct_signal import ContainerPolicyStore, VmPolicyStore, SignalError
        except ModuleNotFoundError:
            from extensions.signal.qsm_direct_signal import ContainerPolicyStore, VmPolicyStore, SignalError
        store = (ContainerPolicyStore(self._container_instance_directory) if kind == "lxc"
                 else VmPolicyStore(self._instance_directory))
        settings = request["settings"]
        try:
            if settings is None:
                return store.read(request["vmid"])
            if not isinstance(settings, dict) or set(settings) not in ({"codec", "encoder"}, {"codec", "encoder", "bitrate"}):
                raise DirectTerminalError("invalid WebRTC settings")
            return store.write(request["vmid"], settings["codec"], settings["encoder"], settings.get("bitrate"))
        except (SignalError, TypeError) as error:
            raise DirectTerminalError("invalid or unavailable WebRTC settings") from error

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._reconcile_stop.set()
        self._reconcile_thread.join(timeout=2)
        async def close_all() -> None:
            for identifier in tuple(self._sessions):
                await self._close_session(identifier)
            for vmid in tuple(self._transports):
                await self._close_transport(vmid)
        future = asyncio.run_coroutine_threadsafe(close_all(), self._loop)
        try:
            future.result(timeout=5)
        except (TimeoutError, RuntimeError):
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2)
        if not self._loop.is_running():
            self._loop.close()
        self._dbus.close()
        self._console_inputs.close()


def _read_line(connection: socket.socket) -> bytes:
    payload = bytearray()
    while b"\n" not in payload:
        block = connection.recv(min(65536, MAX_REQUEST_BYTES + 1 - len(payload)))
        if not block:
            break
        payload.extend(block)
        if len(payload) > MAX_REQUEST_BYTES:
            raise DirectTerminalError("direct-terminal request is invalid")
    if not payload or payload.count(b"\n") != 1 or not payload.endswith(b"\n"):
        raise DirectTerminalError("direct-terminal request is invalid")
    return bytes(payload[:-1])


def _require_root_peer(connection: socket.socket) -> None:
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
    except (AttributeError, OSError, struct.error) as error:
        raise DirectTerminalError("direct-terminal peer is invalid") from error
    if uid != 0:
        raise DirectTerminalError("direct-terminal peer is invalid")


class PveRequestHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, PveRequestServer)
        response: dict[str, Any] = {"ok": False}
        try:
            self.request.settimeout(REQUEST_TIMEOUT_SECONDS)
            _require_root_peer(self.request)
            payload = json.loads(_read_line(self.request).decode("utf-8"))
            if isinstance(payload, dict) and payload.get("op") == FILES_ATTACH_OPERATION:
                network = server.sessions.attach_files(payload)
                try:
                    socket.send_fds(self.request, [b'{"ok":true}\n'], [network.fileno()])
                finally:
                    network.close()
                return
            if isinstance(payload, dict) and payload.get("op") == FILES_OPERATION:
                answer = server.sessions.answer_files(payload)
                if set(answer) != {"type", "socket"} or answer["type"] != "files" or not isinstance(answer["socket"], str):
                    raise DirectTerminalError("direct-terminal response is invalid")
            else:
                answer = server.sessions.answer(payload)
                if set(answer) != {"type", "sdp"} or answer["type"] != "answer" or not isinstance(answer["sdp"], str):
                    raise DirectTerminalError("direct-terminal response is invalid")
            response = {"ok": True, "result": answer}
        except ContainerConsoleBusyError as error:
            # The one refusal a user can act on: every console of the
            # container is in use (like its ttys in the terminal console).
            response = {"ok": False, "reason": "busy"}
            print(f"qsm-direct-terminal: request rejected: {error}", file=sys.stderr)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, DirectTerminalError, BridgeError) as error:
            # All public responses stay deliberately generic.  The journal is
            # the operator-only diagnostic channel and the caught errors are
            # generated locally; no browser SDP or PVE authorization value is
            # interpolated here.
            print(f"qsm-direct-terminal: request rejected: {error}", file=sys.stderr)
        try:
            self.request.sendall(json.dumps(response, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n")
        except OSError:
            pass


class WebRtcRequestHandler(socketserver.BaseRequestHandler):
    """A root-only JSON offer; legacy protocol v1 also carries a display fd."""

    def handle(self) -> None:
        server = self.server
        assert isinstance(server, WebRtcRequestServer)
        response: dict[str, Any] = {"ok": False, "error": "the console could not be started"}
        descriptors: list[int] = []
        try:
            self.request.settimeout(REQUEST_TIMEOUT_SECONDS)
            _require_root_peer(self.request)
            payload = bytearray()
            while b"\n" not in payload and len(payload) <= MAX_SDP_BYTES + 4096:
                block, fds, _flags, _address = socket.recv_fds(self.request, 65536, 1)
                descriptors.extend(fds)
                if not block:
                    break
                payload.extend(block)
            if b"\n" not in payload or len(descriptors) > 1 or _flags & socket.MSG_CTRUNC:
                raise DirectTerminalError("direct-terminal webrtc request is incomplete")
            request = json.loads(bytes(payload).split(b"\n", 1)[0].decode("utf-8"))
            if isinstance(request, dict) and "settings" in request:
                if descriptors:
                    raise DirectTerminalError("settings request cannot carry a descriptor")
                response = {"ok": True, "data": server.sessions.webrtc_settings(request)}
            else:
                answer = server.sessions.answer_webrtc(request, descriptors[0] if descriptors else None)
                response = {"ok": True, "answer": {"type": answer["type"], "sdp": answer["sdp"]}}
        except ContainerConsoleBusyError as error:
            response = {"ok": False, "error": "all consoles are in use"}
            print(f"qsm-direct-terminal: webrtc request rejected: {error}", file=sys.stderr)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, DirectTerminalError,
                BridgeError) as error:
            print(f"qsm-direct-terminal: webrtc request rejected: {error}", file=sys.stderr)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        try:
            self.request.sendall(json.dumps(response, separators=(",", ":")).encode("ascii") + b"\n")
        except OSError:
            pass


class WebRtcRequestServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The node's WebRTC console service socket used by qemu-server.

    qemu-server (API call webrtcproxy) connects as root to
    /run/webrtc-console/offer.sock and passes a D-Bus peer-to-peer connection
    to the VM's display with the browser's offer; it refuses a socket not
    owned by root, and this server accepts only root peers.
    """

    daemon_threads = True

    def __init__(self, path: Path, sessions: DirectSessionManager) -> None:
        path.parent.mkdir(mode=0o755, exist_ok=True)
        metadata = path.parent.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise DirectTerminalError("direct-terminal webrtc socket directory is unsafe")
        try:
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
        except FileNotFoundError:
            pass
        self._path = path
        self.sessions = sessions
        old_umask = os.umask(0o077)
        try:
            super().__init__(str(path), WebRtcRequestHandler)
        finally:
            os.umask(old_umask)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            try:
                if stat.S_ISSOCK(self._path.lstat().st_mode):
                    self._path.unlink()
            except OSError:
                pass


class PveRequestServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, path: Path, sessions: DirectSessionManager) -> None:
        if not path.is_absolute() or len(os.fsencode(path)) >= 104 or path.parent == path:
            raise DirectTerminalError("direct-terminal socket is invalid")
        parent = path.parent
        try:
            metadata = parent.lstat()
        except OSError as error:
            raise DirectTerminalError("direct-terminal socket directory is unavailable") from error
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o022 or
                (os.geteuid() == 0 and metadata.st_uid != 0)):
            raise DirectTerminalError("direct-terminal socket directory is unsafe")
        try:
            metadata = path.lstat()
            if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_mode & 0o077:
                raise DirectTerminalError("direct-terminal socket is unsafe")
            path.unlink()
        except FileNotFoundError:
            pass
        self._path = path
        self.sessions = sessions
        old_umask = os.umask(0o077)
        try:
            super().__init__(str(path), PveRequestHandler)
            os.chmod(path, 0o600)
        finally:
            os.umask(old_umask)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            try:
                if stat.S_ISSOCK(self._path.lstat().st_mode):
                    self._path.unlink()
            except OSError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance-directory", type=Path, default=Path("/etc/qsm-pve-direct/instances.d"))
    parser.add_argument("--runtime-directory", type=Path, default=Path("/run/qsm-pve-direct-terminal/sessions"))
    parser.add_argument("--vm-runtime-directory", type=Path, default=Path("/run/qsm-pve-direct"))
    parser.add_argument("--pve-config-directory", type=Path, default=Path("/etc/pve/qemu-server"))
    parser.add_argument("--qemu-pid-directory", type=Path, default=Path("/run/qemu-server"))
    parser.add_argument("--container-instance-directory", type=Path,
                        default=Path("/etc/qsm-pve-direct/containers.d"))
    parser.add_argument("--pve-socket", type=Path, default=Path("/run/qsm-pve-direct-terminal/pve-webrtc.sock"))
    parser.add_argument("--webrtc-socket", type=Path, default=Path("/run/webrtc-console/offer.sock"),
                        help="socket for qemu-server's webrtcproxy (D-Bus display fd passing)")
    parser.add_argument("--local-node")
    arguments = parser.parse_args()
    if arguments.local_node is not None and not _NODE_PATTERN.fullmatch(arguments.local_node):
        raise SystemExit("qsm-direct-terminal: invalid local node")
    _safe_runtime_directory(arguments.runtime_directory)
    sessions = DirectSessionManager(instance_directory=arguments.instance_directory,
                                    runtime_directory=arguments.runtime_directory,
                                    vm_runtime_directory=arguments.vm_runtime_directory,
                                    pve_config_directory=arguments.pve_config_directory,
                                    local_node=arguments.local_node,
                                    qemu_pid_directory=arguments.qemu_pid_directory,
                                    container_instance_directory=arguments.container_instance_directory)
    server: PveRequestServer | None = None
    webrtc_server: WebRtcRequestServer | None = None
    try:
        server = PveRequestServer(arguments.pve_socket, sessions)
        if arguments.webrtc_socket is not None:
            webrtc_server = WebRtcRequestServer(arguments.webrtc_socket, sessions)
            threading.Thread(target=webrtc_server.serve_forever, kwargs={"poll_interval": 0.25},
                             name="qsm-direct-webrtc-requests", daemon=True).start()
        print(f"QSM_DIRECT_TERMINAL_READY socket={arguments.pve_socket}", flush=True)
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    except DirectTerminalError as error:
        print(f"qsm-direct-terminal: {error}", file=sys.stderr)
        return 1
    finally:
        if webrtc_server is not None:
            webrtc_server.shutdown()
            webrtc_server.server_close()
        if server is not None:
            server.server_close()
        sessions.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
