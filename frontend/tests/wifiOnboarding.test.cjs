const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')

const statusSource = fs.readFileSync(path.join(__dirname, '../src/components/DeviceStatus.tsx'), 'utf8')
const apiSource = fs.readFileSync(path.join(__dirname, '../src/services/api.ts'), 'utf8')
const stylesSource = fs.readFileSync(path.join(__dirname, '../src/styles.css'), 'utf8')

test('normal Wi-Fi onboarding is device-first and hides manual networking details', () => {
  assert.match(statusSource, /const \[wifiExpanded, setWifiExpanded\] = useState\(true\)/)
  assert.match(statusSource, /wifi-quick-setup/)
  assert.match(statusSource, /handleWifiSetup\(item\)/)
  assert.match(statusSource, /wifi\.setup_switch/)
  assert.match(statusSource, /advancedWifiOpen &&/)
  assert.match(statusSource, /groupDevices\.map\(\(item\) =>/)
  assert.match(statusSource, /for \(const udid of pinnedUdids\)/)
  assert.match(stylesSource, /\.wifi-quick-device-main/)
  assert.match(stylesSource, /\.wifi-advanced-tools/)
})

test('pairing repair is scoped to the selected UDID', () => {
  assert.match(apiSource, /wifiRepair = \(udid\?: string\)/)
  assert.match(apiSource, /udid \? \{ udid \} : \{\}/)
  assert.match(statusSource, /wifiRepair\(item\.id\)/)
  assert.match(statusSource, /wifiRepair\(repairTargetUdid\)/)
  assert.match(statusSource, /setSelectedDiscoverUdid\(resolvedDiscoveryUdid\(r\)\)/)
  assert.match(statusSource, /savedIps\.find\(\(entry\).*entry\.ip === candidate\.ip/s)
  assert.match(statusSource, /selectedDiscoverUdid \|\| device\?\.id/)
})

test('guided setup protects an active route and verifies candidate identity', () => {
  assert.match(statusSource, /health\?\.location_active/)
  assert.match(statusSource, /wifi\.setup_stop_route_first/)
  assert.match(statusSource, /candidate\.udid.*canonicalUdid\(candidate\.udid\).*canonicalUdid\(item\.id\)/s)
  assert.match(statusSource, /candidate\.ip,[\s\S]*item\.id,[\s\S]*candidate\.ports/)
  assert.match(statusSource, /candidate\.ports,[\s\S]*undefined,[\s\S]*false/)
})

test('guided setup retries wake-up before repairing pairing and enables persistence', () => {
  assert.match(statusSource, /window\.setTimeout\(resolve, 900\)/)
  assert.match(statusSource, /isPairingInvalidError\(result\.error\)/)
  assert.match(statusSource, /enableWifiPersistence\(item\.id\)/)
  assert.match(statusSource, /handleAutoConnectToggle\(true\)/)
  assert.match(statusSource, /!isPinnedUdid\(udid\)/)
})
