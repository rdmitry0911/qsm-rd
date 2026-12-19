#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Build the browser-only QSM direct transport for Proxmox VE 9 / Debian 13.
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
PACKAGE_DIR="$ROOT_DIR/packaging/debian"
WORK_ROOT="${QSM_DIRECT_DEB_WORK_ROOT:-$ROOT_DIR/.packaging-build/qsm-pve-direct}"
OUTPUT_DIR="${QSM_DIRECT_DEB_OUTPUT_DIR:-$ROOT_DIR/dist}"
BUILD_JOBS="${QSM_DIRECT_DEB_JOBS:-4}"

die() { echo "qsm-pve-direct Debian package: $*" >&2; exit 1; }
require_file() { [[ -f "$1" ]] || die "missing required file: $1"; }

[[ "$(dpkg --print-architecture)" == amd64 ]] || die "amd64 is required"
[[ "$BUILD_JOBS" =~ ^[1-9][0-9]*$ ]] || die "QSM_DIRECT_DEB_JOBS must be positive"
if [[ "${QSM_DIRECT_DEB_ALLOW_NONTRIXIE:-0}" != 1 ]]; then
    source /etc/os-release
    [[ "${VERSION_CODENAME:-}" == trixie ]] || die "build in Debian 13/Trixie or use the clean-chroot driver"
fi
for command in cmake ninja dpkg dpkg-deb install find sed tar sha256sum strings pkg-config readelf; do
    command -v "$command" >/dev/null 2>&1 || die "missing command: $command"
done
pkg-config --exists libavcodec libavutil libswscale || \
    die "PVE 9 direct package requires libavcodec-dev, libavutil-dev, and libswscale-dev"
for required in \
    "$ROOT_DIR/CMakeLists.txt" \
    "$ROOT_DIR/tools/qsm_direct_media_worker.cpp" \
    "$ROOT_DIR/extensions/browser_bridge/qsm_browser_bridge.py" \
    "$ROOT_DIR/extensions/browser_bridge/qsm_transport_feedback.py" \
    "$ROOT_DIR/extensions/browser_bridge/qsm_file_peer.py" \
    "$ROOT_DIR/extensions/direct_guest/__init__.py" \
    "$ROOT_DIR/extensions/direct_guest/qsm_guest_channel.py" \
    "$ROOT_DIR/extensions/direct_guest/qsm_desktop_metadata.py" \
    "$ROOT_DIR/extensions/direct_terminal/qsm_direct_encoder_probe.py" \
    "$ROOT_DIR/extensions/direct_terminal/qsm_direct_terminal.py" \
    "$ROOT_DIR/extensions/direct_terminal/qsm_shared_migration.py" \
    "$ROOT_DIR/extensions/direct_terminal/qsm_file_session.py" \
    "$ROOT_DIR/extensions/direct_terminal/qsm_console_input.py" \
    "$PACKAGE_DIR/qsm-pve-direct-migrate" \
    "$ROOT_DIR/extensions/signal/qsm_direct_signal.py" \
    "$ROOT_DIR/extensions/signal/qsm_direct_endpoint.py" \
    "$ROOT_DIR/extensions/signal/qsm_gateway.py" \
    "$ROOT_DIR/extensions/signal/qsm_direct_endpoint_cli.py" \
    "$PACKAGE_DIR/qsm-pve-direct-endpoint" \
    "$PACKAGE_DIR/qsm-pve-direct-signal" \
    "$PACKAGE_DIR/qsm-pve-direct-signal.service" \
    "$ROOT_DIR/integration/proxmox/pve9/direct_ui/qsm-direct-console.js" \
    "$PACKAGE_DIR/qsm-pve-direct-terminal" \
    "$PACKAGE_DIR/qsm-pve-direct-terminal.service" \
    "$PACKAGE_DIR/qsm-pve-direct-ui" \
    "$PACKAGE_DIR/qsm-pve-direct-overlay.json" \
    "$PACKAGE_DIR/qsm-pve-direct-preinst" \
    "$PACKAGE_DIR/qsm-pve-direct-postinst" \
    "$PACKAGE_DIR/qsm-pve-direct-prerm" \
    "$PACKAGE_DIR/README.qsm-pve-direct" \
    "$ROOT_DIR/packaging/webrtc-viewer/index.html.tpl"; do
    require_file "$required"
