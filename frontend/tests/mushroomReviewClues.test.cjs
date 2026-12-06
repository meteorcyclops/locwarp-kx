const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const source = fs.readFileSync('src/services/mushroomPresentation.ts', 'utf8')
const context = {}
vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, '')
  + ';this.review=mushroomReviewClues;this.hit=isMushroomHit;this.pending=isMushroomPending;this.priority=mushroomCandidatePriority', context)
const clue = () => ({ bbox: { x:.2, y:.3, width:.1, height:.06 }, method:'rimmed_marker_object_v1',
  review_only:true, tap_allowed:false, size_verified:false, edge_clipped:false,
  temporal_evidence:{ method:'same_epoch_mutual_review_v1', consistent:true, frame_count:2 } })
const row = () => ({ simulated:false, outcome:'unknown', reason:'radar_objects_for_review', items:[],
  radar_observation_verified:true, map_navigation_verified:true, review_clues:[clue()] })

test('review object is visible separately and never becomes a hit or typed pending candidate', () => {
  const result=row()
  assert.equal(context.review(result).length,1)
  assert.equal(context.review({...row(),review_clues:[{...clue(),method:'rimmed_marker_object_v2'}]}).length,1)
  assert.equal(context.pending(result),false)
  assert.equal(context.hit(result),false)
  assert.equal(context.priority(result),null)
})
test('old, covered, unbound or malformed review payloads are not promoted', () => {
  for (const change of [{simulated:true},{outcome:'no_target'},{radar_observation_verified:false},
    {map_navigation_verified:false},{review_clues:null}]) {
    assert.equal(context.review({...row(),...change}).length,0)
  }
  for (const change of [{tap_allowed:true},{size_verified:true},{review_only:false},{method:'other'},
    {temporal_evidence:{consistent:true,frame_count:1}}, {bbox:{x:.95,y:.3,width:.1,height:.1}},
    {bbox:{x:true,y:.3,width:.1,height:.1}}, {bbox:{x:.2,y:.3,width:NaN,height:.1}}]) {
    assert.equal(context.review({...row(),review_clues:[{...clue(),...change}]}).length,0)
  }
})
test('review list is bounded without depending on an invented element or score', () => {
  const result=row(); result.review_clues=Array.from({length:30},clue)
  assert.equal(context.review(result).length,12)
  assert.equal(context.review(result)[0].type,undefined)
  assert.equal(context.review(result)[0].score,undefined)
})
test('main review section is open, exposes saved evidence and overlays without gesture controls', () => {
  const panel=fs.readFileSync('src/components/MushroomFinderPanel.tsx','utf8')
  assert.match(panel,/details open className="mushroom-result-group mushroom-review-group"/)
  assert.match(panel,/查看框選觀測圖/)
  assert.match(panel,/!candidateResults.length && !reviewResults.length/)
  const overlay=panel.slice(panel.indexOf('<svg viewBox="0 0 100 100"'),panel.indexOf('</svg>',panel.indexOf('<svg viewBox="0 0 100 100"')))
  assert.match(overlay,/aria-hidden="true"/)
  assert.doesNotMatch(overlay,/onClick|tap|probe|revisit/)
  const css=fs.readFileSync('src/components/MushroomFinderPanel.css','utf8')
  assert.match(css,/mushroom-review-image svg[^}]*pointer-events: none/)
})
