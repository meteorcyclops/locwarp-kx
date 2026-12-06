const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { createHash } = require('node:crypto')
const { stripTypeScriptTypes } = require('node:module')

const root = path.join(__dirname, '..')
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8')
const { isAppEntryUrl } = require('../electron/navigation-guard')

test('navigation guard keeps the packaged window on its own index.html', () => {
  const entry = 'file:///Applications/LocWarp.app/Contents/Resources/app.asar/dist/index.html'
  assert.equal(isAppEntryUrl(`${entry}#/settings`, entry), true)
  assert.equal(isAppEntryUrl(`${entry}?x=1`, entry), true)
  assert.equal(isAppEntryUrl('file:///etc/passwd', entry), false)
  assert.equal(isAppEntryUrl('https://example.com/', entry), false)
  assert.equal(isAppEntryUrl('not a url', entry), false)
})

test('navigation guard allows only the Vite origin in development', () => {
  const entry = 'http://localhost:5173/'
  assert.equal(isAppEntryUrl('http://localhost:5173/src/main.tsx', entry), true)
  assert.equal(isAppEntryUrl('http://localhost:5174/', entry), false)
  assert.equal(isAppEntryUrl('http://127.0.0.1:8777/', entry), false)
})

test('main-process IPC handlers all check that the main window sent them', () => {
  const main = read('electron/main.js')
  const direct = [...main.matchAll(/ipcMain\.handle\('([^']+)'/g)].map((m) => m[1])
  // update-status already carried its own main-window check.
  assert.deepEqual(direct.filter((channel) => channel !== 'gps-watch:update-status'), [])
  assert.match(main, /ipcMain\.handle\(channel, \(event, \.\.\.args\) => \{\n\s+if \(!isMainWindowSender\(event\)\)/)
  assert.match(main, /'get-desktop-api-config', \(event\) => \{\n\s+if \(!isMainWindowSender\(event\)\) \{\n\s+event\.returnValue = null/)
  assert.match(main, /webContents\.on\('will-navigate'/)
})

test('unexpected backend exit is pushed to the renderer, intentional stops are not', () => {
  const main = read('electron/main.js')
  assert.match(main, /const expected = intentionallyStoppedBackends\.has\(spawnedProc\) \|\| quitAfterBackendStops/)
  assert.match(main, /intentionallyStoppedBackends\.add\(child\)\n\s+backendStopPromise = /)
  assert.match(main, /lastUnexpectedBackendExit = \{ code, signal \}\n\s+if \(mainWindow && !mainWindow\.isDestroyed\(\)\) \{\n\s+mainWindow\.webContents\.send\('backend:exited'/)
  assert.match(main, /lastUnexpectedBackendExit = null\n\s+backendProc = spawn\(/)
  const preload = read('electron/preload.js')
  assert.match(preload, /onBackendExited: \(callback\)/)
  assert.match(preload, /getLastUnexpectedBackendExit: \(\) => ipcRenderer\.invoke\('backend:last-unexpected-exit'\)/)
  const app = read('src/App.tsx')
  assert.match(app, /onBackendExited\?\.\(notify\)/)
  assert.match(app, /getLastUnexpectedBackendExit\?\.\(\)\n\s+\.then\(\(exit\) => \{ if \(exit\) notify\(\) \}\)/)
})

function loadWebSocketHook() {
  const source = stripTypeScriptTypes(read('src/hooks/useWebSocket.ts'))
    .replace(/^import .*$/mg, '')
    .replace(/export /g, '')
  const context = {}
  vm.runInNewContext(`${source}; this.expired = heartbeatExpired; this.timeout = HEARTBEAT_TIMEOUT_MS; this.interval = HEARTBEAT_INTERVAL_MS; this.openTimeout = OPEN_TIMEOUT_MS`, context)
  return context
}

test('WebSocket heartbeat expires only on a ping left unanswered past the timeout', () => {
  const hook = loadWebSocketHook()
  assert.ok(hook.interval < hook.timeout, 'several ticks fit in one timeout window')
  assert.ok(hook.openTimeout > 0 && hook.openTimeout < hook.timeout)
  // No ping outstanding: a long quiet gap (throttled timers, sleep) is not a failure.
  assert.equal(hook.expired(null, 10 * 60_000), false)
  assert.equal(hook.expired(1_000, 1_000 + hook.timeout), false)
  assert.equal(hook.expired(1_000, 1_000 + hook.timeout + 1), true)
  const source = read('src/hooks/useWebSocket.ts')
  // Any inbound frame answers the outstanding ping; a new ping waits for that.
  assert.match(source, /if \(wsRef\.current === ws\) pingSentAt\.current = null/)
  assert.match(source, /if \(pingSentAt\.current === null && ws\.readyState === WebSocket\.OPEN\) \{\n\s+pingSentAt\.current = now/)
  assert.match(source, /if \(ws\.readyState === WebSocket\.CONNECTING\) abandon\(\)/)
})

test('WebSocket URL comes from the desktop API config, not a hardcoded port', () => {
  const hook = read('src/hooks/useWebSocket.ts')
  assert.doesNotMatch(hook, /ws:\/\/127\.0\.0\.1/)
  assert.match(hook, /getWebSocketUrl\(WS_PATH\)/)
  assert.doesNotMatch(read('src/components/PhoneControl.tsx'), /127\.0\.0\.1:8777/)

  const api = read('src/services/api.ts')
  const start = api.indexOf('const desktopApiConfig')
  const end = api.indexOf('export interface ApiError')
  const snippet = stripTypeScriptTypes(api.slice(start, end)).replace(/export /g, '')
  const run = (baseUrl) => {
    const context = { URL, window: { electronAPI: { getDesktopApiConfig: () => ({ baseUrl, token: 't' }) } } }
    vm.runInNewContext(`${snippet}; this.ws = getWebSocketUrl('/ws/status'); this.base = getApiBaseUrl()`, context)
    return context
  }
  assert.equal(run('http://127.0.0.1:9123').ws, 'ws://127.0.0.1:9123/ws/status')
  assert.equal(run('http://127.0.0.1:9123/').base, 'http://127.0.0.1:9123')
  assert.equal(run('https://host.test').ws, 'wss://host.test/ws/status')
})

test('packaged CSP allows the inline boot script by hash and nothing inline beyond it', async () => {
  const { buildContentSecurityPolicy } = await import(require('node:url').pathToFileURL(path.join(root, 'vite.config.ts')).href)
  const boot = '\n    console.log("boot")\n  '
  const html = `<head></head><body><script type="module" crossorigin src="./assets/index.js"></script><script>${boot}</script></body>`
  const policy = buildContentSecurityPolicy(html)
  const scriptSrc = policy.split('; ').find((part) => part.startsWith('script-src'))
  const hash = createHash('sha256').update(boot).digest('base64')
  assert.equal(scriptSrc, `script-src 'self' 'sha256-${hash}'`)
  assert.doesNotMatch(policy, /unsafe-eval/)
  assert.match(policy, /connect-src [^;]*ws:\/\/127\.0\.0\.1:8777/)
  assert.match(policy, /object-src 'none'/)
})

test('CSP backend host matches the port Electron starts the backend on', () => {
  const port = read('electron/main.js').match(/^const BACKEND_PORT = (\d+)$/m)[1]
  const host = read('vite.config.ts').match(/^const BACKEND_HOST = '([^']+)'$/m)[1]
  assert.equal(host, `127.0.0.1:${port}`)
})

test('no inline on* event handlers in HTML strings the packaged CSP would block', () => {
  const offenders = []
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name)
      if (entry.isDirectory()) walk(full)
      else if (/\.(tsx?|html)$/.test(entry.name)) {
        if (/\son[a-z]+=["']/.test(fs.readFileSync(full, 'utf8'))) offenders.push(path.relative(root, full))
      }
    }
  }
  walk(path.join(root, 'src'))
  assert.deepEqual(offenders, [])
  assert.match(read('src/styles.css'), /\.bm-cluster-row:hover \{/)
})
