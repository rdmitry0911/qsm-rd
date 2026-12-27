import assert from 'node:assert/strict';
import fs from 'node:fs';

const source = fs.readFileSync(new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js', import.meta.url), 'utf8');
const section = (start, end) => {
    const a = source.indexOf(start), b = source.indexOf(end, a);
    assert.ok(a >= 0 && b > a);
    return source.slice(a, b);
};
const keyboard = section('const sendKeyboard =', '// Map a printable character');
const maps = section('const scanCodes =','// A guest-first console');
const modifierState = section('const deferredModifiers =','let fullscreenEscapePending =');
const listeners = section("for (const name of ['keydown', 'keyup']) {\n                video.addEventListener", 'const incomingVideo =');
const kbListeners=section("for (const name of ['keydown', 'keyup']) {\n            kbInput.addEventListener",'// beforeinput is the primary path');
const make = new Function('env', `
    const {video, kbInput, document, send, settings, actions, popup} = env;
    const heldKeys = new Set(), heldMouseButtons = new Set(), physicalHeldKeys = new Set();
    let inputStateEnabled = false, inputStateTimer = null, inputTapsEnabled = false, inputMouseActionsEnabled = false;
    const mouseInputModeHint={};
    const KEY_INPUT_MODE={typing:'client-repeat',physical:'guest-repeat'},keyInputModeHint={};
    let diagKeySent = 0, diagLastInput = '', fullscreenEscapePending = false;
    const noteGuestInput = () => {};
    ${maps}
    ${modifierState}
    let keyboardCaptureSuspended=false;
    const KEYBOARD_PRIORITY = {client:'client', raw:'raw'};
    const leaveGuestKeyboardCapture = () => actions.push('release'), releaseHeldInput = () => releaseGuestKeys();
    const fullscreen={click:()=>actions.push('fullscreen')},revealHandle={click:()=>actions.push('toolbar')};
    const pasteFromBrowser = () => { actions.push('paste'); return Promise.resolve(); };
    const guestSelectionToBrowser = () => { actions.push('copy'); return Promise.resolve(); };
    const status = {}, gettext = value => value;
    const pasteTextIntoGuest=text=>{actions.push('pasted:'+text);return Promise.resolve();};
    ${section('const inputModifiers =','const sendMouseAction =')}
    ${section('const sendGuestChord =',"// The guest's own Copy.")}
    ${keyboard}
    ${section("video.addEventListener('paste'","for (const name of ['keydown', 'keyup']) {\n                video.addEventListener")}
    ${listeners}
    ${kbListeners}
    return {settings, hostShortcutKeys, heldKeys, physicalHeldKeys, deferredModifiers, sendKeyboard, acceptInputPolicy, publishInputState,pause:v=>{keyboardCaptureSuspended=v;}};
`);
const target = () => {
    const listeners = new Map();
    return {addEventListener(name, callback) {
        if (!listeners.has(name)) { listeners.set(name, []); }
        listeners.get(name).push(callback);
    }, emit(name, event = {}) {
        for (const callback of listeners.get(name) || []) { callback(event); }
    }};
};
const harness = (keyInputMode='guest-repeat', keyboardPriority='guest', platform='Linux') => {
    const video = target(), kbInput = target(), document = target(), messages = [], actions = [];
    let open = true;
    const timers = new Map(); let nextTimer = 0;
    const popup = {...target(),navigator:{platform, userAgent:''},performance:{now:()=>1100},
        setInterval:callback => {timers.set(++nextTimer, callback); return nextTimer;},
        clearInterval:id => timers.delete(id)};
    const state = make({video, kbInput, document, messages, actions, popup,
        settings:{keyboardPriority,keyInputMode}, send:message => {
            if (!open) { return false; }
            messages.push(message); return true;
        }});
    return {...state, video, kbInput, document, messages, actions,
        tick:() => {for (const callback of timers.values()) {callback();}},
        open:value => { open = value; },
        setUserAgent:value => { popup.navigator.userAgent = value; },
        key(name, code = 'KeyA', extra = {}) {
            const event = {type:name, code, repeat:false, defaultPrevented:false,preventDefault() {this.defaultPrevented=true;},stopPropagation(){}, ...extra};
            if (name === 'keyup') { document.emit(name, event); }
            video.emit(name, event);return event;
        }};
};
const defaultRulesWithout = shortcut => new Function(maps+'return defaultShortcutRules();')().filter(rule=>rule.shortcut!==shortcut);
const edges = h => h.messages.map(({key, down}) => [key, down]);

{
    const h = harness();
    h.key('keydown');
    for (let i = 0; i < 20; ++i) { h.key('keydown', 'KeyA', {repeat:true}); }
    assert.deepEqual(edges(h), [[30,true]], 'guest autorepeat needs only one press');
    h.key('keyup');
    assert.deepEqual(edges(h), [[30,true],[30,false]], 'capture and target must release exactly once');
}
for (const element of ['video', 'kbInput']) {
    const h = harness(); h.key('keydown'); h[element].emit('blur');
    assert.deepEqual(edges(h), [[30,true],[30,false]], `${element} focus loss stops guest repeat`);
    h.key('keydown', 'KeyA', {repeat:true});
    assert.equal(h.heldKeys.size, 0, 'returning focus while local autorepeat continues must not re-press');
    h.key('keyup'); h.key('keydown'); h.key('keyup');
    assert.deepEqual(edges(h), [[30,true],[30,false],[30,true],[30,false]], 'fresh typing resumes');
}
{
    const h = harness(); h.key('keydown');
    h.document.emit('keyup', {code:'KeyA'});
    assert.deepEqual(edges(h), [[30,true],[30,false]], 'keyup at another target releases guest');
    h.document.emit('keyup', {code:'KeyV'});
    assert.equal(h.messages.length, 2, 'unrelated local keyups never inject guest input');
}
{
    const h = harness(); h.key('keydown', 'KeyA', {repeat:true});
    assert.equal(h.messages.length, 0, 'hover must not adopt a press started outside console');
    h.open(false); h.key('keydown');
    assert.equal(h.heldKeys.size, 0, 'failed transport must not register a held key');
    h.open(true); h.key('keydown'); h.key('keyup');
    assert.deepEqual(edges(h), [[30,true],[30,false]]);
}
{
    const h = harness(); h.key('keydown', 'ControlLeft');
    h.key('keydown', 'KeyV', {ctrlKey:true});
    h.key('keydown', 'KeyV', {ctrlKey:true, repeat:true});
    assert.deepEqual(h.actions, ['paste'], 'host autorepeat must not paste clipboard repeatedly');
    assert.deepEqual(edges(h), [[29,true],[29,false]]);
}
{
    const h = harness(); h.tick();
    assert.equal(h.messages.length, 0, 'old servers receive no unknown input operations');
    h.acceptInputPolicy({version:1, lease_ms:200, snapshot_ms:50});
    h.key('keydown', 'KeyA', {timeStamp:1000}); h.tick();
    assert.deepEqual(h.messages.at(-1), {op:'input_state',keys:[30],buttons:[]});
    const down = h.messages.find(message => message.op === 'keyboard');
    assert.equal(down.client_time_ms, 1000); assert.equal(down.event_delay_ms, 100);
    h.key('keyup', 'KeyA', {timeStamp:1100}); h.tick();
    assert.deepEqual(h.messages.at(-1), {op:'input_state',keys:[],buttons:[]});
}
{
    const h = harness('client-repeat');
    h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
    h.key('keydown', 'KeyA', {repeat:true});
    assert.equal(h.messages.filter(m=>m.op==='key_tap').length,0,'foreign repeats remain local');
    h.key('keydown');
    for(let n=0;n<3;++n){h.key('keydown','KeyA',{repeat:true});}
    h.tick();
    assert.deepEqual(h.messages.at(-1),{op:'input_state',keys:[],buttons:[]},'typing never leases a held character');
    h.open(false); h.key('keyup'); h.open(true);
    assert.equal(h.messages.filter(m=>m.op==='key_tap').length,4,'only four source events generate four actions');
    assert.equal(h.messages.filter(m=>m.op==='keyboard').length,0,'no network-separated down/up pair for text');
    h.key('keydown','ControlLeft'); h.key('keydown','KeyA',{ctrlKey:true});
    assert.deepEqual(h.messages.at(-1),{op:'key_tap',key:30,modifiers:[29]});
    h.key('keyup','KeyA'); h.key('keyup','ControlLeft');
    assert.deepEqual(h.messages.at(-1),{op:'key_tap',key:30,modifiers:[29]},'modifier release does not append a separate held edge after an atomic chord');
    h.key('keydown','KeyA',{shiftKey:true});
    assert.deepEqual(h.messages.at(-1),{op:'key_tap',key:30,modifiers:[42]},'unseen physical modifiers accompany the action');
}
{
    const h=harness('client-repeat','raw');
    h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
    h.key('keydown'); h.key('keydown','KeyA',{repeat:true}); h.key('keyup');
    assert.deepEqual(edges(h).filter(([key])=>key!==undefined),[[30,true],[30,false]],'Raw always preserves physical holds');
}
{
    const fragment=source.slice(source.indexOf('const sendGuestChord ='),source.indexOf("// The guest's own Copy."));
    const makeChord=new Function('inputTapsEnabled','send',fragment+'return sendGuestChord;');
    const messages=[];makeChord(true,message=>messages.push(message))([29,42],46);
    assert.deepEqual(messages,[{op:'key_tap',key:46,modifiers:[29,42]}],'clipboard/special chords cross as one action');
    const defaults=source.slice(source.indexOf('const defaultConsoleSettings ='),source.indexOf('// Standard receiver target'));
    const getDefaults=new Function('CONSOLE_SETTING_SCHEMA','KEYBOARD_PRIORITY','KEY_INPUT_MODE','MOUSE_INPUT_MODE','defaultShortcutRules',defaults+'return defaultConsoleSettings();');
    assert.equal(getDefaults({}, {guest:'guest'}, {typing:'typing',physical:'physical'},{exact:'exact'},()=>[]).keyInputMode,'typing','exact typing must be default');
}

const packets=h=>h.messages.filter(m=>m.op==='keyboard'||m.op==='key_tap');
{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Meta',metaKey:true,repeat:true});h.key('keyup','AltLeft',{key:'Meta'});
 assert.equal(h.deferredModifiers.size,0);assert.deepEqual(packets(h),[],'a foreign repeating modifier cannot create a later solo Super tap');
}

for(const [physical,logical,scan,side]of [['AltLeft','Meta',0xdb,1],['AltRight','Meta',0xdc,2]]){
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown',physical,{key:logical,location:side,metaKey:true});
 assert.equal(packets(h).length,0,'remapped Command is deferred instead of pressing guest Alt');
 const tab=h.key('keydown','Tab',{key:'Tab',metaKey:true});
 h.key('keyup','Tab',{key:'Tab',metaKey:true});h.key('keyup',physical,{key:logical,location:side,metaKey:false});
 assert.equal(tab.defaultPrevented,false,'native host Command+Tab remains available');
 assert.deepEqual(packets(h),[],'host switch produces neither guest Tab nor a lone Super tap');
 assert.equal(h.heldKeys.size,0);assert.equal(h.deferredModifiers.size,0);
}
{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','MetaLeft',{key:'Alt',location:1,altKey:true});
 const tab=h.key('keydown','Tab',{key:'Tab',altKey:true});h.key('keyup','Tab',{key:'Tab',altKey:true});h.key('keyup','MetaLeft',{key:'Alt',location:1,altKey:false});
 assert.equal(tab.defaultPrevented,false);assert.deepEqual(packets(h),[],'remapped Option+Tab is reserved for the host on macOS even when DOM receives Tab');
}
{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Meta',metaKey:true});h.key('keydown','KeyA',{key:'a',metaKey:true});h.key('keyup','KeyA',{key:'a',metaKey:true});h.key('keyup','AltLeft',{key:'Meta',metaKey:false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:30,modifiers:[0xdb]}],'a guest Command chord carries the logical modifier without extra menu taps');
}
{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Meta',metaKey:true});h.key('keyup','AltLeft',{key:'Meta',metaKey:false});assert.deepEqual(packets(h),[],'a host-reserved Command prefix cannot become a solo guest tap when macOS withholds Tab');
}
{
 const h=harness('guest-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Meta',metaKey:true});h.key('keydown','KeyA',{key:'a',metaKey:true});h.key('keyup','KeyA',{key:'a',metaKey:true});h.key('keyup','AltLeft',{key:'Meta',metaKey:false});
 assert.deepEqual(packets(h).map(m=>[m.key,m.down]),[[0xdb,true],[30,true],[30,false],[0xdb,false]],'physical main-key holds flush the logical modifier before the held key');
}
{
 const h=harness('client-repeat','raw','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Meta',metaKey:true});h.key('keydown','Tab',{key:'Tab',metaKey:true});h.key('keyup','Tab',{key:'Tab',metaKey:true});h.key('keyup','AltLeft',{key:'Meta',metaKey:false});
 assert.deepEqual(packets(h).map(m=>[m.key,m.down]),[[56,true],[15,true],[15,false],[56,false]],'Raw remains literal physical positions/edges');
}
{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Meta',metaKey:true});h.video.emit('blur');h.key('keyup','AltLeft',{key:'Meta',metaKey:false});assert.deepEqual(packets(h),[],'focus cleanup must not invent a solo modifier tap');
 h.pause(true);h.key('keydown','KeyA',{key:'a'});h.key('keydown','ControlLeft',{key:'Control'});assert.deepEqual(packets(h),[],'late source presses while paused stay out of the guest');
 h.pause(false);h.key('keydown','KeyA',{key:'a',repeat:true});assert.deepEqual(packets(h),[],'foreign repeats after return do not revive an old press');
 h.key('keydown','KeyA',{key:'a'});h.key('keyup','KeyA',{key:'a'});assert.equal(packets(h).length,1);
}
{
 const maps=new Function(section('const scanCodes =','// A guest-first console')+'return qemuKey;')();
 for(const [code,key,want,raw]of [['AltLeft','Meta',0xdb,56],['MetaLeft','Alt',56,0xdb],['AltRight','Meta',0xdc,0xb8],['MetaRight','Alt',0xb8,0xdc],['ControlLeft','Shift',42,29],['KeyA','a',30,30]]){
  assert.equal(maps({code,key}),want);assert.equal(maps({code,key},true),raw);
 }
}

