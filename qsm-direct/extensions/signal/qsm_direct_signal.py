#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Node-local HTTPS signalling service for the QSM Direct browser console.

This is the *structural* alternative to registering a private ``PVE::API2``
route inside pveproxy/pvedaemon.  PVE has no supported route plug-in ABI, so
the earlier design shipped package-owned launchers that verified pinned PVE
file checksums before loading a module.  This service needs none of that: it
listens on its own TLS port with the node's own certificate and authorises
every request by relaying the browser's PVE ticket to the node's own
``/access/ticket`` endpoint, which is a stable, documented PVE API across 7,
8 and 9.  PVE remains the sole authority for authentication and the
``VM.Console`` / ``VM.Config.Options`` ACL; this service mints nothing.

Trust model:

* The browser sends its PVE ticket (the ``PVEAuthCookie`` value, which the
  PVE UI itself reads from JavaScript) and its user id *in the request body*,
  never as an ambient cookie.  A cross-site page cannot read that cookie, so
  the endpoints are inherently CSRF-safe and no ``Allow-Credentials`` CORS is
  used.
* Authorisation is delegated: the service asks the local pveproxy to verify
  ``username`` + ``ticket`` and the required privilege on ``/vms/<vmid>``.
  Only the username PVE confirms is passed to the terminal as the subject.
* The service reaches the unchanged ``qsm-pve-direct-terminal`` over its
  existing root-only Unix socket, exactly as the retired PVE route did.

It never logs a ticket, SDP, cookie or guest pixel; the journal carries only
fixed diagnostic labels.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import select
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .qsm_gateway import read_gateway, ice_credentials
from .qsm_direct_endpoint import CONFIG_PATH, SignalEndpoint, read_endpoint

