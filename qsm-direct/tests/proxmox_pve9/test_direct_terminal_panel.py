#!/usr/bin/env python3
"""The panel profile: a qdev-host display that drives the node's screen, and the console's own input devices."""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from extensions.direct_terminal import qsm_console_input as console_input  # noqa: E402
from extensions.direct_terminal.qsm_direct_encoder_probe import DirectEncoderSelection  # noqa: E402
from extensions.direct_terminal.qsm_direct_terminal import (  # noqa: E402
    DirectSessionManager, _console_input_conflicts, _console_input_declarations, _managed_display_profile,
    _managed_guest_channel_enabled, _panel_display_unit, _plugin_arguments, _qdev_unit_physical_output,
)

TERMINAL = "extensions.direct_terminal.qsm_direct_terminal"

# VM 104 on the A16 laptop (2026-12-19): macOS on arm64 virt, its GPU a
# qdev-host vfio-user device that serves Display1 peer to peer and scans out
# on the laptop's panel; tp0, the touchpad function, is another vfio-user
# device; the keyboard function sits on the TB bus (-readconfig).
VM104_ARGS = (
    "-readconfig /var/lib/qdev-host/tb/104.cfg -device '{\"driver\":\"vfio-user-pci\",\"id\":\"gpu0r\",\"bus\":"
    "\"pcie.0\",\"addr\":\"0x2\",\"rombar\":0,\"x-msg-timeout\":60000,\"socket\":{\"type\":\"unix\",\"path\":"
    "\"/run/qdev-host/104-gpu0r/vfio.sock\"}}' -machine highmem=on,highmem-ecam=off,highmem-mmio=off,gic-version=3,"
    "msi=gicv2m -cpu host,sve=off,kvm-psci-version=1.1 -drive if=none,id=osxpve-esp,format=raw,"
    "file=/var/lib/vz/images/104/vm-104-esp.raw -device virtio-blk-pci,drive=osxpve-esp,bootindex=0,"
    "disable-legacy=on,bus=pcie.0,addr=0x3 -global virtio-net-pci.ctrl_vq=off "
    "-device qemu-xhci,id=osxpve-xhci,bus=pcie.0,addr=0x5 -device usb-kbd,bus=osxpve-xhci.0 "
    "-device usb-tablet,bus=osxpve-xhci.0 -device '{\"driver\":\"vfio-user-pci\",\"id\":\"tp0\",\"bus\":\"pcie.0\","
    "\"addr\":\"0x6\",\"rombar\":0,\"x-msg-timeout\":60000,\"socket\":{\"type\":\"unix\",\"path\":"
    "\"/run/qdev-host/104-tp0/vfio.sock\"}}' -readconfig /var/lib/qdev-host/mem/104.cfg "
    "-machine memory-backend=qdev-mem -qmp unix:/run/qdev-host/power-relay-104.qmp,server=on,wait=off")
GPU_UNIT = ("QDEV_ARGS=--plugin /opt/uniq-vgpu/qdev/plugins/uniq-vgpu.so --socket /run/qdev-host/{vmid}-gpu0r/vfio.sock "
            "--control /run/qdev-host/{vmid}-gpu0r/control.sock --dump-dir /var/lib/qdev-host "
            "--vm-name VM{vmid}-gpu0r --plugin-args device-id=0xeeee,xres=2880,yres=1800,display-ppi=212 "
            "--display-p2p {p2p}{kms}\n"
            "VK_ICD_FILENAMES=\"/usr/share/vulkan/icd.d/freedreno_icd.json\"\n")
KMS = " --kms /dev/dri/by-path/platform-ae01000.display-controller-card:eDP-1 --kms-standby"


def function_unit(directory: Path, vmid: int, device: str, plugin: str, arguments: str) -> None:
    (directory / f"{vmid}-{device}.env").write_text(
        f"QDEV_ARGS=--plugin /usr/lib/qdev-host/plugins/{plugin}.so --socket /run/qdev-host/{vmid}-{device}/vfio.sock "
        f"--control /run/qdev-host/{vmid}-{device}/control.sock --vm-name VM{vmid}-{device} "
        f"--plugin-args {arguments}\n")


class PanelProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="qsm-panel.")
        self.units = Path(self.temporary.name)
        self.gpu(104)
        function_unit(self.units, 104, "tp0", "v-aux", "backend=trackpad")
        function_unit(self.units, 104, "kb0", "v-aux-keyboard",
                      "backend=keyboard,dev=/dev/input/by-path/platform-88c000.i2c-event-kbd,grab=1,light=auto")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def gpu(self, vmid: int, *, p2p: str | None = None, kms: str = KMS) -> None:
        (self.units / f"{vmid}-gpu0r.env").write_text(GPU_UNIT.format(
            vmid=vmid, p2p=p2p or f"/run/qdev-host/{vmid}-gpu0r/display.sock", kms=kms))

    def profile(self, args: str = VM104_ARGS, vga: str = "none") -> str | None:
        return _managed_display_profile(f"vga: {vga}\nargs: {args}\n", 104, Path("/run/qsm-pve-direct"), self.units)

    def test_vm_104_is_the_panel_profile(self) -> None:
        self.assertEqual(self.profile(), "panel")
        self.assertEqual(self.profile(vga="type=none"), "panel")
        self.assertEqual(_panel_display_unit(VM104_ARGS, 104, self.units),
                         ("104-gpu0r", Path("/run/qdev-host/104-gpu0r/display.sock")))
        self.assertTrue(_qdev_unit_physical_output(self.units, "104-gpu0r"))

    def test_a_display_without_kms_is_not_a_physical_screen(self) -> None:
        self.gpu(104, kms="")
        self.assertEqual(self.profile(), "panel")
        self.assertFalse(_qdev_unit_physical_output(self.units, "104-gpu0r"))

    def test_the_panel_profile_refuses_what_it_does_not_own(self) -> None:
        self.assertIsNone(self.profile(vga="std"), "a PVE adapter is a display of its own")
        self.assertIsNone(self.profile(VM104_ARGS + " -display dbus,p2p=yes"), "a QEMU display")
        self.assertIsNone(self.profile(VM104_ARGS + " -device virtio-gpu-pci"), "a display adapter")
        self.gpu(104, p2p="/run/qdev-host/104-other/display.sock")
        self.assertIsNone(self.profile(), "a socket outside the device's own directory")
        self.gpu(104, p2p="/tmp/display.sock")
        self.assertIsNone(self.profile())
        self.gpu(104)
        (self.units / "104-gpu1r.env").write_text(GPU_UNIT.format(
            vmid=104, p2p="/run/qdev-host/104-gpu1r/display.sock", kms="").replace("gpu0r", "gpu1r"))
        second = ("-device '{\"driver\":\"vfio-user-pci\",\"id\":\"gpu1r\",\"socket\":{\"type\":\"unix\","
                  "\"path\":\"/run/qdev-host/104-gpu1r/vfio.sock\"}}'")
        self.assertIsNone(self.profile(f"{VM104_ARGS} {second}"), "two peer-to-peer displays")

    def test_a_device_on_the_vm_bus_makes_it_the_external_profile(self) -> None:
        (self.units / "104-gpu0r.env").write_text(GPU_UNIT.format(
            vmid=104, p2p="/run/qdev-host/104-gpu0r/display.sock",
            kms=" --display-bus unix:path=/run/qsm-pve-direct/104/qemu-display1.bus"))
        self.assertEqual(self.profile(), "external")
        self.assertIsNone(_panel_display_unit(VM104_ARGS, 104, self.units))

    def test_the_guest_channel_controller_may_name_its_pci_place(self) -> None:
        # VM 101 on A16, 2026-12-22: QEMU creates key=value devices before JSON
        # ones, so the unplaced controller took slot 2 before the GPU (JSON,
        # addr 0x2) asked for it, and the VM did not start.
        def enabled(serial: str) -> bool:
            args = (f"{VM104_ARGS} -chardev socket,id=qsm-direct-agent,path=/run/qsm-pve-direct/104/qsm-agent.sock,"
                    f"server=on,wait=off {serial} "
                    "-device virtserialport,chardev=qsm-direct-agent,name=org.qsm.direct.agent")
            return _managed_guest_channel_enabled(f"vga: none\nargs: {args}\n", 104, Path("/run/qsm-pve-direct"))
        self.assertTrue(enabled("-device virtio-serial-pci,id=qsm-direct-serial"))
        self.assertTrue(enabled("-device virtio-serial-pci,id=qsm-direct-serial,bus=pcie.0,addr=0x8"))
        self.assertTrue(enabled("-device virtio-serial-pci,id=qsm-direct-serial,bus=pci.1,addr=0x1f"))
        for foreign in ("-device virtio-serial-pci,id=qsm-direct-serial,addr=0x8",
                        "-device virtio-serial-pci,id=qsm-direct-serial,bus=pcie.0,addr=8",
                        "-device virtio-serial-pci,id=qsm-direct-serial,bus=pcie.0,addr=0x8,max_ports=2",
                        "-device virtio-serial-pci,id=qsm-direct-serial,bus=pcie.0,addr=0x123"):
            self.assertFalse(enabled(foreign), foreign)

    def test_plugin_arguments_keep_a_device_list(self) -> None:
        self.assertEqual(_plugin_arguments("backend=keyboard,dev=/dev/input/event3,/dev/input/event4,grab=1"),
                         {"backend": "keyboard", "dev": "/dev/input/event3,/dev/input/event4", "grab": "1"})

    def test_console_devices_are_declared_by_a_function_that_takes_them_by_name(self) -> None:
        self.assertEqual(_console_input_declarations(self.units, 104), set())
        function_unit(self.units, 104, "kb1", "v-aux-keyboard",
                      "backend=keyboard,match=qsm-console-104-keyboard,grab=1,active=always,light=none")
        function_unit(self.units, 104, "tp1", "v-aux", "backend=trackpad,match=qsm-console-104-trackpad,grab=1,"
                      "active=always")
        self.assertEqual(_console_input_declarations(self.units, 104), {"keyboard", "trackpad"})
        self.assertEqual(_console_input_declarations(self.units, 105), set(), "another VM's names")
        function_unit(self.units, 104, "tp1", "v-aux", "backend=trackpad,match=qsm-console-104-trackpad,active=always")
        self.assertEqual(_console_input_declarations(self.units, 104), {"keyboard"},
                         "without grab=1 the node would see the console's input too")
        function_unit(self.units, 104, "kb1", "v-aux-keyboard",
                      "backend=keyboard,dev=/dev/input/event9,match=qsm-console-104-keyboard,grab=1")
        self.assertEqual(_console_input_declarations(self.units, 104), set())

    def test_another_vms_function_that_would_take_the_console_device_is_a_conflict(self) -> None:
        self.assertEqual(_console_input_conflicts(self.units, 104, "keyboard"), [])
        function_unit(self.units, 102, "kb0", "v-aux-keyboard", "backend=keyboard,match=v-aux-vkb,grab=1")
        function_unit(self.units, 102, "tp0", "v-aux", "backend=trackpad,grab=1")
        self.assertEqual(_console_input_conflicts(self.units, 104, "keyboard"), [])
        self.assertEqual(_console_input_conflicts(self.units, 104, "trackpad"), [],
                         "a trackpad function takes the first touchpad, the node's own")
        function_unit(self.units, 103, "kb0", "v-aux-keyboard", "backend=keyboard,grab=1")
        self.assertEqual(_console_input_conflicts(self.units, 104, "keyboard"), ["103-kb0"],
                         "a keyboard function without dev= and match= takes every keyboard")
        function_unit(self.units, 103, "tp0", "v-aux", "backend=trackpad,match=qsm-console")
        self.assertEqual(_console_input_conflicts(self.units, 104, "trackpad"), ["103-tp0"])


