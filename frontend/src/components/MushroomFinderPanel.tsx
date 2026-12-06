import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import {
  mushroomApi,
  mushroomStartNeedsStatusCheck,
  parseMushroomCities,
  type MushroomCheckpoint,
  type MushroomIconCandidate,
  type MushroomMapBounds,
  type MushroomElementType,
  type MushroomResult,
  type MushroomSearchMode,
  type MushroomStatus,
} from '../services/mushroomApi'
import { parseSearchOrigin, quickStart } from '../services/mushroomQuickStart'
import { archivedMushroomClues, hasVerifiedOcrConfidence, isMushroomHit, isMushroomPending, mushroomCandidateName, mushroomCandidatePriority, mushroomCandidatePriorityLabel, mushroomControllerDetail, mushroomPendingPointText, mushroomNeedsDeviceAuthorization, mushroomNeedsRouteReview, mushroomProblem, mushroomProgress, mushroomReadinessLabel, mushroomRunnerProfileNotice, mushroomSearchModeDescription, mushroomSearchModeLabel, mushroomWaitHint, pendingMushroomCandidates, type MushroomCandidatePriority } from '../services/mushroomPresentation'
import { CandidateNoticeGate, candidateNoticeSessionActive, qualifyHitNotice, hitNoticeSessionActive } from '../services/mushroomCandidateNotification'
import { mushroomReviewClues } from '../services/mushroomPresentation'
import { RevisitJournal } from '../services/mushroomRevisitJournal'
import './MushroomFinderPanel.css'
import { discardRouteCheckpoint } from '../services/api'
import { canReviewObservation, isUserConfirmed, revisitBlockReason, revisitObservation, revisitRecoveryPending, pendingRevisitIdentity, reconcileRevisitReceipt, observationAgeNotice, withHistoryReviews } from '../services/mushroomResultActions'

const STATES: Record<string, string> = {
  idle: '未啟動', preview_ready: '計畫已預覽', starting: '準備中', moving: '定位中',
  settling: '等待遊戲更新', capturing: '擷取兩張新畫面', classifying: '辨識中',
  observing: '巡檢中', paused: '已暫停', pausing: '完成這個點後暫停', stopping: '停止中',
  stopped: '已停止', completed: '已完成', needs_attention: '需要確認',
  calibrating: '校準中', calibrated: '已完成校準',
}
const OUTCOMES: Record<string, string> = { found: '目標命中', no_target: '此畫面未辨識到目標（不代表沒有菇）', unknown: '無法確認' }
const ELEMENTS: Record<MushroomElementType, string> = { fire: '火', crystal: '水晶', water: '水', poison: '毒', electric: '電' }
const ELEMENT_KEYS = ['fire', 'crystal', 'water', 'poison', 'electric'] as const satisfies readonly MushroomElementType[]
type ElementType = typeof ELEMENT_KEYS[number]
type CalibrationPhase = 'idle' | 'candidate' | 'details' | 'done'
type NativeNotificationStatus = 'requested' | 'shown' | 'failed' | 'unconfirmed' | 'duplicate'
// Label collection stays available to the backend but is frozen in the UI
// until radar runs to completion and recorded frames can harden its taps.
const SEARCH_MODES: MushroomSearchMode[] = ['radar', 'verified']

function recordKey(result: MushroomResult, index = 0) {
  return result.record_id || result.screenshot_hash || result.point_id
    || `${result.coordinate?.lat ?? 'na'}:${result.coordinate?.lng ?? 'na'}:${result.observed_at ?? index}`
}

function mergeRecords(existing: MushroomResult[], incoming: MushroomResult[]) {
  const values = new Map<string, MushroomResult>()
  existing.forEach((item, index) => values.set(recordKey(item, index), item))
  incoming.forEach((item, index) => values.set(recordKey(item, index), item))
  return Array.from(values.values()).sort((a, b) => (b.observed_at || 0) - (a.observed_at || 0)).slice(0, 200)
}

function isVerifiedHit(item: { target?: boolean; size?: string; type?: string; confidence?: unknown }, type?: ElementType) {
  return item.target === true && item.size === 'large' && ELEMENT_KEYS.includes(item.type as ElementType)
    && hasVerifiedOcrConfidence(item.confidence) && (!type || item.type === type)
}

function formatScore(value: unknown) {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(3) : '未取得'
}

function formatConfidence(value: unknown) {
  return typeof value === 'number' && Number.isFinite(value) ? `${Math.round(value * 100)}%` : '未取得'
}

function candidateDisplayTitle(result: MushroomResult) {
  const name = mushroomCandidateName(result).replace(/大型?/g, '')
  const element = name.match(/^(.+)元素候選$/)?.[1]
  return element ? `疑似${element}蘑菇` : `疑似：${name}`
}

