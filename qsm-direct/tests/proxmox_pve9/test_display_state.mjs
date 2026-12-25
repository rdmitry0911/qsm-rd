// A console that never reads the decoded picture back, and the guest size it
// asks for.
//
// LG webOS Chromium (github.com/sarahahzub/WebOS-Chromium, patch 0108) sends
// WebRTC H.264/VP9 to the TV's own decoder and shows it on the video plane.
// Once a page reads a picture (canvas drawImage, MediaStreamTrackProcessor,
// ...) the stream is decoded in software until it ends.  The sleep hint
// therefore comes from the worker (qsm_display_state); only a bridge that sends
// none has the picture sampled.  That TV browser also runs at a 1.5 device
// scale factor: its 1280x720 CSS page is 1920x1080 screen pixels, which the
// 'pixels' guest size asks for.
//
// Runs the console's own code with fake timers.
import assert from 'node:assert/strict';
import fs from 'node:fs';

const source = fs.readFileSync(new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js', import.meta.url), 'utf8');
const part = (a, b) => {
    const start = source.indexOf(a);
    assert.ok(start >= 0, `console source lacks ${a}`);
    const end = source.indexOf(b, start);
    assert.ok(end > start, `console source lacks ${b} after ${a}`);
    return source.slice(start, end);
};

// ---- Sleep hint --------------------------------------------------------------
const monitor = new Function('env', `
const {clock, popup, status, counters} = env;
const Date = { now: () => clock.now };
const gettext = (text) => text;
const GUEST_SLEEP_HINT_MS = 4000;
const revealToolbar = () => { counters.reveals += 1; };
const updateMediaStatus = () => { counters.updates += 1; status.textContent = 'Connected'; };
const guestFrameIsDark = () => { counters.reads += 1; return env.picture; };
let closed = false, livenessTimer = null, darkFrameSince = null, guestAsleepHint = false, lastInputSentAt = -1e9;
let displayStateKnown = false, displayDark = null, livenessStartedAt = 0;
const DISPLAY_STATE_GRACE_MS = 3000;
${part('        const acceptDisplayState = (message) => {', '        const updateMediaStatus = () => {')}
return { acceptDisplayState, startLivenessMonitor, asleep: () => guestAsleepHint,
    input: () => { lastInputSentAt = clock.now; } };
`);

const harness = () => {
    const clock = { now: 100000 };
    const intervals = new Map();
    let serial = 0;
    const popup = {
        setInterval(fn, ms) { serial += 1; intervals.set(serial, { fn, ms, next: clock.now + ms }); return serial; },
        clearInterval(id) { intervals.delete(id); },
    };
    const status = { textContent: 'Connected' };
    const counters = { reveals: 0, updates: 0, reads: 0 };
    const env = { clock, popup, status, counters, picture: null };
    const console = monitor(env);
    const advance = (ms) => {
        const until = clock.now + ms;
        for (;;) {
            const due = [...intervals.values()].filter(t => t.next <= until).sort((a, b) => a.next - b.next)[0];
            if (!due) { break; }
            clock.now = due.next; due.next += due.ms; due.fn();
        }
        clock.now = until;
    };
    return { ...console, env, clock, status, counters, advance };
};
const ASLEEP = 'Guest display looks asleep. Move the mouse or press a key here to wake it.';

// The worker's state: no picture is read, the hint follows it.
{
    const h = harness();
    h.acceptDisplayState({ op: 'qsm_display_state', version: 1, dark: null });
    h.startLivenessMonitor();
    h.advance(10000);
    assert.equal(h.asleep(), false, 'an unknown state is no sleep');
    h.acceptDisplayState({ op: 'qsm_display_state', version: 1, dark: true });
    h.advance(3000);
    assert.equal(h.asleep(), false, 'a black picture shorter than the hint time is a mode switch');
    h.advance(1000);
    assert.equal(h.asleep(), true);
    assert.equal(h.status.textContent, ASLEEP);
    assert.equal(h.counters.reveals, 1);
    h.acceptDisplayState({ op: 'qsm_display_state', version: 1, dark: false });
    assert.equal(h.asleep(), false, 'a lit picture ends the hint at once');
    assert.equal(h.counters.updates, 1);
    assert.equal(h.counters.reads, 0, 'the decoded picture is never read back');
}
// Fresh input explains a black picture: no hint until input stops for 5 s.
{
    const h = harness();
    h.acceptDisplayState({ op: 'qsm_display_state', version: 1, dark: true });
    h.startLivenessMonitor();
    h.advance(3500); h.input();
    h.advance(3000);
    assert.equal(h.asleep(), false);
    h.advance(2500);
    assert.equal(h.asleep(), true);
}
// Malformed states change nothing.
{
    const h = harness();
    h.startLivenessMonitor();
    for (const message of [{ version: 2, dark: true }, { version: 1, dark: 1 }, { version: 1 }]) {
        h.acceptDisplayState({ op: 'qsm_display_state', ...message });
    }
    h.env.picture = false;
    h.advance(2000);
    assert.equal(h.counters.reads, 0, 'within the grace time nothing is read');
    h.advance(2000);
    assert.ok(h.counters.reads > 0, 'malformed states are no state: an older bridge is sampled');
}
// An older bridge sends no state: the picture is sampled after the grace time.
{
    const h = harness();
    h.env.picture = true;
    h.startLivenessMonitor();
    h.advance(2999);
    assert.equal(h.counters.reads, 0);
    h.advance(1);
    assert.equal(h.counters.reads, 1);
    h.advance(4000);
    assert.equal(h.asleep(), true);
    // A state that arrives late takes over for good.
    h.acceptDisplayState({ op: 'qsm_display_state', version: 1, dark: false });
    const reads = h.counters.reads;
    h.advance(10000);
    assert.equal(h.counters.reads, reads);
    assert.equal(h.asleep(), false);
}

// ---- Guest display size ------------------------------------------------------
const sizes = new Function(`
${part('    const GUEST_SIZES = ', '\n')}
${part('    const dimensions = (video, fps', '    // kind: ')}
return { GUEST_SIZES, dimensions };
`)();
const video = (width, height, devicePixelRatio) => ({
    getBoundingClientRect: () => ({ width, height }),
    ownerDocument: { defaultView: { devicePixelRatio } },
});
{
    const { GUEST_SIZES, dimensions } = sizes;
    const tv = video(1280, 720, 1.5);
    assert.deepEqual(dimensions(tv, 60), { width: 1280, height: 720, fps: 60 }, 'the default stays the CSS size');
    assert.deepEqual(dimensions(tv, 60, 'window'), { width: 1280, height: 720, fps: 60 });
    assert.deepEqual(dimensions(tv, 30, 'pixels'), { width: 1920, height: 1080, fps: 30 },
        'the TV browser\'s 1280x720 page is its 1920x1080 plane');
    assert.deepEqual(dimensions(tv, 60, '3840x2160'), { width: 3840, height: 2160, fps: 60 });
    // Odd and fractional sizes become even; tiny or missing ratios fall back.
    assert.deepEqual(dimensions(video(1271.6, 655.4, 1.25), 60, 'pixels'), { width: 1588, height: 818, fps: 60 });
    assert.deepEqual(dimensions(video(1273, 657, 1), 60), { width: 1272, height: 656, fps: 60 });
    assert.deepEqual(dimensions(video(800, 600, undefined), 60, 'pixels'), { width: 800, height: 600, fps: 60 });
    assert.deepEqual(dimensions(video(10, 10, 2), 60, 'pixels'), { width: 64, height: 64, fps: 60 });
    assert.ok(GUEST_SIZES.every(size => size === 'window' || size === 'pixels' || /^\d+x\d+$/.test(size)));
    for (const size of GUEST_SIZES.filter(size => /^\d+x\d+$/.test(size))) {
        const [width, height] = size.split('x').map(Number);
        assert.ok(width % 2 === 0 && height % 2 === 0 && width * height <= 3840 * 2160, size);
    }
}
// The choice is kept with the other console settings and asked for at once.
assert.match(source, /if \(GUEST_SIZES\.includes\(stored\.guestSize\)\) \{ settings\.guestSize = stored\.guestSize; \}/);
assert.match(source, /const value = dimensions\(video, sessionFps, settings\.guestSize\);/);
assert.match(source, /const requestSize = dimensions\(video, sessionFps, settings\.guestSize\);/);
assert.match(source, /settings\.guestSize = guestSizeInput\.value;\s*applyConsoleSettings\(\);\s*resizeConsole\(true\);/);

// ---- The worker's own decoder serves only Exact UI ---------------------------
assert.match(source, /receiveFeedback\.decode\(!closed && settings\.exactUi && !exactUiFailed && popup\.QSM_DIRECT_DECODE !== false &&/,
    'without Exact UI the stream is decoded once, by the browser');

console.log('QSM_DISPLAY_STATE_OK');
