import React from 'react'
import { createRoot } from 'react-dom/client'

const ordinary = ['白色花瓣', '黃色花瓣', '紅色花瓣', '藍色花瓣']
const names = [...ordinary, '白色洋桔梗', '紅色扶桑花', '黃色向日葵', '藍色睡蓮', '白色繡球花']
const stamp = () => Date.now() / 1000
const entries = names.map((name, index) => ({ id: name, name, ordinary: index < 4,
  count: index === 7 ? null : [89, 106, 3, 130, 185, 78, 203, 0, 120][index],
  confidence: index === 7 ? 0.5 : 0.99,
  identity_verified: ![3, 4, 7].includes(index),
  count_verified: ![3, 4, 7, 8].includes(index),
  current: index !== 8,
  // Blue and white bellflower reproduce the kx26.5 partial-page result.  A
  // verified special flower remains available to prove explicit enrollment.
  verified: ![3, 4, 7, 8].includes(index),
  location: { page_index: Math.floor(index / 2), view_rank: index, label_y: 0.12 + (index % 2) * 0.24,
    neighbor_names: names.slice(Math.max(0, index - 1), index + 2), scan_id: 'fixture-scan', evidence_at: stamp() } }))
const coverage = {
  scan_id: 'fixture-scan', top_confirmed: true, bottom_confirmed: true, slot_evidence: true,
  seen_slots: 14, recognized_slots: 9, empty_slots: 3, continuity_gaps: 0,
  // A complete page traversal can still leave an obscured slot.  This is
  // deliberately not a percentage and must not be treated as every flower.
  unresolved_slots: [{ row: 2, column: 1, state: 'obscured', page: 3, name: null }],
  views: [{ page: 0, offset: 0, anchors: ['白色花瓣', '黃色花瓣'] }, { page: 4, offset: 8, anchors: ['白色繡球花'] }],
  pages_seen: 5, evidence_at: stamp(), complete: false,
}
let queue = { revision: 1, applied_revision: 1, repeat: true, entries: ordinary.map((flower_id) => ({ flower_id, reserve: 0 })) }
let status: Record<string, unknown> = {
  available: true, unavailable_reason: null, device_udid: '00008000-0000000000000001',
  device_name: 'My iPhone', state: 'watching', enabled: true, reason: 'planting',
  worker_running: true, restart_ready: false,
  current_flower: ordinary[0], remaining: 89, inventory: Object.fromEntries(entries.map((entry) => [entry.name, entry.count])),
  observed_at: stamp(), last_switch_at: stamp() - 50, switch_count: 4, events: [], threshold: 5, order: ordinary, session_id: 'fixture-only',
  planting_rate: { per_minute: 9.9, window_seconds: 356, speed_mps: 18,
    by_speed: [{ speed_mps: 12, per_minute: 6.1, minutes: 7.2 }, { speed_mps: 18, per_minute: 9.9, minutes: 22.4 }] },
  catalog: { state: 'partial', reason: 'coverage_incomplete', page_count: 5, updated_at: stamp(), entries, scan_id: 'fixture-scan', coverage },
  diagnostics: { capture_seconds: 0.23, ocr_seconds: 0.32, total_seconds: 0.71,
    action_fresh: true, observation_fresh: true, selection_before: ordinary[0], selection_after: ordinary[0], planting: true,
    scan_phase: 'capture', scan_page: 1, scan_retry: 0, scan_max_retries: 3,
    scan_frame_names_changed: false, scan_frame_max_y_delta: 0,
    scan_frame_count_before: 4, scan_frame_count_after: 4 },
}
const scenario = new URLSearchParams(window.location.search).get('scenario')
if (scenario === 'stopping') status = {
  ...status, enabled: false, state: 'needs_attention', reason: 'stop_timeout',
  diagnostics: {
    ...(status.diagnostics as object),
    queue_progress: {
      current: ordinary[0], next: ordinary[1], position: 1, total: ordinary.length, locate: null,
      entries: ordinary.map((flower_id, index) => ({ flower_id, state: index === 0 ? 'current' : 'ready', last_count: index === 0 ? 89 : 106, observed_at: stamp() })),
      finished: false,
    },
  },
}
if (scenario === 'partial') status = { ...status, catalog: { ...(status.catalog as object), state: 'partial', reason: 'catalog_scan_partial', coverage: { ...(status.catalog as any).coverage, bottom_confirmed: false, complete: false } } }
if (scenario === 'off') status = { ...status, enabled: false, worker_running: false, restart_ready: true, state: 'off', reason: 'off' }
if (scenario === 'low-stock-read-retry') status = {
  ...status,
  state: 'waiting', enabled: true, reason: 'low_stock_read_retry',
  remaining: null,
  inventory: { ...(status.inventory as Record<string, unknown>), [ordinary[0]]: null },
  diagnostics: {
    ...(status.diagnostics as object),
    issues: [{ code: 'source_count_unreadable', flower: ordinary[0] }], skipped: [],
    planting: true, header_remaining: null, observation_only: true, needs_manual_check: false,
    recovery_attempt: 1, max_recovery_attempts: 3, wait_elapsed_seconds: 4, retry_in_seconds: 2,
    scan_phase: null, scan_page: null, scan_retry: null, scan_max_retries: null,
  },
}
if (scenario === 'petals-exhausted-manual-start') status = {
  ...status,
  state: 'waiting', enabled: true, reason: 'petals_exhausted_manual_start',
  current_flower: ordinary[0], remaining: 0,
  inventory: { ...(status.inventory as Record<string, unknown>), [ordinary[0]]: 0 },
  diagnostics: {
    ...(status.diagnostics as object),
    issues: [], skipped: [], planting: false, header_remaining: 0,
    observation_only: true, needs_manual_check: true,
    // Deliberately retain stale values in the mock response: the UI must
    // hide them for a terminal/manual state rather than present old retries.
    recovery_attempt: 2, max_recovery_attempts: 3, wait_elapsed_seconds: 42, retry_in_seconds: 2,
    scan_phase: null, scan_page: null, scan_retry: null, scan_max_retries: null,
  },
}
if (scenario === 'signature-expired') status = {
  ...status,
  state: 'needs_attention', enabled: false, reason: 'needs_attention', worker_running: false, restart_ready: true,
  observed_at: null,
  diagnostics: { ...(status.diagnostics as object), controller_stage: 'runner_wait', controller_error: 'runner_exited',
    controller_last_error: 'runner_signature_invalid', controller_transport: 'wifi_worker_rsd' },
}
// Runner signing: expired for the stopped scenario, 30 hours left while
// watching ('runner-expiring'), otherwise five days.
let runner: Record<string, any> = {
  profile: { status: 'ok', expires_at: stamp() + 5 * 86400, seconds_left: 5 * 86400 },
  renewal: { state: 'idle', step: null, error: null, ready: true, unavailable_reason: null, last_expires_at: null },
}
if (scenario === 'signature-expired') runner = { ...runner, profile: { status: 'expired', expires_at: stamp() - 3600, seconds_left: -3600 } }
if (scenario === 'runner-expiring') runner = { ...runner, profile: { status: 'ok', expires_at: stamp() + 30 * 3600, seconds_left: 30 * 3600 } }
const fixture = { requests: [] as { path: string; method: string; body: unknown }[], conflictNext: false }
Object.assign(window, { petalFixture: fixture })