done

project_version="$(sed -n 's/^project(qsm_direct VERSION \([^ ]*\).*/\1/p' "$ROOT_DIR/CMakeLists.txt" | head -n1)"
[[ -n "$project_version" ]] || die "could not determine project version"
git_build_number="$(git -C "$ROOT_DIR" rev-list --count HEAD 2>/dev/null || printf 0)"
package_version="${QSM_DIRECT_DEB_VERSION:-${project_version}+git${git_build_number}.direct}"
dpkg --validate-version "$package_version" >/dev/null 2>&1 || die "invalid Debian version"

mkdir -p "$WORK_ROOT" "$OUTPUT_DIR"
build_root="$(mktemp -d "$WORK_ROOT/build.XXXXXX")"
stage_root="$(mktemp -d "$WORK_ROOT/stage.XXXXXX")"
trap 'status=$?; if [[ $status -ne 0 ]]; then echo "qsm-pve-direct build retained: $build_root $stage_root" >&2; fi; exit $status' EXIT
cmake -S "$ROOT_DIR" -B "$build_root/cmake" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DQMDP_BUILD_QT_CLIENT=OFF -DQMDP_BUILD_DBUS=ON \
    -DQMDP_BUILD_TOOLS=ON -DBUILD_TESTING=OFF
cmake --build "$build_root/cmake" --target qsm-direct-media-worker --parallel "$BUILD_JOBS"
worker="$build_root/cmake/qsm-direct-media-worker"
[[ -x "$worker" ]] || die "direct media worker was not built"

# This package targets the PVE 9 / Debian 13 FFmpeg ABI.  A worker built on an
# arbitrary workstation may link to an older libavcodec and pass dpkg-deb, but
# then fails only when a user opens a console.  Check the actual ELF payload
# before staging it, so an incorrectly bypassed host build cannot be released.
for library in libavcodec.so.61 libavutil.so.59 libswscale.so.8; do
    readelf --dynamic "$worker" | grep -Fq "Shared library: [$library]" || \
        die "worker is not linked to the PVE 9 FFmpeg ABI ($library)"
done

package_name=qsm-pve-direct
package_root="$stage_root/usr/lib/$package_name"
install -d "$package_root/bin" "$package_root/browser_bridge" "$package_root/direct_terminal" "$package_root/direct_guest" \
    "$package_root/signal_service" \
    "$stage_root/usr/bin" "$stage_root/usr/sbin" "$stage_root/usr/share/doc/$package_name" \
    "$stage_root/usr/share/pve-manager/js" \
    "$stage_root/usr/share/pve-ui-overlays/overlays.d" "$stage_root/usr/share/pve-ui-overlays/manifest.d" \
    "$stage_root/usr/lib/systemd/system" \
    "$stage_root/DEBIAN"
