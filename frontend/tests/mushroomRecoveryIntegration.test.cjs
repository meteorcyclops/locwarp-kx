const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const context = {}
for (const file of ['mushroomResultActions', 'mushroomRevisitJournal']) {
  const source = fs.readFileSync(`${__dirname}/../src/services/${file}.ts`, 'utf8')
  vm.runInNewContext(stripTypeScriptTypes(source, { mode: 'transform' }).replace(/^import .*$/mg, '').replace(/export /g, ''), context)
}
vm.runInNewContext('this.helpers={RevisitJournal,revisitObservation,revisitRecoveryPending,reconcileRevisitReceipt,observationAgeNotice}', context)
const { RevisitJournal, revisitObservation, revisitRecoveryPending, reconcileRevisitReceipt, observationAgeNotice } = context.helpers
const id = '12345678-1234-4234-8234-123456789012'
const record = 'a'.repeat(32)
const pending = { request_id: id, record_id: record, device_udid: 'original-phone' }
const row = { record_id: record, simulated: false, evidence_source: 'phone_screenshot', coordinate: { lat: 25, lng: 121 } }
const receipt = { ...pending, state: 'acknowledged', coordinate: row.coordinate, gps_ack_at: 123, position_sequence: 5 }
function memory() {
  const values = new Map()
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key) }
}

test('lost GPS response survives reload; old ACK/idle do not unlock; exact read-only reconciliation does', async () => {
  const storage = memory()
  const journal = new RevisitJournal(() => storage)
  let writes = 0, reads = 0
  await assert.rejects(revisitObservation({ api: {
    status: async () => ({ running: false, operation_busy: false }),
    revisit: async body => { writes++; assert.equal(body.request_id, id); throw Error('response_lost') },
  }, result: row, udid: pending.device_udid, requestId: id, stillSelected: () => true,
  onDispatch: () => journal.begin(pending) }), /response_lost/)
  const reloaded = new RevisitJournal(() => storage)
  assert.equal(reloaded.blocked, true)
  assert.equal(revisitRecoveryPending({ running: false }, reloaded.pending), true)
  assert.equal(revisitRecoveryPending({ revisit_operation: { ...receipt, request_id: 'old-request' } }, reloaded.pending), true)
  assert.equal(revisitRecoveryPending({ revisit_operation: { ...receipt, state: 'uncertain' } }, reloaded.pending), true)
  const checked = await reconcileRevisitReceipt({ reconcileRevisit: async body => {
    reads++; assert.equal(body.udid, 'original-phone'); assert.equal(body.request_id, id); return receipt
  } }, reloaded.pending)
  assert.equal(checked.state, 'acknowledged')
  reloaded.clear()
  assert.equal(new RevisitJournal(() => storage).blocked, false)
  assert.equal(writes, 1)
  assert.equal(reads, 1)
})

test('concurrent manual calls and storage failure never create a second GPS write', async () => {
  const storage = memory()
  const journal = new RevisitJournal(() => storage)
  let writes = 0
  const options = { api: { status: async () => ({ running: false }),
    revisit: async () => { writes++; throw Error('lost') } }, result: row,
    udid: pending.device_udid, requestId: id, stillSelected: () => true, onDispatch: () => journal.begin(pending) }
  await Promise.allSettled([revisitObservation(options), revisitObservation(options)])
  assert.equal(writes, 1)
  const broken = new RevisitJournal(() => ({ ...storage, getItem: () => null, setItem: () => { throw Error('full') } }))
  await assert.rejects(revisitObservation({ ...options, onDispatch: () => broken.begin(pending) }), /journal_unavailable/)
  assert.equal(writes, 1)
  assert.equal(broken.blocked, true)
})

test('restart/mismatched reconciliation cannot clear durable protection; old observations are explicit', async () => {
  const storage = memory(), journal = new RevisitJournal(() => storage)
  journal.begin(pending)
  for (const api of [ { reconcileRevisit: async () => { throw Error('revisit_restart_evidence_unavailable') } },
    { reconcileRevisit: async () => ({ ...receipt, device_udid: 'new-selection' }) },
    { reconcileRevisit: async () => ({ ...receipt, request_id: 'old-request' }) } ]) {
    await assert.rejects(reconcileRevisitReceipt(api, journal.pending))
    assert.equal(new RevisitJournal(() => storage).blocked, true)
  }
  assert.match(observationAgeNotice({ observed_at: 1 }, 86_401_000), /24 小時前.*未重新確認/)
  assert.match(observationAgeNotice({}), /時間未取得/)
})

test('stale window cannot erase or overwrite another window request identity', () => {
  const storage = memory()
  const stale = new RevisitJournal(() => storage), writer = new RevisitJournal(() => storage)
  const otherEmpty = new RevisitJournal(() => storage)
  writer.begin(pending)
  assert.throws(() => stale.clear(), /request_conflict/)
  assert.equal(stale.unreadable, false)
  assert.equal(stale.pending.request_id, id)
  assert.equal(new RevisitJournal(() => storage).pending.request_id, id)
  assert.throws(() => otherEmpty.begin(pending), /pending_check_status/)
  assert.equal(otherEmpty.unreadable, false)
  assert.equal(otherEmpty.pending.request_id, id)
  const emptyBefore = new RevisitJournal(() => storage)
  assert.throws(() => emptyBefore.begin({ ...pending, request_id: '22345678-1234-4234-8234-123456789012' }))
  assert.equal(new RevisitJournal(() => storage).pending.request_id, id)
})