function formatObservedAt(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '時間未取得'
  return new Date(value * 1000).toLocaleString('zh-TW', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

function formatDurationSeconds(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  const seconds = Math.max(0, Math.round(value))
  const minutes = Math.floor(seconds / 60)
  const remainder = seconds % 60
  return minutes > 0 ? `${minutes}:${String(remainder).padStart(2, '0')}` : `${remainder} 秒`
}

function formatUpdateAge(value: unknown, missing = '剛剛') {
  if (typeof value !== 'number' || !Number.isFinite(value)) return missing
  const seconds = Math.max(0, Math.round(Date.now() / 1000 - value))
  if (seconds < 5) return '剛剛'
  if (seconds < 60) return `${seconds} 秒前`
  return `${Math.floor(seconds / 60)} 分鐘前`
}

function scanPhaseLabel(status: MushroomStatus | null) {
  if (status?.state === 'recovering' || status?.reason === 'waiting_for_read_recovery' || status?.read_recovery_state === 'retrying') return '等待控制器恢復'
  if (!status?.running) return ''
  if (status.scan_phase === 'revisit') return `第 ${status.current_point?.scan_pass || 2} 輪複查`
  if (status.scan_phase === 'city_surrounding') return '搜尋城市周邊'
  if (status.scan_phase === 'city_center') return '搜尋城市中心'
  return '準備搜尋'
}

function recordScopeLabel(result: MushroomResult, currentSessionId: string | null | undefined) {
  return Boolean(currentSessionId && result.session_id === currentSessionId) ? '本次搜尋' : '歷史紀錄'
}

function elementLabel(type: string | undefined) {
  return type ? ELEMENTS[type as MushroomElementType] || type : '未取得'
}

type ReviewStatus = 'confirmed' | 'dismissed' | 'unreviewed'
type ObservationActionProps = {
  onRevisit: (result: MushroomResult) => void
  onReview: (result: MushroomResult, status: ReviewStatus, element?: ElementType) => void
  revisitBlocked: string
  actionBusy: boolean
}

function ObservationActions({ result, onRevisit, onReview, revisitBlocked, actionBusy }: ObservationActionProps & { result: MushroomResult }) {
  const [element, setElement] = useState<ElementType | ''>('')
  if (!canReviewObservation(result)) return null
  return <div className="mushroom-observation-actions">
    <button className="mushroom-revisit" type="button" disabled={actionBusy || Boolean(revisitBlocked)} title={revisitBlocked || '會移動上方選定手機的 GPS；不會參戰'} onClick={() => onRevisit(result)}>瞬移到觀測點</button>
    <details className="mushroom-review-editor">
      <summary>{result.user_review ? '更正我的確認' : '標記查找結果'}</summary>
      <label>我在這附近找到
        <select aria-label="我確認的蘑菇種類" value={element} disabled={actionBusy} onChange={event => setElement(event.target.value as ElementType | '')}>
          <option value="">選擇大型元素菇</option>
          {ELEMENT_KEYS.map(type => <option key={type} value={type}>大{ELEMENTS[type]}蘑菇</option>)}
        </select>
      </label>
      <div className="mushroom-row">
        <button type="button" disabled={actionBusy || !element} onClick={() => element && onReview(result, 'confirmed', element)}>儲存人工確認</button>
      </div>
      <small>只記錄你的查找結果，不改寫 OCR 判定，也不會自動參戰。</small>
    </details>
    {result.user_review?.status === 'dismissed'
      ? <button type="button" disabled={actionBusy} onClick={() => onReview(result, 'unreviewed')}>恢復到結果清單</button>
      : <button className="mushroom-remove-result" type="button" disabled={actionBusy} onClick={() => onReview(result, 'dismissed')}>從結果移除（保留證據）</button>}
  </div>
}

function Result({
  result,
  onShowObservation,
  onEvidence,
  evidenceUrl,
}: {
  result: MushroomResult
  onShowObservation?: (result: MushroomResult) => void
  onEvidence?: (result: MushroomResult) => void
  evidenceUrl?: string
}) {
  return <article className={`mushroom-result ${result.outcome}`}>
    <strong>{result.simulated ? '【模擬】' : ''}{result.outcome === 'unknown' && result.icon_candidates?.length ? '找到圖示候選（待詳情確認）' : OUTCOMES[result.outcome] || '無法確認'}</strong>
    {result.city_name && <span> · {result.city_name}</span>}
    <div>{(result.items || []).map((x, i) => <span key={i}>{x.label}（OCR 信心值 {formatConfidence(x.confidence)}，非準確率） </span>)}</div>
    <small>{result.reason}</small>
    {result.icon_candidates?.map((x, i) => <div key={i}>{elementLabel(x.type)}元素候選 · 相似度 {formatScore(x.score)}（不是準確率；大小未驗證）</div>)}
    {result.detection_elapsed_ms != null && <small>地圖候選辨識 {result.detection_elapsed_ms.toFixed(1)} ms</small>}
    {result.coordinate && <div className="mushroom-muted">觀測點：{result.coordinate.lat.toFixed(6)}, {result.coordinate.lng.toFixed(6)}（不是菇的精確座標）</div>}
    <div className="mushroom-muted">可驗證密度：{result.density_count == null ? '未知，不能當成 0' : result.density_count}。畫面與遊戲定位的對應尚未驗證。</div>
    <div className="mushroom-result-actions">
      {result.coordinate && onShowObservation && <button type="button" onClick={() => onShowObservation(result)}>在地圖查看觀測點（只移動畫面）</button>}
      {result.record_id && onEvidence && <button type="button" onClick={() => onEvidence(result)} disabled={Boolean(evidenceUrl)}>查看本機證據</button>}
    </div>
    {evidenceUrl && <img className="mushroom-evidence" src={evidenceUrl} alt="本機觀測證據" />}
  </article>
}

function PendingResult({
  result,
  priority,
  onShowObservation,
  onCopySummary,
  onCopyCoordinate,
  onEvidence,
  evidenceUrl,
  copied,
  actions,
  currentSessionId,
}: {
  result: MushroomResult
  priority: MushroomCandidatePriority
  onShowObservation?: (result: MushroomResult) => void
  onCopySummary?: (result: MushroomResult, priority: MushroomCandidatePriority) => void
  onCopyCoordinate?: (result: MushroomResult) => void
  onEvidence?: (result: MushroomResult) => void
  evidenceUrl?: string
  copied?: boolean
  actions: ObservationActionProps
  currentSessionId?: string | null
}) {
  const candidates = pendingMushroomCandidates(result)
  if (!candidates.length) return null
  return <article className="mushroom-pending-card">
    <div className="mushroom-candidate-title"><strong>{candidateDisplayTitle(result)}</strong><span>{mushroomCandidatePriorityLabel(priority)}</span></div>
    <div className="mushroom-candidate-meta"><span>{result.city_name || '搜尋地點'} · <b>{recordScopeLabel(result, currentSessionId)}</b></span><span>{formatObservedAt(result.observed_at)}</span></div>
    {result.coordinate ? <div className="mushroom-muted">觀測點：{result.coordinate.lat.toFixed(6)}, {result.coordinate.lng.toFixed(6)}（非菇精確座標）</div> : <div className="mushroom-muted">觀測點：未取得（無法安排回看）</div>}
    <span className="mushroom-candidate-signal">{candidates.map(candidate => `圖示相似度 ${candidate.score == null ? '未取得' : formatScore(candidate.score)}`).slice(0, 2).join(' · ')}</span>
    <div className="mushroom-result-actions">
      {result.coordinate && onShowObservation && <button type="button" onClick={() => onShowObservation(result)}>在地圖查看觀測點（只移動畫面）</button>}
      {result.coordinate && onCopyCoordinate && <button type="button" onClick={() => onCopyCoordinate(result)}>複製座標</button>}
      {result.coordinate && onCopySummary && <button type="button" onClick={() => onCopySummary(result, priority)}>{copied ? '已複製候選摘要' : '複製候選摘要'}</button>}
      {result.record_id && onEvidence && <button type="button" onClick={() => onEvidence(result)} disabled={Boolean(evidenceUrl)}>查看候選觀測圖</button>}
    </div>
    <ObservationActions result={result} {...actions} />
    <details className="mushroom-candidate-details"><summary>為什麼只是疑似？</summary>
      <p className="mushroom-muted">候選會保留供回查；通知另需可信的完整名稱文字。局部物件與跨幀相符仍可能是地物，相似度分數不是命中機率。讀到「大火／大水晶／大水／大毒／大電蘑菇」文字後，才會列為已確認。</p>
      <strong>候選名稱：{mushroomCandidateName(result)}</strong>
      <div className="mushroom-pending-candidates">
        {candidates.map((candidate, index) => <div className="mushroom-pending-candidate" key={`${candidate.reason || candidate.label || candidate.type || 'candidate'}-${index}`}>
          <span>名稱／文字：{candidate.text || candidate.label || '未取得'}</span>
          <span>建議類型：{elementLabel(candidate.type)}</span>
          <span>圖示相似度：{formatScore(candidate.score)}</span>
          <span>OCR 信心值：{formatConfidence(candidate.ocrConfidence)}</span>
          {candidate.reason && <small>候選檢查：{candidate.reason}</small>}
        </div>)}
      </div>
    </details>
    {evidenceUrl ? <figure className="mushroom-candidate-evidence"><img src={evidenceUrl} alt="候選觀測畫面（非菇精確位置）" /><figcaption>本機觀測畫面；候選位置與菇的精確座標尚未驗證。</figcaption></figure> : <small className="mushroom-muted">{result.record_id ? '點「查看候選觀測圖」開啟已保存畫面。' : '候選圖尚未保存。'}</small>}
  </article>
}

function CandidateOverlay({ candidate, selected, index, onSelect }: {
  candidate: MushroomIconCandidate
  selected: boolean
  index: number
  onSelect: (index: number) => void
}) {
  const box = candidate.bbox
  return <button
    type="button"
    className={`mushroom-calibration-box ${candidate.type}${selected ? ' selected' : ''}`}
    style={{ left: `${box.x * 100}%`, top: `${box.y * 100}%`, width: `${box.width * 100}%`, height: `${box.height * 100}%` }}
    onClick={(event) => { event.stopPropagation(); onSelect(index) }}
    aria-label={`選擇${ELEMENTS[candidate.type] || candidate.type}候選 ${index + 1}`}
  >
    <span>{ELEMENTS[candidate.type] || candidate.type}候選 {index + 1}</span>
  </button>
}

export default function MushroomFinderPanel({
  active,
  devices,
  bookmarks = [],
  getMapBounds,
  onShowObservation,
  onOpenSavedRoutes,
  onNotify,
}: {
  active: boolean
  devices: { udid: string; name?: string }[]
  bookmarks?: { name: string; lat: number; lng: number }[]
  getMapBounds?: () => MushroomMapBounds | null
  onShowObservation?: (lat: number, lng: number) => void
  onOpenSavedRoutes?: () => void
  onNotify?: (message: string) => void
}) {
  const [status, setStatus] = useState<MushroomStatus | null>(null)
  const [history, setHistory] = useState<MushroomResult[]>([])
  const [checkpoint, setCheckpoint] = useState<MushroomCheckpoint | null>(null)
  const [cities, setCities] = useState('')
  const [boundsInput, setBoundsInput] = useState('')
  const [boundsNote, setBoundsNote] = useState('')
  const [cityNote, setCityNote] = useState('')
  const [maxPoints, setMaxPoints] = useState(100)
  const [minutes, setMinutes] = useState(30)
  const [searchMode, setSearchMode] = useState<MushroomSearchMode>('radar')
  const [target, setTarget] = useState('')
  const [runnerNotice, setRunnerNotice] = useState<string | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [gpsRisk, setGpsRisk] = useState(false)
  const [busy, setBusy] = useState(false)
  const [stopping, setStopping] = useState(false)
  const stopBusy = useRef(false)
  const [error, setError] = useState('')
  // Transport health is separate from an uncertain device command. A fresh
  // status clears a read failure, but must never replay/unlock an unknown POST.
  const [statusError, setStatusError] = useState('')
  const [originInput, setOriginInput] = useState('')
  const [confirmation, setConfirmation] = useState<{ udid: string; name: string; origin: { lat: number; lng: number } } | null>(null)
  const [quickStage, setQuickStage] = useState('')
  const [quickBusy, setQuickBusy] = useState(false)
  const [revisitJournal] = useState(() => new RevisitJournal(() => window.localStorage))
  const [mustCheckStatus, setMustCheckStatus] = useState(revisitJournal.blocked)
  const [resultActionBusy, setResultActionBusy] = useState(false)
  const [resultActionNotice, setResultActionNotice] = useState('')
  const resultActionGuard = useRef(false)
  const currentSelection = useRef({ target, devices })
  currentSelection.current = { target, devices }
  const quickController = useRef<AbortController | null>(null)
  const quickGuard = useRef(false)
  const seenHits = useRef<Set<string>>(new Set())
  const candidateNoticeGate = useRef(new CandidateNoticeGate())
  const statusHydrated = useRef(false)
  const notifyRef = useRef(onNotify)
  notifyRef.current = onNotify
  const [hitNotice, setHitNotice] = useState<MushroomResult | null>(null)
  const [candidateNotice, setCandidateNotice] = useState<MushroomResult | null>(null)
  const [notificationHint, setNotificationHint] = useState<string | null>(null)
  const [candidateNotificationHint, setCandidateNotificationHint] = useState<string | null>(null)
  const [nativeNotificationStatus, setNativeNotificationStatus] = useState<NativeNotificationStatus | null>(null)
  const [copied, setCopied] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [offline, setOffline] = useState<MushroomResult | null>(null)
  const [imageUrl, setImageUrl] = useState<string | null>(null)
  const [evidenceUrls, setEvidenceUrls] = useState<Record<string, string>>({})
  const evidenceUrlsRef = useRef<Record<string, string>>({})
  const [evidenceBusy, setEvidenceBusy] = useState<string | null>(null)
  const [calibrationPhase, setCalibrationPhase] = useState<CalibrationPhase>('idle')
  const calibrationPhaseRef = useRef<CalibrationPhase>('idle')
  const [calibrationBusy, setCalibrationBusy] = useState(false)
  const [calibrationFrameUrl, setCalibrationFrameUrl] = useState<string | null>(null)
  const calibrationFrameUrlRef = useRef<string | null>(null)
  const [calibrationSessionId, setCalibrationSessionId] = useState('')
  const calibrationSessionRef = useRef('')
  const [calibrationFrameHash, setCalibrationFrameHash] = useState('')
  const calibrationFrameHashRef = useRef('')
  const [candidateIndex, setCandidateIndex] = useState<number | null>(null)
  const [manualMark, setManualMark] = useState<{ x: number; y: number } | null>(null)
  const [returnMark, setReturnMark] = useState<{ x: number; y: number } | null>(null)
  const [calibrationPending, setCalibrationPending] = useState(false)
  const frameRequest = useRef(0)
  const generation = useRef(0)
  const mutationRevision = useRef(0)
  const mounted = useRef(true)

  const setCalibrationPhaseSafe = useCallback((phase: CalibrationPhase) => {
    calibrationPhaseRef.current = phase
    setCalibrationPhase(phase)
  }, [])

  const loadCalibrationFrame = useCallback(async (sessionId: string) => {
    const request = ++frameRequest.current
    try {
      const blob = await mushroomApi.frame(sessionId)
      if (request !== frameRequest.current || !mounted.current) return
      const nextUrl = URL.createObjectURL(blob)
      if (calibrationFrameUrlRef.current) URL.revokeObjectURL(calibrationFrameUrlRef.current)
      calibrationFrameUrlRef.current = nextUrl
      setCalibrationFrameUrl(nextUrl)
    } catch (exception) {
      if (request === frameRequest.current && mounted.current) setError(`校準畫面讀取失敗：${(exception as Error).message}`)
    }
  }, [])

  const applyStatus = useCallback((next: MushroomStatus) => {
    if (!mounted.current) return
    setStatus(next)
    for (const result of next.results || []) {
      const key = recordKey(result)
      // The first status response hydrates historical results; only a later
      // newly-seen hit is eligible to request a desktop notification.
      if (statusHydrated.current && !seenHits.current.has(key) && hitNoticeSessionActive(next) && qualifyHitNotice(result, next.session_id, next.device_udid, Date.now())) {
        setHitNotice(result)
        setNotificationHint(null)
        setNativeNotificationStatus('requested')
        const label = result.items.filter(item => isVerifiedHit(item)).map(item => item.label).join('、')
        const coordinate = result.coordinate ? ` · ${result.coordinate.lat.toFixed(6)}, ${result.coordinate.lng.toFixed(6)}` : ''
        const message = `找到 ${label}${coordinate}（觀測點）`
        notifyRef.current?.(message)
        const notifyMushroomHit = window.electronAPI?.notifyMushroomHit
        if (!notifyMushroomHit) {
          setNativeNotificationStatus('unconfirmed')
          setNotificationHint('桌面通知未確認，命中卡片仍保留。')
        } else {
          try {
            void notifyMushroomHit({ key, message }).then((delivery) => {
              if (!mounted.current) return
              if (delivery?.status === 'failed' || (!delivery?.status && delivery?.ok === false)) {
                setNativeNotificationStatus('failed')
                setNotificationHint('桌面通知失敗，命中卡片仍保留。')
              } else if (delivery?.status === 'unconfirmed' || !delivery?.status) {
                setNativeNotificationStatus('unconfirmed')
                // Old preload/main pairs may only return {ok:true}; that is an
                // accepted request, not proof that the native show event fired.
                setNotificationHint('桌面通知未確認，命中卡片仍保留。')
              } else {
                setNativeNotificationStatus(delivery.status)
              }
            }, () => {
              if (mounted.current) {
                setNativeNotificationStatus('failed')
                setNotificationHint('桌面通知失敗，命中卡片仍保留。')
              }
            })
          } catch {
            setNativeNotificationStatus('failed')
            setNotificationHint('桌面通知失敗，命中卡片仍保留。')
          }
        }
      }
      const candidateDecision = candidateNoticeGate.current.decide(result, next.session_id, statusHydrated.current, Date.now(), candidateNoticeSessionActive(next), next.device_udid)
      if (candidateDecision.notify) {
        setCandidateNotice(result)
        setCandidateNotificationHint(null)
        const coordinate = result.coordinate ? ` · ${result.city_name || '搜尋地點'} · ${result.coordinate.lat.toFixed(6)},${result.coordinate.lng.toFixed(6)}（觀測點）` : ''
        const message = `疑似：${candidateDecision.names.join("、")}${coordinate}`
        notifyRef.current?.(message)
        const notifyMushroomHit = window.electronAPI?.notifyMushroomHit
        if (!notifyMushroomHit || !result.record_id) {
          setCandidateNotificationHint('候選提示未確認，候選卡仍保留；不影響巡點。')
        } else {
          try {
            void notifyMushroomHit({ key: `candidate:${candidateDecision.key}`, message, kind: 'candidate' }).then((delivery) => {
              if (!mounted.current) return
              if (delivery?.reason === 'candidate_rate_limited') {
                setCandidateNotificationHint('較密集的通知已合併，卡片仍保留；巡點照常持續。')
              } else if (delivery?.status === 'failed' || (!delivery?.status && delivery?.ok === false)) {
                setCandidateNotificationHint('候選桌面提示失敗，候選卡仍保留；不影響巡點。')
              } else if (delivery?.status === 'unconfirmed' || !delivery?.status) {
                setCandidateNotificationHint('候選桌面提示未確認，候選卡仍保留；不影響巡點。')
              }
            }, () => {
              if (mounted.current) setCandidateNotificationHint('候選桌面提示失敗，候選卡仍保留；不影響巡點。')
            })
          } catch {
            setCandidateNotificationHint('候選桌面提示失敗，候選卡仍保留；不影響巡點。')
          }
        }
      }
      seenHits.current.add(key)
    }
    statusHydrated.current = true
    setHistory((previous) => withHistoryReviews(mergeRecords(previous, next.results || []), previous))
    if (typeof next.calibration_action_pending === 'boolean') setCalibrationPending(next.calibration_action_pending)
    const readiness = next.readiness
    // Older managed-controller responses keep the calibration session at the
    // status root; newer responses may also repeat it inside readiness.
    const readinessSession = readiness?.session_id || (next.state === 'calibrating' ? next.session_id || undefined : undefined)
    if (readinessSession) {
      calibrationSessionRef.current = readinessSession
      setCalibrationSessionId(readinessSession)
    }
    if (readiness?.frame_hash && readiness.frame_hash !== calibrationFrameHashRef.current) {
      calibrationFrameHashRef.current = readiness.frame_hash
      setCalibrationFrameHash(readiness.frame_hash)
      if (readinessSession) void loadCalibrationFrame(readinessSession)
    }
    if (next.state === 'calibrating' && calibrationPhaseRef.current === 'idle') setCalibrationPhaseSafe('candidate')
    if (next.state === 'calibrated') setCalibrationPhaseSafe('done')
    if (!next.running && next.state !== 'calibrated') {
      calibrationSessionRef.current = ''
      setCalibrationSessionId('')
      setCalibrationPhaseSafe('idle')
    }
  }, [loadCalibrationFrame, setCalibrationPhaseSafe])

  useEffect(() => { mounted.current = true; return () => { mounted.current = false; generation.current++; quickController.current?.abort() } }, [])
  // One connected phone may be preselected for convenience, never started on mount.
  // A disconnected selected phone is not silently replaced with another device.
  useEffect(() => {
    if (!target && devices.length === 1 && !status?.running && status?.state !== 'recovering') setTarget(devices[0].udid)
  }, [devices, target, status?.running, status?.state])
  useEffect(() => { setConfirmation(null) }, [target, originInput, minutes, maxPoints, searchMode])
  useEffect(() => {
    // Read-only reminder; a failed read just hides it.
    if (!target) { setRunnerNotice(null); return }
    const controller = new AbortController()
    mushroomApi.runnerProfile(target, controller.signal)
      .then(profile => { if (!controller.signal.aborted) setRunnerNotice(mushroomRunnerProfileNotice(profile)) })
      .catch(() => { if (!controller.signal.aborted) setRunnerNotice(null) })
    return () => controller.abort()
  }, [target])
  useEffect(() => {
    setConfirmed(false); setGpsRisk(false)
  }, [target, active, status?.plan?.plan_id, status?.session_id])
  useEffect(() => {
    if (!file) { setImageUrl(null); return }
    const url = URL.createObjectURL(file); setImageUrl(url)
    return () => URL.revokeObjectURL(url)
  }, [file])
  useEffect(() => () => {
    if (calibrationFrameUrlRef.current) URL.revokeObjectURL(calibrationFrameUrlRef.current)
    Object.values(evidenceUrlsRef.current).forEach((url) => URL.revokeObjectURL(url))
  }, [])
  useEffect(() => {
    if (!active && !status?.running && status?.state !== 'recovering') return
    const epoch = ++generation.current
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    let loadedHistory = false
    const poll = async () => {
      const revision = mutationRevision.current
      try {
        const result = await mushroomApi.status(AbortSignal.any([controller.signal, AbortSignal.timeout(4000)]))
        if (epoch === generation.current && revision === mutationRevision.current && mounted.current) {
          applyStatus(result)
          setStatusError('')
          if (!loadedHistory) {
            loadedHistory = true
            try {
              const saved = await mushroomApi.history(controller.signal)
              if (epoch === generation.current && revision === mutationRevision.current && mounted.current) {
                setHistory((previous) => mergeRecords(previous, saved.records || []))
                setCheckpoint(saved.checkpoint || null)
              }
            } catch { /* Older backends may not expose history yet. */ }
          }
        }
      } catch (e) {
        if (!controller.signal.aborted && epoch === generation.current && revision === mutationRevision.current) setStatusError(`狀態讀取失敗：${(e as Error).message}`)
      } finally { if (!controller.signal.aborted) timer = setTimeout(poll, 1800) }
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer); generation.current++ }
  }, [active, applyStatus, status?.running, status?.state])
  const run = async (operation: () => Promise<void>) => {
    setBusy(true); setError(''); mutationRevision.current++
    try { await operation() } catch (e) { if (mounted.current) setError((e as Error).message) }
    finally { mutationRevision.current++; if (mounted.current) setBusy(false) }
  }
  const update = (result: MushroomStatus) => applyStatus(result)
  // One-click fix for the most common start blocker. Only the explicitly
  // selected phone's saved walking route is discarded, and only after the
  // user confirms; nothing is resumed and no GPS is sent.
  const authorizeTarget = () => {
    if (!target) return
    const name = devices.find(device => device.udid === target)?.name || '這台手機'
    if (!window.confirm(`授權「${name}」使用找菇？之後可以在這台手機上自動跳點找菇。`)) return
    void run(async () => {
      await mushroomApi.authorizeDevice(target)
      setError('')
    })
  }
  const discardSavedRoute = () => {
    if (!target) return
    if (!window.confirm('要捨棄這台手機未完成的導航路線存檔嗎？捨棄後無法續跑那條路線。')) return
    void run(async () => {
      await discardRouteCheckpoint(target)
      setError('')
    })
  }
  const running = Boolean(status?.running)
  const recoveryWaiting = status?.state === 'recovering'
    || status?.reason === 'waiting_for_read_recovery'
    || status?.read_recovery_state === 'retrying'
  // A terminal scan can still retain the device lease while a cancelled
  // passive read or controller cleanup quiesces. Keep the start controls
  // fenced in that interval; the backend remains the source of truth and
  // exposes the explicit stop/status retry action.
  const ownershipPending = Boolean(status?.cleanup_pending || status?.lease_retained || status?.cleanup_reason)
  const sessionActive = running || recoveryWaiting || ownershipPending
  const needsAttention = status?.state === 'needs_attention'
  const verificationStopping = status?.controller_diagnostics?.controller_wait_reason === 'candidate_verification_timeout'
    || status?.controller_diagnostics?.controller_error === 'candidate_verification_timeout'
  const activelySearching = sessionActive && !needsAttention && !verificationStopping
  const plan = status?.plan
  const deviceExists = devices.some((device) => device.udid === target)
  const calibrated = Boolean(target && status?.capabilities?.calibrated_devices?.some((udid) => udid.toLowerCase() === target.toLowerCase()))
  const capabilities = status?.capabilities
  const managedControllerReady = Boolean(capabilities && (
    capabilities.managed_controller === true
    || (capabilities.managed_controller === undefined && capabilities.requires_existing_controller === false)
    || (capabilities.managed_controller === undefined && capabilities.requires_existing_controller === undefined)
  ))
  const radarReady = Boolean(capabilities?.phone_observation && capabilities?.offline_ocr
    && managedControllerReady
    && (capabilities.live_channel_available === true
      || (capabilities.live_channel_available === undefined && capabilities.live_traversal_enabled === true)))
  const gestureMode = searchMode === 'verified' || searchMode === 'label'
  const liveReady = gestureMode
    ? Boolean(calibrated && capabilities?.live_traversal_enabled)
    : radarReady
  const readinessLabel = mushroomReadinessLabel({
    status,
    recoveryWaiting,
    statusError: Boolean(statusError),
    mustCheckStatus,
    deviceExists,
    searchMode,
    calibrated,
    liveReady,
  })
  const records = useMemo(() => withHistoryReviews(mergeRecords(history, status?.results || []), history), [history, status?.results])
  const hitCounts = useMemo(() => ELEMENT_KEYS.reduce((counts, type) => {
    counts[type] = records.reduce((total, item) => total + (item.items || []).filter((entry) => isVerifiedHit(entry, type)).length, 0)
    return counts
  }, {} as Record<ElementType, number>), [records])
  const readiness = status?.readiness || null
  const calibrationCandidates = readiness?.candidates || []
  const userConfirmed = records.filter(isUserConfirmed)
  const userDismissed = records.filter(result => result.user_review?.source === 'user' && result.user_review.status === 'dismissed')
  const verifiedHits = records.filter(result => isMushroomHit(result) && !result.user_review)
  const pendingResults = records.filter(isMushroomPending)
  // Keep only real unknowns that still have a usable candidate binding.  A
  // stale map or device-binding failure remains in diagnostics/history, but
  // must not be presented as a location worth revisiting.
  const archivedResults = records.filter(result => archivedMushroomClues(result).length > 0)
  const reviewResults = records.filter(result => !result.user_review && mushroomReviewClues(result).length > 0)
  const candidateResults = pendingResults.filter((result) => !result.user_review && mushroomCandidatePriority(result) !== null)
  const worthRevisitResults = candidateResults.filter((result) => mushroomCandidatePriority(result) === 'worth_revisit')
  const lowerClueResults = candidateResults.filter((result) => mushroomCandidatePriority(result) === 'lower_clue')
  const currentSessionRecords = status?.session_id ? records.filter(result => result.session_id === status.session_id) : []
  const historicalRecordCount = Math.max(0, records.length - currentSessionRecords.length)
  const progressPercent = status?.duration_seconds && typeof status.elapsed_seconds === 'number'
    ? Math.max(0, Math.min(100, (status.elapsed_seconds / status.duration_seconds) * 100)) : 0
  const selectedDevice = devices.find(device => device.udid === target)
  const mainBlocked = revisitJournal.blocked ? '上次回訪定位尚未確認，請先核驗原手機的定位回覆。' : sessionActive ? (needsAttention ? '手機控制工作尚未確認結束，請確認目前狀態或停止搜尋。' : recoveryWaiting ? '搜尋正在等待控制器恢復，請勿重複啟動。' : '搜尋正在進行中。')
    : !status ? '正在確認連線，請稍候。' : !devices.length ? '請用 USB 連接手機，並開啟 Pikmin Bloom。'
    : !deviceExists ? '請選擇要用來搜尋的手機。' : !liveReady
      ? gestureMode ? `${mushroomSearchModeLabel(searchMode)}需要先完成這台手機的地圖／詳情校準。` : '快速找線索需要手機畫面、文字辨識與控制通道都已就緒。'
      : ''
  const requestQuickStart = () => {
    setError('')
    try {
      if (mainBlocked) throw new Error(mainBlocked)
      const origin = parseSearchOrigin(originInput)
      setConfirmation({ udid: target, name: selectedDevice?.name || target, origin })
    } catch (exception) { setError((exception as Error).message) }
  }
  const confirmQuickStart = async () => {
    if (!confirmation || quickGuard.current || revisitJournal.blocked || mustCheckStatus || statusError) return
    if (!devices.some(device => device.udid === confirmation.udid) || target !== confirmation.udid) {
      setError('所選手機已離線，請重新連接。'); setConfirmation(null); return
    }
    quickGuard.current = true; setQuickBusy(true); setBusy(true); setError(''); mutationRevision.current++
    const abort = new AbortController(); quickController.current = abort
    const chosen = confirmation; setConfirmation(null)
    let startDispatched = false
    let requestStage = 'status'
    try {
      const next = await quickStart({ api: mushroomApi, udid: chosen.udid, origin: chosen.origin,
        radiusKm: 10, maxPoints, minutes, searchMode, confirmed: true, signal: abort.signal,
        stillSelected: () => currentSelection.current.target === chosen.udid && currentSelection.current.devices.some(device => device.udid === chosen.udid),
        onStartDispatched: () => { startDispatched = true },
        onStage: (stage: string) => { requestStage = stage; if (mounted.current) setQuickStage(({
          status: '確認所選手機…', cities: '找附近城市…', 'cities-empty-use-origin': '附近沒有城市資料，先看起點',
          preview: '安排搜尋順序…', 'status-recheck': '確認手機可開始…', start: '啟動搜尋…',
        } as Record<string, string>)[stage] || '正在準備搜尋…') } })
      if (mounted.current) update(next)
    } catch (exception) {
      if (mounted.current) {
        const message = (exception as Error).message
        console.warn('[mushroom-start]', { stage: requestStage, startDispatched, reason: message })
        const needsStatusCheck = mushroomStartNeedsStatusCheck(exception, startDispatched)
        setMustCheckStatus(needsStatusCheck)
        if (startDispatched && !needsStatusCheck) {
          setError(message)
        } else if (needsStatusCheck) {
          setError('啟動請求已送出但尚未確認結果。請按「確認目前狀態」；不會重複啟動。')
        } else if (abort.signal.aborted) {
          setError('已取消準備，尚未啟動搜尋，可以重新開始。')
        } else if (requestStage === 'status' || requestStage === 'status-recheck') {
          setStatusError(`狀態讀取失敗：${message}`)
        } else {
          setError(`搜尋準備未完成，尚未啟動，可重新開始。${message}`)
        }
      }
    } finally {
      quickGuard.current = false; quickController.current = null; mutationRevision.current++
      if (mounted.current) { setQuickBusy(false); setBusy(false); setQuickStage('') }
    }
  }
  const checkStatus = () => run(async () => {
    try {
      const checked = await mushroomApi.status()
      update(checked)
      setStatusError('')
      const revisitPending = revisitJournal.unreadable || revisitRecoveryPending(checked, revisitJournal.pending)
      if (!revisitPending) revisitJournal.clear()
      setMustCheckStatus(revisitPending)
      if (revisitPending) setResultActionNotice('回到觀測點的定位仍未確認。請查看原本選定的手機；沒有重送定位。')
      else if (mustCheckStatus) setResultActionNotice('目前狀態已重新讀取，沒有重送定位；是否已到達仍請以手機地圖為準。')
      try {
        const saved = await mushroomApi.history()
        setHistory(previous => mergeRecords(previous, saved.records || []))
      } catch { setResultActionNotice('搜尋狀態已確認，但查找結果尚未同步；請稍後再試。') }
    } catch (exception) {
      setStatusError(`狀態讀取失敗：${(exception as Error).message}`)
    }
  })

  const reconcileRevisit = () => run(async () => {
    if (resultActionGuard.current || quickGuard.current || revisitJournal.unreadable) return
    const expected = revisitJournal.pending || pendingRevisitIdentity(status)
    if (!expected) throw new Error('revisit_ack_evidence_unverified')
    resultActionGuard.current = true
    try {
      if (!revisitJournal.pending) revisitJournal.begin(expected)
      const receipt = await reconcileRevisitReceipt(mushroomApi, expected)
      revisitJournal.clear()
      setMustCheckStatus(false)
      setResultActionNotice(receipt.state === 'acknowledged'
        ? '只讀核驗取得定位回覆，沒有重送。尚未確認遊戲已到達，請查看原手機。'
        : '已確認這次回訪請求未啟動定位；沒有重送，原手機位置仍請自行確認。')
      try { update(await mushroomApi.status()); setStatusError('') }
      catch { setStatusError('定位核驗已有結果，但目前狀態讀取失敗；沒有重送。') }
    } catch (exception) {
      setMustCheckStatus(true)
      throw exception
    } finally { resultActionGuard.current = false }
  })

  const markReview = async (result: MushroomResult, reviewStatus: ReviewStatus, element?: ElementType) => {
    if (!canReviewObservation(result) || resultActionGuard.current || quickGuard.current || busy) return
    resultActionGuard.current = true; setResultActionBusy(true); mutationRevision.current++
    setResultActionNotice('正在儲存查找結果…')
    try {
      const saved = await mushroomApi.review(result.record_id!, reviewStatus, element || null)
      if (mounted.current) {
        setHistory(previous => mergeRecords(previous, [saved]))
        setResultActionNotice(reviewStatus === 'confirmed' ? `已存為人工確認：大${ELEMENTS[element!]}蘑菇。原辨識紀錄仍保留。`
          : reviewStatus === 'dismissed' ? '已收進「已排除」；之後仍可恢復。' : '已恢復待確認。')
      }
    } catch {
      if (mounted.current) setResultActionNotice('未能確認儲存結果；請重新確認目前狀態後查看紀錄。沒有移動手機。')
    } finally {
      mutationRevision.current++; resultActionGuard.current = false
      if (mounted.current) setResultActionBusy(false)
    }
  }

  const jumpToObservation = async (result: MushroomResult) => {
    if (resultActionGuard.current || quickGuard.current || busy || mustCheckStatus || statusError || revisitJournal.blocked) return
    const blocked = revisitBlockReason(status, deviceExists)
    if (blocked) { setResultActionNotice(blocked); return }
    const chosen = target
    const chosenName = devices.find(device => device.udid === chosen)?.name || '所選手機'
    const crossDevice = result.device_udid && result.device_udid.toLowerCase() !== chosen.toLowerCase()
      ? '這筆觀測來自另一台手機；這次將移動目前選定的手機。' : ''
    if (!window.confirm(`${observationAgeNotice(result)}${crossDevice}將移動「${chosenName}」的 GPS 到 ${result.coordinate?.lat.toFixed(6)}, ${result.coordinate?.lng.toFixed(6)}。這是觀測點，不是蘑菇精確位置；定位模擬有帳號風險。是否繼續？`)) return
    const requestId = crypto.randomUUID()
    resultActionGuard.current = true; setResultActionBusy(true); setBusy(true); mutationRevision.current++
    let dispatched = false
    setResultActionNotice(`正在向「${chosenName}」送出觀測點定位…`)
    try {
      await revisitObservation({ api: mushroomApi, result, udid: chosen, requestId,
        stillSelected: () => currentSelection.current.target === chosen && currentSelection.current.devices.some(d => d.udid === chosen),
        onDispatch: () => { revisitJournal.begin({ request_id: requestId, record_id: result.record_id!, device_udid: chosen }); dispatched = true } })
      if (mounted.current) {
        revisitJournal.clear()
        showObservation(result)
        setResultActionNotice(`「${chosenName}」的定位指令已獲確認；尚未確認遊戲已到達。這是觀測點，不是菇精確位置。請查看原手機地圖；不會接著跳走或參戰。`)
      }
    } catch (exception) {
      if (mounted.current) {
        const unknown = revisitJournal.unreadable || mushroomStartNeedsStatusCheck(exception, dispatched)
        setMustCheckStatus(unknown)
        if (!unknown && revisitJournal.pending) {
          try { revisitJournal.clear() } catch {
            setMustCheckStatus(true); setResultActionNotice('回訪保護紀錄無法更新，請先確認目前狀態；不會重送。'); return
          }
        }
        setResultActionNotice(unknown ? `「${chosenName}」的定位可能已生效，但尚未確認；控制權仍受保護，沒有重送。請查看原手機並按「確認目前狀態」，不要重複瞬移。`
          : `這次回訪請求未啟動：${mushroomProblem((exception as Error).message)}`)
      }
    } finally {
      mutationRevision.current++; resultActionGuard.current = false
      if (mounted.current) { setResultActionBusy(false); setBusy(false) }
    }
  }
  const observationActions: ObservationActionProps = {
    onRevisit: result => void jumpToObservation(result), onReview: (result, reviewStatus, element) => void markReview(result, reviewStatus, element),
    actionBusy: busy || resultActionBusy,
    revisitBlocked: statusError || mustCheckStatus ? '請先確認目前狀態' : revisitBlockReason(status, deviceExists),
  }
  const copyCoordinate = async (result: MushroomResult) => {
    if (!result.coordinate) return
    const value = `${result.coordinate.lat.toFixed(6)}, ${result.coordinate.lng.toFixed(6)}`
    try { await navigator.clipboard.writeText(value); setCopied(recordKey(result)) }
    catch { setError('無法複製。可直接選取卡片上的座標。') }
  }

  const candidateCopyKey = (result: MushroomResult) => `${recordKey(result)}:candidate-summary`
  const copyCandidateSummary = async (result: MushroomResult, priority: MushroomCandidatePriority) => {
    if (!result.coordinate) return
    const coordinate = `${result.coordinate.lat.toFixed(6)}, ${result.coordinate.lng.toFixed(6)}`
    const value = `${mushroomCandidatePriorityLabel(priority)}｜候選名稱：${mushroomCandidateName(result)}｜${result.city_name || '搜尋地點'}｜${formatObservedAt(result.observed_at)}｜觀測點：${coordinate}（非菇精確座標）`
    try { await navigator.clipboard.writeText(value); setCopied(candidateCopyKey(result)) }
    catch { setError('無法複製。可直接選取卡片上的候選摘要。') }
  }

  const copySearchSummary = async () => {
    const ranked = [...userConfirmed, ...verifiedHits, ...worthRevisitResults, ...lowerClueResults]
    const lines = ranked.filter((result) => result.coordinate).map((result) => {
      const label = isUserConfirmed(result) ? '人工確認' : isMushroomHit(result) ? '已文字確認' : mushroomCandidatePriorityLabel(mushroomCandidatePriority(result)!)
      const name = isUserConfirmed(result) ? `大${ELEMENTS[result.user_review!.element!]}蘑菇` : isMushroomHit(result) ? result.items.filter((item) => isVerifiedHit(item)).map((item) => item.label).join('、') : mushroomCandidateName(result)
      return `${label}｜${name}｜${result.city_name || '搜尋地點'}｜${formatObservedAt(result.observed_at)}｜${result.coordinate!.lat.toFixed(6)}, ${result.coordinate!.lng.toFixed(6)}`
    })
    if (!lines.length) return
    try {
      await navigator.clipboard.writeText(`LocWarp 搜尋結果：以下皆為觀測點，非菇精確座標；疑似線索需自行確認。\n${lines.join('\n')}`)
      setCopied('search-summary')
    } catch { setError('無法複製。可直接選取卡片上的座標。') }
  }

  const preview = () => run(async () => {
    const result = await mushroomApi.preview(parseMushroomCities(cities), { max_cities: 100, max_points: maxPoints, points_per_city: 5, offset_meters: 250, max_duration_seconds: minutes * 60 })
    if (mounted.current) setStatus((previous) => previous ? { ...previous, plan: result, state: 'preview_ready', reason: 'plan_ready' } : previous)
    update(await mushroomApi.status())
  })
  const start = (dryRun: boolean) => run(async () => {
    if (quickGuard.current || busy || mustCheckStatus || statusError || revisitJournal.blocked)
      throw new Error('請先確認目前狀態，請勿重複啟動。')
    if (!plan) throw new Error('請先預覽計畫。')
    if (sessionActive) throw new Error('mushroom_busy')
    if (!dryRun && !liveReady) throw new Error(gestureMode
      ? '所選手機尚未完成地圖／詳情校準，暫不能啟動真機巡檢。'
      : '所選手機的畫面、文字辨識或控制通道尚未就緒，暫不能啟動雷達巡檢。')
    quickGuard.current = true
    try {
      let next: MushroomStatus
      try {
        next = await mushroomApi.start({ plan_id: plan.plan_id, udid: dryRun ? null : target, dry_run: dryRun, confirmed: true, acknowledge_gps_risk: !dryRun && gpsRisk, settle_seconds: 5, max_unknown_streak: 8, search_mode: searchMode })
      } catch (exception) {
        const needsStatusCheck = mushroomStartNeedsStatusCheck(exception, true)
        if (mounted.current) setMustCheckStatus(needsStatusCheck)
        if (needsStatusCheck) throw new Error('啟動請求已送出但尚未確認結果。請按「確認目前狀態」；不會重複啟動。')
        throw exception
      }
      // The POST succeeded. Applying its status is outside the rejection catch.
      if (mounted.current) update(next)
    } finally { quickGuard.current = false }
  })
  const control = (action: 'pause' | 'resume' | 'stop') => run(async () => {
    if (!status?.session_id) return
    update(await mushroomApi.control(action, status.session_id))
  })
  const stopOwned = async () => {
    if (!status?.session_id || stopBusy.current) return
    stopBusy.current = true; setStopping(true); setError(''); mutationRevision.current++
    try { update(await mushroomApi.control('stop', status.session_id)) }
    catch (e) { if (mounted.current) setError((e as Error).message) }
    finally { stopBusy.current = false; mutationRevision.current++; if (mounted.current) setStopping(false) }
  }
  const queryCitiesFromMap = () => run(async () => {
    const bounds = getMapBounds?.()
    if (!bounds) throw new Error('地圖尚未準備完成，請稍後再試。')
    setBoundsInput(`${bounds.south.toFixed(5)},${bounds.west.toFixed(5)},${bounds.north.toFixed(5)},${bounds.east.toFixed(5)}`)
    setBoundsNote(`目前地圖範圍：${bounds.south.toFixed(4)}, ${bounds.west.toFixed(4)} 至 ${bounds.north.toFixed(4)}, ${bounds.east.toFixed(4)}`)
    const result = await mushroomApi.cities(bounds)
    setCities(result.cities.map((city) => `${city.name.replace(/[,，\t\n]/g, ' ')},${city.lat},${city.lng}`).join('\n'))
    setCityNote(`找到 ${result.available_count} 個城市／聚落，載入前 ${result.cities.length} 個${result.cached ? '（快取）' : ''}。會優先建成區訊號較完整的城市；這只是 OSM 路線排序，菇密度仍未知。`)
  })
  const prepareDevice = () => run(async () => {
    if (!deviceExists || !target) throw new Error('請先選擇目前連線的單一手機。')
    if (!confirmed) throw new Error('請先確認只擷取所選手機畫面。')
    const next = await mushroomApi.prepare(target)
    setCalibrationPhaseSafe('candidate')
    update(next)
  })
  const restorePlan = () => run(async () => {
    const next = await mushroomApi.restorePlan()
    setCheckpoint(null)
    update(next)
  })
  const inspectCurrent = () => run(async () => {
    if (!deviceExists || !target || !confirmed) throw new Error('請選擇單一手機並完成擷取確認。')
    update(await mushroomApi.inspectPhone(target))
  })
  const calibrationError = (exception: unknown) => {
    if (!mounted.current) return
    const message = (exception as Error)?.message || String(exception)
    if (message === 'calibration_action_pending_check_status' || message === 'calibration_action_pending') {
      setCalibrationPending(true)
      setError('校準請求可能仍在後端執行；請重新讀取狀態確認，請勿重送。')
    } else if (mounted.current) setError(message)
  }
  const refreshCalibration = async () => {
    if (!calibrationSessionRef.current || calibrationPending) return
    setCalibrationBusy(true); setError(''); mutationRevision.current++
    try { update(await mushroomApi.calibrationRefresh(calibrationSessionRef.current)) }
    catch (e) { calibrationError(e) }
    finally { mutationRevision.current++; if (mounted.current) setCalibrationBusy(false) }
  }
  const probeCandidate = async () => {
    if (calibrationPending || !calibrationSessionRef.current || !calibrationFrameHashRef.current || candidateIndex == null) return
    setCalibrationBusy(true); setError(''); mutationRevision.current++
    try {
      const next = await mushroomApi.calibrationProbe({ session_id: calibrationSessionRef.current, frame_hash: calibrationFrameHashRef.current, candidate_index: candidateIndex, confirmed: true })
      setCalibrationPhaseSafe('details'); setReturnMark(null); update(next)
    } catch (e) { calibrationError(e) }
    finally { mutationRevision.current++; if (mounted.current) setCalibrationBusy(false) }
  }
  const calibrationImageClick = (event: MouseEvent<HTMLImageElement>) => {
    if (calibrationPhaseRef.current !== 'candidate' && calibrationPhaseRef.current !== 'details') return
    const bounds = event.currentTarget.getBoundingClientRect()
    const x = Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width))
    const y = Math.max(0, Math.min(1, (event.clientY - bounds.top) / bounds.height))
    if (calibrationPhaseRef.current === 'candidate') setManualMark({ x, y })
    else setReturnMark({ x, y })
  }
  const manualProbe = async () => {
    if (calibrationPending || !calibrationSessionRef.current || !calibrationFrameHashRef.current || !manualMark) return
    setCalibrationBusy(true); setError(''); mutationRevision.current++
    try {
      const next = await mushroomApi.calibrationManualProbe({ session_id: calibrationSessionRef.current, frame_hash: calibrationFrameHashRef.current, x: manualMark.x, y: manualMark.y, confirmed: true })
      setCalibrationPhaseSafe('details'); setReturnMark(null); update(next)
    } catch (e) { calibrationError(e) }
    finally { mutationRevision.current++; if (mounted.current) setCalibrationBusy(false) }
  }
  const confirmReturnButton = async () => {
    if (calibrationPending || !calibrationSessionRef.current || !calibrationFrameHashRef.current || !returnMark) return
    setCalibrationBusy(true); setError(''); mutationRevision.current++
    try {
      const next = await mushroomApi.calibrationReturn({ session_id: calibrationSessionRef.current, frame_hash: calibrationFrameHashRef.current, x: returnMark.x, y: returnMark.y, confirmed: true })
      setCalibrationPhaseSafe('done'); update(next)
    } catch (e) { calibrationError(e) }
    finally { mutationRevision.current++; if (mounted.current) setCalibrationBusy(false) }
  }
  const showEvidence = async (result: MushroomResult) => {
    if (!result.record_id || evidenceUrls[result.record_id] || evidenceBusy) return
    setEvidenceBusy(result.record_id); setError('')
    try {
      const blob = await mushroomApi.evidence(result.record_id)
      if (!mounted.current) return
      const url = URL.createObjectURL(blob)
      evidenceUrlsRef.current[result.record_id as string] = url
      setEvidenceUrls((previous) => ({ ...previous, [result.record_id as string]: url }))
    } catch (e) { if (mounted.current) setError(`證據讀取失敗：${(e as Error).message}`) }
    finally { if (mounted.current) setEvidenceBusy(null) }
  }
  const showObservation = (result: MushroomResult) => {
    if (result.coordinate && onShowObservation) onShowObservation(result.coordinate.lat, result.coordinate.lng)
  }
  const exportResults = () => {
    const blob = new Blob([JSON.stringify({ exported_at: new Date().toISOString(), mushroom_exact_coordinates_verified: false, status, history: records, offline }, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob), anchor = document.createElement('a')
    anchor.href = url; anchor.download = 'locwarp-mushroom-observations.json'; anchor.click(); setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  const liveStatus = (sessionActive || quickBusy || status?.state === 'needs_attention' || status?.state === 'completed' || status?.state === 'stopped') && <div className={`mushroom-live-status mushroom-live-status-${status?.state || 'starting'}`} role="status">
    <div className="mushroom-live-title"><span className={activelySearching && !recoveryWaiting ? 'mushroom-live-dot active' : 'mushroom-live-dot'} aria-hidden="true" /><strong>{quickBusy && !needsAttention ? quickStage || '正在準備搜尋…' : mushroomProgress(status)}</strong></div>
    {status?.state === 'needs_attention' && mushroomControllerDetail(status.controller_diagnostics) && <p className="mushroom-muted">{mushroomControllerDetail(status.controller_diagnostics)}</p>}
    {activelySearching && status?.current_point && <span>{scanPhaseLabel(status)} · {status.current_point.city_name}</span>}
    {!sessionActive && status?.current_point && mushroomPendingPointText(status.current_point_phase) && <span>最後嘗試點：{status.current_point.city_name} · {status.current_point.lat.toFixed(6)}, {status.current_point.lng.toFixed(6)}<br />{mushroomPendingPointText(status.current_point_phase)}</span>}
    {activelySearching && status?.planned_point_count != null && <span>觀測點 {status.visited_count || 0}/{status.planned_point_count} · 首輪完成 {status.planned_points_visited_count || 0} · 最近進度更新 {formatUpdateAge(status.last_progress_at ?? status.updated_at)}</span>}
    {activelySearching && recoveryWaiting && <span className="mushroom-recovery-note">{status?.read_recovery_until_scan_end ? '目前未新增有效觀測；讀到有效畫面才會繼續，等候時間不算成功搜尋。你也可以隨時停止。' : '正在等控制器恢復，最多 45 秒。'}</span>}
    {sessionActive && status?.stage_elapsed_seconds != null && <span>目前階段已持續 {formatDurationSeconds(status.stage_elapsed_seconds)}{status.stage_elapsed_seconds > 60 ? '；狀態仍未結束，可按「停止這次巡檢」' : ''}</span>}
    {status?.started_at && <div className="mushroom-live-metrics">
      <span><b>{formatDurationSeconds(status.elapsed_seconds)}</b>已搜尋</span>
      <span><b>{sessionActive ? formatDurationSeconds(status.remaining_seconds) : '—'}</b>{sessionActive ? '剩餘' : '已結束'}</span>
      <span><b>{status.valid_observation_count ?? status.visited_count}</b>有效觀測</span>
      <span><b>{status.cities_visited_count || 0}/{status.plan?.cities.length || 0}</b>城市</span>
    </div>}
    {status?.started_at && status.duration_seconds && <div className="mushroom-time-progress" aria-label={`搜尋時間進度 ${Math.round(progressPercent)}%`}><span style={{ width: `${progressPercent}%` }} /></div>}
    {status?.started_at && <span>本次摘要：{mushroomSearchModeLabel(status.search_mode || searchMode)} · 觀測點 {status.visited_count} · 文字確認 {status.found_count} · 元素候選觀測 {status.candidate_count || 0} · 待人工回看 {status.review_observation_count || 0} · 未確認 {status.unknown_count}{status.search_mode === 'label' ? ` · 標註 ${status.label_record_count || 0} 筆` : ''}</span>}
    {(sessionActive || status?.started_at != null) && <span className="mushroom-last-observation">距上次有效觀測：{formatUpdateAge(status?.last_observation_at, '尚無有效觀測')}</span>}
    {status?.read_recovery_state === 'retrying' && <span className="mushroom-recovery-note">畫面讀取未通過，正在原地重新讀取（第 {status.read_recovery_attempt || 1} 次）；不會重送定位或點擊。{mushroomWaitHint(status.last_recovery_reason) || ''}</span>}
    {status?.read_recovery_state === 'recovered' && <span className="mushroom-recovery-note">讀取已恢復；剛才只重試讀取，沒有重送定位或點擊。</span>}
    {status?.read_recovery_state === 'failed' && <span className="mushroom-recovery-note">{status.cleanup_reason ? '控制助手尚未完成清理，請確認目前狀態。' : '這輪已停止，已取得的結果仍保留。'}</span>}
    {(status?.read_recovery_count || 0) > 0 && <span className="mushroom-recovery-note">曾進入讀取恢復流程 {status!.read_recovery_count} 次，沒有因此重送定位。</span>}
    {!status?.dry_run && status?.session_id && <span className="mushroom-muted">診斷編號：{status.session_id.slice(0, 12)}{status.diagnostic_error ? ' · 本機診斷寫入失敗，請檢查磁碟空間。' : ' · 進度與故障紀錄儲存在本機。'}</span>}
    {status?.dry_run && status.session_id && <span>這是模擬，不是手機搜尋結果。</span>}
    {quickBusy && <button type="button" onClick={() => quickController.current?.abort()}>取消準備</button>}
  </div>

  return <section className="mushroom-panel" aria-label="找大菇">
    <div className="mushroom-heading"><div><span className="mushroom-eyebrow">城市跳點搜尋</span><h2>找五大元素菇</h2></div><span className={`mushroom-beta ${readinessLabel === '可開始' || readinessLabel === '搜尋中' ? 'ready' : ''}`}>{readinessLabel}</span></div>
    <p className="mushroom-intro">給一個起點，我會自動巡附近城市。<br />{searchMode === 'radar'
      ? '疑似元素菇會提示你，並留下截圖與觀測座標。'
      : '文字確認的大火、大水晶、大水、大毒或大電會通知你。'}</p>
    <p className="mushroom-release-note">先查 OSM 建成區與周邊；不重複跳點、不參戰。</p>

    {liveStatus}
    {error && <div role="alert" className="mushroom-error">{mushroomProblem(error)}</div>}
    {(mushroomNeedsRouteReview(error) || (status?.state === 'needs_attention' && mushroomNeedsRouteReview(status.reason))) && onOpenSavedRoutes && <button type="button" onClick={onOpenSavedRoutes}>前往連線檢查儲存路線</button>}
    {(mushroomNeedsRouteReview(error) || (status?.state === 'needs_attention' && mushroomNeedsRouteReview(status.reason))) && target && <button type="button" disabled={busy} onClick={discardSavedRoute}>捨棄這台手機的舊路線存檔</button>}
    {(mushroomNeedsDeviceAuthorization(error) || (status?.state === 'needs_attention' && mushroomNeedsDeviceAuthorization(status.failure_reason || status.reason))) && target && <button type="button" disabled={busy} onClick={authorizeTarget}>授權這台手機找菇</button>}
    {statusError && <div className="mushroom-live-status" role="status">暫時讀不到搜尋狀態，正在自動重新確認；這不代表後端已停止，也不會重送定位或點擊。讀取恢復後會自動解除連線鎖定。</div>}
    {(revisitJournal.blocked || revisitRecoveryPending(status)) && !revisitJournal.unreadable && (revisitJournal.pending || pendingRevisitIdentity(status)) && <button type="button" disabled={busy || resultActionBusy} onClick={reconcileRevisit}>核驗定位回覆（不重送）</button>}
    {(error || statusError || mustCheckStatus || status?.state === 'needs_attention') && <button type="button" disabled={busy} onClick={checkStatus}>確認目前狀態</button>}
    {status?.session_id && sessionActive && <div className="mushroom-row mushroom-controls">
      {status.state === 'paused' ? <button type="button" disabled={busy || recoveryWaiting} onClick={() => control('resume')}>繼續找</button>
        : <button type="button" disabled={busy || recoveryWaiting || verificationStopping || ['starting', 'calibrating', 'stopping', 'pausing', 'recovering', 'needs_attention'].includes(status.state)} onClick={() => control('pause')}>暫停</button>}
      <button className="mushroom-stop" disabled={stopping} onClick={stopOwned}>{stopping ? '正在停止…' : '停止搜尋'}</button>
    </div>}

    <div className="mushroom-start-card" hidden={sessionActive}>
      <label htmlFor="mushroom-origin">從哪裡開始？</label>
      <input id="mushroom-origin" type="text" value={originInput} disabled={sessionActive || busy} placeholder="貼上座標，例如 45.3869, 11.3873" onChange={event => setOriginInput(event.target.value)} />
      <button className="mushroom-text-button" type="button" disabled={sessionActive || busy || !getMapBounds} onClick={() => {
        const bounds = getMapBounds?.()
        if (!bounds) { setError('地圖還沒準備好，請稍後再試。'); return }
        setOriginInput(`${((bounds.south + bounds.north) / 2).toFixed(6)}, ${((bounds.west + bounds.east) / 2).toFixed(6)}`)
      }}>使用目前地圖中心</button>
      <label htmlFor="mushroom-device">搜尋手機</label>
      <select id="mushroom-device" value={target} disabled={sessionActive || busy} onChange={event => { setTarget(event.target.value); setError('') }}>
        <option value="">{devices.length ? '選擇一台手機' : '尚未連接手機'}</option>
        {devices.map(device => <option key={device.udid} value={device.udid}>{device.name || device.udid}</option>)}
      </select>
      <fieldset className="mushroom-duration-choice" disabled={sessionActive || busy}>
        <legend>搜尋時間</legend>
        <div className="mushroom-duration-options">
          {[10, 30, 60].map((value) => <button key={value} type="button" className={minutes === value ? 'selected' : ''} aria-pressed={minutes === value} onClick={() => setMinutes(value)}>{value} 分鐘</button>)}
        </div>
      </fieldset>
      <details className="mushroom-mode-selection">
      <summary>搜尋方式：{mushroomSearchModeLabel(searchMode)}{searchMode === 'radar' ? '（建議）' : ''}</summary>
      <fieldset className="mushroom-search-mode" disabled={sessionActive || busy}>
        <legend>搜尋方式</legend>
        <div className="mushroom-search-mode-options" role="radiogroup" aria-label="搜尋方式">
          {SEARCH_MODES.map((mode) => <label key={mode} className={searchMode === mode ? 'selected' : ''}>
            <input type="radio" name="mushroom-search-mode" value={mode} checked={searchMode === mode} onChange={() => setSearchMode(mode)} />
            <span><strong>{mode === 'radar' ? '快速找線索（建議）' : mode === 'verified' ? '自動讀文字' : '收集標註'}</strong><small>{mushroomSearchModeDescription(mode)}</small></span>
          </label>)}
        </div>
      </fieldset>
      </details>
      <p className="mushroom-setup-hint">手機保持解鎖，遊戲停在鳥瞰地圖。</p>
      {runnerNotice && !sessionActive && <p className="mushroom-inline-help mushroom-recovery-note">{runnerNotice}</p>}
      {mainBlocked && <p className="mushroom-inline-help">{mainBlocked}</p>}
      {!confirmation && !sessionActive && !quickBusy && <button className="mushroom-primary" type="button" disabled={busy || Boolean(mainBlocked) || Boolean(statusError) || mustCheckStatus} onClick={requestQuickStart}>開始找菇</button>}
      <p className="mushroom-defaults">附近 10 公里城市 · 城市中心與周邊持續輪巡 {minutes} 分鐘 · 不參戰</p>
      {confirmation && <div className="mushroom-confirmation" role="group" aria-label="確認開始搜尋">
        <strong>準備搜尋 {minutes} 分鐘</strong>
        <p>{confirmation.name} · 起點 {confirmation.origin.lat.toFixed(6)}, {confirmation.origin.lng.toFixed(6)} · {mushroomSearchModeLabel(searchMode)}</p>
        <p className="mushroom-mode-confirmation">{mushroomSearchModeDescription(searchMode)}</p>
        <ul><li>自動巡附近城市與周邊</li><li>找到或疑似會留下觀測點；符合文字證據條件才通知</li><li>不參戰、不購買；可隨時停止</li></ul>
        <details><summary>定位風險與停止後狀態</summary><p>搜尋會自動改變這台手機的 GPS 並讀取遊戲畫面，定位模擬與自動化可能有帳號風險。停止後會留在最後一個觀測點，不自動還原 GPS。</p></details>
        <div className="mushroom-row"><button className="mushroom-primary" type="button" onClick={() => void confirmQuickStart()}>開始搜尋 {minutes} 分鐘</button><button type="button" onClick={() => setConfirmation(null)}>取消</button></div>
      </div>}
    </div>

    {hitNotice && <div role="alert" className="mushroom-hit-notice"><strong>找到目標蘑菇！</strong><span>{hitNotice.items.filter(item => isVerifiedHit(item)).map(item => `${item.label}（OCR 信心值 ${formatConfidence(item.confidence)}，非準確率）`).join('、')}</span>{notificationHint && <small role="status">{notificationHint}</small>}<button type="button" onClick={() => setHitNotice(null)}>知道了</button></div>}
    {candidateNotice && <div role="status" className="mushroom-candidate-notice"><strong>有可回看的菇線索</strong><span>{candidateDisplayTitle(candidateNotice)} · {candidateNotice.city_name || '搜尋地點'}{candidateNotice.coordinate ? ` · ${candidateNotice.coordinate.lat.toFixed(6)},${candidateNotice.coordinate.lng.toFixed(6)}（觀測點）` : ''}</span><small>這只是雷達候選，不是已確認命中；提示只供回看，巡點仍持續。</small>{candidateNotificationHint && <small role="status">{candidateNotificationHint}</small>}<button type="button" onClick={() => setCandidateNotice(null)}>知道了</button></div>}
    <div className="mushroom-results-heading"><h3>找到與疑似</h3><span>本次觀測 {currentSessionRecords.length} · 歷史觀測 {historicalRecordCount}</span></div>
    <p className="mushroom-muted">最新結果排最上面；文字確認、疑似線索與你人工確認的結果會分開顯示。普通菇與沒有線索的畫面不會塞進這裡。</p>
    {(userConfirmed.length > 0 || verifiedHits.length > 0 || candidateResults.length > 0 || userDismissed.length > 0) && <>
      <p className="mushroom-muted">「瞬移到觀測點」會改變 {selectedDevice?.name || '上方選定手機'} 的 GPS，有遊戲帳號風險；只回到當時看到菇的附近，不保證菇仍在，也不會參戰。</p>
      {observationActions.revisitBlocked && <p className="mushroom-muted">{observationActions.revisitBlocked}。查找結果仍可標記。</p>}
      {(userConfirmed.length > 0 || verifiedHits.length > 0 || candidateResults.length > 0) && <button type="button" onClick={() => void copySearchSummary()}>{copied === 'search-summary' ? '已複製全部結果' : '複製全部結果與座標'}</button>}
    </>}
    {resultActionNotice && <div className="mushroom-live-status" role="status">{resultActionNotice}</div>}
    <div className="mushroom-result-groups">
      {userConfirmed.length > 0 && <details open className="mushroom-result-group mushroom-result-group-confirmed">
        <summary>你已確認的菇（{userConfirmed.length}）</summary>
        <p className="mushroom-muted">依你的實際查找回報保留；與程式文字確認分開記錄，座標仍是觀測點。</p>
        {userConfirmed.map(result => <article key={recordKey(result)} className="mushroom-found-card">
          <strong>大{ELEMENTS[result.user_review!.element!]}蘑菇 · 人工確認 <small className="mushroom-history-badge">{recordScopeLabel(result, status?.session_id)}</small></strong>
          <span>{result.city_name || '搜尋地點'} · 觀測於 {formatObservedAt(result.observed_at)}</span>
          <small>人工確認於 {formatObservedAt(result.user_review!.reviewed_at)}</small>
          <code>觀測點：{result.coordinate!.lat.toFixed(6)}, {result.coordinate!.lng.toFixed(6)}</code>
          <ObservationActions result={result} {...observationActions} />
          <div className="mushroom-row"><button type="button" onClick={() => void copyCoordinate(result)}>複製座標</button><button type="button" onClick={() => showObservation(result)}>在地圖看</button><button type="button" onClick={() => void showEvidence(result)}>查看原觀測圖</button></div>
          {result.record_id && evidenceUrls[result.record_id] && <img className="mushroom-evidence" src={evidenceUrls[result.record_id]} alt="人工確認所對應的原始觀測圖" />}
        </article>)}
      </details>}
      {verifiedHits.length > 0 && <details open className="mushroom-result-group mushroom-result-group-confirmed">
        <summary>已文字確認（{verifiedHits.length}）</summary>
        <p className="mushroom-muted">這些觀測符合通知門檻；座標仍是當時的觀測點，不是菇的精確座標。</p>
        {verifiedHits.map((result, index) => <article key={recordKey(result, index)} className="mushroom-found-card">
          <strong>{result.items.filter(item => isVerifiedHit(item)).map(item => item.label).join('、')} <small className="mushroom-history-badge">{recordScopeLabel(result, status?.session_id)}</small></strong>
          <span>{result.city_name || '搜尋地點'} · 觀測於 {formatObservedAt(result.observed_at)}</span>
          {result.items.filter(item => isVerifiedHit(item)).map((item, itemIndex) => <small key={`${item.label}-${itemIndex}`}>{item.label} · OCR 信心值 {formatConfidence(item.confidence)}（非準確率）</small>)}
          {result.coordinate ? <><code>觀測點：{result.coordinate.lat.toFixed(6)}, {result.coordinate.lng.toFixed(6)}</code><small>發現時的觀測點，不是菇的精確座標</small><div className="mushroom-row"><button type="button" onClick={() => void copyCoordinate(result)}>{copied === recordKey(result) ? '已複製' : '複製座標'}</button><button type="button" onClick={() => showObservation(result)}>在地圖看</button></div></> : <small>觀測點：未取得</small>}
          <ObservationActions result={result} {...observationActions} />
          {result.record_id && <button type="button" disabled={evidenceBusy === result.record_id} onClick={() => void showEvidence(result)}>查看原觀測圖</button>}
          {result.record_id && evidenceUrls[result.record_id] && <img className="mushroom-evidence" src={evidenceUrls[result.record_id]} alt="文字確認所對應的原始觀測圖" />}
        </article>)}
      </details>}
      {worthRevisitResults.length > 0 && <details open className="mushroom-result-group mushroom-result-group-worth">
        <summary>疑似值得回看（{worthRevisitResults.length}）</summary>
        <p className="mushroom-muted">有元素候選或名稱線索，但尚未完成確認；圖示相似度與 OCR 信心值不是準確率，也不會觸發已確認通知。</p>
        {worthRevisitResults.map((result, index) => <PendingResult key={recordKey(result, index)} result={result} priority="worth_revisit" actions={observationActions} currentSessionId={status?.session_id} onShowObservation={showObservation} onCopyCoordinate={copyCoordinate} onCopySummary={copyCandidateSummary} copied={copied === candidateCopyKey(result)} onEvidence={showEvidence} evidenceUrl={result.record_id ? evidenceUrls[result.record_id] : undefined} />)}
      </details>}
      {lowerClueResults.length > 0 && <details open className="mushroom-result-group mushroom-result-group-lower">
        <summary>較低線索（{lowerClueResults.length}）</summary>
        <p className="mushroom-muted">可能是低信心或未完成檢查的觀測，保留給你回看；一般菇不會被當成五大元素菇通知。</p>
        {lowerClueResults.map((result, index) => <PendingResult key={recordKey(result, index)} result={result} priority="lower_clue" actions={observationActions} currentSessionId={status?.session_id} onShowObservation={showObservation} onCopyCoordinate={copyCoordinate} onCopySummary={copyCandidateSummary} copied={copied === candidateCopyKey(result)} onEvidence={showEvidence} evidenceUrl={result.record_id ? evidenceUrls[result.record_id] : undefined} />)}
      </details>}
    </div>
    {reviewResults.length > 0 && <details open className="mushroom-result-group mushroom-review-group">
      <summary>菇形物件待人工回看（{reviewResults.length} 個觀測）</summary>
      <p className="mushroom-muted">兩張新畫面相符的標記下物件，尚未確認是不是目標菇、元素或大型；可能包含普通菇。不算命中、不作已確認通知，也不會自動點擊。</p>
      {reviewResults.map(result => <article className="mushroom-pending-card" key={recordKey(result)}>
        <strong>{result.city_name || '觀測點'} · {recordScopeLabel(result, status?.session_id)}</strong>
        <span>{formatObservedAt(result.observed_at)} · {mushroomReviewClues(result).length} 個待核對物件{mushroomReviewClues(result).some(clue => clue.edge_clipped) ? ' · 含畫面邊緣不完整物件' : ''}</span>
        <small>框選位置只供看圖，不是安全點擊位置；觀測座標不是菇的精確座標。</small>
        <div className="mushroom-result-actions">
          {result.record_id && <button type="button" onClick={() => void showEvidence(result)}>查看框選觀測圖</button>}
          {result.coordinate && <button type="button" onClick={() => showObservation(result)}>在地圖查看觀測點（只移動畫面）</button>}
          {result.coordinate && <button type="button" onClick={() => copyCoordinate(result)}>複製座標</button>}
        </div>
        <ObservationActions result={result} {...observationActions} />
        {result.record_id && evidenceUrls[result.record_id] && <div className="mushroom-review-image">
          <img src={evidenceUrls[result.record_id]} alt="待人工核對物件的原始觀測圖" />
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
            {mushroomReviewClues(result).map((clue, index) => <rect key={index} x={clue.bbox.x * 100} y={clue.bbox.y * 100} width={clue.bbox.width * 100} height={clue.bbox.height * 100} />)}
          </svg>
        </div>}
      </article>)}
    </details>}
    {archivedResults.length > 0 && <details className="mushroom-result-group">
      <summary>背景疑慮／未定位線索（供回查，{archivedResults.length} 個觀測）</summary>
      <p className="mushroom-muted">未定位／背景疑慮，保留供檢查；不代表已確認不是蘑菇，也不作通知或自動點擊。</p>
      {archivedResults.map(result => <article className="mushroom-pending-card" key={recordKey(result)}>
        <strong>{result.city_name || '觀測點'} · {formatObservedAt(result.observed_at)}</strong>
        <ul>{archivedMushroomClues(result).map((clue, index) => <li key={index}>{clue.reason} · 匹配分數 {formatScore(clue.score)}{clue.bbox && <small> · 畫面框 {JSON.stringify(clue.bbox)}</small>}</li>)}</ul>
        {result.record_id && <button type="button" onClick={() => void showEvidence(result)}>查看原始觀測圖</button>}
        {result.record_id && evidenceUrls[result.record_id] && <img src={evidenceUrls[result.record_id]} alt="未定位線索的原始觀測畫面" />}
      </article>)}
    </details>}
    {userDismissed.length > 0 && <details className="mushroom-dismissed"><summary>已從結果移除（{userDismissed.length}，證據仍保留）</summary>
      {userDismissed.map(result => <article key={recordKey(result)} className="mushroom-pending-card"><strong>{result.city_name || '觀測點'} · {recordScopeLabel(result, status?.session_id)}</strong><span>觀測於 {formatObservedAt(result.observed_at)}；原始觀測與圖片沒有刪除。</span><ObservationActions result={result} {...observationActions} /></article>)}
    </details>}
    {!userConfirmed.length && !verifiedHits.length && !candidateResults.length && !reviewResults.length && <div className="mushroom-empty"><span aria-hidden="true">⌖</span><strong>{verificationStopping ? '文字確認逾時，正在等待停止' : needsAttention ? '這次搜尋需要確認狀態' : activelySearching ? (recoveryWaiting ? '正在等控制器恢復，結果不會遺失' : '正在找，結果會出現在這裡') : '目前還沒有可回看的結果'}</strong><p>文字確認、元素候選與待人工回看的物件會分開顯示。尚未辨識到不代表附近没有菇；沒有線索的 unknown 不會冒充疑似菇。</p></div>}

    <details className="mushroom-advanced">
      <summary>進階設定與診斷</summary>
      <p className="mushroom-muted">一般搜尋不需要調整這裡。以下保留手動城市、校準與除錯工具。</p>
      <div className="mushroom-status">{STATES[status?.state || 'idle']}<small>{status?.reason}</small>{error && <small>{error}</small>}{statusError && <small>{statusError}</small>}{nativeNotificationStatus && <small>最近桌面通知：{nativeNotificationStatus}</small>}</div>
      <div className="mushroom-notice">圖示辨識使用你提供的五張參考圖，不代表已驗證通用準確率。候選不是菇的精確座標；不自動參戰或消耗資源。</div>
      <div className="mushroom-hit-grid" aria-label="五類歷史觀測命中數">{ELEMENT_KEYS.map(type => <span key={type}><strong>{hitCounts[type]}</strong>{ELEMENTS[type]}菇</span>)}</div>
    <details>
      <summary>1 · 目前地圖範圍與城市候選</summary>
    <p>只查目前地圖視窗的城市／住宅聚落初探點；這是搜尋優先順序，不是已證實有菇，也不是整區逐格掃描。</p>
      {checkpoint && <div className="mushroom-checkpoint">
        <strong>發現上次未完成的巡檢計畫</strong>
        <span>已走 {checkpoint.visited_point_ids?.length || 0} 點；載入只會恢復預覽，不會啟動、不改 GPS。</span>
        {checkpoint.current_point && mushroomPendingPointText(checkpoint.current_point_phase) && <span>上次最後嘗試點：{checkpoint.current_point.city_name} · {checkpoint.current_point.lat.toFixed(6)}, {checkpoint.current_point.lng.toFixed(6)}<br />{mushroomPendingPointText(checkpoint.current_point_phase)}</span>}
        <button type="button" disabled={busy || sessionActive} onClick={restorePlan}>載入上次計畫</button>
      </div>}
      {boundsNote && <p className="mushroom-muted">{boundsNote}</p>}
      <button type="button" disabled={sessionActive || busy || !getMapBounds} onClick={queryCitiesFromMap}>依目前地圖範圍找城市（只填表、不跳點）</button>
      <label>手動範圍：南緯度,西經度,北緯度,東經度<input type="text" value={boundsInput} disabled={sessionActive || busy} placeholder="例如：45.3,11.3,45.5,11.5" onChange={(event) => setBoundsInput(event.target.value)} /></label>
      <button type="button" disabled={sessionActive || busy || !boundsInput.trim()} onClick={() => run(async () => {
        const fields = boundsInput.split(/[,，]/).map((value) => value.trim())
        if (fields.length !== 4 || fields.some((value) => !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(value))) throw new Error('範圍格式：南,西,北,東；請使用數字座標。')
        const result = await mushroomApi.cities(fields.map(Number))
        setCities(result.cities.map((city) => `${city.name.replace(/[,，\t\n]/g, ' ')},${city.lat},${city.lng}`).join('\n'))
        setCityNote(`找到 ${result.available_count} 個城市／聚落，載入前 ${result.cities.length} 個${result.cached ? '（快取）' : ''}。會優先建成區訊號較完整的城市；這只是 OSM 路線排序，菇密度仍未知。`)
      })}>用手動範圍找城市</button>
      {cityNote && <p className="mushroom-muted">{cityNote} © OpenStreetMap contributors · ODbL</p>}
      <label>每行：名稱,緯度,經度<textarea rows={5} value={cities} disabled={sessionActive || busy} placeholder={'Lonigo,45.3869,11.3873\n第二個城市,緯度,經度'} onChange={(event) => setCities(event.target.value)} /></label>
      <button type="button" disabled={sessionActive || busy || !bookmarks.length} onClick={() => setCities(bookmarks.slice(0, 100).map((item) => `${item.name.replace(/[,，\t\n]/g, ' ')},${item.lat},${item.lng}`).join('\n'))}>載入已儲存地點（只填表、不定位）</button>
      <div className="mushroom-row"><label>最多觀測點<input type="number" min={1} max={100} value={maxPoints} disabled={sessionActive || busy} onChange={(event) => setMaxPoints(Number(event.target.value))} /></label><label>總時間上限（分鐘）<input type="number" min={1} max={60} value={minutes} disabled={sessionActive || busy} onChange={(event) => setMinutes(Number(event.target.value))} /></label></div>
      <div className="mushroom-row"><button type="button" disabled={sessionActive || busy} onClick={preview}>預覽計畫</button></div>
      {plan && <div><p>{plan.cities.length} 個城市 · {plan.points.length} 個首輪觀測點 · {plan.limits.max_duration_seconds} 秒。首輪走完會在時間內繼續走新的複查座標，不重複 GPS 點。</p><ol className="mushroom-plan">{plan.points.map((point) => <li key={point.id}>{point.city_name} · {point.kind === 'seed' ? '城市中心' : '城市周邊'} · {point.lat.toFixed(5)}, {point.lng.toFixed(5)}</li>)}</ol>{plan.warnings.map((warning, index) => <p key={index} className="mushroom-muted">{warning}</p>)}</div>}
      <p className="mushroom-muted">模擬使用固定文字資料，只驗證流程；不表示城市真的有大菇，也不會用來學習密度。</p>
    </details>

    <details>
      <summary>2 · 選定手機與校準狀態</summary>
      <label>指定手機<select value={target} disabled={sessionActive || busy} onChange={(event) => setTarget(event.target.value)}><option value="">請選擇，不會自動跟隨主裝置</option>{devices.map((device) => <option key={device.udid} value={device.udid}>{device.name || device.udid}</option>)}</select></label>
      <p>只會使用你選定的單一手機。準備與校準不改 GPS；需手機已連線、遊戲畫面與既有控制通道可用。</p>
      <label className="mushroom-check"><input type="checkbox" checked={confirmed} disabled={sessionActive || busy} onChange={(event) => setConfirmed(event.target.checked)} />我授權擷取所選手機的遊戲畫面</label>
      <div className="mushroom-row"><button type="button" disabled={busy || sessionActive || !deviceExists || !confirmed} onClick={prepareDevice}>準備所選手機（不改 GPS）</button><button type="button" disabled={busy || sessionActive || !deviceExists || !confirmed} onClick={inspectCurrent}>只辨識目前位置</button></div>
      <p className="mushroom-muted">準備狀態：{readiness?.state || '尚未準備'} · 畫面擷取：{readiness?.frame_hash ? '已取得本次畫面' : status?.capture?.available ? (status.capture.mode || '可用') : (status?.capture?.reason || '未確認')} · 校準：{calibrated ? '此手機已完成' : '尚未完成'}</p>
      {status?.running && status.controller_diagnostics?.controller_stage && <p className="mushroom-muted">控制助手：{status.controller_diagnostics.controller_wait_reason === 'waiting_for_game_foreground' ? '請把 Pikmin Bloom 切到前景地圖' : status.controller_diagnostics.controller_wait_reason === 'waiting_for_device_unlock' ? '請解鎖所選手機' : status.controller_diagnostics.controller_stage}</p>}
      <p className="mushroom-muted">{liveReady ? (searchMode === 'radar' ? '雷達模式可供你明確啟動巡檢；持續巡點、不點候選，本功能仍不會自動參戰或消耗資源。' : `${mushroomSearchModeLabel(searchMode)}模式可供你明確啟動巡檢；本功能仍不會自動參戰或消耗資源。`) : gestureMode ? `${mushroomSearchModeLabel(searchMode)}需要先完成此手機的地圖／詳情校準。` : '快速找線索需要手機畫面、文字辨識與控制通道都已就緒。'}</p>
      <label className="mushroom-check"><input type="checkbox" checked={gpsRisk} disabled={sessionActive || busy} onChange={(event) => setGpsRisk(event.target.checked)} />我另外授權依已預覽計畫改 GPS，了解定位模擬與自動化有帳號風險</label>
      <button type="button" disabled={busy || sessionActive || !plan || !deviceExists || !confirmed || !gpsRisk || !liveReady} onClick={() => start(false)}>定位巡檢（{mushroomSearchModeLabel(searchMode)}）</button>
      {!liveReady && <p className="mushroom-muted">尚不能啟動：{gestureMode ? '需要所選手機已校準、後端巡檢能力已開啟，' : '需要手機畫面、文字辨識與控制通道，'}且完成 GPS 風險確認。</p>}
    </details>

    <details>
      <summary>3 · 校準引導（進階；明確按鈕才會送出動作）</summary>
      <p>地圖階段可點任何看得見的菇來標記位置，再明確確認以這顆菇校準；也可選元素圖示候選。詳情畫面請點返回鍵位置，點圖片只會標記座標，不會立即下指令。普通菇不會因此變成五類元素菇命中。</p>
      {calibrationFrameUrl && <div className={`mushroom-calibration-frame ${calibrationPhase}`}>
        <img src={calibrationFrameUrl} alt="所選手機的新鮮校準畫面" onClick={calibrationImageClick} />
        {calibrationPhase === 'candidate' && calibrationCandidates.map((candidate, index) => <CandidateOverlay key={`${candidate.type}-${index}`} candidate={candidate} index={index} selected={candidateIndex === index} onSelect={setCandidateIndex} />)}
        {manualMark && calibrationPhase === 'candidate' && <span className="mushroom-manual-mark" style={{ left: `${manualMark.x * 100}%`, top: `${manualMark.y * 100}%` }}>這顆菇</span>}
        {returnMark && calibrationPhase === 'details' && <span className="mushroom-return-mark" style={{ left: `${returnMark.x * 100}%`, top: `${returnMark.y * 100}%` }}>返回鍵標記</span>}
      </div>}
      <p className="mushroom-muted">工作階段：{calibrationSessionId || '尚未建立'} · 畫面雜湊：{calibrationFrameHash ? `${calibrationFrameHash.slice(0, 12)}…` : '尚未建立'}</p>
      {calibrationCandidates.length > 0 && <p>已找到 {calibrationCandidates.length} 個圖示候選；目前選第 {candidateIndex == null ? '—' : candidateIndex + 1} 個。</p>}
      {calibrationPhase === 'candidate' && <p className="mushroom-muted">請在畫面上點一顆可見菇；這只會放置標記，還要按「確認以這顆菇校準」才會送出人工校準請求。</p>}
      <div className="mushroom-row">
        <button type="button" disabled={status?.state !== 'calibrating' || calibrationBusy || calibrationPending || !calibrationSessionId} onClick={() => void refreshCalibration()}>取得新鮮截圖</button>
        <button type="button" disabled={status?.state !== 'calibrating' || calibrationBusy || calibrationPending || calibrationPhase !== 'candidate' || candidateIndex == null || !calibrationFrameHash} onClick={() => void probeCandidate()}>確認進入圖示詳情</button>
        <button type="button" disabled={status?.state !== 'calibrating' || calibrationBusy || calibrationPending || calibrationPhase !== 'candidate' || !manualMark || !calibrationFrameHash} onClick={() => void manualProbe()}>確認以這顆菇校準</button>
        <button type="button" disabled={status?.state !== 'calibrating' || calibrationBusy || calibrationPending || calibrationPhase !== 'details' || !returnMark || !calibrationFrameHash} onClick={() => void confirmReturnButton()}>確認返回鍵位置</button>
      </div>
      {calibrationPending && <p role="status" className="mushroom-calibration-pending">校準請求仍可能在後端執行；請重新讀取狀態確認，請勿重送任何校準按鈕。</p>}
      {readiness?.details_result && <Result result={readiness.details_result} />}
      {calibrationPhase === 'done' && <p className="mushroom-success">校準完成；只有你明確選定的手機會顯示可用，本功能仍不會自動參戰或消耗資源。</p>}
    </details>

    <details>
      <summary>4 · 離線參考圖辨識（進階，不操作手機）</summary>
      <p>模擬只驗證先初探後細查的流程與狀態轉移，不會接觸手機；主流程不會把模擬結果當成真實菇密度。</p>
      <button type="button" disabled={sessionActive || busy || !plan} onClick={() => start(true)}>進階：執行模擬（不接觸手機）</button>
      <label>選擇鳥瞰地圖或蘑菇詳情截圖<input type="file" disabled={busy} accept="image/png,image/jpeg" onChange={(event) => { setFile(event.target.files?.[0] || null); setOffline(null) }} /></label>
      <div className="mushroom-row"><button type="button" disabled={busy || !file} onClick={() => run(async () => { if (file) setOffline(await mushroomApi.inspect(file, undefined, 'map')) })}>快速找五種圖示</button><button type="button" disabled={busy || !file} onClick={() => run(async () => { if (file) setOffline(await mushroomApi.inspect(file, undefined, 'details')) })}>詳情文字確認大型</button></div>
      {imageUrl && <div className="mushroom-image"><img src={imageUrl} alt="本機選取的辨識截圖" />{offline?.icon_candidates?.map((candidate, index) => <div className={`mushroom-box ${candidate.type}`} key={index} style={{ left: `${candidate.bbox.x * 100}%`, top: `${candidate.bbox.y * 100}%`, width: `${candidate.bbox.width * 100}%`, height: `${candidate.bbox.height * 100}%` }}><span>{ELEMENTS[candidate.type]}（候選）</span></div>)}</div>}
      {status && !status.capabilities?.offline_ocr && <p className="mushroom-muted">此環境尚未提供 OCR 輔助程式。</p>}
      {offline && <Result result={offline} onShowObservation={showObservation} onEvidence={showEvidence} evidenceUrl={offline.record_id ? evidenceUrls[offline.record_id] : undefined} />}
    </details>

    <h3>觀測紀錄（不是唯一菇數）</h3>
    <p>{status?.visited_count || records.length} 筆 · 命中 {status?.found_count || 0} · 未確認 {status?.unknown_count || 0}</p>
    <button type="button" disabled={!records.length && !offline} onClick={exportResults}>匯出含證據標記的 JSON</button>
    {records.map((result, index) => <Result result={result} key={recordKey(result, index)} onShowObservation={showObservation} onEvidence={showEvidence} evidenceUrl={result.record_id ? evidenceUrls[result.record_id] : undefined} />)}
    </details>
  </section>
}
