// The diagnostic report card in Settings (backend core/diagnostic_report.py).
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')

const root = path.join(__dirname, '..')
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8')
const panel = read('src/components/DiagnosticReportPanel.tsx')
const logic = {}
vm.runInNewContext(stripTypeScriptTypes(panel.slice(panel.indexOf('const DROP_KEYS'), panel.indexOf('/** On-demand summary')))
  .replace(/export /g, '') + '; this.headline = diagnosticReportHeadline;', logic)

test('the headline counts stops, real drops and GPS stalls', () => {
  const headline = logic.headline({
    petals: { stop_count: 4 },
    backend: {
      connection: { wifi_tunnel_lost: { count: 7 }, device_gone: { count: 2 }, route_failed: { count: 1 },
        wifi_errors: { count: 40 }, usb_failed: { count: 9 } },
      gps_stalls: [{ at: 1, seconds: 120 }],
    },
  })
  assert.equal(JSON.stringify(headline), JSON.stringify({ stops: 4, drops: 10, stalls: 1 }),
    'retried errors are details, not drops')
  assert.equal(logic.headline({ petals: { stop_count: 0 }, backend: {} }).drops, 0)
})

test('the report is reachable from Settings and stays on-demand', () => {
  assert.match(read('src/components/SettingsPage.tsx'), /<DiagnosticReportPanel \/>/)
  const api = read('src/services/api.ts')
  assert.match(api, /'GET', `\/api\/diagnostics\/report\?days=\$\{days\}`/)
  assert.match(api, /'POST', `\/api\/diagnostics\/report\/save\?days=\$\{days\}`/)
  assert.doesNotMatch(panel, /useEffect/, 'reading logs happens only when the player asks')
  const strings = read('src/i18n/strings.ts')
  for (const key of ['report.title', 'report.generate', 'report.copy', 'report.save', 'report.saved', 'report.failed']) {
    assert.match(strings, new RegExp(`'${key.replace('.', '\\.')}': \\{ zh: '[^']+', en: '[^']+' \\}`))
  }
})
