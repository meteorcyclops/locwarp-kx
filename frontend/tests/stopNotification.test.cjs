// Stop notices: the Electron boundary, the route-drop tracker and the wiring.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const { registerStopNotifications, KIND_TITLES } = require('../electron/stop-notification')

const root = path.join(__dirname, '..')
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8')

function electronFixture({ event = 'show' } = {}) {
  let handler
  let clock = 100000
  const notices = []
  const sender = {}
  class Notice {
    constructor(options) { this.listeners = new Map(); notices.push(options) }
    static isSupported() { return true }
    on(name, listener) { this.listeners.set(name, listener); return this }
    once(name, listener) { this.listeners.set(name, listener); return this }
    show() { if (event === 'show') this.listeners.get('show')?.({}) }
  }
  registerStopNotifications({ ipcMain: { handle: (_, fn) => { handler = fn } }, Notification: Notice,
    getWindow: () => ({ isDestroyed: () => false, webContents: sender }), confirmationTimeoutMs: 5, now: () => clock })
  return {
    send: (payload, from = { sender }) => handler(from, payload),
    notices,
    advance: (ms) => { clock += ms },
  }
}

test('stop notices use fixed titles, make a sound and announce each incident once', async () => {
  const app = electronFixture()
  assert.equal((await app.send({ kind: 'petal', key: 'a', message: 'x' }, { sender: {} })).reason, 'window_unavailable')
  assert.equal((await app.send({ kind: 'shell', key: 'a', message: 'x' })).reason, 'invalid_payload')
  assert.equal((await app.send({ kind: 'petal', key: 'a', message: 'x'.repeat(301) })).reason, 'invalid_payload')
  const shown = await app.send({ kind: 'petal', key: 'petal:s1:needs_attention', message: '手機控制程式的簽章過期了。' })
  assert.equal(shown.status, 'shown')
  assert.deepEqual(app.notices[0], { title: KIND_TITLES.petal, body: '手機控制程式的簽章過期了。', silent: false })
  const again = await app.send({ kind: 'petal', key: 'petal:s1:needs_attention', message: '手機控制程式的簽章過期了。' })
  assert.equal(again.duplicate, true)
  assert.equal(app.notices.length, 1)
})

test('one kind cannot storm the notification center, other kinds still get through', async () => {
  const app = electronFixture()
  await app.send({ kind: 'route', key: 'route:1', message: 'x' })
  const limited = await app.send({ kind: 'route', key: 'route:2', message: 'x' })
  assert.equal(limited.reason, 'rate_limited')
  assert.equal((await app.send({ kind: 'petal', key: 'petal:1', message: 'y' })).status, 'shown')
  app.advance(31000)
  assert.equal((await app.send({ kind: 'route', key: 'route:3', message: 'x' })).status, 'shown')
  assert.equal((await app.send({ kind: 'route', key: 'route:2', message: 'x' })).duplicate, true, 'a suppressed key never replays')
})

function loadTracker() {
  const context = { Date, setTimeout, clearTimeout }
  vm.runInNewContext(stripTypeScriptTypes(read('src/utils/routeStopTracker.ts')).replace(/export /g, '')
    + '; this.RouteStopTracker = RouteStopTracker; this.GRACE = ROUTE_STOP_GRACE_MS;', context)
  return context
}

function trackerFixture() {
  const { RouteStopTracker, GRACE } = loadTracker()
  const timers = new Map()
  let next = 1
  const fakeTimers = {
    set: (callback, ms) => { const id = next++; timers.set(id, { callback, ms }); return id },
    clear: (id) => { timers.delete(id) },
  }
  const notices = []
  const tracker = new RouteStopTracker((notice) => notices.push(notice), fakeTimers, () => 5000)
  return {
    tracker,
    notices,
    GRACE,
    pending: () => timers.size,
    elapse: () => { const due = [...timers.entries()]; timers.clear(); due.forEach(([, t]) => t.callback()) },
    send: (type, data) => tracker.handle({ type, data }),
  }
}

const UDID = '00008000-0000000000000005'

test('a running route that stays dropped past the grace period is announced once', () => {
  const fx = trackerFixture()
  fx.send('state_change', { udid: UDID, state: 'looping' })
  fx.send('device_disconnected', { udids: [UDID.toLowerCase()], reason: 'device_lost' })
  fx.send('tunnel_lost', { udid: UDID })
  assert.equal(fx.pending(), 1, 'one pending check per phone')
  fx.elapse()
  assert.equal(fx.notices.length, 1)
  assert.match(fx.notices[0].message, /路線停住了/)
  assert.equal(fx.notices[0].key, `route:${UDID}:5000`)
})

test('a drop that recovers inside the grace period stays quiet', () => {
  const fx = trackerFixture()
  fx.send('state_change', { udid: UDID, state: 'navigating' })
  fx.send('state_change', { udid: UDID, state: 'reconnecting' })
  fx.send('position_update', { udid: UDID })
  fx.elapse()
  assert.deepEqual(fx.notices, [])
})

test('user stops, user disconnects and idle phones never notify', () => {
  const fx = trackerFixture()
  fx.send('device_disconnected', { udids: [UDID], reason: 'device_lost' })
  fx.send('state_change', { udid: UDID, state: 'looping' })
  fx.send('state_change', { udid: UDID, state: 'idle' })
  fx.send('tunnel_lost', { udid: UDID })
  fx.send('state_change', { udid: UDID, state: 'multi_stop' })
  fx.send('device_disconnected', { udid: UDID, reason: 'user' })
  fx.send('tunnel_lost', { udid: UDID })
  fx.elapse()
  assert.deepEqual(fx.notices, [])
  assert.equal(fx.GRACE, 20000)
})

test('route and petal notices are wired into the app', () => {
  assert.match(read('src/App.tsx'), /useStopNotifications\(ws\.subscribe\)/)
  assert.match(read('electron/preload.js'), /notifyStop: \(payload\) => ipcRenderer\.invoke\('locwarp:notify-stop', payload\)/)
  assert.match(read('electron/main.js'), /registerStopNotifications\(\{ ipcMain, Notification, getWindow: \(\) => mainWindow \}\)/)
  const sender = read('src/services/stopNotification.ts')
  assert.match(sender, /if \(!handled\) playCompletionAlert\(\)/, 'an unshown notice still makes a sound')
  assert.match(read('src/components/PetalAssistantPanel.tsx'), /sendStopNotice\('petal', notice\)/)
})