// No fetch can reach a live desktop backend or phone from this fixture.
window.fetch = async (input, options) => {
  const path = new URL(String(input), window.location.origin).pathname
  if (!path.startsWith('/api/petals/')) throw new Error('fixture disallows external requests')
  const body = options?.body ? JSON.parse(String(options.body)) : null
  fixture.requests.push({ path, method: options?.method ?? 'GET', body })
  if (path.endsWith('/runner/renew')) {
    runner = { ...runner, renewal: { ...runner.renewal, state: 'running', step: 'building', started_at: stamp() } }
    return new Response(JSON.stringify(runner), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  if (path.endsWith('/runner')) {
    return new Response(JSON.stringify(runner), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  if (options?.method === 'POST') {
    if (path.endsWith('/queue')) {
      if (fixture.conflictNext || body.revision !== queue.revision) {
        fixture.conflictNext = false
        queue = { ...queue, revision: queue.revision + 1, entries: [...queue.entries].reverse() }
        return new Response(JSON.stringify({ detail: { code: 'queue_revision_conflict' } }), { status: 409 })
      }
      queue = { ...body, revision: queue.revision + 1, applied_revision: queue.revision + 1 }
    } else if (path.endsWith('/start')) {
      status = { ...status, worker_running: true, restart_ready: false, enabled: true, state: 'watching', reason: 'planting' }
    } else if (path.endsWith('/stop')) {
      status = { ...status, worker_running: false, restart_ready: true, enabled: false, state: 'off', reason: 'stopped_actions_only',
        catalog: { ...(status.catalog as object), state: 'partial', reason: 'catalog_scan_stopped',
          coverage: { ...(status.catalog as any).coverage, bottom_confirmed: false, complete: false, evidence_at: stamp() } } }
    } else if (path.endsWith('/catalog/scan')) {
      status = { ...status, worker_running: true, restart_ready: false, reason: 'catalog_page_settling',
        diagnostics: { ...(status.diagnostics as object), scan_phase: 'page_stable', scan_page: 1, scan_retry: 0, scan_max_retries: 3,
          scan_frame_names_changed: false, scan_frame_max_y_delta: 0, scan_frame_count_before: 4, scan_frame_count_after: 4 },
        catalog: { ...(status.catalog as object), state: 'scanning', reason: 'catalog_page_retry', page_count: 1,
          coverage: { ...(status.catalog as any).coverage, top_confirmed: false, bottom_confirmed: false, complete: false, evidence_at: stamp() } } }
    }
  }
  return new Response(JSON.stringify({ ...status, queue }), { status: 200, headers: { 'Content-Type': 'application/json' } })
}
const { default: PetalAssistantPanel } = await import('../../src/components/PetalAssistantPanel')
createRoot(document.getElementById('root')!).render(<PetalAssistantPanel />)
