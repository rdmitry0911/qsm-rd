// Copy and Paste send the guest's own shortcuts (2026-12-22, VM 101 and 104
// on A16: a macOS guest took Ctrl+C and Shift+Insert, which neither copy nor
// paste there).  The guest agent names its platform; an agent that does not
// is a Linux one.
//
// Runs the console's own clipboard code against a fake guest agent.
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
const make = new Function('env', `
const {popup, guestRequest, send, status} = env;
const gettext = (text) => text;
const inputTapsEnabled = true;
let guestClipboardEventSequence = 0;
const guestClipboardWaiters = new Set();
${part('        const bytesToB64 = ', '        const b64ToBytes = ')}
const b64ToBytes = (encoded) => Uint8Array.from(Buffer.from(encoded, 'base64'));
${part('        const copyToBrowser = ', "        copy.addEventListener('click'")}
return { copy: guestSelectionToBrowser, paste: pasteTextIntoGuest, event: resolveGuestClipboardWaiters };
`);

const LEFT_META = 0xdb, LEFT_CTRL = 29, LEFT_SHIFT = 42, KEY_C = 46, KEY_V = 47, INSERT = 0xd2;

function harness(platform) {
    const agent = { requests: [], clipboard: '' };
    const sent = [];
    const written = [];
    const env = {
        popup: {
            setTimeout, clearTimeout,
            ClipboardItem: class { constructor(items) { this.items = items; } },
            navigator: { clipboard: {
                async write(items) {
                    written.push(await (await items[0].items['text/plain']).text());
                },
            } },
        },
        status: { textContent: '' },
        send: (message) => sent.push(message),
        // undefined: an agent without PLATFORM, whose status has no platform.
        async guestRequest(op, fields = {}) {
            agent.requests.push(op);
            if (op === 'qsm_guest_status') {
                return platform === undefined ? { agent: 'ready' } : { agent: 'ready', platform };
            }
            if (op === 'qsm_guest_clipboard_set') {
                agent.clipboard = Buffer.from(fields.text_b64, 'base64').toString('utf8');
                const result = { bytes: agent.clipboard.length, applied: true };
                if (platform !== undefined) { result.platform = platform; }
                return result;
            }
            throw new Error(`unexpected ${op}`);
        },
    };
    const api = make(env);
    // The guest answers its Copy shortcut with a clipboard event.
    const copied = (text) => {
        const timer = setInterval(() => {
            if (sent.some((m) => m.op === 'key_tap' && m.key === KEY_C)) { clearInterval(timer); api.event(text); }
        }, 1);
    };
    return { ...env, ...api, agent, sent, written, copied };
}

const scenarios = [];
const scenario = (name, fn) => scenarios.push([name, fn]);

scenario('a macOS guest pastes with Command+V', async () => {
    const h = harness('macos');
    await h.paste('from the browser');
    assert.equal(h.agent.clipboard, 'from the browser');
    assert.deepEqual(h.sent, [{ op: 'key_tap', key: KEY_V, modifiers: [LEFT_META] }]);
});

scenario('a macOS guest copies with Command+C, also with Shift held', async () => {
    for (const shift of [false, true]) {
        const h = harness('macos');
        h.copied('from the guest');
        await h.copy(shift);
        assert.deepEqual(h.sent, [{ op: 'key_tap', key: KEY_C, modifiers: [LEFT_META] }]);
        assert.deepEqual(h.written, ['from the guest']);
        assert.equal(h.agent.requests.filter((op) => op === 'qsm_guest_status').length, 1);
    }
});

scenario('a Linux guest keeps Shift+Insert and Ctrl+C', async () => {
    const h = harness('linux');
    await h.paste('x');
    h.copied('y');
    await h.copy(true);
    assert.deepEqual(h.sent, [
        { op: 'key_tap', key: INSERT, modifiers: [LEFT_SHIFT] },
        { op: 'key_tap', key: KEY_C, modifiers: [LEFT_CTRL, LEFT_SHIFT] },
    ]);
});

scenario('an agent that names no platform is a Linux one, asked once', async () => {
    const h = harness(undefined);
    h.copied('a');
    await h.copy();
    h.sent.length = 0;
    h.copied('b');
    await h.copy();
    assert.deepEqual(h.sent, [{ op: 'key_tap', key: KEY_C, modifiers: [LEFT_CTRL] }]);
    assert.equal(h.agent.requests.filter((op) => op === 'qsm_guest_status').length, 1);
    await h.paste('c');
    assert.deepEqual(h.sent.at(-1), { op: 'key_tap', key: INSERT, modifiers: [LEFT_SHIFT] });
});

scenario('a paste first tells a later copy the platform', async () => {
    const h = harness('macos');
    await h.paste('p');
    h.copied('q');
    await h.copy();
    assert.equal(h.agent.requests.includes('qsm_guest_status'), false);
    assert.deepEqual(h.sent.at(-1), { op: 'key_tap', key: KEY_C, modifiers: [LEFT_META] });
});

for (const [name, fn] of scenarios) {
    await fn();
    console.log(`ok   ${name}`);
}
console.log(`guest clipboard platform: ${scenarios.length} scenarios passed`);
