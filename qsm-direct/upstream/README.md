# Upstream submission to Proxmox VE

Proxmox takes no pull requests: patches go to `pve-devel@lists.proxmox.com`
with `git send-email`, and every contributor signs a CLA first
([developer documentation](https://pve.proxmox.com/wiki/Developer_Documentation)).

## Current status (2026-12-19)

[Stock4.14~exp252](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261219-stock4.14-exp252)
publishes the lossy-path input fix (aiortc 1.11 SCTP), one resize per drag, the
physical-screen and panel display profiles with the console's own input devices,
guest pointer images up to 128 pixels, the OVMF PS/2 fix, the full-desktop frame
rate fix, sound for the external Display1 profile and direct V4L2 encoders.
[Release notes](release-stock4.14-exp252-2026-12-19.txt) and
[forum update](forum-stock4.14-exp252-update-2026-12-19.txt).
Guest packages do not need an update for these changes.

## Previous publication (2026-11-18)

[Stock4.14~exp242](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261118-stock4.14-exp242)
publishes the external Display1 profile for qdev-host devices, input and gateway
fixes since exp233, the first-EHCI keyboard placement, and VA-API driver/fallback
diagnostics. [Release notes](release-stock4.14-exp242-2026-11-18.txt) and
[forum update](forum-stock4.14-exp242-update-2026-11-18.txt).
Guest packages do not need an update for these changes.

## Previous publication (2026-11-08, evening)

[Stock4.14~exp233](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261108-stock4.14-exp233)
is the current signed APT preview. On top of exp231 (PVE page entry through
[pve-ui-overlays](https://github.com/rdmitry0911/pve-ui-overlays), routes on the TCP 8006
gateway) it accepts the out-of-process VirGL GPU of [qdev-host](https://github.com/rdmitry0911/qdev-host)
0.5.0, which the repository serves too. [Release notes](release-stock4.14-exp233-2026-11-08.md).
The [forum text](forum-stock4.14-exp233-update-2026-11-08.txt) for topic 187042 replaces the
unposted exp231 text; the texts for new topics about qdev-host and pve-ui-overlays are in those
projects. The pve-devel thread, Bugzilla and the Debian reports have not been updated for it.

## Status on 2026-11-08 (exp231)

[Stock4.14~exp231](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261108-stock4.14-exp231)
is the current signed APT preview. The PVE page entry goes through the shared
[pve-ui-overlays](https://github.com/rdmitry0911/pve-ui-overlays) package, which the
repository now serves together with [qdev-host](https://github.com/rdmitry0911/qdev-host),
and the TCP 8006 gateway carries other node services under a path. Its
[release notes](release-stock4.14-exp231-2026-11-08.md) give the checks and limits.
The [forum text](forum-stock4.14-exp231-update-2026-11-08.txt) is for topic 187042;
the texts for new topics about qdev-host and pve-ui-overlays are in those projects.
The pve-devel thread, Bugzilla and the Debian reports have not been updated for it.

## Status on 2026-11-07

[Stock4.14~exp223](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261107-stock4.14-exp223)
is the current signed APT preview. It adds a two-pane file manager to the console,
over a WebSocket on the signalling path, so a gateway node still needs only TCP 8006.
Its [release notes](release-stock4.14-exp223-2026-11-07.md) give the measurements and
limits. The [forum text](forum-stock4.14-exp223-update-2026-11-07.txt) is for topic
187042. The pve-devel thread, Bugzilla and the Debian reports have not been updated
for it.

## Status on 2026-11-06

[Stock4.14~exp216](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261106-stock4.14-exp216)
is the current signed APT preview, with the exact UI layer on by default. Its
[release notes](release-stock4.14-exp216-2026-11-06.md) give the measurements and
limits, including the RDP comparison, which used FreeRDP and not mstsc. The
[forum text](forum-stock4.14-exp216-update-2026-11-06.txt) is for topic 187042.
The pve-devel thread, Bugzilla and the Debian reports have not been updated for it.
The native shared per-VM D-Bus/API/UI proposal remains pending review.

## Status on 2026-10-27

The separate [experimental exact UI source1 release](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261027-exact-ui-exp6-source1)
adds opt-in lossless pixel tiles above the existing video. It includes the
complete worker integration, signed matching debs and the recorded overlapping
text/video qualification. Normal signed APT remains stock4.13. Runtime/build
source files in the corrected public archive match the tested exp6 build;
the initial experimental source tag is retained and explicitly superseded.

The [October 27 discussion and deployment record](discussion-status-2026-10-27.md)
covers the additional native/standalone node rollout, published pve-devel
follow-up and correction (Alexandre copied), Bugzilla comments #3/#4, the
Debian ITP/RFS status delivery and a forum draft awaiting account access.
No new external review response was present before these follow-ups.
The native shared per-VM D-Bus/API/UI proposal remains pending review.

The prototype is off by default in the package and does not replace the
frozen Debian contrib review source. Large-window refinement, video/tile
presentation and missing VM/codec coverage are documented; no RDP-equivalence
claim is made. The [stable input/capture update](discussion-status-2026-10-25.md)
and earlier shared-base submission material remain available below.

## Debian contrib procedure (2026-10-20)

[ITP #1151422](https://bugs.debian.org/1151422) and
[RFS #1151425](https://bugs.debian.org/1151425) are registered. Project sponsor:
[Takt](https://taktcycles.com/). The conventional Debian source package and
[source review release](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-debian-contrib-20261020-review2)
are available, with clean Debian 13/unstable builds, Lintian and autopkgtest.
See [procedure status](debian-contrib-status-2026-10-20.md) and
[validation](review-debian-contrib-2026-10-20/qualification.txt).
Takt's project sponsorship is distinct from Debian Developer upload sponsorship.

## Shared-base status (2026-10-15)

QSM now consumes Alexandre Derumier's shared per-VM D-Bus foundation.
qemu-server owns the bus; WebRTC, encoding and guest companion support
remain in the separate QSM package. Native browser signalling and codec
settings use PVE's API on port 8006.

The review-ready series are:

1. [Common qemu-server foundation](patches/shared-qemu-server/0000-cover-letter.patch)
   — six patches, including Alexandre's original patch with his authorship.
2. [WebRTC qemu-server API](patches/webrtc-qemu-server/0000-cover-letter.patch)
   — two patches above the common foundation; patch 0002 uses shared-guest-common.
3. [pve-manager UI](patches/shared-pve-manager/0000-cover-letter.patch)
   — three patches for native configuration and Console integration.
4. [Optional Venus compatibility](patches/optional-venus/0000-cover-letter.patch)
   — Markus Frank's adapted patch and a configuration test; not required.
5. [Common guest WebRTC transport](patches/shared-guest-common/0000-cover-letter.patch)
   — shared local service IPC, needed before WebRTC qemu-server patch 0002.
6. [LXC WebRTC API on 6.1.14](patches/webrtc-pve-container-6.1.14/0000-cover-letter.patch)
   — the API and local package version on the newer container baseline.

[Published preview and deb packages](https://github.com/rdmitry0911/qsm-rd/releases/tag/v0.4.0-qsm-direct-20261015-shared9)
include the installation order, hashes and source/review archives.

[Installation, protocol and validation](shared-platform-review-2026-10-14.txt)
records source revisions, dependencies, migration commands and verified
limitations. [Review evidence](review-shared-platform-2026-10-14/) contains
build/test logs and the known laboratory display fixture.
[Follow-up draft](pve-devel-shared-platform-followup.eml) is kept locally.
The shared9 announcement was sent to pve-devel on October 15; the local draft
has since been edited and is not an exact copy of that archived message.

The current consumer package is `0.4.0+shared9`. It includes the Firefox
mDNS/ICE fix and clickable Reconnect after the initial shared3 lab build.
[Firefox verification](review-firefox-2026-10-14/README.txt) records the
reproduction and native HTTP/browser checks. shared7 adds LXC menu retries
and a connection-check link after a network or TLS failure; see the
[LXC menu verification](review-lxc105-menu-2026-10-14/README.txt).
QSM consumer patches are in [qsm-shared-consumer/](patches/qsm-shared-consumer/).

The native LXC follow-up routes availability, offers, status and media
settings through the existing PVE HTTPS origin, just like VM consoles.
Apply [shared-guest-common](patches/shared-guest-common/0000-cover-letter.patch)
before WebRTC qemu-server patch 0002 and
[webrtc-pve-container](patches/webrtc-pve-container/0000-cover-letter.patch).
The [installed-package verification](review-native-lxc-2026-10-15/README.txt)
records Firefox video/settings for CT105 and VM103/Reconnect with the
8007 service stopped. VM104 retains its legacy configuration and the
compatibility service; no guest was restarted for this follow-up.

The [earlier readiness audit](shared-base-audit-2026-10-14.txt) records the
state before this implementation. The original p2p patch directories below
are historical and should not be submitted as the shared-base revision.

## Order

1. **CLA** -- sign the
   [Proxmox Individual CLA](https://www.proxmox.com/images/download/pve/agreements/Proxmox-Individual-CLA.pdf)
   (Harmony-based) and mail it to `office@proxmox.com`.
2. **Feature request** -- file
   [`bugzilla-feature-request.txt`](bugzilla-feature-request.txt) at
   <https://bugzilla.proxmox.com> (product *pve*, component *Qemu*).  Filed as
   [bug #8106](https://bugzilla.proxmox.com/show_bug.cgi?id=8106); the RFC
   and both cover letters reference it.
3. **RFC** -- send [`pve-devel-rfc.eml`](pve-devel-rfc.eml) (from/subject
   headers included) and wait for the maintainers' answer on the design:

       git send-email --to=pve-devel@lists.proxmox.com upstream/pve-devel-rfc.eml

   (one-time setup: <https://git-send-email.io/>; sender
   `Dmitry R <rdmitry0911@gmail.com>`).
   Sent on 2026-10-01.  Follow-up: [`pve-devel-rfc-followup.eml`](pve-devel-rfc-followup.eml)
   answers the RFC thread with Alexandre Derumier in Cc and proposes one
   shared D-Bus display base with his RDP/Kyber series (an earlier RFC on
   the same foundation).  Reply to the RFC in Gmail and add the Cc, or:

       git send-email upstream/pve-devel-rfc-followup.eml

   [`kyber-nvidia/`](kyber-nvidia/) holds the patch the follow-up offers
   for his kyber-qemu-server: `--dmabuf-readback` (EGL import +
   glReadPixels, any encoder) so a virtio-gl guest streams on NVIDIA,
   where his VAAPI zero-copy path cannot; tested on an RTX 3080.

4. **Original patch series** -- preserved in [`patches/`](patches/), one
   directory per Proxmox repository, generated with `git format-patch -s`
   for the initial RFC; `0000-cover-letter.patch` is each cover letter.
   All five qemu-server patches and three pve-manager patches apply to
   upstream master as checked on 2026-10-14, but still implement the
   original p2p design. They are not the proposed shared-base series.
   Use the new shared-base series linked above for review.

   Patch 1 (render node, bug #4771) is independent of the shared-base work.

## Rules the patches follow

- `Signed-off-by: Dmitry R <rdmitry0911@gmail.com>` on every commit (`git commit -s`)
- imperative subject, `fix #4771: ...` for the bug fix, lines <= 72 columns
- Perl formatted with `proxmox-perltidy` (`make tidy`), JavaScript with eslint
- AGPL-3.0 like the target repositories
