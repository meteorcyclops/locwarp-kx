const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const { stripTypeScriptTypes } = require('node:module');

// Execute the real hook with a deterministic hook scheduler and fake API/WS.
// No Electron, network, phone, or user data is used by these regressions.
function load(sourcePath, exports, imports = {}) {
  let source = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, sourcePath), 'utf8'), { mode: 'transform' });
  source = source.replace(/^import .* from .*;?$/gm, '').replace(/^export /gm, '');
  return new Function(...Object.keys(imports), source + '\nreturn {' + exports.join(',') + '};')(...Object.values(imports));
}
const identity = load('../src/utils/wifiReconnect.ts', ['canonicalUdid', 'sameUdid']);
const snapshotUtils = load('../src/utils/simulationSnapshot.ts', ['normalizeSimulationSnapshot', 'snapshotFreshness']);

function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; }
const device = (udid, state = 'looping', lat = 25) => ({ udid, state, current_position: { lat, lng: 121 }, location_active: true, speed_mps: 5, progress: .4, eta_seconds: 20, distance_remaining: 100, distance_traveled: 50 });
const snapshot = (...devices) => ({ primary_udid: devices[0]?.udid ?? null, devices });

function harness(primary = 'TARGET_DEVICE', allowedApi = {}) {
  const slots = [], pendingEffects = [], intervals = new Map(), subscribers = new Set(), requests = [];
  let cursor = 0, dirty = true, timerId = 0, result, connected = true, disposed = false;
  const equal = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const react = {
    useState(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = typeof initial === 'function' ? initial() : initial;
      return [slots[index], value => { const next = typeof value === 'function' ? value(slots[index]) : value; if (!Object.is(next, slots[index])) { slots[index] = next; dirty = true; } }];
    },
    useRef(initial) { const index = cursor++; return slots[index] ?? (slots[index] = { current: initial }); },
    useCallback(fn, deps) { const index = cursor++; if (!equal(slots[index]?.deps, deps)) slots[index] = { deps, fn }; return slots[index].fn; },
    useEffect(fn, deps) { const index = cursor++; if (!equal(slots[index]?.deps, deps)) { const old = slots[index]; slots[index] = { deps, cleanup: old?.cleanup }; pendingEffects.push(() => { old?.cleanup?.(); slots[index].cleanup = fn(); }); } },
  };
  const api = new Proxy({ ...allowedApi, getSimulationSnapshot(signal) { const request = deferred(); requests.push({ ...request, signal }); return request.promise; } }, {
    get(target, key) { return key in target ? target[key] : () => { throw Error('Unexpected API mutation: ' + String(key)); }; },
  });
  const { useSimulation } = load('../src/hooks/useSimulation.ts', ['useSimulation'], {
    ...react, ...identity, ...snapshotUtils, api,
    playCompletionAlert() {}, localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    setInterval(fn, ms) { const id = ++timerId; intervals.set(id, { fn, ms }); return id; }, clearInterval(id) { intervals.delete(id); },
    setTimeout() { return ++timerId; }, clearTimeout() {},
  });
  const subscribe = fn => { subscribers.add(fn); return () => subscribers.delete(fn); };
  const render = () => {
    if (disposed) return;
    let passes = 0;
    while (dirty || pendingEffects.length) {
      if (++passes > 40) throw Error('render loop');
      dirty = false; cursor = 0; result = useSimulation(subscribe, primary, connected);
      pendingEffects.splice(0).forEach(fn => fn());
    }
  };
  render();
  return {
    get value() { render(); return result; }, requests,
    emit(type, data) { subscribers.forEach(fn => fn({ type, data })); render(); },
    async flush() { await Promise.resolve(); await Promise.resolve(); render(); },
    primary(value) { primary = value; dirty = true; render(); },
    connection(value) { connected = value; dirty = true; render(); },
    poll() { [...intervals.values()].filter(t => t.ms === 5000).forEach(t => t.fn()); render(); },
    unmount() { slots.forEach(slot => slot?.cleanup?.()); disposed = true; },
  };
}

test('mixed-case WS updates one runtime, primary coordinates, route buttons and ignores secondary globals', () => {
  const h = harness('TARGET_DEVICE');
  h.emit('state_change', { udid: 'target_device', state: 'looping' });
  h.emit('position_update', { udid: 'target_device', lat: 25.1, lng: 121.1 });
  h.emit('position_update', { udid: 'TARGET_DEVICE', lat: 25.2, lng: 121.2 });
  h.emit('state_change', { udid: 'sab', state: 'paused' });
  h.emit('position_update', { udid: 'sab', lat: 30, lng: 120 });
  assert.equal(h.value.status.running, true);
  assert.equal(h.value.status.paused, false);
  assert.deepEqual(h.value.currentPosition, { lat: 25.2, lng: 121.2 });
  assert.deepEqual(Object.keys(h.value.runtimes).sort(), ['sab', 'target_device']);
  assert.equal(h.value.primaryRuntime.udid, 'target_device');
  h.unmount();
});

