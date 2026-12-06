// The panel says what stopped and what to do, and counts down the runner signing.
// Field cases: 2026-11-01 runner_signature_invalid showed only
// "後端回報：needs_attention"; the cause sat in a collapsed diagnostics card.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')

const root = path.join(__dirname, '..')
const panelSource = fs.readFileSync(path.join(root, 'src/components/PetalAssistantPanel.tsx'), 'utf8')
const apiSource = fs.readFileSync(path.join(root, 'src/services/petalApi.ts'), 'utf8')
const start = panelSource.indexOf('const POLL_INTERVAL_MS')
const end = panelSource.indexOf('function diagnosticHasEvidence')
assert.ok(start >= 0 && end > start)
const panel = { PETAL_THRESHOLD: 5, PETAL_COUNT_TTL_SECONDS: 43_200 }
vm.runInNewContext(stripTypeScriptTypes(panelSource.slice(start, end)).replace(/export /g, '')
  + '; this.advice = petalAttentionAdvice; this.summary = petalRunnerSummary; this.renewal = petalRenewalLabel;'
  + ' this.unavailable = petalRenewalUnavailableLabel; this.stopNotice = petalStopNotice; this.runnerNotice = petalRunnerNotice;'
  + ' this.reasonLabel = petalReasonLabel; this.speedLabel = petalSpeedLabel; this.rateLabel = petalPlantingRateLabel;'
  + ' this.speedCompare = petalSpeedComparison;', panel)
const api = {}
vm.runInNewContext(stripTypeScriptTypes(apiSource).replace(/^import .*$/mg, '').replace(/export /g, '')
  + '; this.normalizeRunner = normalizePetalRunner; this.normalizeRate = normalizePetalPlantingRate;', api)

const diagnostics = (extra = {}) => ({ controller_error: null, controller_last_error: null, controller_stage: null,
  controller_cleanup_error: null, controller_wait_reason: null, ...extra })
const status = (extra = {}) => ({ state: 'needs_attention', reason: 'needs_attention', enabled: false,
  session_id: 's1', diagnostics: diagnostics(), ...extra })

test('an expired runner signing is named with the fix, not a raw backend code', () => {
  const advice = panel.advice(status({ diagnostics: diagnostics({ controller_last_error: 'runner_signature_invalid', controller_error: 'runner_exited' }) }))
  assert.equal(advice.title, '手機控制程式的簽章過期了')
  assert.equal(advice.renew, true)
  assert.match(advice.action, /重簽控制程式/)
  assert.doesNotMatch(panel.reasonLabel('needs_attention'), /後端回報/)
})

test('controller drops, unconfirmed taps and selection changes each get their own next step', () => {
  const refused = panel.advice(status({ diagnostics: diagnostics({ controller_last_error: 'connection_refused', controller_stage: 'runner_wait' }) }))
  assert.equal(refused.title, '連不上手機控制程式')
  assert.match(refused.action, /連線被拒絕/)
  assert.equal(panel.advice(status({ reason: 'controller_lost' })).title, '和手機的控制連線一直斷')
  const retried = panel.advice(status({ diagnostics: diagnostics({ controller_last_error: 'connection_refused', controller_reconnect_attempt: 6 }) }))
  assert.match(retried.action, /已自動重試 6 次仍連不上（原因：連線被拒絕）/)
  assert.match(panel.advice(status({ reason: 'switch_unconfirmed' })).action, /不會重複點擊/)
  assert.equal(panel.advice(status({ reason: 'unexpected_selection_change' })).tone, 'error')
  assert.match(panel.advice(status()).action, /連線與辨識診斷/)
})

test('enabled waiting states that need the player are shown as warnings; normal watching is not', () => {
  const exhausted = panel.advice(status({ state: 'waiting', reason: 'petals_exhausted_manual_start', enabled: true }))
  assert.equal(exhausted.tone, 'warn')
  assert.match(exhausted.title, /種花已經停了/)
  assert.equal(panel.advice(status({ state: 'watching', reason: 'planting', enabled: true })), null)
  assert.equal(panel.advice(status({ state: 'off', reason: 'off' })), null)
  assert.equal(panel.advice(null), null)
})

test('the signing countdown suggests renewing two days ahead and after expiry', () => {
  const now = Date.UTC(2026, 10, 3, 7, 0) // ms
  const info = (expiresAt, statusName = 'ok', last = null) => api.normalizeRunner({
    profile: { status: statusName, expires_at: expiresAt },
    renewal: { state: 'idle', ready: true, last_expires_at: last },
  })
  const fine = panel.summary(info(now / 1000 + 5 * 86400), now)
  assert.equal(fine.tone, 'ok')
  assert.equal(fine.suggestRenew, false)
  assert.match(fine.text, /還有 5 天（\d\d\/\d\d \d\d:\d\d 到期）/)
  const soon = panel.summary(info(now / 1000 + 30 * 3600, 'ok'), now)
  assert.equal(soon.tone, 'warn')
  assert.equal(soon.suggestRenew, true)
  assert.match(soon.text, /剩 1 天.*建議現在重簽/)
  const hours = panel.summary(info(now / 1000 + 5 * 3600, 'expiring'), now)
  assert.match(hours.text, /剩 5 小時/)
  const expired = panel.summary(info(now / 1000 - 60, 'expired'), now)
  assert.equal(expired.tone, 'error')
  const fromRecord = panel.summary(info(null, 'unknown', now / 1000 + 3 * 86400), now)
  assert.equal(fromRecord.tone, 'ok', 'falls back to the last renewal record')
  assert.equal(panel.summary(info(null, 'unknown'), now).tone, 'unknown')
})