PROTOCOL_VERSION = 1
PVE_OPERATION = "pve_acl_webrtc"
FILES_OPERATION = "pve_acl_files"
FILES_ATTACH_OPERATION = "files_attach"
_FILE_TOKEN = re.compile(r"\A[0-9a-f]{32}\Z")
_FILES_SOCKET = re.compile(r"\A/qsm-direct-files/socket/(?P<token>[0-9a-f]{32})\Z")
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RELAY_BYTES = 256 * 1024
# The peer waits 30 s for its browser, so a token is of no use after that.
FILE_TOKEN_SECONDS = 35.0
CONNECTION_TIMEOUT_SECONDS = 30.0
MAX_BODY_BYTES = 128 * 1024
MAX_TICKET_BYTES = 8192
REQUEST_TIMEOUT_SECONDS = 30.0
_NODE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9.-]{0,62}\Z")
_VMID = re.compile(r"\A[1-9][0-9]{1,8}\Z")
_USER = re.compile(r"\A[^\s@/:\\\x00-\x1f]{1,64}@[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_CODEC = re.compile(r"\A(?:auto|h264|hevc)\Z")
_ENCODER = re.compile(r"\A(?:auto|hardware|software)\Z")
_ROUTE = re.compile(
    r"\A/nodes/(?P<node>[^/]+)/(?P<kind>qemu|lxc)/(?P<vmid>[0-9]+)/(?P<action>qsm-direct|qsm-direct-settings|qsm-direct-ice|qsm-direct-files)\Z")
# Per-user console-settings presets: a node-level resource, not tied to a VM.
_PRESET_ROUTE = re.compile(r"\A/nodes/(?P<node>[^/]+)/qsm-direct-presets\Z")


class SignalError(Exception):
    """A request could not be served; the status is deliberately generic."""

    def __init__(self, status: int, code: str = "request failed") -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class PveAuthority:
    """Delegates authentication and ACL checks to the node's own pveproxy."""

    def __init__(self, pve_url: str, ca_file: Path) -> None:
        self._ticket_url = pve_url.rstrip("/") + "/api2/json/access/ticket"
        # Verify the loopback pveproxy by CA signature.  Hostname verification
        # is disabled on purpose: the connection never leaves the host, so the
        # CA signature is the meaningful check.  pveproxy may serve EITHER the
        # self-signed node certificate (signed by the PVE cluster CA) OR a
        # custom/ACME certificate (e.g. Let's Encrypt, when the node is reached
        # by domain name) — that one is signed by a public CA, not the cluster
        # CA.  Trust BOTH the system CA store and the cluster CA so ticket
        # verification keeps working after an administrator installs a domain
        # certificate; otherwise every console offer failed with 502.
        context = ssl.create_default_context()
        try:
            context.load_verify_locations(cafile=str(ca_file))
        except OSError:
            # A missing cluster CA is non-fatal: the system store still verifies
            # a custom/ACME pveproxy certificate.
            pass
        context.check_hostname = False
        # Python 3.13 turns on VERIFY_X509_STRICT, which rejects the cluster CA
        # of every cluster first installed with an older PVE: that CA has no
        # key usage extension ("CA cert does not include key usage
        # extension"), and every ticket check then failed with 502. The chain
        # is still verified against the same anchors; only the strict RFC 5280
        # profile checks are relaxed, as OpenSSL and pveproxy's clients do.
        context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        self._context = context

    def authorize(self, username: str, ticket: str, vmid: int, privilege: str) -> str:
        """Return the confirmed username, or raise SignalError(401)."""
        if not _USER.fullmatch(username) or not (1 <= len(ticket) <= MAX_TICKET_BYTES):
            raise SignalError(401, "authentication failure")
        form = urllib.parse.urlencode({
            "username": username,
            "password": ticket,
            "path": f"/vms/{vmid}",
            "privs": privilege,
        }).encode("ascii")
        request = urllib.request.Request(self._ticket_url, data=form, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS,
                                        context=self._context) as response:
                body = json.loads(response.read(MAX_BODY_BYTES).decode("utf-8"))
        except urllib.error.HTTPError as error:
            # 401 from PVE means the ticket is invalid or lacks the privilege.
            raise SignalError(401, "authentication failure") from error
        except (OSError, ValueError) as error:
            raise SignalError(502, "authority unavailable") from error
        data = body.get("data") if isinstance(body, dict) else None
        confirmed = data.get("username") if isinstance(data, dict) else None
        if not isinstance(confirmed, str) or not _USER.fullmatch(confirmed):
            raise SignalError(401, "authentication failure")
        return confirmed

    def authenticate(self, username: str, ticket: str) -> str:
        """Confirm the ticket and return the username PVE vouches for, with no
        ACL check.  Used for per-user data (the console-settings presets) that
        is tied to the login, not to any VM: the same /access/ticket endpoint,
        asked without a ``path``/``privs``, re-verifies the ticket and echoes
        the user it belongs to."""
        if not _USER.fullmatch(username) or not (1 <= len(ticket) <= MAX_TICKET_BYTES):
            raise SignalError(401, "authentication failure")
        form = urllib.parse.urlencode({"username": username, "password": ticket}).encode("ascii")
        request = urllib.request.Request(self._ticket_url, data=form, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS,
                                        context=self._context) as response:
                body = json.loads(response.read(MAX_BODY_BYTES).decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise SignalError(401, "authentication failure") from error
        except (OSError, ValueError) as error:
            raise SignalError(502, "authority unavailable") from error
        data = body.get("data") if isinstance(body, dict) else None
        confirmed = data.get("username") if isinstance(data, dict) else None
        if not isinstance(confirmed, str) or not _USER.fullmatch(confirmed):
            raise SignalError(401, "authentication failure")
        return confirmed


class TerminalClient:
    """Speaks the unchanged qsm-pve-direct-terminal Unix-socket protocol."""

    def __init__(self, socket_path: Path) -> None:
        self._socket_path = socket_path
        self._file_tokens: dict[str, float] = {}
        self._file_tokens_lock = threading.Lock()

    def create_transport(self, node: str, vmid: int, subject: str, sdp: str,
                         width: int, height: int, fps: int) -> dict[str, str]:
        return self._request({
            "version": PROTOCOL_VERSION, "op": PVE_OPERATION, "node": node, "vmid": vmid,
            "subject": subject, "sdp": sdp, "sdp_type": "offer",
            "width": width, "height": height, "fps": fps,
        })

    def create_files(self, node: str, vmid: int, subject: str, rights: str, token: str) -> dict[str, str]:
        result = self._request({
            "version": PROTOCOL_VERSION, "op": FILES_OPERATION, "node": node, "vmid": vmid,
            "subject": subject, "rights": rights, "token": token,
        })
        if set(result) != {"type", "socket"} or result.get("type") != "files" or \
                not isinstance(result.get("socket"), str) or not _FILE_TOKEN.fullmatch(result["socket"]):
            raise SignalError(502, "console terminal error")
        now = time.monotonic()
        with self._file_tokens_lock:
            self._file_tokens = {key: until for key, until in self._file_tokens.items() if until > now}
            self._file_tokens[result["socket"]] = now + FILE_TOKEN_SECONDS
        return result

    def attach_files(self, token: str) -> socket.socket | None:
        """The file session's peer, as a socket to relay to; None if the token is no good.

        This route has no other credential, so a token that this service did not hand out
        never reaches the process that runs every console's media.
        """
        with self._file_tokens_lock:
            until = self._file_tokens.pop(token, 0.)
        if until <= time.monotonic():
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(REQUEST_TIMEOUT_SECONDS)
                connection.connect(str(self._socket_path))
                connection.sendall(json.dumps({"op": FILES_ATTACH_OPERATION, "token": token},
                                              separators=(",", ":")).encode("ascii") + b"\n")
                _reply, descriptors, _flags, _address = socket.recv_fds(connection, 4096, 1)
        except OSError as error:
            raise SignalError(503, "console terminal unavailable") from error
        return socket.socket(fileno=descriptors[0]) if descriptors else None

    def _request(self, request: dict[str, Any]) -> dict[str, str]:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(REQUEST_TIMEOUT_SECONDS)
                connection.connect(str(self._socket_path))
                connection.sendall(json.dumps(request, separators=(",", ":")).encode("ascii") + b"\n")
                payload = _read_line(connection)
        except OSError as error:
            raise SignalError(503, "console terminal unavailable") from error
        try:
            response = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise SignalError(502, "console terminal error") from error
        if isinstance(response, dict) and not response.get("ok") and response.get("reason") == "busy":
            # Every console of the container is in use (like its ttys): the
            # one terminal refusal the user can act on, so it is not generic.
            raise SignalError(409, "all consoles in use")
        if not isinstance(response, dict) or not response.get("ok"):
            raise SignalError(502, "console terminal error")
        result = response.get("result")
        if not isinstance(result, dict):
            raise SignalError(502, "console terminal error")
        if request["op"] != FILES_OPERATION and (set(result) != {"type", "sdp"} or
                                                 result.get("type") != "answer" or not isinstance(result.get("sdp"), str)):
            raise SignalError(502, "console terminal error")
        return result


class VmPolicyStore:
    """Reads and writes the per-VM codec policy the terminal already consumes."""

    _DEFAULTS = {"codec": "auto", "encoder": "auto", "bitrate": 8000}

    def __init__(self, instance_directory: Path) -> None:
        self._directory = instance_directory

    def _path(self, vmid: int) -> Path:
        return self._directory / f"{vmid}.conf"

    def read(self, vmid: int) -> dict[str, Any]:
        path = self._path(vmid)
        try:
            stat = path.lstat()
        except FileNotFoundError:
            return dict(self._DEFAULTS)
        except OSError as error:
            raise SignalError(503, "policy unavailable") from error
        if not path.is_file() or stat.st_uid not in (0, os.geteuid()) or \
                (stat.st_mode & 0o022) or stat.st_size > 16384:
            raise SignalError(503, "policy unavailable")
        values: dict[str, str] = {}
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                match = re.fullmatch(r"([A-Z0-9_]+)=([^\r\n\x00]*)", line)
                if not match or match.group(1) in values:
                    raise SignalError(503, "policy unavailable")
                values[match.group(1)] = match.group(2)
        except OSError as error:
            raise SignalError(503, "policy unavailable") from error
        codec = values.get("QSM_DIRECT_CODEC", "auto")
        encoder = values.get("QSM_DIRECT_ENCODER_MODE", "auto")
        if not _CODEC.fullmatch(codec) or not _ENCODER.fullmatch(encoder) or \
                (codec == "hevc" and encoder == "software"):
            raise SignalError(503, "policy unavailable")
        raw_bitrate = values.get("QSM_DIRECT_BITRATE_KBPS", "8000")
        if not re.fullmatch(r"[0-9]{3,6}", raw_bitrate) or not 500 <= int(raw_bitrate) <= 100000:
            raise SignalError(503, "policy unavailable")
        bitrate = int(raw_bitrate)
        return {"codec": codec, "encoder": encoder, "bitrate": bitrate}

    def write(self, vmid: int, codec: str, encoder: str, bitrate: int | None = None) -> dict[str, Any]:
        if not _CODEC.fullmatch(codec) or not _ENCODER.fullmatch(encoder) or \
                (codec == "hevc" and encoder == "software"):
            raise SignalError(400, "invalid policy")
        if not self._directory.is_dir() or self._directory.stat().st_uid not in (0, os.geteuid()):
            raise SignalError(503, "policy unavailable")
        current = self.read(vmid)  # Validate before updating; old clients preserve bitrate.
        bitrate = self._bitrate(bitrate, current["bitrate"])
        address = self._read_dbus_address(vmid)
        temporary = self._directory / f".{vmid}.conf.tmp"
        lines = [f"QSM_DIRECT_QEMU_DBUS_ADDRESS={address}\n"] if address else []
        lines += [f"QSM_DIRECT_CODEC={codec}\n", f"QSM_DIRECT_ENCODER_MODE={encoder}\n", f"QSM_DIRECT_BITRATE_KBPS={bitrate}\n"]
        # Keep administrator-pinned encoders, render nodes and the VM's sound
        # source across a UI policy update. These are node-local choices, not
        # browser fields.
        try:
            existing_lines = self._path(vmid).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            existing_lines = []
        for line in existing_lines:
            if line.startswith(("QSM_DIRECT_ENCODER=", "QSM_DIRECT_VAAPI_RENDER_NODE=", "QSM_DIRECT_SOUND_SOURCE=")):
                lines.append(line + "\n")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("".join(lines))
            os.replace(temporary, self._path(vmid))
        except OSError as error:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise SignalError(503, "policy unavailable") from error
        return {"codec": codec, "encoder": encoder, "bitrate": bitrate}

    @staticmethod
    def _bitrate(value: int | None, current: int) -> int:
        if value is None:
            return current
        if type(value) is not int or not 500 <= value <= 100000:
            raise SignalError(400, "invalid video bitrate")
        return value

    def _read_dbus_address(self, vmid: int) -> str | None:
        try:
            for line in self._path(vmid).read_text(encoding="utf-8").splitlines():
                if line.startswith("QSM_DIRECT_QEMU_DBUS_ADDRESS="):
                    return line.split("=", 1)[1]
        except OSError:
            return None
        return None


class ContainerPolicyStore(VmPolicyStore):
    """Codec policy of an LXC console, kept in its own root-owned namespace.

    The file's presence is what enables the container for the QSM console
    (written by the operator/setup tool), so settings are only readable and
    writable for an enabled container, and its session-user line is kept.
    """

    _PRESERVED = ("QSM_DIRECT_LXC_UID", "QSM_DIRECT_LXC_DISPLAY", "QSM_DIRECT_LXC_SLOTS",
                  "QSM_DIRECT_LXC_GRACE", "QSM_DIRECT_ENCODER")

    def read(self, vmid: int) -> dict[str, Any]:
        if not self._path(vmid).exists():
            raise SignalError(404, "container console not enabled")
        return super().read(vmid)

    def write(self, vmid: int, codec: str, encoder: str, bitrate: int | None = None) -> dict[str, Any]:
        if not _CODEC.fullmatch(codec) or not _ENCODER.fullmatch(encoder) or \
                (codec == "hevc" and encoder == "software"):
            raise SignalError(400, "invalid policy")
        bitrate = self._bitrate(bitrate, self.read(vmid)["bitrate"])
        path = self._path(vmid)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError as error:
            raise SignalError(404, "container console not enabled") from error
        except OSError as error:
            raise SignalError(503, "policy unavailable") from error
        kept = [line for line in lines
                if line.split("=", 1)[0].strip() in self._PRESERVED]
        body = "".join(f"{line}\n" for line in kept)
        body += f"QSM_DIRECT_CODEC={codec}\nQSM_DIRECT_ENCODER_MODE={encoder}\nQSM_DIRECT_BITRATE_KBPS={bitrate}\n"
        temporary = self._directory / f".{vmid}.conf.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
            os.replace(temporary, path)
        except OSError as error:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise SignalError(503, "policy unavailable") from error
        return {"codec": codec, "encoder": encoder, "bitrate": bitrate}


_PRESET_NAME = re.compile(r"\A[^\x00-\x1f/\\]{1,64}\Z")
MAX_PRESETS = 50
MAX_PRESET_BYTES = 8192
MAX_PRESETS_FILE_BYTES = 256 * 1024


class PresetStore:
    """Per-user console-settings presets, kept on the node beside the per-guest
    policy stores so they are offered on any device that reaches this node's
    consoles (the TV, a laptop, a remote session).  A preset's settings object
    is stored opaque within strict
    size limits: the console re-validates every field against its own schema
    when it loads one, so the server neither models nor ages with that schema.
    Presets are keyed by the PVE username the ticket confirms; no VM is
    involved, so no VM ACL is checked."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._lock = threading.Lock()

    def _path(self, user: str) -> Path:
        # ``user`` matched _USER: no slash, backslash or control byte, so it is
        # a single safe path component.
        return self._directory / f"{user}.json"

    def _load(self, user: str) -> dict[str, Any]:
        path = self._path(user)
        try:
            stat = path.lstat()
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise SignalError(503, "presets unavailable") from error
        if not path.is_file() or stat.st_uid not in (0, os.geteuid()) or \
                (stat.st_mode & 0o022) or stat.st_size > MAX_PRESETS_FILE_BYTES:
            raise SignalError(503, "presets unavailable")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise SignalError(503, "presets unavailable") from error
        stored = value.get("presets") if isinstance(value, dict) else None
        if not isinstance(stored, dict):
            raise SignalError(503, "presets unavailable")
        # Keep only well-formed entries, so a hand-edited file never breaks a
        # client; insertion order (a dict's) is the list order the client sees.
        clean: dict[str, Any] = {}
        for name, settings in stored.items():
            if isinstance(name, str) and _PRESET_NAME.fullmatch(name) and isinstance(settings, dict):
                clean[name] = settings
        return clean

    @staticmethod
    def _as_list(presets: dict[str, Any]) -> dict[str, Any]:
        return {"presets": [{"name": name, "settings": settings}
                            for name, settings in presets.items()]}

    def list(self, user: str) -> dict[str, Any]:
        with self._lock:
            return self._as_list(self._load(user))

    def save(self, user: str, name: Any, settings: Any) -> dict[str, Any]:
        if not isinstance(name, str) or not _PRESET_NAME.fullmatch(name):
            raise SignalError(400, "invalid preset name")
        if not isinstance(settings, dict):
            raise SignalError(400, "invalid preset")
        try:
            encoded = json.dumps(settings, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError) as error:
            raise SignalError(400, "invalid preset") from error
        if len(encoded.encode("utf-8")) > MAX_PRESET_BYTES:
            raise SignalError(413, "preset too large")
        with self._lock:
            presets = self._load(user)
            if name not in presets and len(presets) >= MAX_PRESETS:
                raise SignalError(409, "too many presets")
            presets[name] = settings
            self._store(user, presets)
            return self._as_list(presets)

    def delete(self, user: str, name: Any) -> dict[str, Any]:
        if not isinstance(name, str) or not _PRESET_NAME.fullmatch(name):
            raise SignalError(400, "invalid preset name")
        with self._lock:
            presets = self._load(user)
            presets.pop(name, None)
            self._store(user, presets)
            return self._as_list(presets)

    def _store(self, user: str, presets: dict[str, Any]) -> None:
        if not self._directory.is_dir() or self._directory.stat().st_uid not in (0, os.geteuid()):
            raise SignalError(503, "presets unavailable")
        body = json.dumps({"version": 1, "presets": presets},
                          separators=(",", ":"), ensure_ascii=False)
        if len(body.encode("utf-8")) > MAX_PRESETS_FILE_BYTES:
            raise SignalError(413, "preset too large")
        temporary = self._directory / f".{user}.{os.getpid()}.json.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
            os.replace(temporary, self._path(user))
        except OSError as error:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise SignalError(503, "presets unavailable") from error


class SignalConfig:
    def __init__(self, authority: PveAuthority, terminal: TerminalClient,
                 policy: VmPolicyStore, local_node: str | None,
                 container_policy: VmPolicyStore | None = None,
                 presets: PresetStore | None = None) -> None:
        self.authority = authority
        self.terminal = terminal
        self.policy = policy
        self.local_node = local_node
        self.container_policy = container_policy or policy
        self.presets = presets


def _read_line(connection: socket.socket) -> bytes:
    payload = bytearray()
    while len(payload) <= MAX_BODY_BYTES:
        block = connection.recv(min(65536, MAX_BODY_BYTES + 1 - len(payload)))
        if not block:
            break
        payload.extend(block)
        newline = payload.find(b"\n")
        if newline >= 0:
            return bytes(payload[:newline])
    raise SignalError(502, "console terminal error")


def _integer(value: Any, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise SignalError(400, "invalid request")
    return value


def handle_preset_request(config: SignalConfig, method: str,
                          match: re.Match[str], body: dict[str, Any]) -> dict[str, Any]:
    """Per-user console-settings presets (list/save/delete).  Authenticated by
    the PVE ticket only: the data belongs to the login, not to any VM."""
    node = match.group("node")
    if not _NODE.fullmatch(node):
        raise SignalError(400, "invalid request")
    if config.local_node is not None and node != config.local_node:
        raise SignalError(404, "not found")
    if config.presets is None:
        raise SignalError(404, "not found")
    if not isinstance(body, dict):
        raise SignalError(400, "invalid request")
    username = body.get("user")
    ticket = body.get("ticket")
    if not isinstance(username, str) or not isinstance(ticket, str):
        raise SignalError(401, "authentication failure")
    user = config.authority.authenticate(username, ticket)
    if method == "GET":
        return {"data": config.presets.list(user)}
    if method == "PUT":
        return {"data": config.presets.save(user, body.get("name"), body.get("settings"))}
    if method == "DELETE":
        return {"data": config.presets.delete(user, body.get("name"))}
    raise SignalError(405, "method not allowed")


def handle_request(config: SignalConfig, method: str, path: str,
                   body: dict[str, Any]) -> dict[str, Any]:
    """Pure request core, shared by the HTTP handler and the tests."""
    preset_match = _PRESET_ROUTE.fullmatch(path)
    if preset_match:
        return handle_preset_request(config, method, preset_match, body)
    match = _ROUTE.fullmatch(path)
    if not match:
        raise SignalError(404, "not found")
    node = match.group("node")
    if not _NODE.fullmatch(node) or not _VMID.fullmatch(match.group("vmid")):
        raise SignalError(400, "invalid request")
    if config.local_node is not None and node != config.local_node:
        raise SignalError(404, "not found")
    vmid = int(match.group("vmid"))
    action = match.group("action")
    # PVE's ACL path is /vms/<vmid> for both QEMU VMs and LXC containers, and
    # the terminal tells them apart from the node's own configs.  The kind only
    # selects where the per-guest codec policy lives.
    policy = config.container_policy if match.group("kind") == "lxc" else config.policy
    if not isinstance(body, dict):
        raise SignalError(400, "invalid request")
    username = body.get("user")
    ticket = body.get("ticket")
    if not isinstance(username, str) or not isinstance(ticket, str):
        raise SignalError(401, "authentication failure")

    if action == "qsm-direct-ice" and method == "GET":
        config.authority.authorize(username, ticket, vmid, "VM.Console")
        gateway = read_gateway()
        if gateway is None:
            raise SignalError(503, "gateway not enabled")
        return {"data": ice_credentials(gateway)}

    if action == "qsm-direct" and method == "POST":
        subject = config.authority.authorize(username, ticket, vmid, "VM.Console")
        sdp = body.get("sdp")
        if not isinstance(sdp, str) or not sdp.isascii() or not 1 <= len(sdp) <= MAX_BODY_BYTES:
            raise SignalError(400, "invalid request")
        width = _integer(body.get("width"), 64, 16384)
        height = _integer(body.get("height"), 64, 16384)
        fps = _integer(body.get("fps"), 10, 240)
        if width % 2 or height % 2:
            raise SignalError(400, "invalid request")
        result = config.terminal.create_transport(node, vmid, subject, sdp, width, height, fps)
        return {"data": {"type": result["type"], "sdp": result["sdp"]}}

    if action == "qsm-direct-files" and method == "POST":
        subject = config.authority.authorize(username, ticket, vmid, "VM.Console")
        try:
            config.authority.authorize(username, ticket, vmid, "VM.GuestAgent.FileRead")
        except SignalError as error:
            if error.status == 401:
                raise SignalError(403, "file access is not permitted") from error
            raise
        try:
            config.authority.authorize(username, ticket, vmid, "VM.GuestAgent.FileWrite")
            rights = "rw"
        except SignalError as error:
            if error.status != 401:
                raise
            rights = "r"
        token = body.get("token")
        if not isinstance(token, str) or not _FILE_TOKEN.fullmatch(token):
            raise SignalError(400, "invalid request")
        result = config.terminal.create_files(node, vmid, subject, rights, token)
        return {"data": {"socket": result["socket"], "rights": rights}}

    if action == "qsm-direct-settings" and method == "GET":
        config.authority.authorize(username, ticket, vmid, "VM.Console")
        return {"data": policy.read(vmid)}

    if action == "qsm-direct-settings" and method == "PUT":
        config.authority.authorize(username, ticket, vmid, "VM.Config.Options")
        codec = body.get("codec")
        encoder = body.get("encoder")
        if not isinstance(codec, str) or not isinstance(encoder, str):
            raise SignalError(400, "invalid request")
        # The legacy viewer sends JSON, so retain the numeric type and let
        # the policy store apply the same validation as the native API.
        return {"data": policy.write(vmid, codec, encoder, body.get("bitrate"))}

    raise SignalError(405, "method not allowed")


def websocket_accept(key: str) -> str | None:
    """The handshake's answer, None for a key that is not 16 bytes of base64."""
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            return None
    except ValueError:
        return None
    return base64.b64encode(hashlib.sha1((key + WEBSOCKET_GUID).encode("ascii")).digest()).decode("ascii")


def relay(client: socket.socket, peer: socket.socket) -> None:
    """Pass bytes both ways until either side ends.

    One thread, because an SSL socket must not be read and written at once. A TLS read can
    need the socket to be writable and a TLS write readable, so each says what it waits for.
    """
    # Echoes and acknowledgements are small and must not wait for a delayed ACK.
    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    client.setblocking(False)
    peer.setblocking(False)
    upward = downward = memoryview(b"")
    read_waits_for, write_waits_for = select.POLLIN, select.POLLOUT
    poller = select.poll()
    while True:
        moved = False
        if not upward:
            try:
                block = client.recv(RELAY_BYTES)
                if not block:
                    return
                upward = memoryview(block)
                moved = True
                read_waits_for = select.POLLIN
            except (ssl.SSLWantReadError, BlockingIOError):
                read_waits_for = select.POLLIN
            except ssl.SSLWantWriteError:
                read_waits_for = select.POLLOUT
            except OSError:
                return
        if upward:
            try:
                upward = upward[peer.send(upward):]
                moved = True
            except BlockingIOError:
                pass
            except OSError:
                return
        if not downward:
            try:
                block = peer.recv(RELAY_BYTES)
                if not block:
                    return
                downward = memoryview(block)
                moved = True
            except BlockingIOError:
                pass
            except OSError:
                return
        if downward:
            try:
                downward = downward[client.send(downward):]
                moved = True
                write_waits_for = select.POLLOUT
            except (ssl.SSLWantWriteError, BlockingIOError):
                write_waits_for = select.POLLOUT
            except ssl.SSLWantReadError:
                write_waits_for = select.POLLIN
            except OSError:
                return
        if moved:
            continue
        client_events = (0 if upward else read_waits_for) | (write_waits_for if downward else 0)
        poller.register(client, client_events)
        poller.register(peer, (select.POLLOUT if upward else 0) | (0 if downward else select.POLLIN))
        # A far end that has gone is reported whatever was asked for, and neither direction
        # has anywhere left to go.
        if any(events & (select.POLLHUP | select.POLLERR | select.POLLNVAL) for _descriptor, events in poller.poll()):
            return


class SignalHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "qsm-direct-signal"
    sys_version = ""
    # Also bounds what a client that connects and stays silent can hold.
    timeout = CONNECTION_TIMEOUT_SECONDS

    def setup(self) -> None:
        super().setup()
        # Here on this connection's own thread: on the accepting one a silent client
        # would keep everyone else out.
        self.connection.do_handshake()

    @property
    def _config(self) -> SignalConfig:
        return self.server.signal_config  # type: ignore[attr-defined]

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        # Reflect only a syntactically valid https origin; credentials are in
        # the body, so no Allow-Credentials is emitted.
        if re.fullmatch(r"https://[A-Za-z0-9.\-:\[\]]{1,255}", origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-QSM-User")
        self.send_header("Access-Control-Max-Age", "600")

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(encoded)

    def _read_body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length")
        if length is None:
            return {}
        try:
            size = int(length)
        except ValueError:
            raise SignalError(400, "invalid request")
        if size < 0 or size > MAX_BODY_BYTES:
            raise SignalError(413, "request too large")
        raw = self.rfile.read(size) if size else b""
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise SignalError(400, "invalid request") from error
        if not isinstance(value, dict):
            raise SignalError(400, "invalid request")
        return value

    def _dispatch(self, method: str) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            body = self._read_body()
            # Credentials travel in headers, never in the URL or the logged
            # body: Authorization: Bearer <PVE ticket>, X-QSM-User: <user>.
            authorization = self.headers.get("Authorization", "")
            if authorization.startswith("Bearer "):
                body["ticket"] = authorization[len("Bearer "):]
            user = self.headers.get("X-QSM-User")
            if user is not None:
                body["user"] = user
            response = handle_request(self._config, method, parsed.path, body)
            self._send(200, response)
        except SignalError as error:
            self._send(error.status, {"errors": error.code})
        except Exception:  # noqa: BLE001 - never leak an internal error to the client
            self._send(500, {"errors": "internal error"})

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _files_socket(self, token: str) -> None:
        """A browser connects to its file session. The token is the only credential a
        WebSocket can carry, and it came from an authorized request a moment ago."""
        self.close_connection = True
        accept = websocket_accept(self.headers.get("Sec-WebSocket-Key", ""))
        if (self.headers.get("Upgrade", "").lower() != "websocket" or accept is None or
                self.headers.get("Sec-WebSocket-Version") != "13"):
            self._send(400, {"errors": "invalid request"})
            return
        try:
            peer = self._config.terminal.attach_files(token)
        except SignalError as error:
            self._send(error.status, {"errors": error.code})
            return
        if peer is None:
            self._send(404, {"errors": "not found"})
            return
        with peer:
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept)
            self.end_headers()
            relay(self.connection, peer)

    def do_GET(self) -> None:  # noqa: N802
        match = _FILES_SOCKET.fullmatch(urllib.parse.urlsplit(self.path).path)
        if match:
            self._files_socket(match.group("token"))
            return
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def log_message(self, *_args: Any) -> None:
        # The default handler writes client requests (paths, query strings) to
        # stderr; those can carry a ticket. Stay silent; failures are logged
        # with fixed labels by the dispatch path instead.
        return


class SignalServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: SignalConfig,
                 ssl_context: ssl.SSLContext) -> None:
        self.address_family = socket.AF_INET6 if ':' in address[0] else socket.AF_INET
        super().__init__(address, SignalHandler)
        self.signal_config = config
        self.socket = ssl_context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that speaks no TLS or goes away is ordinary, and nothing it sent is logged.
        if not isinstance(sys.exc_info()[1], OSError):
            print("qsm-direct-signal: a request failed", file=sys.stderr, flush=True)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def _build_ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=str(cert), keyfile=str(key))
    return context


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--listen", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--cert", type=Path, default=None)
    parser.add_argument("--key", type=Path, default=None)
    parser.add_argument("--ca", type=Path, default=Path("/etc/pve/pve-root-ca.pem"))
    parser.add_argument("--pve-url", default="https://127.0.0.1:8006")
    parser.add_argument("--terminal-socket", type=Path,
                        default=Path("/run/qsm-pve-direct-terminal/pve-webrtc.sock"))
    parser.add_argument("--instance-directory", type=Path,
                        default=Path("/etc/qsm-pve-direct/instances.d"))
    parser.add_argument("--container-instance-directory", type=Path,
                        default=Path("/etc/qsm-pve-direct/containers.d"))
    # Node-local, beside the per-guest policy stores; offered on any device
    # that reaches this node's consoles.
    parser.add_argument("--preset-directory", type=Path,
                        default=Path("/etc/qsm-pve-direct/presets.d"))
    parser.add_argument("--local-node", default=None)
    arguments = parser.parse_args(argv)
    try:
        saved = read_endpoint(arguments.config)
        endpoint = SignalEndpoint(arguments.listen if arguments.listen is not None else saved.listen,
                                  arguments.port if arguments.port is not None else saved.port,
                                  saved.public_url)
    except (OSError, ValueError) as error:
        parser.error(str(error))

    # Serve the SAME TLS certificate pveproxy serves so the :8007 signalling
    # origin is valid by whatever name reaches :8006.  pveproxy prefers the
    # custom/ACME pveproxy-ssl.pem when present, else the self-signed
    # pve-ssl.pem; mirror that unless an explicit --cert/--key was given.  A
    # self-signed cert only lists the node name and IPs in its SAN, so reaching
    # the GUI by domain name left the browser unable to POST its offer to :8007.
    cert = arguments.cert
    key = arguments.key
    if cert is None or key is None:
        custom_cert = Path("/etc/pve/local/pveproxy-ssl.pem")
        custom_key = Path("/etc/pve/local/pveproxy-ssl.key")
        use_custom = custom_cert.exists() and custom_key.exists()
        if cert is None:
            cert = custom_cert if use_custom else Path("/etc/pve/local/pve-ssl.pem")
        if key is None:
            key = custom_key if use_custom else Path("/etc/pve/local/pve-ssl.key")

    # Best-effort: the directory usually exists (package/setup); create it so a
    # fresh node serves presets.  A failure here is non-fatal — the store
    # answers 503 until the directory is present.
    try:
        arguments.preset_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        pass

    config = SignalConfig(
        authority=PveAuthority(arguments.pve_url, arguments.ca),
        terminal=TerminalClient(arguments.terminal_socket),
        policy=VmPolicyStore(arguments.instance_directory),
        local_node=arguments.local_node,
        container_policy=ContainerPolicyStore(arguments.container_instance_directory),
        presets=PresetStore(arguments.preset_directory),
    )
    context = _build_ssl_context(cert, key)
    server = SignalServer((endpoint.listen, endpoint.port), config, context)
    print(f"QSM_DIRECT_SIGNAL_READY listen={endpoint.listen}:{endpoint.port}",
          file=sys.stderr, flush=True)
    threading.current_thread().name = "qsm-direct-signal"
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