test('cold mount reads current_position/state and hydrates both devices without mutation', async () => {
  const h = harness('TARGET_DEVICE');
  h.requests[0].resolve(snapshot(device('sab', 'paused', 26), device('target_device', 'looping', 25.2)));
  await h.flush();
  assert.deepEqual(h.value.currentPosition, { lat: 25.2, lng: 121 });
  assert.equal(h.value.status.running, true);
  assert.equal(h.value.status.speed, 18);
  assert.equal(h.value.runtimes.sab.state, 'paused');
  assert.equal(h.value.runtimes.target_device.state, 'looping');
  h.unmount();
});

test('cached group activity hydrates followers but cannot replace a newer WS recovery', async () => {
  const h = harness('TARGET_DEVICE');
  h.requests[0].resolve({ ...snapshot(device('target_device')), group_sync: { policy: 'continue', status: 'active', members: [{ udid: 'sab', activity: 'following' }] } });
  await h.flush();
  assert.equal(h.value.groupSyncStatus.members[0].activity, 'following');
  h.poll();
  h.emit('group_sync', { policy: 'continue', status: 'recovering', members: [{ udid: 'sab', activity: 'recovering' }] });
  h.requests[1].resolve({ ...snapshot(device('target_device')), group_sync: { status: 'active', members: [{ udid: 'sab', activity: 'following' }] } });
  await h.flush();
  assert.equal(h.value.groupSyncStatus.members[0].activity, 'recovering');
  h.unmount();
});

test('late pre-stop state cannot resurrect UI; authoritative remote start can re-arm it', async () => {
  const h = harness('TARGET_DEVICE', { stopSim: async () => ({ state: 'idle' }) });
  h.requests[0].resolve(snapshot(device('target_device')));
  await h.flush();
  await h.value.stop();
  h.emit('state_change', { udid: 'target_device', state: 'looping' });
  h.emit('simulation_state', { udid: 'target_device', running: true });
  assert.equal(h.value.status.running, false);
  assert.equal(h.value.runtimes.target_device.state, 'idle');
  h.poll();
  h.requests[1].resolve(snapshot(device('target_device', 'idle')));
  await h.flush();
  h.emit('state_change', { udid: 'target_device', state: 'looping' });
  assert.equal(h.value.status.running, false);
  h.poll();
  h.requests[2].resolve(snapshot(device('target_device', 'looping')));
  await h.flush();
  assert.equal(h.value.status.running, true);
  h.emit('state_change', { udid: 'target_device', state: 'paused' });
  assert.equal(h.value.status.paused, true);
  h.unmount();
});

test('stop-all fences only successful targets and a new local intent re-arms updates', async () => {
  const h = harness('TARGET_DEVICE', {
    stopSim: async udid => { if (udid === 'sab') throw Error('not stopped'); return { state: 'idle' }; },
    resumeSim: async () => ({ state: 'looping', running: true }),
  });
  h.requests[0].resolve(snapshot(device('target_device'), device('sab')));
  await h.flush();
  const result = await h.value.stopAll(['target_device', 'sab']);
  assert.equal(result.failed.length, 1);
  h.emit('state_change', { udid: 'target_device', state: 'looping' });
  h.emit('state_change', { udid: 'sab', state: 'looping' });
  assert.equal(h.value.runtimes.target_device.state, 'idle');
  assert.equal(h.value.runtimes.sab.state, 'looping');
  await h.value.resume();
  h.emit('state_change', { udid: 'target_device', state: 'looping' });
  assert.equal(h.value.status.running, true);
  h.unmount();
});

test('new WS position wins over pending snapshot, but snapshot repairs a missed state event', async () => {
  const h = harness();
  h.emit('position_update', { udid: 'target_device', lat: 25.9, lng: 121 });
  h.requests[0].resolve(snapshot(device('target_device', 'looping', 25.1)));
  await h.flush();
  assert.equal(h.value.currentPosition.lat, 25.9);
  assert.equal(h.value.runtimes.target_device.currentPos.lat, 25.9);
  assert.equal(h.value.status.running, true);
  assert.equal(h.value.runtimes.target_device.state, 'looping');
  h.unmount();
});

test('new stop/restore event fences both old position and old running state', async () => {
  const h = harness();
  h.value.loadRoute([{ lat: 25, lng: 121 }, { lat: 26, lng: 121 }]);
  h.emit('waypoint_progress', { udid: 'target_device', current_index: 1, total: 2 });
  h.emit('lap_complete', { udid: 'target_device', lap: 1, total: 3 });
  h.emit('position_update', { udid: 'target_device', lat: 25.9, lng: 121 });
  h.emit('restored', { udid: 'TARGET_DEVICE' });
  h.requests[0].resolve(snapshot(device('target_device', 'looping', 25.1)));
  await h.flush();
  assert.equal(h.value.currentPosition, null);
  assert.equal(h.value.status.running, false);
  assert.equal(h.value.runtimes.target_device.currentPos, null);
  assert.deepEqual(h.value.waypoints, []);
  assert.equal(h.value.waypointProgress, null);
  assert.equal(h.value.lapProgress, null);
  h.poll();
  h.requests[1].resolve(snapshot({ ...device('target_device', 'idle', 25.9), location_active: false }));
  await h.flush();
  assert.equal(h.value.currentPosition, null);
  assert.equal(h.value.runtimes.target_device.currentPos, null);
  h.unmount();
});

