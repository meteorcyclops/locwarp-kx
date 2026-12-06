const { app, BrowserWindow, Menu, shell, ipcMain, dialog } = require('electron')
const fs = require('fs')
const path = require('path')
const { spawn, execFile } = require('child_process')
const http = require('http')
const os = require('os')

// Render-mode preference (Issue #24). Win 10 stays on software rendering
// by default — v0.2.121/125 hit a Chromium 124 GPU-sandbox crash on
// 22H2 — but users whose hardware works fine can opt in via Settings
// and restart. Win 11 defaults to hardware acceleration as usual.
const RENDER_MODE_FILE = path.join(app.getPath('userData'), 'render-mode.json')

function readRenderModePref() {
  try {
    const raw = fs.readFileSync(RENDER_MODE_FILE, 'utf8')
    const parsed = JSON.parse(raw)
    if (parsed && (parsed.mode === 'hardware' || parsed.mode === 'software')) {
      return parsed.mode
    }
  } catch { /* missing or corrupt — fall through to default */ }
  return null
}

function writeRenderModePref(mode) {
  try {
    fs.mkdirSync(path.dirname(RENDER_MODE_FILE), { recursive: true })
    fs.writeFileSync(RENDER_MODE_FILE, JSON.stringify({ mode }, null, 2), 'utf8')
  } catch (e) {
    console.error('[render-mode] failed to save pref:', e && e.message)
  }
}

if (process.platform === 'win32') {
  const winBuild = parseInt((os.release() || '0.0.0').split('.')[2] || '0', 10)
  const isWin10 = winBuild > 0 && winBuild < 22000
  const saved = readRenderModePref()
  // Effective mode: saved pref wins; otherwise Win 10 → software, Win 11 → hardware.
  const mode = saved || (isWin10 ? 'software' : 'hardware')
  if (mode === 'software') {
    app.disableHardwareAcceleration()
    app.commandLine.appendSwitch('no-sandbox')
    app.commandLine.appendSwitch('in-process-gpu')
  }
}

// Locate-PC over IPC: shells out to PowerShell + System.Device.Location
// (the Windows Location API). This taps Windows' built-in Wi-Fi
// positioning + GPS without needing a Google API key (which Electron's
// navigator.geolocation requires) or any third-party HTTP service.
// Accuracy in urban areas is typically 30-100m; rural ~500m.
const LOCATE_PS_SCRIPT = `
$ErrorActionPreference = 'Stop'
try {
  Add-Type -AssemblyName System.Device
  $watcher = New-Object System.Device.Location.GeoCoordinateWatcher([System.Device.Location.GeoPositionAccuracy]::High)
  $watcher.Start()
  $deadline = (Get-Date).AddSeconds(15)
  while ((Get-Date) -lt $deadline) {
    if ($watcher.Permission -eq 'Denied') { Write-Output 'DENIED'; exit 0 }
    if ($watcher.Status -eq 'Ready' -and -not $watcher.Position.Location.IsUnknown) { break }
    Start-Sleep -Milliseconds 200
  }
  if ($watcher.Permission -eq 'Denied') { Write-Output 'DENIED'; exit 0 }
  $loc = $watcher.Position.Location
  if ($loc.IsUnknown) { Write-Output ('NODATA,status=' + $watcher.Status); exit 0 }
  Write-Output ('OK,' + $loc.Latitude + ',' + $loc.Longitude + ',' + $loc.HorizontalAccuracy)
  $watcher.Stop()
} catch {
  Write-Output ('ERROR,' + $_.Exception.Message)
}
`

// Run an HTTPS GET from the Electron main process (no renderer CORS,
// no Content-Security-Policy block) and return the parsed JSON. Used
// by the IP-geolocation fallback chain inside the locate-pc handler.
const httpsGetJson = (url) => {
  return new Promise((resolve) => {
    const https = require('https')
    const req = https.get(url, { headers: { 'User-Agent': 'LocWarp-Electron' }, timeout: 6000 }, (res) => {
      if (res.statusCode !== 200) {
        res.resume()
        return resolve(null)
      }
      let chunks = []
      res.on('data', (c) => chunks.push(c))
      res.on('end', () => {
        try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))) }
        catch { resolve(null) }
      })
    })
    req.on('error', () => resolve(null))
    req.on('timeout', () => { try { req.destroy() } catch {} ; resolve(null) })
  })
}

