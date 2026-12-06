const test = require('node:test')
const assert = require('node:assert/strict')
const { registerMushroomNotifications } = require('../electron/mushroom-notification')
function fixture({ supported = true, event = 'show', confirmationTimeoutMs = 10 } = {}) {
  let handler, shows = 0
  let clock = 100000
  const notices = []
  const sender = {}
  const listeners = new Map()
  class Notice {
    constructor(options) { notices.push(options) }
    static isSupported() { return supported }
    on(name, listener) { listeners.set(name, listener); return this }
    once(name, listener) { listeners.set(name, listener); return this }
    show() {
      shows++
      if (event === 'show') listeners.get('show')?.({})
      if (event === 'failed') listeners.get('failed')?.({}, 'native test failure')
    }
  }
  registerMushroomNotifications({ ipcMain: { handle: (_, fn) => { handler = fn } }, Notification: Notice,
    getWindow: () => ({ isDestroyed: () => false, webContents: sender }), confirmationTimeoutMs, now: () => clock })
  return { send: (payload, event = { sender }) => handler(event, payload), shows: () => shows,
    notices, advance: (milliseconds) => { clock += milliseconds } }
}
test('desktop mushroom notifications expose the native show event and de-duplicate confirmed delivery', async () => {
  const app = fixture()
  const payload = { key: 'observation-1', message: '大 水蘑菇 · 45.3, 11.3（觀測點）' }
  assert.equal((await app.send(payload, { sender: {} })).ok, false)
  const shown = await app.send(payload)
  assert.deepEqual(shown, { ok: true, requested: true, status: 'shown', event: 'show' })
  const duplicate = await app.send(payload)
  assert.deepEqual(duplicate, { ok: true, requested: false, status: 'shown', event: 'show', duplicate: true })
  assert.equal(app.shows(), 1)
})
test('failed native events and missing events are distinct from a show request', async () => {
  const failed = await fixture({ event: 'failed' }).send({ key: 'failed', message: 'test' })
  assert.deepEqual(failed, {
    ok: false, requested: true, status: 'failed', event: 'failed', reason: 'native test failure',
  })
  const uncertainApp = fixture({ event: null, confirmationTimeoutMs: 1 })
  const unconfirmed = await uncertainApp.send({ key: 'late', message: 'test' })
  assert.deepEqual(unconfirmed, {
    ok: false, requested: true, status: 'unconfirmed', event: null, reason: 'show_event_timeout',
  })
  const retry = await uncertainApp.send({ key: 'late', message: 'test' })
  assert.deepEqual(retry, {
    ok: false, requested: false, status: 'unconfirmed', event: null, reason: 'show_event_timeout', duplicate: true,
  })
  assert.equal(uncertainApp.shows(), 1)
})
test('concurrent requests for one key share the same native attempt', async () => {
  const app = fixture({ event: null, confirmationTimeoutMs: 1 })
  const [first, second] = await Promise.all([
    app.send({ key: 'concurrent', message: 'test' }),
    app.send({ key: 'concurrent', message: 'test' }),
  ])
  assert.equal(first.status, 'unconfirmed')
  assert.equal(second.status, 'unconfirmed')
  assert.equal(second.duplicate, true)
  assert.equal(app.shows(), 1)
})
test('invalid, unsupported, and wrong-sender notices leave result-card fallback', async () => {
  const app = fixture()
  for (const payload of [null, {}, { key: 'x', message: 'x'.repeat(301) }, { key: 'x', message: 'test', kind: 'confirmed_clue' }]) {
    const result = await app.send(payload)
    assert.equal(result.ok, false)
    assert.equal(result.requested, false)
    assert.equal(result.status, 'failed')
  }
  const unsupported = await fixture({ supported: false }).send({ key: 'x', message: 'test' })
  assert.deepEqual(unsupported, { ok: false, requested: false, status: 'failed', event: null, reason: 'unavailable' })
  const wrongSender = await app.send({ key: 'x', message: 'test' }, { sender: {} })
  assert.equal(wrongSender.status, 'failed')
  assert.equal(app.shows(), 0)
})
test('candidate notices are honestly labeled and rate limited without blocking verified hits', async () => {
  const app = fixture()
  const first = { key: 'candidate:1', message: '電元素候選 · 45.3, 11.3（觀測點，待回看）', kind: 'candidate' }
  assert.equal((await app.send(first)).status, 'shown')
  assert.equal(app.notices[0].title, 'LocWarp · 發現可回看的菇線索')
  const skipped = { key: 'candidate:2', message: '水元素候選', kind: 'candidate' }
  assert.equal((await app.send(skipped)).reason, 'candidate_rate_limited')
  assert.equal((await app.send({ key: 'hit:1', message: '大 水蘑菇', kind: 'hit' })).status, 'shown')
  assert.equal(app.notices[1].title, 'LocWarp · 找到大元素菇')
  app.advance(60000)
  assert.equal((await app.send(skipped)).duplicate, true)
  assert.equal((await app.send({ ...first, key: 'candidate:3' })).status, 'shown')
  assert.equal(app.shows(), 3)
})
