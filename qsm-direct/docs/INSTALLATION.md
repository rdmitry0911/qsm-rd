# Installing QSM Direct on Proxmox VE 9

Install `qsm-pve-direct` only on the PVE node. An operator needs only a modern browser with WebRTC H.264/Opus support. No client application is installed, and nothing is patched inside pveproxy or pvedaemon. For a browser on a TV, see [TV browsers](TV_BROWSERS.md).

```bash
apt install ./qsm-pve-direct_*.deb
systemctl enable --now qsm-pve-direct-terminal.service qsm-pve-direct-signal.service
systemctl status qsm-pve-direct-signal.service
```

Authorisation and signalling run in a standalone node-local HTTPS service (`qsm-pve-direct-signal`, TCP 8007, using the node certificate) that relays the browser's ticket to PVE's own `/access/ticket`; pveproxy and pvedaemon are never modified. The package does add one small PVE UI script to `index.html.tpl` through the shared `pve-ui-overlays` package (a dependency that owns the template's single diversion and renders every registered overlay, so add-ons coexist in any install order), only for the `pve-manager` versions (and template checksums) in the allow-list; on removal or an unknown version the stock template is restored, and VMs then show the ordinary noVNC console until a package update adds that version (`pve-ui-overlays status`). Open TCP 8007 to operator networks in the host firewall, and reach PVE by a host name the node certificate is valid for so the cross-origin signalling fetch is not blocked.

As `root@pam` (the setting edits the VM's `args:` line, which Proxmox reserves for root), open **Hardware → Display → Advanced** and enable **QSM Display1**. Then **stop and start the VM**: the new display devices exist only after QEMU is relaunched, and a reboot from inside the guest is not enough.

- **VirGL GPU (GL):** QSM creates a private `virtio-vga-gl` and GL D-Bus display. VNC is not used with that GL backend.
- **CPU — Standard VGA, VirtIO or VMware (no GL):** the selected PVE `std`, non-GL `virtio` or `vmware` adapter remains in place and QSM adds a non-GL D-Bus display. No GPU or render node is required; stock VNC may run in parallel.
Sound and microphone: **Hardware → Add → Audio Device**, backend **QSM Console** (offered on a VM with QSM Display1). Its output plays in the console (which starts muted; the speaker button turns the sound on), and the microphone button sends the browser's microphone to the guest. Stop and start the VM afterwards.

A VM whose sound card is not QEMU's (a guest sound channel beside QEMU, such as v-aux's sound device) gives the console its sound through a root-owned setting in `/etc/qsm-pve-direct/instances.d/<VMID>.conf`; the console then no longer encodes Display1's audio for that VM:

```
QSM_DIRECT_SOUND_SOURCE=socket:/run/qdev-host/104-snd0/audio.sock
```

`socket:PATH` is a UNIX stream that the channel listens on: raw 48 kHz stereo s16le both ways, no header (the guest's sound in, the console's microphone out), the protocol of a container session's `audio.sock`; the terminal reconnects every 2 s while it is missing. `pulse:SERVER#SOURCE` records a PulseAudio source instead (for example a null sink's monitor, `pulse:unix:/run/qsm-pve-direct/104/sound/native#qsm-104.monitor`) through `libpulse-simple`; the microphone then stays on Display1. `display`, the default, is QEMU's own audio. Close all viewers for that VM and reconnect to apply it. On Vilnius VM 104 (macOS 26) QEMU's `usb-audio` stopped passing any sound after one or two minutes while the guest kept playing, and between stops about 0.8 % of the samples were lost (2026-12-25).

Encoder settings are stored per VM in `/etc/qsm-pve-direct/instances.d/<VMID>.conf`, mode `0600`. The default codec policy is `auto`: when the browser's offer contains H.265 and the node has a working `hevc_nvenc`, `hevc_qsv` or `hevc_vaapi`, QSM negotiates HEVC (answering with the browser's own payload type and profile/tier/level); otherwise it uses the H.264 path (NVENC, QSV, VA-API, then `libx264`). `QSM_DIRECT_CODEC=hevc` forces HEVC and requires a hardware encoder; it never silently uses a CPU encoder or emits an H.264 stream labelled as HEVC. HEVC is qualified against Chrome on Apple silicon with `hevc_nvenc`.

For bidirectional clipboard in a Linux guest, install the matching `qsm-desktop-agent_*.deb`, then configure the desktop user once:

```bash
apt install ./qsm-desktop-agent_*.deb
qsm-desktop-agent-setup USER
```

QEMU Guest Agent remains useful for standard PVE operations, but it does not replace the desktop-session companion: it cannot access a graphical session's clipboard.

## LXC containers

Install `qsm-pve-direct-lxc` next to `qsm-pve-direct`, then prepare a Debian/Ubuntu container that has a KDE Plasma desktop:

```bash
apt install ./qsm-pve-direct-lxc_*.deb
qsm-pve-direct-lxc enable <vmid>
pct exec <vmid> -- passwd qsm
```

`enable` passes the host GPU through, installs NVIDIA userspace matching the host driver and the container package `qsm-console-guest` (login screen per console, a session agent for clipboard and sound). Video, input, resizing, clipboard, sound and microphone work as for a VM. Details: `packaging/debian/README.qsm-pve-direct`.
