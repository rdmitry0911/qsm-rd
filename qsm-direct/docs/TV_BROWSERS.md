# The console in a TV browser

A browser on a TV usually runs with a device scale factor and has one
hardware video decoder, which it may use for WebRTC only while the page leaves
the picture alone. Two console settings matter there.

## An LG webOS TV as a client

Tested on an LG OLED42C51LA (webOS 11.2.0) with VM 104 (macOS) on Vilnius.

1. Install the LG webOS Chromium
   ([sarahahzub/WebOS-Chromium](https://github.com/sarahahzub/WebOS-Chromium),
   1.1.39 or later) from Homebrew Channel; that needs the TV in Developer Mode
   or rooted.
2. In its TV Tools keep **Website version** on **TV** (the default): the
   console recognises webOS by `Web0S` in that user agent, and with Desktop its
   webOS cursor and right-button handling stay off. **Page size 1x** lays the
   page out at 1920×1080 instead of 1280×720. That setting is not in a release
   yet; meanwhile the line `--force-device-scale-factor=1` in `browser.flags` in
   the app's folder does the same.
3. Open `https://<node>:8006`, accept the node's certificate and open the VM's
   console.
4. In the console's **Settings**:
   - **Exact UI** off, so that the TV's hardware decoder shows the stream (see
     below);
   - **Guest display size**: **Console window, screen pixels** or a fixed size;
     **Retina screen (HiDPI)** for a macOS guest, so that it offers its scaled
     resolutions;
   - **Guest cursor**: **Automatic** on 1.1.39 (the console draws the guest's
     cursor under the TV's pointer, so there are two); **Browser cursor
     picture** with a browser that has patch 0109 (one cursor, see below).
5. The Magic Remote's pointer and a USB mouse act as the guest's mouse. Over
   the picture, the mouse's right button and the remote's Back give a right
   click; with the pointer off the picture, Back goes back. A USB keyboard
   types into the guest.

## Guest display size

By default (**Console window**) the console asks the guest for its window's
size in CSS pixels. A TV browser's scale makes that smaller than the screen:
the sideloaded LG webOS Chromium
([sarahahzub/WebOS-Chromium](https://github.com/sarahahzub/WebOS-Chromium))
runs with `--force-device-scale-factor=1.5`, so its page is 1280×720 CSS pixels
on a 1920×1080 graphics plane, and a guest that sizes its display from the
request (uniq-vgpu with `display-modes=follow`, for example, offers macOS only
the requested mode) stays at 1280×720.

**Settings → Guest display size** chooses instead:

- **Console window, screen pixels**: the window's size times
  `devicePixelRatio` (1920×1080 on that TV);
- a fixed size from 1280×720 to 3840×2160.

The picture is scaled into the window either way. The choice is kept in the
browser with the other console settings and asked for at once.

**Retina screen (HiDPI)** reports the guest's screen at 218 DPI instead of the
usual 96 (its physical size in Display1 `SetUIInfo`: 448×252 mm at 3840×2160), so
that macOS treats it as a Retina screen rather than a 40-inch monitor. macOS offers
its scaled resolutions by density (apple-virgl: A16's panel has 212 ppi), not by
the mode list. With uniq-vgpu
in `display-modes=follow` the guest still gets one mode, the requested one: on
VM 104 at 96 DPI macOS offered only 3840×2160 and its HiDPI 1920×1080. The
density goes with the console's size requests on its control channel; the first
size (the offer) is at 96 DPI, so with HiDPI on the guest's screen is configured
once more when a console opens.

At 3840×2160 the worker's BGRA to YUV conversion before NVENC took 20 ms per
picture on one thread, and the stream stopped at about 36 FPS. Browsers and the
TV's decoder take only 4:2:0 YUV, so the conversion stays, but NVENC now does it
on the GPU: the worker hands it a reference to its BGRA picture (FFmpeg tags the
stream BT.601 limited range, the matrix of the CPU path; lossless encodes of a
test picture were 39.5 dB from the source this way and 37.7 dB through the CPU
path). Per 4K picture on Vilnius, conversion and encoding took 21.1 ms before and
5.5 ms now (1080p: 5.2 and 1.6 ms). libx264, VA-API and QSV take YUV: their
conversion runs on half the host's cores (at most 8; `QSM_DIRECT_SWS_THREADS`
overrides it for a measurement) with the same bytes, and a repeated picture is
not converted again.

## Guest cursor

With a mouse the console normally shows the guest's cursor shape as the
browser's CSS cursor picture. The LG webOS Chromium (1.1.39) closes as soon as
a page sets one: its browser process stops with SIGTRAP (status 133, a failed
CHECK; the release build prints no message) at the first pointer move over the
element. A test page on the TV showed it for every picture tried: PNG at 8×8
(fully transparent), 24×24, 32×32, 32×64 and 128×128, an SVG, and `image-set()`
at 1.5x; at 2x it lasted until the page navigated. The built-in cursors
`pointer` and `none` work.

**Settings → Guest cursor** chooses:

- **Automatic** (default): the console draws the cursor itself in a webOS
  browser, which names itself in its user agent (`Mozilla/5.0 (Web0S;
  Linux/SmartTV) … Chrome/151.0.0.0 … WebAppManager`), and elsewhere uses the
  cursor picture until the browser has closed with one. For that, before its
  first picture the console leaves a note in the browser's storage and replaces
  it once the picture has survived 20 pointer moves and two seconds; a console
  that finds the note at start knows the browser died with the picture. The
  note helps only where the browser outlives the write: Chromium commits
  localStorage seconds later, and the webOS browser died within 1–3 s, before
  its note was saved.
- **Browser cursor picture**: always the picture (choosing it also forgets an
  earlier failure).
- **Drawn by the console**: draws the guest's shape as a page element at the
  pointer, scaled with the picture as the guest shows it (shapes up to 128
  pixels, so a Retina guest's 56×80 arrow too), and asks the browser to hide its
  own pointer over the video (`cursor: none`). LG's webOS Chromium ignores that
  by design: `WindowTreeHostPlatform::SetCursorNative` replaces every page
  cursor except `none` by the TV's pointer and drops `none` ("hiding cursor by
  JavaScript is ignored"), so on the TV its pointer stays on top of the drawn
  shape. Only the TV's own app API (`SetCustomCursor(kBlank)`) can hide it.
- **Browser pointer only**: the browser's own pointer; the guest's shapes are
  not shown.

The diagnostics line shows `cursor=<setting>/<mode in use> picture=<untried,
trial, ok or failed>`.

The crash is the port's: with Neva's app runtime defined, Chrome got no
desktop cursor manager, so nothing set aura's `CursorShapeClient`, and
`WebCursor::GetNativeCursor()` failed its `CHECK`. Patch 0109 for the port (not
in a release yet) gives Chrome its cursor manager and sends page cursor
pictures to LSM as the pointer's own image (`wl_pointer.set_cursor`). A test
build of 1.1.39 with it (2026-12-25) survived every picture above, and with
**Browser cursor picture** the TV showed one cursor in the guest's shape.
**Automatic** still draws on webOS: the user agent does not tell the builds
apart.

## Right mouse button on webOS

webOS never gives a page the right button of a mouse. It turns the button into
the remote's Back key: the page gets an Escape keydown and keyup within 0-2 ms
and no mouse event (measured on an LG OLED42C51LA, webOS 11.2.0, 2026-12-25;
the left button arrives normally, held 130-170 ms). In the webOS Chromium port
an Escape the page does not use goes back, and a second one offers to close the
browser.

On a webOS browser (`Web0S` in the user agent) the console takes Escape on the
window while the pointer is over the guest picture and the settings are closed:

- released within 30 ms: a guest right click where the pointer is;
- held longer (a keyboard's Escape): the guest's Escape;
- with the pointer elsewhere: unchanged, so Back still works.

The remote's Back is as short as the mouse's button, so over the picture it
right-clicks too. A right-button drag cannot be passed: webOS sends no hold.

## Hardware decoding of WebRTC

From v1.1.39 (patch `0108-webos-live-video-decoder`), that Chromium sends WebRTC
H.264 and VP9 profile 0 to LG's low-latency player: the picture is on the TV's
video plane at the panel's resolution, and `getStats()` names the decoder
`LG TV hardware decoder`. A stream whose pixels the page reads (canvas
`drawImage`, `MediaStreamTrackProcessor`, `ImageCapture`, recording) is decoded
in software from the next key frame until it ends. HEVC stays in software.

The console reads no picture back unless **Exact UI** is on:

- the sleep hint comes from the worker, which reports whether the guest's
  source picture is black (`qsm_display_state`); only a bridge older than the
  page has the picture sampled;
- the receiver's own WebCodecs decoder runs only with Exact UI.

So turn **Exact UI** off in that browser. Still to be checked on the TV:
whether `requestVideoFrameCallback` keeps firing (the patch does not redraw the
page for frames whose hole is already on screen; the console's presentation
feedback uses it, while rate control uses receipt reports, which do not depend
on it), the H.264 level the TV's decoder takes at 60 FPS, and the software
interval after each size change until LG's player has loaded.