class ConsoleInputDeviceTests(unittest.TestCase):
    def test_devices_are_created_as_v_aux_reads_them(self) -> None:
        calls: list[tuple[int, object]] = []

        def ioctl(fd: int, request: int, argument: object) -> int:
            calls.append((request, argument))
            return 0

        read_end, write_end = os.pipe()
        os.close(read_end)
        fd = console_input.create_console_input(104, "trackpad", ioctl=ioctl, opener=lambda *_: write_end)
        self.assertEqual(fd, write_end)
        os.close(fd)
        requests = [request for request, _ in calls]
        self.assertEqual(requests[-1], console_input.UI_DEV_CREATE)
        setup = next(argument for request, argument in calls if request == console_input.UI_DEV_SETUP)
        self.assertEqual(len(setup), 92)
        self.assertEqual(setup[8:8 + len(b"qsm-console-104-trackpad")], b"qsm-console-104-trackpad")
        absolute = {struct.unpack("=H", argument[:2])[0]: struct.unpack("=Hxxiiiiii", argument)
                    for request, argument in calls if request == console_input.UI_ABS_SETUP}
        self.assertTrue(all(len(struct.pack("=Hxxiiiiii", *value)) == 28 for value in absolute.values()))
        self.assertEqual(absolute[console_input.ABS_MT_POSITION_X][3], console_input.TRACKPAD_WIDTH - 1)
        self.assertEqual(absolute[console_input.ABS_MT_POSITION_X][6], console_input.TRACKPAD_RESOLUTION)
        self.assertEqual(absolute[console_input.ABS_MT_SLOT][3], 1)
        props = {argument for request, argument in calls if request == console_input.UI_SET_PROPBIT}
        self.assertEqual(props, {console_input.INPUT_PROP_POINTER, console_input.INPUT_PROP_BUTTONPAD},
                         "v-aux takes a pointer with multitouch slots that is not a touchscreen")
        # Every requirement v-aux's keyboard detection has (A, Z, Space, Enter).
        calls.clear()
        read_end, write_end = os.pipe()
        os.close(read_end)
        os.close(console_input.create_console_input(104, "keyboard", ioctl=ioctl, opener=lambda *_: write_end))
        keys = {argument for request, argument in calls if request == console_input.UI_SET_KEYBIT}
        self.assertTrue({30, 44, 57, 28} <= keys)

    def test_a_failed_creation_closes_its_descriptor(self) -> None:
        read_end, write_end = os.pipe()
        os.close(read_end)

        def ioctl(fd: int, request: int, argument: object) -> int:
            if request == console_input.UI_DEV_CREATE:
                raise OSError(22, "Invalid argument")
            return 0

        with self.assertRaises(OSError):
            console_input.create_console_input(104, "keyboard", ioctl=ioctl, opener=lambda *_: write_end)
        with self.assertRaises(OSError):
            os.fstat(write_end)

    def test_the_registry_keeps_declared_devices_and_hands_out_copies(self) -> None:
        created: list[tuple[int, str]] = []
        closed: list[int] = []

        def create(vmid: int, kind: str) -> int:
            created.append((vmid, kind))
            return os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)

        def close(fd: int) -> None:
            closed.append(fd)
            os.close(fd)

        registry = console_input.ConsoleInputRegistry(create=create, close=close)
        registry.reconcile({104: {"keyboard", "trackpad"}, 101: set()})
        registry.reconcile({104: {"keyboard", "trackpad"}})
        self.assertEqual(sorted(created), [(104, "keyboard"), (104, "trackpad")], "created once, kept")
        copies = registry.duplicates(104)
        self.assertEqual(set(copies), {"keyboard", "trackpad"})
        for fd in copies.values():
            os.close(fd)
        registry.reconcile_vm(104, {"keyboard"})
        self.assertEqual(len(closed), 1)
        registry.reconcile_vm(105, {"keyboard"})
        copies = registry.duplicates(104)
        self.assertEqual(set(copies), {"keyboard"}, "another VM's reconcile leaves 104's devices")
        for fd in copies.values():
            os.close(fd)
        registry.close()
        self.assertEqual(len(closed), 3)

    def test_a_node_without_uinput_reports_it_once(self) -> None:
        attempts: list[int] = []

        def create(vmid: int, kind: str) -> int:
            attempts.append(vmid)
            raise OSError(2, "No such file or directory")

        registry = console_input.ConsoleInputRegistry(create=create)
        with patch("sys.stderr") as stderr:
            registry.reconcile({104: {"keyboard"}})
            registry.reconcile({104: {"keyboard"}})
        self.assertEqual(len(attempts), 2, "tried again on the next reconcile")
        self.assertEqual(sum("not created" in str(call) for call in stderr.write.call_args_list), 1)
        self.assertEqual(registry.duplicates(104), {})


