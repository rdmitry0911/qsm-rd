// Exercise the real cursor renderer with native, hidden and touch cursor states,
// and the guest cursor modes (picture, drawn, local, auto with its trial).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js', import.meta.url), 'utf8');
const part = (a, b) => {
    const begin = source.indexOf(a);
    const end = source.indexOf(b, begin);
    assert.ok(begin > 0 && end > begin, `console source lacks ${a} ... ${b}`);
    return source.slice(begin, end);
};
const renderer = part('        const placeGuestCursor = () => {', '        const acceptGuestCursorShape =');
// The console's own mode choice (user agent check and trial), without its trial factory call.
const modeEnd = "'drawn' : 'picture';";
const modeSource = (part('        const cursorPictureUnsafe =', modeEnd) + modeEnd)
    .replace(/\n\s*const cursorPictureTrial = createCursorPictureTrial\([^\n]*\n/, '\n');
assert.match(modeSource, /const guestCursorMode = /);
const trialSource = part('    const CURSOR_PICTURE_PROOF_MOVES =', '    const writeConsoleSettings =');

const memoryStorage = () => {
    const items = new Map();
    return {
        items,
        getItem: (key) => items.has(key) ? items.get(key) : null,
        setItem: (key, value) => { items.set(key, String(value)); },
        removeItem: (key) => { items.delete(key); },
    };
};
const loadTrial = (storage, clock) => vm.runInNewContext(
    `const CURSOR_PICTURE_STORAGE_KEY = 'qsm-direct-cursor-picture-v1';\n${trialSource}\ncreateCursorPictureTrial(storage, () => clock.now);`,
    { storage, clock });

const style = () => ({ display: '', cursor: '' });
const DESKTOP_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36';
const WEBOS_UA = 'Mozilla/5.0 (Web0S; Linux/SmartTV) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36 WebAppManager';
const makeContext = (settings, trial, userAgent = DESKTOP_UA) => {
    const context = vm.createContext({
        popup: { navigator: { userAgent } },
        latestGuestCursor: { visible: true, shape_id: 7, x: 90, y: 80 },
        guestCursorShapes: new Map([[7, { cursor_url: 'data:image/png;base64,fixture', width: 32, height: 32, hotspot_x: 3, hotspot_y: 5 }]]),
        remoteVideoWidth: () => 1280, remoteVideoHeight: () => 800,
        video: { videoWidth: 1280, videoHeight: 800, style: style() },
        guestCursor: { style: style() }, guestPointer: { style: style() },
        appliedGuestCursor: 'default', usingTouchInput: false,
        lastSentGuestX: 200, lastSentGuestY: 300,
        pointerInVideo: null,
        viewMetrics: () => ({ contain: 1 }), zoomScale: 1,
        guestToScreen: (x, y) => ({ x, y }),
        settings, cursorPictureTrial: trial,
        CSS_CURSOR_PICTURE_EDGE: 64,
        hideGuestCursor() {
            context.guestPointer.style.display = 'none';
            context.appliedGuestCursor = 'default';
            context.video.style.cursor = 'default';
        },
    });
    vm.runInContext(`${modeSource}
${renderer}
globalThis.renderCursor = placeGuestCursor;
globalThis.modeOf = guestCursorMode;`, context);
    return context;
};

// ---- Picture (the desktop default) and touch ---------------------------------
{
    const clock = { now: 1000 };
    const context = makeContext({ guestCursor: 'picture' }, loadTrial(memoryStorage(), clock));
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'url("data:image/png;base64,fixture") 3 5, default');
    // Moving the local mouse must not wait for a returned guest position.
    context.latestGuestCursor.x = 950;
    context.renderCursor();
    assert.equal(context.guestPointer.style.display, 'none');
    context.latestGuestCursor.visible = false;
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'none', 'explicitly hidden guest cursor must hide the OS cursor');
    context.latestGuestCursor.visible = true;
    context.renderCursor();
    assert.match(context.video.style.cursor, /^url/);
    // Over 64 pixels the picture is the browser's arrow, as before.
    context.guestCursorShapes.set(9, { cursor_url: 'data:image/png;base64,big', width: 56, height: 80, hotspot_x: 10, hotspot_y: 10 });
    context.latestGuestCursor.shape_id = 9;
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'default', 'a Retina shape is never a CSS cursor picture');
    context.latestGuestCursor.shape_id = 7;
    context.renderCursor();
    assert.match(context.video.style.cursor, /^url/);
    context.usingTouchInput = true;
    context.renderCursor();
    assert.equal(context.guestPointer.style.left, '197px', 'touch sprite follows the most recent local input');
    assert.equal(context.guestPointer.style.top, '295px');
    context.latestGuestCursor.visible = false;
    context.renderCursor();
    assert.equal(context.guestPointer.style.display, 'none');
    context.latestGuestCursor = null;
    context.usingTouchInput = false;
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'default', 'missing metadata retains the normal fallback');
}

