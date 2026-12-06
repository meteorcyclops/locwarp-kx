const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const context = {}
const source = fs.readFileSync(path.join(__dirname, '../src/services/mushroomResultActions.ts'), 'utf8')
vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, '') + '; this.api={canReviewObservation,isUserConfirmed,withHistoryReviews,revisitObservation,revisitBlockReason,revisitRecoveryPending}', context)
const { api } = context
const panel = fs.readFileSync(path.join(__dirname, '../src/components/MushroomFinderPanel.tsx'), 'utf8')
const row = { record_id: 'a'.repeat(32), simulated: false, evidence_source: 'phone_screenshot', coordinate: { lat: 45.304513, lng: 11.446266 }, outcome: 'unknown', items: [] }
const review = { status: 'confirmed', element: 'electric', source: 'user', reviewed_at: 100 }
const idle = { running: false, operation_busy: false }
test('only real saved phone observations can be reviewed or revisited', () => {
  assert.equal(api.canReviewObservation(row), true)
  for (const overrides of [{ simulated: true }, { evidence_source: 'offline_upload' }, { record_id: '../x' }, { coordinate: { lat: Infinity, lng: 2 } }, { coordinate: { lat: 0, lng: 181 } }]) {
    assert.equal(api.canReviewObservation({ ...row, ...overrides }), false)
  }
})
test('manual confirmation requires a supported explicit user report', () => {
  assert.equal(api.isUserConfirmed({ ...row, user_review: review }), true)
  for (const changed of [{ source: 'ocr' }, { element: 'grey' }, { status: 'dismissed' }]) {
    assert.equal(api.isUserConfirmed({ ...row, user_review: { ...review, ...changed } }), false)
  }
  assert.equal(row.outcome, 'unknown')
})
test('stale scan snapshots cannot erase confirmation or undo', () => {
  const active = [{ ...row, user_review: null }]
  assert.equal(api.withHistoryReviews(active, [{ ...row, user_review: review }])[0].user_review.element, 'electric')
  assert.equal(api.withHistoryReviews([{ ...row, user_review: review }], [{ ...row, user_review: null }])[0].user_review, null)
  assert.equal(api.withHistoryReviews(active, [row])[0].user_review, null)
  assert.match(panel, /setHistory\(\(previous\) => withHistoryReviews\(mergeRecords\(previous, next.results \|\| \[\]\), previous\)\)/)
})
function harness({ status = idle, fail = false, response = {} } = {}) {
  let calls = 0, dispatched = 0
  const options = { api: { status: async () => status, revisit: async body => {
    calls++; assert.equal(body.selectedUDID, 'target_device'); assert.equal(body.record_id, row.record_id)
    assert.equal(body.acknowledge_gps_risk, true); assert.equal(body.request_id, 'request-1')
    if (fail) throw Error('response_lost')
    return { request_id: 'request-1', record_id: row.record_id, device_udid: 'TARGET_DEVICE', coordinate: row.coordinate, gps_ack_at: 1, position_sequence: 2, ...response }
  } }, result: row, udid: 'target_device', requestId: 'request-1', stillSelected: () => true, onDispatch: () => dispatched++ }
  return { options, counts: () => ({ calls, dispatched }) }
}
test('manual revisit makes one fresh status GET and exactly one selected-phone write', async () => {
  const h = harness(); await api.revisitObservation(h.options)
  assert.deepEqual(h.counts(), { calls: 1, dispatched: 1 })
})
test('running, paused-running, operation busy, or changed phone never dispatch', async () => {
  for (const status of [{ running: true }, { running: true, state: 'paused' }, { operation_busy: true }]) {
    const h = harness({ status }); await assert.rejects(api.revisitObservation(h.options)); assert.equal(h.counts().calls, 0)
  }
  const h = harness(); h.options.stillSelected = () => false
  await assert.rejects(api.revisitObservation(h.options)); assert.equal(h.counts().dispatched, 0)
})
test('missing status is not permission to write', async () => {
  const h = harness(); h.options.api.status = async () => { throw Error('read_failed') }
  await assert.rejects(api.revisitObservation(h.options)); assert.equal(h.counts().dispatched, 0)
  for (const malformed of [{}, { running: 'false' }, { running: false, operation_busy: 'false' }]) {
    const invalid = harness({ status: malformed }); await assert.rejects(api.revisitObservation(invalid.options))
    assert.equal(invalid.counts().dispatched, 0)
  }
})
test('lost response never retries the GPS operation', async () => {
  const h = harness({ fail: true }); await assert.rejects(api.revisitObservation(h.options), /response_lost/)
  assert.deepEqual(h.counts(), { calls: 1, dispatched: 1 })
})
test('wrong phone, coordinates, missing ACK cannot be reported as success', async () => {
  for (const response of [{ request_id: 'old-request' }, { device_udid: 'other' }, { coordinate: { lat: 0, lng: 0 } }, { gps_ack_at: undefined }, { position_sequence: 0 }]) {
    const h = harness({ response }); await assert.rejects(api.revisitObservation(h.options), /gps_ack_unverified/)
    assert.equal(h.counts().calls, 1)
  }
})

test('unknown revisit unlocks only for authoritative receipt of this exact request and phone', () => {
  const expected = { request_id: 'new-request', record_id: row.record_id, device_udid: 'target_device' }
  const operation = { ...expected, coordinate: row.coordinate, state: 'acknowledged', gps_ack_at: 1, position_sequence: 2 }
  assert.equal(api.revisitRecoveryPending({ ...idle, revisit_operation: operation }, expected), false)
  assert.equal(api.revisitRecoveryPending({ ...idle, revisit_operation: { ...operation, state: 'rejected' } }, expected), false)
  for (const change of [{ state: 'uncertain' }, { state: 'dispatching' }, { state: 'preparing' },
    { request_id: 'old-request' }, { request_id: undefined }, { record_id: 'old' },
    { device_udid: 'other' }, { position_sequence: 0 }, { gps_ack_at: undefined }])
    assert.equal(api.revisitRecoveryPending({ ...idle, revisit_operation: { ...operation, ...change } }, expected), true)
  assert.equal(api.revisitRecoveryPending(idle, expected), true)
  assert.match(api.revisitBlockReason({ ...idle, revisit_operation: { ...operation, state: 'uncertain' } }, true), /不要重送/)
})

test('selection changing while fresh status is pending prevents the only write', async () => {
  const h = harness()
  let selected = true
  h.options.stillSelected = () => selected
  h.options.api.status = async () => { selected = false; return idle }
  await assert.rejects(api.revisitObservation(h.options))
  assert.deepEqual(h.counts(), { calls: 0, dispatched: 0 })
  assert.match(panel, /window\.confirm\(`/)
  assert.match(panel, /const requestId = crypto\.randomUUID\(\)/)
  assert.doesNotMatch(panel, /已送達.*定位/)
})
