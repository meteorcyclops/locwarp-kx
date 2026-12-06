import React, { useState } from 'react'
import { useT } from '../i18n'
import { getDiagnosticReport, saveDiagnosticReport, type DiagnosticReport } from '../services/api'
import { writeClipboardText } from '../utils/clipboard'

const REPORT_DAYS = 7
const DROP_KEYS = ['wifi_tunnel_lost', 'device_gone', 'route_failed']

/** The three numbers shown above the report text. */
export function diagnosticReportHeadline(report: DiagnosticReport): { stops: number; drops: number; stalls: number } {
  const connection = report.backend.connection ?? {}
  return {
    stops: report.petals.stop_count,
    drops: DROP_KEYS.reduce((sum, key) => sum + (connection[key]?.count ?? 0), 0),
    stalls: report.backend.gps_stalls?.length ?? 0,
  }
}

/** On-demand summary of the last days, readable without opening any log. */
const DiagnosticReportPanel: React.FC = () => {
  const t = useT()
  const [report, setReport] = useState<DiagnosticReport | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const failed = (reason: unknown) => t('report.failed', {
    value: reason instanceof Error ? reason.message : String(reason),
  })

  const generate = async () => {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      setReport(await getDiagnosticReport(REPORT_DAYS))
    } catch (reason) {
      setError(failed(reason))
    } finally {
      setBusy(false)
    }
  }

  const copy = async () => {
    if (report && await writeClipboardText(report.text)) setNotice(t('report.copied'))
  }

  const save = async () => {
    try {
      const { file } = await saveDiagnosticReport(REPORT_DAYS)
      setNotice(t('report.saved', { file }))
    } catch (reason) {
      setError(failed(reason))
    }
  }

  const headline = report ? diagnosticReportHeadline(report) : null
  return (
    <div className="diagnostic-report">
      <div className="diagnostics-summary">
        <span className="diagnostic-report-title">{t('report.title')}</span>
        <button type="button" className="ios-pill" onClick={() => void generate()} disabled={busy}>
          {busy ? t('report.generating') : t('report.generate')}
        </button>
      </div>
      <p className="diagnostic-report-desc">{t('report.desc')}</p>
      {error && <div className="diagnostics-error">{error}</div>}
      {report && headline && (
        <>
          <div className="diagnostic-report-headline">
            <span><strong>{headline.stops}</strong>{t('report.stops')}</span>
            <span><strong>{headline.drops}</strong>{t('report.drops')}</span>
            <span><strong>{headline.stalls}</strong>{t('report.stalls')}</span>
          </div>
          <pre className="diagnostic-report-text">{report.text}</pre>
          <div className="diagnostic-report-actions">
            <button type="button" className="ios-pill" onClick={() => void copy()}>{t('report.copy')}</button>
            <button type="button" className="ios-pill" onClick={() => void save()}>{t('report.save')}</button>
          </div>
          {notice && <p className="diagnostic-report-notice" role="status">{notice}</p>}
        </>
      )}
    </div>
  )
}

export default DiagnosticReportPanel