test('renewal progress and failures read as plain steps', () => {
  const renewal = (extra) => api.normalizeRunner({ profile: {}, renewal: { ready: true, ...extra } }).renewal
  assert.match(panel.renewal(renewal({ state: 'running', step: 'building' })), /重新簽署中/)
  assert.match(panel.renewal(renewal({ state: 'succeeded', expires_at: 1794000000 })), /重簽完成，新簽章到 \d\d\/\d\d/)
  assert.match(panel.renewal(renewal({ state: 'failed', error: 'account_signin_required' })), /Xcode/)
  assert.match(panel.renewal(renewal({ state: 'failed', error: 'made_up' })), /原因不明/, 'unknown codes are closed')
  assert.equal(panel.renewal(renewal({ state: 'idle' })), null)
  const blocked = api.normalizeRunner({ renewal: { ready: false, unavailable_reason: 'source_missing' } }).renewal
  assert.match(panel.unavailable(blocked), /原始碼/)
})

test('desktop notices fire once per new stop and once per signing reminder', () => {
  const watching = status({ state: 'watching', reason: 'planting', enabled: true })
  const expired = status({ diagnostics: diagnostics({ controller_last_error: 'runner_signature_invalid' }) })
  const notice = panel.stopNotice(watching, expired)
  assert.equal(notice.key, 'petal:s1:needs_attention:needs_attention')
  assert.match(notice.message, /簽章過期/)
  assert.equal(panel.stopNotice(expired, { ...expired }), null, 'same incident, no repeat')
  assert.equal(panel.stopNotice(null, expired), null, 'no notice for the first status after launch')
  const nextSession = { ...expired, session_id: 's2' }
  assert.equal(panel.stopNotice(expired, nextSession).key, 'petal:s2:needs_attention:needs_attention')
  const now = Date.UTC(2026, 10, 3, 7, 0)
  const soon = panel.summary(api.normalizeRunner({ profile: { status: 'ok', expires_at: now / 1000 + 86400 }, renewal: {} }), now)
  assert.match(panel.runnerNotice(soon).key, /^runner:\d+:warn$/)
  const fine = panel.summary(api.normalizeRunner({ profile: { status: 'ok', expires_at: now / 1000 + 6 * 86400 }, renewal: {} }), now)
  assert.equal(panel.runnerNotice(fine), null)
})

test('the measured planting rate and the per-speed comparison read plainly', () => {
  const rate = api.normalizeRate({ per_minute: 9.94, window_seconds: 356, speed_mps: 18,
    by_speed: [{ speed_mps: 12, per_minute: 6.1, minutes: 7.2 }, { speed_mps: 18, per_minute: 9.9, minutes: 22.4 },
      { speed_mps: 'x', per_minute: 1, minutes: 1 }, { speed_mps: 9999, per_minute: 1, minutes: 1 }] })
  assert.equal(rate.by_speed.length, 2, 'malformed or impossible rows are dropped')
  assert.equal(panel.speedLabel(18), '18 m/s（65 km/h）')
  assert.equal(panel.speedLabel(0), '未在路線上')
  assert.equal(panel.rateLabel({ state: 'watching', planting_rate: rate }), '每分鐘 9.9 朵')
  assert.equal(panel.rateLabel({ state: 'watching', planting_rate: { ...rate, per_minute: null } }), '測量中（約 2 分鐘）')
  assert.equal(panel.rateLabel({ state: 'off', planting_rate: { ...rate, per_minute: null } }), '—')
  const rows = panel.speedCompare(rate)
  assert.deepEqual(rows.map((row) => [row.speed, row.best]), [['12 m/s（43 km/h）', false], ['18 m/s（65 km/h）', true]])
  assert.equal(rows[1].minutes, '實測 22 分鐘')
  assert.deepEqual(panel.speedCompare(api.normalizeRate({ by_speed: [{ speed_mps: 18, per_minute: 9.9, minutes: 6 }] }))
    .map((row) => row.best), [false], 'one speed alone is not called the best')
  assert.deepEqual(JSON.parse(JSON.stringify(api.normalizeRate(null))),
    { per_minute: null, window_seconds: null, speed_mps: null, by_speed: [] }, 'vm objects compared by value')
})
