const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')

const root = path.join(__dirname, '..')
const apiSource = fs.readFileSync(path.join(root, 'src/services/petalApi.ts'), 'utf8')
const panelSource = fs.readFileSync(path.join(root, 'src/components/PetalAssistantPanel.tsx'), 'utf8')
const appSource = fs.readFileSync(path.join(root, 'src/App.tsx'), 'utf8')
const cssSource = fs.readFileSync(path.join(root, 'src/components/PetalAssistantPanel.css'), 'utf8')
const { stripTypeScriptTypes } = require('node:module')
const vm = require('node:vm')
const logic = {}
vm.runInNewContext(stripTypeScriptTypes(apiSource).replace(/^import .*$/mg, '').replace(/export /g, '')
  + '; this.controls = petalControlAvailability; this.normalize = normalizePetalStatus; this.normalizeDiagnostics = normalizePetalDiagnostics; this.normalizeCatalog = normalizePetalCatalog; this.normalizeQueue = normalizePetalQueue; this.moveQueue = movePetalQueueEntry; this.flowerMatches = petalFlowerMatches;', logic)
const panelLogic = {}
panelLogic.PETAL_THRESHOLD = 5
panelLogic.PETAL_COUNT_TTL_SECONDS = 43_200
panelLogic.petalFlowerMatches = logic.flowerMatches
const panelHelperStart = panelSource.indexOf('const POLL_INTERVAL_MS')
const panelHelperEnd = panelSource.indexOf('function diagnosticHasEvidence')
const panelCatalogHelperStart = panelSource.indexOf('function inventoryLabel')
const panelCatalogHelperEnd = panelSource.indexOf('const PetalReserveInput')
assert.ok(panelHelperStart >= 0 && panelHelperEnd > panelHelperStart)
assert.ok(panelCatalogHelperStart >= 0 && panelCatalogHelperEnd > panelCatalogHelperStart)
vm.runInNewContext(stripTypeScriptTypes(
  panelSource.slice(panelHelperStart, panelHelperEnd) + panelSource.slice(panelCatalogHelperStart, panelCatalogHelperEnd),
).replace(/export /g, '')
  + '; this.waitElapsed = petalWaitElapsedSeconds; this.retryIn = petalRetryInSeconds; this.statusFreshness = petalStatusFreshness; this.recoveryActive = petalRecoveryActive; this.recoveryTelemetry = petalRecoveryTelemetryActive; this.reasonLabel = petalReasonLabel; this.displayState = petalDisplayState; this.scanProgress = petalScanProgressLabel; this.controllerStage = petalControllerStageLabel; this.controllerError = petalControllerErrorLabel; this.controllerTransport = petalControllerTransportLabel; this.controllerCleanupError = petalControllerCleanupErrorLabel; this.controllerFailure = petalControllerFailureLabel; this.controllerWaiting = petalControllerWaitingReason; this.catalogCoverage = petalCatalogCoverageLabel; this.catalogComplete = catalogCoverageComplete; this.sortCatalog = sortCatalogEntries; this.sortQueue = sortQueueEntries; this.queueSummary = queueSummary; this.catalogAgeLabel = petalCatalogAgeLabel; this.catalogStale = catalogIsStale; this.progressPosition = petalQueueProgressPosition; this.progressActive = petalQueueProgressIsActive;', panelLogic)

test('off with no screenshot can start, locked/stale/error watcher can still stop', () => {
  const base = { available: true, device_udid: '00008000-0000000000000001', device_name: 'My iPhone', state: 'off', enabled: false, observed_at: null, worker_running: false, restart_ready: true }
  assert.equal(logic.controls(base, true, false).canStart, true)
  assert.equal(logic.controls(base, false, false).canStart, false)
  assert.equal(logic.controls({ ...base, state: 'waiting', enabled: true }, false, false).canStop, true)
  assert.equal(logic.controls({ ...base, state: 'needs_attention' }, true, false).canStart, true)
  assert.equal(logic.controls({ ...base, state: 'starting', enabled: true }, true, false).canStart, false)
  assert.equal(logic.controls({ ...base, device_udid: 'other-device' }, true, false).canStart, false)
})

test('foreground budget exhaustion preserves the specific manual recovery instruction, never claims auto-resume', () => {
  const helpers = {}
  vm.runInNewContext(stripTypeScriptTypes(panelSource.slice(panelHelperStart, panelHelperEnd))
    .replace(/export /g, '') + '; this.timeoutLabel = petalControllerWaitTimeoutLabel;', helpers)
  const base = logic.normalize({ state: 'needs_attention', reason: 'controller_foreground_failed',
    diagnostics: { controller_stage: 'foreground', controller_error: 'timeout',
      controller_wait_reason: 'waiting_for_game_foreground' } })
  assert.match(helpers.timeoutLabel(base), /等待遊戲回到前景逾時/)
  assert.match(helpers.timeoutLabel(base), /這次檢查已結束/)
  assert.match(helpers.timeoutLabel(base), /重新檢查並啟用/)
  assert.doesNotMatch(helpers.timeoutLabel(base), /自動重新/)
  const unlocked = { ...base, diagnostics: { ...base.diagnostics, controller_wait_reason: 'waiting_for_device_unlock' } }
  assert.match(helpers.timeoutLabel(unlocked), /等待手機解鎖逾時/)
  for (const changes of [{ controller_error: 'connection_lost' }, { controller_wait_reason: null },
    { controller_stage: 'wda_ready' }, { controller_cleanup_error: 'cleanup_unverified' }]) {
    assert.equal(helpers.timeoutLabel({ ...base, diagnostics: { ...base.diagnostics, ...changes } }), '')
  }
  assert.equal(helpers.timeoutLabel({ ...base, state: 'waiting' }), '')
})