{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 const emit=(name,code,key,metaKey)=>{const e={type:name,code,key,metaKey,repeat:false,preventDefault(){},stopPropagation(){}};if(name==='keyup')h.document.emit(name,e);h.kbInput.emit(name,e);};
 emit('keydown','AltLeft','Meta',true);emit('keydown','Tab','Tab',true);emit('keyup','Tab','Tab',true);emit('keyup','AltLeft','Meta',false);
 assert.deepEqual(packets(h),[],'the physical keyboard path behind the on-screen input applies host routing too');
}
// The host can consume Tab entirely. No DOM Tab is required for safe cleanup.
for(const platform of ['MacIntel','Linux'])for(const [code,key,scan,flag]of [
 ['AltLeft','Alt',56,'altKey'],['AltRight','Alt',0xb8,'altKey'],['MetaLeft','Meta',0xdb,'metaKey'],['MetaRight','Meta',0xdc,'metaKey'],
 ['ControlLeft','Control',29,'ctrlKey'],['ControlRight','Control',0x9d,'ctrlKey'],['ShiftLeft','Shift',42,'shiftKey'],['ShiftRight','Shift',54,'shiftKey']]){
 const h=harness('client-repeat','guest',platform);h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown',code,{key,[flag]:true});h.tick();assert.deepEqual(packets(h),[],`${platform} ${code}: no prefix press before a guest action`);
 assert.deepEqual(h.messages.at(-1),{op:'input_state',keys:[],buttons:[]},'pending modifiers are never renewed into the guest by heartbeat');
 h.document.hasFocus=()=>false;h.video.emit('blur');h.key('keyup',code,{key,[flag]:false});assert.deepEqual(packets(h),[],'host-swallowed Tab + blur produces no modifier or release tap');
 h.document.hasFocus=()=>true;h.key('keydown','KeyA',{key:'a'});h.key('keyup','KeyA',{key:'a'});assert.deepEqual(packets(h),[{op:'key_tap',key:30,modifiers:[]}],'return has no inherited modifier');
}
for(const state of ['unfocused','hidden','suspended']){
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});
 if(state==='unfocused')h.document.hasFocus=()=>false;else if(state==='hidden')h.document.hidden=true;else h.pause(true);
 h.key('keyup','AltLeft',{key:'Alt',altKey:false});assert.deepEqual(packets(h),[],`${state} keyup preceding blur must not synthesize solo Alt`);
}
for(const releaseFirst of ['AltLeft','ShiftLeft']){
 const h=harness('client-repeat','guest','MacIntel');h.settings.hostShortcuts=defaultRulesWithout('Alt+Shift');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ShiftLeft',{key:'Shift',shiftKey:true});h.key('keydown','AltLeft',{key:'Alt',altKey:true,shiftKey:true});h.tick();assert.deepEqual(packets(h),[],'reverse host switching has no leaked Shift/Alt prefix');
 if(releaseFirst==='AltLeft'){
  h.key('keyup','AltLeft',{key:'Alt',altKey:false,shiftKey:true});h.key('keyup','ShiftLeft',{key:'Shift',altKey:false,shiftKey:false});
  assert.deepEqual(packets(h),[{op:'key_tap',key:56,modifiers:[42]}],'completed Alt+Shift is sent once on first release');
 }else{
  h.key('keyup','ShiftLeft',{key:'Shift',altKey:true,shiftKey:false});h.key('keyup','AltLeft',{key:'Alt',altKey:false,shiftKey:false});
  assert.deepEqual(packets(h),[{op:'key_tap',key:56,modifiers:[42]}],'modifier-only action preserves original press order in either release order');
 }
}
{
 const h=harness('client-repeat');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});assert.deepEqual(packets(h),[]);h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[],'Alt release without a DOM Tab or blur must not invent a guest menu tap');
}
{
 const h=harness('client-repeat');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltRight',{key:'Alt',altKey:true,location:2});h.key('keydown','KeyF',{key:'f',altKey:true});h.key('keyup','KeyF',{key:'f',altKey:true});h.key('keyup','AltRight',{key:'Alt',altKey:false,location:2});
 assert.deepEqual(packets(h),[{op:'key_tap',key:33,modifiers:[0xb8]}],'right-side Alt remains in the complete guest action');
}
{
 const h=harness('client-repeat');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});h.key('keydown','KeyV',{key:'v',ctrlKey:true});h.key('keyup','KeyV',{key:'v',ctrlKey:true});h.key('keyup','ControlLeft',{key:'Control',ctrlKey:false});
 assert.deepEqual(h.actions,['paste']);assert.deepEqual(packets(h),[],'local clipboard integration cannot leak its Ctrl prefix');
}
{
 const h=harness('client-repeat','client');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});const e=h.key('keydown','ArrowLeft',{key:'ArrowLeft',altKey:true});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[],'client-first browser shortcut discards the pending Alt');assert.equal(e.defaultPrevented,false);
}
{
 const h=harness('client-repeat');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltRight',{key:'AltGraph',location:2,altKey:false,getModifierState:n=>n==='AltGraph'});
 h.key('keydown','KeyE',{key:'€',altKey:false,ctrlKey:false,getModifierState:n=>n==='AltGraph'});
 h.key('keyup','KeyE',{key:'€',altKey:false,ctrlKey:false,getModifierState:n=>n==='AltGraph'});
 h.key('keyup','AltRight',{key:'AltGraph',location:2,altKey:false,getModifierState:()=>false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:18,modifiers:[0xb8]}],'AltGraph is an independent modifier state and survives altKey=false');
}
// Full DOM sequence reported by the user: Alt down, Tab down/up, Alt up,
// with host focus loss only after all four events. Nothing may reach guest.
for(const mode of ['client-repeat','guest-repeat'])for(const side of ['Left','Right'])for(const reverse of [false,true]){
 const h=harness(mode,'guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 if(reverse)h.key('keydown','ShiftLeft',{key:'Shift',shiftKey:true});
 h.key('keydown','Meta'+side,{key:'Alt',location:side==='Right'?2:1,altKey:true,shiftKey:reverse});
 const tab=h.key('keydown','Tab',{key:'Tab',altKey:true,shiftKey:reverse});h.key('keyup','Tab',{key:'Tab',altKey:true,shiftKey:reverse});h.key('keyup','Meta'+side,{key:'Alt',altKey:false,shiftKey:reverse});
 if(reverse)h.key('keyup','ShiftLeft',{key:'Shift',shiftKey:false});
 h.tick();assert.deepEqual(packets(h),[],'complete DOM host chord must emit zero guest packets before blur');assert.equal(tab.defaultPrevented,false);assert.equal(h.heldKeys.size,0);
}
{
 const h=harness('client-repeat','guest','Linux');h.settings.hostShortcuts=[];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});h.key('keydown','Tab',{key:'Tab',altKey:true});h.key('keyup','Tab',{key:'Tab',altKey:true});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:15,modifiers:[56]}],'removing the host rule allows the full guest Alt+Tab action');
}
{
 const h=harness('client-repeat','guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 const emit=(name,code,key,flags)=>{const e={type:name,code,key,repeat:false,preventDefault(){},stopPropagation(){},...flags};if(name==='keyup')h.document.emit(name,e);h.kbInput.emit(name,e);};
 emit('keydown','AltLeft','Alt',{altKey:true});emit('keydown','Tab','Tab',{altKey:true});emit('keyup','Tab','Tab',{altKey:true});emit('keyup','AltLeft','Alt',{altKey:false});assert.deepEqual(packets(h),[],'on-screen input physical keyboard path reserves the complete host chord too');
}
for(const action of ['host','release','fullscreen','toolbar']){
 const h=harness('client-repeat');h.settings.hostShortcuts=[{shortcut:'Ctrl+KeyK',action}];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});const down=h.key('keydown','KeyK',{key:'k',ctrlKey:true});
 h.key('keydown','KeyK',{key:'k',ctrlKey:true,repeat:true});h.key('keyup','ControlLeft',{key:'Control',ctrlKey:false});const up=h.key('keyup','KeyK',{key:'k',ctrlKey:false});
 assert.deepEqual(packets(h),[],'host rules never forward their prefixes or main keys');assert.equal(h.hostShortcutKeys.size,0,'keyup is latched even after modifiers release');
 assert.equal(down.defaultPrevented,action!=='host');assert.equal(up.defaultPrevented,action!=='host');assert.deepEqual(h.actions,action==='host'?[]:[action],'local rule actions execute once, not on repeat or release');
}
{
 const h=harness('client-repeat');h.settings.hostShortcuts=[{shortcut:'Ctrl+KeyK',action:'host'}];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});h.key('keydown','KeyK',{key:'k',ctrlKey:true});h.document.emit('keyup',{type:'keyup',code:'KeyK',ctrlKey:false});
 assert.equal(h.hostShortcutKeys.size,0,'keyup at another target retires host ownership');assert.deepEqual(packets(h),[]);
}
{
 const h=harness('client-repeat');h.settings.hostShortcuts=[{shortcut:'Ctrl+KeyV',action:'host'}];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});h.key('keydown','KeyV',{key:'v',ctrlKey:true});h.key('keyup','KeyV',{key:'v',ctrlKey:true});h.key('keyup','ControlLeft',{key:'Control',ctrlKey:false});
 const e={preventDefault(){this.prevented=true;},clipboardData:{getData:()=> 'host-only text'}};h.video.emit('paste',e);
 assert.equal(e.prevented,true);assert.deepEqual(h.actions,[],'native paste after keyup must not bypass the host shortcut rule');assert.deepEqual(packets(h),[]);
}
// The OS can withhold Tab and deliver modifier keyup before DOM focus changes.
for(const mode of ['client-repeat','guest-repeat'])for(const [code,key,flag]of [
 ['AltLeft','Alt','altKey'],['AltRight','Alt','altKey'],['AltLeft','Meta','metaKey'],['MetaLeft','Alt','altKey']]){
 const h=harness(mode,'guest','MacIntel');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.document.hasFocus=()=>true;
 h.key('keydown',code,{key,[flag]:true});h.tick();h.key('keyup',code,{key,[flag]:false});h.tick();
 assert.deepEqual(packets(h),[],'host shortcut prefix stays local when keyup precedes blur and Tab never arrives');
 assert.equal(h.heldKeys.size,0);assert.equal(h.deferredModifiers.size,0);
 h.key('keydown','KeyA',{key:'a'});h.key('keyup','KeyA',{key:'a'});
 assert.ok(packets(h).every(m=>!(m.modifiers||[]).length),'no modifier survives into subsequent typing');
}
{
 const h=harness('client-repeat');h.settings.hostShortcuts=[];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:56,modifiers:[]}],'an empty host list explicitly permits a standalone guest Alt tap');
}
{
 const h=harness('client-repeat');h.settings.hostShortcuts=[{shortcut:'Ctrl+Shift+KeyK',action:'host'},{shortcut:'Ctrl+Shift',action:'host'}];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});h.key('keydown','ShiftRight',{key:'Shift',ctrlKey:true,shiftKey:true});
 h.key('keyup','ControlLeft',{key:'Control',ctrlKey:false,shiftKey:true});h.key('keyup','ShiftRight',{key:'Shift',shiftKey:false});
 assert.deepEqual(packets(h),[],'an exact modifier-only host rule reserves the completed combination');
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:56,modifiers:[]}],'unreserved modifiers retain their standalone guest action');
}
// A lone Shift is no part of a host chord whose key the OS consumed: Ctrl+Shift+T
// or Alt+Shift+Tab show their Ctrl or Alt too. It reaches the guest (a Shift tap
// switches the layout in some guests), while a lone Alt (Alt+Tab) and a lone
// Meta (Meta+Tab, Meta+Space) stay local with the default rules.
for(const priority of ['guest','client']){
 for(const [code,scan] of [['ShiftLeft',42],['ShiftRight',54]]){
  const h=harness('client-repeat',priority);h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
  h.key('keydown',code,{key:'Shift',shiftKey:true});h.key('keyup',code,{key:'Shift',shiftKey:false});
  assert.deepEqual(packets(h),[{op:'key_tap',key:scan,modifiers:[]}],`a lone ${code} tap reaches the guest (${priority} first)`);
 }
 const h=harness('client-repeat',priority);h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 h.key('keydown','MetaLeft',{key:'Meta',metaKey:true});h.key('keyup','MetaLeft',{key:'Meta',metaKey:false});
 assert.deepEqual(packets(h),[],`a lone Alt or Meta stays local (${priority} first)`);
}
// Every subset of two or more logical modifiers follows its exact rule.
// Exercise all press/release permutations, both sides, remapping, both key
// modes and both keyboard targets. The first release must complete it now.
const permutations = xs => xs.length ? xs.flatMap((x,i)=>permutations(xs.filter((_v,j)=>i!==j)).map(rest=>[x,...rest])) : [[]];
const modifierNames=['Ctrl','Alt','Shift','Meta'];
let modifierCases=0;
for(let mask=1;mask<16;mask++){
 const names=modifierNames.filter((_n,i)=>mask&(1<<i));if(names.length<2)continue;
 const shortcut=names.join('+');
 for(const mode of ['client-repeat','guest-repeat'])for(const targetName of ['video','kbInput'])for(const variant of ['Left','Right','Swapped']){
  const descriptors={Ctrl:['Control','ctrlKey','Control',variant==='Right'?157:29],Alt:[variant==='Swapped'?'Meta':'Alt','altKey','Alt',variant==='Right'?184:56],Shift:['Shift','shiftKey','Shift',variant==='Right'?54:42],Meta:[variant==='Swapped'?'Alt':'Meta','metaKey','Meta',variant==='Right'?220:219]};
  for(const press of permutations(names))for(const release of permutations(names))for(const routing of ['default-host','removed','guest']){
   const h=harness(mode,'guest','MacIntel');h.document.hasFocus=()=>true;
   if(routing!=='default-host'){h.settings.hostShortcuts=defaultRulesWithout(shortcut);if(routing==='guest')h.settings.hostShortcuts.push({shortcut,action:'guest'});}
   h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
   const active=new Set();
   const emit=(type,name)=>{
    const [physical,flag,key]=descriptors[name];if(type==='keydown')active.add(name);else active.delete(name);
    const e={type,code:physical+(variant==='Right'?'Right':'Left'),key,repeat:false,preventDefault(){this.prevented=true;},stopPropagation(){}};
    for(const n of modifierNames)e[descriptors[n][1]]=active.has(n);
    if(type==='keyup')h.document.emit(type,e);h[targetName].emit(type,e);return e;
   };
   for(const name of press)emit('keydown',name);
   assert.deepEqual(packets(h),[],'modifier combinations must not fire while they could still be a longer chord');
   emit('keyup',release[0]);
   const want=routing==='default-host'?[]:[{op:'key_tap',key:descriptors[press.at(-1)][3],modifiers:press.slice(0,-1).map(n=>descriptors[n][3])}];
   assert.deepEqual(packets(h),want,`${shortcut} ${variant} ${mode} ${routing}: first release commits exact rule without a timer`);
   for(const name of release.slice(1))emit('keyup',name);
   assert.deepEqual(packets(h),want,'remaining modifier releases cannot append solo taps');
   assert.equal(h.heldKeys.size,0);assert.equal(h.deferredModifiers.size,0);assert.equal(h.physicalHeldKeys.size,0);modifierCases++;
  }
 }
}
for(const action of ['host','guest','release','fullscreen','toolbar']){
 const h=harness('client-repeat');h.settings.hostShortcuts=[{shortcut:'Ctrl+Shift',action}];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});const shift=h.key('keydown','ShiftLeft',{key:'Shift',ctrlKey:true,shiftKey:true});
 assert.deepEqual(h.actions,[],'modifier-only console action waits for completion, not for more time');
 h.key('keyup','ShiftLeft',{key:'Shift',ctrlKey:true,shiftKey:false});h.key('keyup','ControlLeft',{key:'Control',ctrlKey:false});
 assert.deepEqual(h.actions,['release','fullscreen','toolbar'].includes(action)?[action]:[]);
 assert.deepEqual(packets(h),action==='guest'?[{op:'key_tap',key:42,modifiers:[29]}]:[]);
 assert.equal(Boolean(shift.defaultPrevented),action!=='host','an exact native host modifier rule keeps browser default handling');
}
{
 const h=harness('client-repeat');h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','ControlLeft',{key:'Control',ctrlKey:true});h.key('keydown','ShiftLeft',{key:'Shift',ctrlKey:true,shiftKey:true});
 h.key('keydown','KeyA',{key:'a',ctrlKey:true,shiftKey:true});h.key('keyup','KeyA',{key:'a',ctrlKey:true,shiftKey:true});
 h.key('keyup','ShiftLeft',{key:'Shift',ctrlKey:true,shiftKey:false});h.key('keyup','ControlLeft',{key:'Control',ctrlKey:false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:30,modifiers:[29,42]}],'default Ctrl+Shift host rule cannot steal a longer guest Ctrl+Shift+A chord');
}
{
 const h=harness('client-repeat');h.settings.hostShortcuts=defaultRulesWithout('Alt+Shift');h.settings.hostShortcuts.push({shortcut:'Alt+Shift',action:'guest'});h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});h.key('keydown','ShiftLeft',{key:'Shift',altKey:true,shiftKey:true});
 h.key('keydown','Tab',{key:'Tab',altKey:true,shiftKey:true});h.key('keyup','Tab',{key:'Tab',altKey:true,shiftKey:true});
 h.key('keyup','ShiftLeft',{key:'Shift',altKey:true,shiftKey:false});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[],'Guest Alt+Shift override cannot steal a received longer host Alt+Shift+Tab chord');
}
{
 const h=harness('client-repeat');h.settings.hostShortcuts=[{shortcut:'Alt',action:'guest'}];h.acceptInputPolicy({version:1,lease_ms:200,snapshot_ms:50,key_taps:true});
 h.key('keydown','AltLeft',{key:'Alt',altKey:true});h.key('keyup','AltLeft',{key:'Alt',altKey:false});
 assert.deepEqual(packets(h),[{op:'key_tap',key:56,modifiers:[]}],'an exact Guest modifier rule can opt into a standalone Alt tap');
}
console.log(`PASS: ${modifierCases} modifier-only routing cases, host-swallowed Tab, focus cleanup, exact guest actions, raw holds and clipboard`);
{
    // A webOS TV page stalls past 200 ms: it asks a bridge that offers a
    // longer key lease for it; other clients and older bridges do not.
    const tv = harness('guest-repeat', 'guest', 'Linux');
    tv.acceptInputPolicy({version:1, lease_ms:200, lease_max_ms:1000, snapshot_ms:50});
    tv.key('keydown', 'KeyA', {timeStamp:1000}); tv.tick();
    assert.deepEqual(tv.messages.at(-1), {op:'input_state',keys:[30],buttons:[]}, 'generic clients keep 200 ms');
}
{
    const run = (policy) => {
        const h = harness('guest-repeat', 'guest', 'Linux');
        h.setUserAgent('Mozilla/5.0 (Web0S; Linux/SmartTV) AppleWebKit/537.36 Chrome/151.0 Safari/537.36');
        h.acceptInputPolicy(policy);
        h.key('keydown', 'KeyA', {timeStamp:1000}); h.tick();
        return h.messages.at(-1);
    };
    assert.deepEqual(run({version:1, lease_ms:200, lease_max_ms:1000, snapshot_ms:50}),
        {op:'input_state',keys:[30],buttons:[],lease_ms:1000});
    assert.deepEqual(run({version:1, lease_ms:200, lease_max_ms:5000, snapshot_ms:50}),
        {op:'input_state',keys:[30],buttons:[],lease_ms:1000}, 'never more than 1 s');
    assert.deepEqual(run({version:1, lease_ms:200, snapshot_ms:50}),
        {op:'input_state',keys:[30],buttons:[]}, 'an older bridge gets no unknown field');
}
console.log('keyboard state webOS lease ok');
