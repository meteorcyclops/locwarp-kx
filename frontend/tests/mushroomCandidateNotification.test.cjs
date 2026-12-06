const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const context = {}
for (const file of ['mushroomPresentation', 'mushroomCandidateNotification']) {
  const source = fs.readFileSync(`${__dirname}/../src/services/${file}.ts`, 'utf8')
  vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, ''), context)
}
vm.runInNewContext('this.hitActive=hitNoticeSessionActive;this.active=candidateNoticeSessionActive;this.Gate=CandidateNoticeGate;this.qualify=(result, session)=>qualifyCandidateNotice(result, session, 1000);this.hitNotice=qualifyHitNotice;this.pending=pendingMushroomCandidates', context)
const candidate = { type: 'electric', text: '電蘑菇', ocr_confidence: .95, bbox: { x: .2, y: .3, width: .1, height: .1 } }
function result(pending = [candidate], extra = {}) {
  return { observed_at: 1, outcome: 'unknown', simulated: false, items: [], record_id: 'r', session_id: 's',
    device_udid: 'd', evidence_source: 'phone_screenshot', map_navigation_verified: true, coordinate: { lat: 25, lng: 121 }, radar_observation_verified: true,
    pending_candidates: pending, ...extra }
}
test('name evidence qualifies but icon/low OCR/background/budget clues remain archive only', () => {
  assert.equal(context.qualify(result(), 's').length, 1)
  for (const clue of [ { ...candidate, text: '水池', type: 'water' }, { ...candidate, text: undefined, score: .99 },
    { ...candidate, ocr_confidence: .1 }, { ...candidate, text: '普通電蘑菇' },
    { ...candidate, reason: 'candidate_inspection_budget' }, { ...candidate, reason: 'candidate_tap_no_callout' },
    { ...candidate, type: 'fire' }, { ...candidate, bbox: undefined } ]) {
    assert.equal(context.qualify(result([clue]), 's').length, 0)
    assert.ok(context.pending(result([clue])).length)
  }
  for (const extra of [{ evidence_source: 'offline_upload' }, { map_navigation_verified: false }, { device_udid: '' }, { simulated: true }, { radar_observation_verified: false },
    { map_refresh_changed: false }, { session_id: 'old' }, { user_review: { status: 'dismissed' } }])
    assert.equal(context.qualify(result([candidate], extra), 's').length, 0)
})
test('shared throttle defers different targets while history and changed candidate sets do not repeat', () => {
  const gate = new context.Gate()
  assert.equal(gate.decide(result(), 's', false, 0).notify, false)
  assert.equal(gate.decide(result(), 's', true, 70_000).notify, false)
  const elsewhere = result([candidate], { coordinate: { lat: 25.01, lng: 121 }, record_id: 'r2' })
  assert.equal(gate.decide(elsewhere, 's', true, 70_000).notify, true)
  const third = result([candidate], { coordinate: { lat: 25.02, lng: 121 }, record_id: 'r3', observed_at: 70 })
  assert.equal(gate.decide(third, 's', true, 70_001).reason, 'throttled')
  assert.equal(gate.decide(third, 's', true, 130_000, false).reason, 'inactive')
  assert.equal(gate.decide(third, 's', true, 130_000, true).notify, true)
  const weak = { type: 'water', score: .99 }
  assert.equal(gate.decide(result([candidate, weak], { coordinate: elsewhere.coordinate }), 's', true, 200_000).notify, false)
  const differentObject = { ...candidate, bbox: { ...candidate.bbox, x: .7 } }
  assert.equal(gate.decide(result([differentObject], { coordinate: elsewhere.coordinate, observed_at: 200 }), 's', true, 200_000).notify, true)
})

test('versioned local-object and temporal proof remain reviewable but cannot notify without semantic evidence', () => {
  const object = { method: 'local_contrast_component_v1', localized: true,
    criteria: { compact_component: true, local_contrast: true, window_anchored: true },
    component_bbox: { x: .22, y: .32, width: .06, height: .06 },
    component_fill: .6, contrast_fraction: .4, value_contrast: 90, background_value: 40 }
  const temporal = { method: 'same_epoch_mutual_match_v1', consistent: true, frame_count: 2 }
  const clue = { type: 'electric', score: .8, bbox: candidate.bbox, object_evidence: object, temporal_evidence: temporal }
  assert.equal(context.qualify(result([{ candidate: clue }]), 's').length, 0)
  const retained = context.pending(result([{ candidate: clue }]))
  assert.equal(retained.length, 1)
  assert.equal(retained[0].objectEvidence.localized, true)
  assert.equal(retained[0].temporalEvidence.consistent, true)
  for (const bad of [ { ...clue, text: '水蘑菇', ocr_confidence: .95 }, { ...clue, object_evidence: undefined }, { ...clue, temporal_evidence: undefined },
    { ...clue, object_evidence: { ...object, localized: false } },
    { ...clue, object_evidence: { ...object, method: 'future_method' } },
    { ...clue, object_evidence: { ...object, criteria: {} } },
    { ...clue, object_evidence: { ...object, component_bbox: { ...object.component_bbox, x: .8 } } },
    { ...clue, object_evidence: { ...object, value_contrast: NaN } },
    { ...clue, object_evidence: { ...object, component_fill: -1 } },
    { ...clue, object_evidence: { ...object, contrast_fraction: 2 } },
    { ...clue, temporal_evidence: { ...temporal, consistent: false } },
    { ...clue, temporal_evidence: { ...temporal, method: 'just_two_frames' } },
    { ...clue, temporal_evidence: { ...temporal, frame_count: 1 } },
  ]) {
    assert.equal(context.qualify(result([bad]), 's').length, 0)
    assert.ok(context.pending(result([bad])).length)
  }
})

