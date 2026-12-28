import assert from 'node:assert/strict';
import fs from 'node:fs';
const source = fs.readFileSync(new URL('../../integration/proxmox/pve9/direct_ui/qsm-direct-console.js', import.meta.url), 'utf8');
const part = (a, b) => { const i = source.indexOf(a), j = source.indexOf(b, i); assert.ok(i >= 0 && j > i); return source.slice(i, j); };
const api = new Function(`${part('const CONSOLE_SETTINGS_STORAGE_KEY =', '// Display1 injects')}
${part('const scanCodes =', '// A guest-first console')}
return {defaultConsoleSettings, sanitizeConsoleSettings, BUILTIN_PRESETS, GUEST_SIZES, GUEST_CURSOR_MODES};`)();

// The built-in samples are well-formed and name real display sizes/cursors.
assert.ok(api.BUILTIN_PRESETS.length >= 5, 'several samples');
assert.equal(new Set(api.BUILTIN_PRESETS.map(p => p.id)).size, api.BUILTIN_PRESETS.length, 'ids are unique');
for (const preset of api.BUILTIN_PRESETS) {
    assert.ok(typeof preset.label === 'string' && preset.label, `${preset.id} has a label`);
    assert.ok(api.GUEST_SIZES.includes(preset.settings.guestSize), `${preset.id} guestSize is valid`);
    assert.ok(api.GUEST_CURSOR_MODES.includes(preset.settings.guestCursor), `${preset.id} cursor is valid`);
}

// Applying a sample onto the defaults sets only the sample's fields; the rest
// keep their defaults (a sample lists only what it changes).
const base = api.defaultConsoleSettings();
const sample = api.BUILTIN_PRESETS.find(p => p.id === 'tv-4k-lan').settings;
const applied = api.sanitizeConsoleSettings(sample, api.defaultConsoleSettings());
assert.equal(applied.guestSize, '3840x2160');
assert.equal(applied.guestHiDpi, true);
assert.equal(applied.targetFps, 60);
assert.equal(applied.keyboardPriority, base.keyboardPriority, 'an untouched field keeps its default');
assert.equal(applied.modifierSwap, base.modifierSwap);

// A whole captured settings object (what "Save current" sends) round-trips
// through the same validation unchanged for its valid fields.
const snapshot = { ...api.defaultConsoleSettings(), guestSize: '2560x1440', targetFps: 48, guestCursor: 'drawn', guestHiDpi: true, playoutDelayMs: 150 };
const round = api.sanitizeConsoleSettings(JSON.parse(JSON.stringify(snapshot)), api.defaultConsoleSettings());
assert.equal(round.guestSize, '2560x1440');
assert.equal(round.targetFps, 48);
assert.equal(round.guestCursor, 'drawn');
assert.equal(round.guestHiDpi, true);
assert.equal(round.playoutDelayMs, 150);

// A hand-edited or hostile preset cannot set out-of-range or unknown values:
// each bad field falls back to the default.
const bad = api.sanitizeConsoleSettings(
    { guestSize: '99x99', targetFps: 9999, playoutDelayMs: -5, guestCursor: 'evil', guestHiDpi: 'yes' },
    api.defaultConsoleSettings());
assert.equal(bad.guestSize, base.guestSize);
assert.equal(bad.targetFps, base.targetFps);
assert.equal(bad.playoutDelayMs, base.playoutDelayMs);
assert.equal(bad.guestCursor, base.guestCursor);
assert.equal(bad.guestHiDpi, base.guestHiDpi);

console.log('console presets ok');
