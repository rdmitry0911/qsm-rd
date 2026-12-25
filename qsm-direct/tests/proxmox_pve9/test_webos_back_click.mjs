// webOS sends a mouse's right button as a 0-2 ms Escape: over the guest picture
// it must become the guest's right click, a keyboard's longer Escape the guest's
// Escape, and anything away from the picture must stay the browser's.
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
const factory = part('    const WEBOS_BACK_CLICK_MS =', '    // The cursor picture trial of one browser profile');
// The console wires it only for webOS, on the window, for both key edges.
const wiring = part('            if (cursorPictureUnsafe) {\n                const backClick', '            // Touch and pen input');
assert.match(wiring, /popup\.addEventListener\(name, backClick, true\)/);
assert.match(wiring, /sendMouseClick\(3, point\)/);

const make = (activeNow = true) => {
    const clock = { now: 0 };
    const state = { active: activeNow, clicks: 0, escapes: 0 };
    const handle = vm.runInNewContext(`${factory}\ncreateWebOSBackClick(hooks);`, {
        hooks: {
            active: () => state.active,
            now: () => clock.now,
            click: () => { state.clicks += 1; },
            escape: (event) => { assert.equal(event.key, 'Escape'); state.escapes += 1; },
        },
    });
    const key = (type, at, extra = {}) => {
        clock.now = at;
        const event = { type, key: 'Escape', repeat: false, prevented: false, stopped: false, ...extra,
            preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
        return { taken: handle(event), event };
    };
    return { state, key };
};

// A mouse's right button over the picture: one guest right click, and the
// browser sees neither edge (so it neither goes back nor offers to close).
{
    const { state, key } = make();
    const down = key('keydown', 1000);
    const up = key('keyup', 1001);
    assert.ok(down.taken && down.event.prevented && down.event.stopped);
    assert.ok(up.taken && up.event.prevented && up.event.stopped);
    assert.deepEqual([state.clicks, state.escapes], [1, 0]);
    // Two in a row (the double right click that showed the system popup).
    key('keydown', 1400); key('keyup', 1400);
    assert.deepEqual([state.clicks, state.escapes], [2, 0]);
}
// A keyboard's Escape (held 90 ms, with a repeat) reaches the guest as one Escape.
{
    const { state, key } = make();
    key('keydown', 0);
    assert.ok(key('keydown', 40, { repeat: true }).taken);
    assert.ok(key('keyup', 90).taken);
    assert.deepEqual([state.clicks, state.escapes], [0, 1]);
}
// Away from the picture (or with the settings open) Escape stays the browser's Back.
{
    const { state, key } = make(false);
    const down = key('keydown', 0);
    const up = key('keyup', 1);
    assert.ok(!down.taken && !down.event.prevented && !up.taken && !up.event.prevented);
    assert.deepEqual([state.clicks, state.escapes], [0, 0]);
}
// A press that started over the picture is finished there even if the pointer left.
{
    const { state, key } = make();
    key('keydown', 0);
    state.active = false;
    assert.ok(key('keyup', 2).taken);
    assert.deepEqual([state.clicks, state.escapes], [1, 0]);
}
// Other keys are never taken.
{
    const { key } = make();
    assert.ok(!key('keydown', 0, { key: 'Enter' }).taken);
}
console.log('webOS Back click ok');