test('adjacent same-type objects are distinct; changing weak elements does not retrigger one object', () => {
  const gate = new context.Gate()
  const small = { ...candidate, bbox: { x: .2, y: .3, width: .03, height: .03 } }
  assert.equal(gate.decide(result([small]), 's', true, 0).notify, true)
  const nearby = { ...small, bbox: { ...small.bbox, x: .24 } }
  assert.equal(gate.decide(result([nearby]), 's', true, 60_000).notify, true)
  assert.equal(gate.decide(result([small, { type: 'water', score: .8 }]), 's', true, 120_000).notify, false)
})


test('retained ownership and paused or stopped sessions never deliver queued notices', () => {
  for (const state of ['needs_attention', 'stopping', 'paused', 'pausing', 'recovering', 'completed', 'stopped'])
    assert.equal(context.active({ running: true, state }), false)
  assert.equal(context.active({ running: true, state: 'observing' }), true)
  assert.equal(context.active({ running: false, state: 'observing' }), false)
  assert.equal(context.active({ running: true, state: 'observing', controller_diagnostics: {
    controller_error: 'candidate_verification_timeout' } }), false)
})

test('old/missing time remains on cards but cannot notify; found notification needs complete fresh source proof', () => {
  const gate = new context.Gate()
  assert.equal(gate.decide(result(), 's', true, 200_000).notify, false)
  assert.equal(gate.decide(result([], { observed_at: undefined }), 's', true, 1000).notify, false)
  const found = result([], { outcome: 'found', navigation_roundtrip_verified: true, map_callout_binding_verified: true,
    items: [{ target: true, type: 'fire', size: 'large', confidence: .99 }] })
  assert.equal(context.hitNotice(found, 's', 'd', 1000), true)
  for (const changed of [{ session_id: 'old' }, { evidence_source: undefined }, { device_udid: 'wrong' },
    { navigation_roundtrip_verified: false }, { map_callout_binding_verified: false }, { observed_at: undefined }])
    assert.equal(context.hitNotice({ ...found, ...changed }, 's', 'd', 1000), false)
  assert.equal(context.hitNotice(found, 's', 'd', 200_000), false)
})

test('same score cannot lend unbound OCR evidence to either of two separate objects', () => {
  const one = { type: 'fire', score: .7, bbox: { x: .2, y: .3, width: .1, height: .1 } }
  const two = { ...one, bbox: { ...one.bbox, x: .6 } }
  const unbound = { type: 'fire', score: .7, text: '大型火蘑菇', ocr_confidence: .95 }
  const data = result([one, two], { candidate_failure: unbound })
  assert.equal(context.qualify(data, 's').length, 0)
  assert.equal(context.pending(data).filter(item => item.bbox).length, 2)
})


test('found notices allow a fresh final completion but never attention, pause, recovery, stop or cleanup', () => {
  assert.equal(context.hitActive({ running: false, state: 'completed' }), true)
  assert.equal(context.hitActive({ running: true, state: 'observing' }), true)
  for (const state of ['needs_attention', 'paused', 'stopped', 'recovering', 'stopping'])
    for (const running of [true, false]) assert.equal(context.hitActive({ running, state }), false)
  assert.equal(context.hitActive({ running: false, state: 'completed', cleanup_reason: 'unverified' }), false)
  assert.equal(context.hitActive({ running: true, state: 'completed' }), false)
})

test('notification name must be one affirmative full title, never negated, descriptive or mixed types', () => {
  for (const text of ['沒有火蘑菇', '大型火蘑菇 大型水蘑菇', '火蘑菇候選未確認', '可能是火蘑菇', '不是火蘑菇', '未找到火蘑菇']) {
    const data = result([{ ...candidate, type: 'fire', text, ocr_confidence: .99 }])
    assert.equal(context.qualify(data, 's').length, 0, text)
    assert.ok(context.pending(data).length)
  }
  for (const text of ['大型電蘑菇', '大型电蘑菇', '大 火焰 蘑菇']) {
    const type = text.includes('火') ? 'fire' : 'electric'
    assert.equal(context.qualify(result([{ ...candidate, type, text, label: text, ocr_confidence: .99 }]), 's').length, 1)
  }
})

test('radar marker-classifier clues notify with an honest radar label', () => {
  // Shape copied from device run 93c7fc8f's observed_icon_candidates.
  const temporal = { method: 'same_epoch_mutual_match_v1', consistent: true, frame_count: 2 }
  const radar = { type: 'crystal', score: 1, template_id: 'marker-knn-v1', anchor: 'red_dot',
    bbox: { x: .08, y: .61, width: .12, height: .05 }, temporal_evidence: temporal }
  const [notice] = context.qualify(result([radar]), 's')
  assert.equal(notice.element, 'crystal')
  assert.match(notice.name, /^水晶蘑菇（雷達判斷，待回看）$/)
  for (const weak of [
    { ...radar, template_id: undefined },                 // old icon similarity: still archive only
    { ...radar, template_id: 'reference-window-v3' },
    { ...radar, score: .75 },
    { ...radar, type: 'regular' },
    { ...radar, temporal_evidence: undefined },
    { ...radar, temporal_evidence: { ...temporal, consistent: false } },
    { ...radar, temporal_evidence: { ...temporal, frame_count: 1 } },
    { ...radar, bbox: undefined },
    { ...radar, text: '水池' },                            // contradicting text wins
  ]) assert.equal(context.qualify(result([weak]), 's').length, 0, JSON.stringify(weak))
  for (const extra of [{ radar_observation_verified: false }, { map_navigation_verified: false }, { session_id: 'old' },
    { user_review: { status: 'dismissed' } }])
    assert.equal(context.qualify(result([radar], extra), 's').length, 0)
})
