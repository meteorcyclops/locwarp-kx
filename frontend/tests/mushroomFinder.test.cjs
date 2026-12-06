const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')
const root = path.join(__dirname, '..')
const source = fs.readFileSync(path.join(root, 'src/services/mushroomApi.ts'), 'utf8')
const panel = fs.readFileSync(path.join(root, 'src/components/MushroomFinderPanel.tsx'), 'utf8')
function harness(fetch = async () => ({ ok: true, json: async () => ({ state: 'idle' }) })) {
  const context = { window: { electronAPI: { getDesktopApiConfig: () => ({ baseUrl: 'http://test.invalid:8123' }) } }, getDesktopApiToken: () => 'test-only-token', Headers, AbortSignal, fetch }
  vm.runInNewContext(stripTypeScriptTypes(source).replace(/^import .*$/mg, '').replace(/export /g, '') + '; this.parse = parseMushroomCities; this.api = mushroomApi; this.needsStatus = mushroomStartNeedsStatusCheck', context)
  return context
}
test('valid named cities preserve decimal coordinates and Chinese commas', () => {
  const result = harness().parse('Lonigo,45.3869,11.3873\n台北，25.03，121.56')
  assert.equal(result.length, 2); assert.equal(result[0].lat, 45.3869); assert.equal(result[1].name, '台北')
})
for (const text of ['', 'A,,12', 'A,NaN,12', 'A,Infinity,12', 'A,true,12', 'A,91,12', 'A,12,181', 'A,0x12,12', 'A,12,12,extra', ',12,12', 'A,12abc,12']) {
  test(`invalid cities fail closed: ${JSON.stringify(text)}`, () => assert.throws(() => harness().parse(text)))
}
test('100 candidate inputs allowed and 101 rejected', () => {
  assert.equal(harness().parse(Array(100).fill('A,1,2').join('\n')).length, 100)
  assert.throws(() => harness().parse(Array(101).fill('A,1,2').join('\n')))
})
test('city discovery requests the bounded 100-city backend window', async () => {
  let body
  const c = harness(async (_, options) => {
    body = JSON.parse(options.body)
    return { ok: true, json: async () => ({ cities: [], available_count: 0, cached: false }) }
  })
  await c.api.cities({ south: 25, west: 121, north: 25.1, east: 121.1 })
  assert.equal(body.max_cities, 100)
})
test('authenticated mutation targets configured backend exactly once', async () => {
  const calls = []
  const c = harness(async (...args) => { calls.push(args); return { ok: true, json: async () => ({ session_id: 's' }) } })
  await c.api.start({ dry_run: true, confirmed: true })
  assert.equal(calls.length, 1); assert.equal(calls[0][0], 'http://test.invalid:8123/api/mushrooms/start')
  assert.equal(calls[0][1].headers.get('X-LocWarp-Desktop-Token'), 'test-only-token')
})
test('network failure never replays scanner mutation', async () => {
  let count = 0
  await assert.rejects(harness(async () => { count++; throw Error('delivery uncertain') }).api.start({}))
  assert.equal(count, 1)
})
test('caller cancellation never removes status or history deadlines', async () => {
  const calls = []
  const c = harness(async (_, options) => { calls.push(options.signal); return { ok: true, json: async () => ({}) } })
  const deadlines = []
  c.AbortSignal = { timeout: ms => { deadlines.push(ms); return AbortSignal.timeout(ms) }, any: signals => AbortSignal.any(signals) }
  const controller = new AbortController()
  await c.api.status(controller.signal)
  await c.api.history(controller.signal)
  assert.deepEqual(deadlines, [4000, 8000])
  assert.notEqual(calls[0], controller.signal)
  controller.abort()
  assert.equal(calls[0].aborted, true)
  assert.equal(calls[1].aborted, true)
})
test('read recovery clears only transport errors, never the uncertain start latch', () => {
  const poll = panel.slice(panel.indexOf('const poll ='), panel.indexOf('const run ='))
  assert.match(poll, /setStatusError\(''\)/)
  assert.doesNotMatch(poll, /setMustCheckStatus|setError\(/)
  assert.match(panel, /setMustCheckStatus\(needsStatusCheck\)/)
  assert.match(panel, /const needsStatusCheck = mushroomStartNeedsStatusCheck\(exception, startDispatched\)/)
  assert.match(panel, /if \(startDispatched && !needsStatusCheck\) \{\s*setError\(message\)/)
  assert.match(panel, /onStartDispatched: \(\) => \{ startDispatched = true \}/)
  assert.match(panel, /Boolean\(statusError\) \|\| mustCheckStatus/)
})
test('server conflict does not replay and carries closed reason code', async () => {
  let count = 0
  const c = harness(async () => { count++; return { ok: false, status: 409, json: async () => ({ detail: { code: 'map_navigation_not_calibrated' } }) } })
  await assert.rejects(c.api.start({}), /map_navigation_not_calibrated/); assert.equal(count, 1)
})
test('validation errors identify request fields without echoing private input', async () => {
  const c = harness(async () => ({ ok: false, status: 422, json: async () => ({ detail: [
    { loc: ['body', 'options', 'max_cities'], type: 'less_than_equal', input: 'private-input' },
  ] }) }))
  await assert.rejects(c.api.preview([], { max_cities: 100 }), error => {
    assert.equal(error.message, 'request_invalid:preview:body.options.max_cities')
    assert.doesNotMatch(error.message, /private-input/)
    return true
  })
})
test('stop is session fenced', async () => {
  let body
  await harness(async (_, options) => { body = JSON.parse(options.body); return { ok: true, json: async () => ({}) } }).api.control('stop', 'session-a')
  assert.equal(body.session_id, 'session-a')
})
test('revisit translates UI selected device to backend udid and preserves response shape', async () => {
  let body
  const c = harness(async (_, options) => { body = JSON.parse(options.body); return { ok: true, json: async () => ({ record_id: 'r', device_udid: 'phone-a', coordinate: { lat: 1, lng: 2 }, reason: 'ack' }) } })
  const result = await c.api.revisit({ request_id: 'request-1', selectedUDID: 'phone-a', record_id: 'r', confirmed: true, acknowledge_gps_risk: true })
  assert.deepEqual(body, { request_id: 'request-1', udid: 'phone-a', record_id: 'r', confirmed: true, acknowledge_gps_risk: true })
  assert.equal(result.record_id, 'r')
})
test('oversized and wrong-format images never send', async () => {
  let count = 0
  const c = harness(async () => { count++; throw Error('unexpected') })
  await assert.rejects(c.api.inspect({ type: 'image/png', size: 13 * 1024 * 1024 }))
  await assert.rejects(c.api.inspect({ type: 'text/plain', size: 1 }))
  assert.equal(count, 0)
})
test('mount is read-only, synthetic results explicit, live traversal gated', () => {
  const effects = panel.slice(panel.indexOf('useEffect(() => {\n    if (!active &&'), panel.indexOf('const run ='))
  assert.doesNotMatch(effects, /\.start\(|\.inspectPhone\(|\.preview\(/)
  assert.match(panel, /live_traversal_enabled/); assert.match(panel, /【模擬】/)
  assert.match(panel, /未知，不能當成 0/); assert.match(panel, /不是菇的精確座標/)
  assert.match(panel, /mutationRevision/); assert.match(panel, /controller.abort/)
})
test('stop stays available during unrelated image or city requests', () => {
  assert.match(panel, /className="mushroom-stop" disabled=\{stopping\} onClick=\{stopOwned\}/)
  assert.doesNotMatch(panel, /className="mushroom-stop" disabled=\{busy/)
})
test('map candidates and city priors are not claimed as verified targets', () => {
  assert.match(source, /MushroomElementType = 'fire' \| 'crystal' \| 'water' \| 'poison' \| 'electric'/)
  assert.match(panel, /五大元素菇/)
  assert.match(panel, /大電/)
  assert.match(panel, /五類歷史觀測命中數/)
  assert.match(panel, /快速找五種圖示/)
  assert.match(panel, /isMushroomHit\(result\)/)
  assert.match(panel, /(?:notifyMushroomHit\?\.|notifyMushroomHit)\(\{ key, message \}\)/)
  assert.match(panel, /statusHydrated\.current && !seenHits\.current\.has\(key\) && hitNoticeSessionActive\(next\) && qualifyHitNotice\(result, next.session_id, next.device_udid, Date.now\(\)\)/)
  assert.match(panel, /桌面通知失敗，命中卡片仍保留。/)
  assert.match(panel, /桌面通知未確認，命中卡片仍保留。/)
  assert.match(panel, /delivery\?\.status === 'failed'/)
  assert.match(panel, /delivery\?\.status === 'unconfirmed' \|\| !delivery\?\.status/)
  assert.match(panel, /快速找線索（建議）/)
  assert.match(panel, /自動讀文字/)
  assert.match(panel, /search_mode: searchMode/)
  assert.match(panel, /candidateNoticeGate\.current\.decide\(result, next.session_id, statusHydrated.current, Date.now\(\), candidateNoticeSessionActive\(next\), next.device_udid\)/)
  assert.match(panel, /if \(candidateDecision.notify\)/)
  assert.match(panel, /kind: 'candidate'/)
  assert.match(panel, /candidate:\$\{candidateDecision\.key\}/)
  assert.match(panel, /candidate_rate_limited/)
  assert.match(panel, /較密集的通知已合併，卡片仍保留/)
  assert.match(panel, /nativeNotificationStatus/)
  assert.match(panel, /最近桌面通知：\{nativeNotificationStatus\}/)
  assert.match(panel, /圖示候選/)
  assert.match(panel, /待詳情確認/)
  assert.match(panel, /result\.outcome === 'unknown' && result\.icon_candidates/)
  assert.match(panel, /相似度/)
  assert.match(panel, /OpenStreetMap/)
  assert.match(panel, /OCR 信心值/)
  assert.match(panel, /城市中心與周邊持續輪巡/)
  assert.match(panel, /首輪走完會在時間內繼續走新的複查座標/)
  assert.match(panel, /\[target, active, status\?\.plan\?\.plan_id, status\?\.session_id\]/)
})
test('map bounds, history restore, and calibration remain explicit UI actions', () => {
  assert.match(panel, /getMapBounds/)
  assert.match(panel, /onShowObservation/)
  assert.match(panel, /mushroomApi\.history/)
  assert.match(panel, /mushroomApi\.restorePlan/)
  assert.match(panel, /mushroomApi\.prepare/)
  assert.match(panel, /mushroomApi\.calibrationRefresh/)
  assert.match(panel, /mushroomApi\.calibrationProbe/)
  assert.match(panel, /mushroomApi\.calibrationReturn/)
  assert.match(panel, /mushroomApi\.frame/)
  assert.match(source, /CALIBRATION_TIMEOUT_MS = 60_000/)
  assert.match(source, /calibration\/manual-probe/)
  assert.match(panel, /確認以這顆菇校準/)
  assert.match(panel, /calibration_action_pending/)
  assert.match(panel, /點圖片只會標記座標，不會立即下指令/)
})
test('result history is dated, scoped, collapsible, and safely removable', () => {
  assert.match(panel, /最新結果排最上面/)
  assert.match(panel, /recordScopeLabel\(result, status\?\.session_id\)/)
  assert.match(panel, /本次搜尋/)
  assert.match(panel, /歷史紀錄/)
  assert.match(panel, /觀測於 \{formatObservedAt\(result\.observed_at\)\}/)
  assert.match(panel, /<details open className="mushroom-result-group/)
  assert.match(panel, /從結果移除（保留證據）/)
  assert.match(panel, /已從結果移除/)
  assert.match(panel, /原始觀測與圖片沒有刪除/)
  assert.match(panel, /恢復到結果清單/)
})

test('primary journey shows an operational dashboard instead of raw scanner internals', () => {
  assert.match(panel, /開始搜尋 \{minutes\} 分鐘/)
  assert.match(panel, /自動巡附近城市與周邊/)
  assert.match(panel, /不參戰、不購買；可隨時停止/)
  assert.match(panel, /formatDurationSeconds\(status\.elapsed_seconds\)/)
  assert.match(panel, /formatDurationSeconds\(status\.remaining_seconds\)/)
  assert.match(panel, /scanPhaseLabel\(status\)/)
  assert.match(panel, /status\.cities_visited_count/)
  assert.match(panel, /status\.candidate_count/)
  assert.match(panel, /觀測點 \{status\.visited_count \|\| 0\}\/\{status\.planned_point_count\}/)
  assert.match(panel, /首輪完成 \{status\.planned_points_visited_count \|\| 0\}/)
  assert.match(panel, /最近進度更新 \{formatUpdateAge\(status\.last_progress_at \?\? status\.updated_at\)\}/)
  assert.match(panel, /距上次有效觀測：\{formatUpdateAge\(status\?\.last_observation_at, '尚無有效觀測'\)\}/)
  assert.match(panel, /const sessionActive = running \|\| recoveryWaiting/)
  assert.match(panel, /read_recovery_state === 'retrying'/)
  assert.match(panel, /狀態仍未結束，可按「停止這次巡檢」/)
  assert.match(panel, /持續巡點/)
  assert.match(panel, /曾進入讀取恢復流程.*次，沒有因此重送定位/)
  assert.doesNotMatch(panel, /已自行恢復.*次短暫讀取問題/)
  assert.match(panel, /本次觀測 \{currentSessionRecords\.length\} · 歷史觀測 \{historicalRecordCount\}/)
})

test('source-contract: terminal attention status is rendered before the start form without adding a new start latch', () => {
  const statusIndex = panel.indexOf('const liveStatus =')
  const formIndex = panel.indexOf('mushroom-start-card')
  assert.ok(statusIndex >= 0 && formIndex > statusIndex)
  assert.match(panel, /mushroomReadinessLabel\(/)
  assert.match(panel, /status\?\.state === 'needs_attention'/)
  assert.match(panel, /onClick=\{checkStatus\}/)
  assert.doesNotMatch(panel.slice(panel.indexOf('const applyStatus ='), panel.indexOf('const run =')), /setMustCheckStatus\(true\)/)
})

test('attention with retained ownership keeps admission and stop controls but disables pause', () => {
  assert.match(panel, /const sessionActive = running \|\| recoveryWaiting/)
  assert.match(panel, /const activelySearching = sessionActive && !needsAttention && !verificationStopping/)
  const pause = panel.match(/<button[^>]+onClick=\{\(\) => control\('pause'\)\}>暫停<\/button>/)?.[0]
  assert.ok(pause)
  assert.match(pause, /'needs_attention'/)
  const stop = panel.match(/<button className="mushroom-stop"[^>]+>/)?.[0]
  assert.match(stop, /disabled=\{stopping\}/)
  assert.doesNotMatch(stop, /disabled=\{[^}]*busy/)
  assert.match(panel, /mushroom-start-card" hidden=\{sessionActive\}/)
})


test('checkpoint and admission rejections carry HTTP outcome without an uncertain-start latch', async () => {
  for (const [status, code] of [[409, 'saved_route_checkpoint_present'], [409, 'simulation_not_idle'],
    [409, 'route_start_pending'], [409, 'group_recovery_or_route_held'], [409, 'petal_automation_busy'],
    [409, 'device_not_connected'], [429, 'cooldown_active'], [409, 'map_navigation_not_calibrated']]) {
    let calls = 0
    const c = harness(async () => { calls++; return { ok: false, status, json: async () => ({ detail: { code } }) } })
    await assert.rejects(c.api.start({}), error => {
      assert.equal(error.message, code)
      assert.equal(error.status, status)
      assert.equal(c.needsStatus(error, true), false)
      return true
    })
    assert.equal(calls, 1)
  }
})

test('unconfirmed transport, malformed response, unknown conflicts and cleanup keep start latch', async () => {
  for (const fetch of [async () => { throw Error('network failed') },
    async () => ({ ok: true, status: 200, json: async () => { throw Error('invalid JSON') } }),
    ...[[409, 'unknown_rejection'], [409, 'scan_preflight_cancelled'], [503, 'scan_cleanup_unverified'],
      [503, 'scan_preflight_timeout'], [503, 'saved_route_checkpoint_present']].map(([status, code]) =>
      async () => ({ ok: false, status, json: async () => ({ detail: { code } }) }))]) {
    let count = 0
    const c = harness(async (...args) => { count++; return fetch(...args) })
    await assert.rejects(c.api.start({}), error => {
      assert.equal(c.needsStatus(error, true), true)
      assert.equal(c.needsStatus(error, false), false)
      return true
    })
    assert.equal(count, 1)
  }
})


test('request validation is a received start rejection, while matching plain error text is not proof', async () => {
  const c = harness(async () => ({ ok: false, status: 422, json: async () => ({
    detail: [{ loc: ['body', 'plan_id'], input: 'private-input' }] }) }))
  await assert.rejects(c.api.start({}), error => {
    assert.equal(c.needsStatus(error, true), false)
    assert.doesNotMatch(error.message, /private-input/)
    return true
  })
  assert.equal(c.needsStatus(Error('saved_route_checkpoint_present'), true), true)
})

test('advanced start latches only unknown POST outcome and never replays while pending', async () => {
  const block = panel.slice(panel.indexOf('  const start = (dryRun:'), panel.indexOf('  const control ='))
  for (const failure of ['network', 'rejected', 'after-success']) {
    let calls = 0, latch = false, message = '', updates = 0, classifications = 0
    const c = harness(async () => ({ ok: false, status: 409, json: async () => ({ detail: { code: 'saved_route_checkpoint_present' } }) }))
    let rejection
    try { await c.api.start({}) } catch (error) { rejection = error }
    const context = {
      plan: { plan_id: 'plan' }, sessionActive: false, liveReady: true, searchMode: 'radar',
      target: 'phone', gpsRisk: true, busy: false, mustCheckStatus: false, statusError: '',
      quickGuard: { current: false }, revisitJournal: { blocked: false }, mounted: { current: true },
      mushroomStartNeedsStatusCheck: (...args) => { classifications++; return c.needsStatus(...args) },
      mushroomApi: { start: async () => {
        calls++
        if (failure === 'network') throw Error('network')
        if (failure === 'rejected') throw rejection
        return { running: true }
      } },
      setMustCheckStatus: value => { latch = value; context.mustCheckStatus = value },
      update: () => { updates++; throw rejection },
      run: async operation => { try { await operation() } catch (error) { message = error.message } },
    }
    vm.runInNewContext(stripTypeScriptTypes(block) + ';this.start = start', context)
    await context.start(false)
    assert.equal(calls, 1)
    if (failure === 'network') {
      assert.equal(latch, true)
      assert.match(message, /尚未確認結果/)
      await context.start(false)
      assert.equal(calls, 1)
    } else if (failure === 'rejected') {
      assert.equal(latch, false)
      assert.equal(message, 'saved_route_checkpoint_present')
    } else {
      assert.equal(updates, 1)
      assert.equal(classifications, 0)
      assert.equal(latch, false)
    }
  }
})
