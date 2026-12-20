// The guest media policy of Console settings is saved on the node when a field
// changes (2026-12-20, VM 101 on A16: "Video codec: H.264" chosen in the panel
// never reached the node, because only a separate button saved it).
//
// Runs the console's own load and save code against a fake node.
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
const {codecInput, encoderInput, bitrateInput, saveMediaPolicy, mediaPolicyResult, status, mediaPolicyRequest} = env;
const VIEWER = null;
const gettext = (text) => text;
let closed = false, mediaPolicyLoading = false, mediaPolicyLoaded = false;
${part('        const validVmMediaPolicy = ', '        const copyToBrowser = ')}
return { load: loadVmMediaPolicy };
`);

const input = (value) => {
    const listeners = [];
    return {
        value, disabled: false,
        addEventListener(name, fn) { if (name === 'change') { listeners.push(fn); } },
        change(next) { this.value = next; for (const fn of listeners) { fn(); } },
    };
};

function harness({ stored = { codec: 'auto', encoder: 'auto', bitrate: 8000 }, refuse = null } = {}) {
    const node = { stored: { ...stored }, puts: [], pending: [] };
    const env = {
        codecInput: input('auto'), encoderInput: input('auto'), bitrateInput: input('8'),
        saveMediaPolicy: { disabled: false, listeners: [], addEventListener(name, fn) { this.listeners.push(fn); } },
        mediaPolicyResult: { textContent: '' },
        status: { textContent: '' },
        // A PUT is answered when the test releases it, so saves can overlap.
        mediaPolicyRequest(method, params) {
            if (method === 'GET') { return Promise.resolve({ ...node.stored }); }
            node.puts.push({ ...params });
            return new Promise((resolve, reject) => node.pending.push(() => {
                if (refuse) { const error = new Error(`signal ${refuse}`); error.status = refuse; reject(error); return; }
                node.stored = { ...params };
                resolve({ ...node.stored });
            }));
        },
    };
    const api = make(env);
    const settle = async () => { for (let i = 0; i < 20; i += 1) { await Promise.resolve(); } };
    const answer = async () => { while (node.pending.length) { node.pending.shift()(); await settle(); } };
    return { ...env, ...api, node, settle, answer };
}

const scenarios = [];
const scenario = (name, fn) => scenarios.push([name, fn]);

scenario('choosing a codec saves it on the node', async () => {
    const h = harness();
    await h.load();
    h.codecInput.change('h264');
    await h.settle();
    assert.deepEqual(h.node.puts, [{ codec: 'h264', encoder: 'auto', bitrate: 8000 }], 'the change itself saves');
    await h.answer();
    assert.deepEqual(h.node.stored, { codec: 'h264', encoder: 'auto', bitrate: 8000 });
    assert.match(h.mediaPolicyResult.textContent, /saved on this node/, 'the outcome stays under the form');
    assert.match(h.status.textContent, /saved on this node/);
});

scenario('a change during a save is saved after it', async () => {
    const h = harness();
    await h.load();
    h.codecInput.change('h264');
    await h.settle();
    h.encoderInput.change('software');
    h.bitrateInput.change('6');
    await h.settle();
    assert.equal(h.node.puts.length, 1, 'one request in flight');
    await h.answer();
    await h.answer();
    assert.deepEqual(h.node.puts.at(-1), { codec: 'h264', encoder: 'software', bitrate: 6000 });
    assert.deepEqual(h.node.stored, { codec: 'h264', encoder: 'software', bitrate: 6000 }, 'the last choice is the saved one');
    assert.equal(h.node.puts.length, 2, 'the changes made meanwhile are one more save');
    assert.equal(h.codecInput.value, 'h264');
});

scenario('HEVC with the software encoder is not saved, and says why', async () => {
    const h = harness({ stored: { codec: 'auto', encoder: 'software', bitrate: 8000 } });
    await h.load();
    h.codecInput.change('hevc');
    await h.settle();
    assert.deepEqual(h.node.puts, []);
    assert.match(h.mediaPolicyResult.textContent, /HEVC needs a hardware encoder/);
});

scenario('a refused save says so', async () => {
    const h = harness({ refuse: 401 });
    await h.load();
    h.codecInput.change('h264');
    await h.answer();
    assert.match(h.mediaPolicyResult.textContent, /Could not save guest media policy\. .*VM\.Config\.Options/);
});

scenario('nothing is saved before the node policy is in the form', async () => {
    const h = harness();
    h.codecInput.change('h264');
    await h.settle();
    assert.deepEqual(h.node.puts, [], 'a field changed before the load does not overwrite the node');
    h.saveMediaPolicy.listeners[0]();
    await h.settle();
    assert.equal(h.node.puts.length, 1, 'the button still saves explicitly');
});

for (const [name, fn] of scenarios) {
    await fn();
    console.log(`ok   ${name}`);
}
console.log(`media policy save: ${scenarios.length} scenarios passed`);
