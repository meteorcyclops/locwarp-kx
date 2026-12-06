const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const root = path.join(__dirname, '..')
const source = fs.readFileSync(path.join(root, 'src/services/mushroomPresentation.ts'), 'utf8')
const context = {}
vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, '') + ';this.hit=isMushroomHit;this.pending=isMushroomPending;this.pendingCandidates=pendingMushroomCandidates;this.priority=mushroomCandidatePriority;this.priorityLabel=mushroomCandidatePriorityLabel;this.candidateName=mushroomCandidateName;this.problem=mushroomProblem;this.progress=mushroomProgress;this.modeLabel=mushroomSearchModeLabel;this.modeDescription=mushroomSearchModeDescription;this.readinessLabel=mushroomReadinessLabel', context)
vm.runInNewContext('this.archived=archivedMushroomClues', context)
vm.runInNewContext('this.controllerDetail=mushroomControllerDetail', context)
vm.runInNewContext('this.pendingPointText=mushroomPendingPointText', context)
const actual = { simulated: false, outcome: 'found', items: [{ target: true, type: 'water', size: 'large', confidence: 0.99 }] }
test('time-budget completion is explicit', () => {
  assert.equal(context.progress({ state: 'completed', reason: 'scan_time_budget_complete' }), '已達設定時間，這次搜尋完成')
})
test('dark map rejection reports its known cause without asserting a real popup', () => {
  const text = context.progress({ state: 'needs_attention', reason: 'dark_map_card_detected',
    failure_reason: 'dark_map_card_detected' })
  assert.match(text, /疑似深色遮擋.*已停下/)
  assert.match(text, /地表或地名.*誤判/)
  assert.doesNotMatch(text, /原因尚無法確認/)
})
test('attempted points and waiting time are never presented as successful observations', () => {
  assert.match(context.progress({ state:'completed', reason:'scan_time_budget_complete', visited_count:7, valid_observation_count:0 }), /不算成功搜尋/)
  assert.match(context.progress({ state:'recovering', reason:'waiting_for_read_recovery', stage_elapsed_seconds:120 }), /停滯.*没有|停滯.*沒有/)
})
test('read-only timeout is a stopped scan, not an uncertain GPS operation', () => {
  const text = context.problem('read_recovery_timeout')
  assert.match(text, /這輪搜尋已停止/)
  assert.doesNotMatch(text, /尚未確認上次操作是否結束/)
  assert.equal(context.controllerDetail({ controller_stage: 'ready' }), null)
  assert.match(context.controllerDetail({ controller_stage: 'ready', capture: { blank: true } }), /黑畫面/)
  assert.doesNotMatch(context.controllerDetail({ controller_stage: 'ready', map_stability: { last_screen_state: 'unknown' } }), /控制通道未能就緒/)
})
test('radar waits visibly for screen recovery and distinguishes an unobserved GPS point at expiry', () => {
  const status = { state: 'recovering', reason: 'waiting_for_read_recovery', read_recovery_until_scan_end: true }
  assert.match(context.progress({ ...status, last_recovery_reason: 'screenshot_blank' }), /黑畫面.*自動繼續/)
  assert.match(context.progress({ ...status, last_recovery_reason: 'device_locked_or_unknown' }), /解鎖.*自動繼續/)
  assert.match(context.progress({ state: 'completed', reason: 'scan_time_budget_complete', visited_count: 0 }), /未取得有效觀測/)
  assert.match(context.progress({ state: 'completed', reason: 'scan_time_budget_complete', visited_count: 0, current_point_phase: 'gps_sent_waiting_frame' }), /已送出定位.*尚未取得有效畫面/)
})
test('search modes and controller recovery stay explicit in compact status text', () => {
  assert.equal(context.modeLabel('radar'), '快速找線索')
  assert.equal(context.modeLabel('verified'), '自動讀文字')
  assert.match(context.modeDescription('radar'), /持續巡點/)
  assert.match(context.modeDescription('radar'), /候選圖與座標/)
  assert.match(context.modeDescription('verified'), /安全候選.*大菇名稱/)
  assert.match(context.progress({ state: 'recovering', reason: 'waiting_for_read_recovery' }), /控制器正在恢復/)
  assert.match(context.progress({ state: 'observing', reason: 'fixture', read_recovery_state: 'retrying' }), /控制器正在恢復/)
  assert.match(context.progress({ state: 'needs_attention', reason: 'cleanup_failed', failure_reason: 'runner_exited' }), /控制助手已退出/)
})
test('pending point is visible after stop or reload without claiming an uncertain write succeeded', () => {
  assert.match(context.progress({ state: 'stopped', current_point_phase: 'gps_sent_waiting_frame' }), /已停止.*尚未取得有效畫面/)
  assert.match(context.pendingPointText('gps_sent_waiting_frame'), /沒有計入完成點/)
  assert.match(context.pendingPointText('gps_delivery_uncertain'), /是否完成尚未確認.*沒有自動重送/)
  assert.equal(context.pendingPointText('observation_recorded'), null)
  assert.equal(context.pendingPointText(undefined), null)
})
test('needs_attention is never shown as ready, without adding a restart lock', () => {
  const input = {
    status: { state: 'needs_attention', running: false }, recoveryWaiting: false,
    statusError: false, mustCheckStatus: false, deviceExists: true,
    searchMode: 'radar', calibrated: false, liveReady: true,
  }
  assert.equal(context.readinessLabel(input), '需確認狀態')
  assert.equal(context.readinessLabel({ ...input, status: { state: 'idle', running: false } }), '可開始')
})
test('only verified real five-element results appear in the main results and notifications', () => {
  assert.equal(context.hit(actual), true)
  assert.equal(context.hit({ ...actual, items: [{ target: true, type: 'electric', size: 'large', confidence: 0.90 }] }), true)
  for (const confidence of [0.89, undefined, Number.NaN, 1.01]) {
    const item = { target: true, type: 'water', size: 'large' }
    if (confidence !== undefined) item.confidence = confidence
    assert.equal(context.hit({ ...actual, items: [item] }), false, `confidence ${String(confidence)} must not notify`)
  }
  for (const result of [
    { ...actual, simulated: true }, { ...actual, simulated: undefined },
    { ...actual, outcome: 'unknown' }, { ...actual, items: [] },
    { ...actual, items: [{ target: true, type: 'water', size: 'normal' }] },
    { ...actual, items: [{ target: true, type: 'electric', size: 'normal' }] },
    { ...actual, outcome: 'unknown', items: [{ target: true, type: 'electric', size: 'large' }] },
  ]) assert.equal(context.hit(result), false)
})
test('pending candidates stay separate from confirmed hits and require real evidence', () => {
  const unknown = {
    simulated: false, outcome: 'unknown', items: [],
    pending_candidates: [{ candidate: { type: 'electric', score: 0.812, bbox: { x: 0.1, y: 0.2, width: 0.2, height: 0.2 } }, label: '大型', ocr_confidence: 0.74, reason: 'candidate_details_unverified' }],
  }
  assert.equal(context.hit(unknown), false)
  assert.equal(context.pending(unknown), true)
  const candidate = context.pendingCandidates(unknown)[0]
  assert.equal(candidate.type, 'electric')
  assert.equal(candidate.score, 0.812)
  assert.equal(candidate.ocrConfidence, 0.74)
  assert.equal(candidate.text, undefined)

  const inspected = {
    simulated: false, outcome: 'unknown', items: [],
    candidate_inspections: [{ candidate: { type: 'water', score: 0.41 }, result: { outcome: 'unknown' } }],
    candidate_failure: { reason: 'candidate_inspection_failed', candidate: { type: 'poison' } },
  }
  assert.equal(context.pending(inspected), true)
  assert.equal(context.pendingCandidates(inspected).length, 2)

  assert.equal(context.pending({ simulated: false, outcome: 'unknown', items: [], reason: 'no_candidates' }), false)
  assert.equal(context.pending({ ...unknown, simulated: true }), false)
  assert.equal(context.pending({ ...unknown, outcome: 'found' }), false)
})
test('pending candidates exclude confirmed non-target inspections and deduplicate the same unknown clue', () => {
  const candidate = { type: 'water', score: 0.41, bbox: { x: 0.1, y: 0.2, width: 0.2, height: 0.2 } }
  const result = {
    simulated: false, outcome: 'unknown', items: [],
    pending_candidates: [{ candidate, reason: 'candidate_details_unverified' }],
    candidate_inspections: [
      { candidate, result: { outcome: 'unknown', reason: 'candidate_details_unverified' } },
      { candidate: { type: 'fire', score: 0.91 }, result: { outcome: 'no_target' } },
      { candidate: { type: 'poison', score: 0.88 }, result: { outcome: 'found' } },
    ],
    candidate_failure: { candidate, reason: 'candidate_inspection_failed' },
  }
  const candidates = context.pendingCandidates(result)
  assert.equal(candidates.length, 1)
  assert.equal(candidates[0].type, 'water')
  assert.equal(candidates[0].reason, '候選詳情尚未核實')
  assert.doesNotMatch(candidates[0].reason, /[a-z]+_[a-z]+/)
})
test('resolved no-target inspections suppress the same raw icon candidate', () => {
  const candidate = { type: 'electric', score: 0.91, bbox: { x: 0.1, y: 0.2, width: 0.2, height: 0.2 } }
  const result = {
    simulated: false, outcome: 'unknown', items: [], icon_candidates: [candidate],
    candidate_inspections: [{ candidate, result: { outcome: 'no_target', items: [] } }],
  }
  assert.deepEqual(JSON.parse(JSON.stringify(context.pendingCandidates(result))), [])
  assert.equal(context.priority(result), null)
})
test('candidate budget and changed or disagreeing labels remain visible but are lower-priority clues', () => {
  const budget = { simulated: false, outcome: 'unknown', items: [], candidate_inspections: [
    { candidate: { type: 'electric', score: 0.99 }, result: { outcome: 'unknown', reason: 'candidate_inspection_budget', pending_candidates: [{ candidate: { type: 'electric', score: 0.99 }, reason: 'candidate_inspection_budget' }] } },
  ] }
  assert.equal(context.priority(budget), 'worth_revisit')
  assert.match(context.pendingCandidates(budget)[0].reason, /額度已用完/)

  const changed = { simulated: false, outcome: 'unknown', reason: 'candidate_changed', items: [], pending_candidates: [{ candidate: { type: 'fire', score: 0.99 }, reason: 'candidate_changed' }] }
  assert.equal(context.priority(changed), 'lower_clue')

  const disagreeing = { simulated: false, outcome: 'unknown', reason: 'callout_title_disagreement', items: [], pending_candidates: [{ candidate: { type: 'water', score: 0.99 }, text: '前次：水；本次：毒', reason: 'callout_title_disagreement' }] }
  assert.equal(context.priority(disagreeing), 'lower_clue')
  assert.match(context.pendingCandidates(disagreeing)[0].reason, /文字不一致/)
})
test('unsafe map refresh and plain unknowns stay out of revisit ranking', () => {
  const candidate = { type: 'electric', score: 0.99 }
  assert.equal(context.priority({ simulated: false, outcome: 'unknown', items: [], map_refresh_changed: false, pending_candidates: [{ candidate }] }), null)
  assert.equal(context.priority({ simulated: false, outcome: 'unknown', items: [], reason: 'map_refresh_unverified', pending_candidates: [{ candidate }] }), null)
  assert.equal(context.priority({ simulated: false, outcome: 'unknown', items: [], reason: 'no_candidates' }), null)
  assert.equal(context.priority({ simulated: false, outcome: 'no_target', items: [{ label: '一般蘑菇', target: false, size: 'normal', type: 'ordinary', confidence: 0.99 }], icon_candidates: [candidate] }), null)
  assert.equal(context.priority({ simulated: false, outcome: 'unknown', items: [{ label: '一般蘑菇', confidence: 0.99 }], pending_candidates: [{ candidate }] }), null)
  assert.equal(context.priority({ simulated: false, outcome: 'unknown', items: [{ label: '一般蘑菇', confidence: 0.89 }], pending_candidates: [{ candidate }] }), 'lower_clue')
  assert.equal(context.pending({ simulated: false, outcome: 'unknown', items: [], candidate_failure: { reason: 'candidate_inspection_failed' } }), false)
})
test('Lonigo high-similarity crystal with no callout stays visible as a lower clue', () => {
  const result = { simulated: false, outcome: 'unknown', reason: 'candidate_details_unverified',
    city_name: 'Lonigo', coordinate: { lat: 45.388115, lng: 11.387990 }, items: [],
    pending_candidates: [{ candidate: { type: 'crystal', score: 0.801995,
      bbox: { x: 0.0846375, y: 0.1942144, width: 0.1852704, height: 0.0615711 } },
      reason: 'candidate_tap_no_callout' }] }
  assert.equal(context.priority(result), 'lower_clue')
  assert.equal(context.pending(result), true)
  assert.equal(context.pendingCandidates(result)[0].score, 0.801995)
  assert.equal(context.hit(result), false)
  const uninspected = { ...result, pending_candidates: [{ ...result.pending_candidates[0], reason: 'candidate_inspection_budget' }] }
  assert.equal(context.priority(uninspected), 'worth_revisit')
})
test('an ordinary or changed mushroom cannot hide another worthwhile clue at the same point', () => {
  for (const first of [
    { type: 'fire', label: '一般 火蘑菇', ocr_confidence: 0.99, score: 0.95 },
    { type: 'fire', label: '一般 火蘑菇', ocr_confidence: 0.5, score: 0.95 },
    { type: 'fire', score: 0.95, reason: 'candidate_changed' },
    { type: 'crystal', score: 0.95, reason: 'candidate_tap_no_callout' },
  ]) {
    const result = { simulated: false, outcome: 'unknown', items: [], pending_candidates: [first,
      { type: 'water', score: 0.85, reason: 'candidate_inspection_budget' }] }
    assert.equal(context.priority(result), 'worth_revisit')
  }
})
test('candidate names use readable element labels and not internal type codes', () => {
  const result = { simulated: false, outcome: 'unknown', items: [], pending_candidates: [{ candidate: { type: 'electric', score: 0.8 } }] }
  assert.equal(context.candidateName(result), '電元素候選')
})
test('missing pending scores remain unknown instead of becoming zero', () => {
  const result = { simulated: false, outcome: 'unknown', items: [], icon_candidates: [{ type: 'fire' }] }
  const candidate = context.pendingCandidates(result)[0]
  assert.equal(candidate.score, undefined)
  assert.equal(candidate.ocrConfidence, undefined)
})
test('technical errors are converted to useful Chinese instructions', () => {
  for (const code of ['details_frame_unverified', 'calibration_session_changed', 'observer_cleanup_unverified', 'map_navigation_not_calibrated', 'controller_startup_timeout', 'unknown_internal_error']) {
    assert.doesNotMatch(context.problem(code), /[a-z]+_[a-z]+/)
  }
  assert.match(context.problem('details_frame_unverified'), /鳥瞰地圖/)
  assert.match(context.problem('calibration_action_pending'), /不要重複開始/)
  assert.match(context.problem('device_automation_busy'), /其他工作/)
  assert.match(context.problem('device_connection_changed'), /USB／Wi-Fi 控制通道被切換/)
  assert.doesNotMatch(context.problem('device_connection_changed'), /無法準備這台手機/)
  assert.match(context.problem('controller_startup_timeout'), /準備手機逾時/)
  assert.match(context.problem('controller_startup_timeout'), /沒有繼續定位/)
  const unstable = context.problem('map_frame_not_stable')
  assert.match(unstable, /畫面尚未穩定/)
  assert.match(unstable, /鳥瞰地圖穩定/)
  assert.doesNotMatch(unstable, /USB/)
})
test('controller safety failures keep their distinct recovery instructions', () => {
  const expected = {
    controller_check_failed: /確認控制助手.*確認目前狀態/,
    active_app_mismatch: /暫時無法確認遊戲前景.*確認目前狀態/,
    device_locked: /手機目前鎖定.*解鎖手機.*確認目前狀態/,
    runner_exited: /控制助手已退出.*沒有繼續自動化.*確認目前狀態/,
  }
  for (const [code, pattern] of Object.entries(expected)) {
    const message = context.problem(code)
    assert.doesNotMatch(message, /[a-z]+_[a-z]+/)
    assert.match(message, pattern)
  }
})
test('transient foreground mismatch is shown as an automatic read-only wait', () => {
  const message = context.progress({ state: 'capturing', running: true,
    controller_diagnostics: { controller_wait_reason: 'checking_game_foreground' } })
  assert.match(message, /搜尋仍在原地.*唯讀方式重試/)
  assert.match(message, /自動繼續/)
  assert.match(message, /不會重送定位/)
  assert.doesNotMatch(message, /已停/)
})
test('unknown states explain the stop without assuming a GPS cause', () => {
  const refresh = context.problem('map_refresh_unverified')
  const repeated = context.problem('too_many_unknown_frames')
  for (const message of [refresh, repeated]) {
    assert.doesNotMatch(message, /[a-z]+_[a-z]+/)
    assert.match(message, /確認目前狀態/)
    assert.match(message, /不要直接重複開始/)
  }
  assert.match(repeated, /連續幾次/)
  assert.match(refresh, /未確認遊戲跟上新位置/)
  assert.match(repeated, /遊戲畫面或蘑菇詳情/)
})
test('uncertain delivery asks for status confirmation without promising a retry', () => {
  const message = context.problem('scan_failed_delivery_may_be_uncertain')
  assert.doesNotMatch(message, /[a-z]+_[a-z]+/)
  assert.match(message, /完成狀態無法確認/)
  assert.match(message, /沒有自動重試/)
  assert.match(message, /確認目前狀態/)
  assert.doesNotMatch(message, /一定|成功/)
})
test('changed candidates and unreadable titles explain the safe next step', () => {
  const changed = context.problem('candidate_changed')
  assert.doesNotMatch(changed, /[a-z]+_[a-z]+/)
  assert.match(changed, /為避免誤點/)
  assert.match(changed, /穩定的鳥瞰地圖/)
  assert.match(changed, /確認目前狀態/)

  const title = context.problem('title_roi_unverified')
  assert.doesNotMatch(title, /[a-z]+_[a-z]+/)
  assert.match(title, /標題目前看不清楚/)
  assert.match(title, /未判定為找到/)
  assert.match(title, /確認目前狀態/)
})
test('progress exposes action not internal state names', () => {
  assert.match(context.progress({ state: 'settling' }), /等待遊戲地圖/)
  assert.match(context.progress({ state: 'needs_attention', reason: 'details_frame_unverified' }), /已停下/)
  assert.match(context.progress({ state: 'starting', controller_diagnostics: { controller_wait_reason: 'waiting_for_device_unlock' } }), /解鎖/)
  assert.match(context.progress({ state: 'needs_attention', reason: 'map_refresh_unverified' }), /未確認遊戲跟上新位置/)
  assert.match(context.progress({ state: 'needs_attention', reason: 'too_many_unknown_frames' }), /連續幾次/)
})
test('main UX keeps diagnostics collapsed, confirmation before quick start, and polling on active search', () => {
  const panel = fs.readFileSync(path.join(root, 'src/components/MushroomFinderPanel.tsx'), 'utf8')
  const main = panel.slice(panel.indexOf('return <section'), panel.indexOf('<details className="mushroom-advanced">'))
  assert.match(main, /從哪裡開始/)
  assert.match(main, /開始找菇/)
  assert.match(main, /開始搜尋 \{minutes\} 分鐘/)
  assert.doesNotMatch(main, /status\?\.reason|\{error\}|校準引導|預覽計畫|畫面雜湊/)
  assert.match(panel, /if \(!active && !status\?\.running.*status\?\.state !== 'recovering'/)
  assert.match(panel, /if \(!confirmation \|\| quickGuard.current \|\| revisitJournal.blocked \|\| mustCheckStatus \|\| statusError\) return/)
  assert.match(panel, /status\?\.state !== 'calibrating' \|\| calibrationBusy/)
  assert.match(panel, /待確認/)
  assert.match(panel, /isMushroomPending/)
  assert.match(panel, /觀測點：/)
  assert.match(panel, /OCR 信心值/)
  assert.match(panel, /未取得/)
  assert.match(panel, /搜尋時間/)
  assert.match(panel, /複製候選摘要/)
  assert.match(panel, /候選名稱：/)
  assert.match(panel, /候選觀測圖/)
  assert.match(panel, /max_cities: 100/)
})


test('preflight cancellation and timeout distinguish preparation from uncertain cleanup', () => {
  assert.match(context.problem('scan_preflight_timeout'), /檢查逾時.*尚未開始巡點/)
  assert.match(context.progress({ state: 'stopped', reason: 'scan_preflight_cancelled' }), /檢查已取消.*尚未開始巡點/)
  assert.match(context.problem('scan_cleanup_unverified'), /控制權仍保留.*不要重複開始/)
  assert.match(context.problem('read_operation_timeout'), /等待手機畫面逾時.*搜尋已停止/)
})

test('terminal failure and retained control remain visible despite stale recovery flags', () => {
  const status = { state: 'needs_attention', reason: 'scan_cleanup_unverified',
    failure_reason: 'scan_preflight_timeout', cleanup_reason: 'scan_cleanup_unverified',
    read_recovery_state: 'retrying', stage_elapsed_seconds: 120 }
  const text = context.progress(status)
  assert.match(text, /檢查逾時/)
  assert.match(text, /控制權仍保留.*不要重複開始/)
  assert.doesNotMatch(text, /正在只讀重試|自動繼續/)
})


test('retained running ownership after failure keeps attention badge and explicit no-observation cause', () => {
  const input = { status: { state: 'needs_attention', running: true }, recoveryWaiting: false,
    statusError: false, mustCheckStatus: false, deviceExists: true, searchMode: 'radar',
    calibrated: false, liveReady: true }
  assert.equal(context.readinessLabel(input), '需確認狀態')
  assert.equal(context.readinessLabel({ ...input, recoveryWaiting: true }), '需確認狀態')
  assert.match(context.progress({ state: 'needs_attention', reason: 'no_valid_observations' }), /未取得有效觀測.*不算成功搜尋/)
})


test('unresponsive passive read retains ownership without appearing to recover or replay writes', () => {
  const status = { state: 'needs_attention', running: true, reason: 'read_operation_unresponsive',
    failure_reason: 'read_operation_unresponsive', cleanup_reason: 'scan_cleanup_unverified',
    read_recovery_state: 'retrying' }
  const text = context.progress(status)
  assert.match(text, /唯讀畫面檢查尚未確認取消/)
  assert.match(text, /控制權仍保留至清理確認完成/)
  assert.match(text, /不會重送定位或點擊/)
  assert.doesNotMatch(text, /自動繼續|正在只讀重試/)
  assert.equal(context.readinessLabel({ status, recoveryWaiting: true }), '需確認狀態')
  assert.equal(context.progress({ state: 'paused' }), '搜尋已暫停')
})

vm.runInNewContext('this.routeReview=mushroomNeedsRouteReview', context)
test('saved navigation checkpoint has a specific explanation and read-only review entry', () => {
  assert.equal(context.routeReview('saved_route_checkpoint_present'), true)
  for (const code of [undefined, 'route_start_pending', 'unknown', 'checkpoint_save_failed']) assert.equal(context.routeReview(code), false)
  const message = context.problem('saved_route_checkpoint_present')
  assert.match(message, /捨棄這台手機的舊路線存檔/)
  assert.match(message, /連線.*續跑/)
  assert.doesNotMatch(message, /鳥瞰|尚未確認上次操作/)
  assert.match(context.progress({state:'needs_attention', reason:'saved_route_checkpoint_present'}), /路線存檔/)
})
test('admission guards explain their own remedy without blaming the game screen', () => {
  const guards = {simulation_not_idle:/導航/, route_start_pending:/準備啟動導航/, group_recovery_or_route_held:/多機/, petal_automation_busy:/種花/, cooldown_active:/冷卻/, device_resting:/休息/, device_not_connected:/未連線/}
  for (const [code, expected] of Object.entries(guards)) {
    assert.match(context.problem(code), expected)
    assert.doesNotMatch(context.problem(code), /鳥瞰|尚未確認上次操作/)
  }
  assert.doesNotMatch(context.problem('unrecognized_internal_failure'), /鳥瞰/)
})

test('candidate verification deadline never claims safe return or read retry', () => {
  const status = { state: 'observing', running: true, read_recovery_state: 'retrying',
    controller_diagnostics: { controller_wait_reason: 'candidate_verification_timeout' } }
  const text = context.progress(status)
  assert.match(text, /文字確認逾時.*等待控制器結束.*請勿重送/)
  assert.match(text, /尚未確認已回到地圖/)
  assert.doesNotMatch(text, /正在只讀重試|搜尋已停止/)
  assert.equal(context.readinessLabel({ status, recoveryWaiting: true }), '等待停止')
})


test('excluded diagnostic clues are reviewable even on no_target without entering candidate or hit lists', () => {
  const result = { simulated: false, outcome: 'no_target', items: [], detector_rejected_candidates: [
    { best_type: 'poison', score: .8, rejection_reason: 'unlocalized_background_proposal',
      bbox: { x: .2, y: .3, width: .1, height: .1 }, tap_allowed: false }] }
  assert.equal(context.archived(result).length, 1)
  assert.match(context.archived(result)[0].reason, /未定位.*背景疑慮/)
  assert.equal(context.pending(result), false)
  assert.equal(context.hit(result), false)
  assert.equal(context.archived({ ...result, simulated: true }).length, 0)
})

test('verification timeout remains visible after read-wait cleanup overwrites wait reason', () => {
  const status = { state: 'observing', running: true, controller_diagnostics: {
    controller_wait_reason: null, controller_error: 'candidate_verification_timeout' } }
  assert.match(context.progress(status), /文字確認逾時.*等待控制器結束/)
  assert.equal(context.readinessLabel({ status, recoveryWaiting: false }), '等待停止')
})


test('twelve edge exclusions cannot hide twenty archived background clues', () => {
  const edges = Array.from({ length: 12 }, () => ({ best_type: 'water', score: .7, rejection_reason: 'clipped_edge_window' }))
  const background = Array.from({ length: 20 }, () => ({ best_type: 'poison', score: .8, rejection_reason: 'unlocalized_background_proposal' }))
  const result = { simulated: false, outcome: 'no_target', items: [], detector_rejected_candidates: [...edges, ...background] }
  const clues = context.archived(result)
  assert.equal(clues.length, 32)
  assert.equal(clues.filter(clue => /背景疑慮/.test(clue.reason)).length, 20)
  assert.equal(context.pending(result), false)
  assert.equal(context.priority(result), null)
  assert.equal(context.hit(result), false)
  assert.equal(context.archived({ ...result, detector_rejected_candidates: [...edges, ...background, ...background] }).length, 32)
})


test('localized but unclassified object retains its review box without inventing score or target type', () => {
  const result = { simulated: false, outcome: 'no_target', items: [], detector_rejected_candidates: [{
    rejection_reason: 'localized_object_unclassified', tap_allowed: false,
    bbox: { x: .2, y: .3, width: .1, height: .1 } }] }
  const clues = context.archived(result)
  assert.equal(clues.length, 1)
  assert.equal(clues[0].reason, '已定位物件，類型未確認')
  assert.equal(clues[0].score, undefined)
  assert.equal(clues[0].type, undefined)
  assert.equal(clues[0].bbox.x, .2)
  assert.equal(context.pending(result), false)
  assert.equal(context.hit(result), false)
})

test('stage A waits and skips are explained as automatic, not as failures', () => {
  assert.match(context.progress({ state: 'settling', running: true, reason: 'waiting_for_cooldown' }), /冷卻.*自動/)
  assert.match(context.progress({ state: 'observing', running: true, reason: 'point_skipped' }), /跳過.*下一個/)
  assert.match(context.progress({ state: 'recovering', running: true, reason: 'reconnecting_controller' }), /自動重新連線.*不會重送定位/)
  assert.match(context.problem('device_not_allowed'), /授權這台手機找菇/)
  assert.match(context.problem('cooldown_active'), /等冷卻結束/)
})

test('wait hints name what the user can fix on the phone', () => {
  const vm2 = require('node:vm')
  const ctx = {}
  vm2.runInNewContext(require('node:module').stripTypeScriptTypes(require('node:fs').readFileSync('src/services/mushroomPresentation.ts', 'utf8'))
    .replace(/^import .*$/mg, '').replace(/export /g, '') + ';this.hint=mushroomWaitHint', ctx)
  assert.match(ctx.hint('dark_map_card_detected'), /彈窗/)
  assert.match(ctx.hint('device_locked_or_unknown'), /解鎖/)
  assert.match(ctx.hint('active_app_mismatch'), /前景/)
  assert.match(ctx.hint('map_view_unverified'), /鳥瞰/)
  assert.equal(ctx.hint('screenshot_timeout'), null)
  assert.equal(ctx.hint(null), null)
})

test('runner signature reminder: expired blocks, under a day warns, a healthy week stays quiet', () => {
  const ctx = {}
  vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, '') + ';this.notice=mushroomRunnerProfileNotice', ctx)
  assert.match(ctx.notice({ status: 'expired', seconds_left: -5 }), /已過期.*續簽/)
  assert.match(ctx.notice({ status: 'expiring', seconds_left: 5 * 3600 }), /約 5 小時後到期.*續簽/)
  assert.match(ctx.notice({ status: 'ok', seconds_left: 30 * 3600 }), /還有約 30 小時/)
  assert.equal(ctx.notice({ status: 'ok', seconds_left: 5 * 86400 }), null)
  assert.equal(ctx.notice({ status: 'unknown' }), null)
  assert.equal(ctx.notice(null), null)
})
