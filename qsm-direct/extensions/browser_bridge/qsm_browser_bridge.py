#!/usr/bin/env python3
"""Local direct-media-to-WebRTC bridge for the PVE browser console.

The local producer is the per-VM QEMU Display1 media worker. It sends encoded
H.264 or HEVC and Opus over two private Unix ``SOCK_SEQPACKET`` sockets; this module
packetizes those elementary streams for WebRTC without decoding or re-encoding
them. The PVE API / terminal-service adapter owns authorization and passes an
already-authorized SDP offer to :meth:`BrowserWebRtcBridge.answer_offer`.
No PVE cookie, password, CSRF value, external transport ticket, QSF token, or terminal
signing key appears in this module's wire protocol or browser response.
"""

from __future__ import annotations

try:
    from . import qsm_lossless_ui as exact_ui
except ImportError:
    import qsm_lossless_ui as exact_ui

try:
    from . import qsm_transport_feedback as transport_feedback
except ImportError:
    import qsm_transport_feedback as transport_feedback

# The installed module lives next to this file; source tests use its package.
try:
    from .qsm_gateway import read_gateway, IcePeerLease
except ImportError:
    try:
        from qsm_gateway import read_gateway, IcePeerLease
    except ImportError:
        from extensions.signal.qsm_gateway import read_gateway, IcePeerLease

import asyncio
import base64
import json
import os
import socket
import stat
import struct
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

import av
from aiortc import (MediaStreamTrack, RTCPeerConnection, RTCSessionDescription,
                    RTCRtpSender)
from aiortc import codecs as aiortc_codecs
from aiortc import clock as aiortc_clock
import aiortc.rtcrtpreceiver as aiortc_rtcrtpreceiver
import aiortc.rtcrtpsender as aiortc_rtcrtpsender
from aiortc.codecs.h264 import H264Encoder
from aiortc.mediastreams import convert_timebase
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcrtpparameters import (RTCRtcpFeedback, RTCRtpCodecParameters,
                                    RTCRtpHeaderExtensionParameters)
from aiortc.rtp import (RTCP_PSFB_PLI, RTCP_PSFB_APP, RtcpPsfbPacket,
                        RtcpRrPacket, RtcpSrPacket, RtpPacket, unpack_remb_fci)
from aiortc.sdp import SessionDescription
import aiortc.rtcsctptransport as aiortc_sctp


# aiortc 1.11 SCTP receive fix, ported from aiortc 1.16.0
# (aiortc/rtcsctptransport.py InboundStream.pop_messages/prune_chunks and the
# FORWARD TSN sequence update; BSD-3-Clause, Copyright (c) Jeremy Lainé).
# After delivering one message, 1.11 treated the next queued chunk of the same
# stream as a fragment of that message. A deliverable ordered message whose TSN
# did not follow directly (other channels' TSNs in between) then waited in the
# reassembly queue, and a FORWARD TSN for the lossy pointer channel pruned it
# undelivered. The ordered control channel (keyboard, buttons, resize) then
# stalled for the rest of the session while video continued: seen over a VPN
# with ~120 ms RTT and packet loss.
def _sctp_pop_messages(self):
    pos = 0
    start_pos = None
    while pos < len(self.reassembly):
        chunk = self.reassembly[pos]
        if start_pos is None:
            ordered = not (chunk.flags & aiortc_sctp.SCTP_DATA_UNORDERED)
            if not (chunk.flags & aiortc_sctp.SCTP_DATA_FIRST_FRAG):
                if ordered:
                    break
                pos += 1
                continue
            if ordered and aiortc_sctp.uint16_gt(chunk.stream_seq, self.sequence_number):
                break
            expected_tsn = chunk.tsn
            start_pos = pos
        elif chunk.tsn != expected_tsn:
            if ordered:
                break
            start_pos = None
            pos += 1
            continue

        if chunk.flags & aiortc_sctp.SCTP_DATA_LAST_FRAG:
            user_data = b"".join(c.user_data for c in self.reassembly[start_pos:pos + 1])
            self.reassembly = self.reassembly[:start_pos] + self.reassembly[pos + 1:]
            if ordered and chunk.stream_seq == self.sequence_number:
                self.sequence_number = aiortc_sctp.uint16_add(self.sequence_number, 1)
            pos = start_pos
            # The next chunk starts a new message.
            start_pos = None
            yield (chunk.stream_id, chunk.protocol, user_data)
        else:
            pos += 1

        expected_tsn = aiortc_sctp.tsn_plus_one(expected_tsn)


def _sctp_prune_chunks(self, tsn):
    # Keep a message whose fragments run up to the TSN and continue after it
    # (RFC 3758 section 3.6); fragments have consecutive TSNs (RFC 9260 6.9).
    pos = -1
    for i, chunk in enumerate(self.reassembly):
        if aiortc_sctp.uint32_gte(tsn, chunk.tsn):
            pos = i
        else:
            break
    start = pos + 1
    if (pos >= 0 and self.reassembly[pos].tsn == tsn and
            not (self.reassembly[pos].flags & aiortc_sctp.SCTP_DATA_LAST_FRAG)):
        expected_tsn = tsn
        for i in range(pos, -1, -1):
            chunk = self.reassembly[i]
            if chunk.tsn != expected_tsn:
                break
            if chunk.flags & aiortc_sctp.SCTP_DATA_FIRST_FRAG:
                start = i
                break
            expected_tsn = aiortc_sctp.tsn_minus_one(expected_tsn)
    size = sum(len(chunk.user_data) for chunk in self.reassembly[:start])
    self.reassembly = self.reassembly[start:]
    return size


async def _sctp_receive_forward_tsn_chunk(self, chunk):
    self._sack_needed = True
    if aiortc_sctp.uint32_gte(self._last_received_tsn, chunk.cumulative_tsn):
        return

    def is_obsolete(x):
        return aiortc_sctp.uint32_gt(x, self._last_received_tsn)

    self._last_received_tsn = chunk.cumulative_tsn
    self._sack_misordered = set(filter(is_obsolete, self._sack_misordered))
    for tsn in sorted(self._sack_misordered):
        if tsn == aiortc_sctp.tsn_plus_one(self._last_received_tsn):
            self._last_received_tsn = tsn
        else:
            break
    self._sack_duplicates = list(filter(is_obsolete, self._sack_duplicates))
    self._sack_misordered = set(filter(is_obsolete, self._sack_misordered))
    for stream_id, stream_seq in chunk.streams:
        inbound_stream = self._get_inbound_stream(stream_id)
        # Never move backwards: a FORWARD TSN can report a message again.
        sequence_number = aiortc_sctp.uint16_add(stream_seq, 1)
        if aiortc_sctp.uint16_gt(sequence_number, inbound_stream.sequence_number):
            inbound_stream.sequence_number = sequence_number
        for message in inbound_stream.pop_messages():
            self._advertised_rwnd += len(message[2])
            await self._receive(*message)
    for _stream_id, inbound_stream in self._inbound_streams.items():
        self._advertised_rwnd += inbound_stream.prune_chunks(self._last_received_tsn)


def _aiortc_version() -> tuple[int, ...]:
    import aiortc
    return tuple(int(part) for part in re.findall(r"\d+", getattr(aiortc, "__version__", "0"))[:3])


# 1.16.0 carries these fixes (and more FORWARD TSN state); never replace them.
AIORTC_SCTP_RECEIVE_PATCHED = _aiortc_version() < (1, 16, 0)
AIORTC_SCTP_RECEIVE_ORIGINAL = (aiortc_sctp.InboundStream.pop_messages, aiortc_sctp.InboundStream.prune_chunks,
                                aiortc_sctp.RTCSctpTransport._receive_forward_tsn_chunk)
if AIORTC_SCTP_RECEIVE_PATCHED:
    aiortc_sctp.InboundStream.pop_messages = _sctp_pop_messages
    aiortc_sctp.InboundStream.prune_chunks = _sctp_prune_chunks
    aiortc_sctp.RTCSctpTransport._receive_forward_tsn_chunk = _sctp_receive_forward_tsn_chunk


PACKET_MAGIC =0x51534D50  # "QSMP", encoded as a network-order u32.
PACKET_HEADER = struct.Struct("!IIIII")
PACKET_FIRST = 0x00000001
PACKET_END = 0x00000002
PACKET_IDR = 0x00000004
PACKET_AUDIO = 0x00000008
PACKET_CONFIG = 0x00000010
PACKET_CURSOR = 0x00000020
PACKET_VIDEO_TIME = 0x00000040
PACKET_UI = 0x00000080
PACKET_CAPTURE_TIME = 0x00000100
PACKET_REGION = 0x00000200
PACKET_REFRESH = 0x00000400
# The display's error reply to a browser size request (Console.SetUIInfo).
PACKET_UI_INFO = 0x00000800
UI_INFO_VERSION = 1
UI_INFO_RESULTS = {1: "refused", 2: "unsupported", 3: "failed"}
UI_INFO_NAME = re.compile(r"[A-Za-z0-9_.]{1,255}")
UI_INFO_REASON = re.compile(r"[\x20-\x7e]{0,240}")
# Whether the guest's source picture is entirely black (output off): two
# bytes, version and state.  The consoles' sleep hint, so that no console has
# to read the decoded picture back.
PACKET_DISPLAY = 0x00001000
DISPLAY_STATE_VERSION = 1
DISPLAY_STATE_DARK = 0x01
CURSOR_HEADER = struct.Struct("!BBQQiiHHHH")
CURSOR_VERSION = 1
CURSOR_VISIBLE = 0x01
CURSOR_HAS_SHAPE = 0x02
INPUT_MAGIC = 0x51534D49  # "QSMI", encoded as a network-order u32.
INPUT_VERSION = 1
INPUT_HEADER = struct.Struct("!IBBH")
INPUT_MOUSE_POSITION = 1
INPUT_MOUSE_BUTTON = 2
INPUT_KEYBOARD = 3
INPUT_SCROLL = 4
INPUT_RESIZE = 5
INPUT_KEYFRAME_REQUEST = 6
INPUT_VIDEO_BITRATE = 7
INPUT_KEY_TAP = 8
INPUT_MOUSE_ACTION = 9
INPUT_LOSSLESS_UI = 10
INPUT_UI_COPY = 16
INPUT_UI_CAPACITY = 17
INPUT_VIDEO_BACKPRESSURE = 14
INPUT_VIDEO_REFRESH = 15
SOURCE_CONFIRMED_REFRESH = 16
MODIFIER_KEYS = frozenset({29, 42, 54, 56, 0x9d, 0xb8, 0xdb, 0xdc})
MAX_FRAGMENT_BYTES = 256 * 1024
MAX_ACCESS_UNIT_BYTES = 4 * 1024 * 1024
# The worker's max_cursor_edge: a HiDPI guest's pointer (VM 104's macOS arrow is
# 56x80); 128 is also the largest image a browser takes for a CSS cursor.
MAX_CURSOR_EDGE = 128
MAX_CURSOR_BYTES = MAX_CURSOR_EDGE * MAX_CURSOR_EDGE * 4
VIEWER_CURSOR_SHAPES = 32
OLD_VIEWER_CURSOR_SHAPES = 4
MAX_SDP_BYTES = 128 * 1024
MAX_CONTROL_MESSAGE_BYTES = 1024
# The optional guest channel accepts up to 1 MiB of UTF-8 clipboard text. Its
# JSON/base64 envelope is larger, while interactive input remains constrained
# by MAX_CONTROL_MESSAGE_BYTES below.
MAX_GUEST_CONTROL_MESSAGE_BYTES = 2 * 1024 * 1024
# Payload budget leaves room for RTP extensions, SRTP authentication, RTX,
# UDP and IPv6 even on a VPN path whose MTU is only 1280–1300 bytes.
VIDEO_RTP_PAYLOAD_MAX = 1150
# A few tiny P-frames straddling an SCTP/TCP burst measure interarrival
# jitter, not path capacity. Require several packets' worth of delivery
# before using that short interval to choose an immediate rate ceiling.
VIDEO_DELIVERY_MIN_BYTES = VIDEO_RTP_PAYLOAD_MAX * 8
# Default encoder ceiling is 8 Mbps. Allow RTP/SRTP/IP overhead and recovery,
# but never flush a whole IDR at LAN speed into a routed VPN's small queue.
VIDEO_PACING_BURST_BYTES = 2400
VIDEO_STAMP_PACKET_BYTES = 256
VIDEO_TIME_BASE = Fraction(1, 90_000)
AUDIO_TIME_BASE = Fraction(1, 48_000)
# The matching worker requests the same node-local socket capacity.  It holds
# a burst of an H.264 IDR while the ingress thread queues its previous record
# into asyncio; it is never exposed as a browser presentation queue.
LOCAL_MEDIA_SOCKET_BUFFER_BYTES = 2 * 1024 * 1024
# A short burst must retain encoded reference frames: arbitrary P-frame
# replacement corrupts all dependent frames until the next IDR. Bound this
# FIFO to four frames (about 67 ms at 60 fps); a genuine overrun resets the
# decoder chain and requests a new keyframe instead of forwarding broken data.
VIDEO_QUEUE_DEPTH = 4
AUDIO_QUEUE_DEPTH = 4
VIDEO_CODECS = frozenset({"h264", "hevc"})
# RFC 7798 section 7.1 fmtp keys a browser may put on its H265 offer and that
# the answer must repeat for the browser to recognise the same codec.  Values
# are bounded ASCII tokens; anything else in the offer is ignored.
H265_FMTP_KEYS = ("profile-space", "profile-id", "tier-flag", "level-id",
                  "interop-constraints", "profile-compatibility-indicator", "tx-mode")
H265_DEFAULT_PARAMETERS = {"profile-id": "1", "tier-flag": "0", "level-id": "120", "tx-mode": "SRST"}
_H265_FMTP_VALUE = re.compile(r"\A[A-Za-z0-9]{1,32}\Z")
_HEVC_CODEC_LOCK = threading.Lock()
_HEVC_PACKETIZER_INSTALLED = False
_H264_PACKETIZER_INSTALLED = False
_AUDIO_RED_INSTALLED = False
# RFC 2198 redundant audio packets keep within the same VPN-safe budget.
AUDIO_RED_PAYLOAD_MAX = VIDEO_RTP_PAYLOAD_MAX


# Loss-ceiling method of AdaptiveVideoRate: work at this share of the rate
# delivered before a loss; probe above it in small steps; after each
# confirming loss wait twice as long, from 10 s up to 5 min. A VA-API/QSV
# encoder restarts (and sends an IDR) on each rate change, so the probes
# are 10 s apart, not the few seconds a live-reconfigured encoder allows.
LOSS_WORKING_SHARE = .9
LOSS_PROBE_STEP = .05
LOSS_PROBE_INTERVAL = 10.
LOSS_PROBE_BACKOFF_MIN = 10.
LOSS_PROBE_BACKOFF_MAX = 300.


