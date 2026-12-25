// PVE 9 Display editor contract for the browser-native qsm direct transport.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const overlayPath = new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js', import.meta.url);
const source = fs.readFileSync(overlayPath, 'utf8');
const definitions = new Map();
const managedGuestArgs = (vmid) =>
    ` -chardev socket,id=qsm-direct-agent,path=/run/qsm-pve-direct/${vmid}/qsm-agent.sock,server=on,wait=off` +
    ' -device virtio-serial-pci,id=qsm-direct-serial' +
    ' -device virtserialport,chardev=qsm-direct-agent,name=org.qsm.direct.agent';
const managedDirectInputArguments =
    ' -machine vmport=off -machine i8042=off -device usb-kbd,id=qsm-direct-keyboard';

globalThis.gettext = (text) => text;
globalThis.Ext = {
    Msg: { alert: () => undefined },
    apply: (target, sourceObject) => Object.assign(target, sourceObject),
    define: (name, definition) => definitions.set(name, definition),
};
globalThis.PVE = {
    Parser: {
        printPropertyString: (values) => Object.entries(values)
            .map(([key, value]) => `${key}=${value}`)
            .join(','),
    },
};

vm.runInThisContext(source, { filename: String(overlayPath) });

const displayOverlay = definitions.get('PVE.qsmDirect.DisplayInputPanelOverlay');
const displayEditOverlay = definitions.get('PVE.qsmDirect.DisplayEditOverlay');
const consoleOverlay = definitions.get('PVE.qsmDirect.ConsoleButtonOverlay');
const qemuConfigOverlay = definitions.get('PVE.qsmDirect.QemuConfigOverlay');
const directConsolePanel = definitions.get('PVE.qsmDirect.ConsolePanel');
assert.ok(displayOverlay, 'PVE Display editor must receive the qsm Display1 overlay');
assert.ok(displayEditOverlay, 'PVE Display edit loader must restore qsm Display1 state');
assert.ok(consoleOverlay, 'PVE Console menu must receive the qsm Direct entry');
assert.ok(qemuConfigOverlay, 'PVE VM view must gate QSM Direct on saved Display1 args');
assert.ok(directConsolePanel, 'the existing PVE Console card must have a QSM Direct implementation');
assert.match(source, /const console = me\.savedItems && me\.savedItems\.console;/,
    'the provider switch must preserve PVE\'s existing Console navigation item');
assert.match(source, /console\.xtype = 'pveQsmDirectConsole';/,
    'the existing Console card must always use the selector before an asynchronous config read');
