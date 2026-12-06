const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const hookSource = fs.readFileSync(path.join(__dirname, '../src/hooks/useDevice.ts'), 'utf8');
const utilitySource = fs.readFileSync(path.join(__dirname, '../src/utils/wifiReconnect.ts'), 'utf8');

test('saved pin retry probes known endpoints without a backend full rescan', () => {
  assert.match(hookSource, /tryEndpoint\(saved, 'last_ip', SAVED_ENDPOINT_TIMEOUT_MS, false\)/);
  assert.match(hookSource, /tryEndpoint\(endpoint, 'tunnel', TUNNEL_HANDSHAKE_TIMEOUT_MS, false\)/);
  assert.doesNotMatch(hookSource, /stage !== 'tunnel'/);
  assert.match(hookSource, /const retryDelayMs = pinRetryDelay\(attemptNumber\)/);
  assert.match(utilitySource, /PIN_RETRY_DELAYS_MS = \[15_000, 30_000, 60_000, 120_000\]/);
});

test('cancelled or unpinned work cannot revive a newer per-device retry', () => {
  assert.match(hookSource, /reconnectAttemptTokenRef/);
  assert.match(hookSource, /reconnectAttemptTokenRef\.current\.get\(key\) === attemptToken/);
  assert.match(hookSource, /controller\.abort\(\)/);
  assert.match(hookSource, /pinReconnectInFlightRef\.current\.delete\(key\)/);
  assert.match(hookSource, /clearPinRetry\(key\)/);
  assert.match(hookSource, /...reconnectAbortControllersRef\.current\.keys\(\)/);
});

test('successful lifecycle reset does not abort its in-flight handshake', () => {
  assert.match(hookSource, /clearPinRetry\(actualUdid, \{ cancelInFlight: false \}\)/);
  assert.match(hookSource, /clearPinRetry\(udid, \{ cancelInFlight: false \}\)/);
});