install -m 0755 "$worker" "$package_root/bin/qsm-direct-media-worker"
install -m 0644 "$ROOT_DIR/extensions/browser_bridge/__init__.py" "$package_root/browser_bridge/__init__.py"
install -m 0644 "$ROOT_DIR/extensions/browser_bridge/qsm_browser_bridge.py" "$package_root/browser_bridge/qsm_browser_bridge.py"
install -m 0644 "$ROOT_DIR/extensions/browser_bridge/qsm_lossless_ui.py" "$package_root/browser_bridge/qsm_lossless_ui.py"
install -m 0644 "$ROOT_DIR/extensions/browser_bridge/qsm_transport_feedback.py" "$package_root/browser_bridge/qsm_transport_feedback.py"
install -m 0755 "$ROOT_DIR/extensions/browser_bridge/qsm_file_peer.py" "$package_root/browser_bridge/qsm_file_peer.py"
install -m 0644 "$ROOT_DIR/extensions/signal/qsm_gateway.py" "$package_root/browser_bridge/qsm_gateway.py"
install -m 0644 "$ROOT_DIR/extensions/signal/qsm_gateway.py" "$package_root/signal_service/qsm_gateway.py"
install -m 0644 "$ROOT_DIR/extensions/direct_guest/__init__.py" "$package_root/direct_guest/__init__.py"
install -m 0644 "$ROOT_DIR/extensions/direct_guest/qsm_guest_channel.py" "$package_root/direct_guest/qsm_guest_channel.py"
install -m 0644 "$ROOT_DIR/extensions/direct_guest/qsm_desktop_metadata.py" "$package_root/direct_guest/qsm_desktop_metadata.py"
install -m 0644 "$ROOT_DIR/extensions/direct_guest/qsm_desktop_priority.py" "$package_root/direct_guest/qsm_desktop_priority.py"
install -m 0644 "$ROOT_DIR/extensions/direct_terminal/qsm_direct_encoder_probe.py" "$package_root/direct_terminal/qsm_direct_encoder_probe.py"
install -m 0644 "$ROOT_DIR/extensions/direct_terminal/qsm_shared_migration.py" "$package_root/direct_terminal/qsm_shared_migration.py"
install -m 0644 "$ROOT_DIR/extensions/direct_terminal/qsm_file_session.py" "$package_root/direct_terminal/qsm_file_session.py"
install -m 0644 "$ROOT_DIR/extensions/direct_terminal/qsm_console_input.py" "$package_root/direct_terminal/qsm_console_input.py"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-migrate" "$stage_root/usr/sbin/qsm-pve-direct-migrate"
install -m 0755 "$ROOT_DIR/extensions/direct_terminal/qsm_direct_terminal.py" "$package_root/direct_terminal/qsm_direct_terminal.py"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-terminal" "$stage_root/usr/bin/qsm-pve-direct-terminal"
install -m 0644 "$PACKAGE_DIR/qsm-pve-direct-terminal.service" \
    "$stage_root/usr/lib/systemd/system/qsm-pve-direct-terminal.service"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-ui" "$stage_root/usr/sbin/qsm-pve-direct-ui"
install -m 0644 "$PACKAGE_DIR/README.qsm-pve-direct" "$stage_root/usr/share/doc/$package_name/README.Debian"

# Signalling is a node-local HTTPS service authorised by PVE's own
# /access/ticket endpoint.  Nothing is loaded into pveproxy/pvedaemon, so the
# package needs no PVE ABI allow-list, launcher, or daemon drop-in.
install -m 0644 "$ROOT_DIR/extensions/signal/__init__.py" "$package_root/signal_service/__init__.py"
install -m 0644 "$ROOT_DIR/extensions/signal/qsm_direct_signal.py" \
    "$package_root/signal_service/qsm_direct_signal.py"
install -m 0644 "$ROOT_DIR/extensions/signal/qsm_direct_endpoint.py" \
    "$package_root/signal_service/qsm_direct_endpoint.py"
install -m 0644 "$ROOT_DIR/extensions/signal/qsm_direct_endpoint_cli.py" \
    "$package_root/signal_service/qsm_direct_endpoint_cli.py"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-endpoint" \
    "$stage_root/usr/sbin/qsm-pve-direct-endpoint"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-signal" "$stage_root/usr/bin/qsm-pve-direct-signal"
install -m 0644 "$PACKAGE_DIR/qsm-pve-direct-signal.service" \
    "$stage_root/usr/lib/systemd/system/qsm-pve-direct-signal.service"
# Pick up a renewed TLS certificate: restart the signalling service when the
# cert it serves on :8007 changes on disk (it loads the cert only at start).
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-cert-reload" \
    "$package_root/bin/qsm-direct-cert-reload"
install -m 0644 "$PACKAGE_DIR/qsm-pve-direct-cert-reload.service" \
    "$stage_root/usr/lib/systemd/system/qsm-pve-direct-cert-reload.service"
install -m 0644 "$PACKAGE_DIR/qsm-pve-direct-cert-reload.timer" \
    "$stage_root/usr/lib/systemd/system/qsm-pve-direct-cert-reload.timer"

# The WebRTC console viewer page pveproxy serves for '?console=kvm&webrtc=1'
# when pve-manager has native WebRTC console support (its VMs attach through
# qemu-server's webrtcproxy, which hands the display to the terminal service
# on /run/webrtc-console/offer.sock).  It runs the same browser client.
install -d "$stage_root/usr/share/pve-webrtc-console"
install -m 0644 "$ROOT_DIR/packaging/webrtc-viewer/index.html.tpl" \
    "$stage_root/usr/share/pve-webrtc-console/index.html.tpl"
