'use strict'

// Windows backend process helpers.
//
// Windows has no SIGTERM: Node's child.kill() is TerminateProcess, which ends
// only the backend and leaves its per-iPhone Wi-Fi workers to notice their
// closed stdin.  taskkill /T ends the whole tree at once.  A backend left
// over from an earlier session is replaced only after its executable path is
// confirmed to be this app's backend; any other listener on the port is never
// touched.

const path = require('path')
const { execFile } = require('child_process')

function run(file, args) {
  return new Promise((resolve, reject) => {
    execFile(file, args, { windowsHide: true }, (error, stdout, stderr) => {
      if (error) {
        error.detail = String(stderr || stdout || error.message || '').trim()
        return reject(error)
      }
      resolve(String(stdout || '').trim())
    })
  })
}

/** PID listening on 127.0.0.1/0.0.0.0:<port> in `netstat -ano -p TCP` output. */
function parseNetstatListenerPid(text, port) {
  for (const line of String(text).split(/\r?\n/)) {
    const cols = line.trim().split(/\s+/)
    if (cols.length < 5 || cols[0].toUpperCase() !== 'TCP') continue
    const local = cols[1]
    const state = cols[3].toUpperCase()
    const pid = Number(cols[4])
    if (state !== 'LISTENING' || !Number.isInteger(pid) || pid <= 4) continue
    if (local.endsWith(`:${port}`)) return pid
  }
  return null
}

function sameExecutable(a, b) {
  if (!a || !b) return false
  return path.win32.resolve(a).toLowerCase() === path.win32.resolve(b).toLowerCase()
}

async function listenerPid(port, exec = run) {
  try {
    return parseNetstatListenerPid(await exec('netstat', ['-ano', '-p', 'TCP']), port)
  } catch {
    return null
  }
}

async function processPath(pid, exec = run) {
  if (!Number.isInteger(pid) || pid <= 4) return null
  try {
    const out = await exec('powershell.exe', [
      '-NoProfile', '-NonInteractive', '-Command', `(Get-Process -Id ${pid}).Path`,
    ])
    return out || null
  } catch {
    return null
  }
}

/** End a process and every descendant (the backend and its Wi-Fi workers). */
async function killTree(pid, exec = run) {
  if (!Number.isInteger(pid) || pid <= 4) return
  try {
    await exec('taskkill', ['/PID', String(pid), '/T', '/F'])
  } catch {
    // Already gone, or exited between lookup and kill.
  }
}

/**
 * Replace a backend from an earlier session that still holds the port.
 * Throws when the listener is not this app's backend executable.
 */
async function stopStaleBackend(exe, port, { isReachable, exec = run, sleep } = {}) {
  const pid = await listenerPid(port, exec)
  if (!pid) return
  const actual = await processPath(pid, exec)
  if (!sameExecutable(actual, exe)) {
    throw new Error(`port ${port} is used by an unrelated process (pid ${pid})`)
  }
  await killTree(pid, exec)
  const wait = sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms)))
  for (let i = 0; i < 20 && isReachable && await isReachable(); i++) await wait(150)
  if (isReachable && await isReachable()) {
    throw new Error(`previous backend pid ${pid} did not release port ${port}`)
  }
}

module.exports = { killTree, listenerPid, parseNetstatListenerPid, processPath, sameExecutable, stopStaleBackend }
