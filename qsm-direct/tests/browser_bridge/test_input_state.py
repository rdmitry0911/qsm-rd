"""Input ownership and expiry across delayed reliable delivery, not video loss."""
import json
import struct
import tempfile
import unittest
from pathlib import Path

from extensions.browser_bridge.qsm_browser_bridge import (
    BrowserInputState, UnixInputEgress, BridgeError, INPUT_HEADER, INPUT_KEYBOARD,
    BrowserWebRtcBridge,
    INPUT_KEY_TAP, INPUT_MOUSE_ACTION, INPUT_MOUSE_BUTTON, INPUT_MOUSE_POSITION, INPUT_RESIZE,
)


class InputStateTests(unittest.TestCase):
    def test_exact_ui_ownership_is_independent_of_keyboard_and_other_viewers(self):
        with tempfile.TemporaryDirectory() as directory:
            egress = UnixInputEgress(Path(directory))
            packets = []
            egress._send_packet = lambda p: packets.append(p) or True
            a, b = object(), object()
            egress.set_lossless_ui(a, True)
            egress.set_lossless_ui(b, True)
            egress.set_lossless_ui(a, False)
            self.assertEqual([p[INPUT_HEADER.size:] for p in packets], [b'\x01'])
            egress.request_ui_snapshot()
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x02')
            egress.set_lossless_ui(b, False)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x00')
            before = len(packets)
            egress.request_ui_snapshot()
            self.assertEqual(len(packets), before)
            egress.probe_lossless_ui(); egress.probe_lossless_ui()
            self.assertEqual(len(packets), before + 1)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x07')
            egress._ui_probe_at -= 2
            egress.probe_lossless_ui()
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x06')
            egress._ui_probe_at -= 2
            egress.probe_lossless_ui()
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x05')
            egress._ui_probe_at -= 2
            egress.probe_lossless_ui()
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x04')
            egress._ui_probe_at -= 2
            egress.probe_lossless_ui()
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x03')
            with self.assertRaises(BridgeError):
                egress.encode_browser_message('{"op":"qsm_ui_mode","enabled":true}')

    def test_ui_capacity_paces_for_the_slowest_viewer(self):
        with tempfile.TemporaryDirectory() as directory:
            egress = UnixInputEgress(Path(directory)); packets = []
            egress._send_packet = lambda p: packets.append(p) or True
            a, b = object(), object()
            egress.set_ui_capacity(a, 200000)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], (200000).to_bytes(4, 'big'))
            egress.set_ui_capacity(b, 90000)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], (90000).to_bytes(4, 'big'))
            before = len(packets)
            egress.set_ui_capacity(a, 300000)
            self.assertEqual(len(packets), before, 'the slowest viewer has not changed')
            egress.set_ui_capacity(b, 0)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], (300000).to_bytes(4, 'big'))
            egress.set_ui_capacity(a, 0)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], (0).to_bytes(4, 'big'))

    def test_copy_requires_every_exact_viewer(self):
        with tempfile.TemporaryDirectory() as directory:
            egress = UnixInputEgress(Path(directory)); packets = []
            egress._send_packet = lambda p: packets.append(p) or True
            a, b = object(), object()
            egress.set_ui_copy(a, True)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x01')
            egress.set_ui_copy(b, False)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x00')
            before = len(packets)
            egress.set_ui_copy(b, False, remove=True)
            self.assertEqual(len(packets), before + 1)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x01')
            egress.set_ui_copy(a, False, remove=True)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x00')
            # History needs every viewer too: one with copies only limits both.
            egress.set_ui_copy(a, 2)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x02')
            egress.set_ui_copy(b, 1)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x01')
            egress.set_ui_copy(b, 0, remove=True)
            self.assertEqual(packets[-1][INPUT_HEADER.size:], b'\x02')

    def test_region_capture_requires_every_viewer_and_a_presented_full_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            egress = UnixInputEgress(Path(directory)); packets = []
            egress._send_packet = lambda p: packets.append(p) or True
            a, b = object(), object()
            egress.set_video_regions(a, False); egress.set_video_regions(b, False)
            egress.set_video_regions(a, True)
            self.assertEqual(packets[-1][-1], 1, "prime full-frame metadata without cropping")
            egress.set_video_regions(a, True, True)
            self.assertEqual(packets[-1][-1], 1, "legacy/disabled second viewer keeps full video")
            egress.set_video_regions(b, True, True)
            self.assertEqual(packets[-1][-1], 2)
            egress.set_video_regions(b, False)
            self.assertEqual(packets[-1][-1], 1)
            egress.set_video_regions(b, False, remove=True)
            self.assertEqual(packets[-1][-1], 2)
            egress.set_video_regions(a, False, remove=True)
            self.assertEqual(packets[-1][-1], 0)
            self.assertTrue(all(p[5] == 12 for p in packets))

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.egress = UnixInputEgress(Path(self.directory.name))
        self.clock = 100.0
        self.sent = []
        self.egress._send_packet = lambda packet: self.sent.append((self.clock, packet)) or True
        self.peer = BrowserInputState(self.egress, now=lambda: self.clock)

    @staticmethod
    def key(peer, down, key=30, **fields):
        peer.handle(json.dumps(dict(op='keyboard', key=key, down=down, modifiers=0, **fields)))

    @staticmethod
    def snapshot(peer, keys=(), buttons=()):
        peer.handle(json.dumps(dict(op='input_state', keys=list(keys), buttons=list(buttons))))

    def edges(self):
        return [(round(t - 100, 3), p[INPUT_HEADER.size + 2]) for t, p in self.sent
                if p[5] == INPUT_KEYBOARD]

    def test_a_console_may_ask_for_a_longer_key_lease_within_the_ceiling(self):
        # A webOS TV page stalls for up to 400 ms: its 200 ms leases expired
        # under every held key. It asks for 1 s in its snapshots instead.
        self.peer.handle(json.dumps(dict(op='input_state', keys=[], buttons=[], lease_ms=1000)))
        self.assertEqual(self.peer.key_lease, 1.0)
        self.key(self.peer, True)
        self.clock += .45
        self.peer.expire()
        self.assertEqual(self.edges(), [(0, 1)], 'a 450 ms stall keeps the key held')
        self.peer.handle(json.dumps(dict(op='input_state', keys=[30], buttons=[], lease_ms=1000)))
        self.clock += .99
        self.peer.expire()
        self.assertEqual(len(self.edges()), 1)
        self.clock += .02
        self.peer.expire()
        self.assertEqual(self.edges(), [(0, 1), (1.46, 0)], 'still bounded by the requested lease')
        for bad in (199, 1001, 500.5, '1000', True):
            with self.assertRaises(BridgeError):
                self.peer.handle(json.dumps(dict(op='input_state', keys=[], buttons=[], lease_ms=bad)))
        with self.assertRaises(BridgeError):
            self.peer.handle(json.dumps(dict(op='input_state', keys=[], buttons=[], lease=1000)))
        other = BrowserInputState(self.egress, now=lambda: self.clock)
        self.assertEqual(other.key_lease, BrowserInputState.LEASE_SECONDS, 'the default stays 200 ms')

    def test_delayed_keyup_cannot_turn_a_tap_into_native_autorepeat(self):
        self.snapshot(self.peer)
        self.key(self.peer, True, client_time_ms=1000)
        self.clock += .22
        self.peer.expire()
        self.assertEqual(self.edges(), [(0, 1), (.22, 0)])
        self.clock += .65
        self.snapshot(self.peer, [30])  # queued before the real keyup
        self.assertEqual(len(self.sent), 2, 'stale snapshots never re-press a released key')
        self.key(self.peer, False, client_time_ms=1100)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.peer.expired_keys, 1)
        self.assertEqual(self.peer.max_client_hold_ms, 100)
        self.assertEqual(self.peer.max_hold_ms, 870)

    def test_real_hold_renews_without_synthetic_release_or_repress(self):
        self.snapshot(self.peer)
        self.key(self.peer, True)
        for _ in range(60):
            self.clock += .05
            self.snapshot(self.peer, [30])
            self.peer.expire()
        self.assertEqual(self.edges(), [(0, 1)])
        self.key(self.peer, False)
        self.assertEqual(self.edges(), [(0, 1), (3, 0)])
        self.assertEqual(self.peer.expired_keys, 0)

    def test_latest_empty_state_repairs_a_failed_release_send(self):
        self.snapshot(self.peer)
        self.key(self.peer, True)
        self.clock += .05
        self.snapshot(self.peer)
        self.assertEqual(self.edges(), [(0, 1), (.05, 0)])

    def test_late_event_loop_wakeup_does_not_renew_expired_key(self):
        self.snapshot(self.peer)
        self.key(self.peer, True)
        self.clock += .7
        self.snapshot(self.peer, [30])
        self.assertEqual(self.edges(), [(0, 1), (.7, 0)])
        self.clock += .1
        self.snapshot(self.peer, [30])
        self.assertEqual(len(self.sent), 2)

    def test_pointer_activity_does_not_keep_a_stale_key_held(self):
        self.snapshot(self.peer)
        self.key(self.peer, True)
        self.clock += .21
        self.peer.handle('{"op":"mouse_position","x":1,"y":1,"width":64,"height":64}')
        self.assertEqual(self.edges(), [(0, 1), (.21, 0)])

    def test_shared_producer_releases_only_the_departing_viewers_keys(self):
        other = BrowserInputState(self.egress, now=lambda: self.clock)
        self.key(self.peer, True)
        self.key(other, True)
        self.peer.release()
        self.assertEqual(self.edges(), [(0, 1)])
        other.release()
        self.assertEqual(self.edges(), [(0, 1), (0, 0)])
        other.release()
        self.assertEqual(len(self.sent), 2)

    def test_snapshot_does_not_inject_keys_and_old_clients_still_hold(self):
        self.snapshot(self.peer, [31])
        self.assertEqual(self.sent, [])
        other = BrowserInputState(self.egress, now=lambda: self.clock)
        self.key(other, True)
        self.clock += 3
        other.expire()
        self.assertEqual(self.edges(), [(0, 1)])
        other.release()
        self.assertEqual(self.edges(), [(0, 1), (3, 0)])

    def test_snapshot_validation_and_bounded_key_state(self):
        for raw in ('{"op":"input_state","keys":[true],"buttons":[]}',
                    '{"op":"input_state","keys":[30,30],"buttons":[]}',
                    '{"op":"input_state","keys":[],"buttons":[6]}'):
            with self.assertRaises(BridgeError): self.peer.handle(raw)
        for key in range(32): self.key(self.peer, True, key)
        with self.assertRaises(BridgeError): self.key(self.peer, True, 50)

    def test_button_lease_and_ownership_use_the_same_safety_boundary(self):
        self.snapshot(self.peer)
        self.peer.handle('{"op":"mouse_button","button":1,"down":true}')
        self.clock += BrowserInputState.BUTTON_LEASE_SECONDS + .01
        self.peer.expire()
        self.assertEqual(self.peer.expired_buttons, 1)
        self.assertEqual([p[-1] for _, p in self.sent], [1, 0])

    def test_drag_survives_a_transport_stall_that_expires_a_key(self):
        # TURN over TCP 8006 at ~120 ms RTT: a retransmission holds back the
        # 50 ms snapshots for several hundred ms. A held key must still stop
        # (autorepeat), a held button must not cut the drag short.
        self.snapshot(self.peer)
        self.key(self.peer, True)
        self.mouse(action=1)
        self.clock += .9
        self.peer.expire()
        self.assertEqual((self.peer.expired_keys, self.peer.expired_buttons), (1, 0))
        self.snapshot(self.peer, buttons=[1])
        self.clock += 1.9
        self.peer.expire()
        self.assertEqual(self.peer.expired_buttons, 0, 'a renewed drag lasts another lease')
        self.snapshot(self.peer)
        self.assertFalse(self.peer._buttons, 'a snapshot without the button releases it at once')
        self.assertEqual(self.sent[-1][1][5], INPUT_MOUSE_BUTTON)
        self.assertEqual(self.sent[-1][1][-1], 0)

    def test_atomic_tap_is_one_local_packet_with_no_held_character(self):
        self.peer.handle('{"op":"key_tap","key":30,"modifiers":[42]}')
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1][5], INPUT_KEY_TAP)
        self.assertEqual(self.sent[0][1][INPUT_HEADER.size:], b'\x00\x1e\x00\x2a')
        self.clock += 2
        self.peer.expire()
        self.assertEqual(len(self.sent), 1, 'network delay cannot create another text action')
        self.assertEqual(self.peer.taps, 1)

    def test_typing_priority_is_not_renewed_by_heartbeats_pointer_or_releases(self):
        self.assertEqual(self.peer.last_key_at, float('-inf'))
        self.peer.handle('{"op":"key_tap","key":30}')
        self.assertEqual(self.peer.last_key_at, 100)
        self.clock += 2
        self.snapshot(self.peer)
        self.peer.handle('{"op":"mouse_button","button":1,"down":true}')
        self.peer.handle('{"op":"mouse_button","button":1,"down":false}')
        self.assertEqual(self.peer.last_key_at, 100)
        self.key(self.peer, True)
        self.assertEqual(self.peer.last_key_at, 102)
        self.clock += 1
        self.key(self.peer, False)
        self.assertEqual(self.peer.last_key_at, 102)

    def test_atomic_tap_does_not_release_another_viewers_held_key(self):
        other = BrowserInputState(self.egress, now=lambda: self.clock)
        self.key(other, True)
        self.peer.handle('{"op":"key_tap","key":30}')
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.peer.taps, 0)
        other.release()
        self.assertEqual(len(self.sent), 2)

    def test_atomic_action_repairs_its_owners_stale_modifier(self):
        self.key(self.peer, True, 29)
        self.peer.handle('{"op":"key_tap","key":30,"modifiers":[]}')
        self.assertEqual([p[5] for _, p in self.sent], [INPUT_KEYBOARD, INPUT_KEYBOARD, INPUT_KEY_TAP])
        self.assertEqual(self.sent[1][1][INPUT_HEADER.size:], b'\x00\x1d\x00\x00')

    def test_tap_modifiers_are_bounded_and_are_only_modifier_keys(self):
        for modifiers in ([True], [29, 29], [30], [31], list(range(10))):
            with self.assertRaises(BridgeError):
                self.peer.handle(json.dumps(dict(op='key_tap',key=30,modifiers=modifiers)))

    def mouse(self, action=2, sequence=1, **extra):
        return self.peer.handle(json.dumps(dict(op='mouse_action', button=1,
            action=action, sequence=sequence, x=10, y=20, width=640, height=480,
            modifiers=[], **extra)))

    def test_complete_mouse_click_has_no_held_button_and_is_deduplicated(self):
        self.snapshot(self.peer)
        self.clock += .9  # No separate release packet can be delayed/lost.
        self.assertEqual(self.mouse(), dict(op='qsm_mouse_ack', sequence=1))
        self.assertEqual(self.sent[-1][1][5], INPUT_MOUSE_ACTION)
        self.assertEqual(self.sent[-1][1][8:], struct.pack('!BBHHHH', 1,2,10,20,640,480))
        self.clock += 2
        self.peer.expire()
        self.mouse()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.peer.clicks, 1)
        self.assertFalse(self.peer._buttons)

    def test_both_pointer_channels_share_the_action_fence_and_peer_local_serial(self):
        def point(seq, reliable=False):
            raw=json.dumps(dict(op='mouse_position', x=1,y=1,width=64,height=64,sequence=seq))
            (self.peer.handle if reliable else self.peer.handle_pointer)(raw)
        point(9)
        self.mouse(sequence=10)
        point(9, True); point(9)
        self.assertEqual([p[5] for _, p in self.sent], [INPUT_MOUSE_POSITION, INPUT_MOUSE_ACTION])
        point(11,True); point(10)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(len(self.sent[-1][1]), INPUT_HEADER.size+8, 'worker never compares different peers counters')
        other=BrowserInputState(self.egress, now=lambda:self.clock)
        other.handle(json.dumps(dict(op='mouse_position',x=2,y=2,width=64,height=64,sequence=0)))
        self.assertEqual(len(self.sent),4,'a reopened console may restart at zero')

    def test_drag_expiry_never_represses_and_final_coordinate_is_applied(self):
        self.snapshot(self.peer)
        self.mouse(action=1)
        self.clock += BrowserInputState.BUTTON_LEASE_SECONDS + .01
        self.snapshot(self.peer,buttons=[1])
        self.assertEqual(self.peer.expired_buttons,1)
        self.assertFalse(self.peer._buttons)
        self.mouse(action=0,sequence=2)
        self.assertEqual([p[5] for _,p in self.sent],[INPUT_MOUSE_ACTION,2,INPUT_MOUSE_ACTION])
        self.assertEqual(self.sent[-1][1][9],0)

    def test_mouse_click_does_not_release_another_viewers_drag(self):
        other=BrowserInputState(self.egress,now=lambda:self.clock)
        other.handle('{"op":"mouse_button","button":1,"down":true}')
        self.assertEqual(self.mouse(),dict(op='qsm_mouse_ack',sequence=1))
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.peer.clicks,0)
        self.peer.release()
        self.assertEqual(len(self.sent),1)
        other.release()
        self.assertEqual(len(self.sent),2)

    def test_mouse_packet_validation(self):
        good=dict(op='mouse_action',button=1,action=2,sequence=0,x=1,y=1,width=64,height=64,modifiers=[])
        for fields in (dict(button=6),dict(action=True),dict(action=3),dict(sequence=-1),
                       dict(sequence=2**32),dict(x=64),dict(modifiers=[30]),dict(modifiers=[29,29])):
            with self.subTest(fields=fields),self.assertRaises(BridgeError):
                self.peer.handle(json.dumps(good|fields))


class SharedBridgeInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_close_releases_one_peer_and_stops_queued_input(self):
        from pyee import EventEmitter

        class Channel(EventEmitter):
            label = 'qsm-control'
            ordered = True
            maxRetransmits = maxPacketLifeTime = None
            readyState = 'open'

            def send(self, _message): pass
            def close(self):
                self.readyState = 'closed'
                self.emit('close')

        with tempfile.TemporaryDirectory() as tmp:
            egress = UnixInputEgress(Path(tmp))
            sent = []
            egress._send_packet = lambda packet: sent.append(packet) or True
            first = BrowserWebRtcBridge(Path(tmp) / 'first', shared_input=egress)
            second = BrowserWebRtcBridge(Path(tmp) / 'second', shared_input=egress)
            try:
                channel = Channel()
                first._on_datachannel(channel)
                channel.emit('message', '{"op":"keyboard","key":30,"down":true,"modifiers":0}')
                InputStateTests.key(second._input_state, True, 31)
                channel.close()
                channel.emit('message', '{"op":"keyboard","key":32,"down":true,"modifiers":0}')
                self.assertEqual([p[INPUT_HEADER.size:] for p in sent],
                                 [b'\x00\x1e\x01\x00', b'\x00\x1f\x01\x00', b'\x00\x1e\x00\x00'])
                await first.close()
                self.assertEqual(len(sent), 3, 'retiring one bridge must not release another viewer')
                await second.close()
                self.assertEqual(sent[-1][INPUT_HEADER.size:], b'\x00\x1f\x00\x00')
            finally:
                await first.close()
                await second.close()