class _VideoPacer:
    """Per-peer token bucket, with backpressure and no extra media queue.

    A late event-loop wake releases only a bounded burst, never all the
    accumulated idle-time credit. RTP and RTX share the budget. Audio, RTCP
    and SCTP never acquire this lock.
    """

    def __init__(self, video_bitrate_kbps: int = 8000) -> None:
        if type(video_bitrate_kbps) is not int or not 500 <= video_bitrate_kbps <= 100000:
            raise ValueError("video bitrate must be 500..100000 kbit/s")
        self.set_bitrate(video_bitrate_kbps)
        self._lock = asyncio.Lock()
        self._tokens = float(self._burst)
        self._updated = time.monotonic()
        self.sent_packets = 0
        self.sent_bytes = 0

    def set_bitrate(self, video_bitrate_kbps: int) -> None:
        if type(video_bitrate_kbps) is not int or not 500 <= video_bitrate_kbps <= 100000:
            raise ValueError("video bitrate must be 500..100000 kbit/s")
        # The worker pays encoder overshoot by skipping raw pictures. Adding
        # extra hardware credit here can send a large IDR faster than a narrow
        # path can carry it, repeatedly losing that same recovery picture.
        # send() already charges RTP/IP/SRTP overhead. Refilling25% above
        # the shared path target turns a scene-sized access unit into a
        # downstream TCP queue, followed by unnecessary adaptive cuts.
        self._rate = video_bitrate_kbps * 1000 / 8
        # Retain two-packet pacing at the default; at higher rates permit
        # two milliseconds of credit so timer granularity does not cap LAN use.
        self._burst = max(VIDEO_PACING_BURST_BYTES, int(self._rate * .002))
        self._tokens = min(getattr(self, "_tokens", 0.), self._burst)

    def account_auxiliary(self, size: int) -> None:
        # Share transmission credit, not just raw-frame admission. An already
        # encoded IDR can otherwise fill TURN/TCP ahead of new exact text.
        # SCTP/audio remain immediate; subsequent video pays their wire cost.
        now = time.monotonic()
        self._tokens = min(self._burst, self._tokens +
                           max(0, now - self._updated) * self._rate)
        self._updated = now
        self._tokens -= size + 64 * max(1, (size + VIDEO_RTP_PAYLOAD_MAX - 1) // VIDEO_RTP_PAYLOAD_MAX)

    async def send(self, data: bytes, sender: object,
                   forward: Callable[..., Any]) -> None:
        if (len(data) < 12 or data[0] >> 6 != 2 or 192 <= data[1] <= 223 or
                struct.unpack_from("!I", data, 8)[0] not in
                (sender._ssrc, sender._rtx_ssrc)):
            if len(data) >= 12 and data[0] >> 6 == 2:
                self.account_auxiliary(len(data))
            await forward(data)
            return
        # IPv6 + UDP + the maximum SRTP tag; accounting is conservative on IPv4.
        cost = len(data) + 64
        async with self._lock:
            while True:
                now = time.monotonic()
                self._tokens = min(self._burst,
                                   self._tokens + (now - self._updated) * self._rate)
                self._updated = now
                # A nearly empty picture only keeps capture stamps moving. It adds
                # nothing to the path, while holding it behind exact tiles' debt
                # overflows the queue, whose repair is a whole independent picture.
                if self._tokens >= cost or len(data) <= VIDEO_STAMP_PACKET_BYTES:
                    self._tokens -= cost
                    break
                await asyncio.sleep((cost - self._tokens) / self._rate)
            # abs-send-time must describe transmission, not entry into the
            # pacer, otherwise receiver bandwidth estimates include our wait.
            extension_map = sender._RTCRtpSender__rtp_header_extensions_map
            packet = RtpPacket.parse(data, extension_map)
            packet.extensions.abs_send_time = (aiortc_clock.current_ntp_time() >> 14) & 0x00FFFFFF
            await forward(packet.serialize(extension_map))
            self.sent_packets += 1
            self.sent_bytes += cost


class _VideoPresentation:
    """Match disposable browser acknowledgements to completed, sent frames.

    Only the RTP timestamp comes from the browser. Age, ordering and byte
    counts use this sender's bounded history and monotonic clock instead of
    trusting a browser clock or a client-supplied bandwidth estimate.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._frames: dict[int, tuple[int, float, int]] = {}
        self._serial = self._acknowledged = 0
        self._acknowledged_bytes = 0
        self._wake = asyncio.Event()
        self.credit_waits = 0
        self._draining_end = self._draining_limit = 0
        self._draining_started = float('-inf')

    def retain_flight(self, sent_bytes: int, delivered_bytes: int, maximum: int) -> None:
        """Keep a bounded old window until its already-sent prefix arrives.

        A large target cut cannot unsend the previous flight. Serializing its
        small encoded FIFO at the new pacing rate must not also add a fresh
        RTT before each picture. This grants no ACK, extra rate or larger
        flight than the host had already committed.
        """
        if (any(type(value) is not int for value in (sent_bytes, delivered_bytes, maximum)) or
                not 0 <= delivered_bytes <= sent_bytes or maximum < 0):
            return
        self._draining_end = sent_bytes
        self._draining_limit = min(maximum, sent_bytes - delivered_bytes)
        self._draining_started = self._clock()
        self._wake.set()

    def sent(self, rtp: int, total_bytes: int) -> None:
        self._serial += 1
        self._frames[rtp] = (self._serial, self._clock(), total_bytes)
        while len(self._frames) > 512:
            del self._frames[next(iter(self._frames))]

    def acknowledge(self, rtp: int) -> tuple[float, int] | None:
        frame = self._frames.get(rtp)
        if frame is None:
            return None
        serial, sent_at, total_bytes = frame
        if serial <= self._acknowledged or not 0 <= self._clock() - sent_at < 8:
            return None
        self._acknowledged = serial
        self._acknowledged_bytes = total_bytes
        self._wake.set()
        return sent_at, total_bytes

    async def wait_for_credit(self, bytes_sent: Callable[[], int],
                              feedback: Callable[[], _ReceiverFeedback | None], *,
                              bitrate_kbps: int | None = None,
                              frame_wire_bytes: int = 0,
                              current_bitrate: Callable[[], int] | None = None,
                              packet_credit: Callable[[int], int] | None = None,
                              interrupted: Callable[[], bool] | None = None,
                              admission_hold: Callable[[], float] | None = None,
                              on_wait: Callable[[bool], None] | None = None) -> float:
        """Limit ordinary video in flight, without holding audio/UI or RTX.

        Admission is per complete frame: stopping a fragmented IDR halfway
        would prevent its acknowledgement. A short timeout lets loss repair
        and clients without presentation feedback continue to make progress.
        """
        state = feedback()
        now = self._clock()
        if state is None or now - state.presented_time >= 1.5:
            return 0.
        frame_budget = frame_wire_bytes if type(frame_wire_bytes) is int and frame_wire_bytes > 0 else 0

        def delivered() -> int:
            complete = self._acknowledged_bytes
            if packet_credit is None:
                return complete
            extra = packet_credit(complete)
            return max(complete, min(bytes_sent(), extra)) if type(extra) is int else complete

        def allowance(value: _ReceiverFeedback, at: float) -> tuple[float | None, bool]:
            target = current_bitrate() if current_bitrate is not None else bitrate_kbps
            packet_delivery = getattr(value, 'packet_delivery', None)
            packet_bound = (packet_credit is not None and packet_delivery is not None and
                            packet_delivery.fresh(at))
            # Use the path target, not an offered rate which already includes
            # our own admission pauses. The latter can recursively throttle a
            # healthy clip after startup or an app-limited interval.
            rapid = (getattr(value, 'feedback_kind', None) == 'received' and
                     (packet_bound or at - getattr(value, 'received_rapid_time', float('-inf')) < 1.5) and
                     type(target) is int and 500 <= target <= 100000 and
                     self._serial > self._acknowledged)
            if rapid:
                # Coalesced frame receipts can look like an old45ms client.
                # Fresh matched packet credit still bounds actual wire flight
                # and can release it without acknowledging a complete image.
                if frame_budget:
                    # Reserve what pacing can emit during one media tick.
                    # A larger AU is serialized across subsequent ticks; its
                    # full cost here would add an RTT before that serialization
                    # even when the preceding flight already fits the path.
                    # Small AUs still reserve their complete actual wire cost.
                    rate = target * 1000 / 8
                    immediate = min(frame_budget, rate * .016)
                    # The disposable receipt has its own16ms cadence. Paying
                    # the AU reservation from that same tick removes feedback
                    # headroom, especially on a low-RTT link: a healthy next
                    # picture then waits for a report despite fitting pacing.
                    # Bound feedback and dispatch separately; rate, actual
                    # delivery credit and the loss-repair deadline stay intact.
                    limit = rate * (value.presented_base + .032)
                    if self._draining_limit:
                        if (packet_credit is None or at - self._draining_started >= 1.5 or
                                delivered() >= self._draining_end):
                            self._draining_end = self._draining_limit = 0
                        else:
                            limit = max(limit, self._draining_limit)
                    return max(0., limit - immediate), True
                return target * 1000 / 8 * (value.presented_base + .035), True
            if (value.presented_delay <= value.presented_base + .1 or
                    value.presented_kbps <= 0 or value.presented_offered_kbps <= 0):
                return None, False
            kbps = max(500, min(value.presented_kbps, value.presented_offered_kbps))
            return kbps * 1000 / 8 * (value.presented_base + .12), False

        def held(at: float) -> bool:
            return admission_hold is not None and admission_hold() > at

        credit, rapid = allowance(state, now)
        if not held(now) and (credit is None or bytes_sent() - delivered() <= credit):
            return 0.
        self.credit_waits += 1
        started = self._clock()
        # A fixed50ms retry can send several additional pictures before an
        # ordinary110ms RTT ACK could possibly arrive. Allow one baseline
        # round trip, capped by the existing250ms recovery cadence. The same
        # deadline covers all partial ACKs and rate changes.
        timeout = min(.25, max(.05, state.presented_base)) if rapid and frame_budget else .05 if rapid else .025
        deadline = started + max(timeout, min(.1, max(0., admission_hold() - started)) if admission_hold else 0.)
        try:
            if on_wait is not None:
                on_wait(True)
            while True:
                self._wake.clear()
                if interrupted is not None and interrupted():
                    break
                state = feedback()
                now = self._clock()
                if state is None or now - state.presented_time >= 1.5:
                    break
                credit, _ = allowance(state, now)
                if not held(now) and (credit is None or bytes_sent() - delivered() <= credit):
                    break
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(self._wake.wait(), min(remaining, .05))
                except asyncio.TimeoutError:
                    if self._clock() >= deadline:
                        break
                    if on_wait is not None:
                        on_wait(True)  # Renew a bounded raw lease, not the deadline.
                    continue
                # Legacy ACK cadence retains its single short wait. Fast clients
                # may acknowledge an earlier frame without freeing enough credit;
                # retain the same per-frame deadline, never a new timeout per ACK.
                state = feedback()
                if (state is None or self._clock() - state.presented_time >= 1.5 or
                        (not rapid and not held(self._clock()))):
                    break
        finally:
            if on_wait is not None:
                on_wait(False)
        return self._clock() - started


@dataclass
class _ReceiverFeedback:
    updated: float
    loss: float = 0.
    loss_time: float = float("-inf")
    loss_samples: list[tuple[float, int, int]] = field(default_factory=list)
    rtt: float = 0.
    base_rtt: float = float("inf")
    remb: int = 0
    remb_time: float = float("-inf")
    remb_changed: float = float("-inf")
    remb_decreased: float = float("-inf")
    remb_reference: int = 0
    sequence: int | None = None
    lost: int = 0
    reduced_sequence: int | None = None
    queue_since: float | None = None
    rtt_samples: list[tuple[float, float]] = field(default_factory=list)
    sent_bytes: int | None = None
    sent_time: float = 0.
    sending_kbps: float = 0.
    presented_time: float = float("-inf")
    presented_sent_at: float = float("-inf")
    presented_delay: float = 0.
    presented_base: float = float("inf")
    presented_samples: list[tuple[float, float, int]] = field(default_factory=list)
    presented_delays: list[tuple[float, float]] = field(default_factory=list)
    presented_kbps: float = 0.
    presented_offered_kbps: float = 0.
    presented_bytes: int = 0
    presented_queue_since: float | None = None
    presented_serial: int = 0
    reduced_presented_serial: int = 0
    credit_samples: list[tuple[float, float]] = field(default_factory=list)
    feedback_kind: str = 'presented'
    received_time: float = float('-inf')
    received_rapid_time: float = float('-inf')
    packet_delivery: transport_feedback.DeliveryEstimator | None = None
    reduced_packet_serial: int = 0


class AdaptiveVideoRate:
    """Hysteretic bitrate control for one shared encoded producer.

    RTCP REMB estimates, receiver-report loss and RTT inflation constrain the
    encoder *and* every RTP/RTX pacer. The slowest fresh receiver wins, because
    all viewers consume the same predictive stream. Fresh feedback is required
    for growth; a closed or silent peer cannot leave a permanent low ceiling.
    This is a conservative application controller, not a GCC implementation.
    """

    def __init__(self, maximum_kbps: int, apply: Callable[[int], None], *,
                 clock: Callable[[], float] = time.monotonic, enabled: bool = True,
                 hardware: bool = False) -> None:
        if type(maximum_kbps) is not int or not 500 <= maximum_kbps <= 100000:
            raise ValueError("video bitrate must be 500..100000 kbit/s")
        self.enabled = enabled
        self.hardware = hardware
        self.maximum_kbps = maximum_kbps
        self.current_kbps = maximum_kbps
        self._apply = apply
        self._clock = clock
        self._changed = clock()
        self._healthy_since = clock()
        self._probe_not_before = clock()
        self._packet_probe_backoff = 6.
        self._last_packet_probe = float('-inf')
        # The rate where receivers last reported loss. It is learned from the
        # rate actually delivered before that loss, not from the encoder
        # target: a content-limited encoder sends far less than its target,
        # so a target-based ceiling sits above the real limit and the
        # controller keeps climbing back into the same loss. Below it the
        # target grows in large steps; at it only in small probes, and each
        # loss at the same rate doubles the wait before the next probe.
        self.loss_ceiling_kbps: int | None = None
        self.loss_probe_backoff = LOSS_PROBE_BACKOFF_MIN
        self._loss_probe_not_before = float('-inf')
        self._receivers: dict[object, _ReceiverFeedback] = {}
        self._listeners: dict[object, Callable[[int], None]] = {}
        self._shared_kbps: dict[object, Callable[[], int]] = {}

    def add(self, peer: object, listener: Callable[[int], None],
            shared_kbps: Callable[[], int] | None = None) -> None:
        self._listeners[peer] = listener
        if shared_kbps is not None:
            self._shared_kbps[peer] = shared_kbps
        listener(self.current_kbps)

    def remove(self, peer: object) -> None:
        self._listeners.pop(peer, None)
        self._shared_kbps.pop(peer, None)
        self._receivers.pop(peer, None)
        # A leaving viewer can take the slow route with it. The others
        # relearn their own limit from their own reports.
        self.loss_ceiling_kbps = None
        self.loss_probe_backoff = LOSS_PROBE_BACKOFF_MIN
        self._loss_probe_not_before = float('-inf')

    def _delivered_kbps(self, state: _ReceiverFeedback, now: float) -> float:
        """The rate this receiver actually got during the last second or so."""
        if self._packet_fresh(state, now) and state.packet_delivery.valid and state.packet_delivery.kbps > 0:
            return state.packet_delivery.kbps
        return state.sending_kbps

    def _learn_loss_ceiling(self, lossy: list[_ReceiverFeedback], now: float) -> int | None:
        rates = [rate for rate in (self._delivered_kbps(s, now) for s in lossy) if rate > 0]
        if not rates:
            return None
        previous = self.loss_ceiling_kbps
        # Loss again at the remembered rate, or while probing above it,
        # confirms it: probe less often. Loss well below it is a new
        # situation (another route, another viewer): start probing soon.
        if previous is not None and self.current_kbps >= previous * .95:
            self.loss_probe_backoff = min(LOSS_PROBE_BACKOFF_MAX, self.loss_probe_backoff * 2)
        else:
            self.loss_probe_backoff = LOSS_PROBE_BACKOFF_MIN
        learned = min(rates) * LOSS_WORKING_SHARE
        if previous is not None and self.current_kbps > previous:
            # The loss came with a small probe just above a target that had
            # held without loss for a whole interval on this content: the
            # limit is that probe, in target terms, and that evidence is
            # better than the delivered share of a content-limited encoder.
            learned = max(learned, self.current_kbps * LOSS_WORKING_SHARE)
        self.loss_ceiling_kbps = max(500, int(learned))
        self._loss_probe_not_before = now + self.loss_probe_backoff
        return self.loss_ceiling_kbps

    def receiver_report(self, peer: object, report: object, rtt: float | None,
                        bytes_sent: int | None = None) -> None:
        now = self._clock()
        state = self._receivers.setdefault(peer, _ReceiverFeedback(now))
        sequence = report.highest_sequence
        # Ignore duplicate or out-of-order reports, including their old loss.
        if state.sequence is not None and sequence <= state.sequence:
            return
        fraction = report.fraction_lost / 256
        if state.sequence is not None:
            expected = sequence - state.sequence
            # Keep negative corrections: late/retransmitted packets can lower
            # the receiver's cumulative loss after an earlier report.
            lost = report.packets_lost - state.lost
        else:
            # Before our first baseline only a substantial initial loss has
            # enough evidence to act on. The RTP sequence starts at a random
            # offset, so highest_sequence is NOT an initial packet count.
            lost = max(0, report.packets_lost)
            expected = max(lost, round(lost / fraction)) if fraction > 0 else 0
        state.loss_samples = [(t, count, missing) for t, count, missing in state.loss_samples
                              if now - t <= 3]
        if expected > 0:
            state.loss_samples.append((now, expected, lost))
        total = sum(count for _, count, _ in state.loss_samples)
        missing = max(0, sum(value for _, _, value in state.loss_samples))
        positive = [t for t, _, value in state.loss_samples if value > 0]
        # One missing packet in a short RR can look like 5-25% loss. Such
        # noise must not reconfigure a hardware encoder (and force an IDR).
        # Bulk congestion remains immediate; smaller losses need repeated
        # evidence over at least a second. A clean new RR cannot consume old
        # loss again. NACK/RTX handles isolated loss without a quality step.
        confirmed = total >= 128 and (missing >= 32 or
                    (missing >= 8 and len(positive) >= 2 and positive[-1] - positive[0] >= 1))
        loss = min(1., missing / total) if confirmed and lost > 0 else 0.
        state.sequence, state.lost = sequence, report.packets_lost
        state.loss, state.loss_time, state.updated = loss, now, now
        if rtt is not None and 0 < rtt < 30:
            state.rtt = rtt
            state.rtt_samples = [(t, value) for t, value in state.rtt_samples if now - t < 60]
            state.rtt_samples.append((now, rtt))
            state.base_rtt = min(value for _, value in state.rtt_samples)
            # A single VPN RTT spike is not evidence of congestion. Require
            # a substantial, sustained queue, observed in new receiver reports.
            if rtt > state.base_rtt + max(.08, state.base_rtt * .75):
                if state.queue_since is None:
                    state.queue_since = now
            else:
                state.queue_since = None
        else:
            state.queue_since = None
        if type(bytes_sent) is int and bytes_sent >= 0:
            if state.sent_bytes is not None and bytes_sent >= state.sent_bytes and now > state.sent_time:
                state.sending_kbps = (bytes_sent - state.sent_bytes) * 8 / (now - state.sent_time) / 1000
            state.sent_bytes, state.sent_time = bytes_sent, now
        self._update(now)

    def receiver_estimate(self, peer: object, bitrate_bps: int) -> None:
        if type(bitrate_bps) is not int or bitrate_bps <= 0:
            return
        now = self._clock()
        state = self._receivers.setdefault(peer, _ReceiverFeedback(now))
        if not state.remb_reference or abs(bitrate_bps - state.remb_reference) > state.remb_reference * .05:
            if not state.remb_reference or bitrate_bps < state.remb_reference * .9:
                state.remb_decreased = now
            state.remb_changed, state.remb_reference = now, bitrate_bps
        state.remb, state.remb_time, state.updated = bitrate_bps, now, now
        self._update(now)

    def presentation_report(self, peer: object, sent_at: float, total_bytes: int) -> None:
        """A frame was displayed; arguments were matched to server history."""
        state = self._receivers.get(peer)
        if state is not None and self._clock() - state.received_time < 1.5:
            return
        self._delivery_report(peer, sent_at, total_bytes, 'presented')

    def received_report(self, peer: object, sent_at: float, total_bytes: int) -> None:
        """A complete encoded frame arrived, before optional decoder playout."""
        self._delivery_report(peer, sent_at, total_bytes, 'received')

    def transport_report(self, peer: object, samples: tuple[tuple[float, float, int], ...]) -> None:
        """Packet arrivals already matched to authenticated send history."""
        if not samples:
            return
        now = self._clock()
        state = self._receivers.setdefault(peer, _ReceiverFeedback(now))
        was_fresh = self._packet_fresh(state, now)
        if state.packet_delivery is None:
            state.packet_delivery = transport_feedback.DeliveryEstimator()
        if state.packet_delivery.add(samples, now):
            if not was_fresh:
                self._healthy_since = now
            self._update(now)

    def _delivery_report(self, peer: object, sent_at: float, total_bytes: int, kind: str) -> None:
        now = self._clock()
        state = self._receivers.setdefault(peer, _ReceiverFeedback(now))
        if state.feedback_kind != kind:
            # Arrival and display have different baseline delays. Mixing their
            # windows can manufacture congestion or conceal a real queue.
            state.feedback_kind = kind
            state.presented_sent_at = float('-inf')
            state.presented_base = float('inf')
            state.presented_samples.clear()
            state.presented_delays.clear()
            state.credit_samples.clear()
            state.presented_queue_since = None
            state.presented_kbps = state.presented_offered_kbps = 0.
            state.presented_bytes = 0
            state.received_rapid_time = float('-inf')
        if sent_at <= state.presented_sent_at or not 0 <= now - sent_at < 8:
            return
        if kind == 'received':
            state.received_time = now
        delay = now - sent_at
        state.presented_time, state.presented_sent_at = now, sent_at
        state.presented_delay = delay
        state.presented_serial += 1
        state.presented_delays = [(t, d) for t, d in state.presented_delays if now - t < 60][-599:]
        state.presented_delays.append((now, delay))
        # The first unbuffered picture can be much younger than the normal
        # browser playout cadence. A single such minimum must not make every
        # later healthy frame look queued and trigger a credit/IDR loop.
        delays = sorted(d for _, d in state.presented_delays)
        state.presented_base = delays[int((len(delays) - 1) * .1)]
        if delay <= state.presented_base + .08:
            # A fresh low-age frame proves the old flight drained. Credit
            # waits from before that receipt cannot establish a new queue.
            state.credit_samples.clear()
        # Receiver-side samples arrive before the playout cushion and can
        # measure a recent delivery interval. Retain the longer display-only
        # window for old clients and rendering-scheduling noise.
        window, minimum = (.18, .10) if kind == 'received' else (.6, .3)
        samples = state.presented_samples = [(t, s, b) for t, s, b in state.presented_samples
                                             if now - t < window][-127:]
        samples.append((now, sent_at, total_bytes))
        if (kind == 'received' and len(samples) >= 4 and
                .045 <= now - samples[0][0] <= .03 * (len(samples) - 1)):
            # Infer cadence from matched server-history ACKs. Older45ms
            # viewers keep their admission behavior; retain the last rapid
            # observation across a short loss gap instead of disabling the
            # flight bound precisely when acknowledgements become delayed.
            state.received_rapid_time = now
        if now - samples[0][0] >= minimum:
            arrived, sent, count = samples[0]
            state.presented_bytes = max(0, total_bytes - count)
            bits = state.presented_bytes * 8 / 1000
            state.presented_kbps = bits / (now - arrived)
            state.presented_offered_kbps = bits / max(.001, sent_at - sent)
            # A persistent age increase accompanied by slower delivery is a
            # queue. An isolated display/RTT spike or an idle frame is not.
            queued = (state.presented_bytes >= VIDEO_DELIVERY_MIN_BYTES
                      and delay > state.presented_base + max(.1, state.presented_base * .75)
                      and state.presented_kbps < state.presented_offered_kbps * .85
                      and state.presented_offered_kbps >= self.current_kbps * .4)
            if queued:
                if state.presented_queue_since is None:
                    state.presented_queue_since = now
            else:
                state.presented_queue_since = None
        else:
            # A format change or an idle source can leave no recent pair.
            # Do not reuse the previous interval's throughput for this frame.
            state.presented_kbps = state.presented_offered_kbps = 0.
            state.presented_bytes = 0
            state.presented_queue_since = None
        self._update(now)

    @staticmethod
    def _presentation_fresh(state: _ReceiverFeedback, now: float) -> bool:
        return now - state.presented_time < 1.5

    @staticmethod
    def _packet_fresh(state: _ReceiverFeedback, now: float) -> bool:
        return state.packet_delivery is not None and state.packet_delivery.fresh(now)

    def _delivery_fresh(self, state: _ReceiverFeedback, now: float) -> bool:
        return self._packet_fresh(state, now) or self._presentation_fresh(state, now)

    def _delivery_clear(self, state: _ReceiverFeedback, now: float) -> bool:
        if self._packet_fresh(state, now):
            return state.packet_delivery.valid and state.packet_delivery.queue_excess <= .08
        return not self._presentation_fresh(state, now) or state.presented_delay <= state.presented_base + .08

    def _delivery_demand(self, state: _ReceiverFeedback, now: float) -> bool:
        if self._packet_fresh(state, now):
            return state.packet_delivery.valid and state.packet_delivery.kbps >= self.current_kbps * .4
        return self._presentation_fresh(state, now) and state.presented_kbps >= self.current_kbps * .4

    def presentation_backpressure(self, peer: object, waited: float) -> None:
        state = self._receivers.get(peer)
        if state is None or waited < .002:
            return
        now = self._clock()
        state.credit_samples = [(t, d) for t, d in state.credit_samples if now - t < .6][-31:]
        state.credit_samples.append((now, min(.5, waited)))
        self._update(now)

    def _presentation_queued(self, state: _ReceiverFeedback, now: float) -> bool:
        if self._packet_fresh(state, now):
            # Host receipt/display scheduling cannot override actual packet
            # arrival intervals, including the first interval after TCP repair.
            delivery = state.packet_delivery
            if delivery.queued:
                return True
            # A flight-limited sender hides an excessive target from the
            # offered/delivered comparison. Standing age alone can also be a
            # longer route, so require frames actually waiting for that flight
            # and a target above delivery; the resulting cut ends both.
            return (delivery.standing and delivery.capacity_kbps < self.current_kbps * .85 and
                    sum(d for t, d in state.credit_samples if now - t < .6) >= .1)
        credit = [(t, d) for t, d in state.credit_samples if now - t < .6]
        # After a path decrease, old flight can still be much older than
        # baseline while the already reduced target is draining it. Matched
        # recent frames must show both faster delivery than offered load and
        # a falling age, with enough bytes to exclude tiny-frame/ACK jitter.
        # Credit waits alone must not repeatedly cut that recovering target.
        samples = state.presented_samples
        draining = (state.presented_bytes >= VIDEO_DELIVERY_MIN_BYTES and len(samples) >= 2 and
                    state.presented_offered_kbps > 0 and
                    state.presented_kbps >= state.presented_offered_kbps * 1.05 and
                    state.presented_delay <= samples[0][0] - samples[0][1] - .005)
        blocked = (state.presented_delay > state.presented_base + .1 and
                   len(credit) >= 2 and credit[-1][0] - credit[0][0] >= .09
                   and sum(d for _, d in credit) >= .1 and
                   (state.feedback_kind != 'received' or
                    (len(samples) >= 2 and state.presented_bytes >= VIDEO_DELIVERY_MIN_BYTES)))
        # The first receipt after TCP repair has no recent delivery pair.
        # Its age plus waits from before that receipt cannot establish a
        # smaller path. Raw/FIFO backpressure already bounds admission while
        # waiting for new matched bytes; legacy display feedback is unchanged.
        # A severe delivery decrease needs an immediate response. A moderate
        # slowdown can instead be one repaired TCP segment: require matched
        # old receipts spanning100ms before treating that short interval as a
        # new capacity. Time passing without another receipt cannot confirm
        # it. Raw/FIFO credit still bounds admission in the meantime.
        # Display-only feedback retains its longer-window behavior.
        old_receipt_since = samples[-1][0] if samples else now
        for arrived, sent_at, _ in reversed(samples):
            if arrived - sent_at <= state.presented_base + .1:
                break
            old_receipt_since = arrived
        delivery_confirmed = (state.feedback_kind != 'received' or
                              state.presented_kbps < state.presented_offered_kbps * .5 or
                              (len(samples) >= 2 and
                               samples[-1][0] - old_receipt_since >= .1))
        delivering_slower = (state.presented_bytes >= VIDEO_DELIVERY_MIN_BYTES and
                            bool(credit) and sum(d for _, d in credit) >= .02 and
                            state.presented_delay > state.presented_base + .1 and
                            delivery_confirmed and
                            state.presented_kbps < state.presented_offered_kbps * .85)
        return (self._presentation_fresh(state, now) and not draining and ((blocked and delivery_confirmed) or delivering_slower or
                (state.presented_queue_since is not None and now - state.presented_queue_since >= .3)))

    def _update(self, now: float) -> None:
        if not self.enabled:
            return
        # REMB can be app-limited on an idle desktop. Require fresh receiver
        # evidence and actual media demand; delay noise and idle estimates
        # must not continually reconfigure an encoder.
        fresh = [s for s in self._receivers.values() if now - s.loss_time < 6 or
                 self._delivery_fresh(s, now)]
        bad = [s for s in fresh if (now - s.loss_time < 6 and s.loss >= .03) or self._presentation_queued(s, now) or
               (not self._delivery_fresh(s, now) and s.queue_since is not None and now - s.queue_since >= 3 and
                s.sending_kbps >= self.current_kbps * .5)]
        if bad:
            self._healthy_since = now
        packet_feedback = bool(fresh) and all(self._packet_fresh(s, now) for s in fresh)
        if packet_feedback and any(s.packet_delivery.overusing for s in fresh):
            # A growing packet-delay trend restarts recovery evidence even
            # before a canonical cut. A short queue-level pulse alone defers
            # the current probe below; restarting the whole interval on every
            # such pulse can strand an active stream at its reduced quality.
            # Invalid/small windows still cannot prove capacity, and stale
            # flow restarts the timer when matched packets resume.
            self._healthy_since = now
        pending = [s for s in bad if (s.sequence != s.reduced_sequence or
                    (self._presentation_queued(s, now) and
                     ((s.packet_delivery.serial != s.reduced_packet_serial) if self._packet_fresh(s, now)
                      else (s.presented_serial != s.reduced_presented_serial))))
                   and (not self._delivery_fresh(s, now) or
                        (s.packet_delivery.sent_at if self._packet_fresh(s, now)
                         else s.presented_sent_at) >= self._changed + .5)]
        # Matched packets permit bounded probes after the flight clears.
        # A failed probe backs off separately below; an unrelated short TCP
        # slowdown need not hold a healthy path at low quality for30 seconds.
        # Frame receipts retain six-second steps, legacy/mixed feedback ten.
        probe_interval = 2 if packet_feedback else 6 if fresh and all(
            self._packet_fresh(s, now) or (s.feedback_kind == 'received' and self._presentation_fresh(s, now))
            for s in fresh) else 10
        if not fresh or now - self._changed < (1 if pending else probe_interval):
            return
        target = self.current_kbps
        ceiling = self.maximum_kbps
        loss = max((s.loss for s in bad if now - s.loss_time < 6), default=0.)
        queued = any(self._presentation_queued(s, now) or
                     (s.queue_since is not None and now - s.queue_since >= 3) for s in bad)
        if pending:
            # Consume each congestion report once. Repeated REMB packets must
            # not apply an old loss/RTT sample again while the path is draining.
            factor = .5 if max((s.loss for s in pending if now - s.loss_time < 6), default=0.) >= .12 else .75
            lossy = [s for s in pending if now - s.loss_time < 6 and s.loss >= .03]
            if lossy:
                learned = self._learn_loss_ceiling(lossy, now)
                if learned is not None:
                    ceiling = min(ceiling, learned)
            for state in fresh:
                if state in pending and self._presentation_queued(state, now):
                    # Video's receipts state only its own part of the path. Exact
                    # records shared it, and this target has to pay for both.
                    shared = next((self._shared_kbps[peer]() for peer, value in self._receivers.items()
                                   if value is state and peer in self._shared_kbps), 0)
                    if self._packet_fresh(state, now):
                        delivery = state.packet_delivery
                        # The codec stays at 70% of this target: a stepped link's
                        # margin here would only slow the following IDR's pacing.
                        ceiling = min(ceiling, max(500, int(delivery.capacity_kbps * (1 if delivery.step else .9)) + shared))
                    elif state.presented_bytes >= VIDEO_DELIVERY_MIN_BYTES:
                        ceiling = min(ceiling, max(500, int(state.presented_kbps * .9) + shared))
                elif not self._delivery_fresh(state, now) and now - state.remb_time < 5:
                    ceiling = min(ceiling, max(500, int(state.remb * .8 / 1000) - 128))
            target = min(ceiling, int(target * factor))
        elif (not bad and now >= self._probe_not_before and
              now - self._healthy_since >= (2 if packet_feedback else 10)
              and (not packet_feedback or all(s.packet_delivery.queue_excess <= .02 for s in fresh))
              and all(self._delivery_clear(s, now) for s in fresh) and any(
                (now - s.loss_time < 6 and s.sending_kbps >= self.current_kbps * .7) or
                (self._delivery_demand(s, now) and self._delivery_clear(s, now)) for s in fresh)):
            # Every reporting viewer must have drained before an active
            # probe. Fresh legacy estimates still bound old clients; an
            # app-limited estimate alone never cuts quality.
            for state in fresh:
                # Fresh, low-age presentation permits a bounded active probe:
                # REMB alone cannot distinguish a limited encoder from a
                # limited path. Legacy viewers keep the previous ceiling.
                if not self._delivery_fresh(state, now) and now - state.remb_time < 5:
                    ceiling = min(ceiling, max(500, int(state.remb * .9 / 1000)))
            step = target + max(250, int(target * .25))
            if self.loss_ceiling_kbps is not None:
                if target < self.loss_ceiling_kbps:
                    step = min(step, self.loss_ceiling_kbps)
                    if step == self.loss_ceiling_kbps:
                        # Hold the ceiling a full probe interval first.
                        self._loss_probe_not_before = max(self._loss_probe_not_before,
                                                          now + LOSS_PROBE_INTERVAL)
                elif now >= self._loss_probe_not_before:
                    # The current target held without loss: it is known to
                    # work. Probe a little above it, then wait again.
                    self.loss_ceiling_kbps = target
                    step = target + max(250, int(target * LOSS_PROBE_STEP))
                    self._loss_probe_not_before = now + LOSS_PROBE_INTERVAL
                else:
                    step = target
            target = max(target, min(ceiling, step))
        target = max(500, min(self.maximum_kbps, target))
        if target == self.current_kbps:
            return
        try:
            self._apply(target)
        except BridgeError:
            return
        if target < self.current_kbps:
            for state in pending:
                state.reduced_sequence = state.sequence
                state.reduced_presented_serial = state.presented_serial
                if state.packet_delivery is not None:
                    state.reduced_packet_serial = state.packet_delivery.serial
            if any(self._presentation_queued(s, now) for s in pending):
                if packet_feedback:
                    # Congestion shortly after a probe demonstrates a real
                    # bottleneck: retry progressively less often. A later
                    # independent incident starts with the short cooldown.
                    self._packet_probe_backoff = (min(30., self._packet_probe_backoff * 2)
                        if now - self._last_packet_probe < 6 else 6.)
                    self._probe_not_before = now + self._packet_probe_backoff
                else:
                    self._probe_not_before = now + 30
        elif packet_feedback:
            self._last_packet_probe = now
        self.current_kbps, self._changed = target, now
        for listener in tuple(self._listeners.values()):
            listener(target)
        print(f"qsm-direct-terminal: adaptive video bitrate_kbps={target} "
              f"maximum_kbps={self.maximum_kbps} receivers={len(fresh)} "
              f"loss={loss:.4f} queued={int(queued)} remb_ceiling_kbps={ceiling} "
              f"loss_ceiling_kbps={self.loss_ceiling_kbps or 0} "
              f"loss_probe_backoff_s={self.loss_probe_backoff:.0f}",
              file=sys.stderr, flush=True)


class _H264Packetizer(H264Encoder):
    """RFC 6184 single-NAL/FU-A payloads with QSM's VPN-safe size budget.

    Keep aiortc's encoder and Annex-B parser, but scope packet sizing to this
    sender instead of changing the third-party module's global PACKET_MAX.
    Small NALs travel individually; aggregation is optional in mode 1.
    """

    @classmethod
    def _packetize(cls, packages: Any) -> list[bytes]:
        payloads: list[bytes] = []
        for nal in packages:
            if len(nal) <= VIDEO_RTP_PAYLOAD_MAX:
                payloads.append(nal)
                continue
            indicator = (nal[0] & 0xE0) | 28
            nal_type = nal[0] & 0x1F
            available = VIDEO_RTP_PAYLOAD_MAX - 2
            for offset in range(1, len(nal), available):
                end = min(len(nal), offset + available)
                flags = nal_type | (0x80 if offset == 1 else 0) | (0x40 if end == len(nal) else 0)
                payloads.append(bytes([indicator, flags]) + nal[offset:end])
        return payloads


def _install_transport_feedback_capabilities() -> None:
    # Negotiation remains an intersection with the actual browser offer.
    # No third-party files or packages are changed by this process-local capability.
    ids = {ext.id for values in aiortc_codecs.HEADER_EXTENSIONS.values() for ext in values}
    extension_id = next(i for i in range(1, 15) if i not in ids)
    for kind in ('audio', 'video'):
        if not any(ext.uri == transport_feedback.URI for ext in aiortc_codecs.HEADER_EXTENSIONS[kind]):
            aiortc_codecs.HEADER_EXTENSIONS[kind].append(
                RTCRtpHeaderExtensionParameters(id=extension_id, uri=transport_feedback.URI))
        for codec in aiortc_codecs.CODECS[kind]:
            if codec.mimeType.lower().endswith('/rtx'):
                continue
            if not any(fb.type == 'transport-cc' for fb in codec.rtcpFeedback):
                codec.rtcpFeedback.append(RTCRtcpFeedback(type='transport-cc'))


def _install_h264_packetizer() -> None:
    global _H264_PACKETIZER_INSTALLED
    with _HEVC_CODEC_LOCK:
        if _H264_PACKETIZER_INSTALLED:
            return
        original = aiortc_rtcrtpsender.get_encoder
        def get_encoder(codec: RTCRtpCodecParameters) -> object:
            if codec.mimeType.lower() == "video/h264":
                return _H264Packetizer()
            return original(codec)
        aiortc_rtcrtpsender.get_encoder = get_encoder
        _H264_PACKETIZER_INSTALLED = True


class _RedPacketizer:
    """RFC 2198 audio redundancy for already encoded Opus packets.

    Each RTP packet carries the previous Opus packet before the current one.
    The browser then replaces one lost packet by its copy instead of
    concealing 20 ms. A relay that drops datagrams while a video burst fills
    its buffer mostly loses single audio packets, which this recovers. A
    packet too large for two, or after a timestamp jump, goes alone.
    """

    def __init__(self, primary_payload_type: int) -> None:
        if not 0 <= primary_payload_type <= 127:
            raise ValueError("invalid RED primary payload type")
        self.primary_payload_type = primary_payload_type
        self._previous: tuple[int, bytes] | None = None

    def pack(self, packet: Any) -> tuple[list[bytes], int]:
        timestamp = convert_timebase(packet.pts, packet.time_base, AUDIO_TIME_BASE)
        data = bytes(packet)
        previous, self._previous = self._previous, (timestamp, data)
        primary = bytes([self.primary_payload_type]) + data
        if previous is not None:
            offset = timestamp - previous[0]
            redundant = previous[1]
            if (0 < offset < 1 << 14 and len(redundant) < 1 << 10 and
                    5 + len(redundant) + len(data) <= AUDIO_RED_PAYLOAD_MAX):
                header = struct.pack("!I", 1 << 31 | self.primary_payload_type << 24 |
                                     offset << 10 | len(redundant))
                return [header + primary[:1] + redundant + data], timestamp
        return [primary], timestamp


def _red_primary(payload: bytes) -> bytes | None:
    """The primary block of an RFC 2198 payload, or None if malformed."""
    position = skipped = 0
    while position < len(payload) and payload[position] & 0x80:
        if position + 4 > len(payload):
            return None
        skipped += int.from_bytes(payload[position + 2:position + 4], "big") & 0x3FF
        position += 4
    position += 1 + skipped
    return payload[position:] if position <= len(payload) else None


class _RedDecoder:
    """The browser's microphone, when it sends RED: decode the primary."""

    def __init__(self, decoder: Any) -> None:
        self._decoder = decoder

    def decode(self, encoded_frame: Any) -> list[Any]:
        primary = _red_primary(encoded_frame.data)
        if not primary:
            return []
        encoded_frame.data = primary
        return self._decoder.decode(encoded_frame)


def _install_audio_red() -> None:
    """Offer RFC 2198 redundant Opus to browsers that offer it themselves."""
    global _AUDIO_RED_INSTALLED
    with _HEVC_CODEC_LOCK:
        if _AUDIO_RED_INSTALLED:
            return
        codecs = aiortc_codecs.CODECS["audio"]
        if not any(codec.mimeType.lower() == "audio/red" for codec in codecs):
            # The answer takes the browser's payload types; see
            # _apply_audio_red_offer.
            codecs.append(RTCRtpCodecParameters(mimeType="audio/red", clockRate=48_000,
                                                channels=2, payloadType=63))
        send = aiortc_rtcrtpsender.get_encoder

        def get_encoder(codec: RTCRtpCodecParameters) -> object:
            if codec.mimeType.lower() == "audio/red":
                return _RedPacketizer(next(int(key.split("/")[0]) for key in codec.parameters))
            return send(codec)
        aiortc_rtcrtpsender.get_encoder = get_encoder
        receive = aiortc_rtcrtpreceiver.get_decoder

        def get_decoder(codec: RTCRtpCodecParameters) -> object:
            if codec.mimeType.lower() == "audio/red":
                return _RedDecoder(receive(RTCRtpCodecParameters(
                    mimeType="audio/opus", clockRate=48_000, channels=2, payloadType=111)))
            return receive(codec)
        aiortc_rtcrtpreceiver.get_decoder = get_decoder
        _AUDIO_RED_INSTALLED = True


def _audio_red_enabled() -> bool:
    return os.environ.get("QSM_DIRECT_AUDIO_RED", "1") != "0"


def _red_offer_payload_type(sdp: str) -> int | None:
    """The payload type of the browser's RED line in its first audio section."""
    audio = False
    for line in sdp.splitlines():
        if line.startswith("m="):
            if audio:
                return None
            audio = line.startswith("m=audio ")
        elif audio:
            match = re.fullmatch(r"a=rtpmap:(\d+) red/48000/2", line.strip(), re.IGNORECASE)
            if match:
                return int(match.group(1))
    return None


def _apply_audio_red_offer(transceiver: object, sdp: str) -> bool:
    """Give the negotiated RED codec the browser's payload types.

    aiortc keeps its own payload type for a static-range value such as
    Chrome's 63, and its own empty fmtp. The answer and our packets must use
    the browser's RED payload type and name its Opus payload type as the
    block type. Without a usable offer RED is dropped and Opus goes alone.
    """
    codecs = list(getattr(transceiver, "_codecs", []))
    red = next((c for c in codecs if c.mimeType.lower() == "audio/red"), None)
    if red is None:
        return False
    opus = next((c for c in codecs if c.mimeType.lower() == "audio/opus"), None)
    offered = _red_offer_payload_type(sdp)
    if opus is None or offered is None:
        transceiver._codecs = [c for c in codecs if c is not red]
        return False
    red.payloadType = offered
    red.parameters = {f"{opus.payloadType}/{opus.payloadType}": None}
    return True


class _HevcPacketizer:
    """RFC 7798 packetizer for an already encoded Annex-B HEVC access unit.

    QSM never asks aiortc to encode HEVC.  The node's verified hardware
    encoder writes an Annex-B access unit and this small adapter supplies the
    part aiortc intentionally does not yet implement: single-NAL and
    fragmentation-unit RTP payloads.  Keeping it here preserves the
    no-decode/no-reencode path used by H.264.
    """

    @staticmethod
    def _split_annex_b(data: bytes) -> list[bytes]:
        result: list[bytes] = []
        start = 0
        while True:
            marker = data.find(b"\x00\x00\x01", start)
            if marker < 0:
                break
            nal_start = marker + 3
            # A four-byte Annex-B marker is the same three-byte marker with
            # one preceding zero.  Exclude it from the previous NAL rather
            # than exposing a spurious trailing byte to RFC 7798.
            if marker > 0 and data[marker - 1] == 0:
                marker -= 1
                nal_start = marker + 4
            next_marker = data.find(b"\x00\x00\x01", nal_start)
            if next_marker < 0:
                nal = data[nal_start:]
                if nal:
                    result.append(nal)
                break
            nal_end = next_marker - 1 if next_marker > 0 and data[next_marker - 1] == 0 else next_marker
            nal = data[nal_start:nal_end]
            if nal:
                result.append(nal)
            start = next_marker
        return result

    @staticmethod
    def _packetize_nal(nal: bytes) -> list[bytes]:
        if len(nal) < 2:
            raise BridgeError("malformed HEVC access unit")
        if len(nal) <= VIDEO_RTP_PAYLOAD_MAX:
            return [nal]
        # RFC 7798 section 4.4.3: FU PayloadHdr retains F and LayerId/TID,
        # replaces the NAL type with 49, then carries S/E and the original
        # six-bit type in a one-byte FU header.
        fu_indicator = bytes([(nal[0] & 0x81) | (49 << 1), nal[1]])
        original_type = (nal[0] >> 1) & 0x3f
        available = VIDEO_RTP_PAYLOAD_MAX - 3
        payload = memoryview(nal)[2:]
        result: list[bytes] = []
        offset = 0
        while offset < len(payload):
            end = min(len(payload), offset + available)
            flags = original_type
            if offset == 0:
                flags |= 0x80
            if end == len(payload):
                flags |= 0x40
            result.append(fu_indicator + bytes([flags]) + payload[offset:end].tobytes())
            offset = end
        return result

    def encode(self, _frame: object, force_keyframe: bool = False) -> tuple[list[bytes], int]:
        del force_keyframe
        raise BridgeError("HEVC packetizer accepts only encoded access units")

    def pack(self, packet: av.Packet) -> tuple[list[bytes], int]:
        if not isinstance(packet, av.Packet):
            raise BridgeError("HEVC packetizer received an invalid access unit")
        nals = self._split_annex_b(bytes(packet))
        if not nals:
            raise BridgeError("HEVC access unit has no Annex-B NAL")
        payloads: list[bytes] = []
        for nal in nals:
            payloads.extend(self._packetize_nal(nal))
        return payloads, convert_timebase(packet.pts, packet.time_base, VIDEO_TIME_BASE)


def _install_hevc_packetizer() -> None:
    """Add a narrowly scoped H.265 sender capability to aiortc once.

    aiortc's built-in codecs intentionally omit HEVC.  Its SDP machinery is
    generic for non-H.264 video codecs, however, and its RTP sender accepts an
    externally encoded :class:`av.Packet`.  Registering the RFC 7798
    capability and packetizer at process startup lets normal offer/answer
    intersection decide whether the *actual browser* supports it.
    """
    global _HEVC_PACKETIZER_INSTALLED
    with _HEVC_CODEC_LOCK:
        if _HEVC_PACKETIZER_INSTALLED:
            return
        codecs = aiortc_codecs.CODECS["video"]
        if not any(codec.mimeType.lower() == "video/h265" for codec in codecs):
            # 103/104 follow aiortc's built-in 97..102 dynamic assignments.
            # During offer/answer aiortc replaces those values with the
            # browser's offered payload types, just as it does for H.264.
            codecs.extend([
                RTCRtpCodecParameters(
                    mimeType="video/H265", clockRate=90_000, payloadType=103,
                    rtcpFeedback=[
                        RTCRtcpFeedback(type="nack"),
                        RTCRtcpFeedback(type="nack", parameter="pli"),
                        RTCRtcpFeedback(type="goog-remb"),
                    ],
                    # RFC 7798 section 7.1 parameters describing what the
                    # verified NVENC/QSV/VA-API lane actually emits: Main
                    # profile, Main tier, level 4 for 1280x800 at 60 fps,
                    # single RTP stream.  libwebrtc treats an H265 codec
                    # without fmtp as Main/tier 0/level 3.1 and requires
                    # profile, tier *and* level to be equal before it counts
                    # the answer as the codec it offered; an answer without
                    # these parameters left Chrome with a negotiated codec it
                    # never decoded.  answer_offer() replaces them with the
                    # browser's own offered values.
                    parameters=dict(H265_DEFAULT_PARAMETERS),
                ),
                RTCRtpCodecParameters(
                    mimeType="video/rtx", clockRate=90_000, payloadType=104,
                    parameters={"apt": 103},
                ),
            ])
        original = aiortc_rtcrtpsender.get_encoder
        if not getattr(original, "_qsm_hevc_packetizer", False):
            def get_encoder(codec: RTCRtpCodecParameters) -> object:
                if codec.mimeType.lower() == "video/h265":
                    return _HevcPacketizer()
                return original(codec)
            setattr(get_encoder, "_qsm_hevc_packetizer", True)
            aiortc_rtcrtpsender.get_encoder = get_encoder
        _HEVC_PACKETIZER_INSTALLED = True


def _h265_offer_details(sdp: str) -> tuple[dict[str, str], int | None]:
    """Return the fmtp parameters and payload type of the browser's H265 line.

    A browser identifies its H265 codec by profile, tier and level, and it
    binds its receiver to the payload type *it* offered.  Chrome allocates
    H265 below the 96..127 dynamic range (49 with RTX 50, Main 10 on 51) and
    reuses 103 for an H.264 RTX stream; aiortc only adopts an offered payload
    type from the dynamic range, so an answer had to be pinned to the
    browser's number explicitly or every RTP packet was discarded as an
    unknown type (packetsReceived climbing, framesReceived 0, no PLI).
    Values are copied verbatim within a bounded token alphabet; an offer
    without parameters keeps the defaults describing the encoder's stream.
    """
    try:
        description = SessionDescription.parse(sdp)
    except (TypeError, ValueError) as error:
        raise BridgeError("invalid browser WebRTC offer") from error
    candidates: list[tuple[dict[str, str], int]] = []
    for media in description.media:
        if media.kind != "video":
            continue
        for codec in media.rtp.codecs:
            if codec.mimeType.lower() not in {"video/h265", "video/hevc"}:
                continue
            parameters = {
                key: str(value) for key, value in (codec.parameters or {}).items()
                if key in H265_FMTP_KEYS and _H265_FMTP_VALUE.fullmatch(str(value))
            }
            payload_type = codec.payloadType
            if type(payload_type) is not int or not 0 <= payload_type <= 127:
                continue
            candidates.append((parameters, payload_type))
    for parameters, payload_type in candidates:
        if parameters.get("profile-id", "1") == "1":
            return {**H265_DEFAULT_PARAMETERS, **parameters}, payload_type
    return dict(H265_DEFAULT_PARAMETERS), None


def _apply_h265_offer(parameters: dict[str, str], payload_type: int | None) -> None:
    """Make the registered H265 capability answer with the browser's values.

    aiortc keeps one process-wide codec list, so the H265 entry and its RTX
    companion are rewritten under the lock right before negotiation.  A
    payload type outside aiortc's dynamic range would otherwise never be
    adopted from the offer.
    """
    with _HEVC_CODEC_LOCK:
        hevc = None
        for codec in aiortc_codecs.CODECS["video"]:
            if codec.mimeType.lower() == "video/h265":
                codec.parameters = dict(parameters)
                if payload_type is not None:
                    codec.payloadType = payload_type
                hevc = codec
        if hevc is None:
            return
        for codec in aiortc_codecs.CODECS["video"]:
            if codec.mimeType.lower() == "video/rtx" and codec.parameters.get("apt") in {103, hevc.payloadType}:
                codec.parameters = {"apt": hevc.payloadType}


def _independent_application_mid(sdp: str) -> str | None:
    """Select an initial SCTP section which permits declining BUNDLE.

    Keep RTP audio/video together. A bundle-only/rejected application, an
    application tag, or ambiguous MID/grouping retains the offered layout.
    The caller has already bounded and validated this single-use offer.
    """
    sections: list[list[str]] = []
    session: list[str] = []
    for line in sdp.splitlines():
        if line.startswith('m='):
            sections.append([line])
        elif sections:
            sections[-1].append(line)
        else:
            session.append(line)
    applications = [s for s in sections if s[0].startswith('m=application ')]
    if len(applications) != 1:
        return None
    app = applications[0]
    fields = app[0].split()
    if (len(fields) < 3 or not fields[1].isdigit() or not 0 < int(fields[1]) <= 65535 or
            'a=bundle-only' in app):
        return None
    mids = [[line[6:] for line in section if line.startswith('a=mid:')] for section in sections]
    if any(len(values) != 1 or not values[0] or any(c.isspace() for c in values[0]) for values in mids):
        return None
    known_mids = {values[0] for values in mids}
    if len(known_mids) != len(mids):
        return None
    mid = mids[sections.index(app)][0]
    groups = [line.split()[1:] for line in session if line.startswith('a=group:BUNDLE ')]
    grouped = [value for group in groups for value in group]
    if len(grouped) != len(set(grouped)) or any(value not in known_mids for value in grouped):
        return None
    containing = [group for group in groups if mid in group]
    if len(containing) != 1 or containing[0][0] == mid or containing[0].count(mid) != 1:
        return None
    return mid


def _exclude_bundle_mid(sdp: str, mid: str) -> str:
    lines = sdp.splitlines()
    for index, line in enumerate(lines):
        if line.startswith('a=group:BUNDLE '):
            lines[index] = 'a=group:BUNDLE ' + ' '.join(value for value in line.split()[1:] if value != mid)
    return '\r\n'.join(lines) + '\r\n'


class BridgeError(RuntimeError):
    """A local bridge configuration or packet was invalid."""


@dataclass(frozen=True)
class EncodedUnit:
    """One fully reassembled encoded access unit."""

    data: bytes
    keyframe: bool
    duration: int
    timestamp: int | None = None
    capture: int | None = None
    region: tuple[int, int, int, int, int, int] | None = None
    refresh_token: int = 0
    codec_bitrate: int = 0


@dataclass(frozen=True)
class GuestCursor:
    """One complete QEMU Display1 guest cursor state.

    ``bgra`` is QEMU's native little-endian ARGB pixel storage. It is kept
    out of the video stream and converted to canvas RGBA only by the browser.
    """

    sequence: int
    shape_id: int
    visible: bool
    x: int
    y: int
    width: int
    height: int
    hotspot_x: int
    hotspot_y: int
    bgra: bytes


def _trim_cursor(cursor: GuestCursor) -> tuple[int, int, int, int, bytes]:
    """Crop to the visible pixels and hotspot: compositors hand out a fixed 64x64 buffer."""
    width, stride, bgra = cursor.width, cursor.width * 4, cursor.bgra
    rows = [y for y in range(cursor.height) if any(bgra[y * stride + 3:(y + 1) * stride:4])]
    columns = [x for x in range(width) if any(bgra[x * 4 + 3::stride])]
    left, right = min(columns + [cursor.hotspot_x]), max(columns + [cursor.hotspot_x])
    top, bottom = min(rows + [cursor.hotspot_y]), max(rows + [cursor.hotspot_y])
    pixels = b"".join(bgra[y * stride + left * 4:y * stride + (right + 1) * 4] for y in range(top, bottom + 1))
    return right - left + 1, bottom - top + 1, cursor.hotspot_x - left, cursor.hotspot_y - top, pixels


class _VideoAssembler:
    """Recover only complete ordered access units after local packet loss."""

    def __init__(self, fps: int) -> None:
        if not 10 <= fps <= 240:
            raise BridgeError("invalid video frame rate")
        self._nominal_duration = 90_000 // fps
        # Older workers produce a fixed cadence. New workers explicitly stamp
        # encoded pictures on their monotonic media clock: raw pictures may be
        # skipped under congestion, so assigning each AU 1/fps would accumulate
        # presentation delay. Display1 damage timing is not used as that clock.
        self._frame: int | None = None
        self._fragment = 0
        self._keyframe = False
        self._parts: list[bytes] = []
        self._size = 0
        self._timed = False
        self._captured = False
        self._region = False
        self._refresh = False

    def _reset(self) -> None:
        self._frame = None
        self._fragment = 0
        self._keyframe = False
        self._parts = []
        self._size = 0
        self._timed = False
        self._captured = False
        self._region = False
        self._refresh = False

    def add(self, frame: int, fragment: int, flags: int, data: bytes) -> EncodedUnit | None:
        if flags & (PACKET_AUDIO | PACKET_CONFIG):
            raise BridgeError("video socket received a non-video packet")
        if flags & PACKET_FIRST:
            if fragment != 0:
                raise BridgeError("video access unit starts at a nonzero fragment")
            self._reset()
            self._frame = frame
            self._timed = bool(flags & PACKET_VIDEO_TIME)
            self._captured = bool(flags & PACKET_CAPTURE_TIME)
            self._region = bool(flags & PACKET_REGION)
            self._refresh = bool(flags & PACKET_REFRESH)
            if self._refresh and not self._captured:
                raise BridgeError('refresh metadata requires capture metadata')
            if self._captured and not self._timed:
                raise BridgeError("capture metadata requires a timed picture")
        if self._frame is None:
            return None
        if (frame != self._frame or fragment != self._fragment or
                bool(flags & PACKET_VIDEO_TIME) != self._timed or
                bool(flags & PACKET_CAPTURE_TIME) != self._captured or
                bool(flags & PACKET_REGION) != self._region or
                bool(flags & PACKET_REFRESH) != self._refresh):
            # The Unix sender intentionally drops rather than blocks a
            # local encoder. Do not emit a corrupt partial frame; wait
            # for the next FIRST boundary instead.
            self._reset()
            return None
        self._size += len(data)
        if self._size > MAX_ACCESS_UNIT_BYTES:
            self._reset()
            raise BridgeError("encoded video access unit is too large")
        self._parts.append(data)
        self._fragment += 1
        self._keyframe = self._keyframe or bool(flags & PACKET_IDR)
        if not flags & PACKET_END:
            return None
        payload = b"".join(self._parts)
        timestamp = None
        if self._timed:
            if len(payload) <= 8:
                self._reset()
                raise BridgeError("timed video access unit has no picture")
            timestamp = struct.unpack_from("!Q", payload)[0]
            payload = payload[8:]
        capture = None
        if self._captured:
            if len(payload) <= 8:
                self._reset()
                raise BridgeError("capture metadata has no picture")
            capture = struct.unpack_from("!Q", payload)[0]
            payload = payload[8:]
        region = None
        if self._region:
            if not capture or len(payload) <= 12:
                self._reset(); raise BridgeError("invalid video region metadata")
            region = struct.unpack_from("!HHHHHH", payload)
            sw, sh, x, y, w, h = region
            if (not sw or not sh or sw > 16384 or sh > 16384 or sw * sh > exact_ui.MAX_PIXELS or
                    not w or not h or x + w > sw or y + h > sh):
                self._reset(); raise BridgeError("invalid video region geometry")
            payload = payload[12:]
        refresh_token = codec_bitrate = 0
        if self._refresh:
            if len(payload) <= 12:
                self._reset(); raise BridgeError('refresh metadata has no picture')
            refresh_token, codec_bitrate = struct.unpack_from('!QI', payload)
            if not refresh_token or not 500 <= codec_bitrate <= 100000:
                self._reset(); raise BridgeError('invalid confirmed refresh metadata')
            payload = payload[12:]
        result = EncodedUnit(data=payload, keyframe=self._keyframe,
                             duration=self._nominal_duration, timestamp=timestamp, capture=capture, region=region,
                             refresh_token=refresh_token, codec_bitrate=codec_bitrate)
        self._reset()
        return result


class _AudioAssembler:
    """Validate Opus packet timing metadata and produce raw Opus packets."""

    def __init__(self) -> None:
        self._samples_per_frame: int | None = None
        self._last_packet: int | None = None

    @property
    def samples_per_frame(self) -> int | None:
        return self._samples_per_frame

    def add(self, frame: int, fragment: int, flags: int, data: bytes) -> EncodedUnit | None:
        expected = PACKET_FIRST | PACKET_END | PACKET_AUDIO
        if (flags & expected) != expected:
            raise BridgeError("malformed Opus tap packet")
        if flags & PACKET_CONFIG:
            if frame != 0 or data or not 120 <= fragment <= 2880:
                raise BridgeError("malformed Opus tap configuration")
            self._samples_per_frame = fragment
            return None
        if fragment != 0 or not data:
            raise BridgeError("malformed Opus media packet")
        if self._samples_per_frame is None:
            raise BridgeError("Opus packet arrived before negotiated duration")
        if self._last_packet is not None and frame < self._last_packet:
            raise BridgeError("Opus packet sequence moved backwards")
        self._last_packet = frame
        return EncodedUnit(data=data, keyframe=False, duration=self._samples_per_frame)


class _PacketTrack(MediaStreamTrack):
    """A bounded async source that keeps encoded packets encoded."""

    def __init__(self, kind: str, *, maximum_queue: int) -> None:
        super().__init__()
        self.kind = kind
        self._queue: asyncio.Queue[tuple[EncodedUnit, int] | None] = asyncio.Queue(maxsize=maximum_queue)
        self._pts = 0
        self._timestamp_origin: int | None = None
        self._closed = False
        self._waiting_for_keyframe = kind == "video"
        self._last_recovery_request = float("-inf")
        self.on_keyframe_required: Callable[[], bool | None] | None = None
        self.on_queue_changed: Callable[[], None] | None = None
        self.dropped_units = 0
        self.overflows = 0
        self.delivered_units = 0
        self.current_capture = 0
        self.current_region = None
        self.recoveries = 0
        self.recovery_serial = self.current_recovery_serial = 0
        self._refresh_token = self._refresh_max_rate = 0
        self._refresh_deadline = 0.

    def require_confirmed_refresh(self, token: int, maximum_rate: int) -> None:
        if self._closed or self.kind != 'video':
            return
        if type(token) is not int or not 0 < token < 1 << 64 or type(maximum_rate) is not int or not 500 <= maximum_rate <= 100000:
            raise BridgeError('invalid confirmed refresh boundary')
        self._refresh_token, self._refresh_max_rate = token, maximum_rate
        self._refresh_deadline = time.monotonic() + 2
        # The worker may still be inside its codec reset quiet period. Keep
        # the existing prediction chain until a matching independent picture
        # actually arrives; the request itself cannot create a display gap.

    def _clear_queue(self) -> None:
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
                if item is not None:
                    self.dropped_units += 1
            except asyncio.QueueEmpty:
                break
        if self.on_queue_changed is not None:
            self.on_queue_changed()

    def _request_recovery(self) -> None:
        # A request may arrive before the worker connects, be throttled by a
        # concurrent PLI, or produce an IDR while the sender is still starting.
        # Retry only while waiting: recovery must not rely on periodic IDRs.
        now = time.monotonic()
        if self.on_keyframe_required is not None and now - self._last_recovery_request >= 1.0:
            # A recent RTCP PLI can throttle this callback. That is not an
            # actual recovery request: retry on the next dependent frame
            # instead of manufacturing a one-second blackout. Legacy void
            # callbacks retain their existing successful-dispatch behavior.
            if self.on_keyframe_required() is not False:
                self._last_recovery_request = now

    def put_nowait(self, unit: EncodedUnit) -> None:
        if self._closed:
            return
        # Account for every produced sample, including ones discarded under
        # pressure. Compressing the RTP clock on a drop causes A/V drift.
        pts = self._pts
        if unit.timestamp is not None:
            if self._timestamp_origin is None:
                self._timestamp_origin = unit.timestamp
            pts = max(self._pts, unit.timestamp - self._timestamp_origin)
            # Explicit capture time preserves gaps when the raw-frame budget
            # reduces cadence. A fixed 60-fps clock would accumulate delay.
            self._pts = pts + 1
        else:
            self._pts += unit.duration
        if self.kind == 'video' and self._refresh_token:
            if time.monotonic() >= self._refresh_deadline:
                self._refresh_token = self._refresh_max_rate = 0
                self._last_recovery_request = float('-inf')
            else:
                full_picture = (unit.region is not None and
                                unit.region[2:] == (0, 0, unit.region[0], unit.region[1]))
                if (unit.keyframe and unit.refresh_token == self._refresh_token and
                        (500 <= unit.codec_bitrate <= self._refresh_max_rate or full_picture)):
                    # Retire only uncommitted old work, at the confirmed
                    # replacement boundary. An RTP frame already in progress
                    # still finishes; its sender observes the new serial next.
                    self.recovery_serial += 1
                    self._waiting_for_keyframe = True
                    self._clear_queue()
        if self._queue.full():
            self.overflows += 1
            if self.kind == "video":
                self._clear_queue()
                self._waiting_for_keyframe = True
                self._last_recovery_request = float("-inf")
                self.recovery_serial += 1
            else:
                # Opus packets do not have a video reference chain. Keep the
                # existing bounded audio FIFO and discard only its oldest unit.
                self._queue.get_nowait()
                self.dropped_units += 1
        if self.kind == "video" and self._waiting_for_keyframe:
            if self._refresh_token and time.monotonic() >= self._refresh_deadline:
                # A worker which cannot finish the negotiated repair falls
                # back at an independent picture, never at an arbitrary P.
                self._refresh_token = self._refresh_max_rate = 0
                self._last_recovery_request = float('-inf')
            full_picture = unit.region is not None and unit.region[2:] == (0, 0, unit.region[0], unit.region[1])
            confirmed = (not self._refresh_token or
                         (unit.refresh_token == self._refresh_token and
                          (500 <= unit.codec_bitrate <= self._refresh_max_rate or full_picture)))
            if not unit.keyframe or not confirmed:
                self.dropped_units += 1
                if not self._refresh_token:
                    self._request_recovery()
                return
            self._refresh_token = self._refresh_max_rate = 0
            self._waiting_for_keyframe = False
            self._last_recovery_request = float("-inf")
            self.recoveries += 1
        self._queue.put_nowait((unit, pts))
        if self.on_queue_changed is not None:
            self.on_queue_changed()

    def end_nowait(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.on_keyframe_required = None
        self._clear_queue()
        self.on_queue_changed = None
        self._queue.put_nowait(None)

    async def recv(self) -> av.Packet:
        item = await self._queue.get()
        if self.on_queue_changed is not None:
            self.on_queue_changed()
        if item is None:
            raise MediaStreamError
        unit, pts = item
        self.current_capture = unit.capture or 0
        self.current_region = unit.region
        self.current_recovery_serial = self.recovery_serial
        self.delivered_units += 1
        packet = av.Packet(unit.data)
        packet.pts = pts
        packet.dts = pts
        packet.time_base = VIDEO_TIME_BASE if self.kind == "video" else AUDIO_TIME_BASE
        packet.is_keyframe = unit.keyframe
        return packet


class _TrackFanout:
    """Publish one encoded elementary stream to each browser peer.

    A QEMU Display1 capture must have one producer, but PVE Console is a
    multi-viewer facility.  The ingress thread schedules this object on its
    owning asyncio loop, therefore subscription changes and packet fan-out
    cannot race an individual peer's queue teardown.
    """

    def __init__(self) -> None:
        self._tracks: set[_PacketTrack] = set()
        # H.264 parameter sets are emitted with each IDR by the worker. Keep
        # the current complete IDR so a browser which joins an already-live
        # VM stream never starts by decoding arbitrary P-frames without PPS.
        self._bootstrap: EncodedUnit | None = None
        self._closed = False

    def subscribe(self, *, kind: str, maximum_queue: int) -> _PacketTrack:
        if self._closed:
            raise BridgeError("shared browser media source is closed")
        track = _PacketTrack(kind, maximum_queue=maximum_queue)
        self._tracks.add(track)
        if self._bootstrap is not None:
            track.put_nowait(self._bootstrap)
        return track

    def unsubscribe(self, track: _PacketTrack) -> None:
        if track in self._tracks:
            self._tracks.remove(track)
            track.end_nowait()

    def put_nowait(self, unit: EncodedUnit) -> None:
        if not self._closed:
            # A cached IDR followed by a recent P-frame is not a valid
            # bootstrap: that P-frame also needs all intervening references.
            self._bootstrap = unit if unit.keyframe else None
            for track in tuple(self._tracks):
                track.put_nowait(unit)

    def end_nowait(self) -> None:
        if self._closed:
            return
        self._closed = True
        for track in tuple(self._tracks):
            track.end_nowait()
        self._tracks.clear()
        self._bootstrap = None


class _CursorFanout:
    """Fan out the latest complete guest cursor without retaining a queue.

    Cursor coordinates are replaceable state. A newly opened PVE Console gets
    the last complete shape/position immediately, while a stalled viewer can
    never make Display1, H.264, or another viewer wait behind it.
    """

    def __init__(self) -> None:
        self._listeners: set[Callable[[GuestCursor], None]] = set()
        self._latest: GuestCursor | None = None
        self._closed = False

    def subscribe(self, listener: Callable[[GuestCursor], None]) -> None:
        if self._closed:
            raise BridgeError("shared browser media source is closed")
        self._listeners.add(listener)
        if self._latest is not None:
            listener(self._latest)

    def unsubscribe(self, listener: Callable[[GuestCursor], None]) -> None:
        self._listeners.discard(listener)

    def put_nowait(self, cursor: GuestCursor) -> None:
        if self._closed:
            return
        self._latest = cursor
        for listener in tuple(self._listeners):
            listener(cursor)

    def close(self) -> None:
        self._closed = True
        self._listeners.clear()
        self._latest = None


class UnixTapIngress:
    """Own two private Unix sequenced-packet taps and feed encoded tracks.

    The single allowed producer is the local direct media worker started by
    the terminal service. A new producer connection replaces neither media
    track nor its async queue, so a controlled capture reconnect has one
    stable WebRTC endpoint. Connections from another local UID are rejected
    before any packet bytes are read.
    """

    def __init__(self, runtime_directory: Path, loop: asyncio.AbstractEventLoop,
                 video_track: _PacketTrack, audio_track: _PacketTrack, *, fps: int,
                 expected_uid: int | None = None,
                 on_cursor: Callable[[GuestCursor], None] | None = None,
                 on_ui: Callable[[bytes], None] | None = None,
                 on_ui_info: Callable[[dict[str, Any]], None] | None = None,
                 on_display: Callable[[bool], None] | None = None) -> None:
        self._runtime_directory = runtime_directory
        self._loop = loop
        self._video_track = video_track
        self._audio_track = audio_track
        self._video_assembler = _VideoAssembler(fps)
        self._audio_assembler = _AudioAssembler()
        self._on_cursor = on_cursor
        self._on_ui = on_ui
        self._on_ui_info = on_ui_info
        self._on_display = on_display
        self._cursor_shapes: dict[int, GuestCursor] = {}
        self._expected_uid = os.geteuid() if expected_uid is None else expected_uid
        if not isinstance(self._expected_uid, int) or self._expected_uid < 0:
            raise BridgeError("invalid local producer identity")
        self.video_path = runtime_directory / "browser-video.sock"
        self.audio_path = runtime_directory / "browser-audio.sock"
        self._listeners: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._stopping = threading.Event()
        self._error_lock = threading.Lock()
        self._error: BridgeError | None = None

    @property
    def audio_samples_per_frame(self) -> int | None:
        return self._audio_assembler.samples_per_frame

    def _record_error(self, error: BridgeError) -> None:
        with self._error_lock:
            if self._error is None:
                self._error = error

    def raise_if_failed(self) -> None:
        with self._error_lock:
            if self._error is not None:
                raise self._error

    @staticmethod
    def _validate_runtime_directory(path: Path) -> None:
        try:
            metadata = path.lstat()
        except OSError as error:
            raise BridgeError("browser bridge runtime directory is unavailable") from error
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode) or \
                metadata.st_mode & 0o077:
            raise BridgeError("browser bridge runtime directory is unsafe")

    @staticmethod
    def _validate_socket_path(path: Path) -> None:
        # Keep away from Linux sockaddr_un's pathname ceiling and never remove
        # an arbitrary pre-existing file as part of a bridge startup.
        if path.parent == path or ".." in path.parts or len(os.fsencode(path)) >= 104:
            raise BridgeError("browser bridge Unix socket path is invalid")
        try:
            path.lstat()
        except FileNotFoundError:
            return
        except OSError as error:
            raise BridgeError("browser bridge Unix socket cannot be inspected") from error
        raise BridgeError("browser bridge Unix socket already exists")

    def start(self) -> None:
        self._validate_runtime_directory(self._runtime_directory)
        for path in (self.video_path, self.audio_path):
            self._validate_socket_path(path)
        try:
            for path in (self.video_path, self.audio_path):
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                # A large IDR can span multiple private packet records.  The
                # worker must not drop the tail merely because this ingress
                # thread is scheduling the preceding record into asyncio.
                # This best-effort request remains within PVE's normal 4 MiB
                # system cap and preserves the old bounded behaviour on an
                # unusually restrictive host.
                try:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF,
                                        LOCAL_MEDIA_SOCKET_BUFFER_BYTES)
                except OSError:
                    pass
                listener.bind(os.fspath(path))
                os.chmod(path, 0o600)
                listener.listen(1)
                listener.settimeout(0.25)
                self._listeners.append(listener)
            self._threads = [
                threading.Thread(target=self._serve, args=(self._listeners[0], False),
                                 name="qsm-browser-video-tap", daemon=True),
                threading.Thread(target=self._serve, args=(self._listeners[1], True),
                                 name="qsm-browser-audio-tap", daemon=True),
            ]
            for thread in self._threads:
                thread.start()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _peer_uid(connection: socket.socket) -> int:
        try:
            raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
        except (AttributeError, OSError, struct.error) as error:
            raise BridgeError("cannot verify local media producer") from error
        return uid

    def _publish(self, track: _PacketTrack, unit: EncodedUnit) -> None:
        self._loop.call_soon_threadsafe(track.put_nowait, unit)

    def _publish_cursor(self, cursor: GuestCursor) -> None:
        if self._on_cursor is not None:
            self._loop.call_soon_threadsafe(self._on_cursor, cursor)

    def _decode_cursor(self, frame: int, fragment: int, flags: int,
                       data: bytes) -> GuestCursor | None:
        expected = PACKET_CURSOR | PACKET_FIRST | PACKET_END
        if flags != expected or fragment != 0 or len(data) < CURSOR_HEADER.size:
            raise BridgeError("malformed guest cursor packet")
        version, cursor_flags, sequence, shape_id, x, y, width, height, hotspot_x, hotspot_y = \
            CURSOR_HEADER.unpack_from(data)
        if version != CURSOR_VERSION or cursor_flags & ~(CURSOR_VISIBLE | CURSOR_HAS_SHAPE):
            raise BridgeError("unsupported guest cursor packet")
        visible = bool(cursor_flags & CURSOR_VISIBLE)
        has_shape = bool(cursor_flags & CURSOR_HAS_SHAPE)
        if width > MAX_CURSOR_EDGE or height > MAX_CURSOR_EDGE or \
                (width == 0) != (height == 0) or \
                (width and (hotspot_x >= width or hotspot_y >= height)):
            raise BridgeError("invalid guest cursor geometry")
        pixels = data[CURSOR_HEADER.size:]
        if has_shape:
            expected_bytes = width * height * 4
            if shape_id == 0 or not width or len(pixels) != expected_bytes or \
                    expected_bytes > MAX_CURSOR_BYTES:
                raise BridgeError("invalid guest cursor shape")
            cursor = GuestCursor(sequence, shape_id, visible, x, y, width, height,
                                 hotspot_x, hotspot_y, pixels)
            self._cursor_shapes = {shape_id: cursor}
            return cursor
        if pixels:
            raise BridgeError("unexpected guest cursor pixels")
        shape = self._cursor_shapes.get(shape_id)
        if shape is None:
            # A Unix SOCK_SEQPACKET record is local and reliable. Still, a
            # producer reconnect can make a movement arrive before its new
            # CursorDefine; wait for that definition rather than paint a
            # potentially wrong host pointer.
            return None
        if (shape.width, shape.height, shape.hotspot_x, shape.hotspot_y) != \
                (width, height, hotspot_x, hotspot_y):
            raise BridgeError("guest cursor shape identity changed")
        return GuestCursor(sequence, shape_id, visible, x, y, width, height,
                           hotspot_x, hotspot_y, shape.bgra)

    @staticmethod
    def decode_ui_info(flags: int, fragment: int, data: bytes) -> dict[str, Any]:
        """Turn the worker's SetUIInfo refusal record into a browser message.

        The display's error name decides the result; the message text is
        relayed literally for people and already bounded to printable ASCII.
        """
        if flags != PACKET_UI_INFO | PACKET_FIRST | PACKET_END or fragment != 0 or len(data) < 12:
            raise BridgeError("malformed display size result")
        version, code, width, height, name_length = struct.unpack_from("!BBIIB", data)
        reason_at = 11 + name_length
        if (version != UI_INFO_VERSION or code not in UI_INFO_RESULTS or
                not 64 <= width <= 16384 or not 64 <= height <= 16384 or
                len(data) <= reason_at or len(data) != reason_at + 1 + data[reason_at]):
            raise BridgeError("malformed display size result")
        name = data[11:reason_at].decode("ascii", "replace")
        reason = data[reason_at + 1:].decode("ascii", "replace")
        if UI_INFO_NAME.fullmatch(name) is None or UI_INFO_REASON.fullmatch(reason) is None:
            raise BridgeError("malformed display size result")
        return {"op": "qsm_resize_result", "result": UI_INFO_RESULTS[code],
                "width": width, "height": height, "error": name, "message": reason}

    @staticmethod
    def decode_display(flags: int, fragment: int, data: bytes) -> bool:
        """Whether the worker's display state record says the picture is black."""
        if (flags != PACKET_DISPLAY | PACKET_FIRST | PACKET_END or fragment != 0 or len(data) != 2 or
                data[0] != DISPLAY_STATE_VERSION or data[1] & ~DISPLAY_STATE_DARK):
            raise BridgeError("malformed display state")
        return bool(data[1] & DISPLAY_STATE_DARK)

    def _serve(self, listener: socket.socket, is_audio: bool) -> None:
        assembler = self._audio_assembler if is_audio else self._video_assembler
        track = self._audio_track if is_audio else self._video_track
        while not self._stopping.is_set():
            try:
                connection, _address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                if self._peer_uid(connection) != self._expected_uid:
                    raise BridgeError("unexpected local media producer identity")
                try:
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF,
                                          LOCAL_MEDIA_SOCKET_BUFFER_BYTES)
                except OSError:
                    pass
                connection.settimeout(0.25)
                while not self._stopping.is_set():
                    try:
                        packet, _ancillary, flags, _address = connection.recvmsg(
                            PACKET_HEADER.size + MAX_FRAGMENT_BYTES, 0)
                    except TimeoutError:
                        continue
                    if not packet:
                        break
                    if flags & socket.MSG_TRUNC or len(packet) < PACKET_HEADER.size:
                        raise BridgeError("truncated local media packet")
                    magic, frame, fragment, packet_flags, length = PACKET_HEADER.unpack_from(packet)
                    if magic != PACKET_MAGIC or length > MAX_FRAGMENT_BYTES or \
                            len(packet) != PACKET_HEADER.size + length:
                        raise BridgeError("invalid local media packet")
                    if not is_audio and packet_flags & PACKET_CURSOR:
                        cursor = self._decode_cursor(
                            frame, fragment, packet_flags, packet[PACKET_HEADER.size:])
                        if cursor is not None:
                            self._publish_cursor(cursor)
                        continue
                    if not is_audio and packet_flags & PACKET_UI:
                        if packet_flags != PACKET_UI | PACKET_FIRST | PACKET_END or fragment != 0:
                            raise BridgeError("invalid exact UI packet framing")
                        if self._on_ui is not None:
                            self._loop.call_soon_threadsafe(self._on_ui, packet[PACKET_HEADER.size:])
                        continue
                    if not is_audio and packet_flags & PACKET_UI_INFO:
                        result = self.decode_ui_info(packet_flags, fragment, packet[PACKET_HEADER.size:])
                        if self._on_ui_info is not None:
                            self._loop.call_soon_threadsafe(self._on_ui_info, result)
                        continue
                    if not is_audio and packet_flags & PACKET_DISPLAY:
                        dark = self.decode_display(packet_flags, fragment, packet[PACKET_HEADER.size:])
                        if self._on_display is not None:
                            self._loop.call_soon_threadsafe(self._on_display, dark)
                        continue
                    if bool(packet_flags & PACKET_AUDIO) != is_audio:
                        raise BridgeError("local media packet arrived on the wrong socket")
                    unit = assembler.add(frame, fragment, packet_flags, packet[PACKET_HEADER.size:])
                    if unit is not None:
                        self._publish(track, unit)
            except BridgeError as error:
                self._record_error(error)
            finally:
                connection.close()

    def close(self) -> None:
        self._stopping.set()
        for listener in self._listeners:
            try:
                listener.close()
            except OSError:
                pass
        for thread in self._threads:
            thread.join(timeout=1)
        self._loop.call_soon_threadsafe(self._video_track.end_nowait)
        self._loop.call_soon_threadsafe(self._audio_track.end_nowait)
        for path in (self.video_path, self.audio_path):
            try:
                metadata = path.lstat()
                if stat.S_ISSOCK(metadata.st_mode) and not stat.S_ISLNK(metadata.st_mode):
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