class PanelTransportTests(unittest.TestCase):
    """The worker of a panel VM: the display connection, a fixed size, the console's devices."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="qsm-panel-transport.")
        self.root = Path(self.temporary.name)
        self.config = self.root / "config"
        self.units = self.root / "units"
        for directory in (self.config, self.units, self.root / "policy"):
            directory.mkdir(mode=0o700)
        (self.config / "104.conf").write_text(f"vga: none\nargs: {VM104_ARGS}\n")
        (self.units / "104-gpu0r.env").write_text(GPU_UNIT.format(
            vmid=104, p2p="/run/qdev-host/104-gpu0r/display.sock", kms=KMS))
        function_unit(self.units, 104, "kb1", "v-aux-keyboard",
                      "backend=keyboard,match=qsm-console-104-keyboard,grab=1,active=always,light=none")
        function_unit(self.units, 104, "tp1", "v-aux", "backend=trackpad,match=qsm-console-104-trackpad,grab=1,"
                      "active=always")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_the_worker_gets_the_display_a_fixed_size_and_the_console_devices(self) -> None:
        created: list[int] = []

        def create(vmid: int, kind: str) -> int:
            fd = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
            created.append(fd)
            return fd

        peers: list[socket.socket] = []

        def connect(path: Path) -> socket.socket:
            self.assertEqual(path, Path("/run/qdev-host/104-gpu0r/display.sock"))
            ours, theirs = socket.socketpair()
            peers.append(theirs)
            return ours

        class LaunchCaptured(RuntimeError):
            pass

        with patch(f"{TERMINAL}.ConsoleInputRegistry",
                   lambda: console_input.ConsoleInputRegistry(create=create)), \
                patch(f"{TERMINAL}.DbusManager.ensure", side_effect=AssertionError("a panel VM has no bus")):
            manager = DirectSessionManager(
                runtime_directory=self.root / "runtime", instance_directory=self.root / "policy",
                vm_runtime_directory=self.root / "legacy", pve_config_directory=self.config,
                qemu_pid_directory=self.root / "pid", local_node="test", qdev_unit_directory=self.units)
            try:
                self.assertEqual(len(created), 2, "the devices exist from service start")
                with warnings.catch_warnings(record=True) as resources, \
                        patch(f"{TERMINAL}._qemu_process_generation", return_value="104:owned"), \
                        patch(f"{TERMINAL}._connect_panel_display", side_effect=connect), \
                        patch(f"{TERMINAL}.subprocess.Popen", side_effect=LaunchCaptured) as spawn:
                    warnings.simplefilter("always", ResourceWarning)
                    future = asyncio.run_coroutine_threadsafe(manager._transport_for(
                        104, {}, 1440, 900, 60, codec="h264", selection=DirectEncoderSelection("libx264")),
                        manager._loop)
                    with self.assertRaises(LaunchCaptured):
                        future.result(timeout=3)
                    arguments = spawn.call_args.args[0]
                    passed = spawn.call_args.kwargs["pass_fds"]
                    self.assertIn("--fixed-display", arguments)
                    self.assertIn("--allow-unsupported-ui-info", arguments)
                    self.assertNotIn("--dbus-address", arguments)
                    self.assertNotIn("--clipboard-fd", arguments, "the device's display has no clipboard")
                    for option in ("--dbus-fd", "--console-keyboard-fd", "--console-trackpad-fd"):
                        self.assertIn(int(arguments[arguments.index(option) + 1]), passed)
                    self.assertEqual(manager._transports, {})
                self.assertEqual([str(w.message) for w in resources if issubclass(w.category, ResourceWarning)], [])
                self.assertEqual(peers[0].recv(1), b"", "the display connection was closed after the failure")
            finally:
                manager.close()
                for peer in peers:
                    peer.close()

    def test_the_guest_channel_gets_its_directory_without_a_bus(self) -> None:
        # VM 104, 2026-12-22: the clipboard needs QSM's guest channel, whose
        # serial socket QEMU binds at start in the VM's runtime directory.
        # A panel VM has no bus, so nothing else makes that directory.
        channel = (f"-chardev socket,id=qsm-direct-agent,path={self.root}/legacy/104/qsm-agent.sock,server=on,"
                   "wait=off -device virtio-serial-pci,id=qsm-direct-serial,bus=pcie.0,addr=0x8 "
                   "-device virtserialport,chardev=qsm-direct-agent,name=org.qsm.direct.agent")
        config = f"vga: none\nargs: {VM104_ARGS} {channel}\n"
        self.assertEqual(_managed_display_profile(config, 104, self.root / "legacy", self.units), "panel",
                         "the channel is no display")
        # Added to the running VM: PVE keeps it in [PENDING] until the next
        # start, and QEMU binds the socket at that start.
        (self.config / "104.conf").write_text(
            f"vga: none\nargs: {VM104_ARGS}\n\n[PENDING]\nargs: {VM104_ARGS} {channel}\n")
        with patch(f"{TERMINAL}.ConsoleInputRegistry",
                   lambda: console_input.ConsoleInputRegistry(create=lambda vmid, kind: os.open(
                       os.devnull, os.O_WRONLY | os.O_CLOEXEC))), \
                patch(f"{TERMINAL}.DbusManager.ensure", side_effect=AssertionError("a panel VM has no bus")):
            manager = DirectSessionManager(
                runtime_directory=self.root / "runtime", instance_directory=self.root / "policy",
                vm_runtime_directory=self.root / "legacy", pve_config_directory=self.config,
                qemu_pid_directory=self.root / "pid", local_node="test", qdev_unit_directory=self.units)
            try:
                self.assertEqual((self.root / "legacy/104").stat().st_mode & 0o777, 0o700)
                self.assertEqual(list((self.root / "legacy/104").iterdir()), [])
            finally:
                manager.close()


if __name__ == "__main__":
    unittest.main()