const ipFallback = async () => {
  // ipwho.is — no key, no signup, HTTPS, returns latitude/longitude in JSON.
  const a = await httpsGetJson('https://ipwho.is/')
  if (a && typeof a.latitude === 'number' && typeof a.longitude === 'number') {
    return { ok: true, lat: a.latitude, lng: a.longitude, accuracy: 5000, via: 'ipwho.is' }
  }
  // ipapi.co — backup, also no key.
  const b = await httpsGetJson('https://ipapi.co/json/')
  if (b && b.latitude != null && b.longitude != null) {
    const lat = parseFloat(b.latitude); const lng = parseFloat(b.longitude)
    if (Number.isFinite(lat) && Number.isFinite(lng)) {
      return { ok: true, lat, lng, accuracy: 5000, via: 'ipapi.co' }
    }
  }
  // freeipapi.com — last resort.
  const c = await httpsGetJson('https://freeipapi.com/api/json/')
  if (c && c.latitude != null && c.longitude != null) {
    const lat = parseFloat(c.latitude); const lng = parseFloat(c.longitude)
    if (Number.isFinite(lat) && Number.isFinite(lng)) {
      return { ok: true, lat, lng, accuracy: 5000, via: 'freeipapi.com' }
    }
  }
  return null
}

const tryWindowsLocation = () => {
  return new Promise((resolve) => {
    let settled = false
    const finish = (payload) => { if (!settled) { settled = true; resolve(payload) } }
    const child = spawn(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', LOCATE_PS_SCRIPT],
      { windowsHide: true },
    )
    let out = ''
    child.stdout.on('data', (d) => { out += d.toString('utf8') })
    child.stderr.on('data', (d) => console.error('[locate-pc] stderr:', d.toString('utf8')))
    child.on('error', (e) => finish({ ok: false, code: 'SPAWN_FAILED', message: e.message }))
    child.on('exit', () => {
      const trimmed = out.trim()
      if (trimmed.startsWith('OK,')) {
        const parts = trimmed.split(',')
        const lat = parseFloat(parts[1])
        const lng = parseFloat(parts[2])
        const acc = parseFloat(parts[3])
        if (Number.isFinite(lat) && Number.isFinite(lng)) {
          return finish({ ok: true, lat, lng, accuracy: Number.isFinite(acc) ? acc : 100 })
        }
      }
      if (trimmed === 'DENIED') return finish({ ok: false, code: 'DENIED', message: 'Windows Location service is off or app access denied' })
      if (trimmed.startsWith('NODATA')) return finish({ ok: false, code: 'NODATA', message: trimmed.slice(0, 200) })
      if (trimmed.startsWith('ERROR,')) return finish({ ok: false, code: 'ERROR', message: trimmed.slice(6, 200) })
      finish({ ok: false, code: 'UNKNOWN', message: trimmed.slice(0, 200) || 'no PowerShell output' })
    })
    setTimeout(() => {
      try { child.kill() } catch { /* ignore */ }
      finish({ ok: false, code: 'TIMEOUT', message: 'PowerShell timed out after 18s' })
    }, 18000)
  })
}

ipcMain.handle('get-render-mode', () => {
  // Surface the current saved mode + whether the OS is the one we
  // originally bypassed (Win 10), so the Settings panel can decide
  // whether to highlight this toggle as relevant.
  let isWin10 = false
  if (process.platform === 'win32') {
    const winBuild = parseInt((os.release() || '0.0.0').split('.')[2] || '0', 10)
    isWin10 = winBuild > 0 && winBuild < 22000
  }
  const saved = readRenderModePref()
  // If no pref exists and we're not on Win 10, the effective mode is
  // hardware (current default for Win 11). On Win 10 with no pref, we
  // already prompted at startup, so this branch shouldn't normally hit.
  const effective = saved || (isWin10 ? 'software' : 'hardware')
  return { mode: effective, saved, isWin10 }
})