// ---- Drawn: no cursor picture, the shape follows the local pointer -----------
{
    const context = makeContext({ guestCursor: 'drawn' }, loadTrial(memoryStorage(), { now: 0 }));
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'none', 'the browser pointer is hidden over the video');
    assert.equal(context.guestPointer.style.display, 'none', 'nothing is drawn before the pointer is over the video');
    context.pointerInVideo = { x: 400, y: 250 };
    context.renderCursor();
    assert.equal(context.guestPointer.style.display, 'block');
    assert.equal(context.guestPointer.style.left, '397px', 'the hotspot sits under the pointer');
    assert.equal(context.guestPointer.style.top, '245px');
    assert.equal(context.guestPointer.style.width, '32px', 'at contain 1 the shape keeps its pixels');
    assert.equal(context.guestPointer.style.backgroundImage, 'url("data:image/png;base64,fixture")');
    // A 4K guest in a 1280-wide window: the shape is scaled with the picture,
    // a Retina guest's 56x80 arrow included, with its hotspot under the pointer.
    context.viewMetrics = () => ({ contain: 0.5 });
    context.guestCursorShapes.set(8, { cursor_url: 'data:image/png;base64,retina', width: 56, height: 80, hotspot_x: 10, hotspot_y: 10 });
    context.latestGuestCursor.shape_id = 8;
    context.renderCursor();
    assert.equal(context.guestPointer.style.width, '28px');
    assert.equal(context.guestPointer.style.height, '40px');
    assert.equal(context.guestPointer.style.left, '395px');
    assert.equal(context.guestPointer.style.top, '245px');
    context.viewMetrics = () => ({ contain: 1 });
    context.latestGuestCursor.shape_id = 7;
    assert.doesNotMatch(context.video.style.cursor, /url/, 'a drawn cursor never sets a cursor picture');
    context.pointerInVideo = null;
    context.renderCursor();
    assert.equal(context.guestPointer.style.display, 'none', 'leaving the video hides the drawn cursor');
    context.latestGuestCursor.visible = false;
    context.pointerInVideo = { x: 10, y: 10 };
    context.renderCursor();
    assert.equal(context.guestPointer.style.display, 'none', 'a hidden guest cursor is not drawn');
    assert.equal(context.video.style.cursor, 'none');
}

// ---- Local: the browser's own pointer, guest shapes ignored -------------------
{
    const context = makeContext({ guestCursor: 'local' }, loadTrial(memoryStorage(), { now: 0 }));
    context.pointerInVideo = { x: 400, y: 250 };
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'default');
    assert.equal(context.guestPointer.style.display, 'none');
}

// ---- Auto: a trial note before the first picture; a death leaves it ----------
{
    const storage = memoryStorage();
    const clock = { now: 5000 };
    const trial = loadTrial(storage, clock);
    assert.equal(trial.verdict(), null);
    const context = makeContext({ guestCursor: 'auto' }, trial);
    assert.equal(context.modeOf(), 'picture', 'an untried browser gets the picture');
    context.renderCursor();
    assert.match(context.video.style.cursor, /^url/);
    assert.equal(JSON.parse(storage.getItem('qsm-direct-cursor-picture-v1')).verdict, 'trial',
        'the note is written before the picture can kill the browser');
    // The browser dies here (no close). The next console finds the note.
    const next = loadTrial(storage, clock);
    assert.equal(next.verdict(), 'failed');
    assert.equal(JSON.parse(storage.getItem('qsm-direct-cursor-picture-v1')).verdict, 'failed');
    const after = makeContext({ guestCursor: 'auto' }, next);
    assert.equal(after.modeOf(), 'drawn', 'a browser that died with a picture gets the drawn cursor');
    after.renderCursor();
    assert.equal(after.video.style.cursor, 'none', 'and never another cursor picture');
    // Choosing the picture explicitly forgets the failure for later.
    next.forget();
    assert.equal(storage.getItem('qsm-direct-cursor-picture-v1'), null);
    assert.equal(loadTrial(storage, clock).verdict(), null);
}

// ---- Auto on webOS: drawn from the start, no picture and no trial note -------
{
    const storage = memoryStorage();
    const trial = loadTrial(storage, { now: 0 });
    const context = makeContext({ guestCursor: 'auto' }, trial, WEBOS_UA);
    assert.equal(context.modeOf(), 'drawn', 'an LG webOS browser never gets a cursor picture');
    context.pointerInVideo = { x: 50, y: 60 };
    context.renderCursor();
    assert.equal(context.video.style.cursor, 'none');
    assert.equal(context.guestPointer.style.display, 'block');
    assert.equal(storage.getItem('qsm-direct-cursor-picture-v1'), null, 'no trial is started there');
    // An explicit choice still wins.
    const forced = makeContext({ guestCursor: 'picture' }, trial, WEBOS_UA);
    forced.renderCursor();
    assert.match(forced.video.style.cursor, /^url/);
}

// ---- Auto: pointer moves over the picture prove it; a close forgets a trial --
{
    const storage = memoryStorage();
    const clock = { now: 0 };
    const trial = loadTrial(storage, clock);
    trial.begin();
    for (let index = 0; index < 19; index += 1) { trial.move(); clock.now += 200; }
    assert.equal(trial.verdict(), 'trial', 'nineteen moves are not proof yet');
    trial.move();
    assert.equal(trial.verdict(), 'ok');
    assert.equal(loadTrial(storage, clock).verdict(), 'ok', 'a proven browser keeps the picture');
    const quick = memoryStorage();
    const fast = { now: 0 };
    const early = loadTrial(quick, fast);
    early.begin();
    for (let index = 0; index < 50; index += 1) { early.move(); }
    assert.equal(early.verdict(), 'trial', 'moves within two seconds are not proof');
    early.end();
    assert.equal(quick.getItem('qsm-direct-cursor-picture-v1'), null, 'a console closed in its trial leaves no verdict');
    // Broken or missing storage: every console simply tries the picture.
    const none = loadTrial(null, fast);
    none.begin();
    assert.equal(none.verdict(), 'trial');
    const broken = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); }, removeItem() {} };
    const withBroken = loadTrial(broken, fast);
    assert.equal(withBroken.verdict(), null);
    withBroken.begin();
}
console.log('QSM_LOCAL_CURSOR_OK');