class ActiveConsoleSizeTests(unittest.IsolatedAsyncioTestCase):
    """Contract CONSOLE-ACTIVE-SIZE-1: one VM display, several Consoles.

    Spec (user, 2026-11-18): only the ACTIVE Console sizes the guest display;
    the others adapt (scale) to it.  Active = the Console with the latest user
    input (keyboard/pointer); when none has delivered input yet, the most
    recently attached one.  QEMU parity: Display1 Console.SetUIInfo has no
    per-caller arbitration (qemu 11.1.3 ui/dbus-console.c:189-217, last
    writer wins) and every Console of a VM reaches it through the worker's
    one D-Bus connection, so the arbitration is the terminal's.

    Real BrowserWebRtcBridge peers sharing one UnixInputEgress (one media
    worker); the data channels are doubles and the worker is the captured
    packet list.  Not end-to-end evidence.
    """

    class Channel:
        def __init__(self, label='qsm-control'):
            from pyee import EventEmitter
            self._events = EventEmitter()
            self.label = label
            self.ordered = label == 'qsm-control'
            self.maxRetransmits = None if label == 'qsm-control' else 0
            self.maxPacketLifeTime = None
            self.readyState = 'open'
            self.messages = []

        def on(self, *args): return self._events.on(*args)
        def emit(self, *args): self._events.emit(*args)
        def send(self, message): self.messages.append(json.loads(message))
        def close(self):
            self.readyState = 'closed'
            self.emit('close')

        def roles(self):
            return [m['active'] for m in self.messages if m.get('op') == 'qsm_display_role']

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.egress = UnixInputEgress(root)
        self.sent = []
        self.egress._send_packet = lambda packet: self.sent.append(packet) or True
        self.bridges = []
        self.root = root

    async def asyncTearDown(self):
        for bridge in self.bridges:
            await bridge.close()

    def attach(self, name):
        bridge = BrowserWebRtcBridge(self.root / name, shared_input=self.egress)
        self.bridges.append(bridge)
        control, pointer = self.Channel(), self.Channel('qsm-pointer')
        bridge._on_datachannel(control)
        bridge._on_datachannel(pointer)
        return control, pointer

    @staticmethod
    def resize(channel, width, height):
        channel.emit('message', json.dumps({'op': 'resize', 'width': width, 'height': height, 'fps': 60}))

    @staticmethod
    def move(pointer, sequence=1):
        pointer.emit('message', json.dumps({'op': 'mouse_position', 'x': 10, 'y': 10,
                                            'width': 640, 'height': 480, 'sequence': sequence}))

    @staticmethod
    def click(control):
        control.emit('message', json.dumps({'op': 'mouse_action', 'button': 1, 'action': 2, 'sequence': 1,
                                            'x': 1, 'y': 1, 'width': 64, 'height': 64, 'modifiers': []}))

    def sizes(self):
        return ['%dx%d' % struct.unpack_from('!II', p, INPUT_HEADER.size) for p in self.sent if p[5] == INPUT_RESIZE]

    async def test_a_two_consoles_of_different_sizes_apply_only_the_active_size(self):
        # The VM118 pair (vm118-pvg0.log 17:18:57-18:30:02 CET, one Display1
        # sender): ui_info alternated 1280x798 / 1324x626.
        a, a_pointer = self.attach('a')
        self.resize(a, 1280, 798)              # A's channel opening asks for its window
        self.move(a_pointer)                   # the user works in A
        b, _ = self.attach('b')
        self.resize(b, 1324, 626)             # B's channel opening asks for its window
        for _ in range(5):                     # both windows keep reporting their sizes
            self.resize(a, 1280, 798)
            self.resize(b, 1324, 626)
        self.assertEqual(set(self.sizes()), {'1280x798'},
                         'only the active Console (latest input) sizes the guest; no alternation')
        self.assertEqual(a.roles(), [True])
        self.assertEqual(b.roles(), [False], 'a Console attached after input elsewhere is passive')

    async def test_b_input_on_the_other_console_switches_the_size_once(self):
        a, a_pointer = self.attach('a')
        self.resize(a, 1280, 800)
        self.click(a)
        b, b_pointer = self.attach('b')
        self.resize(b, 1920, 1080)             # withheld: A is active
        self.move(b_pointer)                   # the user moves into B
        self.assertEqual(a.roles(), [True, False])
        self.assertEqual(b.roles(), [False, True], 'B is told once that it is active')
        self.resize(b, 1920, 1080)             # B's answer to its role: its window size, once
        for sequence in range(2, 6):           # more input in B, A still reports its window
            self.move(b_pointer, sequence)
            self.resize(a, 1280, 800)
        self.assertEqual(self.sizes(), ['1280x800', '1920x1080'], 'one switch, one request, no alternation')
        self.assertEqual(b.roles(), [False, True], 'further input in the active Console changes no role')

    async def test_c_passive_console_resize_requests_nothing(self):
        a, a_pointer = self.attach('a')
        self.resize(a, 1280, 800)
        self.move(a_pointer)
        b, _ = self.attach('b')
        before = len(self.sent)
        for width in (1300, 1400, 1500, 1600):  # the user drags B's window without input in it
            self.resize(b, width, 900)
        self.assertEqual(self.sent[before:], [], 'a passive Console window change is no guest resize')
        self.assertEqual(self.egress.size_requests_withheld, 4)

    async def test_d_active_console_detach_falls_back_to_the_latest_attached(self):
        a, a_pointer = self.attach('a')
        self.resize(a, 1280, 800)
        self.move(a_pointer)
        b, _ = self.attach('b')
        c, _ = self.attach('c')
        self.resize(b, 1600, 900)
        self.resize(c, 1920, 1080)
        a.close()                               # the active Console goes away
        self.assertEqual(c.roles(), [False, True], 'the most recently attached remaining Console takes over')
        self.assertEqual(b.roles(), [False], 'the other remaining Console stays passive')
        self.resize(c, 1920, 1080)
        self.resize(b, 1600, 900)
        self.assertEqual(self.sizes(), ['1280x800', '1920x1080'], 'one request for the fallback, none from B')

    async def test_first_attached_console_is_active_until_a_later_one_attaches_without_input(self):
        a, _ = self.attach('a')
        self.resize(a, 1280, 800)
        b, _ = self.attach('b')                 # nobody has delivered input: the latest attached
        self.resize(b, 1920, 1080)
        self.resize(a, 1280, 800)
        self.assertEqual(self.sizes(), ['1280x800', '1920x1080'])
        self.assertEqual((a.roles(), b.roles()), ([True, False], [True]))

    async def test_releases_and_lease_expiry_are_not_input(self):
        a, _ = self.attach('a')
        b, _ = self.attach('b')                 # B active (latest attached)
        a.emit('message', json.dumps({'op': 'keyboard', 'key': 30, 'down': False, 'modifiers': 0}))
        a.emit('message', json.dumps({'op': 'mouse_button', 'button': 1, 'down': False}))
        self.assertEqual(a.roles(), [True, False], 'a release is no new input of A')
        a.emit('message', json.dumps({'op': 'keyboard', 'key': 30, 'down': True, 'modifiers': 0}))
        self.assertEqual(a.roles(), [True, False, True], 'a key press is')


if __name__ == '__main__': unittest.main()
