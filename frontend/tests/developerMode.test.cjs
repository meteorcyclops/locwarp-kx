const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const statusSource = fs.readFileSync(path.join(__dirname, '../src/components/DeviceStatus.tsx'), 'utf8');
const appSource = fs.readFileSync(path.join(__dirname, '../src/App.tsx'), 'utf8');
const apiSource = fs.readFileSync(path.join(__dirname, '../src/services/api.ts'), 'utf8');

test('USB device card exposes a device-scoped Developer Mode action', () => {
  assert.match(statusSource, /onRevealDeveloperMode\?: \(udid: string\) => Promise<void>/);
  assert.match(statusSource, /void handleRevealDeveloperMode\(device\.id\)/);
  assert.match(appSource, /onRevealDeveloperMode=\{async \(udid: string\)/);
  assert.match(appSource, /api\.amfiRevealDeveloperMode\(udid\)/);
});

test('DDI action stays behind the Developer Mode prerequisite', () => {
  assert.match(statusSource, /device\.developerModeEnabled !== true/);
  assert.match(statusSource, /showDdiRepair && !showDeveloperModeReveal/);
  assert.match(apiSource, /developer_mode_required/);
  assert.match(apiSource, /amfi_needs_usb/);
});