class PointerSequenceFilter:
    """Drop late pointer samples of ONE browser peer (wrapping u32 serial).

    RFC 1982-style: half the serial space counts as older, so one delayed
    packet can never move the guest pointer backwards.
    """

    def __init__(self) -> None:
        self._last: int | None = None

    def accept(self, sequence: int) -> bool:
        if self._last is not None and (sequence == self._last or
                                       (sequence - self._last) & 0xFFFF_FFFF >= 0x8000_0000):
            return False
        self._last = sequence
        return True


class UnixInputEgress:
    """Forward a strictly bounded browser control stream to QEMU input.

    The browser never obtains this local socket path.  The terminal launches
    the one authenticated receiver with it in its environment; the receiver
    must connect from the same service UID.  Browser data-channel JSON is
    parsed here and rewritten into a small fixed binary protocol, so neither
    a browser string nor an SDP field can become a QEMU D-Bus invocation.
    """

    def __init__(self, runtime_directory: Path, *, expected_uid: int | None = None) -> None:
        self._runtime_directory = runtime_directory
        self._expected_uid = os.geteuid() if expected_uid is None else expected_uid
        if not isinstance(self._expected_uid, int) or self._expected_uid < 0:
            raise BridgeError("invalid local receiver identity")
        self.path = runtime_directory / "browser-input.sock"
        self._listener: socket.socket | None = None
        self._connection: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._error: BridgeError | None = None

        # One producer can serve several consoles. Keyboard/button ownership
        # belongs to a browser peer, not to the lifetime of this shared socket.
        self._input_state_lock = threading.RLock()
        self._key_owners: dict[int, set[object]] = {}
        self._button_owners: dict[int, set[object]] = {}
        self._ui_owners: set[object] = set()
        self._ui_probe_at = float("-inf")
        self._ui_probe_attempts = 0
        self._ui_budgets: dict[object, int] = {}
        self._region_owners: dict[object, tuple[bool, bool]] = {}
        self._copy_owners: dict[object, bool] = {}
        self._ui_capacities: dict[object, int] = {}
        self._video_backpressure: dict[object, float] = {}
        self._refresh_sequence = 0
        self._refresh_rate = 0
        self._refresh_at = float('-inf')
        # Contract CONSOLE-ACTIVE-SIZE-1.  Every Console of this producer
        # reaches the display through the worker's one Display1 connection,
        # and Console.SetUIInfo keeps no per-caller state (QEMU
        # ui/dbus-console.c dbus_console_set_ui_info: last writer wins), so
        # two Consoles of different sizes each pulled the guest to their own
        # size.  Only the active Console's size request is forwarded: the
        # Console with the latest user input, else the most recently attached
        # one.  Every other Console is passive: its requests are withheld and
        # it shows the active Console's size scaled.  Each Console is told its
        # role; a Console that becomes active asks once for its window size.
        self._size_consoles: dict[object, Callable[[bool], None]] = {}
        self._size_input: dict[object, int] = {}
        self._size_input_serial = 0
        self._size_active: object | None = None
        self.size_requests_withheld = 0

    def start(self) -> None:
        UnixTapIngress._validate_runtime_directory(self._runtime_directory)
        UnixTapIngress._validate_socket_path(self.path)
        listener: socket.socket | None = None
        try:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            listener.bind(os.fspath(self.path))
            os.chmod(self.path, 0o600)
            listener.listen(1)
            listener.settimeout(0.25)
            self._listener = listener
            self._thread = threading.Thread(target=self._accept,
                                            name="qsm-browser-input-sink", daemon=True)
            self._thread.start()
        except BaseException:
            if listener is not None:
                listener.close()
            self.close()
            raise

    def _record_error(self, error: BridgeError) -> None:
        with self._lock:
            if self._error is None:
                self._error = error

    def raise_if_failed(self) -> None:
        with self._lock:
            if self._error is not None:
                raise self._error

    def _accept(self) -> None:
        assert self._listener is not None
        while not self._stopping.is_set():
            try:
                connection, _address = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                if UnixTapIngress._peer_uid(connection) != self._expected_uid:
                    raise BridgeError("unexpected local input receiver identity")
                with self._lock:
                    # A second connection is never a controlled reconnect.
                    # It would let a same-UID, unrelated process replace the
                    # QEMU input destination mid-session.
                    if self._connection is not None:
                        raise BridgeError("duplicate local input receiver")
                    self._connection = connection
                return
            except BridgeError as error:
                self._record_error(error)
                connection.close()
                return

    @staticmethod
    def _integer(value: object, minimum: int, maximum: int) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise BridgeError("invalid browser control message")
        return value

    @classmethod
    def encode_browser_message(cls, raw: object) -> bytes:
        """Validate one WebRTC JSON control message and create one packet."""
        if not isinstance(raw, str) or not raw.isascii() or not 1 <= len(raw) <= MAX_CONTROL_MESSAGE_BYTES:
            raise BridgeError("invalid browser control message")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            raise BridgeError("invalid browser control message") from error
        if not isinstance(value, dict) or set(value) - {"op", "x", "y", "width", "height", "sequence", "button", "down", "key", "modifiers", "vertical", "horizontal", "fps", "scale", "client_time_ms", "event_delay_ms", "action"}:
            raise BridgeError("invalid browser control message")
        op = value.get("op")
        payload: bytes
        opcode: int
        if op == "mouse_position" and set(value) in (
                {"op", "x", "y", "width", "height"},
                {"op", "x", "y", "width", "height", "sequence"}):
            x = cls._integer(value["x"], 0, 32767)
            y = cls._integer(value["y"], 0, 32767)
            width = cls._integer(value["width"], 1, 32767)
            height = cls._integer(value["height"], 1, 32767)
            if x >= width or y >= height:
                raise BridgeError("invalid browser control message")
            opcode = INPUT_MOUSE_POSITION
            if "sequence" in value:
                # qsm-pointer is unordered/unreliable by design.  Include a
                # browser-local serial so the media worker can discard a
                # late coordinate instead of visibly moving a dragged guest
                # window backwards.  The legacy eight-byte shape remains
                # accepted for a rolling package upgrade.
                sequence = cls._integer(value["sequence"], 0, 0xFFFF_FFFF)
                payload = struct.pack("!hhhhI", x, y, width, height, sequence)
            else:
                payload = struct.pack("!hhhh", x, y, width, height)
        elif op == "mouse_action" and set(value) == {"op", "button", "action", "sequence", "x", "y", "width", "height", "modifiers"}:
            button = cls._integer(value["button"], 1, 5)
            action = cls._integer(value["action"], 0, 2)
            cls._integer(value["sequence"], 0, 0xFFFF_FFFF)
            width = cls._integer(value["width"], 1, 32767)
            height = cls._integer(value["height"], 1, 32767)
            x = cls._integer(value["x"], 0, width - 1)
            y = cls._integer(value["y"], 0, height - 1)
            modifiers = value["modifiers"]
            if (not isinstance(modifiers, list) or len(modifiers) > 8 or
                    any(type(item) is not int or item not in MODIFIER_KEYS for item in modifiers) or
                    len(set(modifiers)) != len(modifiers)):
                raise BridgeError("invalid mouse modifiers")
            opcode = INPUT_MOUSE_ACTION
            payload = struct.pack("!BBHHHH" + "H" * len(modifiers), button, action, x, y, width, height, *modifiers)
        elif op == "mouse_button" and set(value) == {"op", "button", "down"}:
            button = cls._integer(value["button"], 1, 5)
            if type(value["down"]) is not bool:
                raise BridgeError("invalid browser control message")
            opcode = INPUT_MOUSE_BUTTON
            payload = struct.pack("!BB", button, int(value["down"]))
        elif op == "keyboard" and set(value) - {"client_time_ms", "event_delay_ms"} == {"op", "key", "down", "modifiers"}:
            key = cls._integer(value["key"], 0, 65535)
            modifiers = cls._integer(value["modifiers"], 0, 255)
            if type(value["down"]) is not bool:
                raise BridgeError("invalid browser control message")
            for name in ("client_time_ms", "event_delay_ms"):
                if name in value:
                    cls._integer(value[name], 0, (1 << 53) - 1)
            opcode = INPUT_KEYBOARD
            payload = struct.pack("!HBB", key, int(value["down"]), modifiers)
        elif op == "key_tap" and set(value) - {"client_time_ms", "event_delay_ms", "modifiers"} == {"op", "key"}:
            key = cls._integer(value["key"], 0, 65535)
            modifiers = value.get("modifiers", [])
            if (not isinstance(modifiers, list) or len(modifiers) > 8 or
                    any(type(item) is not int or item not in MODIFIER_KEYS or item == key for item in modifiers) or
                    len(set(modifiers)) != len(modifiers)):
                raise BridgeError("invalid tap modifiers")
            for name in ("client_time_ms", "event_delay_ms"):
                if name in value:
                    cls._integer(value[name], 0, (1 << 53) - 1)
            opcode = INPUT_KEY_TAP
            payload = struct.pack("!" + "H" * (len(modifiers) + 1), key, *modifiers)
        elif op == "scroll" and set(value) == {"op", "vertical", "horizontal"}:
            vertical = cls._integer(value["vertical"], -32768, 32767)
            horizontal = cls._integer(value["horizontal"], -32768, 32767)
            opcode = INPUT_SCROLL
            payload = struct.pack("!hh", vertical, horizontal)
        elif op == "resize" and set(value) - {"scale"} == {"op", "width", "height", "fps"}:
            width = cls._integer(value["width"], 64, 16384)
            height = cls._integer(value["height"], 64, 16384)
            fps = cls._integer(value["fps"], 10, 240)
            # The percent of 96 DPI the guest's screen is reported at (its
            # physical size): the console sends 227 (218 DPI) for a Retina screen.
            scale = cls._integer(value.get("scale", 100), 100, 400)
            # The direct worker emits H.264 4:2:0, which requires even luma
            # dimensions. Reject here rather than silently changing the
            # visible browser viewport behind the user's back.
            if width % 2 or height % 2:
                raise BridgeError("invalid browser control message")
            opcode = INPUT_RESIZE
            payload = struct.pack("!IIH", width, height, fps) + (struct.pack("!H", scale) if scale != 100 else b"")
        else:
            raise BridgeError("invalid browser control message")
        return INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, opcode, len(payload)) + payload

    def send_browser_message(self, raw: object) -> None:
        packet = self.encode_browser_message(raw)
        self._send_packet(packet)

    def send_peer_packet(self, owner: object, packet: bytes) -> bool:
        """Serialize state edges and retain per-console ownership."""
        opcode = packet[5]
        if opcode == INPUT_RESIZE:
            with self._input_state_lock:
                if self._size_consoles and owner is not self._size_active:
                    # A passive Console's window never resizes the guest.
                    self.size_requests_withheld += 1
                    return False
                return self._send_packet(packet)
        if opcode == INPUT_MOUSE_ACTION:
            button, action = struct.unpack_from("!BB", packet, INPUT_HEADER.size)
            desired = set(struct.unpack_from("!" + "H" * ((len(packet) - INPUT_HEADER.size - 10) // 2),
                                             packet, INPUT_HEADER.size + 10))
            with self._input_state_lock:
                self._release_extra_modifiers(owner, desired)
                if action == 2:
                    if button in self._button_owners:
                        return False
                    return self._send_packet(packet)
        if opcode == INPUT_KEY_TAP:
            key = struct.unpack_from("!H", packet, INPUT_HEADER.size)[0]
            with self._input_state_lock:
                if key in self._key_owners:
                    return False  # A tap must not release another viewer's held key.
                desired = set(struct.unpack_from("!" + "H" * ((len(packet) - INPUT_HEADER.size - 2) // 2),
                                                 packet, INPUT_HEADER.size + 2))
                self._release_extra_modifiers(owner, desired)
                return self._send_packet(packet)
        if opcode not in (INPUT_KEYBOARD, INPUT_MOUSE_BUTTON, INPUT_MOUSE_ACTION):
            return self._send_packet(packet)
        if opcode == INPUT_KEYBOARD:
            key, down, _modifiers = struct.unpack_from("!HBB", packet, INPUT_HEADER.size)
            owners = self._key_owners
        else:
            key, down = struct.unpack_from("!BB", packet, INPUT_HEADER.size)
            owners = self._button_owners
        with self._input_state_lock:
            current = owners.get(key, set())
            if down:
                if owner in current:
                    return True
                if not current and not self._send_packet(packet):
                    return False
                owners.setdefault(key, set()).add(owner)
            elif owner in current:
                current.remove(owner)
                if not current:
                    del owners[key]
                    self._send_packet(packet)
            elif opcode == INPUT_MOUSE_ACTION and not current:
                # An expired drag still needs its final coordinate applied.
                return self._send_packet(packet)
            return True

    def attach_size_console(self, owner: object, notify: Callable[[bool], None]) -> None:
        """Admit a Console (its control channel opened) to the display size
        arbitration; ``notify(active)`` tells it its role now and on change."""
        with self._input_state_lock:
            self._size_consoles.pop(owner, None)
            self._size_consoles[owner] = notify
            calls = self._select_size_console(announce=owner, reason="attach")
        self._notify_size_roles(calls)

    def detach_size_console(self, owner: object) -> None:
        """Retire a Console; an active one hands the size to the next."""
        with self._input_state_lock:
            self._size_input.pop(owner, None)
            if self._size_consoles.pop(owner, None) is None:
                return
            calls = self._select_size_console(reason="detach")
        self._notify_size_roles(calls)

    def note_console_input(self, owner: object) -> None:
        """A Console delivered user input: it is the active Console."""
        with self._input_state_lock:
            if owner not in self._size_consoles:
                return
            self._size_input_serial += 1
            self._size_input[owner] = self._size_input_serial
            if owner is self._size_active:
                return
            calls = self._select_size_console(reason="input")
        self._notify_size_roles(calls)

    def _select_size_console(self, *, announce: object | None = None,
                             reason: str) -> list[tuple[Callable[[bool], None], bool]]:
        previous = self._size_active
        with_input = [owner for owner in self._size_consoles if owner in self._size_input]
        if with_input:
            active = max(with_input, key=self._size_input.__getitem__)
        else:
            # Insertion order is attach order.
            active = next(reversed(self._size_consoles), None)
        self._size_active = active
        if active is not previous:
            print(f"qsm-direct-terminal: display size console changed on {reason} "
                  f"consoles={len(self._size_consoles)} withheld={self.size_requests_withheld}",
                  file=sys.stderr, flush=True)
        return [(notify, owner is active) for owner, notify in self._size_consoles.items()
                if owner is announce or (active is not previous and owner in (active, previous))]

    @staticmethod
    def _notify_size_roles(calls: list[tuple[Callable[[bool], None], bool]]) -> None:
        # Outside the lock: a role is a control-channel message.  Tell the
        # passive Consoles first, so that the guest's next size is asked
        # only after every other Console has stopped asking.
        for notify, active in sorted(calls, key=lambda call: call[1]):
            try:
                notify(active)
            except Exception:
                pass

    def _release_extra_modifiers(self, owner: object, desired: set[int]) -> None:
        for modifier in (self._key_owners.keys() & MODIFIER_KEYS) - desired:
            if owner in self._key_owners[modifier]:
                payload = struct.pack("!HBB", modifier, 0, 0)
                self.send_peer_packet(owner, INPUT_HEADER.pack(
                    INPUT_MAGIC, INPUT_VERSION, INPUT_KEYBOARD, 4) + payload)

    def release_peer(self, owner: object) -> None:
        with self._input_state_lock:
            for opcode, owners in ((INPUT_KEYBOARD, self._key_owners),
                                   (INPUT_MOUSE_BUTTON, self._button_owners)):
                for key, current in list(owners.items()):
                    if owner not in current:
                        continue
                    payload = (struct.pack("!HBB", key, 0, 0) if opcode == INPUT_KEYBOARD
                               else struct.pack("!BB", key, 0))
                    packet = INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, opcode, len(payload)) + payload
                    try:
                        self.send_peer_packet(owner, packet)
                    except BridgeError:
                        # A broken local socket makes the worker release its
                        # whole input state on EOF. Still retire this owner.
                        pass

    def send_browser_pointer_message(self, raw: object,
                                     order: PointerSequenceFilter | None = None) -> None:
        """Forward only a latest-state absolute pointer packet.

        Pointer samples travel on the browser's unordered, non-retransmitted
        channel.  Keeping them separate from keys, clicks and resize requests
        means a stale cursor coordinate can be discarded without delaying a
        subsequent click or keyboard shortcut.

        The browser's serial is local to one Console, while one worker can
        outlive a Console or serve several at once: a worker-wide "newest
        serial" made every pointer sample of a reopened Console look stale
        until its counter overtook the previous one.  With ``order`` the
        serial is judged per browser peer here and stripped, so the ordered
        Unix socket hands the worker only in-order latest-state samples.
        """
        packet = self.encode_browser_message(raw)
        if packet[5] != INPUT_MOUSE_POSITION:
            raise BridgeError("browser pointer channel received a non-pointer message")
        if order is not None and len(packet) == INPUT_HEADER.size + 12:
            sequence = struct.unpack_from("!I", packet, INPUT_HEADER.size + 8)[0]
            if not order.accept(sequence):
                return
            packet = (INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_MOUSE_POSITION, 8) +
                      packet[INPUT_HEADER.size:INPUT_HEADER.size + 8])
        self._send_packet(packet)

    def request_keyframe(self) -> None:
        """Ask the local worker for a fresh IDR after authenticated RTCP PLI."""
        self._send_packet(INPUT_HEADER.pack(
            INPUT_MAGIC, INPUT_VERSION, INPUT_KEYFRAME_REQUEST, 0))

    def set_video_bitrate(self, bitrate_kbps: int) -> None:
        """Private producer control; never accepted as a browser input opcode."""
        if type(bitrate_kbps) is not int or not 500 <= bitrate_kbps <= 100000:
            raise BridgeError("video bitrate must be 500..100000 kbit/s")
        self._send_packet(INPUT_HEADER.pack(
            INPUT_MAGIC, INPUT_VERSION, INPUT_VIDEO_BITRATE, 4) + struct.pack("!I", bitrate_kbps))

    def request_video_refresh(self, bitrate_kbps: int) -> int:
        """Return a private correlated repair token, or zero if not ready."""
        if type(bitrate_kbps) is not int or not 500 <= bitrate_kbps <= 100000:
            raise BridgeError('invalid confirmed video rate')
        with self._input_state_lock:
            if not self._region_owners or not all(enabled and ready for enabled, ready in self._region_owners.values()):
                return 0
            now = time.monotonic()
            if self._refresh_rate == bitrate_kbps and now - self._refresh_at < .25:
                return self._refresh_sequence
            token = (self._refresh_sequence + 1) & 0xffffffffffffffff or 1
            if not self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_VIDEO_REFRESH, 12) +
                                     struct.pack('!IQ', bitrate_kbps, token)):
                return 0
            self._refresh_sequence, self._refresh_rate, self._refresh_at = token, bitrate_kbps, now
            return token

    def set_video_backpressure(self, owner: object, milliseconds: int) -> None:
        """Private, leased raw-admission pause; never pauses UI or guest input."""
        if type(milliseconds) is not int or not 0 <= milliseconds <= 100:
            raise BridgeError('invalid video backpressure lease')
        with self._input_state_lock:
            now = time.monotonic()
            self._video_backpressure = {peer: until for peer, until in self._video_backpressure.items()
                                        if until > now and peer is not owner}
            if milliseconds:
                self._video_backpressure[owner] = now + milliseconds / 1000
            lease = max(0, min(100, round(1000 * (max(self._video_backpressure.values(), default=now) - now))))
            self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_VIDEO_BACKPRESSURE, 1) +
                              bytes([lease]))

    def set_lossless_ui(self, owner: object, enabled: bool) -> bool:
        with self._input_state_lock:
            before = bool(self._ui_owners)
            if enabled:
                self._ui_owners.add(owner)
            else:
                self._ui_owners.discard(owner)
                self.set_ui_budget(owner, 0)
            if before != bool(self._ui_owners):
                self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_LOSSLESS_UI, 1) +
                                  bytes([int(bool(self._ui_owners))]))
                return True
            return False

    def set_desktop_hint(self, payload: bytes) -> None:
        """Server-owned geometry only; no browser JSON route to this opcode."""
        if not isinstance(payload, bytes) or len(payload) != 36 or payload[0] not in (0, 1, 3) or any(payload[1:4]):
            raise BridgeError('invalid desktop priority hint')
        self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, 13, len(payload)) + payload)

    def request_ui_snapshot(self) -> None:
        with self._input_state_lock:
            if self._ui_owners:
                self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_LOSSLESS_UI, 1) + b'\x02')

    def set_video_regions(self, owner: object, enabled: bool, ready: bool = False, *, remove: bool = False) -> None:
        def mode():
            values = tuple(self._region_owners.values())
            if values and all(enabled and ready for enabled, ready in values):
                return 2
            return 1 if any(enabled for enabled, _ in values) else 0
        with self._input_state_lock:
            before = mode()
            if remove:
                self._region_owners.pop(owner, None)
            else:
                self._region_owners[owner] = enabled, ready
            after = mode()
            if before != after:
                self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, 12, 1) + bytes([after]))

    def set_ui_copy(self, owner: object, supported: int, *, remove: bool = False) -> None:
        # Copies read each viewer's own canvas and history records need its own
        # history: every exact viewer must apply them. 1: copies, 2: and history.
        def mode():
            return min(self._copy_owners.values(), default=0)
        with self._input_state_lock:
            before = mode()
            if remove:
                self._copy_owners.pop(owner, None)
            else:
                self._copy_owners[owner] = int(supported)
            if before != mode():
                self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_UI_COPY, 1) + bytes([mode()]))

    def set_ui_capacity(self, owner: object, bytes_per_second: int) -> None:
        # The worker's single source serves every viewer: pace for the slowest.
        def lowest():
            return min(self._ui_capacities.values(), default=0)
        with self._input_state_lock:
            before = lowest()
            if bytes_per_second:
                self._ui_capacities[owner] = min(bytes_per_second, 0xffff_ffff)
            else:
                self._ui_capacities.pop(owner, None)
            after = lowest()
            if before != after:
                self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_UI_CAPACITY, 4) + after.to_bytes(4, 'big'))

    def set_ui_budget(self, owner: object, percent: int) -> None:
        if type(percent) is not int or not 0 <= percent <= 50:
            raise BridgeError("invalid UI budget")
        with self._input_state_lock:
            before = max(self._ui_budgets.values(), default=0)
            if percent and owner in self._ui_owners:
                self._ui_budgets[owner] = percent
            else:
                self._ui_budgets.pop(owner, None)
            after = max(self._ui_budgets.values(), default=0)
            if before != after:
                self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, 11, 1) + bytes([after]))

    def probe_lossless_ui(self) -> None:
        # Old workers ignore the unknown private opcode. Do not send any new
        # media records until a new bridge explicitly requests this greeting.
        with self._input_state_lock:
            now = time.monotonic()
            if now - self._ui_probe_at >= 1:
                if self._send_packet(INPUT_HEADER.pack(INPUT_MAGIC, INPUT_VERSION, INPUT_LOSSLESS_UI, 1) +
                                     bytes([max(3, 7 - self._ui_probe_attempts)])):
                    self._ui_probe_at = now
                    self._ui_probe_attempts += 1

    def _send_packet(self, packet: bytes) -> bool:
        with self._lock:
            if self._error is not None:
                raise self._error
            connection = self._connection
            if connection is None:
                # Input emitted before the authenticated receiver is live is
                # not queued. Queuing a mouse/key state across that boundary
                # can create a stuck key or a click in a new session.
                return False
            try:
                sent = connection.send(packet, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
            except (BlockingIOError, OSError) as error:
                self._connection = None
                connection.close()
                raise BridgeError("local input receiver is unavailable") from error
            if sent != len(packet):
                self._connection = None
                connection.close()
                raise BridgeError("local input receiver is unavailable")
            return True

    def replace_receiver(self) -> None:
        """Accept one new receiver after the service itself stopped the old one.

        The terminal calls this when it deliberately replaces its media worker
        (QEMU stopped a vhost-user GPU and starts it again): the old connection
        is dropped at once, so input is discarded rather than failing, and the
        listener accepts exactly one new receiver of the same identity.
        """
        with self._lock:
            connection, self._connection = self._connection, None
            self._error = None
            listener = self._listener
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass
        if listener is None or self._stopping.is_set():
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._accept,
                                            name="qsm-browser-input-sink", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stopping.set()
        with self._lock:
            connection = self._connection
            self._connection = None
            listener = self._listener
            self._listener = None
        for descriptor in (connection, listener):
            if descriptor is not None:
                try:
                    descriptor.close()
                except OSError:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=1)
        try:
            metadata = self.path.lstat()
            if stat.S_ISSOCK(metadata.st_mode) and not stat.S_ISLNK(metadata.st_mode):
                self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