assert.match(source, /if \(consoleConfigured\(data, Number\(me\.vmid\)\)\) \{\s*startEmbeddedConsole\(\);\s*\} else \{\s*startNoVnc\(\);/,
    'the selector must render QSM only for managed Display1 and otherwise retain stock noVNC');
assert.match(source, /if \(attempt < 4 && !me\.destroyed && !me\.qsmConsoleMode\) \{\s*setTimeout\(\(\) => readConfig\(attempt \+ 1\), 750\);/,
    'a transient config read failure on refresh must retry rather than fall straight to noVNC');
assert.doesNotMatch(source, /title: gettext\('QSM Direct'\),\s*itemId: 'qsm-direct-console'/,
    'QSM Direct must not add a second left-navigation item');
assert.match(source, /const openConsole = function \(button, node, vmid, embeddedFrame = null, kind = 'qemu'\)/,
    'QSM Direct must support an embedded PVE Console surface');
assert.match(source, /popup = embeddedFrame\.contentWindow;/,
    'the existing Console card must give QSM a same-origin embedded viewport');
assert.match(source, /Ext\.create\('Ext\.ux\.IFrame', \{\s*itemId: 'qsm-direct-embedded-surface'/,
    'the embedded Console must be an ExtJS layout child, not a raw iframe');
assert.match(source, /me\.updateLayout\(\);\s*const frame = surface\.getFrame\(\);/,
    'the embedded frame must be laid out before its first WebRTC SDP dimensions are read');
assert.doesNotMatch(source, /host\.appendChild\(frame\);/,
    'a raw iframe bypasses the Console card fit layout and collapses to its minimum height');
assert.match(source, /frame\.setAttribute\('allow', 'autoplay; clipboard-read; clipboard-write; fullscreen'\)/,
    'the embedded Console must retain media, clipboard, and native fullscreen permissions');
assert.match(source, /frame\.setAttribute\('allowfullscreen', ''\)/,
    'the embedded Console must allow fullscreen presentation');
assert.match(source, /me\.qsmDirectSession = openConsole\(me, me\.nodename, Number\(me\.vmid\), frame\);/,
    'selecting the existing Console card must start QSM in that card rather than in a popup');
assert.match(source, /xtype: 'pveNoVncConsole',/,
    'a non-QSM VM must keep the stock noVNC backend inside the same Console card');
assert.match(source, /if \(me\.qsmDirectSession\) \{ me\.qsmDirectSession\.close\(\); \}/,
    'leaving the PVE Console card must retire its embedded WebRTC session');
assert.match(source, /window\.open\('', windowId,/,
    'QSM Direct must create a separate browser popup synchronously from the menu action');
assert.match(source, /nativeConsole \? 'webrtcstatus' : 'status\/current'/,
    'native consoles must poll the VM.Console status route without requiring VM.Audit');
assert.match(source, /Virtual machine is stopped\. Waiting for it to start…/,
    'a stopped VM must leave the popup open with an explicit start wait state');
assert.match(source, /if \(!await waitForVmStart\(\)\) \{ return; \}/,
    'the single-use WebRTC offer must wait until the VM is running');
assert.match(source, /popup=yes,width=1280,height=800,resizable=yes/,
    'the separate console window must be resizable by the operating system');
assert.match(source, /video\.muted = true/,
    'the initial video path must satisfy browser autoplay policy even with an Opus track');
assert.match(source, /Enable Audio/,
    'the popup must provide a user-gesture path to unmute guest audio');
assert.match(source, /event\.streams && event\.streams\[0\]/,
    'the popup must tolerate a valid WebRTC track event without a stream array');
assert.match(source, /new MediaStream\(\)/,
    'a streamless remote track must be attached to a local MediaStream rather than rendering black');
assert.match(source, /document\.documentElement\.requestFullscreen\(options\)/,
    'the popup must provide a full-screen action for the entire display');
assert.match(source, /position:absolute;z-index:10;top:12px;left:32px;display:flex;flex-direction:column/,
    'the console controls must overlay beside the fixed left-edge handle without consuming guest video pixels');
assert.match(source, /video\.style\.cssText = 'position:fixed;inset:0;display:block;width:100vw;height:100vh;max-width:none;max-height:none;background:#000;object-fit:contain;outline:none;touch-action:none/,
    'the guest image must use the browser viewport rather than a stale percentage-layout box after resize');
assert.match(source, /document\.addEventListener\('fullscreenchange', \(\) => \{\s*releaseHeldInput\(\);\s*updateGuestKeyboardLock\(\);\s*setFullscreenToggle\(\);[\s\S]*?resizeConsole\(true\);/,
    'the full-screen toggle must release interrupted input before forcing an immediate Display1 resize');
assert.match(source, /fullscreen\.setAttribute\('aria-pressed', String\(active\)\)/,
    'the full-screen control must expose an explicit pressed toggle state');
assert.match(source, /const guestContentBox = \(\) => \{[\s\S]*?const scale = Math\.min\(box\.width \/ sourceWidth, box\.height \/ sourceHeight\);/,
    'cursor and input mapping must account for the real object-fit content rectangle');
assert.match(source, /Math\.floor\(\(localX - contentLeft\) \/ scale\)/,
    'pointer X must be mapped through the letterbox-free source rectangle during a resize');
assert.match(source, /Math\.floor\(\(localY - contentTop\) \/ scale\)/,
    'pointer Y must be mapped through the letterbox-free source rectangle during a resize');
assert.doesNotMatch(source, /localGuestCursorAnchor|rememberLocalGuestCursor/,
    'the guest cursor must not use a delayed, separately positioned canvas overlay');
assert.match(source, /popup\.addEventListener\('blur', releaseHeldInput\)/,
    'losing popup focus must release held guest input');
assert.match(source, /video\.addEventListener\('pointercancel', \(event\) => \{[\s\S]*?releaseHeldInput\(\);/,
    'browser pointer cancellation must release held guest input');
assert.match(source, /for \(const button of \[\.\.\.heldMouseButtons\]\) \{ sendMouseButton\(button, false\); \}/,
    'a native transition must send releases for each held mouse button');
assert.match(source, /for \(const shortcut of \['Escape', 'F5'/,
    'client-first Escape must be represented in its editable host rule defaults');
assert.match(source, /const action = document\.exitFullscreen\(\);/,
    'Escape in full screen must explicitly request the native popup exit');
assert.match(source, /Guest display kept its own size\. If the guest is asleep or locked, move the mouse or press a key here\./,
    'a missed guest resize must be visible and name the wake action rather than silently leaving a letterboxed console');
assert.match(source, /if \(guestAsleepHint \|\| video\.readyState < HTMLMediaElement\.HAVE_CURRENT_DATA \|\|\s*!remoteVideoWidth\(\) \|\| !remoteVideoHeight\(\)\) \{ return; \}\s*const now = Date\.now\(\);[\s\S]{0,400}?revertResize\(size, value\.fps\);[\s\S]{0,120}?status\.textContent = gettext\('Guest display kept its own size\./,
    'an unapplied size request is given back or explained, deferring to the sleep hint or to a missing picture');
assert.match(source, /const revertResize = \(size, fps\) => \{[\s\S]*?if \(!send\(\{ op: 'resize', width, height, fps, \.\.\.\(lastResizeScale !== 100 \? \{ scale: lastResizeScale \} : \{\}\) \}\)\) \{ return; \}[\s\S]*?refusedResizeSize = size;/,
    'RESIZE-REVERT-1: the shown size is asked for once and the unshown window size counts as refused');
// UIINFO-CADENCE-1 (test_resize_reference.mjs): the reference UI never re-sends
// a size request on a timer or on input; the display keeps it for a waking guest.
assert.doesNotMatch(source, /retryStalledResize|resizeStalled|stalledRetryCount/,
    'input and wake-up must not re-issue a Display1 size request');
for (const hook of ['const queuePointer = (value) => {\n                noteGuestInput();',
    'noteGuestInput();\n            if (down) {']) {
    assert.ok(source.includes(hook), 'ordinary pointer and key input must note guest input for the sleep hint');
}
assert.match(source, /const visible = `\$\{remoteVideoWidth\(\)\}x\$\{remoteVideoHeight\(\)\}@\$\{sessionFps\}`;/,
    'the decoded-resize identity must carry the session FPS, or convergence is never recognised off 60 FPS');
assert.match(source, /Date\.now\(\) - lastInputSentAt > 5000\) \{\s*guestAsleepHint = true;/,
    'a black picture right after input is not a sleeping guest; the wake hint must wait');
assert.match(source, /if \(resizeStatusShown\) \{\s*resizeStatusShown = false;\s*updateMediaStatus\(\);/,
    'convergence must restore Connected only when the status line holds the resize text');
assert.doesNotMatch(source, /Guest display did not acknowledge this window size\./,
    'an unadopted resize must not dead-end in a permanent message while the guest may merely be asleep');
assert.match(source, /Guest display looks asleep\. Move the mouse or press a key here to wake it\./,
    'an all-black decoded picture must be explained as a sleeping guest with the wake action');
assert.match(source, /const answer = VIEWER \? await pveWebrtcOffer\(params\) : await signalRequest\('POST', url, params\);/,
    'the SDP offer goes to the node-local signalling service (or, in the PVE viewer page, to webrtcproxy)');
assert.match(source, /await mediaPolicyRequest\('GET', \{\}\)/,
    'the codec policy read must use the authenticated API for this console');
assert.match(source, /await mediaPolicyRequest\('PUT', \{/,
    'the codec policy write must use the authenticated API for this console');
assert.match(source, /if \(!VIEWER\) \{ return signalRequest\(method, vmMediaPolicyUrl\(\), params\); \}/,
    'existing standalone consoles must retain their signalling service');
assert.match(source, /\/webrtcsettings`;/,
    'native consoles must read and write media policy through the PVE API');
assert.match(source, /'Authorization': `Bearer \$\{ticket\}`, 'X-QSM-User': user/,
    'the ticket must travel in an Authorization header, never the URL or an ambient cookie');
assert.match(source, /const state = await apiValue\(vmStatusUrl\(\), 'GET'/,
    'the VM run-state read must still use the stock protected PVE API');
assert.match(source, /const GUEST_SLEEP_HINT_MS = 4000;/,
    'the sleep hint must wait long enough to exclude a mode-switch black frame');
assert.match(source, /livenessContext\.drawImage\(videoRegions\.width \? videoCanvas : video, 0, 0, 32, 18\);/,
    'sleep detection must sample the composed desktop instead of a cropped video region');
// A TV browser that shows WebRTC on its video plane (LG webOS Chromium patch
// 0108) decodes in software for good once a page reads a picture: the sleep
// hint comes from the worker, and only an older bridge has the picture read.
assert.match(source, /const dark = displayStateKnown \? displayDark :\s*Date\.now\(\) - livenessStartedAt >= DISPLAY_STATE_GRACE_MS \? guestFrameIsDark\(\) : null;/,
    'the sleep monitor must use the bridge\'s display state and read pixels only without one');
assert.equal(source.match(/guestFrameIsDark\(\)/g).length, 1,
    'nothing else may read the decoded picture back for the sleep hint');
assert.match(source, /\} else if \(message\.op === 'qsm_display_state'\) \{\s*acceptDisplayState\(message\);/,
    'the console must accept the bridge\'s display state');
assert.match(source, /pixels\[index\] > 8 \|\| pixels\[index \+ 1\] > 8 \|\| pixels\[index \+ 2\] > 8/,
    'only exact DPMS black may count as a sleeping guest; a dark movie scene must not');
assert.match(source, /if \(livenessTimer !== null\) \{ popup\.clearInterval\(livenessTimer\); \}/,
    'closing the console must stop the sleep monitor');
assert.match(source, /if \(!guestAsleepHint\) \{ status\.textContent = gettext\('Connected'\); \}/,
    'a decoded frame must not overwrite the wake hint while the guest output is off');
assert.match(source, /const hideToolbarSoon = \(\) =>/,
    'an idle connected console must auto-hide its floating controls');
assert.match(source, /toolbar\.style\.transform = 'translateX\(calc\(-100% - 32px\)\)'/,
    'auto-hiding controls must move completely outside the guest picture on the left');
assert.doesNotMatch(source, /toolbarHotZonePx|toolbarRevealDelayMs/,
    'the controls open only with the handle, not from a left-edge hover zone');
assert.match(source, /toolbarHideDelayMs: \{ defaultValue: 3000, minimum: 250, maximum: 30000 \}/,
    'the compact toolbar must hide after three seconds by default');
assert.doesNotMatch(source, /toolbarPinned = (?!false;)/,
    'the handle opens the controls without pinning them: they still hide once the pointer is away');
assert.match(source, /revealToolbar\(\);\n\s+hideToolbarSoon\(\);/,
    'controls opened with the handle start their auto-hide at once');
assert.match(source, /const observeToolbarZone = \(event\) =>/,
    'pointer moves must still keep open controls from hiding just before a click');
assert.doesNotMatch(source.slice(source.indexOf('const observeToolbarZone'), source.indexOf("toolbar.addEventListener('pointerenter'")),
    /revealToolbar\(\)/, 'a pointer move must never open hidden controls');
assert.match(source, /settingsButton\.textContent = '⚙'/,
    'the compact toolbar must expose an icon-only settings control');
assert.match(source, /fullscreen\.textContent = active \? '⤢' : '⛶'/,
    'full screen must be represented by an icon-only toggle');
assert.match(source, /copy\.textContent = '⧉'/,
    'guest clipboard copy must use an icon while retaining its accessible label');
assert.match(source, /paste\.textContent = '⇩'/,
    'guest clipboard paste must use an icon while retaining its accessible label');
assert.match(source, /CONSOLE_SETTINGS_STORAGE_KEY/,
    'console preferences must persist per browser without entering VM configuration');
assert.match(source, /const KEYBOARD_PRIORITY = Object\.freeze\(\{[\s\S]*?guest: 'guest-first',[\s\S]*?raw: 'raw-events',[\s\S]*?client: 'client-first'/,
    'the console must expose explicit guest-first, raw, and client-first keyboard policies');
assert.match(source, /keyboardPriority: KEYBOARD_PRIORITY\.guest/,
    'a remote desktop console must default to forwarding received keys to the guest');
assert.match(source, /Guest first — forward received keys/,
    'the settings panel must let a user choose guest shortcut priority');
assert.match(source, /Raw input — send each key and mouse press\/release/,
    'the settings panel must expose explicit raw keyboard and mouse edge delivery');
assert.match(source, /settings\.keyboardPriority === KEYBOARD_PRIORITY\.client[\s\S]*?releaseGuestKeyboardLock\(\);[\s\S]*?keyboard\.lock\(\)/,
    'both guest-priority modes must request all available keys in native full screen');
assert.match(source, /Client first — browser shortcuts win/,
    'the settings panel must let a user choose client shortcut priority');
assert.match(source, /Ctrl\+Alt\+Shift\+Esc/,
    'guest-first capture must document an explicit local escape chord');
assert.match(source, /const leaveGuestKeyboardCapture = \(\) => \{[\s\S]*?releaseHeldInput\(\);[\s\S]*?settingsButton\.focus/,
    'the local escape chord must release held guest modifiers before moving focus to client controls');
assert.match(source, /restoreClientFocusAfterFullscreen/,
    'guest-first capture exit must restore client focus after leaving full screen');
assert.match(source, /const leaveGuestKeyboardCapture = \(\) => \{[\s\S]*?document\.fullscreenElement[\s\S]*?document\.exitFullscreen\(\)/,
    'the guest-first capture-exit chord must also leave native full screen');
assert.match(source, /rule\.action === 'release'[\s\S]*?leaveGuestKeyboardCapture\(\)/,
    'the configured release action must invoke the existing capture exit');
assert.match(source, /if \(!rawInput && pasteShortcut\)/,
    'browser clipboard shortcuts must work outside Raw input without consuming physical Raw shortcuts');
assert.match(source, /if \(settings\.keyboardPriority === KEYBOARD_PRIORITY\.raw\) \{ return; \}/,
    'a browser Paste event must not replace raw Ctrl/Cmd+V delivery');
assert.match(source, /return pasteTextIntoGuest\(text\);/,
    'direct browser paste must share one guest clipboard write path');
assert.match(source, /Insert: 0xd2, Delete: 0xd3, Home: 0xc7/,
    'Display1 extended keys must use QEMU key numbers, not a VNC E0-prefixed scan code');
assert.match(source, /\? sendGuestChord\(\[0xdb\], 47\) : sendGuestChord\(\[42\], 0xd2\)\); \/\/ Shift\+Insert/,
    'Linux guest paste must use Shift+Insert so terminals do not receive literal Ctrl+V; macOS uses Command+V');
assert.doesNotMatch(source, /sendGuestShortcut\(47\)/,
    'the clipboard action must not inject Ctrl+V into terminal emulators');
assert.match(source, /if \(routeHostShortcut\(event\)\) \{ return; \}/,
    'configured host rules must run before guest and clipboard forwarding');
assert.match(source, /macOS Cmd\+Tab \/ Cmd\+Space[\s\S]*?Windows Ctrl\+Alt\+Del \/ Win\+L/,
    'settings must name OS shortcuts which no web console can capture');
assert.doesNotMatch(source, /qsmResizeEdge|popup\.resizeBy\(/,
    'the browser must not overlay host resize controls which would intercept guest cursor input');
assert.match(source, /const guestCursor = document\.createElement\('canvas'\)/,
    'a bounded canvas must convert a Display1 cursor image to a browser cursor URL');
assert.match(source, /guestCursor\.style\.cssText = 'display:none;position:fixed;z-index:5;pointer-events:none/,
    'the conversion canvas must never intercept pointer input or emulate a resize edge');
assert.match(source, /peer\.addEventListener\('datachannel'/,
    'the browser must accept the server-created guest cursor channel');
assert.match(source, /qsm-guest-cursor/,
    'guest cursor positions must use their own latest-state WebRTC channel');
assert.match(source, /qsm_guest_cursor_shape/,
    'guest cursor shape changes must be delivered independently of video frames');
assert.match(source, /message\.sequence < latestGuestCursorSequence/,
    'an unordered stale Display1 cursor position must not pin the cursor at its initial origin');
assert.match(source, /cursor_url: guestCursor\.toDataURL\('image\/png'\)/,
    'the guest cursor image must become a browser-native PNG cursor');
assert.match(source, /const cursor = `url\("\$\{shape\.cursor_url\}"\) \$\{shape\.hotspot_x\} \$\{shape\.hotspot_y\}, default`/,
    'the browser must position the guest cursor image at the physical OS pointer with its guest hotspot');
assert.match(source, /if \(cursor !== appliedGuestCursor\)/,
    'identical mouse-position updates must not repeatedly mutate the browser cursor style');
assert.match(source, /Display1's pixman ARGB word is stored as BGRA bytes/,
    'the browser must convert QEMU cursor pixels to canvas RGBA explicitly');
assert.match(source, /connectionstatechange/,
    'the popup must follow WebRTC shutdown when its VM Display1 source disappears');
assert.match(source, /The virtual machine was stopped\. Closing console…/,
    'a stopped VM must explicitly close the separate browser console');
assert.match(source, /control\.addEventListener\('close', closeForStoppedVm/,
    'a server-side WebRTC data-channel close must also retire the popup');
assert.match(source, /qsm-pointer/,
    'latest-state pointer samples must not queue behind reliable keyboard input');
assert.match(source, /maxRetransmits: 0/,
    'the pointer channel must discard stale samples rather than retransmit them');
assert.match(source, /applyReceiverPlayoutDelay\(videoReceiver, settings\.playoutDelayMs\)/,
    'the browser receiver must retain an interactive, user-configurable playout delay');
assert.match(source, /if \(delay === 0\) \{ flushPointer\(false\); \}/,
    'an isolated pointer sample must be delivered immediately');
assert.match(source, /settings\.resizeDebounceMs/,
    'window dragging must use the configurable end-of-resize debounce');
assert.match(source, /settings\.resizeSettleMs/,
    'different guest modes must use the configurable settle interval');
assert.match(source, /lastResizeSentAt \+ settings\.resizeSettleMs - Date\.now\(\)/,
    'a final viewport request must wait for an in-flight guest mode transition');
// The window's own box, not the guest size asked for (Guest display size).
assert.match(source, /const box = dimensions\(video, sessionFps\);\s*if \(video\.width !== box\.width\) \{ video\.width = box\.width; \}/,
    'a native popup resize must update the accelerated video layer presentation width');
assert.match(source, /if \(video\.height !== box\.height\) \{ video\.height = box\.height; \}/,
    'a native popup resize must update the accelerated video layer presentation height');
assert.match(source, /A VM has one Display1 scanout, while several PVE Console\n\s*\/\/ windows may observe it\./,
    'a decoded resize from another Console must not be treated as this popup being resized');
assert.doesNotMatch(source, /video\.addEventListener\('resize', \(\) => resize\(false\)\)/,
    'an inactive differently sized Console must not restore its stale resolution');
assert.doesNotMatch(source, /qsm_guest_file_|filePanel|fileInput|DownloadURL|guestUpload/,
    'the direct console must not retain browser file-transfer controls or protocol handlers');
assert.match(source, /new popup\.ClipboardItem/,
    'guest-to-browser copy must reserve clipboard permission during the initiating click or keydown');
assert.match(source, /sendGuestPasteShortcut\(guestPlatformValue === 'macos'\);/,
    'browser-to-guest paste must invoke the terminal-safe paste action after the guest clipboard bridge is updated');
assert.match(source, /result\.applied !== true/,
    'browser-to-guest paste must require the Desktop Agent acknowledgement before input is injected');
assert.match(source, /const waitForNextGuestClipboard = \(\) => new Promise/,
    'guest-to-browser Copy must wait for the next concrete guest clipboard event');
assert.match(source, /resolveGuestClipboardWaiters\(text\)/,
    'a guest clipboard event must resolve the Copy operation without a propagation delay');
assert.doesNotMatch(source, /guestClipboardPropagationDelayMs/,
    'clipboard synchronization must not use a fixed compositor-delay timer');
assert.match(source, /video\.addEventListener\('contextmenu',[\s\S]*?event\.preventDefault\(\);[\s\S]*?event\.stopPropagation\(\);/,
    'the Chrome context menu must be suppressed after forwarding one guest right click');
assert.match(source, /sendGuestCopyShortcut\(shift, macos\);/,
    'Ctrl+C must ask the focused guest application to publish its selection before browser copy resolves');
assert.match(source, /qsm-direct-settings/,
    'codec and encoder settings must be persisted through a VM-scoped PVE endpoint, not browser storage');
assert.match(source, /Hardware only/,
    'the VM policy must distinguish a required hardware encoder from automatic fallback');
assert.match(source, /Automatic \(HEVC when supported\)/,
    'the automatic policy must prefer HEVC when the browser and a hardware encoder support it');
assert.match(source, /HEVC \(hardware encoder required\)/,
    "the UI must make HEVC's hardware-only server requirement explicit");
assert.match(source, /CPU — Standard VGA, VirtIO or VMware \(no GL\)/,
    'the Display editor must expose a non-GL CPU profile beside VirGL');
assert.match(source, /Effective display adapter/,
    'the Display advanced pane must disclose the actual QSM-owned adapter behind PVE vga=none');
assert.match(source, /QSM VirtIO-GPU \(VirGL, GL\)/,
    'the effective adapter must identify a VirGL-owned virtual GPU');
assert.match(source, /gl=off/,
    'the CPU profile must configure an explicit non-GL QEMU Display1 backend');
assert.doesNotMatch(source, /Ext\.create\('Ext\.window\.Window'/,
    'the direct console must not be trapped inside the PVE browser page');

const vmWindow = {
    pveSelNode: { data: { vmid: 321 } },
    vmconfig: { args: '-cpu host' },
};
const displayPanel = {
    up: (query) => {
        assert.equal(query, 'proxmoxWindowEdit');
        return vmWindow;
    },
};

assert.deepEqual(
    displayOverlay.onGetValues.call(displayPanel, {
        type: 'std',
        qsm_direct_display1: 0,
    }),
    { vga: 'type=std' },
    'a VGA type without a memory field must not serialize memory=undefined',
);

assert.deepEqual(
    displayOverlay.onGetValues.call(displayPanel, {
        type: 'std',
        qsm_direct_display1: 1,
        qsm_direct_rendernode: '/dev/dri/renderD129',
    }),
    {
        vga: 'type=none',
        args: '-cpu host -device virtio-vga-gl,id=qsm-direct-gpu -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD129' + managedGuestArgs(321) + managedDirectInputArguments,
    },
    'enabling Display1 must replace PVE VNC with one managed VirGL/Display1 pair',
);

// CPU Display1 owns only the D-Bus backend. Standard VGA and non-GL VirtIO
// remain PVE-owned, so systems without a DRM render node can use the exact
// same browser transport and retain their ordinary VNC console as well.
for (const [type, memory] of [['std', undefined], ['virtio', '256'], ['vmware', undefined]]) {
    vmWindow.vmconfig.args = '-cpu host';
    const cpuResult = displayOverlay.onGetValues.call(displayPanel, {
        type, memory, qsm_direct_display1: 1, qsm_direct_profile: 'cpu',
    });
    assert.equal(cpuResult.vga, memory === undefined ? `type=${type}` : `type=${type},memory=${memory}`,
        `CPU Display1 preserves PVE ${type}`);
    assert.match(cpuResult.args, /-display dbus,addr=unix:path=\/run\/qsm-pve-direct\/321\/qemu-display1\.bus,gl=off/);
    assert.doesNotMatch(cpuResult.args, /virtio-vga-gl/,
        `CPU Display1 must not append a GL GPU for ${type}`);
    assert.match(cpuResult.args, /-device usb-kbd,id=qsm-direct-keyboard/);

    vmWindow.vmconfig.args = cpuResult.args;
    const restored = displayOverlay.onGetValues.call(displayPanel, {
        type, memory, qsm_direct_display1: 0, qsm_direct_profile: 'cpu',
    });
    assert.deepEqual(restored, {
        vga: memory === undefined ? `type=${type}` : `type=${type},memory=${memory}`,
        args: '-cpu host',
    }, `disabling CPU Display1 preserves the selected ${type}`);
}
vmWindow.vmconfig.args = '-cpu host';
assert.throws(() => displayOverlay.onGetValues.call(displayPanel, {
    type: 'none', qsm_direct_display1: 1, qsm_direct_profile: 'cpu',
}), /CPU Display1 requires PVE Graphic card Standard VGA, VirtIO or VMware/,
    'CPU Display1 rejects a display-less configuration rather than opening a black console');
assert.throws(() => displayOverlay.onGetValues.call(displayPanel, {
    type: 'virtio-gl', qsm_direct_display1: 1, qsm_direct_profile: 'cpu',
}), /CPU Display1 requires PVE Graphic card Standard VGA, VirtIO or VMware/,
    'CPU Display1 must not silently retain a GL PVE adapter');

// PVE's normal list contains display types with and without a memory value.
// Exercise every non-default form accepted by PVE 9 through repeated
// enable/disable cycles: QSM must never append a second GPU or display, and
// disabling must leave the caller-selected stock display intact.
const stockDisplayTypes = [
    'std', 'vmware', 'qxl', 'qxl2', 'qxl3', 'qxl4',
    'virtio', 'virtio-gl', 'serial0', 'serial1', 'serial2', 'serial3', 'none',
];
for (const type of stockDisplayTypes) {
    let args = '-cpu host';
    for (let round = 0; round < 8; round += 1) {
        vmWindow.vmconfig.args = args;
        const enabledResult = displayOverlay.onGetValues.call(displayPanel, {
            type,
            qsm_direct_display1: 1,
            qsm_direct_rendernode: '/dev/dri/renderD128',
        });
        assert.equal(enabledResult.vga, 'type=none', `QSM owns the GPU for ${type}`);
        assert.match(enabledResult.args, /-device virtio-vga-gl,id=qsm-direct-gpu/);
        assert.equal((enabledResult.args.match(/(?:^|\s)-display(?:\s|$)/g) || []).length, 1);
        assert.equal((enabledResult.args.match(/(?:^|\s)-device\s+virtio-vga-gl(?:,|\s|$)/g) || []).length, 1);
        assert.match(enabledResult.args, /-machine vmport=off/);
        assert.match(enabledResult.args, /-machine i8042=off/);
        assert.match(enabledResult.args, /-device usb-kbd,id=qsm-direct-keyboard/);

        vmWindow.vmconfig.args = enabledResult.args;
        const disabledResult = displayOverlay.onGetValues.call(displayPanel, {
            type,
            qsm_direct_display1: 0,
        });
        assert.deepEqual(disabledResult, { vga: `type=${type}`, args: '-cpu host' },
            `round ${round}: disabling QSM restores the selected ${type} display`);
        args = disabledResult.args;
    }
}

// A VM moved off the native shared display (dbus-display) already carries the
// managed guest channel and input arguments. Enabling QSM Display1 adds only
// the GPU and the display: a second qsm-direct-agent chardev stops QEMU.
{
    const existing = '-cpu Skylake-Client-v4,vendor=GenuineIntel -device virtio-tablet' +
        managedGuestArgs(321) + managedDirectInputArguments;
    vmWindow.vmconfig.args = existing;
    const converted = displayOverlay.onGetValues.call(displayPanel, {
        type: 'virtio-gl', qsm_direct_display1: 1, qsm_direct_rendernode: '/dev/dri/renderD128',
    });
    assert.deepEqual(converted, {
        vga: 'type=none',
        args: existing + ' -device virtio-vga-gl,id=qsm-direct-gpu' +
            ' -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128',
    }, 'existing managed guest and input arguments are not duplicated');
    vmWindow.vmconfig.args = '-cpu host' + managedDirectInputArguments.split(' -device')[0];
    const partial = displayOverlay.onGetValues.call(displayPanel, {
        type: 'std', qsm_direct_display1: 1, qsm_direct_profile: 'cpu',
    });
    assert.equal((partial.args.match(/-machine vmport=off/g) || []).length, 1, 'a present input argument is kept once');
    assert.match(partial.args, /-device usb-kbd,id=qsm-direct-keyboard/, 'a missing input argument is added');
}

vmWindow.vmconfig.args =
    '-display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128';
assert.deepEqual(
    displayOverlay.onGetValues.call(displayPanel, {
        type: 'virtio-gl',
        qsm_direct_display1: 1,
        qsm_direct_rendernode: '/dev/dri/renderD128',
    }),
    {
        vga: 'type=none',
        args: '-display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128 -device virtio-vga-gl,id=qsm-direct-gpu' + managedGuestArgs(321) + managedDirectInputArguments,
    },
    'saving an old Display1-only setting must migrate it away from PVE VNC',
);

vmWindow.vmconfig.args =
    '-cpu host -device virtio-vga-gl -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128';
assert.deepEqual(
    displayOverlay.onGetValues.call(displayPanel, {
        type: 'none',
        qsm_direct_display1: 1,
        qsm_direct_rendernode: '/dev/dri/renderD129',
    }),
    {
        vga: 'type=none',
        args: '-cpu host -device virtio-vga-gl,id=qsm-direct-gpu -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD129' + managedGuestArgs(321) + managedDirectInputArguments,
    },
    'the old unlabelled QSM GPU must migrate in place instead of adding a second adapter',
);
assert.deepEqual(
    displayOverlay.onGetValues.call(displayPanel, {
        type: 'std', qsm_direct_display1: 0,
    }),
    { vga: 'type=std', args: '-cpu host' },
    'disabling the old unlabelled QSM GPU must remove it completely',
);

// qdev-host's virgl-gpu plugin puts an out-of-process GPU (vhost-user-vga) in
// args in place of QSM's own. The VirGL display keeps it as managed; QSM must
// not add its GPU next to it, and must not drop the display it needs.
{
    const externalGpu = ' -chardev socket,id=qdev-gpu0,path=/run/qdev-host/321-gpu0/gpu.sock' +
        ' -device vhost-user-vga,id=gpu0,chardev=qdev-gpu0,bus=qdev-rp0,max_outputs=1,xres=1280,yres=800';
    const virglDisplay = ' -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128';
    const managed = '-cpu host' + virglDisplay + managedGuestArgs(321) + managedDirectInputArguments + externalGpu;
    vmWindow.vmconfig.args = managed;
    assert.deepEqual(displayOverlay.onGetValues.call(displayPanel, {
        type: 'none', qsm_direct_display1: 1, qsm_direct_profile: 'virgl', qsm_direct_rendernode: '/dev/dri/renderD128',
    }), { vga: 'type=none' }, 'saving VirGL with a qdev-host GPU leaves args as they are (no QSM GPU added)');
    for (const values of [
        { type: 'std', qsm_direct_display1: 1, qsm_direct_profile: 'cpu' },
        { type: 'std', qsm_direct_display1: 0 },
    ]) {
        assert.throws(() => displayOverlay.onGetValues.call(displayPanel, values), /qdev-host/,
            'the CPU profile or no display would hide the qdev-host GPU');
    }
    vmWindow.vmconfig.args = '-cpu host' + externalGpu;
    const added = displayOverlay.onGetValues.call(displayPanel, {
        type: 'none', qsm_direct_display1: 1, qsm_direct_profile: 'virgl', qsm_direct_rendernode: '/dev/dri/renderD128',
    });
    assert.doesNotMatch(added.args, /virtio-vga-gl/, 'no QSM GPU next to a qdev-host GPU');
    assert.match(added.args, /-display dbus,addr=unix:path=\/run\/qsm-pve-direct\/321\/qemu-display1\.bus,gl=on/);
    assert.equal((added.args.match(/(?:^|\s)-device\s+vhost-user-vga,/g) || []).length, 1);
    vmWindow.vmconfig.args = '-cpu host';
}

for (const unsafeArgs of [
    '-device virtio-vga-gl,id=foreign -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128',
    '-device virtio-vga-gl,id=qsm-direct-gpu -device virtio-vga-gl,id=qsm-direct-gpu -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128',
    '-display gtk',
]) {
    vmWindow.vmconfig.args = unsafeArgs;
    assert.throws(() => displayOverlay.onGetValues.call(displayPanel, {
        type: 'std', qsm_direct_display1: 1, qsm_direct_rendernode: '/dev/dri/renderD128',
    }), /another QEMU display|unsafe QEMU Display1 device arguments/,
    'foreign or duplicate QEMU display state must not be silently claimed');
}
vmWindow.vmconfig.args = '-cpu host';

assert.deepEqual(
    displayOverlay.onGetValues.call(displayPanel, {
        type: 'virtio',
        memory: '256',
        qsm_direct_display1: 0,
    }),
    { vga: 'type=virtio,memory=256' },
    'a supplied VGA memory value is retained as an integer',
);


// Audio: an explicit switch adds -display ...,audiodev= plus a dbus audiodev
// and an Intel HDA codec; switching it off (or Display1 off) removes them.
const managedAudioArguments =
    ' -audiodev dbus,id=qsm-direct-audio,in.frequency=48000,in.channels=2,out.frequency=48000,out.channels=2' +
    ' -device ich9-intel-hda,id=qsm-direct-hda' +
    ' -device hda-micro,id=qsm-direct-hda-codec,bus=qsm-direct-hda.0,audiodev=qsm-direct-audio';
const legacyAudioArguments =
    ' -audiodev dbus,id=qsm-direct-audio,out.frequency=48000,out.channels=2' +
    ' -device ich9-intel-hda,id=qsm-direct-hda' +
    ' -device hda-output,id=qsm-direct-hda-codec,bus=qsm-direct-hda.0,audiodev=qsm-direct-audio';
for (const profile of ['virgl', 'cpu']) {
    vmWindow.vmconfig.args = '-cpu host';
    const values = { type: 'std', qsm_direct_display1: 1, qsm_direct_profile: profile,
        qsm_direct_rendernode: '/dev/dri/renderD128', qsm_direct_audio: 1 };
    const withSound = displayOverlay.onGetValues.call(displayPanel, values);
    assert.ok(withSound.args.endsWith(managedAudioArguments), `${profile}: audio arguments are added`);
    assert.match(withSound.args, /qemu-display1\.bus,gl=(?:off|on,rendernode=\/dev\/dri\/renderD128),audiodev=qsm-direct-audio(?=\s)/,
        `${profile}: Display1 names the audiodev`);
    vmWindow.vmconfig.args = withSound.args;
    assert.equal(displayOverlay.onGetValues.call(displayPanel, values).args, undefined,
        `${profile}: saving again changes nothing`);
    const kept = displayOverlay.onGetValues.call(displayPanel, { ...values, qsm_direct_audio: undefined });
    assert.equal(kept.args, undefined, `${profile}: an absent switch keeps audio`);
    const silent = displayOverlay.onGetValues.call(displayPanel, { ...values, qsm_direct_audio: 0 });
    assert.doesNotMatch(silent.args, /audiodev|intel-hda|hda-output/, `${profile}: audio off removes all of it`);
    vmWindow.vmconfig.args = silent.args;
    const again = displayOverlay.onGetValues.call(displayPanel, values);
    assert.equal(again.args, withSound.args, `${profile}: audio back on restores the same arguments`);
    assert.ok(again.args.endsWith(managedAudioArguments), `${profile}: audio can be switched back on`);
    vmWindow.vmconfig.args = again.args;
    const off = displayOverlay.onGetValues.call(displayPanel, { type: 'std', qsm_direct_display1: 0 });
    assert.equal(off.args, '-cpu host', `${profile}: disabling Display1 removes the audio too`);
}
// git171 wrote an output-only sound card: still recognised, upgraded on save,
// removed with the console.
vmWindow.vmconfig.args = '-cpu host -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=off,audiodev=qsm-direct-audio' +
    legacyAudioArguments;
{
    const values = { type: 'std', qsm_direct_display1: 1, qsm_direct_profile: 'cpu' };
    const upgraded = displayOverlay.onGetValues.call(displayPanel, values);
    assert.ok(upgraded.args.includes(managedAudioArguments.trim()), 'the legacy sound card is upgraded to hda-micro');
    assert.doesNotMatch(upgraded.args, /hda-output/, 'no legacy codec is left behind');
    vmWindow.vmconfig.args = '-cpu host -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=off,audiodev=qsm-direct-audio' +
        legacyAudioArguments;
    const removed = displayOverlay.onGetValues.call(displayPanel, { type: 'std', qsm_direct_display1: 0 });
    assert.equal(removed.args, '-cpu host', 'disabling removes the legacy sound card too');
}
vmWindow.vmconfig.args = '-cpu host -audiodev dbus,id=qsm-direct-audio';
assert.throws(() => displayOverlay.onGetValues.call(displayPanel, {
    type: 'std', qsm_direct_display1: 1, qsm_direct_profile: 'cpu', qsm_direct_audio: 1,
}), /unsafe QSM audio arguments/, 'a foreign audiodev with the managed id is not claimed');
vmWindow.vmconfig.args = '-cpu host';


// The keyboard: exactly one USB keyboard, on the first EHCI controller.
// QEMU sends every key to the USB keyboard it created last, so QSM adds none
// to a VM that has its own; otherwise one, on q35 at a free ehci.0 port (a
// bus-less one lands on PVE's ehci-2, where macOS stops polling it), and with
// QEMU's default placement where ehci.0 does not exist (i440fx).
{
    const cpuDisplay = ' -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=off';
    const machineArgs = ' -machine vmport=off -machine i8042=off';
    const legacyKeyboard = ' -device usb-kbd,id=qsm-direct-keyboard';
    const ehciKeyboard = (port) => ` -device usb-kbd,id=qsm-direct-keyboard,bus=ehci.0,port=${port}`;
    const enable = { type: 'std', qsm_direct_display1: 1, qsm_direct_profile: 'cpu' };
    const disable = { type: 'std', qsm_direct_display1: 0 };
    const save = (config, values) => {
        vmWindow.vmconfig = config;
        return displayOverlay.onGetValues.call(displayPanel, values);
    };
    const keyboards = (args) => (args.match(/(?:^|\s)-device\s+'?\{?"?(?:driver"?:"?)?usb-kbd[,"]/g) || []).length;
    const managed = (vmid, keyboard) => `-cpu host${cpuDisplay}${managedGuestArgs(vmid)}${machineArgs}${keyboard}`;

    // q35 without its own keyboard: one QSM keyboard on ehci.0 port 3.
    for (const machine of ['q35', 'pc-q35-10.1', 'pc-q35-9.2+pve1', 'type=q35,viommu=intel', 'pc-q35-8.1,viommu=virtio']) {
        const on = save({ machine, args: '-cpu host' }, enable);
        assert.equal(on.args, managed(321, ehciKeyboard(3)), `${machine}: the QSM keyboard goes to ehci.0 port 3`);
        assert.equal(keyboards(on.args), 1, `${machine}: exactly one USB keyboard`);
        assert.equal(save({ machine, args: on.args }, enable).args, undefined, `${machine}: saving again changes nothing`);
        assert.equal(save({ machine, args: on.args }, disable).args, '-cpu host', `${machine}: disabling removes it`);
    }
    // VirGL profile, q35: the same keyboard.
    {
        const on = save({ machine: 'q35', args: '-cpu host' },
            { type: 'std', qsm_direct_display1: 1, qsm_direct_rendernode: '/dev/dri/renderD128' });
        assert.ok(on.args.endsWith(machineArgs + ehciKeyboard(3)), 'VirGL on q35: keyboard on ehci.0 port 3');
    }

    // i440fx (PVE's x86 default) has no ehci.0 (only piix3 uhci, or PVE's
    // pve-usb.cfg ehci without a second EHCI): QEMU's default placement.
    for (const machine of [undefined, 'pc', 'pc-i440fx-10.1', 'pc-i440fx-9.2+pve1', 'type=pc,viommu=virtio']) {
        const on = save({ machine, args: '-cpu host' }, enable);
        assert.equal(on.args, managed(321, legacyKeyboard), `${machine}: bus-less QSM keyboard on i440fx`);
        assert.equal(save({ machine, args: on.args }, enable).args, undefined, `${machine}: stable on save`);
        assert.equal(save({ machine, args: on.args }, disable).args, '-cpu host', `${machine}: disabling removes it`);
    }
    // aarch64: qemu-server adds its own usb-kbd (id=keyboard); QSM adds none.
    assert.equal(save({ machine: 'virt', arch: 'aarch64', args: '-cpu host' }, enable).args,
        `-cpu host${cpuDisplay}${managedGuestArgs(321)}${machineArgs}`, 'aarch64: no second keyboard');

    // The VM's own keyboard (VM 118: usb-kbd,bus=ehci.0,port=2) receives
    // QSM's input; QSM adds none and never removes it.
    for (const own of [
        '-device usb-kbd,bus=ehci.0,port=2',
        '-device usb-kbd,id=kbd0',
        '-device usb-kbd,id=qsm-direct-keyboard,bus=xhci.0',
        '-device \'{"driver":"usb-kbd","id":"kbd0","bus":"ehci.0","port":"2"}\'',
    ]) {
        for (const machine of ['q35', 'pc']) {
            const args = `-cpu host ${own}`;
            const on = save({ machine, args }, enable);
            assert.equal(on.args, `${args}${cpuDisplay}${managedGuestArgs(321)}${machineArgs}`,
                `${machine} ${own}: QSM adds no keyboard`);
            assert.equal(keyboards(on.args), 1, `${machine} ${own}: one USB keyboard`);
            assert.equal(save({ machine, args: on.args }, disable).args, args,
                `${machine} ${own}: disabling keeps the VM's own keyboard`);
        }
    }

    // 0.4.0 configs: the bus-less keyboard still counts as QSM's own.
    {
        const legacy = managed(321, legacyKeyboard);
        assert.equal(save({ machine: 'q35', args: legacy }, enable).args, managed(321, ehciKeyboard(3)),
            'q35: the 0.4.0 keyboard moves to ehci.0 port 3 in place, without a second one');
        assert.equal(save({ machine: 'q35', args: legacy }, disable).args, '-cpu host',
            'disabling a 0.4.0 console removes its keyboard');
        assert.equal(save({ machine: 'pc', args: legacy }, enable).args, undefined, 'i440fx: the 0.4.0 form is current');
        // VM 118 as deployed on 2026-11-10: its own keyboard plus the 0.4.0 one.
        const vm118 = '-device isa-applesmc,osk=x -smbios type=2 -device usb-kbd,bus=ehci.0,port=2 -cpu host' +
            cpuDisplay + managedGuestArgs(321) + machineArgs + legacyKeyboard +
            ' -device \'{"driver":"vfio-user-pci","id":"pvg0","bus":"pcie.0","addr":"0x5"}\'';
        const rewritten = save({ machine: 'q35', args: vm118 }, enable);
        assert.equal(rewritten.args, vm118.replace(legacyKeyboard, ''), 'the 0.4.0 keyboard next to the own one is dropped');
        assert.equal(keyboards(rewritten.args), 1, 'VM 118: one USB keyboard');
        assert.equal(save({ machine: 'q35', args: vm118 }, disable).args,
            '-device isa-applesmc,osk=x -smbios type=2 -device usb-kbd,bus=ehci.0,port=2 -cpu host' +
            ' -device \'{"driver":"vfio-user-pci","id":"pvg0","bus":"pcie.0","addr":"0x5"}\'',
            'VM 118 disable: the own keyboard stays, only QSM arguments leave');
        // A partially written 0.4.0 set gets the rest, once.
        const partial = save({ machine: 'q35', args: `-cpu host${cpuDisplay}${managedGuestArgs(321)} -machine vmport=off` }, enable);
        assert.equal(partial.args, `-cpu host${cpuDisplay}${managedGuestArgs(321)} -machine vmport=off -machine i8042=off${ehciKeyboard(3)}`);
    }

    // ehci.0 ports already used in args are skipped; PVE's tablet keeps port 1.
    {
        const storage = '-cpu host -device usb-storage,bus=ehci.0,port=3,drive=d0';
        assert.ok(save({ machine: 'q35', args: storage }, enable).args.endsWith(ehciKeyboard(4)), 'port 3 taken: port 4');
        const json = '-cpu host -device \'{"driver":"usb-storage","bus":"ehci.0","port":3}\' -device usb-host,bus=ehci.0,port=4,hostbus=1,hostport=2';
        assert.ok(save({ machine: 'q35', args: json }, enable).args.endsWith(ehciKeyboard(5)), 'ports 3, 4 taken: port 5');
        const otherBus = '-cpu host -device usb-storage,bus=ehci-2.0,port=3,drive=d0 -device usb-host,bus=xhci.0,port=3,hostbus=1,hostport=2';
        assert.ok(save({ machine: 'q35', args: otherBus }, enable).args.endsWith(ehciKeyboard(3)), 'other buses do not count');
        const busy = [3, 4, 5, 6].map((port) => ` -device usb-host,bus=ehci.0,port=${port},hostbus=1,hostport=${port}`).join('');
        assert.ok(save({ machine: 'q35', args: `-cpu host${busy}` }, enable).args.endsWith(ehciKeyboard(2)), 'last free port 2');
        const full = `-cpu host${busy} -device usb-host,bus=ehci.0,port=2,hostbus=1,hostport=9`;
        assert.ok(save({ machine: 'q35', args: full }, enable).args.endsWith(legacyKeyboard), 'a full ehci.0: default placement');
        // A managed keyboard stays on its port while that port is free...
        const onFive = managed(321, ehciKeyboard(5));
        assert.equal(save({ machine: 'q35', args: onFive }, enable).args, undefined, 'no churn of a free managed port');
        // ...and moves when an administrator puts something else there.
        const collided = `${managed(321, ehciKeyboard(3))} -device usb-storage,bus=ehci.0,port=3,drive=d0`;
        assert.equal(save({ machine: 'q35', args: collided }, enable).args,
            `${managed(321, ehciKeyboard(4))} -device usb-storage,bus=ehci.0,port=3,drive=d0`, 'a collision moves it in place');
        assert.equal(save({ machine: 'q35', args: collided }, disable).args,
            '-cpu host -device usb-storage,bus=ehci.0,port=3,drive=d0', 'disable leaves the other device');
    }

    // Audio on/off through the Audio Device dialog rewrites the managed set
    // with the VM config too.
    {
        const audioPanel = definitions.get('PVE.qsmDirect.AudioInputPanelOverlay');
        const audioWindow = { pveSelNode: { data: { vmid: 321 } },
            vmconfig: { machine: 'q35', args: managed(321, legacyKeyboard) } };
        const panel = { up: () => audioWindow, callParent: () => ({}) };
        const on = audioPanel.onGetValues.call(panel, { device: 'ich9-intel-hda', driver: 'qsm' });
        assert.ok(on.args.includes(ehciKeyboard(3).trim()) && !on.args.includes(`${legacyKeyboard} `) &&
            !on.args.endsWith(legacyKeyboard), 'the Audio dialog migrates the 0.4.0 keyboard as well');
    }

    // Machine dialog: the managed keyboard follows the machine type, since
    // QEMU refuses bus=ehci.0 on i440fx.
    {
        const machineEdit = definitions.get('PVE.qsmDirect.MachineEditOverlay');
        const machinePanel = definitions.get('PVE.qsmDirect.MachineInputPanelOverlay');
        assert.ok(machineEdit && machinePanel, 'the Machine dialog is overlaid');
        const window = { load: (options) => options.success({ result: { data: {
            machine: 'q35', args: managed(321, ehciKeyboard(3)) } } }) };
        machineEdit.initComponent.call(Object.assign(window, { callParent() { this.load({}); } }));
        assert.equal(window.qsmDirectConfig.machine, 'q35', 'the Machine dialog keeps the loaded config');
        const panelFor = (parent) => ({ up: () => window, callParent: () => ({ ...parent }) });
        assert.deepEqual(machinePanel.onGetValues.call(panelFor({ delete: 'machine' }), {}),
            { delete: 'machine', args: managed(321, legacyKeyboard) }, 'q35 -> default i440fx: bus-less keyboard');
        assert.deepEqual(machinePanel.onGetValues.call(panelFor({ machine: 'pc-i440fx-10.1' }), {}),
            { machine: 'pc-i440fx-10.1', args: managed(321, legacyKeyboard) }, 'q35 -> i440fx: bus-less keyboard');
        assert.deepEqual(machinePanel.onGetValues.call(panelFor({ machine: 'pc-q35-10.1' }), {}),
            { machine: 'pc-q35-10.1' }, 'q35 -> q35: args unchanged');
        window.qsmDirectConfig = { machine: 'pc', args: managed(321, legacyKeyboard) };
        assert.deepEqual(machinePanel.onGetValues.call(panelFor({ machine: 'q35' }), {}),
            { machine: 'q35', args: managed(321, ehciKeyboard(3)) }, 'i440fx -> q35: keyboard to ehci.0');
        window.qsmDirectConfig = { machine: 'q35', args: '-cpu host -device usb-kbd,bus=ehci.0,port=2' };
        assert.deepEqual(machinePanel.onGetValues.call(panelFor({ delete: 'machine' }), {}),
            { delete: 'machine' }, 'an administrator keyboard is never moved');
        window.qsmDirectConfig = { machine: 'q35', args: '-cpu host' };
        assert.deepEqual(machinePanel.onGetValues.call(panelFor({ machine: 'pc' }), {}), { machine: 'pc' },
            'no QSM keyboard: nothing added by the Machine dialog');
    }
    // The firmware: an OVMF VM (bios=ovmf) gets no '-machine i8042=off'.
    // OVMF's ResetSystemLib performs EfiResetWarm only through the i8042
    // (port 0x64, 0xfe) and then CpuDeadLoop(): without the controller every
    // firmware warm reset hangs the VM (VM 104, 2026-11-18). QEMU still gives
    // the keys to the USB keyboard and the pointer to the tablet. SeaBIOS
    // keeps it off. ostype is not the predicate: VM 104 (macOS) is 'l26'.
    {
        const ovmfMachineArgs = ' -machine vmport=off';
        const ovmf = (vmid, keyboard) => `-cpu host${cpuDisplay}${managedGuestArgs(vmid)}${ovmfMachineArgs}${keyboard}`;
        for (const ostype of ['other', 'l26', 'win11', undefined]) {
            const config = (args) => ({ machine: 'q35', bios: 'ovmf', ostype, args });
            const on = save(config('-cpu host'), enable);
            assert.equal(on.args, ovmf(321, ehciKeyboard(3)), `OVMF ${ostype}: vmport=off and the keyboard, no i8042=off`);
            assert.equal(save(config(on.args), enable).args, undefined, `OVMF ${ostype}: saving again changes nothing`);
            assert.equal(save(config(on.args), disable).args, '-cpu host', `OVMF ${ostype}: disabling removes it`);
        }
        // A console saved by an earlier QSM loses only its i8042=off on the next save.
        const earlier = managed(321, ehciKeyboard(3));
        assert.equal(save({ machine: 'q35', bios: 'ovmf', args: earlier }, enable).args, ovmf(321, ehciKeyboard(3)),
            'OVMF: the i8042=off an earlier QSM wrote is dropped in place');
        assert.equal(save({ machine: 'q35', bios: 'ovmf', args: earlier }, disable).args, '-cpu host',
            'OVMF: disabling an earlier console removes all of its arguments');
        // VM 118 (OVMF, its own keyboard on ehci.0 port 2): only i8042=off leaves.
        const vm118 = '-device isa-applesmc,osk=x -smbios type=2 -device usb-kbd,bus=ehci.0,port=2 -cpu host' +
            cpuDisplay + managedGuestArgs(321) + machineArgs +
            ' -device \'{"driver":"vfio-user-pci","id":"pvg0","bus":"pcie.0","addr":"0x5"}\'';
        assert.equal(save({ machine: 'q35', bios: 'ovmf', ostype: 'other', args: vm118 }, enable).args,
            vm118.replace(' -machine i8042=off', ''), 'VM 118 on OVMF: i8042=off leaves, the own keyboard stays');
        // SeaBIOS, PVE's default or explicit, keeps the PS/2 controller off.
        for (const bios of [undefined, 'seabios']) {
            assert.equal(save({ machine: 'q35', bios, args: '-cpu host' }, enable).args, managed(321, ehciKeyboard(3)),
                `${bios}: i8042=off is still added`);
        }
        // The Audio dialog rewrites the managed set with the VM's firmware too.
        const audioPanel = definitions.get('PVE.qsmDirect.AudioInputPanelOverlay');
        const audioWindow = { pveSelNode: { data: { vmid: 321 } },
            vmconfig: { machine: 'q35', bios: 'ovmf', args: earlier } };
        const on = audioPanel.onGetValues.call({ up: () => audioWindow, callParent: () => ({}) },
            { device: 'ich9-intel-hda', driver: 'qsm' });
        assert.doesNotMatch(on.args, /i8042/, 'the Audio dialog drops i8042=off on OVMF');
        assert.match(on.args, /-machine vmport=off/, 'and keeps vmport=off');
    }
    vmWindow.vmconfig = { args: '-cpu host' };
}

// Sound through PVE's own Audio Device dialog: backend "QSM Console" puts the
// overlay's sound card into args (no audio0); a stock backend takes it out.
const audioPanelOverlay = definitions.get('PVE.qsmDirect.AudioInputPanelOverlay');
const audioEditOverlay = definitions.get('PVE.qsmDirect.AudioEditOverlay');
assert.ok(audioPanelOverlay && audioEditOverlay && definitions.get('PVE.qsmDirect.HardwareViewOverlay'),
    'the Audio Device dialog and Hardware view get the QSM Console backend');
{
    const consoleArgs = '-cpu host -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=off';
    const audioWindow = { pveSelNode: { data: { vmid: 321 } }, vmconfig: { args: consoleArgs } };
    const panel = {
        up: () => audioWindow,
        callParent: ([values]) => ({ audio0: `device=${values.device},driver=${values.driver}` }),
    };
    const on = audioPanelOverlay.onGetValues.call(panel, { device: 'ich9-intel-hda', driver: 'qsm' });
    assert.ok(on.args.includes(',gl=off,audiodev=qsm-direct-audio'), 'QSM Console names the audiodev in -display');
    assert.ok(on.args.includes(managedAudioArguments.trim()), 'QSM Console adds the sound card');
    assert.equal(on.delete, undefined, 'no audio0 to delete');
    audioWindow.vmconfig = { args: on.args, audio0: 'device=AC97,driver=spice' };
    assert.equal(audioPanelOverlay.onGetValues.call(panel, { device: 'ich9-intel-hda', driver: 'qsm' }).delete,
        'audio0', 'switching a stock Audio Device to QSM Console replaces it');
    const stock = audioPanelOverlay.onGetValues.call(panel, { device: 'intel-hda', driver: 'none' });
    assert.equal(stock.audio0, 'device=intel-hda,driver=none', 'a stock backend is saved as audio0');
    assert.doesNotMatch(stock.args, /audiodev|hda-micro|intel-hda/, 'and the QSM sound card leaves args');
    assert.ok(stock.args.includes(`${consoleArgs.split(' ').slice(2).join(' ')} `), 'the console itself stays');
    audioWindow.vmconfig = { args: '-cpu host' };
    assert.throws(() => audioPanelOverlay.onGetValues.call(panel, { device: 'ich9-intel-hda', driver: 'qsm' }),
        /QSM Console audio needs QSM Display1/, 'QSM Console needs a QSM console');
}

let restoredValues;
let renderNodeDisabled;
let restoredAdapter;
const displayEdit = {
    pveSelNode: { data: { vmid: 321 } },
    load: (options) => options.success({
        result: {
            data: {
                args: '-cpu host -device virtio-vga-gl,id=qsm-direct-gpu -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD130',
            },
        },
    }),
    callParent() {
        this.load({ success: () => undefined });
    },
    setValues: (values) => { restoredValues = values; },
    down: (query) => {
        if (query === '[name=qsm_direct_rendernode]') {
            return { setDisabled: (value) => { renderNodeDisabled = value; } };
        }
        if (query === '[name=qsm_direct_effective_adapter]') {
            return { setValue: (value) => { restoredAdapter = value; } };
        }

        if (query === '[name=type]') { return { getValue: () => 'none' }; }
        assert.fail(`unexpected display field query: ${query}`);
    },
};
displayEditOverlay.initComponent.call(displayEdit);
assert.deepEqual(restoredValues, {
    qsm_direct_display1: 1,
    qsm_direct_profile: 'virgl',
    qsm_direct_rendernode: '/dev/dri/renderD130',
    qsm_direct_effective_adapter: 'QSM VirtIO-GPU (VirGL, GL) — PVE Graphic card is None',
});

assert.equal(renderNodeDisabled, false, 'reopening a configured VM must preserve the enabled render node');
assert.equal(restoredAdapter, 'QSM VirtIO-GPU (VirGL, GL) — PVE Graphic card is None',
    'reopening a VirGL VM must disclose its effective QSM adapter rather than only PVE vga=none');

let qsmDirectDisabled;
const consoleButton = {
    consoleType: 'kvm',
    nodename: 'pve-a',
    vmid: 321,
    menu: [{ text: 'noVNC' }],
    callParent: () => undefined,
    down: (query) => {
        assert.equal(query, '#qsm-direct');
        return { setDisabled: (value) => { qsmDirectDisabled = value; } };
    },
};
consoleOverlay.initComponent.call(consoleButton);
assert.equal(consoleButton.itemId, 'qsm-direct-console-button');
assert.equal(consoleButton.menu.at(-1).itemId, 'qsm-direct');
assert.equal(consoleButton.menu.at(-1).disabled, true, 'unconfigured VMs must not offer QSM Direct');
consoleOverlay.setEnableQsmDirect.call(consoleButton, true);
assert.equal(qsmDirectDisabled, false, 'a configured VM enables QSM Direct explicitly');

let qsmDirectEnabled;
const configuredConsole = { xtype: 'pveNoVncConsole', itemId: 'console' };
globalThis.Proxmox = {
    Utils: {
        API2Request: (request) => {
            assert.equal(request.method, 'GET');
            assert.equal(request.url, '/nodes/pve-a/qemu/321/config');
            request.success({
                result: {
                    data: {
                        args: '-device virtio-vga-gl,id=qsm-direct-gpu -display dbus,addr=unix:path=/run/qsm-pve-direct/321/qemu-display1.bus,gl=on,rendernode=/dev/dri/renderD128',
                    },
                },
            });
        },
    },
};
qemuConfigOverlay.initComponent.call({
    pveSelNode: { data: { node: 'pve-a', vmid: 321 } },
    savedItems: { console: configuredConsole },
    callParent: () => undefined,
    down: (query) => {
        assert.equal(query, '#qsm-direct-console-button');
        return { setEnableQsmDirect: (value) => { qsmDirectEnabled = value; } };
    },
});
assert.equal(qsmDirectEnabled, true, 'only the managed Display1 argument enables QSM Direct');
assert.equal(configuredConsole.xtype, 'pveQsmDirectConsole',
    'the existing Console card, not a new navigation item, selects QSM Direct');
assert.equal(configuredConsole.itemId, 'console', 'the stock Console card identity is preserved');

let delayedRefresh;
let delayedEnabled;
const delayedConsole = { xtype: 'pveNoVncConsole', itemId: 'console' };
qemuConfigOverlay.initComponent.call({
    pveSelNode: { data: { node: 'pve-a', vmid: 321 } },
    savedItems: { console: delayedConsole },
    callParent: () => undefined,
    down: () => delayedRefresh ? { setEnableQsmDirect: (value) => { delayedEnabled = value; } } : null,
    on: (event, callback, scope, options) => {
        assert.equal(event, 'afterrender');
        assert.equal(scope.pveSelNode.data.vmid, 321);
        assert.deepEqual(options, { single: true });
        delayedRefresh = callback;
    },
});
assert.equal(typeof delayedRefresh, 'function', 'a late Console button must be refreshed after rendering');
delayedRefresh();
assert.equal(delayedEnabled, true, 'the first VM view must enable QSM Direct without a page reload');
assert.equal(delayedConsole.xtype, 'pveQsmDirectConsole',
    'the existing Console card must switch even while the toolbar is rendered late');

// External display: a qdev-host vfio-user device serves Display1 itself (the
// shapes of VM 104 and 118: vga none, no QEMU -display, the device in args).
// The terminal service checks the device's qdev-host unit; the entry follows
// the config shape only, and never for another display next to it.
{
    const savedRequest = Proxmox.Utils.API2Request;
    const pvg = (vmid, id = 'pvg0') => ` -device '{"driver":"vfio-user-pci","id":"${id}","bus":"pcie.0","addr":"0x5",`
        + `"socket":{"type":"unix","path":"/run/qdev-host/${vmid}-${id}/vfio.sock"},`
        + '"romfile":"/opt/apple-virgl/roms/ApplePVG-stock-eeee.rom"}\'';
    const vm104 = '-cpu Skylake-Client-v4,vendor=GenuineIntel -device qemu-xhci -device usb-kbd -device usb-tablet'
        + managedGuestArgs(104) + managedDirectInputArguments + pvg(104);
    const vm118 = '-smbios type=2 -device usb-kbd,bus=ehci.0,port=2 -global vmware-svga.vgamem_mb=1'
        + managedGuestArgs(118) + ' -machine vmport=off -machine i8042=off' + pvg(118);
    const extAudioBackend = ' -audiodev dbus,id=qsm-direct-audio,in.frequency=48000,in.channels=2,out.frequency=48000,'
        + 'out.channels=2 -device usb-audio,id=qsm-direct-usb-audio,bus=usb-bus.0,port=4,audiodev=qsm-direct-audio';
    const audioDisplay = ' -display dbus,p2p=yes,audiodev=qsm-direct-audio';
    const extAudio = extAudioBackend + audioDisplay;
    for (const [vmid, config, expected, why] of [
        [104, { vga: 'none', args: vm104 }, true, 'VM 104'],
        [118, { vga: 'none', args: vm118 }, true, 'VM 118 without QEMU\'s own -display'],
        [104, { vga: 'type=none', args: vm104 }, true, 'type=none'],
        [104, { vga: 'none', args: vm104.replace(pvg(104), ' -device vfio-user-pci,id=pvg0,socket.type=unix,'
            + 'socket.path=/run/qdev-host/104-pvg0/vfio.sock') }, true, 'key=value device form'],
        [104, { args: vm104 }, false, 'PVE default Standard VGA'],
        [104, { vga: 'std', args: vm104 }, false, 'PVE Standard VGA'],
        [104, { vga: 'none', args: vm104.replace(pvg(104), pvg(105)) }, false, 'another VM\'s device'],
        [104, { vga: 'none', args: vm104.replace(pvg(104), '') }, false, 'no qdev-host device'],
        [104, { vga: 'none', args: vm104 + ' -device vmware-svga,id=v' }, false, 'another adapter'],
        [104, { vga: 'none', args: vm104 + ' -device \'{"driver":"virtio-vga","id":"v"}\'' }, false, 'JSON adapter'],
        [104, { vga: 'none', args: vm104 + ' -vga std' }, false, '-vga'],
        [104, { vga: 'none', args: vm104 + ' -display gtk' }, false, 'a QEMU display'],
        [104, { vga: 'none', 'dbus-display': 1, args: vm104 }, false, 'the shared display bus'],
        [104, { vga: 'none' }, false, 'no args'],
        // QSM sound on the external profile (VM 145/104/118 shapes): exactly one
        // audio-only p2p display naming QSM's one dbus audiodev; the terminal
        // accepts the same shape (qsm_direct_terminal EXTERNAL_AUDIO_DISPLAY).
        [104, { vga: 'none', args: vm104 + extAudio }, true, 'VM 104 with QSM sound'],
        [118, { vga: 'none', args: vm118 + extAudio }, true, 'VM 118 with QSM sound'],
        [145, { vga: 'none', args: vm104.replace(pvg(104), pvg(145)).replaceAll('/104/', '/145/') + ' -audiodev '
            + 'dbus,id=qsm-direct-audio,in.frequency=48000,in.channels=2,out.frequency=48000,out.channels=2'
            + ' -device qemu-xhci,id=qsm-xhci,bus=pci.2,addr=0xc'
            + ' -device usb-audio,id=qsm-direct-usb-audio,bus=qsm-xhci.0,port=1,audiodev=qsm-direct-audio'
            + audioDisplay }, true, 'VM 145 with QSM sound on its own xHCI'],
        [104, { vga: 'none', args: vm104 + audioDisplay }, false, 'an audio-only display without QSM\'s audiodev'],
        [104, { vga: 'none', args: vm104 + extAudio + audioDisplay }, false, 'a second audio-only display'],
        [104, { vga: 'none', args: vm104 + extAudioBackend + extAudio }, false, 'two QSM dbus audiodevs'],
        [104, { vga: 'none', args: vm104 + extAudioBackend + ' -display dbus,p2p=yes' }, false,
            'a p2p display without audiodev'],
        [104, { vga: 'none', args: vm104 + extAudioBackend + ' -display dbus,p2p=yes,audiodev=other' }, false,
            'another audiodev name'],
        [104, { vga: 'none', args: vm104 + extAudio + ',gl=on' }, false, 'a p2p display with GL'],
        [104, { vga: 'none', args: vm104 + extAudioBackend
            + ' -display dbus,addr=unix:path=/run/other/104/qemu.bus,audiodev=qsm-direct-audio' },
            false, 'an addressed dbus display'],
        [104, { vga: 'none', args: vm104 + extAudio + ' -display gtk' }, false, 'another display next to the audio one'],
        [104, { vga: 'std', args: vm104 + extAudio }, false, 'PVE Standard VGA with QSM sound'],
    ]) {
        Proxmox.Utils.API2Request = request => request.success({ result: { data: config } });
        let available;
        qemuConfigOverlay.initComponent.call({
            pveSelNode: { data: { node: 'pve-a', vmid } },
            callParent: () => undefined,
            down: () => ({ setEnableQsmDirect: value => { available = value; } }),
        });
        assert.equal(available, expected, why);
    }
    Proxmox.Utils.API2Request = savedRequest;
    const panel = { up: () => ({ vmconfig: { vga: 'none', args: vm104 }, pveSelNode: { data: { vmid: 104 } } }) };
    for (const profile of ['virgl', 'cpu']) {
        assert.throws(() => displayOverlay.onGetValues.call(panel, {
            type: profile === 'cpu' ? 'std' : 'none', qsm_direct_display1: 1, qsm_direct_profile: profile,
            qsm_direct_rendernode: '/dev/dri/renderD128',
        }), /qdev-host device/, `QSM Display1 (${profile}) must not add a second display to an external one`);
    }
}

// Switching only the PVE web UI must retain consoles for running native VMs
// and must not add a second -display when their VGA dialog is saved.
{
    const savedRequest = Proxmox.Utils.API2Request;
    for (const [config, expected] of [
        [{ 'dbus-display': 1, vga: 'virtio-gl,rendernode=/dev/dri/renderD128' }, true],
        [{ 'dbus-display': '1', vga: 'std' }, true],
        [{ 'dbus-display': 0, vga: 'virtio-gl' }, false],
        [{ 'dbus-display': 1, vga: 'none' }, false],
    ]) {
        Proxmox.Utils.API2Request = request => request.success({ result: { data: config } });
        let available;
        qemuConfigOverlay.initComponent.call({
            pveSelNode: { data: { node: 'pve-a', vmid: 321 } },
            callParent: () => undefined,
            down: () => ({ setEnableQsmDirect: value => { available = value; } }),
        });
        assert.equal(available, expected);
    }
    Proxmox.Utils.API2Request = savedRequest;
    const config = { 'dbus-display': 1, vga: 'virtio-gl', args: '-cpu host' };
    const stock = { vga: 'virtio-gl,rendernode=/dev/dri/renderD130' };
    const result = displayOverlay.onGetValues.call({
        up: () => ({ vmconfig: config }),
        callParent: () => stock,
    }, { type: 'virtio-gl', qsm_direct_display1: 1 });
    assert.equal(result, stock, 'shared displays retain stock VGA serialization without private args');
    let loaded = 0;
    const hidden = [];
    displayEditOverlay.initComponent.call({
        load: options => options.success({ result: { data: config } }),
        callParent() { this.load({ success: () => { loaded++; } }); },
        down: query => ({ setDisabled: value => assert.equal(value, true), hide: () => hidden.push(query) }),
    });
    assert.equal(loaded, 1);
    assert.equal(hidden.length, 4, 'private-display controls are hidden for shared displays');
    let choice;
    audioEditOverlay.initComponent.call({
        load: options => options.success({ result: { data: { ...config, audio0: 'device=ich9-intel-hda,driver=dbus' } } }),
        callParent() { this.load({ success: () => { loaded++; } }); },
        down: () => ({ getStore: () => ({ getById: () => null, add: value => { choice = value; } }) }),
    });
    assert.equal(choice.key, 'dbus', 'the existing native audio backend remains selectable');
    assert.equal(loaded, 2);
}

// Cross-VM console selection. PVE remembers the active sub-tab globally
// (kvmtab), so switching from another VM whose Console tab is open activates
// the new VM's console card inside PVE.panel.Config.initComponent — via
// insertNodes() -> activateCard() — before PVE.qemu.Config's callParent()
// returns and the later xtype swap runs. The QEMU console xtype must therefore
// already be the QSM selector by the time insertNodes stores it in savedItems,
// or a managed VM reached from another VM's console renders stock noVNC.
const panelConfigOverlay = definitions.get('PVE.qsmDirect.PanelConfigConsoleOverlay');
assert.ok(panelConfigOverlay, 'PVE.panel.Config must rewrite the QEMU console card before it is activated');
assert.equal(typeof panelConfigOverlay.insertNodes, 'function',
    'the fix must hook insertNodes, which runs before any card is activated');
{
    const qemuConsole = { itemId: 'console', xtype: 'pveNoVncConsole', consoleType: 'kvm', vmid: 321 };
    const summary = { itemId: 'summary', xtype: 'pveGuestSummary' };
    let forwarded = null;
    panelConfigOverlay.insertNodes.call({ callParent: (args) => { forwarded = args[0]; } },
        [summary, qemuConsole]);
    assert.equal(qemuConsole.xtype, 'pveQsmDirectConsole',
        'the QEMU KVM console must become the QSM selector during insertNodes, before activation');
    assert.equal(summary.xtype, 'pveGuestSummary', 'non-console cards must be left untouched');
    assert.ok(forwarded && forwarded[1] === qemuConsole,
        'insertNodes must forward the same items to callParent so PVE still builds the menu');
    // The LXC console (consoleType 'lxc') must keep stock noVNC.
    const lxcConsole = { itemId: 'console', xtype: 'pveNoVncConsole', consoleType: 'lxc', vmid: 321 };
    panelConfigOverlay.insertNodes.call({ callParent: () => undefined }, [lxcConsole]);
    assert.equal(lxcConsole.xtype, 'pveNoVncConsole', 'the LXC console must not be rewritten');
}

console.log('QSM_DIRECT_PVE_UI_OVERLAY_OK');

// A TLS/network failure must remain unavailable until an authenticated
// retry succeeds. The render event can precede the failed fetch result.
{
    const lxcOverlay = definitions.get('PVE.qsmDirect.LxcConfigOverlay');
    const originalFetch = globalThis.fetch;
    globalThis.window = { Proxmox: { UserName: 'tester@pve' } };
    globalThis.Proxmox.UserName = 'tester@pve';
    globalThis.Ext.util = { Cookies: { get: () => 'test-ticket' } };
    globalThis.location = { hostname: 'pve-a' };
    let finishRequest, requestCount = 0, afterRender, beforeShow;
    let rendered = false, enabled, hintHidden, hintDisabled, hintText;
    globalThis.fetch = (url, options) => {
        requestCount += 1;
        assert.equal(url, 'https://pve-a:8007/nodes/pve-a/lxc/105/qsm-direct-settings');
        assert.equal(options.headers.Authorization, 'Bearer test-ticket');
        assert.equal(options.credentials, 'omit');
        assert.ok(options.signal, 'availability checks must have a bounded timeout');
        return new Promise((resolve, reject) => { finishRequest = { resolve, reject }; });
    };
    const hint = {
        setHidden: value => { hintHidden = value; },
        setDisabled: value => { hintDisabled = value; },
        setText: value => { hintText = value; },
        setTooltip: () => undefined,
    };
    const menu = { on: (event, callback) => {
        assert.equal(event, 'beforeshow'); beforeShow = callback;
    } };
    const button = {
        setEnableQsmDirect: value => { enabled = value; },
        down: () => hint,
        getMenu: () => menu,
    };
    const view = {
        pveSelNode: { data: { node: 'pve-a', vmid: 105 } },
        callParent: () => undefined,
        down: () => rendered ? button : null,
        on: (event, callback) => { assert.equal(event, 'afterrender'); afterRender = callback; },
    };
    try {
        lxcOverlay.initComponent.call(view);
        assert.equal(typeof afterRender, 'function', 'install render hook before the probe settles');
        rendered = true; afterRender();
        finishRequest.reject(new TypeError('TLS/network failed'));
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(enabled, false);
        assert.equal(hintHidden, false);
        assert.equal(hintDisabled, false, 'network failure must offer a certificate/network check');
        beforeShow(); beforeShow();
        assert.equal(requestCount, 2, 'opening the menu retries once and coalesces concurrent probes');
        finishRequest.resolve({ ok: false, status: 403 });
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(enabled, false, 'a failed permission check must not enable a console');
        assert.equal(hintDisabled, true);
        assert.match(hintText, /access denied/);
        beforeShow();
        finishRequest.resolve({ ok: true, json: async () => ({ data: {} }) });
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(enabled, true, 'a successful authenticated retry enables QSM without reloading');
        assert.equal(hintHidden, true);
        beforeShow(); assert.equal(requestCount, 3, 'available menus do not need repeat probes');
        view.destroyed = true; enabled = false;
        // Also cover late failure callbacks after navigation away.
        const abandoned = { ...view, destroyed: false, down: () => {
            assert.fail('destroyed view must not update components');
        } };
        abandoned.down = () => null;
        lxcOverlay.initComponent.call(abandoned);
        abandoned.destroyed = true;
        abandoned.down = () => { assert.fail('destroyed view must not update components'); };
        finishRequest.reject(new TypeError('network failed'));
        await new Promise(resolve => setImmediate(resolve));
    } finally {
        globalThis.fetch = originalFetch;
    }
}

// A dead WebRTC transport is not proof that the QEMU process stopped.
const lifecycleStart = source.indexOf('let transportEndPending = false;');
const lifecycleEnd = source.indexOf("popup.addEventListener('beforeunload'", lifecycleStart);
assert.ok(lifecycleStart >= 0 && lifecycleEnd > lifecycleStart);
const lifecycleFactory = new Function('env', `
    let closed = false;
    const { status, toolbar, document, popup, apiValue, vmStatusUrl, gettext, VIEWER } = env;
    const close = () => { closed = true; env.closed += 1; };
    const closeSurface = () => { env.surfaceClosed += 1; };
    ${source.slice(lifecycleStart, lifecycleEnd)}
    return closeForStoppedVm;
`);
for (const result of [{ status: 'running' }, { status: 'stopped' }, null]) {
    const env = {
        status: { style: {} }, toolbar: { style: {}, append: () => { env.retries += 1; } },
        document: { createElement: () => ({ style: {}, addEventListener: () => undefined }) },
        popup: { location: { reload: () => undefined } },
        vmStatusUrl: () => '/webrtcstatus', gettext: text => text, VIEWER: true,
        closed: 0, surfaceClosed: 0, retries: 0,
        apiValue: async () => { if (result === null) { throw Error('network unavailable'); } return result; },
    };
    const ended = lifecycleFactory(env);
    await Promise.all([ended(), ended()]);
    assert.equal(env.closed, 1, 'several shutdown events must retire the peer only once');
    assert.equal(env.surfaceClosed, result?.status === 'stopped' ? 1 : 0);
    assert.equal(env.retries, result?.status === 'stopped' ? 0 : 1);
    assert.equal(env.status.textContent.includes('was stopped'), result?.status === 'stopped',
        'only a confirmed stopped VM may be described as stopped');
}

const iceStart = source.indexOf('const waitForIce = (peer)');
const iceEnd = source.indexOf('\n    // The SDP exchange', iceStart);
const iceFactory = new Function('window', 'gettext', `${source.slice(iceStart, iceEnd)}; return waitForIce;`);
for (const complete of [true, false]) {
    let timer, listener, resolved = false, removed = 0;
    const clock = { setTimeout: callback => { timer = callback; return 1; }, clearTimeout: () => undefined };
    const peer = {
        iceGatheringState: 'new', localDescription: { sdp: '' },
        addEventListener: (_name, callback) => { listener = callback; },
        removeEventListener: () => { removed += 1; },
    };
    const gather = iceFactory(clock, text => text)(peer).then(() => { resolved = true; });
    peer.iceGatheringState = 'gathering'; listener();
    await Promise.resolve();
    assert.equal(resolved, false, 'starting ICE gathering must not submit a candidate-free offer');
    if (complete) {
        peer.iceGatheringState = 'complete'; listener(); await gather;
        assert.equal(resolved, true);
    } else {
        timer(); await assert.rejects(gather, /browser could not prepare a WebRTC/);
    }
    assert.equal(removed, 1, 'the ICE listener must be cleaned up on completion or timeout');
}

// With the common PVE platform, the LXC availability probe must never
// read a bearer ticket or contact the legacy HTTPS service.
{
    const nativeDefinitions = new Map();
    const seen = [];
    const nativeContext = {
        gettext: text => text, AbortSignal, URLSearchParams,
        window: {},
        PVE: { Utils: { openWebRTCViewer: () => undefined } },
        Proxmox: { CSRFPreventionToken: 'test-csrf' },
        Ext: {
            define: (name, body) => nativeDefinitions.set(name, body),
            util: { Cookies: { get: () => assert.fail('native LXC must use the PVE session') } },
        },
        fetch: async (url, options) => {
            seen.push({ url, options });
            return { ok: true, json: async () => ({ data: { codec: 'auto', encoder: 'auto' } }) };
        },
    };
    vm.runInNewContext(source, nativeContext);
    let enabled = false;
    const menu = { on: () => undefined };
    const button = { down: () => null, getMenu: () => menu,
        setEnableQsmDirect: value => { enabled = value; } };
    nativeDefinitions.get('PVE.qsmDirect.LxcConfigOverlay').initComponent.call({
        callParent: () => undefined,
        pveSelNode: { data: { node: 'pve-a', vmid: 105 } },
        down: () => button, on: () => undefined,
    });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(enabled, true);
    assert.equal(seen.length, 1);
    assert.equal(seen[0].url, '/api2/json/nodes/pve-a/lxc/105/webrtcsettings');
    assert.equal(seen[0].options.credentials, 'same-origin');
    assert.equal(seen[0].options.headers, undefined);
}
