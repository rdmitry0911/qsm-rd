"""RFC 2198 redundant Opus: packets, the browser's payload types, fallback."""
import struct
import unittest
from fractions import Fraction
from types import SimpleNamespace

import av
from aiortc.rtcrtpparameters import RTCRtpCodecParameters

from extensions.browser_bridge.qsm_browser_bridge import (
    AUDIO_RED_PAYLOAD_MAX, _RedDecoder, _RedPacketizer, _apply_audio_red_offer,
    _red_offer_payload_type, _red_primary,
)

OFFER = "\r\n".join([
    "v=0", "o=- 1 2 IN IP4 127.0.0.1", "s=-", "t=0 0",
    "m=audio 9 UDP/TLS/RTP/SAVPF 111 63 9 0 8",
    "a=rtpmap:111 opus/48000/2", "a=rtcp-fb:111 transport-cc", "a=fmtp:111 minptime=10;useinbandfec=1",
    "a=rtpmap:63 red/48000/2", "a=fmtp:63 111/111",
    "a=rtpmap:9 G722/8000",
    "m=video 9 UDP/TLS/RTP/SAVPF 96", "a=rtpmap:96 VP8/90000",
    "a=rtpmap:97 red/90000",
]) + "\r\n"


def opus(pts, data):
    packet = av.Packet(data)
    packet.pts = pts
    packet.time_base = Fraction(1, 48_000)
    return packet


def blocks(payload):
    """(payload type, timestamp offset, data) for every block, primary last."""
    headers, position = [], 0
    while payload[position] & 0x80:
        word, = struct.unpack("!I", payload[position:position + 4])
        headers.append(((word >> 24) & 0x7F, (word >> 10) & 0x3FFF, word & 0x3FF))
        position += 4
    primary_type = payload[position] & 0x7F
    position += 1
    result = []
    for kind, offset, length in headers:
        result.append((kind, offset, payload[position:position + length]))
        position += length
    result.append((primary_type, 0, payload[position:]))
    return result


class RedPacketizerTests(unittest.TestCase):
    def test_each_packet_carries_its_predecessor(self):
        red = _RedPacketizer(111)
        first, timestamp = red.pack(opus(0, b"a" * 300))
        self.assertEqual(timestamp, 0)
        self.assertEqual(blocks(first[0]), [(111, 0, b"a" * 300)])
        second, timestamp = red.pack(opus(960, b"b" * 280))
        self.assertEqual(timestamp, 960)
        self.assertEqual(blocks(second[0]), [(111, 960, b"a" * 300), (111, 0, b"b" * 280)])
        self.assertEqual(_red_primary(second[0]), b"b" * 280)

    def test_too_large_pair_or_timestamp_jump_goes_alone(self):
        red = _RedPacketizer(111)
        red.pack(opus(0, b"a" * 700))
        alone, _ = red.pack(opus(960, b"b" * (AUDIO_RED_PAYLOAD_MAX - 700)))
        self.assertEqual(blocks(alone[0]), [(111, 0, b"b" * (AUDIO_RED_PAYLOAD_MAX - 700))])
        # A restarted stream: its first packet cannot carry the old one.
        restarted, _ = red.pack(opus(0, b"c" * 10))
        self.assertEqual(len(blocks(restarted[0])), 1)
        later, _ = red.pack(opus(960 + (1 << 14), b"d"))
        self.assertEqual(len(blocks(later[0])), 1)
        self.assertLessEqual(max(len(p[0]) for p in (alone, restarted, later)), AUDIO_RED_PAYLOAD_MAX)

    def test_malformed_payload_has_no_primary(self):
        self.assertIsNone(_red_primary(b"\xef\x00\x03"))
        self.assertIsNone(_red_primary(b"\xef\x00\x00\x10\x6f" + b"x" * 3))
        self.assertEqual(_red_primary(b"\x6fabc"), b"abc")

    def test_microphone_red_is_decoded_from_its_primary(self):
        seen = []
        decoder = _RedDecoder(SimpleNamespace(decode=lambda frame: seen.append(frame.data) or ["pcm"]))
        payload = struct.pack("!I", 1 << 31 | 111 << 24 | 960 << 10 | 3) + b"\x6f" + b"oldnew"
        self.assertEqual(decoder.decode(SimpleNamespace(data=payload, timestamp=0)), ["pcm"])
        self.assertEqual(seen, [b"new"])
        self.assertEqual(decoder.decode(SimpleNamespace(data=b"\xef", timestamp=0)), [])


class RedNegotiationTests(unittest.TestCase):
    def transceiver(self):
        return SimpleNamespace(_codecs=[
            RTCRtpCodecParameters(mimeType="audio/red", clockRate=48_000, channels=2, payloadType=63),
            RTCRtpCodecParameters(mimeType="audio/opus", clockRate=48_000, channels=2, payloadType=111),
        ])

    def test_offer_payload_type_comes_from_the_audio_section(self):
        self.assertEqual(_red_offer_payload_type(OFFER), 63)
        self.assertEqual(_red_offer_payload_type(OFFER.replace("63", "121")), 121)
        self.assertIsNone(_red_offer_payload_type(OFFER.replace("a=rtpmap:63 red/48000/2\r\n", "")))

    def test_answer_uses_the_browser_types(self):
        transceiver = self.transceiver()
        self.assertTrue(_apply_audio_red_offer(transceiver, OFFER.replace(" 63", " 110").replace(":63", ":110")))
        red = transceiver._codecs[0]
        self.assertEqual((red.mimeType, red.payloadType, red.parameters), ("audio/red", 110, {"111/111": None}))

    def test_without_a_usable_offer_opus_goes_alone(self):
        transceiver = self.transceiver()
        self.assertFalse(_apply_audio_red_offer(transceiver, OFFER.replace("a=rtpmap:63 red/48000/2\r\n", "")))
        self.assertEqual([c.mimeType for c in transceiver._codecs], ["audio/opus"])
        opus_only = SimpleNamespace(_codecs=self.transceiver()._codecs[1:])
        self.assertFalse(_apply_audio_red_offer(opus_only, OFFER))
        self.assertEqual(len(opus_only._codecs), 1)


if __name__ == "__main__":
    unittest.main()
