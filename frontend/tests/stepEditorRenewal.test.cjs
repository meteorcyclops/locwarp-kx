// StepEditor signing card in Settings (backend core/step_editor_renewal.py).
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')

const root = path.join(__dirname, '..')
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8')
const panel = read('src/components/StepEditorRenewalPanel.tsx')
const strings = {}
vm.runInNewContext(stripTypeScriptTypes(read('src/i18n/strings.ts')).replace(/export /g, '') + '; this.STRINGS = STRINGS', strings)
const logic = { STRINGS: strings.STRINGS }
vm.runInNewContext(stripTypeScriptTypes(panel.slice(panel.indexOf('const WARN_DAYS'), panel.indexOf('function formatExpiry')))
  .replace(/export /g, '') + '; this.view = stepEditorRenewalView', logic)

const NOW = 1_800_000_000
const base = {
  state: 'idle', error: null, started_at: null, finished_at: null, previous_expires_at: null,
  expires_at: NOW + 6 * 86400, ready: true, unavailable_reason: null, supports_force: true,
  running_elsewhere: false, last_renewed_at: null,
}

test('expiry tone warns under two days and flags expired signing', () => {
  assert.equal(logic.view(base, NOW).tone, 'ok')
  assert.equal(logic.view({ ...base, expires_at: NOW + 86400 }, NOW).tone, 'warning')
  assert.equal(logic.view({ ...base, expires_at: NOW - 1 }, NOW).tone, 'expired')
  assert.equal(logic.view({ ...base, expires_at: null }, NOW).tone, 'unknown')
})

test('renewal is offered only when configured, forced renewal exists and nothing else renews', () => {
  assert.equal(logic.view(base, NOW).canRenew, true)
  const blocked = [
    [{ ready: false, unavailable_reason: 'script_missing' }, 'step_editor.unavailable.script_missing'],
    [{ ready: false, unavailable_reason: 'something_new' }, 'step_editor.unavailable.not_configured'],
    [{ supports_force: false }, 'step_editor.force_unsupported'],
    [{ running_elsewhere: true }, 'step_editor.running_elsewhere'],
  ]
  for (const [patch, hint] of blocked) {
    const view = logic.view({ ...base, ...patch }, NOW)
    assert.equal(view.canRenew, false, hint)
    assert.equal(view.hintKey, hint)
  }
  const running = logic.view({ ...base, state: 'running' }, NOW)
  assert.equal(running.canRenew, false)
  assert.equal(running.poll, true)
  assert.equal(logic.view({ ...base, running_elsewhere: true }, NOW).poll, true)
  assert.equal(logic.view(base, NOW).poll, false, 'idle card does not poll')
})

test('results map to strings, unknown codes fall back', () => {
  assert.equal(logic.view({ ...base, state: 'succeeded' }, NOW).resultKey, 'step_editor.succeeded')
  assert.equal(logic.view({ ...base, state: 'failed', error: 'device_not_connected' }, NOW).resultKey,
    'step_editor.error.device_not_connected')
  assert.equal(logic.view({ ...base, state: 'failed', error: 'brand_new' }, NOW).resultKey, 'step_editor.error.unknown')
})

test('every backend error code has zh and en text', () => {
  const source = read('../backend/core/step_editor_renewal.py')
  const block = source.slice(source.indexOf('ERRORS = frozenset({'), source.indexOf('})', source.indexOf('ERRORS = frozenset({')))
  const codes = [...block.matchAll(/"([a-z_]+)"/g)].map((m) => m[1])
  assert.ok(codes.length > 10)
  for (const code of codes) {
    const key = ['not_configured', 'script_missing', 'python_missing'].includes(code)
      ? `step_editor.unavailable.${code}`
      : code === 'force_unsupported' ? 'step_editor.force_unsupported' : `step_editor.error.${code}`
    const entry = strings.STRINGS[key]
    assert.ok(entry && entry.zh && entry.en, key)
  }
})

test('the card sits in Settings and renewal needs an explicit confirm', () => {
  assert.match(read('src/components/SettingsPage.tsx'), /platform === 'darwin' && \([\s\S]*<StepEditorRenewalPanel \/>/)
  const api = read('src/services/api.ts')
  assert.match(api, /'GET', '\/api\/step-editor\/renewal'/)
  assert.match(api, /'POST', '\/api\/step-editor\/renewal\/renew', \{ confirmed: true \}/)
  assert.match(panel, /onClick=\{\(\) => setConfirming\(true\)\}/)
  assert.match(panel, /onClick=\{\(\) => void renew\(\)\}>\{t\('step_editor\.confirm_go'\)\}/)
})
