// Windows backend lifecycle (electron/windows-backend.js).
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const win = require('../electron/windows-backend.js')

const NETSTAT = [
  '',
  'Active Connections',
  '',
  '  Proto  Local Address          Foreign Address        State           PID',
  '  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1044',
  '  TCP    127.0.0.1:18777        0.0.0.0:0              LISTENING       900',
  '  TCP    127.0.0.1:8777         127.0.0.1:51000        ESTABLISHED     4321',
  '  TCP    0.0.0.0:8777           0.0.0.0:0              LISTENING       4321',
].join('\r\n')

const EXE = 'C:\\Program Files\\LocWarp\\resources\\backend\\locwarp-backend.exe'

function fakeExec(processPath) {
  const calls = []
  const exec = async (file, args) => {
    calls.push([file, ...args])
    if (file === 'netstat') return NETSTAT
    if (file === 'powershell.exe') return processPath
    return ''
  }
  return { calls, exec }
}

test('netstat parsing finds only the listener on the exact port', () => {
  assert.equal(win.parseNetstatListenerPid(NETSTAT, 8777), 4321)
  assert.equal(win.parseNetstatListenerPid(NETSTAT, 777), null)
  assert.equal(win.parseNetstatListenerPid(NETSTAT, 9999), null)
})

test('executable comparison ignores Windows path case', () => {
  assert.ok(win.sameExecutable(EXE.toUpperCase(), EXE))
  assert.ok(!win.sameExecutable('C:\\Other\\python.exe', EXE))
  assert.ok(!win.sameExecutable(null, EXE))
})

test('a stale LocWarp backend is ended with its whole process tree', async () => {
  const { calls, exec } = fakeExec(EXE.toLowerCase())
  let reachable = true
  await win.stopStaleBackend(EXE, 8777, {
    exec,
    sleep: async () => { reachable = false },
    isReachable: async () => reachable,
  })
  assert.deepEqual(calls.at(-1), ['taskkill', '/PID', '4321', '/T', '/F'])
})

test('an unrelated program on the port is never killed', async () => {
  const { calls, exec } = fakeExec('C:\\Tools\\other-server.exe')
  await assert.rejects(
    win.stopStaleBackend(EXE, 8777, { exec, isReachable: async () => true }),
    /unrelated process/,
  )
  assert.ok(!calls.some(([file]) => file === 'taskkill'))
})

test('Electron uses the tree kill on Windows for stop and stale replacement', () => {
  const main = fs.readFileSync(path.join(__dirname, '../electron/main.js'), 'utf8')
  assert.match(main, /process\.platform === 'win32'\) \{\s*await windowsBackend\.stopStaleBackend\(exe, BACKEND_PORT/)
  assert.match(main, /process\.platform === 'win32'\) \{[\s\S]{0,200}await windowsBackend\.killTree\(child\.pid\)/)
})

test('Windows default route picks the lowest-metric interface address', () => {
  const net = require('../electron/network-context.js')
  const route = [
    'IPv4 Route Table',
    'Active Routes:',
    'Network Destination        Netmask          Gateway       Interface  Metric',
    '          0.0.0.0          0.0.0.0     172.20.0.1     172.20.5.9     5256',
    '          0.0.0.0          0.0.0.0    192.168.1.1   192.168.1.23       35',
    'Persistent Routes:',
    '  None',
  ].join('\r\n')
  assert.equal(net.parseWindowsDefaultRouteAddress(route), '192.168.1.23')
  assert.equal(net.parseWindowsDefaultRouteAddress('no routes'), null)
  const interfaces = {
    'vEthernet (WSL)': [{ family: 'IPv4', address: '172.20.5.9', netmask: '255.255.240.0', internal: false }],
    'Wi-Fi': [{ family: 'IPv4', address: '192.168.1.23', netmask: '255.255.255.0', internal: false }],
  }
  assert.equal(net.interfaceNameForAddress(interfaces, '192.168.1.23'), 'Wi-Fi')
  assert.equal(net.buildNetworkContext(interfaces, 'Wi-Fi').subnet, '192.168.1.0/24')
})