install -m 0644 "$ROOT_DIR/integration/proxmox/pve9/direct_ui/qsm-direct-console.js" \
    "$stage_root/usr/share/pve-webrtc-console/qsm-direct-console.js"

# The PVE page itself is managed by pve-ui-overlays (a dependency shared with
# other PVE UI add-ons): this package ships the console script, an overlay
# descriptor and its own allow-list rows for pve-manager templates.
install -m 0644 "$ROOT_DIR/integration/proxmox/pve9/direct_ui/qsm-direct-console.js" \
    "$stage_root/usr/share/pve-manager/js/qsm-pve-direct-console.js"
install -m 0644 "$PACKAGE_DIR/qsm-pve-direct-overlay.json" \
    "$stage_root/usr/share/pve-ui-overlays/overlays.d/qsm-pve-direct.json"
install -m 0644 "$ROOT_DIR/integration/proxmox/pve9/direct_ui/pve-manager-index-template.sha256" \
    "$stage_root/usr/share/pve-ui-overlays/manifest.d/qsm-pve-direct.sha256"
# The console's own keyboard as v-aux takes it (docs/PANEL_CONSOLE.md).
install -d "$stage_root/usr/share/$package_name"
install -m 0644 "$PACKAGE_DIR/v-aux-console.keymap" "$stage_root/usr/share/$package_name/v-aux-console.keymap"
install -m 0644 "$ROOT_DIR/docs/PANEL_CONSOLE.md" "$stage_root/usr/share/doc/$package_name/PANEL_CONSOLE.md"

cat > "$stage_root/DEBIAN/control" <<EOF
Package: $package_name
Version: $package_version
Section: net
Priority: optional
Architecture: amd64
Maintainer: Dmitry R <rdmitry0911@gmail.com>
Depends: libc6 (>= 2.38), libopus0 (>= 1.3), zlib1g, libstdc++6 (>= 13), libsystemd0, libavcodec61, libavutil59, libswscale8, libwayland-client0, libxkbcommon0, dbus, ffmpeg, mesa-va-drivers | va-driver, python3, python3-aiortc, python3-av, pve-manager, qemu-server, pve-ui-overlays (>= 0.1.0)
Description: WebRTC graphical console for Proxmox VE 9 (media worker and service)
 qsm-pve-direct streams the display of a VM (QEMU D-Bus display) or of an LXC
 container console to the browser over WebRTC, hardware-encoded (NVENC,
 VA-API, QSV; libx264 fallback), authorised by PVE's VM.Console permission.
 It serves VMs of a stock PVE 9 through its own Console entry, and provides
 the WebRTC console service and viewer page for PVE with native WebRTC
 console support (qemu-server webrtcproxy).  LXC container consoles:
 qsm-pve-direct-lxc.
EOF
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-preinst" "$stage_root/DEBIAN/preinst"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-postinst" "$stage_root/DEBIAN/postinst"
install -m 0755 "$PACKAGE_DIR/qsm-pve-direct-prerm" "$stage_root/DEBIAN/prerm"
printf '%s\n' '#!/bin/sh' 'set -e' 'systemctl daemon-reload >/dev/null 2>&1 || true' > "$stage_root/DEBIAN/postrm"
chmod 0755 "$stage_root/DEBIAN/postrm"

# A direct build must be semantically independent as well as dependency-free.
# This catches accidental staging of compatibility transport code or old UI
# names before a host ever sees the archive.
legacy_transport_pattern="$(printf '\163\165\156\163\150\151\156\145')|$(printf '\155\157\157\156\154\151\147\150\164')"
if find "$stage_root" -type f -print0 | xargs -0 -r grep -I -n -E "$legacy_transport_pattern"; then
    die "direct package staging unexpectedly contains a compatibility transport reference"
fi
(
    cd "$stage_root"
    find usr -type f -print0 | sort -z | xargs -0 -r md5sum
) > "$stage_root/DEBIAN/md5sums"
artifact="$OUTPUT_DIR/${package_name}_${package_version}_amd64.deb"
dpkg-deb --root-owner-group --build "$stage_root" "$artifact"
dpkg-deb -I "$artifact" >/dev/null
echo "QSM_DIRECT_DEB_BUILD_OK artifact=$artifact"
