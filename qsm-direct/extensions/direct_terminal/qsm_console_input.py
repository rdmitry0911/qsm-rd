"""The console's own keyboard and clickpad for a VM with physical input devices.

A VM whose display drives the node's screen usually has the node's keyboard
and touchpad as well, given to the guest by device functions of its own
(v-aux keyboard and trackpad for macOS, whose QEMU USB devices macOS on
arm64 does not use).  The console does not inject into those devices: it
gets devices of its own, which the VM's device layer gives to the guest as
one more keyboard and one more trackpad.

The devices are uinput ones named ``qsm-console-<VMID>-keyboard`` and
``qsm-console-<VMID>-trackpad``.  This service creates them for every VM
that has a device function bound to them by name and keeps them while it
runs, so a guest finds them at boot as it finds a built-in keyboard (a
trackpad's surface, for one, is read only when the guest's driver starts).
The media worker of a console gets descriptors of them and writes the
browser's input there (see the worker's ``console_input_device.hpp``).
"""

from __future__ import annotations

import errno
import fcntl
import os
import struct
import sys
import threading
from pathlib import Path
from typing import Callable

UINPUT_PATH = Path("/dev/uinput")
CONSOLE_INPUT_KINDS = ("keyboard", "trackpad")

# linux/uinput.h and linux/input-event-codes.h (asm-generic ioctl encoding,
# the same on amd64 and arm64).
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503      # _IOW('U', 3, struct uinput_setup): 92 bytes
UI_ABS_SETUP = 0x401C5504      # _IOW('U', 4, struct uinput_abs_setup): 28 bytes
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_ABSBIT = 0x40045567
UI_SET_PROPBIT = 0x4004556E

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
BTN_LEFT, BTN_TOOL_FINGER, BTN_TOUCH, BTN_TOOL_DOUBLETAP = 0x110, 0x145, 0x14A, 0x14D
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID = 0x2F, 0x35, 0x36, 0x39
INPUT_PROP_POINTER, INPUT_PROP_BUTTONPAD = 0x00, 0x02
BUS_VIRTUAL = 0x06
VENDOR_QSM = 0x5153  # "QS"

# The clickpad's surface: the worker's TrackpadGestures::Config defaults
# (ELAN0686, 31 units per millimetre).  Two slots: one finger points, two
# make a secondary click or a scroll.
TRACKPAD_WIDTH = 3528
TRACKPAD_HEIGHT = 2006
TRACKPAD_RESOLUTION = 31
TRACKPAD_SLOTS = 2

Ioctl = Callable[[int, int, object], object]


def console_input_name(vmid: int, kind: str) -> str:
    if kind not in CONSOLE_INPUT_KINDS:
        raise ValueError(f"unknown console input device {kind!r}")
    return f"qsm-console-{vmid}-{kind}"


def _setup(name: str, product: int) -> bytes:
    encoded = name.encode("ascii")
    if len(encoded) >= 80:
        raise ValueError("uinput device name is too long")
    return struct.pack("=HHHH80sI", BUS_VIRTUAL, VENDOR_QSM, product, 1, encoded, 0)


def _abs(code: int, minimum: int, maximum: int, resolution: int = 0) -> bytes:
    return struct.pack("=Hxxiiiiii", code, 0, minimum, maximum, 0, 0, resolution)