class BrowserInputState:
    """Per-viewer input state, bounded by explicitly negotiated snapshots.

    Reliable delivery is not timely delivery: a late keyup can leave Linux
    autorepeating a short press for seconds. Fresh browser snapshots lease
    held keys for 200 ms. Mouse buttons have no autorepeat, and a late
    release only ends a drag later, while an early one cuts a resize or a
    selection short: they are leased for 2 s, which a TURN/TCP path's
    retransmission stalls (several hundred ms at 100+ ms RTT) do not reach.
    A snapshot without the button still releases it at once. Expiry only
    releases; a stale snapshot can never manufacture a new press. Older
    clients retain edge-only operation.

    A Console whose page stalls past 200 ms (a webOS TV: 400 ms main-thread
    gaps, so every held key was released early and never repeated) asks for
    a longer key lease, up to MAX_LEASE_SECONDS, in its snapshots
    (``lease_ms``). The policy announces the ceiling as ``lease_max_ms``.
    """

    LEASE_SECONDS = 0.2
    MAX_LEASE_SECONDS = 1.0
    BUTTON_LEASE_SECONDS = 2.0
    SNAPSHOT_SECONDS = 0.05

    def __init__(self, egress: UnixInputEgress, *, now: Callable[[], float] = time.monotonic,
                 pointer_order: PointerSequenceFilter | None = None) -> None:
        self.egress = egress
        self._now = now
        self._keys: dict[int, float] = {}
        self._buttons: dict[int, float] = {}
        self._press_times: dict[int, tuple[float, int | None]] = {}
        self.leased = False
        self.key_lease = self.LEASE_SECONDS
        self.snapshots = 0
        self.expired_keys = 0
        self.expired_buttons = 0
        self.max_hold_ms = 0
        self.max_client_hold_ms = 0
        self.max_event_delay_ms = 0
        self.taps = 0
        self.last_key_at = float("-inf")
        self.clicks = 0
        self.pointer_order = pointer_order or PointerSequenceFilter()
        self._mouse_actions = PointerSequenceFilter()

    @staticmethod
    def _snapshot_items(value: object, minimum: int, maximum: int) -> set[int]:
        if not isinstance(value, list) or len(value) > 32:
            raise BridgeError("invalid browser input snapshot")
        items = {UnixInputEgress._integer(item, minimum, maximum) for item in value}
        if len(items) != len(value):
            raise BridgeError("invalid browser input snapshot")
        return items

    def _release(self, opcode: int, key: int) -> None:
        payload = (struct.pack("!HBB", key, 0, 0) if opcode == INPUT_KEYBOARD
                   else struct.pack("!BB", key, 0))
        self.egress.send_peer_packet(self, INPUT_HEADER.pack(
            INPUT_MAGIC, INPUT_VERSION, opcode, len(payload)) + payload)

    def handle_pointer(self, raw: object) -> None:
        self.expire()
        self.egress.send_browser_pointer_message(raw, self.pointer_order)
        self.egress.note_console_input(self)

    def handle(self, raw: object) -> dict[str, Any] | None:
        if not isinstance(raw, str) or not raw.isascii() or not 1 <= len(raw) <= MAX_CONTROL_MESSAGE_BYTES:
            raise BridgeError("invalid browser control message")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            raise BridgeError("invalid browser control message") from error
        now = self._now()
        # An overdue event-loop callback must not let a queued, stale snapshot
        # renew an already expired press when the loop wakes up again.
        self.expire()
        if isinstance(value, dict) and value.get("op") == "input_state":
            if set(value) - {"lease_ms"} != {"op", "keys", "buttons"}:
                raise BridgeError("invalid browser input snapshot")
            if "lease_ms" in value:
                self.key_lease = UnixInputEgress._integer(
                    value["lease_ms"], round(self.LEASE_SECONDS * 1000),
                    round(self.MAX_LEASE_SECONDS * 1000)) / 1000
            keys = self._snapshot_items(value["keys"], 0, 65535)
            buttons = self._snapshot_items(value["buttons"], 1, 5)
            self.leased = True
            self.snapshots += 1
            for opcode, held, reported, lease in ((INPUT_KEYBOARD, self._keys, keys, self.key_lease),
                                                   (INPUT_MOUSE_BUTTON, self._buttons, buttons,
                                                    self.BUTTON_LEASE_SECONDS)):
                for key in list(held):
                    if key in reported:
                        held[key] = now + lease
                    else:
                        self._release(opcode, key)
                        del held[key]
            # An empty/released snapshot can repair a keyup that the browser
            # failed to enqueue. Do not retain its timing record indefinitely.
            for key in self._press_times.keys() - keys:
                del self._press_times[key]
            return
        packet = self.egress.encode_browser_message(raw)
        if packet[5] == INPUT_MOUSE_POSITION:
            self.handle_pointer(raw)
            return None
        # User input makes this Console the one whose window sizes the guest
        # (CONSOLE-ACTIVE-SIZE-1).  A release ends earlier input; it is no
        # new input of its own.
        if (packet[5] in (INPUT_KEY_TAP, INPUT_MOUSE_ACTION, INPUT_SCROLL) or
                (packet[5] in (INPUT_KEYBOARD, INPUT_MOUSE_BUTTON) and value.get("down") is True)):
            self.egress.note_console_input(self)
        ack = None
        if packet[5] == INPUT_MOUSE_ACTION:
            ack = {"op": "qsm_mouse_ack", "sequence": value["sequence"]}
            if not self._mouse_actions.accept(value["sequence"]):
                return ack
        if packet[5] == INPUT_KEYBOARD:
            key, down, _ = struct.unpack_from("!HBB", packet, INPUT_HEADER.size)
            if down and key not in self._press_times and len(self._press_times) >= 32:
                raise BridgeError("too many held browser keys")
        if not self.egress.send_peer_packet(self, packet):
            return ack
        opcode = packet[5]
        if opcode == INPUT_MOUSE_ACTION:
            self.pointer_order.accept(value["sequence"])
            key, action = struct.unpack_from("!BB", packet, INPUT_HEADER.size)
            if action == 2:
                self.clicks += 1
            elif action == 1:
                self._buttons[key] = now + self.BUTTON_LEASE_SECONDS if self.leased else float("inf")
            else:
                self._buttons.pop(key, None)
            return ack
        if opcode == INPUT_KEY_TAP:
            self.taps += 1
            self.last_key_at = now
            self.max_event_delay_ms = max(self.max_event_delay_ms, value.get("event_delay_ms", 0))
            return
        if opcode == INPUT_KEYBOARD:
            key, down, _modifiers = struct.unpack_from("!HBB", packet, INPUT_HEADER.size)
            if down:
                self.last_key_at = now
            held = self._keys
            if down and key not in held:
                self._press_times[key] = (now, value.get("client_time_ms"))
            elif not down:
                timing = self._press_times.pop(key, None)
                if timing is not None:
                    server_hold = max(0, round((now - timing[0]) * 1000))
                    self.max_hold_ms = max(self.max_hold_ms, server_hold)
                    client_end = value.get("client_time_ms")
                    client_hold = (-1 if timing[1] is None or client_end is None
                                   else max(0, client_end - timing[1]))
                    self.max_client_hold_ms = max(self.max_client_hold_ms, client_hold)
                    if server_hold >= 250:
                        print(f"qsm-direct-terminal: input timing hold_ms={server_hold} "
                              f"client_hold_ms={client_hold} "
                              f"event_delay_ms={value.get('event_delay_ms', -1)} "
                              f"lease_released={int(key not in held)}", file=sys.stderr, flush=True)
            self.max_event_delay_ms = max(self.max_event_delay_ms, value.get("event_delay_ms", 0))
        elif opcode == INPUT_MOUSE_BUTTON:
            key, down = struct.unpack_from("!BB", packet, INPUT_HEADER.size)
            held = self._buttons
        else:
            return
        if down:
            lease = self.key_lease if opcode == INPUT_KEYBOARD else self.BUTTON_LEASE_SECONDS
            held[key] = now + lease if self.leased else float("inf")
        else:
            held.pop(key, None)

    def expire(self) -> None:
        now = self._now()
        counts = []
        for opcode, held in ((INPUT_KEYBOARD, self._keys), (INPUT_MOUSE_BUTTON, self._buttons)):
            count = 0
            for key, deadline in list(held.items()):
                if deadline <= now:
                    self._release(opcode, key)
                    del held[key]
                    count += 1
            counts.append(count)
        self.expired_keys += counts[0]
        self.expired_buttons += counts[1]
        if any(counts):
            print(f"qsm-direct-terminal: input lease expired keys={counts[0]} buttons={counts[1]}",
                  file=sys.stderr, flush=True)

    def release(self) -> None:
        self.egress.release_peer(self)
        self._keys.clear()
        self._buttons.clear()
        self._press_times.clear()