ipcMain.handle('set-render-mode', (_e, mode) => {
  if (mode !== 'hardware' && mode !== 'software') return { ok: false }
  writeRenderModePref(mode)
  return { ok: true }
})

ipcMain.handle('relaunch-app', () => {
  app.relaunch()
  app.exit(0)
})

ipcMain.handle('locate-pc', async () => {
  const win = await tryWindowsLocation()
  if (win.ok) return { ...win, via: 'windows' }
  if (win.code === 'DENIED') return win
  // Windows Location returned NODATA / TIMEOUT / ERROR / UNKNOWN. Fall
  // back to IP geolocation from the main process so the request is
  // free of any renderer CORS / CSP restrictions.
  const ip = await ipFallback()
  if (ip) return ip
  // Both layers failed — surface the original Windows error so the
  // dialog can show the user something diagnostic instead of just
  // "everything failed".
  return {
    ok: false,
    code: 'ALL_FAILED',
    message: `Windows Location: ${win.code}${win.message ? ' (' + win.message + ')' : ''} | IP fallback: all 3 services unreachable`,
  }
})

// Keep the menu visually hidden, but restore native edit roles so
// Windows/Linux keyboard shortcuts like Ctrl+C / Ctrl+V still work inside
// inputs after packaging.
Menu.setApplicationMenu(Menu.buildFromTemplate([
  {
    label: 'Edit',
    submenu: [
      { role: 'undo' },
      { role: 'redo' },
      { type: 'separator' },
      { role: 'cut' },
      { role: 'copy' },
      { role: 'paste' },
      { role: 'pasteAndMatchStyle' },
      { role: 'delete' },
      { type: 'separator' },
      { role: 'selectAll' },
    ],
  },
]))

let mainWindow
let backendProc = null
let backendLogTail = null
const BACKEND_PORT = 8777

const backendRuntimeDir = () => path.join(app.getPath('userData'), 'backend-runtime')
const backendPidFile = () => path.join(backendRuntimeDir(), 'backend.pid')
const backendLogFile = () => path.join(backendRuntimeDir(), 'backend.log')

const ensureBackendRuntimeDir = () => {
  fs.mkdirSync(backendRuntimeDir(), { recursive: true })
}

