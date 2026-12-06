// Local desktop notices only. The renderer supplies hits or explicit clues;
// this boundary limits text, checks the sender, and prevents replay storms.
// Electron 44 types document `show` as "shown to the user" and `failed` as
// an error from the native show() call. show() itself is void, so never treat
// returning from show() as delivery confirmation.
const DEFAULT_CONFIRMATION_TIMEOUT_MS = 3000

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

function registerMushroomNotifications({ ipcMain, Notification, getWindow, confirmationTimeoutMs = DEFAULT_CONFIRMATION_TIMEOUT_MS,
  now = Date.now, candidateMinIntervalMs = 60000 }) {
  const outcomes = new Map()
  const inFlight = new Map()
  let lastCandidateAt = -Infinity
  const rememberOutcome = (key, result) => {
    outcomes.set(key, result)
    if (outcomes.size > 200) outcomes.delete(outcomes.keys().next().value)
  }
  ipcMain.handle('mushrooms:notify-hit', async (event, payload) => {
    const window = getWindow()
    if (!window || window.isDestroyed() || event.sender !== window.webContents) {
      return { ok: false, requested: false, status: 'failed', event: null, reason: 'window_unavailable' }
    }
    if (!payload || typeof payload.key !== 'string' || !payload.key || payload.key.length > 256
      || typeof payload.message !== 'string' || !payload.message || payload.message.length > 300
      || (payload.kind !== undefined && !['hit', 'candidate'].includes(payload.kind))) {
      return { ok: false, requested: false, status: 'failed', event: null, reason: 'invalid_payload' }
    }
    const previous = outcomes.get(payload.key)
    if (previous) return { ...previous, requested: false, duplicate: true }
    const pending = inFlight.get(payload.key)
    if (pending) {
      const result = await pending
      return { ...result, requested: false, duplicate: true }
    }
    if (!Notification.isSupported()) {
      return { ok: false, requested: false, status: 'failed', event: null, reason: 'unavailable' }
    }
    const candidate = payload.kind === 'candidate'
    if (candidate && now() - lastCandidateAt < candidateMinIntervalMs) {
      const result = { ok: false, requested: false, status: 'failed', event: null, reason: 'candidate_rate_limited' }
      // Results remain on cards; suppressed clues must never be replayed later.
      rememberOutcome(payload.key, result)
      return result
    }
    if (candidate) lastCandidateAt = now()
    const request = (async () => {
      let requested = false
      try {
        const notice = new Notification({
          title: candidate ? 'LocWarp · 發現可回看的菇線索' : 'LocWarp · 找到大元素菇',
          body: payload.message,
        })
        notice.on('click', () => { if (!window.isDestroyed()) { window.show(); window.focus() } })
        const outcome = waitForNotificationEvent(notice, confirmationTimeoutMs)
        requested = true
        notice.show()
        const result = await outcome
        return { ok: result.status === 'shown', requested, ...result }
      } catch {
        return { ok: false, requested, status: 'failed', event: null, reason: 'unavailable' }
      }
    })()
    inFlight.set(payload.key, request)
    try {
      const result = await request
      // A native attempt is terminal for this result key, including an
      // unconfirmed outcome. Never post the same uncertain hit again.
      if (result.requested) rememberOutcome(payload.key, result)
      return result
    } finally {
      inFlight.delete(payload.key)
    }
  })
}
module.exports = { registerMushroomNotifications }