test('requests time out without replay and obsolete pre-action polls are ignored', () => {
  assert.match(apiSource, /AbortSignal\.timeout/)
  assert.match(apiSource, /AbortSignal\.any/)
  assert.match(panelSource, /epoch !== epochRef\.current/)
  assert.match(panelSource, /epochRef\.current \+= 1/)
})

test('petal API is iPhone-scoped and uses the existing desktop auth convention', () => {
  assert.match(apiSource, /PETAL_DEVICE_UDID\s*=\s*'00008000-0000000000000001'/)
  assert.match(apiSource, /PETAL_DEVICE_NAME\s*=\s*'My iPhone'/)
  assert.match(apiSource, /getDesktopApiToken\(\)/)
  assert.match(apiSource, /X-LocWarp-Desktop-Token/)
  assert.match(apiSource, /GET', PETAL_STATUS_PATH/)
  assert.match(apiSource, /POST', PETAL_START_PATH/)
  assert.match(apiSource, /POST', PETAL_STOP_PATH/)
  assert.match(apiSource, /udid:\s*PETAL_DEVICE_UDID[\s\S]*confirmed:\s*true/)
})

test('ordinary defaults and threshold remain visible while queue is customizable', () => {
  assert.match(apiSource, /PETAL_FLOWER_ORDER\s*=\s*\['white', 'yellow', 'red', 'blue'\]/)
  assert.match(apiSource, /PETAL_THRESHOLD\s*=\s*5/)
  assert.match(panelSource, /剩餘 ≤ \{PETAL_THRESHOLD\} 片時依序換花/)
  assert.match(panelSource, /不會自動開始種花/)
  assert.match(panelSource, /不會停止手機正在種花或 GPS/)
})

test('status polling is two seconds, non-overlapping, and aborts on unmount', () => {
  assert.match(panelSource, /const POLL_INTERVAL_MS = 2_000/)
  assert.match(panelSource, /pollInFlightRef\.current/)
  assert.match(panelSource, /window\.setInterval\(\(\) => \{ void poll\(\) \}, POLL_INTERVAL_MS\)/)
  assert.match(panelSource, /window\.clearInterval\(pollTimer\)/)
  assert.match(panelSource, /pollControllerRef\.current\?\.abort\(\)/)
  assert.match(panelSource, /actionControllerRef\.current\?\.abort\(\)/)
})

test('failed actions do not optimistically change server status', () => {
  assert.match(panelSource, /const next = kind === 'start'/)
  assert.match(panelSource, /setStatus\(next\)/)
  assert.match(panelSource, /setActionError\(petalErrorMessage\(error\)\)/)
  assert.doesNotMatch(panelSource, /setStatus\(.*enabled\s*:/)
})

test('normalizes optional diagnostics, nested cards, aliases, and malformed evidence safely', () => {
  const status = logic.normalize({
    available: true,
    state: 'waiting',
    enabled: true,
    current_flower: '白色花瓣',
    remaining: 8,
    inventory: { '白色花瓣': { count: 8 }, red: -1, blue: 'unknown' },
    diagnostics: {
      issues: [
        { code: 'frame_stale', flower: '白色花瓣' },
        { code: 42, flower: {} },
        null,
        'screen_size_mismatch',
      ],
      skipped: [{ code: 'count_unreadable', flower: '紅花' }, { flower: 'blue' }],
      frame_age_seconds: 8.5,
      planting: true,
      header_remaining: 8,
      wait_elapsed_seconds: 12.2,
      retry_in_seconds: 2,
      recovery_attempt: 2,
      max_recovery_attempts: 3,
      updated_at: 1_700_000_005,
      source: '白色花瓣',
      target: 'yellow',
      action: 'tap_label',
      action_stage: 'acknowledged',
      ack_at: 1_700_000_000,
      controller_stage: 'native_tunnel',
      controller_error: 'device_not_found',
      controller_transport: 'native_rsd',
      controller_elapsed_seconds: 25.4,
      controller_cleanup_error: 'cleanup_unverified',
      controller_last_error: 'connection_lost',
      controller_reconnect_attempt: 2,
    },
  })

  assert.deepEqual(JSON.parse(JSON.stringify(status.inventory)), { white: 8, red: null, blue: null })
  assert.deepEqual(JSON.parse(JSON.stringify(status.diagnostics.issues)), [
    { code: 'frame_stale', flower: 'white' },
    { code: 'screen_size_mismatch', flower: null },
  ])
  assert.deepEqual(JSON.parse(JSON.stringify(status.diagnostics.skipped)), [
    { code: 'count_unreadable', flower: 'red' },
  ])
  assert.deepEqual(JSON.parse(JSON.stringify(status.diagnostics)), {
    issues: [
      { code: 'frame_stale', flower: 'white' },
      { code: 'screen_size_mismatch', flower: null },
    ],
    skipped: [{ code: 'count_unreadable', flower: 'red' }],
    frame_age_seconds: 8.5,
    planting: true,
    observation_only: null,
    needs_manual_check: null,
    header_remaining: 8,
    wait_elapsed_seconds: 12.2,
    retry_in_seconds: 2,
    recovery_attempt: 2,
    max_recovery_attempts: 3,
    scan_phase: null,
    scan_page: null,
    scan_retry: null,
    scan_max_retries: null,
    scan_frame_names_changed: null,
    scan_frame_max_y_delta: null,
    scan_frame_count_before: null,
    scan_frame_count_after: null,
    updated_at: 1_700_000_005,
    source: 'white',
    target: 'yellow',
    action: 'tap_label',
    action_stage: 'acknowledged',
    ack_at: 1_700_000_000,
    controller_stage: 'native_tunnel',
    controller_error: 'device_not_found',
    controller_transport: 'native_rsd',
    controller_elapsed_seconds: 25.4,
    controller_cleanup_error: 'cleanup_unverified',
    controller_last_error: 'connection_lost',
    controller_wait_reason: null,
    controller_reconnect_attempt: 2,
    capture_seconds: null,
    ocr_seconds: null,
    total_seconds: null,
    action_fresh: null,
    observation_fresh: null,
    selection_before: null,
    selection_after: null,
    queue_progress: null,
  })
})

test('diagnostics fallback stays unknown instead of inventing counts or booleans', () => {
  const status = logic.normalize({
    diagnostics: {
      issues: [{ code: 'future_backend_code', flower: 'purple' }],
      skipped: 'not-an-array',
      frame_age_seconds: -4,
      planting: 'true',
      header_remaining: 5.5,
      wait_elapsed_seconds: Infinity,
      retry_in_seconds: null,
      recovery_attempt: -1,
      max_recovery_attempts: '3',
      ack_at: {},
      controller_stage: 'usb',
      controller_error: 'lost',
      controller_transport: 'usb',
      controller_elapsed_seconds: -1,
      controller_cleanup_error: 'cleanup_failed',
      controller_last_error: 'lost',
    },
  })

  assert.deepEqual(JSON.parse(JSON.stringify(status.diagnostics.issues)), [{ code: 'future_backend_code', flower: 'purple' }])
  assert.deepEqual(JSON.parse(JSON.stringify(status.diagnostics.skipped)), [])
  assert.equal(status.diagnostics.frame_age_seconds, null)
  assert.equal(status.diagnostics.planting, null)
  assert.equal(status.diagnostics.header_remaining, null)
  assert.equal(status.diagnostics.wait_elapsed_seconds, null)
  assert.equal(status.diagnostics.retry_in_seconds, null)
  assert.equal(status.diagnostics.recovery_attempt, null)
  assert.equal(status.diagnostics.max_recovery_attempts, null)
  assert.equal(status.diagnostics.ack_at, null)
  assert.equal(status.diagnostics.controller_stage, null)
  assert.equal(status.diagnostics.controller_error, null)
  assert.equal(status.diagnostics.controller_transport, null)
  assert.equal(status.diagnostics.controller_elapsed_seconds, null)
  assert.equal(status.diagnostics.controller_cleanup_error, null)
  assert.equal(status.diagnostics.controller_last_error, null)
  assert.deepEqual(JSON.parse(JSON.stringify(logic.normalizeDiagnostics(null))), {
    issues: [],
    skipped: [],
    frame_age_seconds: null,
    planting: null,
    observation_only: null,
    needs_manual_check: null,
    header_remaining: null,
    wait_elapsed_seconds: null,
    retry_in_seconds: null,
    recovery_attempt: null,
    max_recovery_attempts: null,
    scan_phase: null,
    scan_page: null,
    scan_retry: null,
    scan_max_retries: null,
    scan_frame_names_changed: null,
    scan_frame_max_y_delta: null,
    scan_frame_count_before: null,
    scan_frame_count_after: null,
    updated_at: null,
    source: null,
    target: null,
    action: null,
    action_stage: null,
    ack_at: null,
    controller_stage: null,
    controller_error: null,
    controller_transport: null,
    controller_elapsed_seconds: null,
    controller_cleanup_error: null,
    controller_last_error: null,
    controller_wait_reason: null,
    controller_reconnect_attempt: null,
    capture_seconds: null,
    ocr_seconds: null,
    total_seconds: null,
    action_fresh: null,
    observation_fresh: null,
    selection_before: null,
    selection_after: null,
    queue_progress: null,
  })
})

test('diagnostics UI distinguishes recovery, optional skips, blocking issues, and terminal safety', () => {
  assert.match(panelSource, /辨識恢復中/)
  assert.match(panelSource, /等待辨識恢復/)
  assert.match(panelSource, /阻擋問題/)
  assert.match(panelSource, /略過的可選花/)
  assert.match(panelSource, /DIAGNOSTIC_COLLAPSE_LIMIT/)
  assert.match(panelSource, /petalRecoveryActive\(status\)/)
  assert.match(panelSource, /觸控動作已暫停/)
  assert.match(panelSource, /GPS 不受影響/)
  assert.match(panelSource, /frame_age_seconds/)
  assert.match(panelSource, /retry_in_seconds/)
  assert.match(panelSource, /updated_at/)
  assert.match(panelSource, /diagnosticClockDelta/)
  assert.match(apiSource, /updated_at: nonNegativeNumberOrNull\(record\.updated_at\)/)
})

test('controller diagnostics normalize and label only closed values', () => {
  const status = logic.normalize({
    reason: 'controller_native_tunnel_failed',
    diagnostics: {
      controller_stage: 'native_tunnel',
      controller_error: 'device_not_found',
      controller_transport: 'native_rsd',
      controller_elapsed_seconds: 25,
      controller_cleanup_error: 'cleanup_unverified',
      controller_last_error: 'connection_lost',
    },
  })
  assert.equal(status.diagnostics.controller_stage, 'native_tunnel')
  assert.equal(status.diagnostics.controller_error, 'device_not_found')
  assert.equal(status.diagnostics.controller_transport, 'native_rsd')
  assert.equal(status.diagnostics.controller_elapsed_seconds, 25)
  assert.equal(status.diagnostics.controller_cleanup_error, 'cleanup_unverified')
  assert.equal(status.diagnostics.controller_last_error, 'connection_lost')
  assert.equal(panelLogic.controllerStage('native_tunnel'), '原生通道')
  assert.equal(panelLogic.controllerError('device_not_found'), '找不到裝置')
  assert.equal(panelLogic.controllerTransport('native_rsd'), '已配對原生通道（USB／Wi-Fi）')
  assert.equal(panelLogic.controllerStage('usb'), '未驗證')
  assert.equal(panelLogic.controllerError('lost'), '未驗證')
  assert.equal(panelLogic.controllerTransport('usb'), '未驗證')
  assert.equal(panelLogic.controllerCleanupError('cleanup_unverified'), '清理結果未驗證')
  assert.equal(panelLogic.controllerCleanupError('cleanup_failed'), '未驗證')
  assert.match(panelLogic.controllerFailure('controller_wda_ready_failed'), /WDA 就緒/)
  assert.equal(panelLogic.controllerFailure('controller_unknown_failed'), '')
  assert.match(panelSource, /手機連線診斷/)
  assert.match(panelSource, /OCR／畫面辨識診斷/)
  assert.match(panelSource, /畫面尚未讀取；OCR 尚未開始，這不是辨識失敗。/)
  assert.match(panelSource, /控制通道中斷，保留最近畫面紀錄；觸控已暫停。/)
  assert.match(panelSource, /controllerReady/)
  assert.match(panelSource, /controller_cleanup_error/)
  assert.match(panelSource, /controller_last_error/)
  assert.doesNotMatch(panelSource, /controller_cleanup_failed: '.*尚未讀取/)
  assert.doesNotMatch(panelSource, /controller_unavailable: '.*尚未讀取/)
})

test('diagnostic clock follows worker epoch across repeated GET responses', () => {
  const epochSeconds = 1_700_000_000
  const diagnostics = {
    wait_elapsed_seconds: 6,
    retry_in_seconds: 4,
    updated_at: epochSeconds,
  }
  const firstReceivedAt = epochSeconds * 1_000 + 100
  const repeatedReceivedAt = epochSeconds * 1_000 + 2_000
  const now = epochSeconds * 1_000 + 3_000
  // A second GET must use the same worker emission epoch, not reset its clock
  // to the newest HTTP receive time.
  assert.equal(panelLogic.waitElapsed(diagnostics, repeatedReceivedAt, now), 9)
  assert.equal(panelLogic.retryIn(diagnostics, repeatedReceivedAt, now), 1)
  assert.equal(panelLogic.waitElapsed(diagnostics, firstReceivedAt, now), 9)
})

test('disabled terminal recovery does not keep a wait/retry timer alive', () => {
  const terminal = {
    enabled: false,
    state: 'needs_attention',
    reason: 'inventory_or_screen_unverified',
  }
  assert.equal(panelLogic.recoveryActive(terminal), false)
  assert.equal(panelLogic.recoveryActive({ ...terminal, enabled: true, state: 'waiting' }), true)
})

test('unknown source count is a distinct read retry, never a menu-open instruction', () => {
  const status = logic.normalize({
    enabled: true,
    state: 'waiting',
    reason: 'source_count_unreadable',
    remaining: null,
    diagnostics: {
      issues: [{ code: 'source_count_unreadable', flower: '白花' }],
      recovery_attempt: 1,
      max_recovery_attempts: 3,
      retry_in_seconds: 2,
    },
  })
  assert.equal(status.remaining, null)
  assert.equal(panelLogic.displayState(status), '數量重讀中')
  assert.match(panelLogic.reasonLabel(status.reason), /重讀/)
  assert.doesNotMatch(panelLogic.reasonLabel(status.reason), /開啟|展開/)
  assert.equal(panelLogic.recoveryActive(status), true)
  assert.equal(panelLogic.recoveryTelemetry(status), true)
  assert.match(panelSource, /source_count_unreadable/)
  assert.match(panelSource, /low_stock_read_retry/)
})

test('menu, lock, planting, and exhausted states keep distinct manual instructions and clear stale retry telemetry', () => {
  const cases = [
    ['navigation_disabled_read_only', /開啟並展開花瓣選單/],
    ['device_locked_or_unknown', /解鎖/],
    ['planting_unverified', /不會自動開始種花/],
    ['petals_exhausted_manual_start', /花瓣已是 0 片.*種花已停止.*手動選擇.*手動開始/],
  ]
  const labels = cases.map(([reason]) => panelLogic.reasonLabel(reason))
  for (const [index, [, expected]] of cases.entries()) assert.match(labels[index], expected)
  assert.equal(new Set(labels).size, labels.length)

  for (const reason of ['navigation_disabled_read_only', 'petals_exhausted_manual_start']) {
    const status = { enabled: reason !== 'petals_exhausted_manual_start', state: reason === 'petals_exhausted_manual_start' ? 'needs_attention' : 'waiting', reason }
    assert.equal(panelLogic.recoveryTelemetry(status), false, reason)
  }
  assert.equal(panelLogic.recoveryTelemetry({ enabled: true, state: 'waiting', reason: 'device_locked_or_unknown' }), true)
  assert.equal(panelLogic.recoveryTelemetry({ enabled: true, state: 'waiting', reason: 'planting_unverified' }), true)
  assert.equal(panelLogic.displayState({ enabled: false, state: 'needs_attention', reason: 'petals_exhausted_manual_start' }), '花瓣已耗盡')
  assert.match(panelSource, /RECOVERY_TELEMETRY_REASONS/)
  assert.match(panelSource, /recoveryCount = recoveryTelemetryActive/)
})

test('source low and no usable queue states keep the manual planting boundary explicit', () => {
  assert.match(panelLogic.reasonLabel('source_low'), /接近保留量.*停止找花.*手動換花或停止種花.*不會自動停止/)
  assert.match(panelLogic.reasonLabel('no_usable_entries'), /手機仍在種花.*手動處理花瓣或停止種花/)
})

test('known ACK passive verification stays stoppable and displays read-only recovery', () => {
  const status = logic.normalize({
    available: true, device_udid: '00008000-0000000000000001', device_name: 'My iPhone',
    enabled: true, state: 'verifying', reason: 'post_tap_waiting_for_screen',
    diagnostics: { observation_only: true, needs_manual_check: true, action_stage: 'unconfirmed' },
  })
  assert.equal(status.diagnostics.observation_only, true)
  assert.equal(status.diagnostics.needs_manual_check, true)
  assert.equal(panelLogic.recoveryActive(status), true)
  assert.equal(panelLogic.recoveryActive({ ...status, enabled: false, state: 'needs_attention' }), false)
  assert.match(panelSource, /只讀確認中/)
  assert.match(panelSource, /只讀監看中，不重複點擊/)
  assert.match(panelSource, /不必重新啟用/)
})

test('actual observed screenshot age wins over a fresh status response', () => {
  const epochSeconds = 1_700_000_000
  const status = {
    observed_at: epochSeconds - 60,
    diagnostics: { frame_age_seconds: 0, updated_at: epochSeconds },
  }
  assert.equal(panelLogic.statusFreshness(status, epochSeconds * 1_000), 'stale')
})

test('panel is a persistent fifth page and owns its card styling', () => {
  assert.match(appSource, /import PetalAssistantPanel from '\.\/components\/PetalAssistantPanel'/)
  assert.match(appSource, /'nav' \| 'connection' \| 'petals' \| 'mushrooms' \| 'settings'/)
  assert.match(appSource, /activePage === 'petals'/)
  assert.match(appSource, /<PetalAssistantPanel pageMode \/>/)
  assert.match(panelSource, /className="petal-assistant"/)
  assert.match(panelSource, /pageMode \|\| expanded/)
  assert.match(cssSource, /\.petal-assistant\s*\{/)
})

test('worker liveness keeps terminal statuses stoppable and prevents unsafe restart', () => {
  const base = { available: true, device_udid: '00008000-0000000000000001', device_name: 'My iPhone',
    state: 'needs_attention', enabled: false, worker_running: true, restart_ready: false }
  assert.equal(logic.controls(base, true, false).canStart, false)
  assert.equal(logic.controls(base, false, false).canStop, true)
  assert.equal(logic.controls({ ...base, restart_ready: true }, true, false).canStart, false)
  assert.equal(logic.controls({ ...base, worker_running: false, restart_ready: null }, true, false).canStart, false)
  assert.equal(logic.controls({ ...base, worker_running: false, restart_ready: true }, true, false).canStart, true)
  const unknown = logic.normalize({ available: true, state: 'off', device_udid: base.device_udid, device_name: base.device_name })
  assert.equal(logic.controls(unknown, true, false).canStart, false)
  assert.equal(logic.normalize({ worker_running: 'false', restart_ready: 1 }).worker_running, null)
})

test('catalog preserves species and unknown counts without enrolling special flowers', () => {
  const value = logic.normalize({
    catalog: { state: 'partial', page_count: 6, updated_at: 123, scan_id: 'scan-1', entries: [
      { id: '白色花瓣', name: '白色花瓣', ordinary: true, count: 200, confidence: 0.99, verified: true },
      { id: '白色洋桔梗', name: '白色洋桔梗', ordinary: false, count: '8', confidence: 5, verified: true },
      { id: '白色洋桔梗', name: 'duplicate', count: 9 },
      { name: 'missing id', count: 4 },
    ] },
    queue: { revision: 7, entries: [{ flower_id: '白色花瓣', reserve: 0 }], repeat: true, applied_revision: 6 },
  })
  assert.equal(value.catalog.state, 'partial')
  assert.equal(value.catalog.entries.length, 2)
  assert.equal(value.catalog.entries[1].name, '白色洋桔梗')
  assert.equal(value.catalog.entries[1].count, null)
  assert.equal(value.catalog.entries[1].confidence, null)
  assert.equal(value.catalog.entries[1].ordinary, false)
  assert.deepEqual(JSON.parse(JSON.stringify(value.queue.entries)), [{ flower_id: '白色花瓣', reserve: 0 }])
  assert.equal(value.queue.applied_revision, 6)
  assert.equal(logic.flowerMatches('white', '白色花瓣'), true)
  assert.equal(logic.flowerMatches('白色花瓣', '白色洋桔梗'), false)
  assert.equal(logic.normalizeCatalog(null).entries.length, 0)
  assert.match(panelSource, /entry\.identity_verified && !queued/)
  assert.match(panelSource, /特殊花需明確加入/)
})

test('catalog coverage keeps slot uncertainty, stale entries, and proof gates explicit', () => {
  const status = logic.normalize({
    diagnostics: { scan_page: 3 },
    catalog: {
      state: 'complete', page_count: 5, updated_at: 123, scan_id: 'scan-coverage',
      coverage: {
        scan_id: 'scan-coverage', top_confirmed: true, bottom_confirmed: true,
        slot_evidence: true, seen_slots: 4, recognized_slots: 2, empty_slots: 1,
        continuity_gaps: 1, complete: true, pages_seen: 5, evidence_at: 123,
        unresolved_slots: [
          { row: 1, column: 2, state: 'obscured', page: 3, name: null },
          { page_index: 4, view_rank: 5, label_y: 0.4, state: 'read', name: '紅花' },
        ],
        views: [{ page: 0, offset: 0, anchors: ['white'] }],
      },
      entries: [{ id: 'red', name: 'red', ordinary: true, count: 12, confidence: 0.99,
        identity_verified: true, count_verified: true, current: false, verified: true,
        location: { page: 3, row: 2, column: 1, label_y: 0.2, scan_id: 'scan-coverage', evidence_at: 123 } }],
    },
  })
  const coverage = status.catalog.coverage
  assert.equal(coverage.slot_evidence, true)
  assert.equal(coverage.seen_slots, 4)
  assert.equal(coverage.recognized_slots, 2)
  assert.equal(coverage.empty_slots, 1)
  assert.equal(coverage.continuity_gaps, 1)
  assert.equal(coverage.complete, true)
  assert.deepEqual(JSON.parse(JSON.stringify(coverage.unresolved_slots[0])), {
    row: 1, column: 2, page: 3, state: 'obscured', name: null,
    page_index: 3, view_rank: 1, label_y: null, neighbor_names: [], scan_id: 'scan-coverage', evidence_at: 123,
  })
  assert.equal(status.catalog.entries[0].current, false)
  assert.equal(status.catalog.entries[0].verified, false)
  assert.equal(panelLogic.catalogComplete(status.catalog), false)
  assert.match(panelLogic.catalogCoverage(status), /已觀察 4 個卡位.*已辨識 2 個.*空卡位 1 個/)
  assert.match(panelLogic.catalogCoverage(status), /連續性缺口 1/)
  const restoring = logic.normalize({ reason: 'catalog_restoring', catalog: { state: 'scanning', reason: 'restoring_source' }, diagnostics: { scan_page: 4 } })
  assert.match(panelLogic.scanProgress(restoring), /回到原花種並補掃漏格/)
  assert.match(panelSource, /slot_evidence/)
  assert.match(panelSource, /到達頁尾不等於每個卡位都已辨識/)
  assert.match(panelSource, /舊資料；需本次掃描／換花前重新確認/)
  assert.match(panelSource, /coverage_unresolved/)
  assert.doesNotMatch(panelSource, /coverage.*\d+%/)
})

test('invalid queue cannot silently become a shortened or enabled queue', () => {
  const valid = { revision: 1, entries: [{ flower_id: '白色洋桔梗', reserve: 20 }], repeat: false }
  assert.equal(logic.normalizeQueue(valid).entries[0].flower_id, '白色洋桔梗')
  assert.equal(logic.normalizeQueue({ ...valid, entries: [...valid.entries, { flower_id: 'white', reserve: -1 }] }), null)
  assert.equal(logic.normalizeQueue({ ...valid, entries: [...valid.entries, ...valid.entries] }), null)
  assert.equal(logic.normalizeQueue({ ...valid, revision: '1' }), null)
  assert.equal(logic.normalizeQueue({ ...valid, repeat: 'true' }), null)
  assert.equal(logic.normalizeQueue(null), null)
})

test('reordering preserves exact IDs, reserves and membership without mutating input', () => {
  const entries = [{ flower_id: '白色花瓣', reserve: 0 }, { flower_id: '白色洋桔梗', reserve: 20 }, { flower_id: 'red', reserve: 5 }]
  const moved = logic.moveQueue(entries, 0, 2)
  assert.deepEqual(Array.from(moved, (entry) => entry.flower_id), ['白色洋桔梗', 'red', '白色花瓣'])
  assert.deepEqual(entries[0], { flower_id: '白色花瓣', reserve: 0 })
  assert.equal(moved[0].reserve, 20)
  assert.equal(logic.moveQueue(entries, -1, 1), entries)
  assert.equal(logic.moveQueue(entries, 0, 99), entries)
  assert.equal(logic.moveQueue(entries, 1, 1), entries)
  assert.match(panelSource, /onDrop=/)
  assert.match(panelSource, /event\.altKey/)
  assert.match(panelSource, /aria-label=\{`將\$\{name\}上移`\}/)
})

test('new timing and selection evidence stay explicit and nullable', () => {
  const diagnostics = logic.normalizeDiagnostics({ capture_seconds: 0.02, ocr_seconds: 0.19,
    total_seconds: 0.25, action_fresh: false, observation_fresh: true,
    selection_before: 'white', selection_after: '白色洋桔梗' })
  assert.equal(diagnostics.capture_seconds, 0.02)
  assert.equal(diagnostics.ocr_seconds, 0.19)
  assert.equal(diagnostics.total_seconds, 0.25)
  assert.equal(diagnostics.action_fresh, false)
  assert.equal(diagnostics.observation_fresh, true)
  assert.equal(diagnostics.selection_after, '白色洋桔梗')
  assert.equal(logic.normalizeDiagnostics({ action_fresh: 'true', total_seconds: -1 }).action_fresh, null)
})

test('catalog settling telemetry stays safe and renders one rescan explanation', () => {
  const status = logic.normalize({
    reason: 'catalog_page_retry',
    catalog: { state: 'scanning', reason: 'catalog_page_retry' },
    diagnostics: {
      scan_phase: 'page_settling', scan_page: 2, scan_retry: 1, scan_max_retries: 3,
      scan_frame_names_changed: true, scan_frame_max_y_delta: 0.18,
      scan_frame_count_before: 4, scan_frame_count_after: 3,
    },
  })
  assert.deepEqual(JSON.parse(JSON.stringify(status.diagnostics)), {
    issues: [], skipped: [], frame_age_seconds: null, planting: null,
    observation_only: null, needs_manual_check: null, header_remaining: null,
    wait_elapsed_seconds: null, retry_in_seconds: null, recovery_attempt: null,
    max_recovery_attempts: null, scan_phase: 'page_settling', scan_page: 2,
    scan_retry: 1, scan_max_retries: 3, scan_frame_names_changed: true,
    scan_frame_max_y_delta: 0.18, scan_frame_count_before: 4,
    scan_frame_count_after: 3, updated_at: null, source: null, target: null,
    action: null, action_stage: null, ack_at: null, controller_stage: null,
    controller_error: null, controller_transport: null,
    controller_elapsed_seconds: null, controller_cleanup_error: null,
    controller_last_error: null, controller_wait_reason: null, controller_reconnect_attempt: null,
    capture_seconds: null, ocr_seconds: null, total_seconds: null,
    action_fresh: null, observation_fresh: null, selection_before: null,
    selection_after: null, queue_progress: null,
  })
  assert.match(panelLogic.scanProgress(status), /第 2 頁.*重試確認.*第 1\/3 次重試/)
  const invalid = logic.normalizeDiagnostics({ scan_phase: 'OCR text / path', scan_page: -1, scan_retry: '1', scan_frame_names_changed: 'true' })
  assert.deepEqual(JSON.parse(JSON.stringify({
    phase: invalid.scan_phase, page: invalid.scan_page, retry: invalid.scan_retry,
    changed: invalid.scan_frame_names_changed,
  })), { phase: null, page: null, retry: null, changed: null })
  assert.match(panelSource, /待確認/)
  assert.match(panelSource, /重新掃描確認/)
  assert.match(panelSource, /entry\.identity_verified && !queued/)
})

test('controller waiting is a closed enum and pre-screen waits do not become OCR failures', () => {
  for (const reason of ['waiting_for_game_foreground', 'waiting_for_device_unlock']) {
    const status = logic.normalize({ state: 'waiting', reason,
      diagnostics: { controller_wait_reason: reason, controller_stage: 'foreground' } })
    assert.equal(status.diagnostics.controller_wait_reason, reason)
    assert.equal(panelLogic.controllerWaiting(status), reason)
    assert.equal(panelLogic.controllerWaiting({ ...status, state: 'starting', reason: 'checking_controller' }), reason)
    assert.equal(panelLogic.controllerWaiting({ ...status, state: 'needs_attention' }), null)
    assert.equal(panelLogic.controllerWaiting({ ...status, reason: 'controller_foreground_failed' }), null)
    assert.equal(panelLogic.controllerWaiting({ ...status, diagnostics: { ...status.diagnostics, controller_cleanup_error: 'cleanup_unverified' } }), null)
  }
  for (const unknown of ['device_locked', 'future_wait', true, 1, {}, null]) {
    assert.equal(logic.normalizeDiagnostics({ controller_wait_reason: unknown }).controller_wait_reason, null)
  }
  assert.equal(logic.normalize({ controller_wait_reason: 'waiting_for_device_unlock' }).diagnostics.controller_wait_reason, 'waiting_for_device_unlock')
  assert.match(panelSource, /\(controllerFailed \|\| petalControllerWaitingReason\(status\)\) && screenNotRead/)
  assert.match(panelSource, /手機畫面尚未讀取；解鎖並將遊戲切回前景後才會開始 OCR/)
})

test('scan and queue requests use exact paths and revision; conflicts are not retried', async () => {
  const calls = []
  const runtime = { Headers, AbortSignal, window: {}, getDesktopApiToken: () => null,
    fetch: async (url, options) => {
      calls.push({ url, ...options })
      return new Response(JSON.stringify({ queue: { revision: 8, entries: [], repeat: false } }), { status: 200 })
    } }
  vm.runInNewContext(stripTypeScriptTypes(apiSource).replace(/^import .*$/mg, '').replace(/export /g, '')
    + '; this.scan = scanPetalCatalog; this.updateQueue = updatePetalQueue;', runtime)
  await runtime.scan()
  await runtime.updateQueue({ revision: 7, entries: [{ flower_id: '白色洋桔梗', reserve: 10 }], repeat: true })
  assert.ok(calls[0].url.endsWith('/api/petals/catalog/scan'))
  assert.deepEqual(JSON.parse(calls[0].body), { udid: '00008000-0000000000000001', confirmed: true })
  assert.ok(calls[1].url.endsWith('/api/petals/queue'))
  assert.deepEqual(JSON.parse(calls[1].body), { revision: 7, entries: [{ flower_id: '白色洋桔梗', reserve: 10 }], repeat: true })
  runtime.fetch = async () => new Response(JSON.stringify({ detail: { code: 'queue_revision_conflict' } }), { status: 409 })
  await assert.rejects(runtime.updateQueue({ revision: 7, entries: [], repeat: false }), (error) => error.status === 409)
  assert.match(panelSource, /kind === 'queue' && error instanceof PetalApiError && error\.status === 409/)
  assert.match(panelSource, /已載入最新佇列/)
})

test('catalog freshness and queue progress are normalized with bounded fail-closed fields', () => {
  const value = logic.normalize({
    catalog: {
      age_seconds: 43_200,
      live_updated_at: 1_700_000_010,
      entries: [{ id: 'special-rose', name: '特殊玫瑰', identity_verified: true,
        count_verified: true, count_stale: true, count: 80, verified: true }],
    },
    diagnostics: {
      queue_progress: {
        current: '白色花瓣', next: 'special-rose', position: 2, total: 4,
        locate: { target: 'special-rose', elapsed: 12.5, budget: 30 },
        entries: [
          { flower_id: '白色花瓣', state: 'current', last_count: 14, observed_at: 1_700_000_020 },
          { flower_id: 'special-rose', state: 'ready', last_count: null, observed_at: null },
        ],
        finished: false,
      },
    },
  })
  assert.equal(value.catalog.age_seconds, 43_200)
  assert.equal(value.catalog.live_updated_at, 1_700_000_010)
  assert.equal(value.catalog.entries[0].count_stale, true)
  assert.equal(value.catalog.entries[0].verified, false)
  assert.equal(value.diagnostics.queue_progress.current, '白色花瓣')
  assert.equal(value.diagnostics.queue_progress.position, 2)
  assert.equal(value.diagnostics.queue_progress.locate.budget, 30)
  assert.equal(value.diagnostics.queue_progress.entries[0].flower_id, '白色花瓣')
  assert.equal(value.diagnostics.queue_progress.entries[0].state, 'current')
  assert.equal(logic.normalizeDiagnostics({ queue_progress: {
    current: 'white', next: null, position: 1, total: 1, entries: new Array(241).fill({ flower_id: 'white', state: 'ready' }), finished: false,
  } }).queue_progress, null)
  assert.equal(logic.normalizeDiagnostics({ queue_progress: {
    current: 'white', next: null, position: 1, total: 1, entries: [{ flower_id: 'white', state: 'future' }], finished: false,
  } }).queue_progress, null)
  assert.equal(logic.normalizeDiagnostics({ queue_progress: {
    current: 'white', next: null, position: 2, total: 1, entries: [{ flower_id: 'white', state: 'ready', last_count: 1_000_001 }], finished: false,
  } }).queue_progress, null)
})

test('queue draft helpers retain menu order, count and ordinary sort semantics', () => {
  const catalog = {
    entries: [
      { id: 'special', name: '特殊花', ordinary: false, count: 90, count_verified: true, count_stale: false, current: true,
        identity_verified: true, verified: true, location: { page: 1, row: 0, column: 0 } },
      { id: 'white', name: '白花', ordinary: true, count: 40, count_verified: true, count_stale: false, current: true,
        identity_verified: true, verified: true, location: { page: 0, row: 0, column: 0 } },
      { id: 'unknown', name: '未知花', ordinary: true, count: null, count_verified: false, count_stale: false, current: true,
        identity_verified: true, verified: false, location: { page: 2, row: 0, column: 0 } },
    ],
  }
  assert.deepEqual(panelLogic.sortCatalog(catalog.entries, 'menu').map((entry) => entry.id), ['white', 'special', 'unknown'])
  assert.deepEqual(panelLogic.sortCatalog(catalog.entries, 'count').map((entry) => entry.id), ['special', 'white', 'unknown'])
  assert.deepEqual(panelLogic.sortCatalog(catalog.entries, 'ordinary').map((entry) => entry.id), ['white', 'unknown', 'special'])
  const queue = { revision: 4, repeat: true, entries: [{ flower_id: 'unknown', reserve: 0 }, { flower_id: 'special', reserve: 10 }, { flower_id: 'white', reserve: 5 }] }
  assert.deepEqual(panelLogic.sortQueue(queue.entries, catalog, 'count').map((entry) => entry.flower_id), ['special', 'white', 'unknown'])
  assert.deepEqual(JSON.parse(JSON.stringify(panelLogic.queueSummary(queue, catalog))), { known: 130, usable: 105, unknown: 1 })
  assert.deepEqual(JSON.parse(JSON.stringify(panelLogic.queueSummary({ revision: 1, repeat: false, entries: [{ flower_id: 'white', reserve: 0 }] }, {
    entries: [{ id: 'white', name: '白色花瓣', ordinary: true, count: 80, count_verified: false, count_stale: true, current: false }],
  }, { white: 999 }))), { known: 0, usable: 0, unknown: 1 })
  assert.deepEqual(JSON.parse(JSON.stringify(panelLogic.queueSummary({ revision: 1, repeat: false, entries: [{ flower_id: 'missing', reserve: 0 }] }, { entries: [] }, { missing: 999 }))), { known: 0, usable: 0, unknown: 1 })
  assert.match(panelLogic.catalogAgeLabel({ age_seconds: 43_200, updated_at: 1_700_000_000 }), /可用參考/)
  assert.match(panelLogic.catalogAgeLabel({ age_seconds: 43_201, updated_at: 1_700_000_000 }), /參考值/)
  assert.equal(panelLogic.catalogStale({ age_seconds: 43_200, updated_at: 1_700_000_000 }), false)
  assert.equal(panelLogic.catalogStale({ age_seconds: 43_201, updated_at: 1_700_000_000 }), true)
  assert.equal(panelLogic.progressActive({ state: 'watching', worker_running: true }), true)
  assert.equal(panelLogic.progressActive({ state: 'needs_attention', worker_running: true }), false)
  assert.equal(panelLogic.progressActive({ state: 'off', worker_running: false }), false)
  assert.equal(panelLogic.progressPosition({ position: 2, total: 4 }), '2/4')
})

test('queue editor keeps a local draft and exposes bulk controls and running progress', () => {
  assert.match(panelSource, /const \[draftQueue, setDraftQueue\]/)
  assert.match(panelSource, /const \[draftDirty, setDraftDirty\]/)
  assert.match(panelSource, /onQueueSave=\{\(queue\) => \{ void mutate\('queue', queue\) \}\}/)
  assert.match(panelSource, /onClick=\{\(\) => onQueueSave\(workingQueue\)\}/)
  assert.doesNotMatch(panelSource, /onQueueChange=/)
  assert.match(panelSource, /批次加入符合花種/)
  assert.match(panelSource, /套用到全部/)
  assert.match(panelSource, /將\$\{name\}移到最上方/)
  assert.match(panelSource, /將\$\{name\}移到最下方/)
  assert.match(panelSource, /正在尋找「\{queueFlowerLabel\(progress\.locate\.target, catalog\)\}/)
  assert.match(panelSource, /伺服器已有較新的佇列版本；保留本機草稿/)
  assert.match(panelSource, /草稿只保留在目前畫面，關閉或重新載入前請先儲存/)
  assert.doesNotMatch(panelSource, /草稿會留在本機/)
  assert.match(panelSource, /每分鐘 6 片估算/)
  assert.match(panelSource, /上次掃描時間未驗證 · 參考值/)
  assert.match(panelSource, /最後進度；工作已停止/)
  assert.doesNotMatch(panelSource, /Object\.entries\(status\.inventory\).*petalFlowerMatches/)
})
