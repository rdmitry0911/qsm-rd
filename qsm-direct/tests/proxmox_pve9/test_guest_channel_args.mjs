// The QSM guest channel in a VM's args: its serial controller may name its
// PCI place.  VM 101 on A16, 2026-12-22: QEMU creates key=value devices before
// JSON ones, so an unplaced controller took slot 2 before the GPU (JSON,
// addr 0x2) asked for it, and the VM did not start.
//
// Runs the console's own argument code.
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
const api = new Function(`
const DIRECT_AGENT_ID = 'qsm-direct-agent';
const RUNTIME_PREFIX = '/run/qsm-pve-direct';
const escapeRegExp = (value) => value.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&');
${part('    const guestArguments = ', '    const virglDisplayPattern = ')}
${part('    const GUEST_SERIAL_PLACEMENT = ', '    // `-device` values in args')}
${part('    const removeManagedGuestChannel = ', '    const hasArguments = ')}
return { managedGuestChannel, removeManagedGuestChannel, addManagedGuestChannel };
`)();

const chardev = '-chardev socket,id=qsm-direct-agent,path=/run/qsm-pve-direct/101/qsm-agent.sock,server=on,wait=off';
const port = '-device virtserialport,chardev=qsm-direct-agent,name=org.qsm.direct.agent';
const own = '-machine highmem=on -device \'{"driver":"vfio-user-pci","id":"gpu0r","bus":"pcie.0","addr":"0x2"}\'';
const channel = (serial) => `${own} ${chardev} ${serial} ${port}`;
const plain = '-device virtio-serial-pci,id=qsm-direct-serial';
const placed = `${plain},bus=pcie.0,addr=0x8`;

assert.equal(api.managedGuestChannel(channel(plain), 101), true, 'the unplaced form');
assert.equal(api.managedGuestChannel(channel(placed), 101), true, 'a placed controller is the managed channel');
for (const foreign of [`${plain},addr=0x8`, `${plain},bus=pcie.0,addr=8`, `${placed},max_ports=2`]) {
    assert.equal(api.managedGuestChannel(channel(foreign), 101), false, foreign);
    assert.throws(() => api.addManagedGuestChannel(channel(foreign), 101), /unsafe QSM guest channel/);
}
assert.equal(api.managedGuestChannel(channel(placed), 102), false, 'another VM\'s socket');
assert.equal(api.removeManagedGuestChannel(channel(placed), 101), own, 'removal takes the placed controller too');
assert.equal(api.removeManagedGuestChannel(channel(plain), 101), own);
assert.equal(api.addManagedGuestChannel(channel(placed), 101), channel(placed), 'a placed channel is kept as it is');
assert.equal(api.addManagedGuestChannel(own, 101), channel(plain), 'a new channel is added in the plain form');
console.log('guest channel args: placed and plain controller checks passed');
