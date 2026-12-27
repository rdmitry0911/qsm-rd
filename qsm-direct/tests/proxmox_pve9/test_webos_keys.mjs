import assert from 'node:assert/strict';
import fs from 'node:fs';
const source=fs.readFileSync(new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js',import.meta.url),'utf8');
const part=(a,b)=>{const i=source.indexOf(a),j=source.indexOf(b,i);assert.ok(i>=0&&j>i);return source.slice(i,j);};
const api=new Function(`${part('const CONSOLE_SETTINGS_STORAGE_KEY =','// Display1 injects')}
${part('const scanCodes =','// A guest-first console')}
return {KEY:CONSOLE_SETTINGS_STORAGE_KEY,qemuKey,setModifierSwap,shortcutFromEvent,readConsoleSettings,writeConsoleSettings,defaultConsoleSettings,applyWebOSDefaults,MODIFIER_SWAP,WEBOS_EDGE_SNAP_PX};`)();
const storage=(value)=>({value,getItem(){return this.value;},setItem(_k,v){this.value=v;}});

// Without the exchange Alt is Alt and Win is Win.
api.setModifierSwap('none');
assert.equal(api.qemuKey({code:'AltLeft',key:'Alt'}),56);
assert.equal(api.qemuKey({code:'MetaLeft',key:'Meta'}),0xdb);
assert.equal(api.shortcutFromEvent({code:'Tab',altKey:true}),'Alt+Tab');

// Swapped: both sides exchange, for logical and raw keys; AltGraph and other keys stay.
api.setModifierSwap('alt-meta');
assert.equal(api.qemuKey({code:'AltLeft',key:'Alt'}),0xdb,'left Alt sends left Win/Command');
assert.equal(api.qemuKey({code:'AltRight',key:'Alt',location:2}),0xdc,'right Alt sends right Win/Command');
assert.equal(api.qemuKey({code:'MetaLeft',key:'Meta'}),56,'Win sends Alt');
assert.equal(api.qemuKey({code:'AltLeft',key:'Alt'},true),0xdb,'raw input swaps too');
assert.equal(api.qemuKey({code:'AltRight',key:'AltGraph'}),0xb8,'AltGraph still types characters');
assert.equal(api.qemuKey({code:'KeyJ',key:'j'}),api.qemuKey({code:'KeyJ',key:'j'}));
assert.equal(api.qemuKey({code:'ControlLeft',key:'Control'}),29);
assert.equal(api.shortcutFromEvent({code:'Tab',altKey:true}),'Meta+Tab','rules see the guest modifier');
assert.equal(api.shortcutFromEvent({code:'Space',altKey:true}),'Meta+Space');
api.setModifierSwap('none');

// A PC browser keeps the generic defaults.
const generic=api.readConsoleSettings(storage(null));
assert.equal(generic.modifierSwap,'none');assert.equal(generic.keyInputMode,'client-repeat');
assert.ok(generic.hostShortcuts.some(r=>r.shortcut==='Alt+Tab'&&r.action==='host'));

// webOS: settings saved by an earlier console (whole object, typing mode, host rules) get the TV defaults once.
const old=storage(JSON.stringify({...api.defaultConsoleSettings(),targetFps:45}));
const tv=api.readConsoleSettings(old,true);
assert.equal(tv.modifierSwap,'alt-meta');assert.equal(tv.keyInputMode,'guest-repeat');
assert.equal(tv.keyboardPriority,'guest-first');assert.equal(tv.targetFps,45,'unrelated choices stay');
assert.deepEqual(tv.hostShortcuts,[{shortcut:'Ctrl+Alt+Shift+Escape',action:'release'}],'nothing stays with the TV');
assert.deepEqual(tv.clientShortcuts,tv.hostShortcuts);
assert.equal(tv.webOSDefaultsVersion,1);

// After that the user's own choices survive reloads.
tv.modifierSwap='none';tv.keyInputMode='client-repeat';api.writeConsoleSettings(old,tv);
const again=api.readConsoleSettings(old,true);
assert.equal(again.modifierSwap,'none');assert.equal(again.keyInputMode,'client-repeat');

// No storage at all on a TV still gives the TV defaults.
assert.equal(api.readConsoleSettings(null,true).modifierSwap,'alt-meta');
// A bogus stored value is ignored.
assert.equal(api.readConsoleSettings(storage(JSON.stringify({modifierSwap:'evil',webOSDefaultsVersion:1}))).modifierSwap,'none');
assert.ok(api.WEBOS_EDGE_SNAP_PX>=5&&api.WEBOS_EDGE_SNAP_PX<=12);
console.log('webOS keys ok');
{
    // The chosen microphone survives a reload; anything that is not a short string is ignored.
    const store = new Map();
    const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
    const base = api.readConsoleSettings(storage, false);
    assert.equal(base.microphoneDevice, '');
    store.set(api.KEY, JSON.stringify({ ...base, microphoneDevice: 'abc123' }));
    assert.equal(api.readConsoleSettings(storage, false).microphoneDevice, 'abc123');
    for (const bad of [42, null, 'x'.repeat(257)]) {
        store.set(api.KEY, JSON.stringify({ ...base, microphoneDevice: bad }));
        assert.equal(api.readConsoleSettings(storage, false).microphoneDevice, '');
    }
    console.log('microphone device setting ok');
}