class SharedMediaIngress:
    """One QEMU-worker media ingress shared by several WebRTC peers.

    Each subscriber gets fresh bounded tracks, so a stalled browser loses only
    its own old packets and cannot block capture, encoding, or another
    viewer.  A worker is still authenticated by :class:`UnixTapIngress` and
    connects to exactly one private video/audio socket pair.
    """

    def __init__(self, runtime_directory: Path, loop: asyncio.AbstractEventLoop,
                 *, fps: int, expected_producer_uid: int | None = None) -> None:
        self._video = _TrackFanout()
        self._audio = _TrackFanout()
        self._cursors = _CursorFanout()
        # A size result answers whichever console asked for that size; each
        # console compares it with its own request.  Nothing is retained: the
        # worker answers every later request again.
        self._ui_info_listeners: set[Callable[[dict[str, Any]], None]] = set()
        # The display state is sent only when it changes, so the last one is
        # kept for consoles that join later.
        self._display_dark: bool | None = None
        self._display_listeners: set[Callable[[bool], None]] = set()
        self.ui = exact_ui.Source()
        self._ingress = UnixTapIngress(
            runtime_directory, loop, self._video, self._audio, fps=fps,
            expected_uid=expected_producer_uid, on_cursor=self._cursors.put_nowait,
            on_ui=self.ui.feed, on_ui_info=self._publish_ui_info,
            on_display=self._publish_display)
        self._started = False
        self._closed = False

    @property
    def video_path(self) -> Path:
        return self._ingress.video_path

    @property
    def audio_path(self) -> Path:
        return self._ingress.audio_path

    def start(self) -> None:
        if self._closed:
            raise BridgeError("shared browser media source is closed")
        if not self._started:
            self._ingress.start()
            self._started = True

    def raise_if_failed(self) -> None:
        if not self._started:
            raise BridgeError("shared browser media source is not started")
        self._ingress.raise_if_failed()

    def subscribe(self, on_cursor: Callable[[GuestCursor], None] | None = None) \
            -> tuple[_PacketTrack, _PacketTrack]:
        if not self._started:
            raise BridgeError("shared browser media source is not started")
        tracks = (
            self._video.subscribe(kind="video", maximum_queue=VIDEO_QUEUE_DEPTH),
            self._audio.subscribe(kind="audio", maximum_queue=AUDIO_QUEUE_DEPTH),
        )
        if on_cursor is not None:
            self._cursors.subscribe(on_cursor)
        return tracks

    def unsubscribe(self, video_track: _PacketTrack, audio_track: _PacketTrack,
                    on_cursor: Callable[[GuestCursor], None] | None = None) -> None:
        self._video.unsubscribe(video_track)
        self._audio.unsubscribe(audio_track)
        if on_cursor is not None:
            self._cursors.unsubscribe(on_cursor)

    def subscribe_ui_info(self, listener: Callable[[dict[str, Any]], None]) -> None:
        if self._closed:
            raise BridgeError("shared browser media source is closed")
        self._ui_info_listeners.add(listener)

    def unsubscribe_ui_info(self, listener: Callable[[dict[str, Any]], None]) -> None:
        self._ui_info_listeners.discard(listener)

    def _publish_ui_info(self, result: dict[str, Any]) -> None:
        for listener in tuple(self._ui_info_listeners):
            listener(result)

    def subscribe_display(self, listener: Callable[[bool], None]) -> None:
        if self._closed:
            raise BridgeError("shared browser media source is closed")
        self._display_listeners.add(listener)
        if self._display_dark is not None:
            listener(self._display_dark)

    def unsubscribe_display(self, listener: Callable[[bool], None]) -> None:
        self._display_listeners.discard(listener)

    def _publish_display(self, dark: bool) -> None:
        self._display_dark = dark
        for listener in tuple(self._display_listeners):
            listener(dark)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ingress.close()
        self._cursors.close()
        self._ui_info_listeners.clear()
        self._display_listeners.clear()


