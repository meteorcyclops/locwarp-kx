const test = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const state = import(pathToFileURL(path.join(__dirname, '../src/utils/wifiSessionState.ts')))
const presentation = import(pathToFileURL(path.join(__dirname, '../src/utils/connectionPresentation.ts')))
const session = (extra = {}) => ({ udid: 'SAB', phase: 'ready', connected: true, gps_ready: true, enabled: true, transport: 'Network', last_success_unix: 100, updated_at: 100, generation: 1, ...extra })
const evidence = extra => ({ connected: true, backendOnline: true, now: 101000, session: session(), ...extra })

test('unreachable network does not falsely demand USB pairing again', async () => {
  const { wifiSessionMessage } = await state
  assert.match(wifiSessionMessage(session({ code: 'network_unreachable' }), 'zh'), /不代表配對已失效/)
  assert.match(wifiSessionMessage(session({ code: 'network_unreachable' }), 'en'), /does not mean pairing is invalid/)
})
test('USB preference explains that Wi-Fi will not take over', async () => {
  const { wifiSessionMessage } = await state
  assert.match(wifiSessionMessage(session({ code: 'usb_preferred' }), 'zh'), /USB/)
  assert.match(wifiSessionMessage(session({ code: 'usb_preferred' }), 'en'), /will not take over/)
})

test('same identity is not duplicated and stale operation updates cannot revive cancellation', async () => {
  const { mergeWifiSession } = await state
  const current = [session({ phase: 'cancelled', updated_at: 105 })]
  assert.equal(mergeWifiSession(current, session({ udid: 'sab', updated_at: 104 })), current)
  assert.equal(mergeWifiSession(current, session({ udid: 'sab', updated_at: 106 })).length, 1)
})
test('migration deduplicates identities and never re-enables a configured resting device', async () => {
  const { legacyWifiPreferences } = await state
  const data = { 'locwarp.tunnel.pinned': '["SAB","sab","TARGET_DEVICE"]', 'locwarp.tunnel.savedips': '[{"udid":"TARGET_DEVICE","ip":"192.168.1.108","port":50000}]' }
  const result = legacyWifiPreferences({ getItem: key => data[key] ?? null }, [session({ enabled: false, preferences_configured: true })])
  assert.equal(result.length, 1)
  assert.equal(result[0].udid, 'target_device')
  assert.equal(result[0].preferences.ip, '192.168.1.108')
})
test('migration preserves disabled global autoconnect and tolerates corrupted local settings', async () => {
  const { legacyWifiPreferences } = await state
  assert.deepEqual(legacyWifiPreferences({ getItem: () => '{' }, []), [])
  const values = { 'locwarp.tunnel.pinned': '["SAB"]', 'locwarp.tunnel.autoconnect': '0' }
  assert.equal(legacyWifiPreferences({ getItem: key => values[key] ?? null }, [session({ preferences_configured: false })])[0].preferences.auto_reconnect, false)
})
test('GPS ready requires successful delivery evidence, not just a tunnel or ready label', async () => {
  const { presentConnection } = await presentation
  assert.equal(presentConnection(evidence({ session: session({ last_success_unix: undefined }) })).ready, false)
  assert.equal(presentConnection(evidence({ session: session({ gps_ready: false }) })).ready, false)
  assert.equal(presentConnection(evidence({})).ready, true)
})
test('recovering and exhausted sessions override cached healthy GPS', async () => {
  const { presentConnection } = await presentation
  for (const phase of ['discovering', 'waiting_device', 'failed', 'action_required', 'cancelled']) {
    const result = presentConnection(evidence({ session: session({ phase }) }))
    assert.equal(result.ready, false, phase)
  }
  assert.equal(presentConnection(evidence({ session: undefined, health: { location_channel_state: 'recovering' } })).ready, false)
})
test('backend outage and rest make all cards and group numerator unverified', async () => {
  const { presentConnection } = await presentation
  assert.equal(presentConnection(evidence({ backendOnline: false })).stage, 'unknown')
  assert.equal(presentConnection(evidence({ session: session({ enabled: false }) })).ready, false)
  const cards = [evidence({}), evidence({ session: session({ gps_ready: false }) })].map(presentConnection)
  assert.equal(cards.filter(c => c.ready).length, 1)
})
test('active GPS ages out while idle historical success is not called a new update', async () => {
  const { presentConnection } = await presentation
  assert.equal(presentConnection(evidence({ now: 115000, health: { location_active: true } })).ready, false)
  const idle = presentConnection(evidence({ now: 115000, health: { location_active: false } }))
  assert.equal(idle.ready, true)
  assert.equal(idle.age, 15)
})
test('transport follows actual session rather than stale USB discovery metadata', async () => {
  const { presentConnection } = await presentation
  assert.equal(presentConnection(evidence({ transport: 'USB' })).transport, 'Wi-Fi')
  assert.equal(presentConnection(evidence({ session: session({ transport: 'USB' }), transport: 'Network' })).transport, 'USB')
})
test('only truly pending stages disable a new attempt', async () => {
  const { wifiSessionBusy } = await state
  assert.equal(wifiSessionBusy('connecting'), true)
  for (const phase of ['failed', 'cancelled', 'waiting_device', 'action_required', 'disabled']) assert.equal(wifiSessionBusy(phase), false)
})
test('older diagnostics cannot override a new managed GPS verification', async () => {
  const { presentConnection } = await presentation
  const view = presentConnection(evidence({ health: { location_channel_state: 'recovering', last_location_success_unix: 80, location_active: true } }))
  assert.equal(view.ready, true)
  assert.equal(view.age, 1)
})
test('a replacement channel cannot borrow GPS evidence from older diagnostics', async () => {
  const { presentConnection } = await presentation
  const view = presentConnection(evidence({
    session: session({ last_success_unix: undefined }),
    health: { location_channel_state: 'healthy', last_location_success_unix: 100 },
  }))
  assert.equal(view.ready, false)
  assert.equal(view.age, null)
})

