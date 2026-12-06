import React from 'react'
import { createRoot } from 'react-dom/client'
import MushroomFinderPanel from '../../src/components/MushroomFinderPanel'
const scenario = new URLSearchParams(window.location.search).get('scenario') || 'ready'
let statusFailures = 0
let cityFailure = false
let startFailure = false
let startRequests = 0
let revisitRequests = Number(sessionStorage.getItem('fixture-revisit-count') || 0)
let reconcileAllowed = false
let revisitFailure = false
const candidateRow: any = { record_id: 'a'.repeat(32), simulated: false, evidence_source: 'phone_screenshot', outcome: 'unknown', screen_state: 'map', reason: 'candidate_details_unverified', observed_at: 1789443200,
  city_name: 'Asigliano Veneto（UI測試）', coordinate: { lat: 45.304513, lng: 11.446266 }, items: [], density_count: null,
  pending_candidates: [{ candidate: { type: 'electric', score: .778, bbox: { x: .4, y: .45, width: .15, height: .08 } }, reason: 'candidate_tap_no_callout' }],
  user_review: JSON.parse(sessionStorage.getItem('fixture-user-review') || 'null') }

const result = { outcome: 'found', screen_state: 'mushroom_details', reason: 'synthetic_fixture_only', items: [{ label: '大型火焰蘑菇', size: 'large', type: 'fire', family: 'element', target: true, confidence: 1 }], density_count: null, simulated: true, city_name: 'Lonigo', coordinate: { lat: 45.3869, lng: 11.3873 } }
let status: any = { state: 'idle', reason: 'offline_fixture_only', running: false, session_id: null, device_udid: null, dry_run: true, visited_count: 0, found_count: 0, unknown_count: 0, current_point: null, plan: null, results: [], capabilities: { offline_ocr: true, phone_observation: false, live_traversal_enabled: false } }
if (scenario !== 'offline') status.capabilities = { ...status.capabilities, live_traversal_enabled: true, calibrated_devices: ['fixture-phone'] }
if (scenario.startsWith('radar-')) {
  status = { ...status, search_mode: 'radar', dry_run: false,
    capabilities: { ...status.capabilities, phone_observation: true, managed_controller: true, live_channel_available: true,
      live_traversal_enabled: false, calibrated_devices: [], icon_navigation_calibrated: false } }
}
if (['radar-recovering', 'radar-clue', 'radar-black-recovery', 'radar-pending-completed', 'radar-gps-uncertain'].includes(scenario)) {
  const stamp = Date.now() / 1000
  const clue = { ...candidateRow, session_id: 'fixture-radar', reason: 'radar_candidates_observed',
    radar_observation_verified: true, map_refresh_changed: true, observed_at: stamp - 30,
    pending_candidates: [{ ...candidateRow.pending_candidates[0], reason: 'radar_candidate_unverified', tap_allowed: false }] }
  status = { ...status, state: scenario === 'radar-recovering' ? 'recovering' : 'completed',
    reason: scenario === 'radar-recovering' ? 'waiting_for_read_recovery' : 'scan_time_budget_complete',
    running: scenario === 'radar-recovering', session_id: 'fixture-radar', device_udid: 'fixture-phone',
    started_at: stamp - 195, elapsed_seconds: scenario === 'radar-recovering' ? 195 : 1800,
    duration_seconds: 1800, remaining_seconds: scenario === 'radar-recovering' ? 1605 : 0,
    last_observation_at: stamp - 30, last_progress_at: stamp - 30, stage_elapsed_seconds: 15,
    read_recovery_state: scenario === 'radar-recovering' ? 'retrying' : 'recovered',
    read_recovery_count: 1, read_recovery_attempt: 2,
    current_point: { city_name: 'Lonigo（UI測試）', lat: 45.38, lng: 11.38, kind: 'seed' },
    visited_count: 12, planned_point_count: 20, planned_points_visited_count: 12,
    cities_visited_count: 8, scan_phase: 'city_center', candidate_count: 1, results: [clue] }
}
if (scenario === 'radar-black-recovery') status = { ...status, state: 'recovering', running: true,
  reason: 'waiting_for_read_recovery', read_recovery_state: 'retrying', read_recovery_until_scan_end: true,
  last_recovery_reason: 'screenshot_blank', remaining_seconds: 1605, elapsed_seconds: 195,
  current_point_phase: 'gps_sent_waiting_frame', gps_write_attempts: 13 }
