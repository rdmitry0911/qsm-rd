import assert from 'node:assert/strict';
import fs from 'node:fs';
const source = fs.readFileSync(new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js', import.meta.url), 'utf8');
const i = source.indexOf('    const pageRefreshPause = (() => {');
const j = source.indexOf('    const applyReceiverPlayoutDelay', i);
assert.ok(i > 0 && j > i);
const makeStore = (running, url) => {
    const store = { url, stopped: !running, starts: 0, stops: 0,
        stopUpdate() { this.stopped = true; this.stops += 1; },
        startUpdate() { this.stopped = false; this.starts += 1; },
        getIsStopped() { return this.stopped; } };
    store.rstore = undefined;
    return store;
};
const status = makeStore(true, 'status'); const rrd = makeStore(true, 'rrd'); const log = makeStore(false, 'log');
const resources = makeStore(true, 'resources'); const diffInner = makeStore(true, 'tasks');
const window = {
    Ext: { data: { StoreManager: { each(fn) { [log].forEach(fn); } } },
        ComponentQuery: { query() { return [{ rstore: status }, { store: { rstore: diffInner } }, { rrdstore: rrd }, { store: null }]; } } },
    PVE: { data: { ResourceStore: resources } },
};
const api = new Function('window', `${source.slice(i, j)}; return pageRefreshPause;`)(window);
api.hold();
assert.equal(api.pausedCount, 4);
for (const store of [status, rrd, resources, diffInner]) { assert.equal(store.stopped, true); }
assert.equal(log.stops, 0, 'a store that was already stopped stays untouched');
api.hold();                      // a second console
api.release();
assert.equal(status.stopped, true, 'paused while another console is open');
rrd.isDestroyed = true;          // its panel went away meanwhile
api.release();
assert.equal(status.stopped, false); assert.equal(resources.stopped, false); assert.equal(diffInner.stopped, false);
assert.equal(rrd.starts, 0, 'a destroyed store is not restarted');
assert.equal(log.starts, 0);
api.release();                   // extra release is harmless
assert.equal(status.starts, 1);
const none = new Function('window', `${source.slice(i, j)}; return pageRefreshPause;`)({});
none.hold(); none.release();     // a page without ExtJS
console.log('page refresh pause: ok');