class BrowserWebRtcBridge:
    """One browser console's encrypted WebRTC media endpoint.

    Signalling is intentionally a one-off PVE API request.  ICE candidates are
    embedded in the returned SDP and the resulting DTLS/SRTP transport is
    direct between the browser and this node.  TURN configuration, when a
    deployment needs it, belongs to PVE node policy rather than an extension.
    """

    def __init__(self, runtime_directory: Path, *, fps: int = 60,
                 expected_producer_uid: int | None = None,
                 shared_media: SharedMediaIngress | None = None,
                 shared_input: UnixInputEgress | None = None,
                 guest_dispatch: Callable[[Any], dict[str, Any]] | None = None,
                 on_terminal: Callable[[], None] | None = None,
                 video_codec: str = "h264", video_bitrate_kbps: int = 8000,
                 video_rate: AdaptiveVideoRate | None = None,
                 on_microphone: Callable[[object, bytes], None] | None = None,
                 file_token: str | None = None, use_node_gateway: bool = True) -> None:
        if video_codec not in VIDEO_CODECS:
            raise BridgeError("invalid direct browser video codec")
        _install_h264_packetizer()
        if video_codec == "hevc":
            _install_hevc_packetizer()
        if _audio_red_enabled():
            _install_audio_red()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError as error:
            raise BridgeError("BrowserWebRtcBridge must be created in an event loop") from error
        self._ice_lease = None
        self._pc = RTCPeerConnection()
        self.video_codec = video_codec
        self._shared_media = shared_media
        self._owns_media = shared_media is None
        # ``SharedMediaIngress.subscribe`` synchronously replays a cached
        # Display1 cursor to a new viewer.  Every field used by that callback
        # must therefore exist before subscribing: a VM which already has a
        # cursor must be just as connectable as a VM with no prior damage.
        self._closed = False
        self._on_terminal = on_terminal
        self._file_token = file_token
        self._use_node_gateway = use_node_gateway
        self._terminal_notified = False
        self._latest_cursor: GuestCursor | None = None
        self._sent_cursor_state: tuple | None = None
        self._cursor_sent_at = float("-inf")
        self._sent_cursor_shape_id: int | None = None
        self._viewer_cursor_id = 0
        self._viewer_cursors: dict[tuple[int, int, int, int, bytes], int] = {}
        self._cursor_channel: object | None = None
        self._control_channel: object | None = None
        self._cursor_listener = self._receive_cursor
        self._ui_info_listener = self._receive_ui_info
        # None until the worker's first frame: the console then waits.
        self._display_dark: bool | None = None
        self._display_listener = self._receive_display
        self._ui_source = shared_media.ui if shared_media is not None else exact_ui.Source()
        if shared_media is None:
            self.video_track = _PacketTrack("video", maximum_queue=VIDEO_QUEUE_DEPTH)
            self.audio_track = _PacketTrack("audio", maximum_queue=AUDIO_QUEUE_DEPTH)
            self.ingress = UnixTapIngress(runtime_directory, self._loop, self.video_track,
                                           self.audio_track, fps=fps,
                                           expected_uid=expected_producer_uid,
                                           on_cursor=self._cursor_listener, on_ui=self._ui_source.feed,
                                           on_ui_info=self._ui_info_listener,
                                           on_display=self._display_listener)
        else:
            self.video_track, self.audio_track = shared_media.subscribe(self._cursor_listener)
            shared_media.subscribe_ui_info(self._ui_info_listener)
            shared_media.subscribe_display(self._display_listener)
            self.ingress = None
        self._owns_input = shared_input is None
        self._pointer_order = PointerSequenceFilter()
        self.input = shared_input or UnixInputEgress(
            runtime_directory, expected_uid=expected_producer_uid)
        self._input_state = BrowserInputState(self.input, pointer_order=self._pointer_order)
        self._region_full_frames: set[int] = set()
        self._video_presentation = _VideoPresentation()
        self._video_received = _VideoPresentation()
        self._twcc_video = False
        self._twcc_history: transport_feedback.PacketHistory | None = None
        self._next_video_wire_bytes = 0
        self._packet_hold_until = 0.
        self._packet_hold_serial = 0
        self._packet_hold_frame_serial = 0
        self._packet_hold_armed = True
        self._video_frame_in_progress = False
        self._regions_eligible = self._regions_ready = False
        self.input.set_video_regions(self, False)
        self._ui_peer = exact_ui.Peer(self._ui_source, self._send_control, self.input.request_ui_snapshot,
                                      self.input.probe_lossless_ui,
                                      lambda: self._video_rate.current_kbps,
                                      default_enabled=os.environ.get("QSM_DIRECT_EXACT_UI_DEFAULT", "1") != "0",
                                      demand=lambda percent: self.input.set_ui_budget(self, percent),
                                      capacity=lambda rate: self.input.set_ui_capacity(self, rate),
                                      account=lambda size: self._video_pacer.account_auxiliary(size),
                                      interactive=lambda: time.monotonic() - self._input_state.last_key_at < 1)
        self._input_watchdog: asyncio.Task[None] | None = None
        self._input_ended = False
        self._last_keyframe_request = float("-inf")
        self._video_rate = video_rate or AdaptiveVideoRate(video_bitrate_kbps, self.input.set_video_bitrate)
        self._video_pacer = _VideoPacer(video_bitrate_kbps)
        self._video_rate_sequence = 0
        self._video_rate.add(self, self._video_rate_changed, self._ui_peer.delivered_kbps)
        self.video_track.on_keyframe_required = self._request_video_keyframe
        self._queue_pause_active = False
        self._queue_pause_refreshed = float('-inf')
        self._queue_pause_handle: asyncio.TimerHandle | None = None
        self._receipt_pause_handle: asyncio.TimerHandle | None = None
        self._receipt_pause_active = False
        self._receipt_pause_delay = min(.016, 1 / fps)
        self.video_track.on_queue_changed = self._update_video_backpressure
        self._guest_dispatch = guest_dispatch
        # The terminal service owns the lifetime of the shared producer.  A
        # browser closing its tab used to leave this bridge subscribed until
        # the coarse ten-minute lease expired.  Besides leaking a WebRTC peer,
        # that made every new encoded frame fan out to old RTP senders.  Keep
        # the notification local and idempotent; it conveys no browser data.
        # A PVE console session has exactly one SDP offer and one pair of
        # tracks.  In particular, do not let a caller append another sender
        # to an already-authorized peer connection by replaying signalling.
        self._taps_started = False
        self._offer_consumed = False
        self._control_channel_seen = False
        self._pointer_channel_seen = False
        self._pc.on("datachannel", self._on_datachannel)
        # The browser's microphone: its audio m-line is sendrecv and it puts
        # a track on it only while the user has the microphone switched on.
        self._on_microphone = on_microphone
        self._microphone_task: asyncio.Task[None] | None = None
        self._health_task: asyncio.Task[None] | None = None
        # The receiver's reports for the audio stream: lost packets and
        # interarrival jitter, as the browser counted them.
        self._audio_remote_lost = 0
        self._audio_loss_fraction = 0
        self._audio_jitter_ms = 0.
        self.audio_red = False
        self._pc.on("track", self._on_track)

        @self._pc.on("iceconnectionstatechange")
        def on_iceconnectionstatechange() -> None:
            print(f"qsm-direct-terminal: WebRTC ICE state={self._pc.iceConnectionState}",
                  file=sys.stderr, flush=True)

        @self._pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            # This is deliberately diagnostic-only.  It contains neither the
            # SDP nor a peer address, but tells the PVE operator whether a
            # blank console is caused before or after the DTLS/SRTP browser
            # connection becomes usable.
            print(
                f"qsm-direct-terminal: WebRTC connection state={self._pc.connectionState}",
                file=sys.stderr,
                flush=True,
            )
            if self._pc.connectionState == "connected" and self._health_task is None:
                self._health_task = asyncio.create_task(self._report_media_health())
            if self._pc.connectionState in {"closed", "failed"}:
                self._notify_terminal()

    async def _report_media_health(self) -> None:
        # Numeric transport counters only: no media, credentials or addresses.
        previous_time = time.monotonic()
        previous_frames = self.video_track.delivered_units
        previous_ui_bytes = self._ui_peer.sent_bytes
        while not self._closed:
            await asyncio.sleep(10)
            if self._closed or self._pc.connectionState != "connected":
                return
            self._publish_video_rate()
            now = time.monotonic()
            frames = self.video_track.delivered_units
            report = await self._pc.getStats()
            remote = next((r for r in report.values()
                           if r.type == "remote-inbound-rtp" and r.kind == "video"), None)
            loss = getattr(remote, "packetsLost", 0)
            fraction = getattr(remote, "fractionLost", 0)
            rtt = getattr(remote, "roundTripTime", None)
            rtt_ms = round(rtt * 1000) if rtt is not None else -1
            audio_out = next((r for r in report.values()
                              if r.type == "outbound-rtp" and r.kind == "audio"), None)
            print(f"qsm-direct-terminal: media health video_fps={(frames - previous_frames) / max(0.001, now - previous_time):.1f} "
                  f"queue={self.video_track._queue.qsize()} drops={self.video_track.dropped_units} "
                  f"overflows={self.video_track.overflows} waiting_idr={int(self.video_track._waiting_for_keyframe)} "
                  f"remote_lost={loss} loss_fraction={fraction} rtt_ms={rtt_ms} "
                  f"audio_sent={getattr(audio_out, 'packetsSent', 0)} audio_remote_lost={self._audio_remote_lost} "
                  f"audio_loss_fraction={self._audio_loss_fraction} audio_jitter_ms={self._audio_jitter_ms:.1f} "
                  f"audio_red={int(self.audio_red)} "
                  f"bitrate_kbps={self._video_rate.current_kbps} maximum_kbps={self._video_rate.maximum_kbps} "
                  f"paced_packets={self._video_pacer.sent_packets} paced_bytes={self._video_pacer.sent_bytes} "
                  f"ui_on={int(self._ui_peer.enabled)} "
                  f"ui_kbps={(self._ui_peer.sent_bytes - previous_ui_bytes) * 8 / max(0.001, now - previous_time) / 1000:.1f} "
                  f"ui_pending={len(self._ui_peer.pending)} ui_clears={len(self._ui_peer.invalidations)} "
                  f"ui_decode_pending={self._ui_peer.ack_pending} "
                  f"ui_buffered={getattr(self._ui_peer.channel, 'bufferedAmount', 0)} "
                  f"ui_gaps={self._ui_source.gaps} ui_copies={self._ui_peer.copies} "
                  f"ui_overflows={self._ui_peer.overflows} ui_flow_lost={self._ui_peer.flow.lost} "
                  f"ui_stream={self._ui_peer.stream_bytes} ui_window={self._ui_peer.flow.window} ui_rate={int(self._ui_peer.flow.rate)} "
                  f"ui_capacity={self._ui_peer.capacity_sent} regions={int(self._regions_eligible)} "
                  f"input_leased={int(self._input_state.leased)} input_key_lease_ms={round(self._input_state.key_lease * 1000)} input_snapshots={self._input_state.snapshots} "
                  f"input_expired_keys={self._input_state.expired_keys} "
                  f"input_hold_max_ms={self._input_state.max_hold_ms} "
                  f"input_client_hold_max_ms={self._input_state.max_client_hold_ms} "
                  f"input_event_delay_max_ms={self._input_state.max_event_delay_ms} "
                  f"input_atomic_taps={self._input_state.taps} input_atomic_clicks={self._input_state.clicks} "
                  f"input_expired_buttons={self._input_state.expired_buttons}",
                  file=sys.stderr, flush=True)
            previous_time, previous_frames = now, frames
            previous_ui_bytes = self._ui_peer.sent_bytes

    @property
    def terminal(self) -> bool:
        """Whether this browser peer has reached an unrecoverable terminal state."""
        return self._terminal_notified

    @property
    def connection_state(self) -> str:
        """Current aiortc connection state for the terminal's bounded watchdog."""
        return str(self._pc.connectionState)

    def _notify_terminal(self) -> None:
        """Ask the terminal owner to release this dead browser peer once."""
        if self._terminal_notified:
            return
        self._terminal_notified = True
        if self._on_terminal is not None:
            try:
                self._on_terminal()
            except Exception:
                # Browser lifecycle cleanup is best-effort.  A callback must
                # never turn an ordinary DTLS close into a bridge crash.
                pass

    @property
    def input_context(self) -> str:
        return f"unix:{self.input.path}"

    def _send_control(self, payload: dict[str, Any]) -> bool:
        """Send a bounded, server-originated guest-side-channel event."""
        channel = self._control_channel
        if self._closed or channel is None or getattr(channel, "readyState", None) != "open":
            return False
        # Frame mappings are replaceable metadata. A stalled viewer must
        # not accumulate an unbounded history behind control/clipboard data.
        if payload.get("op") == "qsm_video_frame" and getattr(channel, "bufferedAmount", 0) >= exact_ui.MAX_BUFFERED:
            return False
        try:
            data = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
            channel.send(data)
            if payload.get("op") != "qsm_guest_clipboard" and payload.get("op") != "qsm_guest_result":
                self._video_pacer.account_auxiliary(len(data))
            return True
        except Exception:
            # SCTP closure is ordinary browser lifecycle, not a media failure.
            return False

    def _receive_ui_info(self, result: dict[str, Any]) -> None:
        """Relay the display's answer to a size request to this console."""
        if not self._closed:
            self._send_control(dict(result))

    def _display_state(self) -> dict[str, Any]:
        return {"op": "qsm_display_state", "version": 1, "dark": self._display_dark}

    def _receive_display(self, dark: bool) -> None:
        """Tell this console whether the guest's picture is black (output off)."""
        if self._closed or dark is self._display_dark:
            return
        self._display_dark = dark
        self._send_control(self._display_state())

    def _display_size_role(self, active: bool) -> None:
        """Tell this Console whether its window sizes the guest display."""
        self._send_control({"op": "qsm_display_role", "version": 1, "active": bool(active)})

    def _receive_cursor(self, cursor: GuestCursor) -> None:
        """Accept an ingress-loop cursor update and publish latest state.

        The private tap has already fully validated the QEMU packet. All
        browser peers still receive only a bounded JSON envelope.
        """
        if self._closed:
            return
        self._latest_cursor = cursor
        self._publish_cursor()

    def _viewer_cursor_shape(self, cursor: GuestCursor) -> int:
        """Return the id this viewer knows the image by, defining it only once.

        The worker numbers every change while a compositor alternates a few
        images, and one definition costs a narrow path as much as a screen of
        text. The viewer evicts in definition order, so this mirror of its
        cache never claims an image the viewer has dropped.
        """
        if not cursor.shape_id:
            return cursor.shape_id
        if cursor.shape_id == self._sent_cursor_shape_id:
            return self._viewer_cursor_id
        key = cursor.width, cursor.height, cursor.hotspot_x, cursor.hotspot_y, cursor.bgra
        shape_id = self._viewer_cursors.get(key)
        if shape_id is None:
            width, height, hotspot_x, hotspot_y, bgra = _trim_cursor(cursor)
            if not self._send_control({
                    "op": "qsm_guest_cursor_shape", "shape_id": cursor.shape_id,
                    "width": width, "height": height,
                    "hotspot_x": hotspot_x, "hotspot_y": hotspot_y,
                    "bgra_b64": base64.b64encode(bgra).decode("ascii"),
            }):
                return cursor.shape_id
            shape_id = self._viewer_cursors[key] = cursor.shape_id
            limit = VIEWER_CURSOR_SHAPES if self._ui_peer.version >= 7 else OLD_VIEWER_CURSOR_SHAPES
            while len(self._viewer_cursors) > limit:
                del self._viewer_cursors[next(iter(self._viewer_cursors))]
        self._sent_cursor_shape_id, self._viewer_cursor_id = cursor.shape_id, shape_id
        return shape_id

    def _publish_cursor(self) -> None:
        cursor = self._latest_cursor
        if self._closed or cursor is None:
            return
        # Cursor definitions are stateful and travel over qsm-control once;
        # movements then use an unordered/unreliable server-created channel.
        # Thus an H.264 decoder or an SCTP retransmit cannot
        # make a new host mouse location wait behind an obsolete one.
        shape_id = self._viewer_cursor_shape(cursor)
        channel = self._cursor_channel
        if channel is None or getattr(channel, "readyState", None) != "open":
            return
        state = shape_id, cursor.visible, cursor.x, cursor.y
        now = time.monotonic()
        # Display1 can repeat an identical MouseSet on every scanout update.
        # Hundreds of redundant SCTP records/second consume narrow-link
        # headroom reserved for text. Real movement is immediate; a small
        # refresh repairs loss of the final unreliable position, even idle.
        if state == self._sent_cursor_state and now - self._cursor_sent_at < 0.25:
            return
        if getattr(channel, "bufferedAmount", 0) >= 1024:
            return
        try:
            data = json.dumps({
                "op": "qsm_guest_cursor", "sequence": cursor.sequence,
                "shape_id": shape_id, "visible": cursor.visible,
                "x": cursor.x, "y": cursor.y,
            }, separators=(",", ":"), ensure_ascii=True)
            channel.send(data)
            self._video_pacer.account_auxiliary(len(data))
            self._sent_cursor_state = state
            self._cursor_sent_at = now
        except Exception:
            # This channel deliberately carries replaceable state. A later
            # MouseSet will supersede a dropped/closing record.
            pass

    def notify_guest_clipboard(self, text: str) -> None:
        """Publish a validated guest clipboard update to this browser only."""
        if not isinstance(text, str):
            return
        encoded = text.encode("utf-8")
        if len(encoded) > 1024 * 1024:
            return
        self._loop.call_soon_threadsafe(
            self._send_control,
            {"op": "qsm_guest_clipboard", "text_b64": base64.b64encode(encoded).decode("ascii")},
        )

    @staticmethod
    def _guest_request(message: object) -> tuple[str, dict[str, Any]] | None:
        """Recognise one guest command without widening the input protocol."""
        if isinstance(message, bytes):
            if len(message) > MAX_GUEST_CONTROL_MESSAGE_BYTES:
                raise BridgeError("browser guest message is too large")
            try:
                message = message.decode("utf-8")
            except UnicodeDecodeError as error:
                raise BridgeError("browser guest message is invalid") from error
        if not isinstance(message, str) or len(message.encode("utf-8")) > MAX_GUEST_CONTROL_MESSAGE_BYTES:
            raise BridgeError("browser guest message is invalid")
        try:
            value = json.loads(message)
        except (TypeError, ValueError):
            return None
        if not isinstance(value, dict) or not isinstance(value.get("op"), str) or \
                not value["op"].startswith("qsm_guest_"):
            return None
        request_id = value.pop("request_id", None)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64 or \
                not request_id.isascii() or not request_id.replace("-", "").isalnum():
            raise BridgeError("browser guest message is invalid")
        operations = {
            "qsm_guest_clipboard_set": "clipboard_set",
            "qsm_guest_clipboard_get": "clipboard_get",
            "qsm_guest_status": "status",
        }
        operation = operations.get(value.pop("op"))
        if operation is None:
            raise BridgeError("browser guest message is invalid")
        value["op"] = operation
        return request_id, value

    def _guest_result(self, channel: object, request_id: str, *,
                      result: dict[str, Any] | None = None) -> None:
        """Return a deliberately generic result for one browser guest request."""
        if self._closed or channel is not self._control_channel:
            return
        if result is None:
            self._send_control({
                "op": "qsm_guest_result", "request_id": request_id, "ok": False,
                "error": "Guest clipboard operation failed.",
            })
            return
        self._send_control({
            "op": "qsm_guest_result", "request_id": request_id, "ok": True, "result": result,
        })

    async def _dispatch_guest_request(self, channel: object, request_id: str,
                                      request: dict[str, Any]) -> None:
        try:
            if self._guest_dispatch is None:
                raise BridgeError("guest tools are unavailable")
            result = await asyncio.to_thread(self._guest_dispatch, request)
        except Exception:
            # The guest-side detail can include a transient agent state. Keep
            # the PVE browser response useful but deliberately non-sensitive.
            self._guest_result(channel, request_id)
        else:
            self._guest_result(channel, request_id, result=result)

    def _on_datachannel(self, channel: object) -> None:
        # There are exactly two browser-to-guest channels.  qsm-control is
        # reliable/ordered for stateful keyboard, button and resize messages;
        # qsm-pointer carries only replaceable cursor coordinates and must not
        # queue behind a lost packet.  Reject every other SCTP data channel.
        label = getattr(channel, "label", None)
        control = (label == "qsm-control" and not self._control_channel_seen and
                   getattr(channel, "ordered", None) is True and
                   getattr(channel, "maxRetransmits", None) is None and
                   getattr(channel, "maxPacketLifeTime", None) is None)
        pointer = (label == "qsm-pointer" and not self._pointer_channel_seen and
                   getattr(channel, "ordered", None) is False and
                   getattr(channel, "maxRetransmits", None) == 0 and
                   getattr(channel, "maxPacketLifeTime", None) is None)
        if not control and not pointer:
            close = getattr(channel, "close", None)
            if callable(close):
                close()
            return
        if control:
            self._control_channel_seen = True
            self._control_channel = channel

            @channel.on("open")
            def on_control_open() -> None:
                self._sent_cursor_shape_id = None
                self._viewer_cursors.clear()
                self._publish_cursor()
                self._video_rate_changed(self._video_rate.current_kbps)
                try:
                    channel.send(json.dumps({"op": "qsm_input_policy", "version": 1,
                        "key_taps": True,
                        "mouse_actions": True,
                        "lease_ms": round(BrowserInputState.LEASE_SECONDS * 1000),
                        "lease_max_ms": round(BrowserInputState.MAX_LEASE_SECONDS * 1000),
                        "snapshot_ms": round(BrowserInputState.SNAPSHOT_SECONDS * 1000)}))
                    # Proves to the signal service which console a file session belongs to.
                    if self._file_token is not None:
                        channel.send(json.dumps({"op": "qsm_files_token", "token": self._file_token}))
                    # Also when not known yet: the console then knows that the
                    # state comes from here and never samples the picture.
                    channel.send(json.dumps(self._display_state()))
                except Exception:
                    pass
                if self._input_watchdog is None:
                    self._input_watchdog = asyncio.create_task(self._watch_input())
                self._ui_peer.announce()
                if not self._closed and not self._input_ended:
                    self.input.attach_size_console(self._input_state, self._display_size_role)

            @channel.on("close")
            def on_control_close() -> None:
                self._input_ended = True
                self.input.detach_size_console(self._input_state)
                self._input_state.release()
                self._set_lossless_ui(False)
            if getattr(channel, "readyState", None) == "open":
                on_control_open()
        else:
            self._pointer_channel_seen = True

        @channel.on("message")
        def on_message(message: object) -> None:
            if self._closed or self._input_ended:
                return
            try:
                if control:
                    if isinstance(message, str) and len(message) <= MAX_CONTROL_MESSAGE_BYTES:
                        ui_request = json.loads(message)
                        if isinstance(ui_request, dict) and ui_request.get("op") == "qsm_ui_mode":
                            if (set(ui_request) not in ({"op", "enabled"}, {"op", "enabled", "version"}) or
                                    type(ui_request["enabled"]) is not bool or
                                    type(ui_request.get("version", 1)) is not int or ui_request.get("version", 1) not in (1, 2, 3, 4, 5, 6, 7)):
                                raise BridgeError("invalid exact UI mode")
                            self._ui_peer.version = ui_request.get("version", 1)
                            self._set_lossless_ui(ui_request["enabled"])
                            return
                        if isinstance(ui_request, dict) and ui_request.get("op") == "qsm_video_ack":
                            if set(ui_request) != {"op", "rtp"} or type(ui_request["rtp"]) is not int:
                                raise BridgeError("invalid video acknowledgement")
                            if self._regions_eligible and ui_request["rtp"] in self._region_full_frames:
                                self._regions_ready = True
                                self.input.set_video_regions(self, True, True)
                            return
                        if isinstance(ui_request, dict) and ui_request.get("op") == "qsm_ui_ack":
                            if (set(ui_request) not in ({"op", "epoch", "serial", "pending"}, {"op", "epoch", "serial", "pending", "cached"}) or
                                    not isinstance(ui_request.get("cached", []), list) or
                                    len(ui_request.get("cached", [])) > 32 or
                                    any(type(i) is not int or not 1 <= i <= 0xffffffff for i in ui_request.get("cached", [])) or
                                    any(type(ui_request[k]) is not int for k in ("epoch", "serial", "pending")) or
                                    not 0 <= ui_request["pending"] <= 4096):
                                raise BridgeError("invalid UI acknowledgement")
                            if ui_request["epoch"] == self._ui_peer.epoch and 0 <= ui_request["serial"] <= self._ui_peer.serial:
                                self._ui_peer.ack_serial = max(self._ui_peer.ack_serial, ui_request["serial"])
                                self._ui_peer.ack_pending = ui_request["pending"]
                                self._ui_peer.acknowledged(ui_request["serial"])
                                self._ui_peer.confirm_cache(ui_request.get("cached", []))
                                self._ui_peer.wake()
                            return
                    guest = self._guest_request(message)
                    if guest is None:
                        ack = self._input_state.handle(message)
                        if ack is not None:
                            self._send_control(ack)
                    else:
                        asyncio.create_task(self._dispatch_guest_request(channel, *guest))
                else:
                    self._input_state.handle_pointer(message)
            except (BridgeError, ValueError):
                # A malformed browser command must not tear down encrypted
                # video. Close this data channel; a fresh PVE Console launch
                # is required for another input authority.
                close = getattr(channel, "close", None)
                if callable(close):
                    close()
                self._input_state.release()

    def _set_lossless_ui(self, enabled: bool) -> None:
        enabled = enabled and self._ui_source.available
        try:
            if self.input.set_lossless_ui(self, enabled):
                self._ui_source.invalidate()
        except BridgeError:
            enabled = False
        self._ui_peer.enable(enabled)
        self._regions_eligible = bool(enabled and self._ui_peer.version >= 4 and self._ui_source.features & 4 and
                                      os.environ.get("QSM_DIRECT_VIDEO_REGIONS", "1") != "0")
        self._regions_ready = False
        self.input.set_video_regions(self, self._regions_eligible)
        if enabled:
            copying = bool(self._regions_eligible and self._ui_peer.version >= 6 and
                           self._ui_source.features & exact_ui.FEATURE_COPY and
                           os.environ.get("QSM_DIRECT_UI_COPY", "1") != "0")
            history = bool(copying and self._ui_peer.version >= 7 and
                           self._ui_source.features & exact_ui.FEATURE_HISTORY and
                           os.environ.get("QSM_DIRECT_UI_HISTORY", "1") != "0")
            self.input.set_ui_copy(self, 2 if history else 1 if copying else 0)
        else:
            self.input.set_ui_copy(self, False, remove=True)

    async def _watch_input(self) -> None:
        while not self._closed:
            await asyncio.sleep(0.02)
            try:
                self._input_state.expire()
                self._publish_cursor()
            except BridgeError:
                self._input_state.release()
                return

    def start_taps(self) -> tuple[str, str]:
        if self._closed:
            raise BridgeError("browser bridge is closed")
        if self._taps_started:
            raise BridgeError("browser bridge taps are already running")
        if self._owns_media:
            assert self.ingress is not None
            self.ingress.start()
        else:
            assert self._shared_media is not None
            self._shared_media.raise_if_failed()
        try:
            if self._owns_input:
                self.input.start()
            else:
                self.input.raise_if_failed()
        except BaseException:
            if self._owns_media:
                assert self.ingress is not None
                self.ingress.close()
            raise
        self._taps_started = True
        if self._owns_media:
            assert self.ingress is not None
            return (f"unix:{self.ingress.video_path}", f"unix:{self.ingress.audio_path}")
        return ("", "")

    @staticmethod
    def _video_codecs(codec_name: str) -> list[object]:
        """Return one negotiated video codec and its RTX capability.

        ``setCodecPreferences`` does more than select a video format.  Giving
        it one video codec alone suppresses aiortc's otherwise available RTX entries,
        leaving NACK recovery to retransmit an old packet with its original
        sequence number.  Chromium can discard that late packet as already
        past the jitter-buffer window and then requests a PLI, visibly
        corrupting a predictive frame chain until the next IDR.

        A generic RTX capability is deliberately paired with every selected
        H.264 or H.265 profile by aiortc when it builds SDP.  It makes a NACK
        carry a fresh RTX sequence number / SSRC and lets a browser recover
        individual UDP losses before it needs an IDR.
        """
        if codec_name not in VIDEO_CODECS:
            raise BridgeError("invalid direct browser video codec")
        capabilities = RTCRtpSender.getCapabilities("video").codecs
        mime_type = "video/h264" if codec_name == "h264" else "video/h265"
        selected = [
            codec for codec in capabilities
            if codec.mimeType.lower() == mime_type
        ]
        return selected + [
            codec for codec in capabilities
            if codec.mimeType.lower() == "video/rtx"
        ]

    @staticmethod
    def _describe_video_answer(sdp: str) -> str:
        """Fixed-format summary of the answered video codec, never the SDP."""
        try:
            description = SessionDescription.parse(sdp)
        except (TypeError, ValueError):
            return "codec=unparsed"
        for media in description.media:
            if media.kind != "video":
                continue
            for codec in media.rtp.codecs:
                if codec.mimeType.lower() == "video/rtx":
                    continue
                parameters = ";".join(
                    f"{key}={value}" for key, value in sorted((codec.parameters or {}).items())
                    if _H265_FMTP_VALUE.fullmatch(str(key).replace("-", "")) and _H265_FMTP_VALUE.fullmatch(str(value)))
                return f"codec={codec.mimeType} pt={codec.payloadType} fmtp={parameters or 'none'}"
        return "codec=none"

    def _update_packet_admission(self) -> None:
        """One short hold per congestion episode, before committing another AU."""
        state = self._video_rate._receivers.get(self)
        now = time.monotonic()
        region = self.video_track.current_region
        eligible = (state is not None and self._video_rate._packet_fresh(state, now) and
                    self._ui_peer.enabled and self._regions_ready and self._regions_eligible and
                    region is not None and (region[4] < region[0] or region[5] < region[1]))
        if not eligible:
            self._packet_hold_until = 0.
            return
        delivery = state.packet_delivery
        new_packet = delivery.serial != self._packet_hold_serial
        new_frame = state.presented_serial != self._packet_hold_frame_serial
        if not new_packet and not new_frame:
            return
        self._packet_hold_serial = delivery.serial
        self._packet_hold_frame_serial = state.presented_serial
        if (new_packet and delivery.valid and delivery.queue_excess <= .01 and
                now >= self._packet_hold_until):
            self._packet_hold_armed = True
        # A matched complete-frame receipt can precede the next RTCP report.
        # Rising age plus enough recently delivered bytes may reserve the same
        # short pause before another AU is committed. Display-only callbacks,
        # draining flight and tiny/idle receipt pairs cannot establish this
        # hint. Only canonical packet evidence may retune or request repair.
        samples = state.presented_samples
        frame_pressure = (new_frame and state.feedback_kind == 'received' and
                          now - state.presented_time < .1 and len(samples) >= 2 and
                          state.presented_bytes >= VIDEO_DELIVERY_MIN_BYTES and
                          state.presented_delay > state.presented_base + .05 and
                          state.presented_delay > samples[-2][0] - samples[-2][1] + .005 and
                          state.presented_offered_kbps >= self._video_rate.current_kbps * .4 and
                          0 < state.presented_kbps < state.presented_offered_kbps * .85)
        # A fast TCP stream can show a short receiver-clock pulse while the
        # overuse trend stays normal. Pausing each such pulse creates its own
        # cadence loss. Packet-only hints need the independent overuse trend;
        # the matched growing-frame hint above keeps its separate evidence.
        packet_pressure = new_packet and delivery.pressure and delivery.overusing
        if (packet_pressure or frame_pressure) and self._packet_hold_armed:
            self._packet_hold_until = now + .075
            self._packet_hold_armed = False
            self._video_received._wake.set()

    def _video_rate_changed(self, bitrate_kbps: int) -> None:
        previous_kbps = self._video_pacer._rate * 8 / 1000
        self._ui_peer.wake()
        self._video_pacer.set_bitrate(bitrate_kbps)
        now = time.monotonic()
        state = self._video_rate._receivers.get(self)
        if (bitrate_kbps * 2 <= previous_kbps and self._twcc_history is not None and
                state is not None and self._video_rate._packet_fresh(state, now) and
                any(self._video_rate._packet_fresh(peer, now) and peer.packet_delivery.queued
                    for peer in self._video_rate._receivers.values())):
            # A confirmed repair must not wait behind its advisory early hold.
            self._packet_hold_until = 0.
            self._packet_hold_armed = False
            # Fresh matched packets keep the bounded flight contract even
            # when complete-frame receipts are batched at a slower cadence.
            if state.feedback_kind == 'received':
                history = self._video_received
                sent = self._video_pacer.sent_bytes
                delivered = self._twcc_history.credit(history._acknowledged_bytes)
                # Keep no more than the previous baseline window or actual
                # outstanding bytes, and retire it once that old prefix arrives.
                # The packet pacer has already adopted the lower target above.
                maximum = int(previous_kbps * 1000 / 8 * (min(.25, state.presented_base) + .016))
                history.retain_flight(sent, delivered, maximum)
            region = self.video_track.current_region
            cropped = region is not None and (region[4] < region[0] or region[5] < region[1])
            if (self._ui_source.features & SOURCE_CONFIRMED_REFRESH and cropped and self._regions_ready and
                    self._regions_eligible and self._ui_peer.enabled):
                try:
                    token = self.input.request_video_refresh(bitrate_kbps)
                    if token:
                        maximum_codec = max(500, bitrate_kbps * 70 // 100 // 50 * 50)
                        self.video_track.require_confirmed_refresh(token, maximum_codec)
                except BridgeError:
                    pass  # Retiring or old producer keeps the established path.
        self._video_received._wake.set()
        self._video_presentation._wake.set()
        self._publish_video_rate()

    def _publish_video_rate(self) -> None:
        # Latest-state telemetry must not queue behind a lost reliable SCTP
        # message. Reuse the existing unordered server->browser cursor stream.
        # Serial numbers also reject a delayed initial reliable-channel copy.
        self._video_rate_sequence += 1
        payload = {"op": "qsm_video_rate", "sequence": self._video_rate_sequence,
                   "adaptive": self._video_rate.enabled,
                   "bitrate": self._video_rate.current_kbps,
                   "maximum": self._video_rate.maximum_kbps,
                   "receive_feedback": 1}
        channel = self._cursor_channel
        if channel is not None and getattr(channel, "readyState", None) == "open":
            try:
                data = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
                channel.send(data)
                self._video_pacer.account_auxiliary(len(data))
            except Exception:
                pass  # The next update/health tick replaces a lost sample.
        else:
            self._send_control(payload)

    def _set_receipt_backpressure(self, waiting: bool) -> None:
        if self._receipt_pause_handle is not None:
            self._receipt_pause_handle.cancel()
            self._receipt_pause_handle = None

        def pause() -> None:
            self._receipt_pause_handle = None
            if not self._closed:
                self._receipt_pause_active = True
                try:
                    self.input.set_video_backpressure(self, 75)
                except BridgeError:
                    pass  # The producer may have retired during this wait.

        if waiting and not self._closed:
            if self._receipt_pause_active:
                pause()
            else:
                # Short ACK waits do not need to discard raw capture history.
                # The independent two-frame encoded-FIFO guard stays immediate.
                self._receipt_pause_handle = self._loop.call_later(self._receipt_pause_delay, pause)
        elif self._receipt_pause_active:
            self._receipt_pause_active = False
            try:
                self.input.set_video_backpressure(self, 0)
            except BridgeError:
                pass  # Local authority is revoked; the remote lease is bounded.

    def _pause_video_queue(self) -> None:
        self._queue_pause_handle = None
        queued = self.video_track._queue.qsize()
        if not self._closed and (queued >= 2 or (queued >= 1 and self._video_frame_in_progress)):
            now = time.monotonic()
            if not self._queue_pause_active or now - self._queue_pause_refreshed >= .05:
                self.input.set_video_backpressure(self.video_track, 100)
                self._queue_pause_refreshed = now
                self._queue_pause_active = True

    def _update_video_backpressure(self) -> None:
        # A healthy pacing overlap shorter than a media tick must not clear
        # the raw capture burst history. A sustained overlap pauses with one
        # future encoded picture; two queued pictures still pause immediately.
        # The timer is not restarted by ACKs or per-packet updates.
        queued = self.video_track._queue.qsize()
        waiting = not self._closed and (queued >= 2 or (queued >= 1 and self._video_frame_in_progress))
        if waiting and queued < 2 and not self._queue_pause_active:
            if self._queue_pause_handle is None:
                self._queue_pause_handle = self._loop.call_later(self._receipt_pause_delay, self._pause_video_queue)
            return
        if self._queue_pause_handle is not None:
            self._queue_pause_handle.cancel()
            self._queue_pause_handle = None
        if waiting:
            self._pause_video_queue()
        elif self._queue_pause_active:
            self.input.set_video_backpressure(self.video_track, 0)
            self._queue_pause_active = False

    def _request_video_keyframe(self) -> bool:
        # Many losses can produce a PLI burst. Restarting an external encoder
        # for every report creates another freeze instead of repairing video.
        now = time.monotonic()
        if now - self._last_keyframe_request < 0.25:
            return False
        try:
            self.input.request_keyframe()
            self._last_keyframe_request = now
            return True
        except BridgeError:
            return False  # The producer may already be retiring.

    def _attach_video_frame_budget(self, sender: object) -> None:
        next_frame = getattr(sender, '_next_encoded_frame', None)
        if not callable(next_frame):
            raise BridgeError('WebRTC sender cannot expose encoded frame payloads')

        async def budgeted(codec: RTCRtpCodecParameters) -> object:
            while True:
                frame = await next_frame(codec)
                serial = self.video_track.current_recovery_serial
                self._next_video_wire_bytes = 0
                if frame is None:
                    self._video_frame_in_progress = False
                    self._update_video_backpressure()
                    return None
                # Match the sender's actual RTP extensions. Payloads are
                # already packetized here; neither the bitstream nor its
                # timestamps are changed. The pacer still pays every RTP/RTX.
                header = RtpPacket(payload_type=codec.payloadType, ssrc=sender._ssrc)
                header.extensions.abs_send_time = 1
                header.extensions.mid = sender._RTCRtpSender__mid
                if self._twcc_video:
                    header.extensions.transport_sequence_number = 0
                if frame.audio_level is not None:
                    header.extensions.audio_level = (False, -frame.audio_level)
                overhead = len(header.serialize(sender._RTCRtpSender__rtp_header_extensions_map)) + 64
                self._next_video_wire_bytes = sum(len(p) + overhead for p in frame.payloads)
                self._video_frame_in_progress = True
                self._update_video_backpressure()
                state = self._video_rate._receivers.get(self)
                history = (self._video_received if state is not None and state.feedback_kind == 'received'
                           else self._video_presentation)
                try:
                    waited = await history.wait_for_credit(
                        lambda: self._video_pacer.sent_bytes,
                        lambda: None if self._closed else self._video_rate._receivers.get(self),
                        bitrate_kbps=self._video_rate.current_kbps,
                        frame_wire_bytes=self._next_video_wire_bytes,
                        current_bitrate=lambda: self._video_rate.current_kbps,
                        packet_credit=self._twcc_history.credit if self._twcc_history is not None else None,
                        interrupted=lambda: serial != self.video_track.recovery_serial,
                        admission_hold=lambda: self._packet_hold_until,
                        on_wait=self._set_receipt_backpressure)
                except BaseException:
                    self._video_frame_in_progress = False
                    self._update_video_backpressure()
                    raise
                if self._closed:
                    raise MediaStreamError
                if serial != self.video_track.recovery_serial:
                    # aiortc has not assigned RTP sequence numbers, history or
                    # send counters yet. Only a subsequent independent picture
                    # may replace this obsolete frame and its dependent queue.
                    self.video_track.dropped_units += 1
                    self._next_video_wire_bytes = 0
                    self._video_frame_in_progress = False
                    self._update_video_backpressure()
                    continue
                self._video_rate.presentation_backpressure(self, waited)
                return frame

        sender._next_encoded_frame = budgeted

    def _attach_audio_loss_report(self, sender: object) -> None:
        """Log the browser's audio loss as it reports it, with its time.

        Opus has no retransmission here: every lost packet is 20 ms the
        browser conceals. Only counters are logged, no media or addresses.
        """
        receive_rtcp = getattr(sender, "_handle_rtcp_packet", None)
        if not callable(receive_rtcp):
            return

        async def receive_with_audio_loss(packet: object) -> None:
            await receive_rtcp(packet)
            if not isinstance(packet, (RtcpRrPacket, RtcpSrPacket)):
                return
            report = next((r for r in packet.reports if r.ssrc == sender._ssrc), None)
            if report is None:
                return
            self._record_audio_report(report.packets_lost, report.fraction_lost, report.jitter)

        setattr(sender, "_handle_rtcp_packet", receive_with_audio_loss)

    def _record_audio_report(self, packets_lost: int, fraction_lost: int, jitter: int) -> None:
        previous = self._audio_remote_lost
        self._audio_remote_lost = packets_lost
        self._audio_loss_fraction = fraction_lost
        # RTP timestamp units of the 48 kHz Opus clock.
        self._audio_jitter_ms = jitter / 48
        if packets_lost > previous:
            print(f"qsm-direct-terminal: audio loss lost={packets_lost - previous} "
                  f"remote_lost={packets_lost} loss_fraction={fraction_lost} "
                  f"jitter_ms={self._audio_jitter_ms:.1f} bitrate_kbps={self._video_rate.current_kbps}",
                  file=sys.stderr, flush=True)

    def _attach_video_recovery(self, sender: object) -> None:
        """Bridge RTCP PLI to the external Display1 encoder.

        aiortc normally reacts to PLI by setting its internal force-keyframe
        flag. QSM gives it already encoded H.264 packets, so that flag cannot
        affect the external NVENC/QSV/VA-API/libx264 worker. Without this
        handoff, a damaged predictive chain survives until the next periodic
        IDR.
        """
        receive_rtcp = getattr(sender, "_handle_rtcp_packet", None)
        if not callable(receive_rtcp):
            raise BridgeError("WebRTC H.264 sender cannot process RTCP feedback")

        async def receive_with_recovery(packet: object) -> None:
            if isinstance(packet, RtcpPsfbPacket) and packet.fmt == RTCP_PSFB_PLI:
                self._request_video_keyframe()
            await receive_rtcp(packet)
            if isinstance(packet, RtcpPsfbPacket) and packet.fmt == RTCP_PSFB_APP:
                try:
                    bitrate, sources = unpack_remb_fci(packet.fci)
                except ValueError:
                    return
                if sender._ssrc in sources:
                    self._video_rate.receiver_estimate(self, bitrate)
            elif isinstance(packet, (RtcpRrPacket, RtcpSrPacket)):
                report = next((r for r in packet.reports if r.ssrc == sender._ssrc), None)
                if report is not None:
                    stats = await sender.getStats()
                    remote = next((r for r in stats.values()
                                   if r.type == "remote-inbound-rtp" and r.kind == "video"), None)
                    rtt = getattr(remote, "roundTripTime", None)
                    # aiortc's RTT EWMA weights its old value by 0.85. Use
                    # the matching raw SR/RR sample for congestion decisions:
                    # otherwise a short VPN queue can overflow before the
                    # smoothed statistic catches up. Keep aiortc's own stats.
                    if report.dlsr and report.lsr == getattr(sender, "_RTCRtpSender__lsr", None):
                        sent_at = getattr(sender, "_RTCRtpSender__lsr_time", None)
                        if sent_at is not None:
                            rtt = time.time() - sent_at - report.dlsr / 65536
                    outbound = next((r for r in stats.values()
                                     if r.type == "outbound-rtp" and r.kind == "video"), None)
                    self._video_rate.receiver_report(
                        self, report, rtt, getattr(outbound, "bytesSent", None))

        # Install before SDP application can start RTP/RTCP tasks. The hook is
        # per-video-sender, therefore it cannot pace or perturb audio/control.
        setattr(sender, "_handle_rtcp_packet", receive_with_recovery)

    @staticmethod
    def offered_video_codecs(sdp: str) -> frozenset[str]:
        """Return codecs expressly advertised by a syntactically valid offer."""
        try:
            description = SessionDescription.parse(sdp)
        except (TypeError, ValueError) as error:
            raise BridgeError("invalid browser WebRTC offer") from error
        result: set[str] = set()
        for media in description.media:
            if media.kind != "video":
                continue
            for codec in media.rtp.codecs:
                mime = codec.mimeType.lower()
                if mime == "video/h264":
                    result.add("h264")
                elif mime in {"video/h265", "video/hevc"}:
                    # The IANA/RFC 7798 RTP name is H265. Accept HEVC as an
                    # offer-side alias for older WebKit builds, while answers
                    # always use the standard H265 spelling.
                    result.add("hevc")
        return frozenset(result)

    @classmethod
    def offer_supports_codec(cls, sdp: str, codec_name: str) -> bool:
        if codec_name not in VIDEO_CODECS:
            return False
        return codec_name in cls.offered_video_codecs(sdp)

    @classmethod
    def _validate_offer_codecs(cls, sdp: str, video_codec: str) -> None:
        """Reject an incompatible browser before mutating the peer connection.

        The direct route's broadly deployable browser codec is H.264. Some Linux
        Chromium distributions deliberately omit it, even though a normal
        Chrome/Edge/Safari build advertises it.  Failing at this boundary lets
        the PVE UI present a useful capability error and, critically, avoids
        adding senders to a session which can never be negotiated.
        """
        try:
            description = SessionDescription.parse(sdp)
        except (TypeError, ValueError) as error:
            raise BridgeError("invalid browser WebRTC offer") from error
        offered_video = cls.offered_video_codecs(sdp)
        opus = any(
            media.kind == "audio" and any(
                codec.mimeType.lower() == "audio/opus" for codec in media.rtp.codecs)
            for media in description.media
        )
        if video_codec not in offered_video:
            requested = "HEVC" if video_codec == "hevc" else "H.264"
            raise BridgeError(f"browser does not offer WebRTC {requested}")
        if not opus:
            raise BridgeError("browser does not offer WebRTC Opus")

    async def answer_offer(self, sdp: str, sdp_type: str = "offer") -> dict[str, str]:
        if self._closed or not isinstance(sdp, str) or not isinstance(sdp_type, str) or \
                sdp_type != "offer" or not sdp.isascii() or "\x00" in sdp or \
                not 1 <= len(sdp.encode("ascii")) <= MAX_SDP_BYTES:
            raise BridgeError("invalid browser WebRTC offer")
        if not self._taps_started:
            raise BridgeError("browser bridge taps are not running")
        self._validate_offer_codecs(sdp, self.video_codec)
        if self._offer_consumed:
            raise BridgeError("browser bridge already consumed its offer")
        # Set before the first await.  An offer is a single-use authorization
        # artifact even if DTLS/ICE negotiation subsequently fails; the PVE
        # adapter must create a fresh bridge/session for a retry.
        self._offer_consumed = True
        if self._owns_media:
            assert self.ingress is not None
            self.ingress.raise_if_failed()
        else:
            assert self._shared_media is not None
            self._shared_media.raise_if_failed()
        self.input.raise_if_failed()
        video_sender = self._pc.addTrack(self.video_track)
        audio_sender = self._pc.addTrack(self.audio_track)
        self._attach_video_recovery(video_sender)
        self._attach_audio_loss_report(audio_sender)
        self._attach_video_frame_budget(video_sender)
        if self.video_codec == "hevc":
            # Answer with the browser's own payload type and its
            # profile/tier/level/tx-mode, so its receiver binds the packets
            # we send to the H265 decoder it offered.
            _apply_h265_offer(*_h265_offer_details(sdp))
        _install_transport_feedback_capabilities()
        video_codecs = self._video_codecs(self.video_codec)
        if not video_codecs:
            requested = "HEVC" if self.video_codec == "hevc" else "H.264"
            raise BridgeError(f"WebRTC {requested} packetizer is unavailable")
        for transceiver in self._pc.getTransceivers():
            if transceiver.sender == video_sender:
                transceiver.setCodecPreferences(video_codecs)
            elif transceiver.sender == audio_sender:
                # Keep aiortc's built-in Opus capability only.  It packetizes
                # an av.Packet unchanged rather than re-encoding it.  RED
                # (RFC 2198) first, when the browser offers it: the same Opus
                # packets, each one also carrying its predecessor.
                capabilities = RTCRtpSender.getCapabilities("audio").codecs
                opus = [codec for codec in capabilities if codec.mimeType.lower() == "audio/opus"]
                if not opus:
                    raise BridgeError("WebRTC Opus packetizer is unavailable")
                red = ([codec for codec in capabilities if codec.mimeType.lower() == "audio/red"]
                       if _audio_red_enabled() else [])
                transceiver.setCodecPreferences(red[:1] + opus)
        candidate_lines = [line.split() for line in sdp.splitlines()
                           if line.startswith("a=candidate:")]
        mdns_candidates = sum(len(parts) > 4 and parts[4].endswith(".local")
                              for parts in candidate_lines)
        ice_offer = sdp
        if mdns_candidates:
            # mDNS names often cannot resolve across a routed LAN or VPN.
            # aioice prunes every ICE component when those candidates are
            # followed by end-of-candidates, so it gathers no local addresses
            # at all. Keep discovery open: the browser can contact our numeric
            # candidate and authenticated STUN learns its actual endpoint.
            # The terminal's negotiation lease still bounds an absent peer.
            ice_offer = "\r\n".join(line for line in sdp.splitlines()
                                    if line != "a=end-of-candidates") + "\r\n"
        # RFC8843 section7.3.2 permits declining initial application BUNDLE
        # when it has its own nonzero port and is not bundle-only. Separate
        # SCTP ICE/DTLS keeps input/exact UI independent of RTP's TCP flight.
        # Both relay connections still use the existing single TCP8006 port.
        application_mid = _independent_application_mid(ice_offer)
        if application_mid is not None:
            ice_offer = _exclude_bundle_mid(ice_offer, application_mid)
        await self._pc.setRemoteDescription(RTCSessionDescription(sdp=ice_offer, type=sdp_type))
        for transceiver in self._pc.getTransceivers():
            if transceiver.sender == audio_sender:
                self.audio_red = _apply_audio_red_offer(transceiver, ice_offer)
        # BUNDLE may replace the sender's DTLS transport during the remote
        # description. Hook its final transport before the local answer can
        # start RTP. The SSRC check leaves bundled audio and RTCP unpaced;
        # SCTP uses DTLS's separate data path.
        transport = video_sender.transport
        send_rtp = transport._send_rtp

        def negotiated_twcc(sender: object) -> bool:
            for transceiver in self._pc.getTransceivers():
                if transceiver.sender is sender:
                    # RED carries Opus; browsers state its feedback on Opus.
                    codecs = [c for c in getattr(transceiver, '_codecs', [])
                              if c.mimeType.lower() != 'audio/red']
                    return bool(codecs and any(fb.type == 'transport-cc' for fb in codecs[0].rtcpFeedback) and
                                any(ext.uri == transport_feedback.URI for ext in
                                    getattr(transceiver, '_headerExtensions', [])))
            return False

        twcc_senders = {}
        self._twcc_video = negotiated_twcc(video_sender)
        if self._twcc_video:
            twcc_senders = {video_sender._ssrc: (video_sender, True),
                            video_sender._rtx_ssrc: (video_sender, True)}
            if audio_sender.transport is transport and negotiated_twcc(audio_sender):
                twcc_senders.update({audio_sender._ssrc: (audio_sender, False),
                                     audio_sender._rtx_ssrc: (audio_sender, False)})
            self._twcc_history = transport_feedback.PacketHistory(set(twcc_senders))
            receive_rtcp = transport._handle_rtcp_data

            async def receive_transport_feedback(data: bytes) -> None:
                # aiortc calls this only after authenticated SRTCP unprotection.
                reports, remaining = transport_feedback.separate(data)
                if not self._closed:
                    for report in reports:
                        if self._twcc_history.receive(report):
                            self._video_received._wake.set()
                            self._video_presentation._wake.set()
                        self._video_rate.transport_report(self, self._twcc_history.take_delivery())
                        self._update_packet_admission()
                if remaining:
                    await receive_rtcp(remaining)

            transport._handle_rtcp_data = receive_transport_feedback

        def numbered(data: bytes, *, actual: bool) -> bytes:
            if (not twcc_senders or len(data) < 12 or data[0] >> 6 != 2 or
                    192 <= data[1] <= 223):
                return data
            entry = twcc_senders.get(struct.unpack_from('!I', data, 8)[0])
            if entry is None:
                return data
            sender, video = entry
            mapper = sender._RTCRtpSender__rtp_header_extensions_map
            packet = RtpPacket.parse(data, mapper)
            packet.extensions.transport_sequence_number = self._twcc_history.next_sequence if actual else 0
            wire = packet.serialize(mapper)
            if actual:
                self._twcc_history.sent(len(wire) + 64 if video else 0)
            return wire

        last_frame_rtp = None
        async def send_with_frame(data: bytes) -> None:
            nonlocal last_frame_rtp
            data = numbered(data, actual=True)
            if (len(data) >= 12 and data[0] >> 6 == 2 and not 192 <= data[1] <= 223 and
                    struct.unpack_from("!I", data, 8)[0] == video_sender._ssrc):
                rtp = struct.unpack_from("!I", data, 4)[0]
                if rtp != last_frame_rtp:
                    last_frame_rtp = rtp
                    if self._ui_peer.version >= 2 and self.video_track.current_capture and (self._ui_peer.enabled or self.video_track.current_region):
                        region = self.video_track.current_region
                        if region and region[2:] == (0, 0, region[0], region[1]):
                            self._region_full_frames.add(rtp)
                            if len(self._region_full_frames) > 64:
                                self._region_full_frames.clear(); self._region_full_frames.add(rtp)
                        self._send_control({"op": "qsm_video_frame", "rtp": rtp,
                                            "capture": self.video_track.current_capture,
                                            **({"region": region} if region and self._ui_peer.version >= 4 else {})})
            await send_rtp(data)
            if (len(data) >= 12 and data[0] >> 6 == 2 and not 192 <= data[1] <= 223 and
                    data[1] & 0x80 and struct.unpack_from("!I", data, 8)[0] == video_sender._ssrc):
                self._video_presentation.sent(struct.unpack_from("!I", data, 4)[0],
                                              self._video_pacer.sent_bytes + len(data) + 64)
                self._video_received.sent(struct.unpack_from("!I", data, 4)[0],
                                          self._video_pacer.sent_bytes + len(data) + 64)
                self._video_frame_in_progress = False
                self._update_video_backpressure()

        async def send_paced(data: bytes) -> None:
            # Reserve the extension before pacing charges this packet. Its
            # final fixed-width sequence is assigned at actual dispatch.
            data = numbered(data, actual=False)
            if self._queue_pause_active:
                self._update_video_backpressure()
            await self._video_pacer.send(data, video_sender, send_with_frame)

        transport._send_rtp = send_paced
        # Diagnose unresolved mDNS offers without exposing SDP or addresses.
        ice_transports = {transceiver.receiver.transport.transport
                          for transceiver in self._pc.getTransceivers()}
        if self._pc.sctp is not None:
            ice_transports.add(self._pc.sctp.transport.transport)
        remote_candidates = sum(len(transport.getRemoteCandidates())
                                for transport in ice_transports)
        print(f"qsm-direct-terminal: WebRTC offer candidates={len(candidate_lines)} "
              f"mdns={mdns_candidates} resolved={remote_candidates}",
              file=sys.stderr, flush=True)
        # Latest-state cursor/rate samples travel down; disposable presentation
        # acknowledgements travel up. This channel cannot inject guest input.
        cursor_channel = self._pc.createDataChannel(
            "qsm-guest-cursor", ordered=False, maxRetransmits=0)
        self._cursor_channel = cursor_channel

        @cursor_channel.on("open")
        def on_cursor_open() -> None:
            self._publish_cursor()
            self._publish_video_rate()

        @cursor_channel.on("message")
        def on_video_presented(message: object) -> None:
            if self._closed or not isinstance(message, str) or len(message) > 128:
                return
            try:
                value = json.loads(message)
                if (not isinstance(value, dict) or set(value) != {"op", "rtp"} or
                        value["op"] not in {"qsm_video_presented", "qsm_video_received"} or type(value["rtp"]) is not int or
                        not 0 <= value["rtp"] <= 0xffffffff):
                    return
                received = value['op'] == 'qsm_video_received'
                history = self._video_received if received else self._video_presentation
                frame = history.acknowledge(value["rtp"])
                if frame is not None:
                    if received:
                        self._video_rate.received_report(self, *frame)
                    else:
                        self._video_rate.presentation_report(self, *frame)
                    self._update_packet_admission()
            except (ValueError, BridgeError):
                pass  # Disposable diagnostics must not retire guest input.

        ui_channel = self._pc.createDataChannel("qsm-exact-ui", ordered=True)

        @ui_channel.on("open")
        def on_ui_open() -> None:
            self._ui_peer.opened(ui_channel)

        answer = await self._pc.createAnswer()
        if application_mid is not None:
            # aiortc1.11 createAnswer groups every section again, even though
            # setRemoteDescription has already created independent transports.
            answer = RTCSessionDescription(sdp=_exclude_bundle_mid(answer.sdp, application_mid), type=answer.type)
        # One fixed-format journal line per session naming the negotiated
        # video codec and its fmtp: a browser that decodes nothing is then
        # diagnosable from the node without the browser's own statistics.
        print(f"qsm-direct-terminal: WebRTC video answer {self._describe_video_answer(answer.sdp)}",
              file=sys.stderr, flush=True)
        await self._pc.setLocalDescription(answer)
        if self._pc.localDescription is None:
            raise BridgeError("cannot create browser WebRTC answer")
        try:
            gateway = read_gateway() if self._use_node_gateway else None
            if gateway is not None:
                ports = [candidate.port for transport in ice_transports
                         for candidate in transport.iceGatherer.getLocalCandidates()
                         if candidate.ip == gateway['relay_ipv4'] and candidate.protocol == 'udp']
                self._ice_lease = IcePeerLease(gateway['relay_ipv4'], ports)
                await self._ice_lease.start(self.close)
        except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as error:
            raise BridgeError("gateway relay firewall unavailable") from error
        return {"type": self._pc.localDescription.type, "sdp": self._pc.localDescription.sdp}

    def _on_track(self, track: MediaStreamTrack) -> None:
        if track.kind != "audio" or self._on_microphone is None or self._microphone_task is not None:
            return
        self._microphone_task = asyncio.ensure_future(self._pump_microphone(track))

    async def _pump_microphone(self, track: MediaStreamTrack) -> None:
        """Hand each decoded microphone frame on as 48 kHz stereo s16le."""
        resampler: av.AudioResampler | None = None
        while not self._closed:
            try:
                frame = await track.recv()
            except (MediaStreamError, asyncio.CancelledError):
                return
            if (frame.format.name, frame.layout.name, frame.sample_rate) == ("s16", "stereo", 48000):
                frames = [frame]
            else:
                if resampler is None:
                    resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)
                frames = resampler.resample(frame)
            for converted in frames:
                data = bytes(converted.planes[0])[:converted.samples * 4]
                try:
                    self._on_microphone(self, data)  # type: ignore[misc]
                except Exception:
                    # A gone worker or relay must not end the browser peer.
                    pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._twcc_history is not None:
            self._twcc_history.clear()
        self._set_receipt_backpressure(False)
        self._update_video_backpressure()
        self._set_lossless_ui(False)
        self.input.set_video_regions(self, False, remove=True)
        self.input.set_ui_copy(self, False, remove=True)
        await self._ui_peer.close()
        # Release this browser's authority before any asynchronous teardown,
        # including when the shared producer stays alive for another viewer.
        self.input.detach_size_console(self._input_state)
        self._input_state.release()
        if self._input_watchdog is not None:
            self._input_watchdog.cancel()
            await asyncio.gather(self._input_watchdog, return_exceptions=True)
        if self._ice_lease is not None:
            await self._ice_lease.stop()
        self._video_rate.remove(self)
        if self._health_task is not None:
            self._health_task.cancel()
            await asyncio.gather(self._health_task, return_exceptions=True)
        if self._microphone_task is not None:
            self._microphone_task.cancel()
        if self._owns_media:
            assert self.ingress is not None
            self.ingress.close()
        else:
            assert self._shared_media is not None
            self._shared_media.unsubscribe(self.video_track, self.audio_track,
                                           self._cursor_listener)
            self._shared_media.unsubscribe_ui_info(self._ui_info_listener)
            self._shared_media.unsubscribe_display(self._display_listener)
        if self._owns_input:
            self.input.close()
        await self._pc.close()


