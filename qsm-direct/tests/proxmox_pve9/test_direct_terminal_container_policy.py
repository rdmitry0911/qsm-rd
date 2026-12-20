#!/usr/bin/env python3
"""Container console policy: /etc/qsm-pve-direct/containers.d/<vmid>.conf."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_LIBRARY = os.environ.get("QSM_DIRECT_PACKAGE_LIBRARY")
IMPORT_ROOT = Path(PACKAGE_LIBRARY) if PACKAGE_LIBRARY else PROJECT_ROOT
if str(IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(IMPORT_ROOT))

if PACKAGE_LIBRARY:
    from direct_terminal.qsm_direct_terminal import (ContainerConsoleBusyError, _lxc_console_count, DirectSession,
                                                     DirectSessionManager, DirectTerminalError,
                                                     _load_container_instance)
else:
    from extensions.direct_terminal.qsm_direct_terminal import (ContainerConsoleBusyError, _lxc_console_count,
                                                                DirectSession, DirectSessionManager,
                                                                DirectTerminalError, _load_container_instance)


class ContainerPolicyTests(unittest.TestCase):
    def load(self, text: str) -> dict[str, str] | None:
        with tempfile.TemporaryDirectory(prefix="qsm-ct-policy.") as directory:
            path = Path(directory) / "105.conf"
            path.write_text(text)
            path.chmod(0o600)
            return _load_container_instance(Path(directory), 105)

    def test_absent_policy_disables_the_container(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-ct-policy.") as directory:
            self.assertIsNone(_load_container_instance(Path(directory), 105))

    def test_display_mode_defaults_to_the_per_user_display(self) -> None:
        policy = self.load("QSM_DIRECT_LXC_UID=1000\n")
        self.assertEqual(policy["QSM_DIRECT_LXC_DISPLAY"], "user")

    def test_console_slots_like_ttys(self) -> None:
        policy = self.load("QSM_DIRECT_LXC_DISPLAY=slots\nQSM_DIRECT_LXC_SLOTS=2\nQSM_DIRECT_LXC_GRACE=300\n")
        self.assertEqual((policy["QSM_DIRECT_LXC_DISPLAY"], policy["QSM_DIRECT_LXC_SLOTS"],
                          policy["QSM_DIRECT_LXC_GRACE"]), ("slots", "2", "300"))

    def test_video_bitrate_is_bounded_and_retained(self) -> None:
        self.assertEqual(self.load("QSM_DIRECT_BITRATE_KBPS=20000\n")["QSM_DIRECT_BITRATE_KBPS"], "20000")
        for value in ("499", "100001", "unlimited", "1.5", "-500", "true"):
            with self.assertRaises(DirectTerminalError):
                self.load("QSM_DIRECT_BITRATE_KBPS=" + value + "\n")

    def test_explicit_vaapi_selection_retains_its_render_node(self) -> None:
        policy = self.load("QSM_DIRECT_ENCODER=h264_vaapi\n"
                           "QSM_DIRECT_VAAPI_RENDER_NODE=/dev/dri/renderD129\n")
        manager = DirectSessionManager.__new__(DirectSessionManager)
        selection = manager._select_encoder("h264", policy)
        self.assertEqual((selection.encoder, selection.vaapi_device),
                         ("h264_vaapi", "/dev/dri/renderD129"))

    def test_a_refused_hevc_lane_is_probed_once_and_named(self) -> None:
        terminal = sys.modules[DirectSessionManager.__module__]
        probe_error = terminal.DirectEncoderProbeError
        calls: list[int] = []

        def refuse(**_kwargs: object) -> object:
            calls.append(1)
            raise probe_error("no direct HEVC encoder initialized (hevc_vaapi@/dev/dri/renderD128: "
                              "stream geometry 1466x686, not 1410x686)")

        manager = DirectSessionManager.__new__(DirectSessionManager)
        manager._auto_encoders = {}
        original = terminal.select_hardware_hevc_encoder
        terminal.select_hardware_hevc_encoder = refuse
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr):
                for _ in range(3):
                    with self.assertRaises(DirectTerminalError):
                        manager._select_encoder("hevc", {})
        finally:
            terminal.select_hardware_hevc_encoder = original
        self.assertEqual(len(calls), 1)
        self.assertEqual(stderr.getvalue().count("stream geometry 1466x686"), 1)

    def test_render_node_rejects_other_paths_and_traversal(self) -> None:
        for value in ("", "/dev/dri/card0", "/etc/shadow", "/dev/dri/renderD128/../card0",
                      "renderD128", "/dev/dri/renderD128 extra"):
            with self.assertRaises(DirectTerminalError, msg=value):
                self.load("QSM_DIRECT_VAAPI_RENDER_NODE=" + value + "\n")

    def test_display_mode_is_an_enum_not_a_path(self) -> None:
        for line in ("QSM_DIRECT_LXC_DISPLAY=../../etc", "QSM_DIRECT_LXC_DISPLAY=run/qsm-display",
                     "QSM_DIRECT_LXC_DISPLAY=system", "QSM_DIRECT_LXC_DISPLAY=",
                     "QSM_DIRECT_LXC_SLOTS=0", "QSM_DIRECT_LXC_SLOTS=9", "QSM_DIRECT_LXC_GRACE=-1",
                     "QSM_DIRECT_LXC_GRACE=86401"):
            with self.assertRaises(DirectTerminalError, msg=line):
                self.load(line + "\n")


class ContainerSlotTests(unittest.TestCase):
    """A container console per PVE Console, like the ttys of the terminal console."""

    POLICY = {"QSM_DIRECT_LXC_GRACE": "300"}

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="qsm-ct-slots.")
        manager = DirectSessionManager.__new__(DirectSessionManager)
        manager._slots = {}
        manager._sessions = {}
        manager._closed = True
        manager._slots_path = Path(self.directory.name) / "lxc-slots.json"
        self.manager = manager

    def tearDown(self) -> None:
        self.directory.cleanup()

    def attach(self, key: tuple[int, int]) -> None:
        self.manager._sessions[f"s{len(self.manager._sessions)}"] = DirectSession(
            vmid=key[0], key=key, bridge=None, worker=None, directory=Path("/nonexistent"), expires_at=0.0)

    def claim(self, subject: str, generation: str = "100:1") -> int:
        return self.manager._claim_slot(105, subject, self.POLICY, generation, 2)

    def test_another_user_never_gets_a_console_in_use(self) -> None:
        alice = self.claim("alice@pve")
        self.attach((105, alice))
        bob = self.claim("bob@pve")
        self.attach((105, bob))
        self.assertNotEqual(alice, bob)
        with self.assertRaises(ContainerConsoleBusyError):
            self.claim("carol@pve")

    def test_a_closed_console_waits_for_its_own_user_only(self) -> None:
        alice = self.claim("alice@pve")
        bob = self.claim("bob@pve")
        self.attach((105, bob))
        self.manager._slots[(105, alice)].detached_at = 1.0  # alice closed her tab
        with self.assertRaises(ContainerConsoleBusyError):
            self.claim("carol@pve")  # alice's desktop is not handed to carol
        self.assertEqual(self.claim("alice@pve"), alice)  # alice comes back to it
        self.assertIsNone(self.manager._slots[(105, alice)].detached_at)

    def test_a_second_tab_of_the_same_user_gets_its_own_console(self) -> None:
        first = self.claim("alice@pve")
        self.attach((105, first))
        self.assertNotEqual(self.claim("alice@pve"), first)

    def test_a_restarted_container_forgets_its_consoles(self) -> None:
        self.claim("alice@pve")
        self.claim("bob@pve")
        self.assertEqual(self.claim("carol@pve", generation="200:7"), 1)

    def test_a_desktop_without_a_known_owner_is_never_handed_out(self) -> None:
        # The service lost its state (say, a restart wiped it): console 1 has
        # alice's desktop logged in, console 2 its login screen.
        number = self.manager._claim_slot(105, "bob@pve", self.POLICY, "100:1", 2, {1: "alice", 2: ""})
        self.assertEqual(number, 2, "bob gets the login screen, not alice's desktop")
        orphan = self.manager._slots[(105, 1)]
        self.assertEqual(orphan.owner, "(unknown)")
        self.assertIsNotNone(orphan.detached_at, "the orphan desktop is logged out after the grace period")
        with self.assertRaises(ContainerConsoleBusyError):
            self.manager._claim_slot(105, "carol@pve", self.POLICY, "100:1", 2, {})
        self.manager._slots.clear()
        with self.assertRaises(ContainerConsoleBusyError):  # the container does not answer
            self.manager._claim_slot(105, "carol@pve", self.POLICY, "100:1", 2, {1: None, 2: None})

    def test_owners_survive_a_service_restart(self) -> None:
        alice = self.claim("alice@pve")
        restarted = DirectSessionManager.__new__(DirectSessionManager)
        restarted._slots = {}
        restarted._slots_path = self.manager._slots_path
        restarted._load_slots()
        slot = restarted._slots[(105, alice)]
        self.assertEqual(slot.owner, "alice@pve")
        self.assertIsNotNone(slot.detached_at)  # no Console survives a restart: the grace period runs


class ContainerOccupantReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_or_malformed_status_is_not_a_free_login_screen(self):
        manager = DirectSessionManager.__new__(DirectSessionManager)
        manager._slots = {}
        module = sys.modules[DirectSessionManager.__module__]
        for response, expected in [({'ok': False}, None), ({'user': None}, None),
                                   ([], None), (None, None), ({'ok': True}, None),
                                   ({'ok': True, 'user': 1000}, None),
                                   ({'ok': True, 'user': None}, ''),
                                   ({'ok': True, 'user': 'alice'}, 'alice')]:
            with self.subTest(response=response), mock.patch.object(
                    module, '_container_slot_command', return_value=response):
                self.assertEqual(await manager._console_occupants(105, '100:1', 1), {1: expected})


class ConsoleCountTests(unittest.TestCase):
    """The console count follows the container's ttys as it runs now."""

    def count(self, text: str | None) -> int:
        with tempfile.TemporaryDirectory(prefix="qsm-ct-lxc.") as directory:
            if text is not None:
                (Path(directory) / "105").mkdir()
                (Path(directory) / "105" / "config").write_text(text)
            return _lxc_console_count(Path(directory), 105)

    def test_running_tty_count(self) -> None:
        self.assertEqual(self.count("lxc.arch = amd64\nlxc.tty.max = 3\nlxc.environment = x\n"), 3)

    def test_bounds(self) -> None:
        self.assertEqual(self.count("lxc.tty.max = 0\n"), 1)   # console only: still one
        self.assertEqual(self.count("lxc.tty.max = 64\n"), 8)
        self.assertEqual(self.count(None), 1)


if __name__ == "__main__":
    unittest.main()