def create_console_input(vmid: int, kind: str, *, path: Path = UINPUT_PATH,
                         ioctl: Ioctl = fcntl.ioctl, opener: Callable[[str, int], int] = os.open) -> int:
    """Create one console input device; returns its uinput descriptor (the device lives while it is open)."""
    name = console_input_name(vmid, kind)
    fd = opener(str(path), os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if kind == "keyboard":
            ioctl(fd, UI_SET_EVBIT, EV_KEY)
            # Every Linux key code the worker's QEMU key table can produce.
            for code in range(1, 256):
                ioctl(fd, UI_SET_KEYBIT, code)
            ioctl(fd, UI_DEV_SETUP, _setup(name, 1))
        else:
            ioctl(fd, UI_SET_EVBIT, EV_KEY)
            ioctl(fd, UI_SET_EVBIT, EV_ABS)
            for code in (BTN_LEFT, BTN_TOOL_FINGER, BTN_TOUCH, BTN_TOOL_DOUBLETAP):
                ioctl(fd, UI_SET_KEYBIT, code)
            for code in (ABS_X, ABS_Y, ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID):
                ioctl(fd, UI_SET_ABSBIT, code)
            ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_POINTER)
            ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_BUTTONPAD)
            ioctl(fd, UI_DEV_SETUP, _setup(name, 2))
            for code, maximum, resolution in ((ABS_X, TRACKPAD_WIDTH - 1, TRACKPAD_RESOLUTION),
                                              (ABS_Y, TRACKPAD_HEIGHT - 1, TRACKPAD_RESOLUTION),
                                              (ABS_MT_POSITION_X, TRACKPAD_WIDTH - 1, TRACKPAD_RESOLUTION),
                                              (ABS_MT_POSITION_Y, TRACKPAD_HEIGHT - 1, TRACKPAD_RESOLUTION),
                                              (ABS_MT_SLOT, TRACKPAD_SLOTS - 1, 0),
                                              (ABS_MT_TRACKING_ID, 0xFFFF, 0)):
                ioctl(fd, UI_ABS_SETUP, _abs(code, 0, maximum, resolution))
        ioctl(fd, UI_DEV_CREATE, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


class ConsoleInputRegistry:
    """The console input devices of this node, by (VMID, kind); kept until no longer declared."""

    def __init__(self, *, create: Callable[[int, str], int] = create_console_input,
                 close: Callable[[int], None] = os.close) -> None:
        self._create = create
        self._close = close
        self._devices: dict[tuple[int, str], int] = {}
        self._failed: set[tuple[int, str]] = set()
        self._lock = threading.Lock()

    def reconcile(self, wanted: dict[int, set[str]]) -> None:
        """Create the declared devices that are missing; remove the ones no longer declared."""
        keys = {(vmid, kind) for vmid, kinds in wanted.items() for kind in kinds}
        with self._lock:
            for key in tuple(self._devices):
                if key not in keys:
                    fd = self._devices.pop(key)
                    try:
                        self._close(fd)
                    except OSError:
                        pass
                    print(f"qsm-direct-terminal: console {key[1]} of VM {key[0]} removed (no longer declared)",
                          file=sys.stderr, flush=True)
            self._failed &= keys
            for key in sorted(keys - set(self._devices)):
                try:
                    self._devices[key] = self._create(*key)
                except OSError as error:
                    if key not in self._failed:
                        self._failed.add(key)
                        reason = ("no uinput on this node" if error.errno in (errno.ENOENT, errno.ENODEV)
                                  else os.strerror(error.errno or 0))
                        print(f"qsm-direct-terminal: console {key[1]} of VM {key[0]} not created: {reason}",
                              file=sys.stderr, flush=True)
                    continue
                self._failed.discard(key)
                print(f"qsm-direct-terminal: console {key[1]} of VM {key[0]} created "
                      f"({console_input_name(*key)})", file=sys.stderr, flush=True)

    def reconcile_vm(self, vmid: int, kinds: set[str]) -> None:
        """reconcile() for one VM, leaving the other VMs' devices as they are."""
        with self._lock:
            wanted: dict[int, set[str]] = {}
            for owner, kind in self._devices:
                if owner != vmid:
                    wanted.setdefault(owner, set()).add(kind)
        wanted[vmid] = set(kinds)
        self.reconcile(wanted)

    def duplicates(self, vmid: int) -> dict[str, int]:
        """New descriptors of this VM's devices for one worker; the caller closes them."""
        result: dict[str, int] = {}
        with self._lock:
            for (owner, kind), fd in self._devices.items():
                if owner == vmid:
                    result[kind] = os.dup(fd)
        return result

    def close(self) -> None:
        with self._lock:
            for fd in self._devices.values():
                try:
                    self._close(fd)
                except OSError:
                    pass
            self._devices.clear()