__all__ = [
    "AUDIO_TIME_BASE",
    "BrowserWebRtcBridge",
    "BridgeError",
    "CURSOR_HAS_SHAPE",
    "CURSOR_HEADER",
    "CURSOR_VERSION",
    "CURSOR_VISIBLE",
    "EncodedUnit",
    "GuestCursor",
    "MAX_FRAGMENT_BYTES",
    "MAX_CONTROL_MESSAGE_BYTES",
    "INPUT_HEADER",
    "INPUT_KEYBOARD",
    "INPUT_KEY_TAP",
    "INPUT_MOUSE_ACTION",
    "INPUT_MAGIC",
    "INPUT_MOUSE_BUTTON",
    "INPUT_MOUSE_POSITION",
    "INPUT_SCROLL",
    "INPUT_RESIZE",
    "INPUT_VERSION",
    "PACKET_AUDIO",
    "PACKET_CONFIG",
    "PACKET_CURSOR",
    "PACKET_DISPLAY",
    "PACKET_END",
    "PACKET_FIRST",
    "PACKET_HEADER",
    "PACKET_IDR",
    "PACKET_MAGIC",
    "PACKET_UI_INFO",
    "SharedMediaIngress",
    "UnixTapIngress",
    "UnixInputEgress",
    "VIDEO_TIME_BASE",
    "_AudioAssembler",
    "_PacketTrack",
    "_VideoAssembler",
]
