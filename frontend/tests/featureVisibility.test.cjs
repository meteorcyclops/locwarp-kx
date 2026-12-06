// The mushroom finder is hidden by default (2026-11-03) and can be shown again.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')

const root = path.join(__dirname, '..')
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8')

function load() {
  const store = new Map()
  const events = []
  const context = {
    localStorage: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) },
    window: { dispatchEvent: (event) => events.push(event.type), addEventListener() {}, removeEventListener() {} },
    Event: class { constructor(type) { this.type = type } },
  }
  vm.runInNewContext(stripTypeScriptTypes(read('src/utils/featureVisibility.ts')).replace(/export /g, '')
    + '; this.visible = isMushroomFinderVisible; this.setVisible = setMushroomFinderVisible;', context)
  return { ...context, events }
}

test('hidden by default, shown again from the setting, and the app is told', () => {
  const feature = load()
  assert.equal(feature.visible(), false)
  feature.setVisible(true)
  assert.equal(feature.visible(), true)
  assert.deepEqual([...feature.events], ['locwarp:feature-visibility'])
  feature.setVisible(false)
  assert.equal(feature.visible(), false)
})

test('a hidden finder has no tab and is not mounted; Settings offers the switch', () => {
  const app = read('src/App.tsx')
  assert.match(app, /\.filter\(\(item\) => item\.id !== 'mushrooms' \|\| showMushrooms\)/)
  assert.match(app, /\{showMushrooms && \(\s*<div style=\{\{ display: activePage === 'mushrooms'/)
  assert.match(app, /if \(!showMushrooms && activePage === 'mushrooms'\) setActivePage\('nav'\)/)
  assert.match(read('src/components/SettingsPage.tsx'), /<IosSwitch checked=\{mushroomsVisible\} onChange=\{handleMushroomsVisible\} \/>/)
})