if (scenario === 'radar-pending-completed') status = { ...status, current_point_phase: 'gps_sent_waiting_frame', gps_write_attempts: 13 }
if (scenario === 'radar-gps-uncertain') status = { ...status, state: 'needs_attention', reason: 'gps_delivery_uncertain',
  failure_reason: 'gps_delivery_uncertain', current_point_phase: 'gps_delivery_uncertain', gps_write_attempts: 13 }
if (scenario === 'error') status = { ...status, state: 'needs_attention', reason: 'details_frame_unverified' }
if (scenario === 'radar-loading-error') status = { ...status, state: 'needs_attention',
  reason: 'map_frame_not_stable', failure_reason: 'map_frame_not_stable', search_mode: 'radar',
  session_id: 'fixture-loading-error', device_udid: 'fixture-phone', running: false,
  started_at: Date.now() / 1000 - 14, elapsed_seconds: 14, duration_seconds: 1800,
  remaining_seconds: 1786, visited_count: 0, read_recovery_state: 'failed' }
if (scenario === 'result-actions') {
  const receipt = JSON.parse(sessionStorage.getItem('fixture-revisit-receipt') || 'null')
  status = { ...status, state: 'completed', results: [{ ...candidateRow, user_review: null }],
    revisit_operation: receipt, operation_busy: receipt?.state === 'uncertain' }
}
if (scenario === 'verified-journey') {
  status = JSON.parse(sessionStorage.getItem('fixture-verified-status') || 'null') || { ...status,
    capabilities: { ...status.capabilities, phone_observation: true, live_traversal_enabled: true,
      managed_controller: true, live_channel_available: true, calibrated_devices: ['fixture-phone'] } }
}
const notices = JSON.parse(sessionStorage.getItem('fixture-notices') || '[]')
if (scenario === 'radar-review') {
  const review = { ...candidateRow, record_id:'d'.repeat(32), session_id:'fixture-review',
    device_udid:'fixture-phone', observed_at:Date.now()/1000, reason:'radar_objects_for_review',
    pending_candidates:[], icon_candidates:[], user_review:null,
    radar_observation_verified:true, map_navigation_verified:true,
    review_clues:[{ bbox:{x:.2,y:.3,width:.1,height:.06}, method:'rimmed_marker_object_v1',
      review_only:true, tap_allowed:false, size_verified:false, edge_clipped:true,
      temporal_evidence:{method:'same_epoch_mutual_review_v1',consistent:true,frame_count:2} }] }
  status = { ...status, session_id:'fixture-review', device_udid:'fixture-phone',
    state:'completed', running:false, dry_run:false, results:[review], visited_count:1,
    found_count:0, candidate_count:0, review_observation_count:1, started_at:Date.now()/1000-1800 }
}
const toasts = JSON.parse(sessionStorage.getItem('fixture-toasts') || '[]')
const evidenceRequests: string[] = []
;(window as any).electronAPI = { notifyMushroomHit: async (payload: unknown) => {
  notices.push(payload); sessionStorage.setItem('fixture-notices', JSON.stringify(notices))
  return { ok: true, status: 'shown' }
} }
;(window as any).locwarpFixture = {
  writes: () => revisitRequests, allowReconcile: () => { reconcileAllowed = true },
  receipt: () => status.revisit_operation,
  starts: () => startRequests, notices: () => notices, toasts: () => toasts, evidence: () => evidenceRequests,
  invalidateReview: () => { status.results = status.results.map((row: any) => ({...row,radar_observation_verified:false})) },
  publishObjectOnly: () => {
    const candidate = { type: 'fire', score: .9, bbox: { x: .4, y: .45, width: .15, height: .08 }, size_verified: false,
      object_evidence: { method: 'local_contrast_component_v1', localized: true,
        criteria: { compact_component: true, local_contrast: true, window_anchored: true },
        component_bbox: { x: .42, y: .46, width: .1, height: .05 }, component_fill: .6, contrast_fraction: .5,
        value_contrast: 80, background_value: 60 },
      temporal_evidence: { method: 'same_epoch_mutual_match_v1', consistent: true, frame_count: 2 } }
    status = { ...status, state: 'observing', running: true, results: [{ ...candidateRow,
      record_id: 'c'.repeat(32), user_review: null, device_udid: 'fixture-phone', session_id: 'fixture-verified-session',
      observed_at: Date.now() / 1000, radar_observation_verified: true, map_navigation_verified: true,
      pending_candidates: [{ candidate, reason: 'radar_candidate_unverified' }] }] }
  },
  completeVerified: () => {
    const found = { ...candidateRow, record_id: 'b'.repeat(32), user_review: null,
      session_id: 'fixture-verified-session', device_udid: 'fixture-phone', observed_at: Date.now() / 1000,
      outcome: 'found', pending_candidates: [], reason: 'fixture_verified_only',
      navigation_roundtrip_verified: true, map_detail_binding_verified: true,
      items: [{ label: '大型火焰蘑菇', size: 'large', type: 'fire', target: true, confidence: .99 }] }
    status = { ...status, state: 'completed', running: false, results: [found], visited_count: 1, found_count: 1 }
    sessionStorage.setItem('fixture-verified-status', JSON.stringify(status))
  },
}
window.fetch = async (input, init) => {
  const url = String(input)
  if (!url.includes('/api/mushrooms/')) throw new Error('Offline fixture blocks external network')
  const body = init?.body && typeof init.body === 'string' ? JSON.parse(init.body) : {}
  let reply: any = status
  if (url.endsWith('/status') && statusFailures > 0) {
    statusFailures--
    return new Response(JSON.stringify({ detail: { code: 'fixture_read_unavailable' } }), { status: 503 })
  } else if (url.includes('/evidence/')) {
    evidenceRequests.push(url.split('/').pop()!)
    return new Response('<svg xmlns="http://www.w3.org/2000/svg" width="320" height="160"><rect width="320" height="160" fill="purple"/><text x="12" y="80" fill="white">OFFLINE FIXTURE EVIDENCE</text></svg>', { headers: { 'Content-Type': 'image/svg+xml' } })
  } else if (url.endsWith('/history')) {
    reply = { records: scenario === 'verified-journey' ? status.results : scenario === 'result-actions' ? [candidateRow] : scenario.startsWith('radar-') ? status.results : [] }
  } else if (url.endsWith('/review')) {
    const reviewed = scenario === 'verified-journey' ? status.results.find((row: any) => row.record_id === body.record_id) : candidateRow
    reviewed.user_review = body.status === 'unreviewed' ? null : { status: body.status, element: body.element, source: 'user', reviewed_at: Date.now() / 1000 }
    sessionStorage.setItem('fixture-user-review', JSON.stringify(reviewed.user_review))
    if (scenario === 'verified-journey') sessionStorage.setItem('fixture-verified-status', JSON.stringify(status))
    reply = reviewed
  } else if (url.endsWith('/revisit/reconcile')) {
    if (!reconcileAllowed) return new Response(JSON.stringify({ detail: { code: 'revisit_restart_evidence_unavailable' } }), { status: 409 })
    if (body.request_id !== status.revisit_operation?.request_id || body.udid !== status.revisit_operation?.device_udid)
      return new Response(JSON.stringify({ detail: { code: 'revisit_request_conflict' } }), { status: 409 })
    reply = { ...status.revisit_operation, state: 'acknowledged', gps_ack_at: Date.now() / 1000, position_sequence: revisitRequests }
    status = { ...status, revisit_operation: reply, operation_busy: false }
    sessionStorage.setItem('fixture-revisit-receipt', JSON.stringify(reply))
  } else if (url.endsWith('/revisit')) {
    revisitRequests++
    sessionStorage.setItem('fixture-revisit-count', String(revisitRequests))
    const counter = document.getElementById('fixture-revisit-count')
    if (counter) counter.textContent = `模擬定位 ${revisitRequests} 次（未連手機）`
    if (revisitFailure) {
      revisitFailure = false
      const receipt = { request_id: body.request_id, record_id: body.record_id, device_udid: body.udid,
        coordinate: candidateRow.coordinate, state: 'uncertain', reason: 'revisit_delivery_uncertain' }
      status = { ...status, revisit_operation: receipt, operation_busy: true }
      sessionStorage.setItem('fixture-revisit-receipt', JSON.stringify(receipt))
      throw new Error('fixture_gps_response_lost')
    }
    reply = { request_id: body.request_id, record_id: body.record_id, device_udid: body.udid, coordinate: candidateRow.coordinate, gps_ack_at: Date.now() / 1000, position_sequence: revisitRequests, reason: 'observation_point_revisited_target_not_reverified' }
  } else if (url.includes('/inspect?')) {
    reply = { outcome: 'unknown', screen_state: 'map', reason: 'synthetic_candidate_ui_fixture_only', items: [], density_count: null, simulated: true, icon_candidates: [{ type: 'fire', score: .75, bbox: { x: .4, y: .45, width: .18, height: .06 }, size_verified: false }], detection_elapsed_ms: 30 }
  } else if (url.endsWith('/cities')) {
    if (cityFailure) { cityFailure = false; return new Response(JSON.stringify({ detail: { code: 'fixture_cities_unavailable' } }), { status: 503 }) }
    reply = { cities: [{ name: 'Lonigo', lat: 45.3869, lng: 11.3873 }], available_count: 1, cached: true }
  } else if (url.endsWith('/preview')) {
    reply = { plan_id: 'fixture-plan', warnings: ['人口密度不是遊戲菇密度；尚未建立實際密度紀錄。'], cities: body.cities.map((x: any, i: number) => ({ ...x, id: `${i}`, density_source: 'unknown' })), points: body.cities.map((x: any, i: number) => ({ ...x, id: `p${i}`, city_name: x.name, kind: 'seed' })), limits: body.options }
    status = { ...status, state: 'preview_ready', reason: 'fixture_preview', plan: reply }
  } else if (url.endsWith('/start')) {
    startRequests++
    const counter = document.getElementById('fixture-start-count')
    if (counter) counter.textContent = `模擬啟動請求 ${startRequests} 次（未連手機）`
    if (startFailure) { startFailure = false; throw new Error('fixture_delivery_uncertain') }
    if (scenario === 'verified-journey') {
      if (body.search_mode !== 'verified') throw new Error('fixture_expected_verified_mode')
      status = { ...status, state: 'classifying', reason: 'fixture_reading_names', running: true,
        session_id: 'fixture-verified-session', device_udid: 'fixture-phone', dry_run: false, search_mode: 'verified' }
      return new Response(JSON.stringify(status))
    }
    // UI-only transport: it cannot contact a device or any external service.
    if (!body.dry_run) { status = { ...status, state: 'needs_attention', reason: 'details_frame_unverified' }; return new Response(JSON.stringify(status)) }
    status = { ...status, state: 'completed', reason: 'dry_run_complete_fixture_only', session_id: 'fixture-session', visited_count: 3, found_count: 1, unknown_count: 1, results: [result, { ...result, outcome: 'no_target', items: [{ ...result.items[0], label: '普通藍色蘑菇', target: false }], city_name: '第二城市' }, { ...result, outcome: 'unknown', items: [], city_name: '第三城市' }] }; reply = status
  } else if (url.endsWith('/stop')) { status = { ...status, state: 'stopped', reason: 'fixture_stopped' }; reply = status }
  return new Response(JSON.stringify(reply), { headers: { 'Content-Type': 'application/json' } })
}
createRoot(document.getElementById('root')!).render(<React.StrictMode><div style={{ background: '#10131b', color: '#fff', minHeight: '100vh', width: 420, maxWidth: '100%', fontFamily: 'system-ui' }}><div style={{ padding: 8, background: '#44391c', fontSize: 11 }}>UI 測試資料 · 不連手機、不改 GPS</div>{scenario === 'startup-recovery' && <div><button onClick={() => { statusFailures = 2 }}>模擬兩次狀態讀取失敗</button><button onClick={() => { cityFailure = true }}>模擬城市查詢失敗</button><button onClick={() => { startFailure = true }}>模擬啟動回應遺失</button><p id="fixture-start-count">模擬啟動請求 0 次（未連手機）</p></div>}{scenario === 'result-actions' && <div><button onClick={() => { status = { ...status, running: true, state: 'settling' } }}>模擬搜尋中</button><button onClick={() => { status = { ...status, running: false, state: 'completed' } }}>模擬搜尋完成</button><button onClick={() => { revisitFailure = true }}>模擬定位回應遺失</button><p id="fixture-revisit-count">模擬定位 0 次（未連手機）</p></div>}<MushroomFinderPanel active onNotify={message => { toasts.push(message); sessionStorage.setItem('fixture-toasts', JSON.stringify(toasts)) }} devices={scenario === 'offline' ? [] : [{ udid: 'fixture-phone', name: 'iPhone（測試）' }]} getMapBounds={() => ({ south: 45.37, north: 45.40, west: 11.37, east: 11.40 })} bookmarks={[{ name: 'Lonigo', lat: 45.3869, lng: 11.3873 }, { name: '台北', lat: 25.03, lng: 121.56 }]} /></div></React.StrictMode>)
