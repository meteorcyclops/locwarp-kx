import React, { useCallback, useEffect, useState } from 'react'
import { useT, type StringKey } from '../i18n'
import { STRINGS } from '../i18n/strings'
import { getStepEditorRenewal, renewStepEditor, type ApiError, type StepEditorRenewalStatus } from '../services/api'

const POLL_MS = 3000
const WARN_DAYS = 2

/** A string key for a backend code, falling back when the code is new. */
function knownKey(key: string, fallback: StringKey): StringKey {
  return Object.prototype.hasOwnProperty.call(STRINGS, key) ? key as StringKey : fallback
}

export type StepEditorExpiryTone = 'ok' | 'warning' | 'expired' | 'unknown'

/** What the card shows for a status snapshot; pure so it can be tested. */
export function stepEditorRenewalView(status: StepEditorRenewalStatus, nowSeconds: number) {
  const expires = status.expires_at
  const daysLeft = expires == null ? null : (expires - nowSeconds) / 86400
  const tone: StepEditorExpiryTone = daysLeft == null ? 'unknown'
    : daysLeft <= 0 ? 'expired'
      : daysLeft < WARN_DAYS ? 'warning' : 'ok'
  const running = status.state === 'running'
  let hintKey: StringKey | null = null
  if (!status.ready) {
    hintKey = knownKey(`step_editor.unavailable.${status.unavailable_reason}`, 'step_editor.unavailable.not_configured')
  } else if (!status.supports_force) hintKey = 'step_editor.force_unsupported'
  else if (status.running_elsewhere) hintKey = 'step_editor.running_elsewhere'
  const resultKey: StringKey | null = running ? null
    : status.state === 'succeeded' ? 'step_editor.succeeded'
      : status.state === 'failed' ? knownKey(`step_editor.error.${status.error}`, 'step_editor.error.unknown') : null
  return {
    daysLeft,
    tone,
    running,
    canRenew: status.ready && status.supports_force && !status.running_elsewhere && !running,
    poll: running || status.running_elsewhere,
    hintKey,
    resultKey,
  }
}

function formatExpiry(seconds: number): string {
  const date = new Date(seconds * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getMonth() + 1}/${date.getDate()} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/** StepEditor's 7-day signing: expiry at a glance and a confirmed forced renewal. */
const StepEditorRenewalPanel: React.FC = () => {
  const t = useT()
  const [status, setStatus] = useState<StepEditorRenewalStatus | null>(null)
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(async (signal?: AbortSignal) => {
    try {
      setStatus(await getStepEditorRenewal(signal))
      setError(null)
    } catch (reason) {
      if (signal?.aborted) return
      setError(reason instanceof Error ? reason.message : String(reason))
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    void refresh(controller.signal)
    return () => controller.abort()
  }, [refresh])

  const view = status ? stepEditorRenewalView(status, Date.now() / 1000) : null

  useEffect(() => {
    if (!view?.poll) return
    const id = setInterval(() => { void refresh() }, POLL_MS)
    return () => clearInterval(id)
  }, [view?.poll, refresh])

  const renew = async () => {
    setConfirming(false)
    setError(null)
    try {
      setStatus(await renewStepEditor())
    } catch (reason) {
      const code = (reason as ApiError)?.code
      setError(code && Object.prototype.hasOwnProperty.call(STRINGS, `step_editor.error.${code}`)
        ? t(`step_editor.error.${code}` as StringKey)
        : (reason instanceof Error ? reason.message : String(reason)))
      void refresh()
    }
  }

  let expiryText = t('step_editor.expiry_unknown')
  if (status?.expires_at != null && view?.daysLeft != null) {
    const date = formatExpiry(status.expires_at)
    expiryText = view.tone === 'expired'
      ? t('step_editor.expired', { date })
      : t('step_editor.expires', { date, days: view.daysLeft.toFixed(1) })
  }

  return (
    <div className="step-editor-renewal">
      <div className="diagnostics-summary">
        <span className="diagnostic-report-title">{t('step_editor.title')}</span>
        <button
          type="button"
          className="ios-pill"
          onClick={() => setConfirming(true)}
          disabled={!view?.canRenew || confirming}
        >
          {view?.running ? t('step_editor.renewing') : t('step_editor.renew')}
        </button>
      </div>
      {status && (
        <p className={`step-editor-expiry${view?.tone === 'warning' ? ' is-warning' : view?.tone === 'expired' ? ' is-expired' : ''}`}>
          {expiryText}
        </p>
      )}
      <p className="diagnostic-report-desc">{t('step_editor.desc')}</p>
      {view?.hintKey && <p className="step-editor-hint">{t(view.hintKey)}</p>}
      {confirming && (
        <div className="step-editor-confirm" role="alertdialog">
          {t('step_editor.confirm')}
          <div className="step-editor-confirm-actions">
            <button type="button" className="ios-pill" onClick={() => void renew()}>{t('step_editor.confirm_go')}</button>
            <button type="button" className="ios-pill" onClick={() => setConfirming(false)}>{t('step_editor.cancel')}</button>
          </div>
        </div>
      )}
      {view?.resultKey && (
        view.resultKey === 'step_editor.succeeded'
          ? <p className="step-editor-result" role="status">{t(view.resultKey)}</p>
          : <div className="diagnostics-error">{t(view.resultKey)}</div>
      )}
      {error && <div className="diagnostics-error">{error}</div>}
    </div>
  )
}

export default StepEditorRenewalPanel
