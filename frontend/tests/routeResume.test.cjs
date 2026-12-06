const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')

const componentPath = path.join(__dirname, '../src/components/RouteResumeNotice.tsx')
const componentSource = fs.readFileSync(componentPath, 'utf8')
const appSource = fs.readFileSync(path.join(__dirname, '../src/App.tsx'), 'utf8')
const apiSource = fs.readFileSync(path.join(__dirname, '../src/services/api.ts'), 'utf8')
const stringsSource = fs.readFileSync(path.join(__dirname, '../src/i18n/strings.ts'), 'utf8')

test('route resume entry is connected to the connection page and reads candidates', () => {
  assert.match(appSource, /import RouteResumeNotice from ['"]\.\/components\/RouteResumeNotice['"]/
  )
  assert.match(appSource, /<RouteResumeNotice[\s\S]{0,180}connectedUdids=\{device\.connectedDevices\.map/)
  assert.match(componentSource, /api\.getRouteCheckpoint\(\)/)
  assert.match(componentSource, /normaliseRouteCheckpoints/)
})

test('mount and connection changes never resume a route automatically', () => {
  const effectBody = componentSource.match(/useEffect\(\(\) => \{([\s\S]*?)\n  \}, \[connectedKey\]\)/)?.[1] || ''
  assert.match(effectBody, /api\.getRouteCheckpoint\(\)/)
  assert.doesNotMatch(effectBody, /resumeRouteCheckpoint|discardRouteCheckpoint/)
  assert.match(componentSource, /api\.resumeRouteCheckpoint\(checkpoint\.udid, true\)/)
  assert.match(componentSource, /Explicit user action is the only path that sends confirm=true/)
})

test('resume requires a currently connected target while discard remains explicit', () => {
  assert.match(componentSource, /if \(busyKey \|\| !connectedSet\.has\(canonicalUdid\(checkpoint\.udid\)\)\) return/)
  assert.match(componentSource, /onClick=\{\(\) => \{ void handleResume\(checkpoint\) \}\}/)
  assert.match(componentSource, /onClick=\{\(\) => \{ void handleDiscard\(checkpoint\) \}\}/)
  assert.match(apiSource, /resumeRouteCheckpoint = \(udid: string, confirm = true\)/)
  assert.match(apiSource, /confirm: false/)
})

test('multi-device candidates use one strict group action instead of independent resumes', () => {
  assert.match(componentSource, /buildRouteCheckpointViews/)
  assert.match(componentSource, /api\.resumeRouteCheckpointGroup\(group\.udids, true\)/)
  assert.match(componentSource, /api\.discardRouteCheckpointGroup\(group\.udids, true\)/)
  assert.match(componentSource, /!group\.complete \|\| !group\.compatible \|\| !allConnected/)
  assert.match(apiSource, /resumeRouteCheckpointGroup = \(udids: string\[\], confirm = true\)/)
  assert.match(apiSource, /discardRouteCheckpointGroup = \(udids: string\[\], confirm = true\)/)
})

test('checkpoint card exposes route kind, progress, speed, update time and target', () => {
  for (const pattern of [
    /checkpoint\.kind_navigate/,
    /checkpoint\.progress_value/,
    /checkpoint\.speed_value/,
    /checkpoint\.updated/,
    /shortUdid\(checkpoint\.udid\)/,
    /title=\{checkpoint\.udid\}/,
  ]) assert.match(componentSource, pattern)
  for (const key of [
    'checkpoint.title', 'checkpoint.notice', 'checkpoint.resume',
    'checkpoint.discard', 'checkpoint.waiting_connection',
  ]) assert.match(stringsSource, new RegExp(`['"]${key.replace('.', '\\.')}`))
})
