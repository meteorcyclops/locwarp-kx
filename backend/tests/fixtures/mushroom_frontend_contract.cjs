// Execute actual TS functions against statuses serialized by the Python service.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const path = require('node:path')
const { stripTypeScriptTypes } = require('node:module')
const context = {}
const root = path.resolve(__dirname, '../../..')
for (const name of ['mushroomPresentation', 'mushroomCandidateNotification']) {
  const source = fs.readFileSync(path.join(root, 'frontend/src/services', `${name}.ts`), 'utf8')
  vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, ''), context)
}
vm.runInNewContext('this.active=candidateNoticeSessionActive;this.Gate=CandidateNoticeGate;this.pending=pendingMushroomCandidates;this.archived=archivedMushroomClues;this.qualify=qualifyCandidateNotice', context)
const cases = JSON.parse(fs.readFileSync(0, 'utf8'))
function notify(status, now) {
  const gate = new context.Gate()
  return status.results.some(result => gate.decide(result, status.session_id, true,
    now, context.active(status), status.device_udid).notify)
}
const live = cases.fresh.observing
assert.equal(live.running, true)
assert.equal(notify(live, cases.fresh.now), true, 'positive control: real serialized fresh observation qualifies')
assert.equal(notify(cases.fresh.final, cases.fresh.now), false, 'completed cannot notify')
const hydrated = new context.Gate()
assert.equal(hydrated.decide(live.results[0], live.session_id, false, cases.fresh.now, true, live.device_udid).notify, false)
assert.equal(hydrated.decide(live.results[0], live.session_id, true, cases.fresh.now, true, live.device_udid).notify, false, 'reload hydration remains silent')
assert.equal(cases.failed.final.state, 'needs_attention')
assert.equal(notify(cases.failed.final, cases.failed.now), false)
assert.equal(cases.failed.attention.running, true, 'attention snapshot still has an owned task')
assert.equal(notify(cases.failed.attention, cases.failed.now), false, 'fault is not active merely because owner is live')
assert.equal(notify(cases.unknown.observing, cases.unknown.now), false, 'plain unknown cannot create a candidate')
assert.equal(context.pending(cases.unknown.observing.results[0]).length, 0)
for (const stamp of [undefined, 1, cases.fresh.now / 1000 + 3600]) {
  const result = { ...live.results[0], observed_at: stamp }
  assert.equal(context.qualify(result, live.session_id, cases.fresh.now, live.device_udid).length, 0, 'missing/stale/future timestamp rejected')
}
const multiple = cases.multiple.observing
const pending = context.pending(multiple.results[0])
assert.equal(pending.filter(item => item.bbox).length, 2, 'same-score different objects remain visible')
assert.ok(pending.filter(item => item.bbox).every(item => !item.text && item.ocrConfidence === undefined), 'unlocated OCR cannot borrow either object box')
assert.equal(notify(multiple, cases.multiple.now), false, 'unlocated high OCR cannot produce a named notification')
const archived = cases.archive.observing
assert.equal(context.pending(archived.results[0]).length, 0)
assert.equal(context.archived(archived.results[0]).length, 1, 'bbox-only unclassified object survives complete service/store/JSON chain')
assert.equal(notify(archived, cases.archive.now), false)
const staticObject = cases.distractor.observing
assert.ok(context.pending(staticObject.results[0]).length, 'geometric distractor remains reviewable')
assert.equal(notify(staticObject, cases.distractor.now), false, 'local shape plus two still frames cannot justify a mushroom notice')
for (const name of ['conflicting', 'negative', 'descriptive']) {
  const example = cases[name]
  assert.ok(context.pending(example.observing.results[0]).length, 'uncertain OCR remains reviewable')
  assert.equal(notify(example.observing, example.now), false, `${name} OCR must not become a named notification`)
}
for (const example of Object.values(cases)) {
  const stored = example.persisted[0]
  const liveResult = example.observing.results[0]
  assert.deepEqual(context.pending(stored), context.pending(liveResult), 'SQLite reload preserves object-level clues and OCR binding')
  assert.deepEqual(context.archived(stored), context.archived(liveResult), 'SQLite reload preserves review-only archive')
  const reloadGate = new context.Gate()
  assert.equal(reloadGate.decide(stored, example.observing.session_id, false, example.now, true, example.observing.device_udid).notify, false, 'persisted history hydration cannot interrupt')
}
console.log('service/store/JSON/frontend contract passed')
