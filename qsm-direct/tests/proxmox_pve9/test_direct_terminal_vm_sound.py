#!/usr/bin/env python3
"""A VM's console sound from a channel beside QEMU (QSM_DIRECT_SOUND_SOURCE)."""

from __future__ import annotations

import contextlib
import ctypes
import io
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_LIBRARY = os.environ.get("QSM_DIRECT_PACKAGE_LIBRARY")
IMPORT_ROOT = Path(PACKAGE_LIBRARY) if PACKAGE_LIBRARY else PROJECT_ROOT
if str(IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(IMPORT_ROOT))

if PACKAGE_LIBRARY:
    from direct_terminal import qsm_direct_terminal as terminal
else:
    from extensions.direct_terminal import qsm_direct_terminal as terminal


def wait_for(predicate, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeTransport:
    def __init__(self, link: terminal.PcmLink) -> None:
        self.pcm = link


class SoundSourceSettingTests(unittest.TestCase):
    def test_values(self) -> None:
        self.assertIsNone(terminal._vm_sound_source({}))
        self.assertIsNone(terminal._vm_sound_source({"QSM_DIRECT_SOUND_SOURCE": "display"}))
        self.assertEqual(terminal._vm_sound_source({"QSM_DIRECT_SOUND_SOURCE": "socket:/run/v/audio.sock"}),
                         ("socket", "/run/v/audio.sock", ""))
        self.assertEqual(
            terminal._vm_sound_source({"QSM_DIRECT_SOUND_SOURCE":
                                       "pulse:unix:/run/qsm-pve-direct/104/sound/native#qsm-104.monitor"}),
            ("pulse", "unix:/run/qsm-pve-direct/104/sound/native", "qsm-104.monitor"))

    def test_the_vm_policy_file_accepts_the_key(self) -> None:
        # The key is read from instances.d/<vmid>.conf: the loader must not refuse the whole policy for it
        # (it did, on Vilnius 2026-12-25: "direct-terminal VM policy is invalid", no console for VM 104).
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy"
            policy.mkdir()
            conf = policy / "104.conf"
            conf.write_text("QSM_DIRECT_CODEC=auto\nQSM_DIRECT_ENCODER_MODE=auto\nQSM_DIRECT_BITRATE_KBPS=50000\n"
                            "QSM_DIRECT_SOUND_SOURCE=socket:/run/qdev-host/104-snd0/audio.sock\n")
            conf.chmod(0o600)
            values = terminal._load_instance(policy, 104, Path(directory) / "run")
            self.assertEqual(terminal._vm_sound_source(values),
                             ("socket", "/run/qdev-host/104-snd0/audio.sock", ""))

    def test_a_wrong_value_keeps_display_audio_and_says_why(self) -> None:
        for value in ("socket:relative/path", "pulse:unix:/x", "pulse:#src", "usb", "socket:/" + "x" * 120):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(terminal._vm_sound_source({"QSM_DIRECT_SOUND_SOURCE": value}), value)
            self.assertIn("using Display1 audio", err.getvalue())


class SocketSoundTests(unittest.TestCase):
    def test_guest_sound_becomes_records_on_the_current_link_and_microphone_goes_back(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "audio.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)
            worker_a, ours_a = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            holder = terminal.TransportPcm()
            holder.transport = FakeTransport(terminal.PcmLink(ours_a))
            relay = terminal.ContainerAudioRelay(terminal._unix_stream_connector(path), holder)
            try:
                server.settimeout(3.0)
                channel, _ = server.accept()
                block = bytes(range(256)) * (terminal.PCM_FRAME_BYTES // 256)
                channel.sendall(block[:1000])
                channel.sendall(block[1000:])  # split across writes: still one 20 ms record
                worker_a.settimeout(3.0)
                self.assertEqual(worker_a.recv(65536), bytes((terminal.PCM_DESKTOP_SOUND,)) + block)
                # A restarted worker has a new PCM link: the relay follows it.
                worker_b, ours_b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                previous, holder.transport.pcm = holder.transport.pcm, terminal.PcmLink(ours_b)
                previous.close()
                channel.sendall(block)
                worker_b.settimeout(3.0)
                self.assertEqual(worker_b.recv(65536)[1:], block)
                # The console's microphone is written to the same stream.
                relay.microphone(b"\x10\x20\x30\x40")
                channel.settimeout(3.0)
                self.assertEqual(channel.recv(16), b"\x10\x20\x30\x40")
                channel.close()
                worker_b.close()
                holder.transport.pcm.close()
            finally:
                relay.close()
                server.close()
                worker_a.close()


class FakePulse:
    """libpulse-simple's three calls, recording what the relay asked for."""

    def __init__(self, fail_first: int = 0) -> None:
        self.fail_first = fail_first
        self.opened: list[tuple[bytes, bytes, int, int, int, int]] = []
        self.freed = 0
        self.counter = 0
        self.lock = threading.Lock()

    def pa_simple_new(self, server, name, direction, device, stream, spec, channel_map, attr, error):
        spec, attr = spec._obj, attr._obj  # ctypes.byref(...) as the relay passes them
        with self.lock:
            self.opened.append((server, device, direction, spec.format, spec.rate, attr.fragsize))
            if len(self.opened) <= self.fail_first:
                error._obj.value = 6  # PA_ERR_CONNECTIONREFUSED
                return None
        return 1234

    def pa_simple_read(self, handle, block, size, error):
        time.sleep(0.002)
        with self.lock:
            self.counter += 1
            value = self.counter
        ctypes.memset(block, value % 256, size)
        return 0

    def pa_simple_free(self, handle):
        with self.lock:
            self.freed += 1


class PulseSoundTests(unittest.TestCase):
    def test_records_the_source_as_20_ms_s16le_blocks_and_retries_a_missing_server(self) -> None:
        fake = FakePulse(fail_first=2)

        class Relay(terminal.PulseSourceRelay):
            RETRY_SECONDS = 0.05

            def _load(self):
                return fake

        worker, ours = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        holder = terminal.TransportPcm()
        holder.transport = FakeTransport(terminal.PcmLink(ours))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            relay = Relay("unix:/run/qsm-pve-direct/104/sound/native", "qsm-104.monitor", holder)
            try:
                worker.settimeout(3.0)
                record = worker.recv(65536)
                self.assertEqual(record[0], terminal.PCM_DESKTOP_SOUND)
                self.assertEqual(len(record) - 1, terminal.PCM_FRAME_BYTES)
                self.assertTrue(wait_for(lambda: relay.blocks >= 5))
            finally:
                relay.close()
        server, device, direction, sample_format, rate, fragsize = fake.opened[-1]
        self.assertEqual((server, device), (b"unix:/run/qsm-pve-direct/104/sound/native", b"qsm-104.monitor"))
        self.assertEqual((direction, sample_format, rate), (2, 3, 48000))  # record, S16LE, 48 kHz
        self.assertEqual(fragsize, terminal.PCM_FRAME_BYTES)  # 20 ms fragments: low latency
        self.assertEqual(len(fake.opened), 3)  # two refusals, then recording
        self.assertEqual(fake.freed, 1)
        self.assertIn("cannot record qsm-104.monitor", err.getvalue())
        self.assertIn("recording qsm-104.monitor", err.getvalue())
        relay.microphone(b"\x00\x00")  # nothing goes back through PulseAudio
        holder.transport.pcm.close()
        worker.close()

    def test_without_libpulse_the_console_stays_silent_and_says_so(self) -> None:
        holder = terminal.TransportPcm()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            relay = terminal.PulseSourceRelay("unix:/nonexistent", "x.monitor", holder,
                                              library="libpulse-simple-missing.so.0")
            self.assertTrue(wait_for(lambda: not relay._thread.is_alive()))
            relay.close()
        self.assertIn("VM sound from PulseAudio unavailable", err.getvalue())

    def test_a_link_less_holder_drops_blocks(self) -> None:
        holder = terminal.TransportPcm()
        holder.send(terminal.PCM_DESKTOP_SOUND, b"\x00" * 4)  # no transport yet: not an error


if __name__ == "__main__":
    unittest.main()
