// Local desktop notices for "something stopped and needs you" (petal
// assistant halted, route stuck after the phone dropped, runner signing about
// to expire). Same boundary as mushroom-notification.js: the sender must be
// the main window, titles are fixed here, text is bounded, every incident key
// is announced at most once, and one kind cannot storm the notification
// center. Notices are not silent so macOS plays its notification sound.
const DEFAULT_CONFIRMATION_TIMEOUT_MS = 3000
const KIND_TITLES = {
  petal: 'LocWarp · 換花助手需要你',
  route: 'LocWarp · 路線停住了',
  runner: 'LocWarp · 控制程式簽章快到期',
}

function waitForNotificationEvent(notification, timeoutMs) {
  return new Promise((resolve) => {
    let settled = false
    const finish = (result) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(result)
    }
    const timer = setTimeout(() => finish({ status: 'unconfirmed', event: null, reason: 'show_event_timeout' }), timeoutMs)
    notification.once('show', () => finish({ status: 'shown', event: 'show' }))
    notification.once('failed', (_event, error) => finish({
      status: 'failed',
      event: 'failed',
      reason: typeof error === 'string' && error ? error.slice(0, 200) : 'native_failure',
    }))
  })
}

function registerStopNotifications({ ipcMain, Notification, getWindow, confirmationTimeoutMs = DEFAULT_CONFIRMATION_TIMEOUT_MS,
  now = Date.now, kindMinIntervalMs = 30000 }) {
  const outcomes = new Map()
  const inFlight = new Map()
  const lastShownAt = new Map()
  const rememberOutcome = (key, result) => {
    outcomes.set(key, result)
    if (outcomes.size > 200) outcomes.delete(outcomes.keys().next().value)
  }
  ipcMain.handle('locwarp:notify-stop', async (event, payload) => {
    const window = getWindow()
    if (!window || window.isDestroyed() || event.sender !== window.webContents) {
      return { ok: false, requested: false, status: 'failed', event: null, reason: 'window_unavailable' }
    }
    if (!payload || typeof payload.key !== 'string' || !payload.key || payload.key.length > 256
      || typeof payload.message !== 'string' || !payload.message || payload.message.length > 300
      || !Object.prototype.hasOwnProperty.call(KIND_TITLES, payload.kind)) {
      return { ok: false, requested: false, status: 'failed', event: null, reason: 'invalid_payload' }
    }
    const previous = outcomes.get(payload.key)
    if (previous) return { ...previous, requested: false, duplicate: true }
    const pending = inFlight.get(payload.key)
    if (pending) return { ...(await pending), requested: false, duplicate: true }
    if (!Notification.isSupported()) {
      return { ok: false, requested: false, status: 'failed', event: null, reason: 'unavailable' }
    }
    if (now() - (lastShownAt.get(payload.kind) ?? -Infinity) < kindMinIntervalMs) {
      const result = { ok: false, requested: false, status: 'failed', event: null, reason: 'rate_limited' }
      rememberOutcome(payload.key, result)
      return result
    }
    lastShownAt.set(payload.kind, now())
    const request = (async () => {
      let requested = false
      try {
        const notice = new Notification({ title: KIND_TITLES[payload.kind], body: payload.message, silent: false })
        notice.on('click', () => { if (!window.isDestroyed()) { window.show(); window.focus() } })
        const outcome = waitForNotificationEvent(notice, confirmationTimeoutMs)
        requested = true
        notice.show()
        const shown = await outcome
        return { ok: shown.status === 'shown', requested, ...shown }
      } catch {
        return { ok: false, requested, status: 'failed', event: null, reason: 'unavailable' }
      }
    })()
    inFlight.set(payload.key, request)
    try {
      const result = await request
      // An attempted notice is terminal for its key, including an unconfirmed one.
      if (result.requested) rememberOutcome(payload.key, result)
      return result
    } finally {
      inFlight.delete(payload.key)
    }
  })
}

module.exports = { registerStopNotifications, KIND_TITLES }
