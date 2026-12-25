#!/usr/bin/env python3
"""Local protocol tests for the encoded Display1-to-WebRTC bridge."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import tempfile
import time
import re
import unittest
import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch
import av
from fractions import Fraction
from pathlib import Path

from aiortc import RTCPeerConnection, RTCRtpSender, RTCSessionDescription
from aiortc.codecs.h264 import H264Encoder, H264PayloadDescriptor
from aiortc.rtp import RTCP_PSFB_PLI, RtcpPsfbPacket

from extensions.browser_bridge.qsm_browser_bridge import (
    AUDIO_TIME_BASE,
    BrowserWebRtcBridge,
    OLD_VIEWER_CURSOR_SHAPES,
    VIEWER_CURSOR_SHAPES,
    _trim_cursor,
    BridgeError,
    CURSOR_HAS_SHAPE,
    CURSOR_HEADER,
    CURSOR_VERSION,
    CURSOR_VISIBLE,
    EncodedUnit,
    GuestCursor,
    INPUT_HEADER,
    INPUT_KEYFRAME_REQUEST,
    INPUT_KEYBOARD,
    INPUT_MAGIC,
    LOCAL_MEDIA_SOCKET_BUFFER_BYTES,
    INPUT_MOUSE_BUTTON,
    INPUT_MOUSE_POSITION,
    INPUT_RESIZE,
    INPUT_SCROLL,
    INPUT_VERSION,
    PointerSequenceFilter,
    UnixInputEgress,
    MAX_FRAGMENT_BYTES,
    PACKET_AUDIO,
    PACKET_CONFIG,
    PACKET_CURSOR,
    PACKET_DISPLAY,
    PACKET_END,
    PACKET_FIRST,
    PACKET_HEADER,
    PACKET_IDR,
    PACKET_MAGIC,
    PACKET_VIDEO_TIME,
    SharedMediaIngress,
    UnixTapIngress,
    VIDEO_TIME_BASE,
    _AudioAssembler,
    _PacketTrack,
    _HevcPacketizer,
    _H264Packetizer,
    VIDEO_RTP_PAYLOAD_MAX,
    _h265_offer_details,
    _VideoAssembler,
    _VideoPacer,
    VIDEO_PACING_BURST_BYTES,
    _independent_application_mid,
    _exclude_bundle_mid,
)


class BrowserBridgeAssemblerTests(unittest.TestCase):
    def test_initial_control_split_preserves_mandatory_or_ambiguous_bundle(self):
        sdp = ('v=0\r\na=group:BUNDLE video audio data\r\n'
               'm=video 9 UDP/TLS/RTP/SAVPF 102\r\na=mid:video\r\n'
               'm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:audio\r\n'
               'm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\na=mid:data\r\n')
        self.assertEqual(_independent_application_mid(sdp), 'data')
        separated = _exclude_bundle_mid(sdp, 'data')
        self.assertIn('a=group:BUNDLE video audio\r\n', separated)
        self.assertEqual(separated.split('m=', 1)[1], sdp.split('m=', 1)[1],
                         'moving control cannot rewrite media/ICE/codec attributes')
        for candidate in [
            sdp + 'a=bundle-only\r\n',
            sdp.replace('m=application 9 ', 'm=application 0 '),
            sdp.replace('BUNDLE video audio data', 'BUNDLE data video audio'),
            sdp.replace('BUNDLE video audio data', 'BUNDLE video audio'),
            sdp.replace('BUNDLE video audio data', 'BUNDLE video video data'),
            sdp.replace('a=mid:data', 'a=mid:video'),
            sdp.replace('a=mid:data', 'a=mid:data\r\na=mid:other'),
            sdp + 'm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\na=mid:other\r\n',
            sdp.replace('a=group:BUNDLE', 'a=group:OTHER'),
        ]:
            with self.subTest(sdp=candidate):
                self.assertIsNone(_independent_application_mid(candidate))

    def test_confirmed_refresh_metadata_stays_with_the_fragmented_picture(self) -> None:
        import struct
        from extensions.browser_bridge.qsm_browser_bridge import PACKET_CAPTURE_TIME, PACKET_REGION, PACKET_REFRESH
        assembler = _VideoAssembler(60)
        flags = PACKET_VIDEO_TIME | PACKET_CAPTURE_TIME | PACKET_REGION | PACKET_REFRESH | PACKET_IDR
        region = (1280, 720, 0, 64, 1280, 512)
        payload = struct.pack('!QQHHHHHHQI', 90000, 1234567, *region, 7, 1050) + b'IDR'
        self.assertIsNone(assembler.add(1, 0, flags | PACKET_FIRST, payload[:37]))
        unit = assembler.add(1, 1, flags | PACKET_END, payload[37:])
        self.assertEqual((unit.data, unit.refresh_token, unit.codec_bitrate, unit.capture, unit.region),
                         (b'IDR', 7, 1050, 1234567, region))
        for token, rate in [(0, 1050), (7, 499), (7, 100001)]:
            bad = struct.pack('!QQHHHHHHQI', 90000, 1234567, *region, token, rate) + b'I'
            with self.assertRaises(BridgeError): assembler.add(2, 0, flags | PACKET_FIRST | PACKET_END, bad)
        with self.assertRaises(BridgeError):
            assembler.add(3, 0, PACKET_FIRST | PACKET_END | PACKET_VIDEO_TIME | PACKET_REFRESH, payload)

    def test_timed_video_keeps_picture_bytes_and_variable_capture_intervals(self) -> None:
        import struct
        assembler = _VideoAssembler(60)
        flags = PACKET_FIRST | PACKET_END | PACKET_IDR | PACKET_VIDEO_TIME
        first = assembler.add(1, 0, flags, struct.pack('!Q', 900000) + b'key')
        second = assembler.add(2, 0, flags, struct.pack('!Q', 945000) + b'next')
        self.assertEqual(first, EncodedUnit(b'key', True, 1500, 900000))
        self.assertEqual(second, EncodedUnit(b'next', True, 1500, 945000))

        async def receive():
            track = _PacketTrack('video', maximum_queue=4)
            track.put_nowait(first)
            track.put_nowait(second)
            self.assertEqual((await track.recv()).pts, 0)
            self.assertEqual((await track.recv()).pts, 45000)
            track.end_nowait()
        asyncio.run(receive())

    def test_capture_and_region_metadata_follow_the_actual_encoded_picture(self) -> None:
        import struct
        from extensions.browser_bridge.qsm_browser_bridge import PACKET_CAPTURE_TIME, PACKET_REGION
        assembler = _VideoAssembler(60)
        flags = PACKET_FIRST | PACKET_END | PACKET_IDR | PACKET_VIDEO_TIME | PACKET_CAPTURE_TIME | PACKET_REGION
        region = (1280, 720, 640, 64, 640, 448)
        payload = struct.pack('!QQHHHHHH', 900000, 1234567, *region) + b'key'
        unit = assembler.add(1, 0, flags, payload)
        self.assertEqual(unit.data, b'key'); self.assertEqual(unit.capture, 1234567)
        self.assertEqual(unit.region, region)
        async def receive():
            track = _PacketTrack('video', maximum_queue=4); track.put_nowait(unit)
            await track.recv()
            self.assertEqual(track.current_capture, 1234567); self.assertEqual(track.current_region, region)
            track.end_nowait()
        asyncio.run(receive())
        bad = struct.pack('!QQHHHHHH', 900000, 1234567, 1280, 720, 1000, 0, 640, 448) + b'key'
        with self.assertRaises(BridgeError): assembler.add(2, 0, flags, bad)
        with self.assertRaises(BridgeError): assembler.add(3, 0, flags, payload[:28])

    def test_timed_video_reassembles_split_timestamp_and_rejects_empty_picture(self) -> None:
        import struct
        assembler = _VideoAssembler(60)
        payload = struct.pack('!Q', 123456) + b'picture'
        self.assertIsNone(assembler.add(1, 0, PACKET_FIRST | PACKET_VIDEO_TIME, payload[:3]))
        self.assertEqual(assembler.add(1, 1, PACKET_END | PACKET_VIDEO_TIME, payload[3:]),
                         EncodedUnit(b'picture', False, 1500, 123456))
        with self.assertRaises(BridgeError):
            assembler.add(2, 0, PACKET_FIRST | PACKET_END | PACKET_VIDEO_TIME, b'12345678')

    def test_h264_vpn_payload_budget_preserves_nals_at_fragment_boundaries(self) -> None:
        packetizer = _H264Packetizer()
        for length in (2, 100, VIDEO_RTP_PAYLOAD_MAX, VIDEO_RTP_PAYLOAD_MAX + 1,
                       2 * (VIDEO_RTP_PAYLOAD_MAX - 2) + 1, 16000):
            nal = b"\x65" + b"\xff" * (length - 1)
            packet = av.Packet(b"\x00\x00\x00\x01" + nal)
            packet.pts, packet.time_base = 1500, VIDEO_TIME_BASE
            payloads, timestamp = packetizer.pack(packet)
            self.assertEqual(timestamp, 1500)
            self.assertTrue(all(len(p) <= VIDEO_RTP_PAYLOAD_MAX for p in payloads))
            restored = b"".join(H264PayloadDescriptor.parse(p)[1] for p in payloads)
            self.assertEqual(restored, b"\x00\x00\x00\x01" + nal)

    def test_h264_packetizer_factory_is_scoped_and_idempotent(self) -> None:
        import aiortc.codecs.h264 as h264
        import aiortc.rtcrtpsender as sender
        from aiortc.rtcrtpparameters import RTCRtpCodecParameters
        from extensions.browser_bridge.qsm_browser_bridge import _install_h264_packetizer
        original_limit = h264.PACKET_MAX
        _install_h264_packetizer()
        factory = sender.get_encoder
        _install_h264_packetizer()
        self.assertIs(factory, sender.get_encoder)
        codec = RTCRtpCodecParameters(mimeType="video/H264", clockRate=90000, payloadType=102)
        self.assertIsInstance(sender.get_encoder(codec), _H264Packetizer)
        self.assertEqual(h264.PACKET_MAX, original_limit)

    def test_srtp_rtx_ipv6_datagram_fits_a_1300_byte_vpn_path(self) -> None:
        from aiortc.rtp import RtpPacket, HeaderExtensionsMap, wrap_rtx
        from aiortc.rtcrtpparameters import RTCRtpParameters, RTCRtpHeaderExtensionParameters
        extension_map = HeaderExtensionsMap()
        extension_map.configure(RTCRtpParameters(headerExtensions=[
            RTCRtpHeaderExtensionParameters(id=1, uri="urn:ietf:params:rtp-hdrext:sdes:mid"),
            RTCRtpHeaderExtensionParameters(id=2, uri="http://www.webrtc.org/experiments/rtp-hdrext/abs-send-time"),
        ]))
        packet = RtpPacket(payload_type=102, sequence_number=1, timestamp=1, ssrc=1,
                           payload=b"x" * VIDEO_RTP_PAYLOAD_MAX)
        packet.extensions.mid = "video"
        packet.extensions.abs_send_time = 123456
        retransmission = wrap_rtx(packet, payload_type=103, sequence_number=2, ssrc=2)
        for rtp in (packet, retransmission):
            # IPv6 + UDP + maximum supported SRTP authentication tag (GCM).
            wire_length = len(rtp.serialize(extension_map)) + 40 + 8 + 16
            self.assertLessEqual(wire_length, 1280)


    def test_hevc_rfc7798_packetizer_keeps_nal_headers_and_fu_boundaries(self) -> None:
        packetizer = _HevcPacketizer()
        packet = av.Packet(
            b"\x00\x00\x00\x01\x40\x01vps"
            b"\x00\x00\x01\x26\x01" + b"x" * 1600)
        packet.pts = 0
        packet.time_base = Fraction(1, 90_000)
        payloads, timestamp = packetizer.pack(packet)
        self.assertEqual(timestamp, 0)
        self.assertEqual(payloads[0], b"\x40\x01vps")
        self.assertGreaterEqual(len(payloads), 3)
        # NAL type 19 becomes FU type 49; S/E delimit the fragmented slice.
        self.assertEqual(payloads[1][:2], b"\x62\x01")
        self.assertEqual(payloads[1][2], 0x80 | 19)
        self.assertEqual(payloads[-1][2], 0x40 | 19)

    def test_local_media_socket_buffer_is_large_enough_for_fragmented_idr(self) -> None:
        # The producer and receiver intentionally reserve space for several
        # 256 KiB private records, so a busy asyncio turn cannot cut a large
        # IDR in half before WebRTC packetization starts.
        self.assertGreaterEqual(LOCAL_MEDIA_SOCKET_BUFFER_BYTES, 2 * MAX_FRAGMENT_BYTES)

    def test_terminal_callback_is_idempotent(self) -> None:
        """A closed browser must not retain duplicate media subscriptions."""
        notified: list[str] = []

        async def exercise() -> None:
            with tempfile.TemporaryDirectory(prefix="qsm-browser-terminal.") as directory:
                bridge = BrowserWebRtcBridge(Path(directory), fps=60,
                                              on_terminal=lambda: notified.append("closed"))
                try:
                    bridge._notify_terminal()
                    bridge._notify_terminal()
                    self.assertTrue(bridge.terminal)
                    self.assertEqual(notified, ["closed"])
                finally:
                    await bridge.close()

        asyncio.run(exercise())

    def test_guest_channel_accepts_only_clipboard_operations(self) -> None:
        self.assertEqual(BrowserWebRtcBridge._guest_request(
            '{"op":"qsm_guest_clipboard_get","request_id":"clipboard-1"}'),
            ("clipboard-1", {"op": "clipboard_get"}),
        )
        with self.assertRaises(BridgeError):
            BrowserWebRtcBridge._guest_request(
                '{"op":"qsm_guest_file_list","request_id":"files-1","area":"outgoing"}')

    def test_video_requires_complete_ordered_access_unit_and_recovers_at_first_boundary(self) -> None:
        assembler = _VideoAssembler(60)
        self.assertIsNone(assembler.add(4, 1, PACKET_END, b"late"))
        self.assertIsNone(assembler.add(5, 0, PACKET_FIRST | PACKET_IDR, b"one"))
        unit = assembler.add(5, 1, PACKET_END | PACKET_IDR, b"two")
        self.assertEqual(unit, EncodedUnit(b"onetwo", True, 1500))
        self.assertIsNone(assembler.add(6, 0, PACKET_FIRST, b"a"))
        self.assertIsNone(assembler.add(7, 1, PACKET_END, b"corrupt"))
        self.assertIsNone(assembler.add(8, 0, PACKET_FIRST, b"fresh"))
        self.assertEqual(assembler.add(8, 1, PACKET_END, b"frame"),
                         EncodedUnit(b"freshframe", False, 1500))

    def test_audio_requires_configured_duration_and_monotonic_sequence(self) -> None:
        assembler = _AudioAssembler()
        with self.assertRaises(BridgeError):
            assembler.add(0, 0, PACKET_FIRST | PACKET_END | PACKET_AUDIO, b"opus")
        self.assertIsNone(assembler.add(
            0, 240, PACKET_FIRST | PACKET_END | PACKET_AUDIO | PACKET_CONFIG, b""))
        self.assertEqual(assembler.samples_per_frame, 240)
        self.assertEqual(assembler.add(3, 0, PACKET_FIRST | PACKET_END | PACKET_AUDIO, b"opus"),
                         EncodedUnit(b"opus", False, 240))
        with self.assertRaises(BridgeError):
            assembler.add(2, 0, PACKET_FIRST | PACKET_END | PACKET_AUDIO, b"opus")

    def test_browser_control_schema_is_rewritten_into_fixed_packets(self) -> None:
        from extensions.browser_bridge.qsm_browser_bridge import UnixInputEgress

        packet = UnixInputEgress.encode_browser_message(
            '{"op":"mouse_position","x":20,"y":10,"width":1920,"height":1080}')
        magic, version, opcode, length = INPUT_HEADER.unpack_from(packet)
        self.assertEqual((magic, version, opcode, length),
                         (INPUT_MAGIC, INPUT_VERSION, INPUT_MOUSE_POSITION, 8))
        self.assertEqual(packet[INPUT_HEADER.size:], b"\x00\x14\x00\x0a\x07\x80\x04\x38")

        sequenced_pointer = UnixInputEgress.encode_browser_message(
            '{"op":"mouse_position","x":20,"y":10,"width":1920,"height":1080,"sequence":4294967295}')
        self.assertEqual(INPUT_HEADER.unpack_from(sequenced_pointer),
                         (INPUT_MAGIC, INPUT_VERSION, INPUT_MOUSE_POSITION, 12))
        self.assertEqual(sequenced_pointer[INPUT_HEADER.size:],
                         b"\x00\x14\x00\x0a\x07\x80\x04\x38\xff\xff\xff\xff")

        button = UnixInputEgress.encode_browser_message(
            '{"op":"mouse_button","button":1,"down":true}')
        self.assertEqual(INPUT_HEADER.unpack_from(button)[2], INPUT_MOUSE_BUTTON)
        keyboard = UnixInputEgress.encode_browser_message(
            '{"op":"keyboard","key":30,"down":false,"modifiers":2}')
        self.assertEqual(INPUT_HEADER.unpack_from(keyboard)[2], INPUT_KEYBOARD)
        scroll = UnixInputEgress.encode_browser_message(
            '{"op":"scroll","vertical":-120,"horizontal":0}')
        self.assertEqual(INPUT_HEADER.unpack_from(scroll)[2], INPUT_SCROLL)
        resize = UnixInputEgress.encode_browser_message(
            '{"op":"resize","width":1920,"height":1080,"fps":60}')
        self.assertEqual(INPUT_HEADER.unpack_from(resize),
                         (INPUT_MAGIC, INPUT_VERSION, INPUT_RESIZE, 10))
        self.assertEqual(resize[INPUT_HEADER.size:],
                         b"\x00\x00\x07\x80\x00\x00\x04\x38\x00\x3c")
        # A Retina screen (HiDPI) adds its density, in percent of 96 DPI; the
        # default 100 keeps the old 10-byte record.
        dense = UnixInputEgress.encode_browser_message(
            '{"op":"resize","width":3840,"height":2160,"fps":60,"scale":200}')
        self.assertEqual(INPUT_HEADER.unpack_from(dense), (INPUT_MAGIC, INPUT_VERSION, INPUT_RESIZE, 12))
        self.assertEqual(dense[INPUT_HEADER.size:], b"\x00\x00\x0f\x00\x00\x00\x08\x70\x00\x3c\x00\xc8")
        self.assertEqual(UnixInputEgress.encode_browser_message(
            '{"op":"resize","width":1920,"height":1080,"fps":60,"scale":100}'), resize)

        for raw in (
            '{"op":"mouse_position","x":1920,"y":0,"width":1920,"height":1080}',
            '{"op":"mouse_position","x":20,"y":10,"width":1920,"height":1080,"sequence":4294967296}',
            '{"op":"mouse_button","button":6,"down":true}',
            '{"op":"keyboard","key":30,"down":1,"modifiers":0}',
            '{"op":"scroll","vertical":0,"horizontal":0,"extra":1}',
            '{"op":"resize","width":1919,"height":1080,"fps":60}',
            '{"op":"resize","width":1920,"height":1080,"fps":60,"scale":99}',
            '{"op":"resize","width":1920,"height":1080,"fps":60,"scale":401}',
            '{"op":"resize","width":1920,"height":1080,"fps":60,"scale":2.0}',
            '{"op":"mouse_button","button":1,"down":true,"scale":200}',
            '{"op":"unknown"}',
        ):
            with self.assertRaises(BridgeError):
                UnixInputEgress.encode_browser_message(raw)

    def test_pointer_serial_is_ordered_per_browser_peer(self) -> None:
        """A reopened Console restarts its serial at 0 on a worker that outlived the old one."""
        sent: list[bytes] = []
        egress = UnixInputEgress.__new__(UnixInputEgress)
        egress._send_packet = sent.append  # type: ignore[method-assign]

        def move(order: PointerSequenceFilter, x: int, sequence: int) -> None:
            egress.send_browser_pointer_message(
                f'{{"op":"mouse_position","x":{x},"y":10,"width":1920,"height":1080,"sequence":{sequence}}}',
                order)

        old_console, new_console = PointerSequenceFilter(), PointerSequenceFilter()
        move(old_console, 100, 5000)
        move(old_console, 90, 4999)          # late sample of the same peer: dropped
        move(new_console, 200, 1)            # fresh peer starting over: delivered
        move(new_console, 210, 2)
        move(old_console, 120, 0xFFFF_FFFF - 1)  # half-space back counts as older
        self.assertEqual([INPUT_HEADER.unpack_from(p)[3] for p in sent], [8, 8, 8])
        self.assertEqual([int.from_bytes(p[INPUT_HEADER.size:INPUT_HEADER.size + 2], "big") for p in sent],
                         [100, 200, 210])
        wrap = PointerSequenceFilter()
        self.assertTrue(wrap.accept(0xFFFF_FFFF))
        self.assertTrue(wrap.accept(0))
        self.assertFalse(wrap.accept(0))


class BrowserBridgeAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def assert_control_transport(self, *, bundle_only):
        with tempfile.TemporaryDirectory(prefix='qsm-control-transport.') as directory:
            browser = RTCPeerConnection()
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            browser.addTransceiver('video', direction='recvonly')
            browser.addTransceiver('audio', direction='recvonly')
            control = browser.createDataChannel('qsm-control', ordered=True)
            received = asyncio.get_running_loop().create_future()

            @bridge._pc.on('datachannel')
            def observe(channel):
                @channel.on('message')
                def message(value):
                    if value == 'transport-probe' and not received.done():
                        received.set_result(value)
            try:
                await browser.setLocalDescription(await browser.createOffer())
                offer = browser.localDescription.sdp
                if bundle_only:
                    # A mandatory BUNDLE application must keep the original
                    # transport and still carry real authenticated SCTP data.
                    offer = re.sub(r'm=application \d+ ', 'm=application 0 ', offer)
                    offer += 'a=bundle-only\r\n'
                bridge.start_taps()
                answer = await bridge.answer_offer(offer)
                await browser.setRemoteDescription(RTCSessionDescription(**answer))
                deadline = time.monotonic() + 5
                while control.readyState != 'open' and time.monotonic() < deadline:
                    await asyncio.sleep(.01)
                self.assertEqual(control.readyState, 'open')
                self.assertEqual(browser.connectionState, 'connected')
                self.assertEqual(bridge.connection_state, 'connected')
                for peer in [browser, bridge._pc]:
                    video = next(t for t in peer.getTransceivers() if t.kind == 'video').receiver.transport
                    audio = next(t for t in peer.getTransceivers() if t.kind == 'audio').receiver.transport
                    self.assertIs(video, audio, 'RTP audio/video remain bundled')
                    self.assertEqual(video is peer.sctp.transport, bundle_only)
                control.send('transport-probe')
                self.assertEqual(await asyncio.wait_for(received, 2), 'transport-probe')
                data_transport = bridge._pc.sctp.transport
                media_transport = bridge._pc.getTransceivers()[0].receiver.transport
                await bridge.close()
                self.assertEqual(data_transport.state, 'closed')
                self.assertEqual(media_transport.state, 'closed')
            finally:
                await browser.close()
                await bridge.close()

    async def test_initial_offer_uses_independent_control_and_real_sctp_messages(self):
        await self.assert_control_transport(bundle_only=False)

    async def test_mandatory_application_bundle_keeps_real_sctp_messages(self):
        await self.assert_control_transport(bundle_only=True)

    async def test_frame_metadata_backpressure_does_not_grow_control_history(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            bridge = BrowserWebRtcBridge(Path(directory)); sent = []
            channel = SimpleNamespace(readyState='open', bufferedAmount=16384, send=sent.append)
            bridge._control_channel = channel
            try:
                self.assertFalse(bridge._send_control({'op': 'qsm_video_frame', 'rtp': 1, 'capture': 100}))
                self.assertFalse(sent)
                self.assertTrue(bridge._send_control({'op': 'qsm_input_policy'}))
                channel.bufferedAmount = 0
                self.assertTrue(bridge._send_control({'op': 'qsm_video_frame', 'rtp': 2, 'capture': 200}))
                self.assertEqual(len(sent), 2)
            finally:
                await bridge.close()

    async def test_unresolved_mdns_offer_can_connect_by_authenticated_incoming_checks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-mdns.") as directory:
            browser = RTCPeerConnection()
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            browser.addTransceiver("video", direction="recvonly")
            browser.addTransceiver("audio", direction="recvonly")
            control = browser.createDataChannel("qsm-control", ordered=True)
            try:
                await browser.setLocalDescription(await browser.createOffer())
                lines = browser.localDescription.sdp.splitlines()
                self.assertIn("a=end-of-candidates", lines)
                for index, line in enumerate(lines):
                    if line.startswith("a=candidate:"):
                        parts = line.split()
                        parts[4] = "00000000-0000-4000-8000-000000000001.local"
                        lines[index] = " ".join(parts)
                bridge.start_taps()
                resolver = AsyncMock(return_value=None)
                protocol = type("UnavailableMdns", (), {"resolve": resolver})()
                with patch("aioice.ice.get_or_create_mdns_protocol", AsyncMock(return_value=protocol)):
                    answer = await bridge.answer_offer("\r\n".join(lines) + "\r\n")
                self.assertGreater(resolver.await_count, 0)
                self.assertIn("a=candidate:", answer["sdp"],
                              "unresolved names must not suppress the server's local addresses")
                await browser.setRemoteDescription(RTCSessionDescription(**answer))
                deadline = time.monotonic() + 5
                while control.readyState != "open" and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertEqual(browser.connectionState, "connected")
                self.assertEqual(bridge.connection_state, "connected")
                self.assertEqual(control.readyState, "open")
            finally:
                await browser.close()
                await bridge.close()

    async def test_hevc_answer_repeats_the_browsers_profile_tier_level(self) -> None:
        """libwebrtc matches H265 by profile, tier and level: the answer must echo them."""
        with tempfile.TemporaryDirectory(prefix="qsm-browser-hevc-fmtp.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60, video_codec="hevc")
            browser = RTCPeerConnection()
            try:
                capabilities = RTCRtpSender.getCapabilities("video").codecs
                hevc = [codec for codec in capabilities if codec.mimeType.lower() == "video/h265"]
                video = browser.addTransceiver("video", direction="recvonly")
                video.setCodecPreferences(hevc)
                browser.addTransceiver("audio", direction="recvonly")
                browser.createDataChannel("qsm-control", ordered=True)
                browser.createDataChannel("qsm-pointer", ordered=False, maxRetransmits=0)
                await browser.setLocalDescription(await browser.createOffer())
                sdp = browser.localDescription.sdp
                # Replace the offer's video codec list with Chrome 151's layout:
                # H.264 on 102 with RTX 103 (apt=102), H265 Main on payload type
                # 49 with RTX 50 - below the 96..127 dynamic range - level 6,
                # Main tier, SRST.  103 is therefore a decoy that an answer must
                # not reuse for H265.
                head, video = sdp.split("m=video", 1)
                video, tail = (video.split("\r\nm=", 1) + [""])[:2]
                video_lines = [line for line in video.split("\r\n")
                               if not re.match(r"a=(rtpmap|fmtp|rtcp-fb):", line)]
                video_lines[0] = re.sub(r"^( \d+ [^ ]+ ).*$", r"\g<1>102 103 49 50", video_lines[0])
                video_lines += [
                    "a=rtpmap:102 H264/90000",
                    "a=fmtp:102 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42001f",
                    "a=rtpmap:103 rtx/90000", "a=fmtp:103 apt=102",
                    "a=rtpmap:49 H265/90000", "a=rtcp-fb:49 nack", "a=rtcp-fb:49 nack pli",
                    "a=fmtp:49 level-id=180;profile-id=1;tier-flag=0;tx-mode=SRST",
                    "a=rtpmap:50 rtx/90000", "a=fmtp:50 apt=49",
                ]
                sdp = head + "m=video" + "\r\n".join(video_lines) + "\r\n" + ("m=" + tail if tail else "")
                bridge.start_taps()
                answer = await bridge.answer_offer(sdp)
                self.assertRegex(answer["sdp"], r"m=video \d+ UDP/TLS/RTP/SAVPF 49 50\r\n")
                self.assertIn("a=rtpmap:49 H265/90000\r\n", answer["sdp"])
                self.assertIn("a=rtpmap:50 rtx/90000\r\na=fmtp:50 apt=49\r\n", answer["sdp"])
                self.assertNotIn("a=rtpmap:103", answer["sdp"])
                fmtp = re.search(r"a=fmtp:49 ([^\r\n]*)", answer["sdp"])
                self.assertIsNotNone(fmtp, "the H265 answer must carry an fmtp line")
                parameters = dict(item.split("=", 1) for item in fmtp.group(1).split(";"))
                self.assertEqual(parameters, {"level-id": "180", "profile-id": "1",
                                              "tier-flag": "0", "tx-mode": "SRST"})
            finally:
                await browser.close()
                await bridge.close()
        # An offer without parameters is answered with the encoder's own
        # Main / tier 0 / level 4 description rather than nothing.
        self.assertEqual(_h265_offer_details(
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nc=IN IP4 0.0.0.0\r\na=rtpmap:96 H265/90000\r\n"),
            ({"profile-id": "1", "tier-flag": "0", "level-id": "120", "tx-mode": "SRST"}, 96))

    async def test_hevc_offer_answer_uses_h265_only_when_offered(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-hevc-sdp.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60, video_codec="hevc")
            browser = RTCPeerConnection()
            try:
                hevc = [codec for codec in RTCRtpSender.getCapabilities("video").codecs
                        if codec.mimeType.lower() == "video/h265"]
                self.assertTrue(hevc)
                video = browser.addTransceiver("video", direction="recvonly")
                video.setCodecPreferences(hevc)
                browser.addTransceiver("audio", direction="recvonly")
                browser.createDataChannel("qsm-control", ordered=True)
                browser.createDataChannel("qsm-pointer", ordered=False, maxRetransmits=0)
                offer = await browser.createOffer()
                await browser.setLocalDescription(offer)
                self.assertEqual(BrowserWebRtcBridge.offered_video_codecs(browser.localDescription.sdp),
                                 frozenset({"hevc"}))
                bridge.start_taps()
                answer = await bridge.answer_offer(browser.localDescription.sdp)
                self.assertIn("H265/90000", answer["sdp"])
                self.assertNotIn("H264/90000", answer["sdp"])
            finally:
                await bridge.close()
                await browser.close()

    async def test_rtcp_pli_requests_an_external_worker_idr(self) -> None:
        """Pre-encoded H.264 needs an explicit PLI-to-worker handoff."""
        class Sender:
            def __init__(self) -> None:
                self.feedback: list[object] = []

            async def _handle_rtcp_packet(self, packet: object) -> None:
                self.feedback.append(packet)

        with tempfile.TemporaryDirectory(prefix="qsm-browser-pli.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            requested: list[str] = []
            bridge.input.request_keyframe = lambda: requested.append("idr")  # type: ignore[method-assign]
            sender = Sender()
            try:
                bridge._attach_video_recovery(sender)
                pli = RtcpPsfbPacket(fmt=RTCP_PSFB_PLI, ssrc=1, media_ssrc=2)
                await sender._handle_rtcp_packet(pli)
                self.assertEqual(requested, ["idr"])
                self.assertEqual(sender.feedback, [pli])

                non_pli = RtcpPsfbPacket(fmt=15, ssrc=1, media_ssrc=2)
                await sender._handle_rtcp_packet(non_pli)
                self.assertEqual(requested, ["idr"])
                self.assertEqual(sender.feedback, [pli, non_pli])
                await sender._handle_rtcp_packet(pli)
                self.assertEqual(requested, ["idr"], "a PLI burst must not restart the encoder repeatedly")
                bridge._last_keyframe_request -= 0.3
                await sender._handle_rtcp_packet(pli)
                self.assertEqual(requested, ["idr", "idr"])
            finally:
                await bridge.close()

    async def test_video_and_rtx_are_paced_with_a_bounded_burst(self) -> None:
        from types import SimpleNamespace
        from aiortc.rtp import RtpPacket, HeaderExtensionsMap
        from aiortc.rtcrtpparameters import RTCRtpParameters, RTCRtpHeaderExtensionParameters
        extension_map = HeaderExtensionsMap()
        extension_map.configure(RTCRtpParameters(headerExtensions=[
            RTCRtpHeaderExtensionParameters(id=2, uri="http://www.webrtc.org/experiments/rtp-hdrext/abs-send-time"),
        ]))
        sender = SimpleNamespace(_ssrc=1, _rtx_ssrc=2,
                                 _RTCRtpSender__rtp_header_extensions_map=extension_map)
        pacer = _VideoPacer()
        sent: list[tuple[float, int]] = []

        async def forward(data: bytes) -> None:
            self.assertNotEqual(RtpPacket.parse(data, extension_map).extensions.abs_send_time, 1)
            sent.append((time.monotonic(), len(data) + 64))

        start = time.monotonic()
        for i in range(60):
            packet = RtpPacket(payload_type=102, sequence_number=i, timestamp=1,
                               ssrc=1 if i % 2 else 2, payload=b"x" * 1150)
            packet.extensions.abs_send_time = 1
            await pacer.send(packet.serialize(extension_map), sender, forward)
        total = sum(size for _, size in sent)
        self.assertEqual(pacer.sent_packets, 60)
        self.assertEqual(pacer.sent_bytes, total)
        self.assertGreaterEqual(time.monotonic() - start,
                                (total - pacer._burst) / pacer._rate - .001)
        # Check every observed interval, including after delayed scheduler wakes.
        for first in range(len(sent)):
            for last in range(first, len(sent)):
                elapsed = sent[last][0] - sent[first][0]
                emitted = sum(size for _, size in sent[first:last + 1])
                self.assertLessEqual(emitted, pacer._burst +
                                     elapsed * pacer._rate + 100)

    async def test_video_pacing_rate_follows_configured_encoder_ceiling(self) -> None:
        from types import SimpleNamespace
        from aiortc.rtp import RtpPacket, HeaderExtensionsMap
        sender = SimpleNamespace(_ssrc=1, _rtx_ssrc=2,
                                 _RTCRtpSender__rtp_header_extensions_map=HeaderExtensionsMap())
        packet = RtpPacket(payload_type=102, ssrc=1, payload=b"v" * 1150).serialize()
        elapsed = []
        for bitrate in (2000, 20000):
            pacer = _VideoPacer(bitrate)
            start = time.monotonic()
            async def forward(data: bytes) -> None:
                pass
            for _ in range(40):
                await pacer.send(packet, sender, forward)
            elapsed.append(time.monotonic() - start)
            self.assertEqual(pacer.sent_packets, 40)
            self.assertEqual(pacer._rate, bitrate * 1000 / 8)
        self.assertGreater(elapsed[0], elapsed[1] * 3,
                           "a 20 Mbps setting must not retain the old 8 Mbps pacing ceiling")
        for invalid in (0, 499, 100001, True, "8000"):
            with self.assertRaises(ValueError):
                _VideoPacer(invalid)

    async def test_exact_ui_transmission_credit_preempts_an_encoded_video_burst(self) -> None:
        from types import SimpleNamespace
        from aiortc.rtp import RtpPacket, HeaderExtensionsMap
        clock = [100.0]
        async def advance(seconds):
            clock[0] += seconds + 0.000001
        sender = SimpleNamespace(_ssrc=1, _rtx_ssrc=2,
                                 _RTCRtpSender__rtp_header_extensions_map=HeaderExtensionsMap())
        packet = RtpPacket(payload_type=102, ssrc=1, payload=b"v" * 1150).serialize()
        sent = []
        async def forward(data):
            sent.append(clock[0])
        with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic", side_effect=lambda: clock[0]), \
             patch("extensions.browser_bridge.qsm_browser_bridge.asyncio.sleep", side_effect=advance):
            pacer = _VideoPacer(2000)
            # Idle credit cannot erase a just-sent exact-text burst.
            clock[0] += 10
            pacer.account_auxiliary(12000)
            debt = pacer._tokens
            self.assertLess(debt, 0)
            pacer.set_bitrate(1000)
            self.assertEqual(pacer._tokens, debt, "a rate change retains UI debt")
            start = clock[0]
            await pacer.send(packet, sender, forward)
            self.assertGreaterEqual(sent[0] - start, (len(packet) + 64 - debt) / pacer._rate)

    async def test_video_burst_cannot_exceed_the_shared_wire_rate(self) -> None:
        from types import SimpleNamespace
        from aiortc.rtp import RtpPacket, HeaderExtensionsMap
        clock = [100.0]
        async def advance(seconds):
            clock[0] += seconds + .000001
        sender = SimpleNamespace(_ssrc=1, _rtx_ssrc=2,
                                 _RTCRtpSender__rtp_header_extensions_map=HeaderExtensionsMap())
        packet = RtpPacket(payload_type=102, ssrc=1, payload=b"v" * 1150).serialize()
        async def forward(data):
            pass
        with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic", side_effect=lambda: clock[0]), \
             patch("extensions.browser_bridge.qsm_browser_bridge.asyncio.sleep", side_effect=advance):
            for bitrate in (500, 2000, 8000, 100000):
                pacer = _VideoPacer(bitrate)
                start = clock[0]
                for _ in range(80):
                    await pacer.send(packet, sender, forward)
                # RTP overhead is already charged by send(). Applying an
                # extra25% to the refill rate creates a real routed queue
                # during an IDR even when average raw admission fits.
                wire_bytes_per_second = bitrate * 1000 / 8
                self.assertGreaterEqual(clock[0] - start,
                    (pacer.sent_bytes - pacer._burst) / wire_bytes_per_second - .000001)

    async def test_audio_and_rtcp_bypass_a_waiting_video_packet(self) -> None:
        from types import SimpleNamespace
        from aiortc.rtp import RtpPacket, RtcpSrPacket, RtcpSenderInfo, HeaderExtensionsMap
        sender = SimpleNamespace(_ssrc=1, _rtx_ssrc=2,
                                 _RTCRtpSender__rtp_header_extensions_map=HeaderExtensionsMap())
        pacer = _VideoPacer()
        sent: list[bytes] = []

        async def forward(data: bytes) -> None:
            sent.append(data)

        video = RtpPacket(payload_type=102, ssrc=1, payload=b"v" * 1150).serialize()
        audio = RtpPacket(payload_type=111, ssrc=3, payload=b"audio").serialize()
        rtcp = bytes(RtcpSrPacket(ssrc=1, sender_info=RtcpSenderInfo(
            ntp_timestamp=0, rtp_timestamp=1, packet_count=1, octet_count=1)))
        await pacer._lock.acquire()
        task = asyncio.create_task(pacer.send(video, sender, forward))
        try:
            await asyncio.sleep(0)
            await asyncio.wait_for(pacer.send(audio, sender, forward), .1)
            await asyncio.wait_for(pacer.send(rtcp, sender, forward), .1)
            self.assertEqual(sent, [audio, rtcp])
            self.assertFalse(task.done())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pacer._lock.release()

    @staticmethod
    def _send(path: str, frame: int, fragment: int, flags: int, body: bytes) -> None:
        message = PACKET_HEADER.pack(PACKET_MAGIC, frame, fragment, flags, len(body)) + body
        producer = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            producer.connect(path)
            producer.sendall(message)
        finally:
            producer.close()

    async def test_private_socket_reassembles_encoded_units_without_transcoding(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-bridge.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            video_context, audio_context = bridge.start_taps()
            video_path = video_context.removeprefix("unix:")
            audio_path = audio_context.removeprefix("unix:")
            self._send(video_path, 1, 0, PACKET_FIRST | PACKET_IDR,
                       b"\x00\x00\x00\x01\x67\x42")
            self._send(video_path, 1, 1, PACKET_END | PACKET_IDR,
                       b"\x00\x00\x00\x01\x65\x88")
            self._send(audio_path, 0, 240,
                       PACKET_FIRST | PACKET_END | PACKET_AUDIO | PACKET_CONFIG, b"")
            self._send(audio_path, 0, 0, PACKET_FIRST | PACKET_END | PACKET_AUDIO,
                       b"\xf8\xff\xfe")
            video = await asyncio.wait_for(bridge.video_track.recv(), 2)
            audio = await asyncio.wait_for(bridge.audio_track.recv(), 2)
            self.assertEqual(bytes(video), b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x01\x65\x88")
            self.assertEqual((video.pts, video.dts, video.time_base), (0, 0, VIDEO_TIME_BASE))
            self.assertTrue(video.is_keyframe)
            self.assertEqual(bytes(audio), b"\xf8\xff\xfe")
            self.assertEqual((audio.pts, audio.dts, audio.time_base), (0, 0, AUDIO_TIME_BASE))
            self.assertEqual(bridge.ingress.audio_samples_per_frame, 240)
            bridge.ingress.raise_if_failed()

            # aiortc's H.264 pack path receives the av.Packet directly. Its
            # result contains the source NAL; no decoded VideoFrame is ever
            # supplied to an encoder.
            payloads, timestamp = H264Encoder().pack(video)
            self.assertGreaterEqual(len(payloads), 1)
            self.assertEqual(timestamp, 0)
            self.assertTrue(any(payload.endswith(b"\x65\x88") for payload in payloads))
            await bridge.close()

    async def test_private_video_tap_publishes_display1_cursor_without_video_frame(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-cursor.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            try:
                video_context, _audio_context = bridge.start_taps()
                video_path = video_context.removeprefix("unix:")
                # QEMU Display1 uses BGRA bytes for its native little-endian
                # pixman ARGB cursor. This must not be mistaken for an H.264
                # access unit or wait for one to reach the bridge.
                pixels = bytes((0x11, 0x22, 0x33, 0xff) * 4)
                shape = CURSOR_HEADER.pack(
                    CURSOR_VERSION, CURSOR_VISIBLE | CURSOR_HAS_SHAPE,
                    7, 0x1234, 120, 80, 2, 2, 0, 1) + pixels
                self._send(video_path, 1, 0, PACKET_FIRST | PACKET_END | PACKET_CURSOR, shape)
                deadline = time.monotonic() + 2
                while bridge._latest_cursor is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                cursor = bridge._latest_cursor
                self.assertIsNotNone(cursor)
                assert cursor is not None
                self.assertEqual((cursor.sequence, cursor.shape_id, cursor.x, cursor.y),
                                 (7, 0x1234, 120, 80))
                self.assertTrue(cursor.visible)
                self.assertEqual((cursor.width, cursor.height, cursor.hotspot_x, cursor.hotspot_y),
                                 (2, 2, 0, 1))
                self.assertEqual(cursor.bgra, pixels)

                movement = CURSOR_HEADER.pack(
                    CURSOR_VERSION, CURSOR_VISIBLE, 8, 0x1234, 121, 81, 2, 2, 0, 1)
                self._send(video_path, 2, 0, PACKET_FIRST | PACKET_END | PACKET_CURSOR, movement)
                deadline = time.monotonic() + 2
                while (bridge._latest_cursor is None or bridge._latest_cursor.sequence != 8) and \
                        time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertIsNotNone(bridge._latest_cursor)
                self.assertEqual((bridge._latest_cursor.sequence, bridge._latest_cursor.x,
                                  bridge._latest_cursor.y), (8, 121, 81))
                bridge.ingress.raise_if_failed()
            finally:
                await bridge.close()

    async def test_a_hidpi_cursor_larger_than_64_pixels_is_published(self) -> None:
        # VM 104 (macOS on a 2880x1800 panel) defines a 56x80 arrow. Refused,
        # it made every later movement wait for a definition that never came:
        # the console showed no pointer at all.
        with tempfile.TemporaryDirectory(prefix="qsm-browser-cursor.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            try:
                video_context, _audio_context = bridge.start_taps()
                video_path = video_context.removeprefix("unix:")
                pixels = bytes((0x11, 0x22, 0x33, 0xff) * (56 * 80))
                shape = CURSOR_HEADER.pack(
                    CURSOR_VERSION, CURSOR_VISIBLE | CURSOR_HAS_SHAPE, 1, 0x77, 848, 992, 56, 80, 10, 10) + pixels
                self._send(video_path, 1, 0, PACKET_FIRST | PACKET_END | PACKET_CURSOR, shape)
                movement = CURSOR_HEADER.pack(CURSOR_VERSION, CURSOR_VISIBLE, 2, 0x77, 1472, 868, 56, 80, 10, 10)
                self._send(video_path, 2, 0, PACKET_FIRST | PACKET_END | PACKET_CURSOR, movement)
                deadline = time.monotonic() + 2
                while (bridge._latest_cursor is None or bridge._latest_cursor.sequence != 2) and \
                        time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertIsNotNone(bridge._latest_cursor)
                self.assertEqual((bridge._latest_cursor.x, bridge._latest_cursor.y,
                                  bridge._latest_cursor.width, bridge._latest_cursor.height), (1472, 868, 56, 80))
                bridge.ingress.raise_if_failed()
            finally:
                await bridge.close()

    # Contract UIINFO-REFUSAL-1, worker record (src/core/ui_info_result.hpp):
    # u8 version 1, u8 result (1 Invalid, 2 Unsupported, 3 Failed),
    # u32 width, u32 height, u8 name length, name, u8 reason length, reason.
    UI_INFO_PACKET = 0x00000800

    @staticmethod
    def _ui_info_record(code: int, width: int, height: int, name: bytes, reason: bytes) -> bytes:
        return (bytes((1, code)) + width.to_bytes(4, "big") + height.to_bytes(4, "big") +
                bytes((len(name),)) + name + bytes((len(reason),)) + reason)

    class _Control:
        readyState = "open"
        bufferedAmount = 0

        def __init__(self):
            self.messages = []

        def send(self, data):
            self.messages.append(json.loads(data))

        def results(self):
            return [m for m in self.messages if m.get("op") == "qsm_resize_result"]

    async def _wait_results(self, channel, count: int) -> list:
        deadline = time.monotonic() + 2
        while len(channel.results()) < count and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        return channel.results()

    async def test_display_size_refusal_reaches_the_console_by_error_name(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-ui-info.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            channel = self._Control()
            bridge._control_channel = channel
            try:
                video_context, _audio_context = bridge.start_taps()
                video_path = video_context.removeprefix("unix:")
                flags = PACKET_FIRST | PACKET_END | self.UI_INFO_PACKET
                self._send(video_path, 1, 0, flags, self._ui_info_record(
                    1, 1630, 572, b"org.qemu.Display1.Error.Invalid",
                    b"1630x572 refused: no matching device mode"))
                self._send(video_path, 2, 0, flags, self._ui_info_record(
                    2, 1200, 700, b"org.qemu.Display1.Error.Unsupported", b"SetUIInfo is not supported"))
                self._send(video_path, 3, 0, flags, self._ui_info_record(
                    3, 1000, 600, b"org.qemu.Display1.Error.Failed", b""))
                results = await self._wait_results(channel, 3)
                self.assertEqual(results, [
                    {"op": "qsm_resize_result", "result": "refused", "width": 1630, "height": 572,
                     "error": "org.qemu.Display1.Error.Invalid",
                     "message": "1630x572 refused: no matching device mode"},
                    {"op": "qsm_resize_result", "result": "unsupported", "width": 1200, "height": 700,
                     "error": "org.qemu.Display1.Error.Unsupported",
                     "message": "SetUIInfo is not supported"},
                    {"op": "qsm_resize_result", "result": "failed", "width": 1000, "height": 600,
                     "error": "org.qemu.Display1.Error.Failed", "message": ""},
                ])
                bridge.ingress.raise_if_failed()
                # The record is not a picture: nothing reached the video track.
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(bridge.video_track.recv(), 0.2)

                # Text that a status line could not show literally is a
                # malformed local record, not a message.
                self._send(video_path, 4, 0, flags, self._ui_info_record(
                    1, 1630, 572, b"org.qemu.Display1.Error.Invalid", b"bad\ntext"))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        bridge.ingress.raise_if_failed()
                    except BridgeError:
                        break
                    await asyncio.sleep(0.01)
                with self.assertRaises(BridgeError):
                    bridge.ingress.raise_if_failed()
                self.assertEqual(len(channel.results()), 3)
            finally:
                await bridge.close()

    async def test_shared_display_size_result_reaches_every_open_console(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-ui-info-fanout.") as directory:
            source = SharedMediaIngress(Path(directory), asyncio.get_running_loop(), fps=60)
            source.start()
            first = BrowserWebRtcBridge(Path(directory) / "first", fps=60, shared_media=source)
            second = BrowserWebRtcBridge(Path(directory) / "second", fps=60, shared_media=source)
            first_channel, second_channel = self._Control(), self._Control()
            first._control_channel, second._control_channel = first_channel, second_channel
            flags = PACKET_FIRST | PACKET_END | self.UI_INFO_PACKET
            try:
                self._send(os.fspath(source.video_path), 1, 0, flags, self._ui_info_record(
                    1, 1630, 572, b"org.qemu.Display1.Error.Invalid", b"1630x572 refused"))
                self.assertEqual(len(await self._wait_results(first_channel, 1)), 1)
                self.assertEqual(len(await self._wait_results(second_channel, 1)), 1)
                self.assertEqual(first_channel.results(), second_channel.results())
                await first.close()
                self._send(os.fspath(source.video_path), 2, 0, flags, self._ui_info_record(
                    2, 1200, 700, b"org.qemu.Display1.Error.Unsupported", b""))
                self.assertEqual(len(await self._wait_results(second_channel, 2)), 2)
                self.assertEqual(len(first_channel.results()), 1, "a closed console is unsubscribed")
                source.raise_if_failed()
            finally:
                await first.close()
                await second.close()
                source.close()

    # The worker's display state (tools/qsm_direct_media_worker.cpp,
    # packet_display): u8 version 1, u8 state (bit 0: the picture is black).
    @staticmethod
    def _display_states(channel) -> list:
        return [m for m in channel.messages if m.get("op") == "qsm_display_state"]

    async def _wait_display_states(self, channel, count: int) -> list:
        deadline = time.monotonic() + 2
        while len(self._display_states(channel)) < count and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        return self._display_states(channel)

    async def test_a_black_guest_picture_reaches_the_console_as_display_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-display.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            channel = self._Control()
            bridge._control_channel = channel
            flags = PACKET_FIRST | PACKET_END | PACKET_DISPLAY
            try:
                video_context, _audio_context = bridge.start_taps()
                video_path = video_context.removeprefix("unix:")
                self._send(video_path, 1, 0, flags, bytes((1, 1)))
                self._send(video_path, 2, 0, flags, bytes((1, 1)))
                self._send(video_path, 3, 0, flags, bytes((1, 0)))
                states = await self._wait_display_states(channel, 2)
                self.assertEqual(states, [
                    {"op": "qsm_display_state", "version": 1, "dark": True},
                    {"op": "qsm_display_state", "version": 1, "dark": False},
                ], "only a changed state is sent")
                # The record is not a picture: nothing reached the video track.
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(bridge.video_track.recv(), 0.2)
                bridge.ingress.raise_if_failed()
                # An unknown version or state bit is a malformed local record.
                self._send(video_path, 4, 0, flags, bytes((1, 2)))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        bridge.ingress.raise_if_failed()
                    except BridgeError:
                        break
                    await asyncio.sleep(0.01)
                with self.assertRaises(BridgeError):
                    bridge.ingress.raise_if_failed()
                self.assertEqual(len(self._display_states(channel)), 2)
            finally:
                await bridge.close()

    def test_display_state_record_is_strict(self) -> None:
        flags = PACKET_FIRST | PACKET_END | PACKET_DISPLAY
        self.assertIs(UnixTapIngress.decode_display(flags, 0, bytes((1, 1))), True)
        self.assertIs(UnixTapIngress.decode_display(flags, 0, bytes((1, 0))), False)
        for bad_flags, fragment, data in ((flags, 0, bytes((2, 1))), (flags, 0, bytes((1, 1, 0))),
                                          (flags, 0, bytes((1,))), (flags, 1, bytes((1, 1))),
                                          (flags | PACKET_IDR, 0, bytes((1, 1))), (flags, 0, bytes((1, 0x81)))):
            with self.assertRaises(BridgeError):
                UnixTapIngress.decode_display(bad_flags, fragment, data)

    async def test_a_console_that_joins_later_gets_the_last_display_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-display-fanout.") as directory:
            source = SharedMediaIngress(Path(directory), asyncio.get_running_loop(), fps=60)
            source.start()
            first = BrowserWebRtcBridge(Path(directory) / "first", fps=60, shared_media=source)
            first_channel = self._Control()
            first._control_channel = first_channel
            second = None
            flags = PACKET_FIRST | PACKET_END | PACKET_DISPLAY
            try:
                self.assertIsNone(first._display_state()["dark"], "unknown before the worker's first frame")
                self._send(os.fspath(source.video_path), 1, 0, flags, bytes((1, 1)))
                self.assertEqual(len(await self._wait_display_states(first_channel, 1)), 1)
                # The worker sends a state only when it changes: a console
                # opened while the guest sleeps still learns it.
                second = BrowserWebRtcBridge(Path(directory) / "second", fps=60, shared_media=source)
                self.assertEqual(second._display_state(), {"op": "qsm_display_state", "version": 1, "dark": True})
                await first.close()
                self._send(os.fspath(source.video_path), 2, 0, flags, bytes((1, 0)))
                deadline = time.monotonic() + 2
                while second._display_dark is not False and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertIs(second._display_dark, False)
                self.assertEqual(len(self._display_states(first_channel)), 1, "a closed console is unsubscribed")
                source.raise_if_failed()
            finally:
                await first.close()
                if second is not None:
                    await second.close()
                source.close()

    async def test_duplicate_scanout_cursor_is_bounded_and_lost_final_position_is_refreshed(self) -> None:
        class Channel:
            readyState = "open"
            bufferedAmount = 0
            def __init__(self):
                self.messages = []
            def send(self, data):
                self.messages.append(json.loads(data))

        with tempfile.TemporaryDirectory(prefix="qsm-browser-cursor-rate.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            channel = Channel()
            bridge._cursor_channel = channel
            cursor = GuestCursor(sequence=1, shape_id=0, visible=True, x=120, y=80,
                                 width=0, height=0, hotspot_x=0, hotspot_y=0, bgra=b"")
            try:
                with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic", return_value=10):
                    for seq in range(1, 501):
                        bridge._receive_cursor(replace(cursor, sequence=seq))
                    self.assertEqual(len(channel.messages), 1)
                    bridge._receive_cursor(replace(cursor, sequence=501, x=121))
                    self.assertEqual(len(channel.messages), 2, "real movement is immediate")
                # No new scanout or pointer event is required for repair.
                with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic", return_value=10.25):
                    bridge._publish_cursor()
                    self.assertEqual(len(channel.messages), 3)
                    self.assertEqual(channel.messages[-1], channel.messages[-2])
                    channel.bufferedAmount = 1024
                    bridge._receive_cursor(replace(cursor, sequence=502, visible=False))
                    self.assertEqual(len(channel.messages), 3)
                    channel.bufferedAmount = 0
                    bridge._publish_cursor()
                    self.assertFalse(channel.messages[-1]["visible"])
            finally:
                await bridge.close()

    async def test_cursor_images_are_trimmed_and_defined_once(self) -> None:
        class Channel:
            readyState = "open"
            bufferedAmount = 0
            def __init__(self):
                self.messages = []
            def send(self, data):
                self.messages.append(json.loads(data))

        def image(x: int, y: int, size: int = 4) -> bytes:
            """A 64x64 buffer whose only visible pixels are a square at (x, y)."""
            pixels = bytearray(64 * 64 * 4)
            for row in range(y, y + size):
                for column in range(x, x + size):
                    pixels[(row * 64 + column) * 4:(row * 64 + column + 1) * 4] = b"\x10\x20\x30\xff"
            return bytes(pixels)

        def cursor(shape_id: int, pixels: bytes, hotspot=(10, 20)) -> GuestCursor:
            return GuestCursor(sequence=shape_id, shape_id=shape_id, visible=True, x=shape_id, y=7, width=64, height=64,
                               hotspot_x=hotspot[0], hotspot_y=hotspot[1], bgra=pixels)

        with tempfile.TemporaryDirectory(prefix="qsm-browser-cursor-cache.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            control, positions = Channel(), Channel()
            bridge._control_channel, bridge._cursor_channel = control, positions
            bridge._ui_peer.version = 7
            arrow, hand = image(10, 20), image(30, 30)
            try:
                bridge._receive_cursor(cursor(1, arrow))
                bridge._receive_cursor(cursor(2, hand))
                self.assertEqual([m["shape_id"] for m in control.messages], [1, 2])
                first = control.messages[0]
                self.assertEqual((first["width"], first["height"], first["hotspot_x"], first["hotspot_y"]), (4, 4, 0, 0))
                self.assertEqual(base64.b64decode(first["bgra_b64"]), b"\x10\x20\x30\xff" * 16)
                # A hotspot outside the visible pixels stays inside the image: a viewer requires it.
                self.assertEqual((control.messages[1]["width"], control.messages[1]["hotspot_x"], control.messages[1]["hotspot_y"]), (24, 0, 0))
                # The worker numbers every change; the image is already in the viewer.
                bridge._receive_cursor(cursor(3, arrow))
                bridge._receive_cursor(cursor(4, hand))
                self.assertEqual(len(control.messages), 2)
                self.assertEqual([m["shape_id"] for m in positions.messages], [1, 2, 1, 2])
                # Movement of the current image keeps its id without another lookup.
                bridge._receive_cursor(replace(cursor(4, hand), x=99))
                self.assertEqual(positions.messages[-1]["shape_id"], 2)

                # Eviction mirrors the viewer, so an image it dropped is defined again.
                for n in range(VIEWER_CURSOR_SHAPES):
                    bridge._receive_cursor(cursor(10 + n, image(n % 60, 0, 1 + n // 60)))
                sent = len(control.messages)
                bridge._receive_cursor(cursor(100, arrow))
                self.assertEqual(len(control.messages), sent + 1)
                self.assertEqual(positions.messages[-1]["shape_id"], 100)

                # An older viewer keeps only four.
                bridge._viewer_cursors.clear()
                bridge._ui_peer.version = 6
                for n in range(5):
                    bridge._receive_cursor(cursor(200 + n, image(n, 0)))
                self.assertEqual(len(bridge._viewer_cursors), OLD_VIEWER_CURSOR_SHAPES)
                sent = len(control.messages)
                bridge._receive_cursor(cursor(300, image(0, 0)))
                self.assertEqual(len(control.messages), sent + 1)

                # An invisible image has no pixels to keep but must stay a valid shape.
                self.assertEqual(_trim_cursor(cursor(400, bytes(64 * 64 * 4), (5, 6)))[:4], (1, 1, 0, 0))
            finally:
                await bridge.close()

    async def test_nearly_empty_picture_does_not_wait_behind_exact_tile_debt(self) -> None:
        from types import SimpleNamespace
        from aiortc.rtp import RtpPacket, HeaderExtensionsMap
        clock = [100.0]
        sent = []
        async def advance(seconds):
            clock[0] += seconds + .000001
        async def forward(data):
            sent.append((clock[0], len(data)))
        sender = SimpleNamespace(_ssrc=1, _rtx_ssrc=2,
                                 _RTCRtpSender__rtp_header_extensions_map=HeaderExtensionsMap())
        stamp = RtpPacket(payload_type=102, ssrc=1, payload=b"v" * 65).serialize()
        picture = RtpPacket(payload_type=102, ssrc=1, payload=b"v" * 1150).serialize()
        with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic", side_effect=lambda: clock[0]), \
             patch("extensions.browser_bridge.qsm_browser_bridge.asyncio.sleep", side_effect=advance):
            pacer = _VideoPacer(1000)
            pacer.account_auxiliary(60000)
            debt = pacer._tokens
            start = clock[0]
            await pacer.send(stamp, sender, forward)
            self.assertEqual(sent[-1][0], start)
            # It still pays, and anything larger still waits for the whole debt.
            self.assertEqual(pacer._tokens, debt - len(stamp) - 64)
            await pacer.send(picture, sender, forward)
            self.assertGreaterEqual(sent[-1][0] - start, -debt / pacer._rate)

    async def test_one_worker_media_ingress_fans_out_to_two_browser_tracks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-fanout.") as directory:
            source = SharedMediaIngress(Path(directory), asyncio.get_running_loop(), fps=60)
            source.start()
            first_video, _first_audio = source.subscribe()
            try:
                self._send(os.fspath(source.video_path), 1, 0, PACKET_FIRST | PACKET_IDR,
                           b"\x00\x00\x00\x01\x67\x42")
                self._send(os.fspath(source.video_path), 1, 1, PACKET_END | PACKET_IDR,
                           b"\x00\x00\x00\x01\x65\x88")
                first = await asyncio.wait_for(first_video.recv(), 2)
                # A viewer can join long after the worker. It must receive a
                # complete IDR with the repeated SPS/PPS immediately, not
                # wait for a later keyframe after undecodable P-frames.
                second_video, _second_audio = source.subscribe()
                second = await asyncio.wait_for(second_video.recv(), 2)
                expected = b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x01\x65\x88"
                self.assertEqual(bytes(first), expected)
                self.assertEqual(bytes(second), expected)
                self.assertTrue(first.is_keyframe)
                self.assertTrue(second.is_keyframe)
                source.raise_if_failed()
            finally:
                source.close()

    async def test_cached_shared_cursor_is_safe_during_bridge_construction(self) -> None:
        """A new viewer must accept the cursor published before it connected.

        ``_CursorFanout.subscribe`` deliberately replays latest state
        synchronously.  This covers the production path where a running VM
        has already emitted Display1 cursor data before PVE creates the
        browser WebRTC bridge.
        """
        with tempfile.TemporaryDirectory(prefix="qsm-browser-cached-cursor.") as directory:
            source = SharedMediaIngress(Path(directory), asyncio.get_running_loop(), fps=60)
            source.start()
            bridge: BrowserWebRtcBridge | None = None
            try:
                cached = GuestCursor(
                    sequence=9, shape_id=0x1234, visible=True, x=320, y=240,
                    width=1, height=1, hotspot_x=0, hotspot_y=0,
                    bgra=b"\x00\x00\x00\xff",
                )
                source._cursors.put_nowait(cached)  # cached source state, as from Display1
                bridge = BrowserWebRtcBridge(Path(directory) / "viewer", fps=60,
                                              shared_media=source)
                self.assertEqual(bridge._latest_cursor, cached)
                self.assertFalse(bridge._closed)
            finally:
                if bridge is not None:
                    await bridge.close()
                source.close()

    async def test_private_input_socket_accepts_one_same_uid_receiver(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-input.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            bridge.start_taps()
            receiver = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                receiver.connect(bridge.input_context.removeprefix("unix:"))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    bridge.input.raise_if_failed()
                    bridge.input.send_browser_message(
                        '{"op":"mouse_button","button":1,"down":true}')
                    receiver.settimeout(0.1)
                    try:
                        packet = receiver.recv(64)
                        break
                    except TimeoutError:
                        await asyncio.sleep(0.01)
                else:
                    self.fail("browser input receiver did not receive a packet")
                self.assertEqual(INPUT_HEADER.unpack_from(packet),
                                 (INPUT_MAGIC, INPUT_VERSION, INPUT_MOUSE_BUTTON, 2))
                self.assertEqual(packet[INPUT_HEADER.size:], b"\x01\x01")
                bridge.input.request_keyframe()
                packet = receiver.recv(64)
                self.assertEqual(INPUT_HEADER.unpack_from(packet),
                                 (INPUT_MAGIC, INPUT_VERSION, INPUT_KEYFRAME_REQUEST, 0))
                bridge.input.send_browser_pointer_message(
                    '{"op":"mouse_position","x":20,"y":10,"width":1920,"height":1080}')
                packet = receiver.recv(64)
                self.assertEqual(INPUT_HEADER.unpack_from(packet),
                                 (INPUT_MAGIC, INPUT_VERSION, INPUT_MOUSE_POSITION, 8))
                with self.assertRaises(BridgeError):
                    bridge.input.send_browser_pointer_message(
                        '{"op":"mouse_button","button":1,"down":true}')
            finally:
                receiver.close()
                await bridge.close()

    async def test_offer_answer_is_h264_opus_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-sdp.") as directory:
            browser = RTCPeerConnection()
            browser.addTransceiver("video", direction="recvonly")
            browser.addTransceiver("audio", direction="recvonly")
            browser.createDataChannel("qsm-control", ordered=True)
            browser.createDataChannel("qsm-pointer", ordered=False, maxRetransmits=0)
            server_channels: dict[str, object] = {}

            @browser.on("datachannel")
            def on_datachannel(channel: object) -> None:
                server_channels[str(getattr(channel, "label", ""))] = channel
            try:
                offer = await browser.createOffer()
                await browser.setLocalDescription(offer)
                bridge = BrowserWebRtcBridge(Path(directory), fps=60)
                bridge.start_taps()
                answer = await bridge.answer_offer(browser.localDescription.sdp)
                self.assertEqual(answer["type"], "answer")
                self.assertIn("H264/90000", answer["sdp"])
                # Keep RTP retransmission alongside H.264.  A browser NACK
                # must be repaired as a fresh RTX packet rather than waiting
                # for a full IDR after every individual UDP loss.
                self.assertIn("rtx/90000", answer["sdp"])
                self.assertRegex(answer["sdp"], r"a=fmtp:\d+ apt=\d+")
                self.assertIn("opus/48000", answer["sdp"])
                await browser.setRemoteDescription(RTCSessionDescription(**answer))
                deadline = time.monotonic() + 3
                while "qsm-guest-cursor" not in server_channels and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertIn("qsm-guest-cursor", server_channels)
                # Receipt diagnostics use a separate authenticated history;
                # a later display ACK cannot replace its network-age baseline.
                bridge._video_received.sent(123,10000)
                bridge._video_presentation.sent(123,10000)
                channel = server_channels['qsm-guest-cursor']
                channel.send(json.dumps({'op':'qsm_video_received','rtp':123}))
                deadline = time.monotonic()+2
                while bridge not in bridge._video_rate._receivers and time.monotonic()<deadline:
                    await asyncio.sleep(.01)
                state = bridge._video_rate._receivers[bridge]
                self.assertEqual(state.feedback_kind,'received')
                serial = state.presented_serial
                channel.send(json.dumps({'op':'qsm_video_presented','rtp':123}))
                channel.send(json.dumps({'op':'qsm_video_received','rtp':124}))
                channel.send(json.dumps({'op':'qsm_video_received','rtp':True}))
                channel.send(json.dumps({'op':'qsm_video_received','rtp':123,'key':42}))
                await asyncio.sleep(.05)
                self.assertEqual(state.presented_serial,serial)
                self.assertEqual(state.feedback_kind,'received')
                with self.assertRaisesRegex(BridgeError, "already consumed"):
                    await bridge.answer_offer(browser.localDescription.sdp)
                await bridge.close()
            finally:
                await browser.close()

    async def test_offer_is_bounded_and_not_a_browser_authority_channel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-invalid.") as directory:
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            bridge.start_taps()
            with self.assertRaises(BridgeError):
                await bridge.answer_offer("x\x00y")
            with self.assertRaises(BridgeError):
                await bridge.answer_offer("x" * (128 * 1024 + 1))
            await bridge.close()

    async def test_h264_capability_is_checked_before_a_session_is_consumed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qsm-browser-codec.") as directory:
            incompatible = RTCPeerConnection()
            video_only = RTCPeerConnection()
            compatible = RTCPeerConnection()
            bridge = BrowserWebRtcBridge(Path(directory), fps=60)
            bridge.start_taps()
            try:
                video = incompatible.addTransceiver("video", direction="recvonly")
                vp8 = [codec for codec in RTCRtpSender.getCapabilities("video").codecs
                       if codec.mimeType.lower() == "video/vp8"]
                self.assertTrue(vp8)
                video.setCodecPreferences(vp8)
                rejected_offer = await incompatible.createOffer()
                await incompatible.setLocalDescription(rejected_offer)
                with self.assertRaisesRegex(BridgeError, "does not offer WebRTC H.264"):
                    await bridge.answer_offer(incompatible.localDescription.sdp)

                video_only.addTransceiver("video", direction="recvonly")
                no_audio_offer = await video_only.createOffer()
                await video_only.setLocalDescription(no_audio_offer)
                with self.assertRaisesRegex(BridgeError, "does not offer WebRTC Opus"):
                    await bridge.answer_offer(video_only.localDescription.sdp)

                compatible.addTransceiver("video", direction="recvonly")
                compatible.addTransceiver("audio", direction="recvonly")
                accepted_offer = await compatible.createOffer()
                await compatible.setLocalDescription(accepted_offer)
                answer = await bridge.answer_offer(compatible.localDescription.sdp)
                self.assertEqual(answer["type"], "answer")
                await compatible.setRemoteDescription(RTCSessionDescription(**answer))
            finally:
                await bridge.close()
                await incompatible.close()
                await video_only.close()
                await compatible.close()


class PacketTrackTests(unittest.IsolatedAsyncioTestCase):
    async def test_delayed_codec_refresh_keeps_the_existing_prediction_chain_live(self):
        track = _PacketTrack('video', maximum_queue=4)
        track.put_nowait(EncodedUnit(b'initial-IDR', True, 1500))
        await track.recv()
        track.require_confirmed_refresh(7, 1050)
        # A worker can keep producing valid predictive pictures during its
        # codec reset quiet period. A request alone cannot retire that chain.
        for n in range(8):
            payload = b'old-rate-P' + bytes([n])
            track.put_nowait(EncodedUnit(payload, False, 1500,
                              refresh_token=7, codec_bitrate=2450))
            packet = await asyncio.wait_for(track.recv(), .03)
            self.assertEqual(bytes(packet), payload)
            self.assertEqual(track.current_recovery_serial, 0)
            self.assertEqual(track._refresh_token, 7)
        track.put_nowait(EncodedUnit(b'queued-old-P', False, 1500))
        track.put_nowait(EncodedUnit(b'confirmed-IDR', True, 1500,
                          refresh_token=7, codec_bitrate=1050))
        packet = await asyncio.wait_for(track.recv(), .03)
        self.assertEqual(bytes(packet), b'confirmed-IDR')
        self.assertEqual(track.current_recovery_serial, 1)
        self.assertEqual(track._refresh_token, 0)
        self.assertEqual(track.dropped_units, 1)
        track.end_nowait()

    async def test_confirmed_refresh_accepts_fresh_full_desktop_fallback_without_reducing_quality(self):
        track = _PacketTrack('video', maximum_queue=4)
        track.require_confirmed_refresh(7, 1050)
        track.put_nowait(EncodedUnit(b'full-desktop-IDR', True, 1500, capture=100,
                          region=(1280, 768, 0, 0, 1280, 768), refresh_token=7, codec_bitrate=8000))
        packet = await asyncio.wait_for(track.recv(), .03)
        self.assertEqual(bytes(packet), b'full-desktop-IDR')
        self.assertEqual(track._refresh_token, 0)
        track.end_nowait()

    async def test_only_a_confirmed_refresh_retires_queued_frames_and_keeps_media_time(self):
        track = _PacketTrack('video', maximum_queue=4)
        track.put_nowait(EncodedUnit(b'initial', True, 1500, capture=100))
        await track.recv()
        track.put_nowait(EncodedUnit(b'old-P', False, 1500, capture=100))
        track.require_confirmed_refresh(7, 1050)
        for data, key, token, rate in [(b'old-IDR', True, 6, 1050), (b'old-rate', True, 7, 5600),
                                        (b'new-P', False, 7, 1050)]:
            track.put_nowait(EncodedUnit(data, key, 1500, capture=100, refresh_token=token, codec_bitrate=rate))
        self.assertEqual(track._queue.qsize(), 4)
        self.assertEqual(track._refresh_token, 7)
        # No new damage is needed for a still desktop; the token fences repair.
        track.put_nowait(EncodedUnit(b'fresh-IDR', True, 1500, capture=100, refresh_token=7, codec_bitrate=1050))
        packet = await asyncio.wait_for(track.recv(), .03)
        self.assertEqual(bytes(packet), b'fresh-IDR')
        self.assertEqual(packet.pts, 7500)
        self.assertEqual(track.current_recovery_serial, 1)
        track.end_nowait()

    async def test_unfinished_refresh_falls_back_only_at_an_independent_picture(self):
        track = _PacketTrack('video', maximum_queue=4)
        track.require_confirmed_refresh(7, 1050)
        track._refresh_deadline = time.monotonic() - .1
        track.put_nowait(EncodedUnit(b'P', False, 1500))
        self.assertTrue(track._queue.empty())
        track.put_nowait(EncodedUnit(b'fallback-IDR', True, 1500))
        packet = await asyncio.wait_for(track.recv(), .03)
        self.assertEqual(bytes(packet), b'fallback-IDR')
        track.end_nowait()

    async def test_short_video_burst_keeps_the_complete_prediction_chain(self) -> None:
        track = _PacketTrack("video", maximum_queue=4)
        for n in range(4):
            track.put_nowait(EncodedUnit(bytes([n]), n == 0, 1500))
        packets = [await track.recv() for _ in range(4)]
        self.assertEqual([bytes(p) for p in packets], [bytes([n]) for n in range(4)])
        self.assertEqual([p.pts for p in packets], [0, 1500, 3000, 4500])
        self.assertEqual(track.dropped_units, 0)

    async def test_video_overrun_waits_for_idr_and_preserves_elapsed_media_time(self) -> None:
        track = _PacketTrack("video", maximum_queue=2)
        requested = []
        track.on_keyframe_required = lambda: requested.append(True)
        track.put_nowait(EncodedUnit(b"I0", True, 1500))
        await track.recv()
        for payload in (b"P1", b"P2", b"P3", b"P4"):
            track.put_nowait(EncodedUnit(payload, False, 1500))
        self.assertEqual(requested, [True], "one overflow must request one recovery, not an IDR storm")
        self.assertTrue(track._queue.empty(), "dependent P-frames must not escape after a reference drop")
        track.put_nowait(EncodedUnit(b"I5", True, 1500))
        packet = await track.recv()
        self.assertEqual(bytes(packet), b"I5")
        self.assertTrue(packet.is_keyframe)
        self.assertEqual(packet.pts, 7500)
        track.put_nowait(EncodedUnit(b"P6", False, 1500))
        self.assertEqual(bytes(await track.recv()), b"P6")

    async def test_recent_pli_throttle_does_not_consume_a_recovery_retry(self) -> None:
        clock = [100.0]
        requested = []
        with tempfile.TemporaryDirectory() as directory:
            bridge = BrowserWebRtcBridge(Path(directory))
            bridge.input.request_keyframe = lambda: requested.append(clock[0])
            track = _PacketTrack("video", maximum_queue=4)
            track.on_keyframe_required = bridge._request_video_keyframe
            try:
                with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic", side_effect=lambda: clock[0]):
                    bridge._request_video_keyframe()
                    clock[0] = 100.1
                    track.put_nowait(EncodedUnit(b"broken P", False, 1500))
                    self.assertEqual(requested, [100.0])
                    clock[0] = 100.3
                    track.put_nowait(EncodedUnit(b"still broken P", False, 1500))
                    self.assertEqual(requested, [100.0, 100.3],
                                     "a throttled request must retry after the bridge's250ms guard")
                    clock[0] = 100.35
                    track.put_nowait(EncodedUnit(b"another broken P", False, 1500))
                    self.assertEqual(requested, [100.0, 100.3], "actual dispatch retains retry backoff")
                    track.put_nowait(EncodedUnit(b"fresh IDR", True, 1500))
                    self.assertEqual(bytes(await track.recv()), b"fresh IDR")
            finally:
                track.end_nowait()
                await bridge.close()

    async def test_missing_recovery_idr_retries_without_periodic_keyframes(self) -> None:
        track = _PacketTrack("video", maximum_queue=4)
        requested = []
        track.on_keyframe_required = lambda: requested.append(True)
        with patch("extensions.browser_bridge.qsm_browser_bridge.time.monotonic") as now:
            now.return_value = 10.0
            track.put_nowait(EncodedUnit(b"P0", False, 1500))
            # The first request is lost/throttled before the producer is ready.
            for tick in (10.01, 10.25, 10.99):
                now.return_value = tick
                track.put_nowait(EncodedUnit(b"P", False, 1500))
            self.assertEqual(len(requested), 1)
            now.return_value = 11.0
            track.put_nowait(EncodedUnit(b"P", False, 1500))
            self.assertEqual(len(requested), 2)
            self.assertTrue(track._queue.empty())
            track.put_nowait(EncodedUnit(b"recovery IDR", True, 1500))
            self.assertTrue((await track.recv()).is_keyframe)
            now.return_value = 20.0
            track.put_nowait(EncodedUnit(b"healthy P", False, 1500))
            self.assertEqual(bytes(await track.recv()), b"healthy P")
            self.assertEqual(len(requested), 2, "healthy video must not trigger periodic IDRs")
        track.end_nowait()

    async def test_video_starts_at_a_keyframe_and_audio_keeps_its_fifo(self) -> None:
        video = _PacketTrack("video", maximum_queue=4)
        video.put_nowait(EncodedUnit(b"unusable P", False, 1500))
        self.assertTrue(video._queue.empty())
        audio = _PacketTrack("audio", maximum_queue=2)
        for n in range(3):
            audio.put_nowait(EncodedUnit(bytes([n]), False, 960))
        first, second = await audio.recv(), await audio.recv()
        self.assertEqual((bytes(first), first.pts), (b"\x01", 960))
        self.assertEqual((bytes(second), second.pts), (b"\x02", 1920))

    async def test_real_h264_survives_a_short_consumer_pause(self) -> None:
        encoder = av.CodecContext.create("libx264", "w")
        encoder.width, encoder.height = 160, 96
        encoder.pix_fmt, encoder.time_base = "yuv420p", Fraction(1, 60)
        encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "crf": "20",
                           "x264-params": "keyint=30:min-keyint=30:scenecut=0:ref=1"}
        units = []
        for n in range(40):
            frame = av.VideoFrame(160, 96, "rgb24")
            rgb = bytearray([20, 70, 120] * (160 * 96))
            x = (n * 7) % 120
            for y in range(20, 80):
                rgb[(y * 160 + x) * 3:(y * 160 + x + 40) * 3] = bytes([240, 220, 30]) * 40
            frame.planes[0].update(rgb)
            frame.pts = n
            units.extend(EncodedUnit(bytes(p), p.is_keyframe, 1500) for p in encoder.encode(frame))
        units.extend(EncodedUnit(bytes(p), p.is_keyframe, 1500) for p in encoder.encode(None))
        reference, decoder = av.CodecContext.create("h264", "r"), av.CodecContext.create("h264", "r")
        def luma(frame):
            plane = frame.planes[0]
            data = bytes(plane)
            return b"".join(data[y * plane.line_size:y * plane.line_size + frame.width] for y in range(frame.height))
        expected = [luma(reference.decode(av.Packet(u.data))[0]) for u in units]
        track = _PacketTrack("video", maximum_queue=4)
        decoded = []
        for n, unit in enumerate(units):
            track.put_nowait(unit)
            if n == 10:
                continue  # One frame-time pause in the RTP consumer.
            for _ in range(2 if n == 11 else 1):
                payloads, _timestamp = _H264Packetizer().pack(await track.recv())
                annex_b = b"".join(H264PayloadDescriptor.parse(p)[1] for p in payloads)
                decoded.extend(luma(f) for f in decoder.decode(av.Packet(annex_b)))
        self.assertEqual(decoded, expected, "a scheduler pause must not damage later reference frames")

    async def test_late_subscriber_does_not_replay_a_stale_idr_then_skip_references(self) -> None:
        from extensions.browser_bridge.qsm_browser_bridge import _TrackFanout
        source = _TrackFanout()
        source.put_nowait(EncodedUnit(b"old I", True, 1500))
        source.put_nowait(EncodedUnit(b"P1", False, 1500))
        late = source.subscribe(kind="video", maximum_queue=4)
        self.assertTrue(late._queue.empty())
        source.put_nowait(EncodedUnit(b"P2", False, 1500))
        self.assertTrue(late._queue.empty())
        source.put_nowait(EncodedUnit(b"fresh I", True, 1500))
        self.assertEqual(bytes(await late.recv()), b"fresh I")


    async def test_packet_track_keeps_packets_encoded_and_uses_media_clock(self) -> None:
        track = _PacketTrack("video", maximum_queue=1)
        track.put_nowait(EncodedUnit(b"h264", True, 3000))
        packet = await track.recv()
        self.assertEqual(bytes(packet), b"h264")
        self.assertEqual(packet.time_base, Fraction(1, 90000))
        self.assertTrue(packet.is_keyframe)
        track.end_nowait()


if __name__ == "__main__":
    unittest.main(verbosity=2)