test('session revisions reject late equal-clock replies and clock rollback is harmless', async () => {
  const { mergeWifiSession } = await state
  const current = [session({ server_instance_id: 'runtime-a', revision: 20, updated_at: 100, generation: 3 })]
  assert.equal(mergeWifiSession(current, session({ server_instance_id: 'runtime-a', revision: 19, updated_at: 120, generation: 2 })), current)
  assert.equal(mergeWifiSession(current, session({ server_instance_id: 'runtime-a', revision: 20 })), current)
  assert.equal(mergeWifiSession(current, session({ server_instance_id: 'runtime-old', revision: 100 })), current)
  assert.equal(mergeWifiSession(current, session({ server_instance_id: 'runtime-a', revision: 21, updated_at: 90 }))[0].revision, 21)
})
test('legacy migration uses server-side compare-and-set ownership', async () => {
  const { legacyWifiPreferences } = await state
  const values = { 'locwarp.tunnel.pinned': '["SAB"]' }
  assert.equal(legacyWifiPreferences({ getItem: key => values[key] ?? null }, [session({ preferences_configured: false })])[0].preferences.only_if_unconfigured, true)
})
test('paused and cancelled frozen members remain parked, including healthy survivors', async () => {
  const { groupConnectionHeld, presentConnection } = await presentation
  for (const status of ['paused', 'exhausted', 'cancelled']) {
    const group = { status, paused_udids: ['SAB'], members: [{ udid: 'TARGET_DEVICE', frozen: true }] }
    assert.equal(groupConnectionHeld(group, 'sab'), true)
    assert.equal(groupConnectionHeld(group, 'target_device'), true)
    assert.equal(groupConnectionHeld(group, 'third'), false)
    const view = presentConnection(evidence({ groupHeld: groupConnectionHeld(group, 'sab') }))
    assert.equal(view.ready, false)
    assert.equal(view.stage, 'parked')
  }
  assert.equal(groupConnectionHeld({ status: 'resumed', paused_udids: ['SAB'] }, 'sab'), false)
})