const shellQuote = (value) => `'${String(value).replace(/'/g, `'\\''`)}'`

function tailBackendLog() {
  if (backendLogTail || process.platform !== 'darwin') return
  const logFile = backendLogFile()
  if (!fs.existsSync(logFile)) return
  backendLogTail = spawn('tail', ['-n', '0', '-F', logFile], {
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })
  backendLogTail.stdout.on('data', (d) => process.stdout.write(`[backend] ${d}`))
  backendLogTail.stderr.on('data', (d) => process.stderr.write(`[backend] ${d}`))
  backendLogTail.on('exit', () => { backendLogTail = null })
}

function stopBackendLogTail() {
  if (!backendLogTail) return
  try { backendLogTail.kill() } catch {}
  backendLogTail = null
}

function runAppleScript(script) {
  return new Promise((resolve, reject) => {
    execFile('osascript', ['-e', script], (error, stdout, stderr) => {
      if (error) {
        const extra = (stderr || stdout || error.message || '').trim()
        return reject(new Error(extra || 'osascript failed'))
      }
      resolve((stdout || '').trim())
    })
  })
}

function buildMacBackendLifecycleCommand(exe, { start = false } = {}) {
  ensureBackendRuntimeDir()
  const pidFile = backendPidFile()
  const logFile = backendLogFile()
  const backendName = path.basename(exe || 'locwarp-backend')
  const command = [
    'set -e',
    'mkdir -p ' + shellQuote(backendRuntimeDir()),
    'stop_pid() { pid="$1"; if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; fi; }',
    'kill_by_name() { for pid in $(pgrep -x ' + shellQuote(backendName) + ' 2>/dev/null || true); do stop_pid "$pid"; done; }',
    'kill_by_port() { for pid in $(lsof -tiTCP:' + BACKEND_PORT + ' -sTCP:LISTEN 2>/dev/null || true); do stop_pid "$pid"; done; }',
    'if [ -f ' + shellQuote(pidFile) + ' ]; then PID=$(cat ' + shellQuote(pidFile) + ' 2>/dev/null || true); if [ -n "$PID" ]; then stop_pid "$PID"; fi; rm -f ' + shellQuote(pidFile) + '; fi',
    'kill_by_name',
    'kill_by_port',
    'for _ in 1 2 3 4 5 6; do',
    '  if ! pgrep -x ' + shellQuote(backendName) + ' >/dev/null 2>&1 && ! lsof -tiTCP:' + BACKEND_PORT + ' -sTCP:LISTEN >/dev/null 2>&1; then break; fi',
    '  sleep 0.5',
    '  kill_by_name',
    '  kill_by_port',
    'done',
  ]

  if (start) {
    command.push(
      ': > ' + shellQuote(logFile),
      'cd ' + shellQuote(path.dirname(exe)),
      'nohup ' + shellQuote(exe) + ' </dev/null > ' + shellQuote(logFile) + ' 2>&1 &',
      'echo $! > ' + shellQuote(pidFile),
      'echo started pid $(cat ' + shellQuote(pidFile) + ')',
    )
  }

  // Join with newlines, not semicolons. Some fragments already contain
  // shell block delimiters like `do` and background `&`; joining with `; `
  // turns them into invalid tokens such as `do;` and `&;`.
  return command.join('\n')
}

async function startBackendElevatedMac(exe) {
  const command = buildMacBackendLifecycleCommand(exe, { start: true })
  const script = `do shell script ${JSON.stringify(command)} with administrator privileges`
  await runAppleScript(script)
  tailBackendLog()
}

async function stopBackendElevatedMac(exe) {
  stopBackendLogTail()
  const command = buildMacBackendLifecycleCommand(exe || resolveBackendExe() || 'locwarp-backend', { start: false })
  const script = `do shell script ${JSON.stringify(command)} with administrator privileges`
  try {
    await runAppleScript(script)
  } catch (e) {
    console.error('[electron] failed to stop elevated backend:', e.message)
  }
}

function resolveBackendExe() {
  // In a packaged build, extraResources places files under process.resourcesPath.
  // Prefer the platform-native filename, but fall back to the alternate name
  // so a stale/mismatched package fails more gracefully.
  if (!app.isPackaged) return null

  const backendDir = path.join(process.resourcesPath, 'backend')
  const candidates = process.platform === 'win32'
    ? ['locwarp-backend.exe', 'locwarp-backend']
    : ['locwarp-backend', 'locwarp-backend.exe']

  for (const name of candidates) {
    const candidate = path.join(backendDir, name)
    if (fs.existsSync(candidate)) return candidate
  }

  console.error('[electron] backend binary not found in', backendDir, 'candidates:', candidates)
  return null
}

async function isBackendReachable(timeoutMs = 1200) {
  return new Promise((resolve) => {
    const req = http.get(`http://127.0.0.1:${BACKEND_PORT}/docs`, (res) => {
      res.destroy()
      resolve(true)
    })
    req.on('error', () => resolve(false))
    req.setTimeout(timeoutMs, () => {
      try { req.destroy() } catch {}
      resolve(false)
    })
  })
}

async function startBackend() {
  const exe = resolveBackendExe()
  if (!exe) {
    console.error('[electron] backend spawn skipped: executable not found')
    return
  }
  console.log('[electron] spawning backend:', exe)

  if (await isBackendReachable()) {
    tailBackendLog()
    return
  }

  if (process.platform === 'darwin') {
    try {
      await startBackendElevatedMac(exe)
      return
    } catch (e) {
      console.error('[electron] elevated backend start failed:', e.message)
      throw e
    }
  }

  backendProc = spawn(exe, [], {
    cwd: path.dirname(exe),
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })
  backendProc.stdout.on('data', (d) => process.stdout.write(`[backend] ${d}`))
  backendProc.stderr.on('data', (d) => process.stderr.write(`[backend] ${d}`))
  backendProc.on('exit', (code) => {
    console.log('[electron] backend exited with code', code)
    backendProc = null
  })
}

async function stopBackend() {
  if (process.platform === 'darwin') {
    await stopBackendElevatedMac(resolveBackendExe() || 'locwarp-backend')
    return
  }
  if (!backendProc) return
  try { backendProc.kill() } catch {}
  backendProc = null
}

