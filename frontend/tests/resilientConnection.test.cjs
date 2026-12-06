const test = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const presentation = import(pathToFileURL(path.join(__dirname, '../src/utils/connectionPresentation.ts')))

test('continue mode does not park the healthy leader when its follower disappears', async () => {
  const { groupConnectionHeld, presentActivity } = await presentation
  const group = { policy: 'continue', status: 'recovering', members: [
    { udid: 'TARGET_DEVICE', frozen: true, activity: 'leading' },
    { udid: 'SAB', frozen: true, activity: 'recovering' },
  ], lost_udids: ['SAB'] }
  assert.equal(groupConnectionHeld(group, 'target_device'), false)
  assert.equal(presentActivity(group, 'target_device', 'zh'), '帶隊行走')
  assert.equal(presentActivity(group, 'sab', 'en'), 'Recovering connection')
  assert.equal(presentActivity(group, 'third', 'zh'), null)
})
test('a rejoined idle engine is shown as following when the coordinator owns its movement', async () => {
  const { presentActivity } = await presentation
  assert.equal(presentActivity({ members: [{ udid: 'sab', state: 'idle', activity: 'following' }] }, 'SAB', 'zh'), '跟隨行走')
})
test('budget exhaustion shows waiting, not an endless recovery spinner or healthy GPS', async () => {
  const { presentConnection } = await presentation
  const view = presentConnection({ connected: true, backendOnline: true, now: 101000,
    session: { phase: 'waiting_device', next_retry_at: null, connected: true, enabled: true, gps_ready: true, last_success_unix: 100 } })
  assert.equal(view.stage, 'waiting')
  assert.equal(view.ready, false)
})
test('explicit pause remains visible under continue policy', async () => {
  const { groupConnectionHeld } = await presentation
  assert.equal(groupConnectionHeld({ policy: 'continue', status: 'paused', members: [{ udid: 'sab', activity: 'paused' }] }, 'SAB'), true)
})

test('moving follower with stale GPS evidence is unverified even before diagnostics arrives', async () => {
  const { presentConnection } = await presentation
  const view = presentConnection({ connected: true, backendOnline: true, now: 115000, routeActive: true,
    session: { phase: 'ready', connected: true, enabled: true, gps_ready: true, last_success_unix: 100 } })
  assert.equal(view.ready, false)
  assert.equal(view.stage, 'verifying')
})

test('channel heartbeat is separate from GPS success and exposes one missed probe', async () => {
  const { presentHeartbeat, presentConnection } = await presentation
  const session = { phase: 'ready', connected: true, enabled: true, gps_ready: false,
    heartbeat_state: 'suspect', heartbeat_missed: 1, heartbeat_last_success_unix: 100,
    heartbeat_interval_seconds: 1.5 }
  const heartbeat = presentHeartbeat(session, true, 102000)
  const connection = presentConnection({ connected: true, backendOnline: true, now: 102000, session })
  assert.equal(heartbeat.state, 'suspect')
  assert.equal(heartbeat.missed, 1)
  assert.equal(connection.ready, false)
  assert.equal(connection.stage, 'verifying')
})

test('old heartbeat evidence becomes suspect instead of staying falsely green', async () => {
  const { presentHeartbeat } = await presentation
  const heartbeat = presentHeartbeat({ phase: 'ready', connected: true, enabled: true,
    heartbeat_state: 'alive', heartbeat_last_success_unix: 100, heartbeat_latency_ms: 24,
    heartbeat_interval_seconds: 1.5 }, true, 108000)
  assert.equal(heartbeat.state, 'suspect')
  assert.equal(heartbeat.latency, 24)
})
