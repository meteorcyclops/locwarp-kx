// Desktop notices for "something stopped and needs you": the petal assistant
// halting, a route stuck after the phone dropped, or the runner signing about
// to expire.  The native notice goes through electron/stop-notification.js
// (fixed titles, per-incident keys, rate limit).  When it cannot be shown,
// the in-app alert sound plays instead so the stop is still audible.

import { playCompletionAlert } from './alertSound'

const SETTING_KEY = 'locwarp.settings.stopNotificationsEnabled'

export type StopNoticeKind = 'petal' | 'route' | 'runner'

export interface StopNotice {
  key: string
  message: string
}

export function isStopNoticeEnabled(): boolean {
  try {
    return localStorage.getItem(SETTING_KEY) !== 'false'
  } catch {
    return true
  }
}

export function setStopNoticeEnabled(enabled: boolean): void {
  try {
    localStorage.setItem(SETTING_KEY, String(enabled))
  } catch { /* storage blocked: the setting lasts for this session only */ }
}

export async function sendStopNotice(kind: StopNoticeKind, notice: StopNotice): Promise<void> {
  if (!isStopNoticeEnabled()) return
  const notify = window.electronAPI?.notifyStop
  let handled = false
  if (notify) {
    try {
      const result = await notify({ kind, key: notice.key, message: notice.message.slice(0, 280) })
      // A duplicate or rate-limited key was already announced; stay quiet.
      handled = result.status === 'shown' || result.duplicate === true || result.reason === 'rate_limited'
    } catch {
      handled = false
    }
  }
  if (!handled) playCompletionAlert()
}