ipcMain.handle('restart-backend', async () => {
  const exe = resolveBackendExe()
  if (!exe) throw new Error('backend executable not found')

  if (process.platform === 'darwin') {
    await startBackendElevatedMac(exe)
  } else {
    await stopBackend()
    await startBackend()
  }

  await waitForBackend(30000)
  return { ok: true }
})

function waitForBackend(timeoutMs = 30000) {
  const started = Date.now()
  return new Promise((resolve, reject) => {
    const tick = () => {
      const req = http.get(`http://127.0.0.1:${BACKEND_PORT}/docs`, (res) => {
        res.destroy()
        resolve()
      })
      req.on('error', () => {
        if (Date.now() - started > timeoutMs) return reject(new Error('backend timeout'))
        setTimeout(tick, 500)
      })
    }
    tick()
  })
}

async function createWindow() {
  // OSM tile policy (https://operations.osmfoundation.org/policies/tiles/)
  // requires an identifying User-Agent; Electron's default Chrome UA is
  // blocked with HTTP 418. Rewrite the UA on requests to the OSM tile
  // endpoints so we can use the 'Standard' (Mapnik) style for free.
  try {
    const { session } = require('electron')
    const OSM_HOSTS = [
      'tile.openstreetmap.org',
      'a.tile.openstreetmap.org',
      'b.tile.openstreetmap.org',
      'c.tile.openstreetmap.org',
      'tile.openstreetmap.fr',
      'a.tile.openstreetmap.fr',
      'b.tile.openstreetmap.fr',
      'c.tile.openstreetmap.fr',
    ]
    session.defaultSession.webRequest.onBeforeSendHeaders((details, cb) => {
      try {
        const u = new URL(details.url)
        if (OSM_HOSTS.includes(u.hostname)) {
          details.requestHeaders['User-Agent'] =
            'LocWarp-kx/0.2.190 (+https://github.com/meteorcyclops/locwarp-kx)'
          details.requestHeaders['Referer'] = 'https://github.com/meteorcyclops/locwarp-kx'
        }
      } catch {}
      cb({ requestHeaders: details.requestHeaders })
    })
  } catch (e) { console.error('[electron] UA hook failed:', e) }

  mainWindow = new BrowserWindow({
    width: 1280,
    height: 800,
    minWidth: 900,
    minHeight: 600,
    title: 'LocWarp',
    autoHideMenuBar: true,
    // Match the app's dark theme so the initial frame isn't white while
    // the renderer attaches — previously caused a jarring white flash.
    backgroundColor: '#0f1117',
    show: false,
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      preload: path.join(__dirname, 'preload.js'),
      // Default Chromium blocks AudioContext output until a user gesture
      // happens on the page; that breaks the route-completion alert
      // sound when a long loop finishes while the user is away from the
      // window. LocWarp is a desktop tool (not a random webpage), so
      // disable the gesture gate entirely.
      autoplayPolicy: 'no-user-gesture-required',
    },
  })
  // Show the window once the first frame is painted. Combined with
  // backgroundColor above, this eliminates the blank/white boot state.
  mainWindow.once('ready-to-show', () => { mainWindow.show() })

  // Open target="_blank" / external links in the user's default browser
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('http://') || url.startsWith('https://')) {
      shell.openExternal(url)
      return { action: 'deny' }
    }
    return { action: 'deny' }
  })

  const isDev = process.argv.includes('--dev') || !app.isPackaged
  if (isDev) {
    mainWindow.loadURL('http://localhost:5173')
  } else {
    // Spawn the backend in parallel and load the UI immediately. On macOS,
    // only the backend is elevated so the renderer keeps the normal user
    // session clipboard / window permissions.
    try {
      await startBackend()
    } catch (e) {
      dialog.showErrorBox('LocWarp backend failed to start', String(e.message || e))
    }
    mainWindow.loadFile(path.join(__dirname, '../dist/index.html'))
  }
}

app.whenReady().then(createWindow)
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    void stopBackend()
    app.quit()
  }
})
app.on('before-quit', () => { void stopBackend() })
app.on('activate', () => { if (BrowserWindow.getAllWindows().length === 0) createWindow() })