test('primary switch aborts old read and hydrates the selected phone, not insertion order', async () => {
  const h = harness('TARGET_DEVICE');
  h.primary('SAB');
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[1].resolve(snapshot(device('target_device', 'looping', 25.1), device('sab', 'paused', 26)));
  await h.flush();
  h.requests[0].resolve(snapshot(device('target_device', 'looping', 20)));
  await h.flush();
  assert.equal(h.value.currentPosition.lat, 26);
  assert.equal(h.value.status.paused, true);
  assert.equal(h.value.primaryRuntime.udid, 'sab');
  h.unmount();
});

test('periodic reads are single-flight and reconnect hydrates even without state_change', async () => {
  const h = harness();
  h.poll(); h.poll();
  assert.equal(h.requests.length, 1);
  h.requests[0].resolve(snapshot(device('target_device')));
  await h.flush();
  h.connection(false);
  h.connection(true);
  assert.equal(h.requests[1].signal.aborted, true);
  h.requests[2].resolve(snapshot(device('target_device', 'paused', 26)));
  await h.flush();
  assert.equal(h.value.status.paused, true);
  h.poll();
  h.requests[3].reject(Error('network read failed'));
  await h.flush();
  assert.equal(h.value.status.paused, true);
  assert.equal(h.value.currentPosition.lat, 26);
  h.unmount();
});

test('engine removal clears stale running runtime without reconnecting or resuming', async () => {
  const h = harness();
  h.requests[0].resolve(snapshot(device('target_device'), device('sab')));
  await h.flush();
  h.poll(); h.requests[1].resolve(snapshot());
  await h.flush();
  assert.equal(h.value.status.running, false);
  assert.equal(h.value.status.state, 'disconnected');
  assert.equal(h.value.currentPosition, null);
  assert.equal(h.value.runtimes.sab.state, 'disconnected');
  assert.equal(h.value.anyRunning, false);
  h.unmount();
});

test('explicit stop fences old HTTP even while WS is unavailable; polling never issues commands', async () => {
  const operation = deferred();
  let calls = 0;
  const h = harness('TARGET_DEVICE', { stopSim() { calls++; return operation.promise; } });
  const stop = h.value.stop();
  h.poll();
  h.requests[0].resolve(snapshot(device('target_device', 'looping', 25.5)));
  await h.flush();
  operation.resolve({ status: 'ok' });
  await stop; await h.flush();
  assert.equal(h.value.status.running, false);
  assert.equal(h.value.currentPosition, null);
  assert.equal(calls, 1);
  assert.equal(h.requests.length, 1);
  h.unmount();
});

test('restore-all clears canonical runtimes and rejects pre-action snapshots without WS', async () => {
  let calls = [];
  const h = harness('TARGET_DEVICE', { async restoreSim(udid) { calls.push(udid); return { status: 'ok' }; } });
  h.emit('position_update', { udid: 'target_device', lat: 25, lng: 121 });
  h.emit('position_update', { udid: 'sab', lat: 26, lng: 121 });
  await h.value.restoreAll(['TARGET_DEVICE', 'SAB']);
  h.requests[0].resolve(snapshot(device('target_device'), device('sab')));
  await h.flush();
  assert.deepEqual(calls, ['TARGET_DEVICE', 'SAB']);
  assert.equal(h.value.currentPosition, null);
  assert.equal(h.value.runtimes.target_device.currentPos, null);
  assert.equal(h.value.runtimes.sab.currentPos, null);
  h.unmount();
});

test('unmount cancels pending read and unsubscribes WS', async () => {
  const h = harness();
  h.unmount();
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[0].resolve(snapshot(device('target_device')));
  await h.flush();
  assert.equal(h.value.currentPosition, null);
});

test('idle polling preserves route preview; a real moving-to-idle transition clears it', async () => {
  const h = harness();
  h.requests[0].resolve(snapshot(device('target_device', 'idle')));
  await h.flush();
  const coords = [{ lat: 25, lng: 121 }, { lat: 26, lng: 121 }];
  h.emit('route_path', { udid: 'TARGET_DEVICE', coords });
  h.poll(); h.requests[1].resolve(snapshot(device('target_device', 'idle')));
  await h.flush();
  assert.deepEqual(h.value.routePath, coords);
  h.emit('state_change', { udid: 'target_device', state: 'looping' });
  h.poll(); h.requests[2].resolve(snapshot(device('target_device', 'idle')));
  await h.flush();
  assert.deepEqual(h.value.routePath, []);
  h.unmount();
});
