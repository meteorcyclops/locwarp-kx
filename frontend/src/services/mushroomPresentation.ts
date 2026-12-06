import type { MushroomResult, MushroomReviewClue, MushroomSearchMode, MushroomStatus } from './mushroomApi'

const VERIFIED_OCR_CONFIDENCE = 0.90

export function mushroomSearchModeLabel(mode: MushroomStatus['search_mode'] | string | null | undefined): string {
  return mode === 'verified' ? '自動讀文字' : mode === 'label' ? '收集標註' : '快速找線索'
}

/** What the user can do while a scan waits on the phone screen (read-only). */
/** A reminder before the 7-day controller signature stops every scan. */
export function mushroomRunnerProfileNotice(profile: { status?: string; seconds_left?: number } | null | undefined): string | null {
  if (!profile) return null
  if (profile.status === 'expired')
    return '手機控制助手的 7 天簽署已過期，現在開始會直接失敗。請先續簽控制助手，再開始找菇。'
  const left = typeof profile.seconds_left === 'number' && Number.isFinite(profile.seconds_left) ? profile.seconds_left : null
  if (profile.status === 'expiring' && left !== null)
    return `手機控制助手的簽署約 ${Math.max(1, Math.round(left / 3600))} 小時後到期；到期後中途斷線就無法自動重連，建議先續簽。`
  if (profile.status === 'ok' && left !== null && left < 2 * 86400)
    return `手機控制助手的簽署還有約 ${Math.max(1, Math.round(left / 3600))} 小時。`
  return null
}

export function mushroomWaitHint(reason: string | null | undefined): string | null {
  if (!reason) return null
  if (/^(dark_map_card_detected|ocr_overlay_visible|map_overlay_text_visible)$/.test(reason))
    return '手機地圖上可能有彈窗或卡片，請把它關掉；關掉後會自動繼續。'
  if (/^(device_locked_or_unknown|device_locked|screenshot_blank)$/.test(reason))
    return '請解鎖手機並讓螢幕保持亮著；恢復後會自動繼續。'
  if (/^(active_app_mismatch|foreground_frame_unverified)$/.test(reason))
    return '請把 Pikmin Bloom 切回前景；恢復後會自動繼續。'
  if (/^(map_view_unverified|map_view_not_birdseye|map_pixels_unverified|map_required_before_gps|screen_state_not_map|map_frame_unverified|map_frame_not_stable)$/.test(reason))
    return '請把遊戲切回鳥瞰地圖；恢復後會自動繼續。'
  return null
}

export function mushroomSearchModeDescription(mode: MushroomStatus['search_mode'] | string | null | undefined): string {
  return mode === 'verified'
    ? '會點安全候選讀取大菇名稱；需要完成地圖／詳情校準。'
    : mode === 'label'
    ? '沿雷達路線逐點移動，每點最多點 6 朵菇（一般菇也點）讀卡片名稱，存成辨識訓練資料；需要完成地圖／詳情校準，不參戰。'
    : '雷達模式持續巡點，保留候選圖與座標；不會點地圖候選，也不會自動確認元素種類或大型。'
}

export interface MushroomReadinessInput {
  status: Pick<MushroomStatus, 'running' | 'state' | 'controller_diagnostics'> | null | undefined
  recoveryWaiting: boolean
  statusError: boolean
  mustCheckStatus: boolean
  deviceExists: boolean
  searchMode: MushroomSearchMode
  calibrated: boolean
  liveReady: boolean
}

/**
 * Keep the primary badge fail-closed for a known terminal attention state.
 * `mustCheckStatus` remains reserved for uncertain mutations; a persisted
 * needs_attention status is informative and must not become a restart lock.
 */
export function mushroomReadinessLabel({
  status,
  recoveryWaiting,
  statusError,
  mustCheckStatus,
  deviceExists,
  searchMode,
  calibrated,
  liveReady,
}: MushroomReadinessInput): string {
  const sessionActive = Boolean(status?.running) || recoveryWaiting
  if (status?.state === 'needs_attention') return '需確認狀態'
  if ((status?.controller_diagnostics?.controller_wait_reason === 'candidate_verification_timeout' || status?.controller_diagnostics?.controller_error === 'candidate_verification_timeout')) return '等待停止'
  if (sessionActive) return recoveryWaiting ? '等待恢復' : '搜尋中'
  if (statusError || mustCheckStatus) return '需確認狀態'
  if (!deviceExists) return '需連線'
  if ((searchMode === 'verified' || searchMode === 'label') && !calibrated) return '需校準'
  return liveReady ? '可開始' : '需連線'
}

export function hasVerifiedOcrConfidence(value: unknown) {
  return typeof value === 'number' && Number.isFinite(value)
    && value >= VERIFIED_OCR_CONFIDENCE && value <= 1.0
}

export function isMushroomHit(result: MushroomResult) {
  return result.simulated === false && result.outcome === 'found'
    && (result.items || []).some(item => item.target === true && item.size === 'large'
      && ['fire', 'crystal', 'water', 'poison', 'electric'].includes(item.type)
      && hasVerifiedOcrConfidence(item.confidence))
}

export interface MushroomPendingEvidence {
  /** Detector that produced the clue, e.g. the anchored-marker classifier. */
  templateId?: string
  objectEvidence?: Record<string, unknown>
  temporalEvidence?: Record<string, unknown>
  type?: string
  score?: number
  bbox?: { x?: number; y?: number; width?: number; height?: number }
  label?: string
  text?: string
  ocrConfidence?: number
  reason?: string
}

type UnknownRecord = Record<string, unknown>

function asRecord(value: unknown): UnknownRecord | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as UnknownRecord : null
}

function finiteOptional(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined
}

function textOptional(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim() : undefined
}

function firstText(...values: unknown[]): string | undefined {
  for (const value of values) {
    const text = textOptional(value)
    if (text) return text
  }
  return undefined
}

const PENDING_REASON_LABELS: Record<string, string> = {
  callout_label_low_confidence: '地圖標籤信心不足，尚待確認',
  callout_title_disagreement: '兩次地圖標籤文字不一致，保留低線索',
  candidate_changed: '候選在確認前已變動',
  candidate_inspection_budget: '候選檢查額度已用完，保留待回看',
  candidate_tap_no_callout: '候選沒有讀到地圖標籤，保留待回看',
  candidate_details_type_mismatch: '候選類型不一致，尚待確認',
  candidate_details_unverified: '候選詳情尚未核實',
  candidate_inspection_failed: '候選檢查未完成',
}

function pendingReason(value: unknown): string | undefined {
  const reason = textOptional(value)
  if (!reason) return undefined
  if (PENDING_REASON_LABELS[reason]) return PENDING_REASON_LABELS[reason]
  // Backend reason codes are useful in diagnostics but not in the compact
  // user-facing candidate list. Keep authored Chinese/explanatory text.
  return /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/i.test(reason) ? '候選尚待確認' : reason
}

function normaliseBbox(value: unknown): MushroomPendingEvidence['bbox'] | undefined {
  const box = asRecord(value)
  if (!box) return undefined
  const x = finiteOptional(box.x)
  const y = finiteOptional(box.y)
  const width = finiteOptional(box.width)
  const height = finiteOptional(box.height)
  return x === undefined && y === undefined && width === undefined && height === undefined
    ? undefined : { x, y, width, height }
}

function normalisePendingCandidate(value: unknown): MushroomPendingEvidence | null {
  if (typeof value === 'string') {
    const reason = pendingReason(value)
    return reason ? { reason } : null
  }
  const source = asRecord(value)
  if (!source) return null
  const nested = asRecord(source.candidate)
  const candidate = nested ? { ...nested, ...source } : source
  const type = firstText(candidate.type, candidate.suggested_type, candidate.element_type)
  const score = finiteOptional(candidate.score ?? candidate.similarity ?? candidate.icon_similarity ?? candidate.icon_score)
  const label = firstText(source.label, candidate.label, candidate.name)
  const text = firstText(source.text, candidate.text, candidate.ocr_text, candidate.ocrText)
  const ocrConfidence = finiteOptional(source.ocr_confidence ?? candidate.ocr_confidence ?? candidate.ocrConfidence)
  const reason = pendingReason(firstText(source.reason, source.message, candidate.reason, source.code))
  const bbox = normaliseBbox(candidate.bbox)
  if (!type && score === undefined && !label && !text && ocrConfidence === undefined && !reason && !bbox) return null
  const templateId = firstText(candidate.template_id, candidate.templateId)
  return { type, score, bbox, label, text, ocrConfidence, reason,
    ...(templateId ? { templateId } : {}),
    objectEvidence: asRecord(candidate.object_evidence) || undefined,
    temporalEvidence: asRecord(candidate.temporal_evidence) || undefined }
}

function normalisePendingCollection(value: unknown): MushroomPendingEvidence[] {
  if (Array.isArray(value)) return value.map(normalisePendingCandidate).filter((item): item is MushroomPendingEvidence => item !== null)
  const source = asRecord(value)
  if (!source) {
    const item = normalisePendingCandidate(value)
    return item ? [item] : []
  }
  for (const key of ['candidates', 'items', 'entries']) {
    if (Array.isArray(source[key])) return normalisePendingCollection(source[key])
  }
  const item = normalisePendingCandidate(source)
  return item ? [item] : []
}

function rawCollection(value: unknown): unknown[] {
  if (Array.isArray(value)) return value
  const source = asRecord(value)
  if (!source) return value === undefined || value === null ? [] : [value]
  for (const key of ['candidates', 'items', 'entries']) {
    if (Array.isArray(source[key])) return source[key]
  }
  return [value]
}

function unknownInspectionValues(value: unknown): unknown[] {
  const pending: unknown[] = []
  for (const entry of rawCollection(value)) {
    const source = asRecord(entry)
    const inspection = asRecord(source?.result)
    const outcome = inspection?.outcome
    // candidate_inspections also contains confirmed non-target entries. They
    // are evidence, not pending candidates; only unknown/unverified entries
    // may enter the user-facing pending list.
    if (typeof outcome === 'string' && outcome !== 'unknown') continue
    if (inspection?.pending_candidates !== undefined) {
      const hints = rawCollection(inspection.pending_candidates)
      if (hints.length) pending.push(...hints)
      else if (source?.candidate !== undefined) pending.push({ candidate: source.candidate, reason: inspection.reason })
    } else if (source?.candidate !== undefined && inspection) {
      pending.push({ candidate: source.candidate, reason: inspection.reason })
    } else {
      // Keep the older candidate_inspections shape, which may be a direct
      // candidate list without a nested classification result.
      pending.push(entry)
    }
  }
  return pending
}

function resolvedInspectionCandidates(value: unknown): MushroomPendingEvidence[] {
  const resolved: MushroomPendingEvidence[] = []
  for (const entry of rawCollection(value)) {
    const source = asRecord(entry)
    const inspection = asRecord(source?.result)
    const outcome = inspection?.outcome
    if (outcome !== 'no_target' && outcome !== 'found') continue
    const candidate = normalisePendingCandidate(source?.candidate)
    if (candidate) resolved.push(candidate)
  }
  return resolved
}

function samePendingCandidate(left: MushroomPendingEvidence, right: MushroomPendingEvidence): boolean {
  if (left.type && right.type && left.type !== right.type) return false
  if (left.label && right.label && left.label !== right.label) return false
  if (left.text && right.text && left.text !== right.text) return false
  if (left.score !== undefined && right.score !== undefined && left.score !== right.score) return false
  const leftBox = left.bbox
  const rightBox = right.bbox
  if (leftBox || rightBox) {
    if (!leftBox || !rightBox) return false
    return (['x', 'y', 'width', 'height'] as const).every(key =>
      typeof leftBox[key] === 'number' && Number.isFinite(leftBox[key]) && leftBox[key] === rightBox[key])
  }
  // Geometry-free diagnostics can merge with each other, never borrow a spatial binding.
  return (left.score !== undefined && right.score !== undefined)
    || (Boolean(left.label) && Boolean(right.label))
    || (Boolean(left.text) && Boolean(right.text))
    || (leftBox !== undefined && rightBox !== undefined)
}

function appendUniquePending(target: MushroomPendingEvidence[], values: MushroomPendingEvidence[]) {
  for (const value of values) {
    const index = target.findIndex(existing => samePendingCandidate(existing, value))
    if (index < 0) {
      target.push(value)
      continue
    }
    // Preserve one card per candidate while allowing later inspection data to
    // add its readable label/OCR text to an earlier icon-only clue.
    const existing = target[index]
    target[index] = {
      ...existing,
      type: existing.type || value.type,
      score: existing.score ?? value.score,
      bbox: existing.bbox || value.bbox,
      label: existing.label || value.label,
      text: existing.text || value.text,
      ocrConfidence: existing.ocrConfidence ?? value.ocrConfidence,
      reason: existing.reason || value.reason,
    }
  }
}

function hasCandidateClue(value: MushroomPendingEvidence): boolean {
  return Boolean(value.type || value.label || value.text || value.bbox
    || value.score !== undefined || value.ocrConfidence !== undefined)
}

/**
 * Return only actionable candidate clues for a real, unsimulated unknown.
 * A plain unknown map observation intentionally returns an empty list, so the
 * UI cannot turn “no candidates” into a suspected mushroom.
 */
export function pendingMushroomCandidates(result: MushroomResult): MushroomPendingEvidence[] {
  if (result.simulated !== false || result.outcome !== 'unknown') return []
  const pending: MushroomPendingEvidence[] = []
  // Older result payloads may retain the original icon list even after a
  // candidate inspection proved it was a non-target/found card. Do not let
  // that archival list recreate a candidate for the main revisit UI.
  const resolved = resolvedInspectionCandidates(result.candidate_inspections)
  const keepUnresolved = (candidate: MushroomPendingEvidence) => !resolved.some((item) => samePendingCandidate(item, candidate))
  const explicit = normalisePendingCollection(result.pending_candidates)
  if (explicit.length) appendUniquePending(pending, explicit.filter((candidate) => hasCandidateClue(candidate) && keepUnresolved(candidate)))
  else appendUniquePending(pending, normalisePendingCollection(result.icon_candidates).filter((candidate) => hasCandidateClue(candidate) && keepUnresolved(candidate)))
  appendUniquePending(pending, unknownInspectionValues(result.candidate_inspections).flatMap(normalisePendingCollection).filter(hasCandidateClue))
  if (result.candidate_failure !== undefined && result.candidate_failure !== null && result.candidate_failure !== false && result.candidate_failure !== '') {
    const failure = normalisePendingCollection(result.candidate_failure)
    appendUniquePending(pending, failure.filter(hasCandidateClue))
  }
  return pending.slice(0, 20)
}

/** Review-only detector exclusions never become pending/tap/notification candidates. */
export function archivedMushroomClues(result: MushroomResult): MushroomPendingEvidence[] {
  if (result.simulated !== false || !Array.isArray(result.detector_rejected_candidates)) return []
  return result.detector_rejected_candidates.slice(0, 32).flatMap(value => {
    const source = asRecord(value)
    if (!source) return []
    const clue = normalisePendingCandidate({ ...source, type: source.best_type || source.type })
    if (!clue) return []
    const reason = String(source.rejection_reason || '')
    clue.reason = reason === 'localized_object_unclassified' ? '已定位物件，類型未確認'
      : /clipped|edge/.test(reason) ? '畫面邊緣不完整，保留供檢查'
      : /score|margin/.test(reason) ? '圖示匹配不足，保留供檢查'
      : '未定位／背景疑慮，保留供檢查'
    return [clue]
  })
}

export function isMushroomPending(result: MushroomResult): boolean {
  return pendingMushroomCandidates(result).length > 0
}

// v1 rows remain in saved history; the backend now emits v2 (anchored) clues.
const REVIEW_CLUE_METHODS = new Set(['rimmed_marker_object_v1', 'rimmed_marker_object_v2'])

/** Separate from typed candidates, hits and notifications, even when localized. */
export function mushroomReviewClues(result: MushroomResult): MushroomReviewClue[] {
  if (result.simulated !== false || result.outcome !== 'unknown'
    || result.radar_observation_verified !== true || result.map_navigation_verified !== true
    || !Array.isArray(result.review_clues)) return []
  return result.review_clues.slice(0, 12).filter(clue => {
    if (!clue || !REVIEW_CLUE_METHODS.has(clue.method) || clue.review_only !== true
      || clue.tap_allowed !== false || clue.size_verified !== false
      || clue.temporal_evidence?.method !== 'same_epoch_mutual_review_v1'
      || clue.temporal_evidence.consistent !== true || clue.temporal_evidence.frame_count !== 2) return false
    const box = clue.bbox
    return box && [box.x, box.y, box.width, box.height].every(value => typeof value === 'number' && Number.isFinite(value))
      && box.x >= 0 && box.y >= 0 && box.width > 0 && box.height > 0
      && box.x + box.width <= 1 && box.y + box.height <= 1
  })
}

export type MushroomCandidatePriority = 'worth_revisit' | 'lower_clue'

const TARGET_ELEMENT_TYPES = new Set(['fire', 'crystal', 'water', 'poison', 'electric'])
const ORDINARY_MUSHROOM_TEXT = /(?:一般|普通|華麗蘑菇|normal|ordinary)/i
const TARGET_ELEMENT_TEXT = /(?:火|水晶|水|毒|電)/

function candidateText(candidate: MushroomPendingEvidence): string {
  return [candidate.text, candidate.label, candidate.type].filter(Boolean).join(' ')
}

function hasUnsafeRevisitBinding(result: MushroomResult): boolean {
  if (result.map_refresh_changed === false) return true
  const reason = typeof result.reason === 'string' ? result.reason : ''
  return /^(?:map_refresh_unverified|candidate_map_recovery_unverified|return_not_verified|action_blocked)$/.test(reason)
    || /(?:frame_binding|frame_(?:ack|epoch|state|hash|not_owned)|phone_(?:gps_ack|frame_)|gps_ack|phone_frame_(?:stale|before_gps_ack|future|time_order)|stale_frame|device_|foreground_frame|map_frame_(?:unverified|not_stable)|active_app_mismatch|stopped_)/i.test(reason)
}

/**
 * Classify real unknown observations for the main revisit list.  This is a
 * prioritization hint, not a probability or accuracy claim.
 */
export function mushroomCandidatePriority(result: MushroomResult): MushroomCandidatePriority | null {
  if (hasUnsafeRevisitBinding(result)) return null
  const candidates = pendingMushroomCandidates(result)
  if (!candidates.length) return null
  // Evidence about one mushroom must not discard other clues in the same
  // map. Older single-candidate payloads stored their title in `items`.
  const ordinaryItem = candidates.length === 1
    ? (result.items || []).find((item) => ORDINARY_MUSHROOM_TEXT.test(item.label || '')) : undefined
  // A failed name-card read weakens even a high icon similarity. For example,
  // a river in Lonigo scored .80 as crystal but produced no card when tapped.
  // Retain that clue for review, without ranking it above an unread candidate.
  const weakEvidenceReason = /candidate_changed|callout_title_disagreement|candidate_tap_no_callout|候選在確認前已變動|兩次地圖標籤文字不一致|候選沒有讀到地圖標籤/
  const eligible = candidates.filter((candidate) => {
    if (weakEvidenceReason.test(candidate.reason || result.reason || '')) return true
    return !(ORDINARY_MUSHROOM_TEXT.test(candidateText(candidate))
      && hasVerifiedOcrConfidence(candidate.ocrConfidence))
  })
  if (!eligible.length || (ordinaryItem && hasVerifiedOcrConfidence(ordinaryItem.confidence))) return null
  const worthRevisit = eligible.some((candidate) => {
    if (ordinaryItem || ORDINARY_MUSHROOM_TEXT.test(candidateText(candidate))
      || weakEvidenceReason.test(candidate.reason || result.reason || '')) return false
    const text = candidateText(candidate)
    const targetType = Boolean(candidate.type && TARGET_ELEMENT_TYPES.has(candidate.type))
    const targetText = TARGET_ELEMENT_TEXT.test(text)
    const scoreSignal = candidate.score !== undefined && candidate.score >= 0.65
    const ocrSignal = candidate.ocrConfidence !== undefined && candidate.ocrConfidence >= 0.75
    return (targetType || targetText) && (scoreSignal || ocrSignal || Boolean(candidate.text || candidate.label))
  })
  return worthRevisit ? 'worth_revisit' : 'lower_clue'
}

export function isMushroomRevisitCandidate(result: MushroomResult): boolean {
  return mushroomCandidatePriority(result) !== null
}

export function mushroomCandidatePriorityLabel(priority: MushroomCandidatePriority): string {
  return priority === 'worth_revisit' ? '疑似值得回看' : '較低線索'
}

export function mushroomCandidateName(result: MushroomResult): string {
  const candidates = pendingMushroomCandidates(result)
  const elementLabels: Record<string, string> = {
    fire: '火', crystal: '水晶', water: '水', poison: '毒', electric: '電',
  }
  const names = candidates.map((candidate) => candidate.text || candidate.label
    || (candidate.type ? `${elementLabels[candidate.type] || candidate.type}元素候選` : '')).filter(Boolean)
  return names.slice(0, 2).join('、') || '未命名候選'
}

// Internal codes belong in diagnostics, not in the main user journey.
export function mushroomNeedsRouteReview(code: string | null | undefined) {
  return code === 'saved_route_checkpoint_present'
}

export function mushroomNeedsDeviceAuthorization(code: string | null | undefined) {
  return code === 'device_not_allowed' || Boolean(code?.endsWith('device_not_allowed'))
}

export function mushroomProblem(code: string) {
  if (mushroomNeedsDeviceAuthorization(code))
    return '這台手機還沒授權使用找菇。確認是你要用來找菇的手機後，按下方「授權這台手機找菇」再重新開始。'
  if (mushroomNeedsRouteReview(code))
    return '這台手機還有一份未結束的導航路線存檔，所以找菇沒有啟動。按下方「捨棄這台手機的舊路線存檔」即可直接開始；想保留那條路線就到「連線」續跑完。'
  if (/^simulation_not_idle$/.test(code))
    return '這台手機的導航尚未結束，找菇已被擋下。請到「導航」確認並停止原本的路線，再重新開始找菇。'
  if (/^route_start_pending$/.test(code))
    return '這台手機正在準備啟動導航，找菇已被擋下。請先確認導航的啟動或停止結果，再重新開始找菇。'
  if (/^group_recovery_or_route_held$/.test(code))
    return '這台手機仍由多機路線或恢復流程保留控制權，找菇已被擋下。請先到「連線」檢查多機路線狀態並完成處理。'
  if (/^petal_automation_busy$/.test(code))
    return '這台手機的種花工作尚未結束，找菇已被擋下。請先停止種花並確認已停止，再重新開始找菇。'
  if (/^(cooldown_active|device_resting)$/.test(code))
    return '這台手機仍在冷卻或休息期間。找菇會等冷卻結束再前往下一點；若是休息時段，請等休息結束後再開始。'
  if (/^device_not_connected$/.test(code))
    return '所選手機目前未連線，找菇已被擋下。請到「連線」確認手機已連上，再重新開始。'

  if (/^checkpoint_save_failed$/.test(code))
    return '搜尋進度無法儲存，這次已停下。請檢查 Mac 可用空間後再開始；不會自動重送定位。'
  if (/^revisit_cooldown_wait_required$/.test(code)) return '定位回覆已匹配，但原定位距離所需冷卻時間尚未結束。保護仍保留；請稍後再核驗回覆，不會重送定位。'
  if (/^revisit_interrupted_before_dispatch$/.test(code)) return '已確認這次回訪在送出定位前中斷，沒有發送這次 GPS 指令；可核驗原請求後解除待確認。'
  if (/^revisit_writer_pending$/.test(code)) return '原手機的定位工作仍未結束，控制權保留；請稍後核驗定位回覆，不要重送。'
  if (/^revisit_restart_evidence_unavailable$/.test(code)) return '重新啟動後缺少可核驗的原定位證據，保護仍保留。請查看原手機；不能靠重新開始或停止來解除。'
  if (/^revisit_ack_evidence_unverified$/.test(code)) return '原定位回覆的證據不足，保護仍保留；沒有重送定位，請查看原手機。'
  if (/^revisit_request_conflict$/.test(code)) return '核驗請求與原手機或回訪紀錄不符，保護仍保留；請確認原回訪紀錄。'
  if (/^revisit_journal_unavailable$/.test(code)) return '回訪保護紀錄無法讀寫，尚不能繼續定位。請確認儲存空間及權限；不要重複開始。'
  if (/^selected_device_changed$/.test(code)) return '所選手機已變更或離線，這次搜尋尚未啟動。請重新選擇並確認手機。'
  if (/^candidate_verification_timeout$/.test(code))
    return '文字確認逾時，已要求停止；正在等待控制器結束，請勿重送。尚未確認已回到地圖。'
  if (/^read_operation_unresponsive$/.test(code))
    return '唯讀畫面檢查尚未確認取消，搜尋已停下，控制權仍保留至清理確認完成；不會重送定位或點擊。請按「確認目前狀態」，不要重複開始。'
  if (/^no_valid_observations$/.test(code))
    return '這輪未取得有效觀測，搜尋已停下；不算成功搜尋。請確認手機上的鳥瞰地圖已載入，再按「確認目前狀態」。'
  if (/^scan_preflight_timeout$/.test(code))
    return '搜尋前檢查逾時，尚未開始巡點。請確認手機已解鎖且遊戲在鳥瞰地圖，再按「確認目前狀態」。'
  if (/^scan_preflight_cancelled$/.test(code))
    return '搜尋前檢查已取消，尚未開始巡點。'
  if (/^scan_cleanup_unverified$/.test(code))
    return '尚未確認手機控制工作已結束，控制權仍保留。請按「確認目前狀態」，不要重複開始。'
  if (/^(read_recovery_timeout|read_operation_timeout)$/.test(code))
    return '等待手機畫面逾時，這輪搜尋已停止。請讓遊戲回到鳥瞰地圖後重新開始。'
  if (/^screenshot_blank$/.test(code))
    return '手機傳回黑畫面，尚無可辨識的地圖。請讓螢幕亮起並開啟 Pikmin Bloom 鳥瞰地圖。'
  if (/^waiting_for_read_recovery$/.test(code))
    return '控制器正在恢復，程式只重新讀取狀態（最多 45 秒），不會重送定位或點擊。'
  if (/^search_mode_invalid$/.test(code)) return '搜尋方式無效，請重新選擇「快速找線索」、「自動讀文字」或「收集標註」。'
  if (/^phone_observation_unavailable$/.test(code)) return '目前無法讀取所選手機畫面，尚未啟動搜尋。請確認手機已連線並解鎖。'
  if (/^ocr_unavailable$/.test(code)) return '目前沒有可用的文字辨識輔助，尚未啟動搜尋。請更新 LocWarp 後再試。'
  if (/^managed_controller_unavailable$/.test(code)) return '手機控制助手尚未就緒，尚未啟動搜尋。請確認 LocWarp 已取得所選手機的控制通道。'
  if (/^live_channel_unavailable$/.test(code)) return '手機定位通道尚未就緒，尚未啟動搜尋；請確認連線後按「確認目前狀態」。'
  if (code.includes('request_invalid:')) return '搜尋請求與程式規格不符，尚未啟動；這不是手機連線問題，請更新 LocWarp。'
  if (code.startsWith('搜尋準備未完成，尚未啟動，可重新開始。')) {
    const detail = code.slice('搜尋準備未完成，尚未啟動，可重新開始。'.length)
    return mushroomProblem(detail)
  }
  if (/city_provider_response_too_large/.test(code)) return '附近城市資料超過處理上限，尚未啟動搜尋。請更新 LocWarp，或縮小搜尋範圍。'
  if (/city_provider_timeout/.test(code)) return '取得附近城市逾時，尚未啟動搜尋。請稍後再試。'
  if (/city_discovery_rate_limited|city_provider_rate_limited/.test(code)) return '城市查詢太頻繁，尚未啟動搜尋。請等 30 秒後再試。'
  if (/city_provider|city_discovery|cities|overpass|city_query/.test(code)) return '暫時無法取得附近城市，尚未啟動搜尋。請稍後再試。'
  if (/origin_format|origin_invalid/.test(code)) return '請貼上緯度、經度，例如 45.3869, 11.3873。'
  if (/origin_range/.test(code)) return '座標超出範圍：緯度需介於 −90～90，經度介於 −180～180。'
  if (/bounds_|radius_invalid/.test(code)) return '這個起點的搜尋範圍目前不支援，請換一個附近起點。'
  if (/max_points|minutes_invalid/.test(code)) return '請在進階設定填入 1～100 個觀測點、1～60 分鐘。'
  if (/^controller_check_failed$/.test(code)) return '未能確認控制助手目前狀態。請把 Pikmin Bloom 切到前景地圖、確認手機已解鎖後，再按「確認目前狀態」；這次沒有繼續自動化。'
  if (/^controller_startup_timeout$/.test(code)) return '準備手機逾時，這次沒有繼續定位；請確認 USB／Wi-Fi 控制通道、手機已解鎖且遊戲在前景鳥瞰地圖，再按「確認目前狀態」。'
  if (/^checking_game_foreground$/.test(code)) return '暫時讀不到遊戲前景，搜尋仍在原地以唯讀方式重試；確認 Pikmin Bloom 在鳥瞰地圖後會自動繼續，不會重送定位或自行參戰。'
  if (/^active_app_mismatch$/.test(code)) return '暫時無法確認遊戲前景。請讓 Pikmin Bloom 停在鳥瞰地圖，再按「確認目前狀態」；這次沒有繼續自動化。'
  if (/^device_locked$/.test(code)) return '所選手機目前鎖定。請解鎖手機並停在 Pikmin Bloom 鳥瞰地圖，再按「確認目前狀態」；這次沒有繼續自動化。'
  if (/^runner_signature_invalid$/.test(code)) return '手機控制助手的 7 天簽署已過期（或手機尚未信任開發者），這次沒有送出任何定位或點擊。請先續簽控制助手，再按「確認目前狀態」後重新開始。'
  if (/^runner_exited$/.test(code)) return '控制助手已退出，這次沒有繼續自動化。請確認手機與 Pikmin Bloom 狀態，再按「確認目前狀態」後決定是否重新開始。'
  if (/^connection_lost$/.test(code)) return '手機控制連線已中斷，這次沒有取得遊戲畫面或觀測點。請確認 LocWarp 重新看到 iPhone 的 USB／Wi-Fi 連線，再確認狀態後重試。'
  if (/^device_connection_changed$/.test(code))
    return '搜尋期間手機的 USB／Wi-Fi 控制通道被切換，這次已安全停止。新版會阻止背景 Wi-Fi 接管正在搜尋的手機；若仍出現，請檢查 USB 是否鬆脫。'
  if (/^map_frame_not_stable$/.test(code))
    return '遊戲畫面尚未穩定，這次已停下。請等 Pikmin Bloom 鳥瞰地圖穩定後，按「確認目前狀態」；確認後再決定是否重新開始。'
  if (/^dark_map_card_detected$/.test(code))
    return '程式偵測到疑似深色遮擋，這次搜尋已停下。請查看手機是否有彈窗；深色地表或地名也可能被誤判，請按「確認目前狀態」並保留診斷編號。'
  if (/^map_refresh_unverified$/.test(code))
    return '尚未確認遊戲跟上新位置，這次已停下。請查看手機上的遊戲地圖是否已更新，再按「確認目前狀態」；不要直接重複開始。'
  if (/^too_many_unknown_frames$/.test(code))
    return '連續幾次都無法確認遊戲畫面或蘑菇詳情，這次已停下。請查看手機，再按「確認目前狀態」；不要直接重複開始。'
  if (/^scan_failed_delivery_may_be_uncertain$/.test(code))
    return '上一次搜尋的完成狀態無法確認，這次已停下，沒有自動重試。請先按「確認目前狀態」，確認手機狀態後再決定下一步。'
  if (/^candidate_changed$/.test(code))
    return '畫面中的目標在確認前已變動，為避免誤點這次已停下。請讓遊戲回到穩定的鳥瞰地圖，再按「確認目前狀態」；確認後再決定是否重新開始。'
  if (/^title_roi_unverified$/.test(code))
    return '蘑菇詳情的標題目前看不清楚，這次未判定為找到。請讓詳情畫面完整顯示，再按「確認目前狀態」；確認後再決定下一步。'
  if (/details_frame_unverified|calibration_session_changed|frame_state|map_frame|map_view|action_blocked/.test(code))
    return '未能確認遊戲畫面，這次已停下。請將手機切回鳥瞰地圖，再重新開始。'
  if (/unlock|locked/i.test(code)) return '請解鎖所選手機，並讓 Pikmin Bloom 停在鳥瞰地圖。'
  if (/foreground|game_not|wrong_app/.test(code)) return '請把 Pikmin Bloom 切到前景，停在鳥瞰地圖。'
  if (/cleanup|delivery_uncertain|pending|Timeout|timeout|Failed to fetch|NetworkError/.test(code))
    return '尚未確認上次操作是否結束。請按「確認目前狀態」，不要重複開始。'
  if (/busy|reserved|lease|running/.test(code)) return '手機正由其他工作使用。請先停止原本的工作，再開始找菇。'
  if (/calibrat|scanner_unavailable|controller_unavailable/.test(code)) return '這台手機尚未完成支援設定，目前不能開始搜尋。'
  if (/device|connect|preflight/.test(code)) return '無法準備這台手機。請確認 USB 已連線、手機已解鎖，且遊戲在鳥瞰地圖。'
  if (/cities|overpass|city_query/.test(code)) return '暫時無法取得附近城市。請稍後再試，尚未因此啟動搜尋。'
  if (/plan_changed/.test(code)) return '搜尋範圍已變更，這次未啟動。請重新確認起點後再開始。'
  if (/HTTP|status|狀態讀取/.test(code)) return '目前無法確認搜尋狀態。請檢查連線後按「確認目前狀態」。'
  // Locally authored validation messages are already actionable Chinese text.
  if (/^[\u3400-\u9fff]/.test(code) && !/[a-z]+_[a-z]+/.test(code)) return code
  return '這次操作沒有完成，原因尚無法確認。請按「確認目前狀態」，並保留診斷編號供檢查；不要重複開始。'
}

export function mushroomProgress(status: MushroomStatus | null) {
  if (!status) return '正在確認手機連線…'
  if (status.state === 'needs_attention') {
    const primary = status.failure_reason || status.reason || status.cleanup_reason || ''
    const message = mushroomProblem(primary)
    const cleanup = status.cleanup_reason || (/cleanup/.test(status.reason) ? status.reason : '')
    return cleanup && cleanup !== primary
      ? `${message} ${mushroomProblem(cleanup)}` : message
  }
  if ((status.controller_diagnostics?.controller_wait_reason === 'candidate_verification_timeout' || status.controller_diagnostics?.controller_error === 'candidate_verification_timeout'))
    return mushroomProblem('candidate_verification_timeout')
  if (status.state === 'stopped' && status.reason === 'scan_preflight_cancelled')
    return mushroomProblem(status.reason)
  if (status.state === 'stopped' && status.current_point_phase === 'gps_sent_waiting_frame')
    return '搜尋已停止；最後一點已送出定位，但尚未取得有效畫面。'
  if (status.state === 'completed' && status.reason === 'scan_time_budget_complete') {
    if (status.current_point_phase === 'gps_sent_waiting_frame')
      return '設定時間已到；最後一點已送出定位，但尚未取得有效畫面。'
    return (status.valid_observation_count ?? status.visited_count) === 0
      ? '設定時間已到，但這次未取得有效觀測；不算成功搜尋。' : '已達設定時間，這次搜尋完成'
  }
  const stages: Record<string, string> = {
    idle: '輸入起點，就能準備搜尋', preview_ready: '已規劃搜尋地點',
    starting: '正在準備手機，請保持遊戲開啟', moving: '正在前往下一個地點',
    settling: '等待遊戲地圖載入', capturing: '正在讀取遊戲畫面', classifying: '正在讀取蘑菇文字',
    observing: '查看附近蘑菇', paused: '搜尋已暫停', pausing: '看完這個地點後暫停',
    recovering: '正在等待控制器恢復（只重新讀取）', stopping: '正在安全停止', stopped: '搜尋已停止', completed: '這次搜尋已結束',
    calibrating: '手機檢查中', calibrated: '手機設定已保存',
  }
  const reasonText: Record<string, string> = {
    waiting_for_cooldown: '冷卻時間尚未結束，等冷卻結束後會自動前往下一點。',
    point_skipped: '這個地點畫面讀取失敗，已跳過，繼續下一個地點。',
    reconnecting_controller: '手機控制連線中斷，正在等手機重新連上後自動重新連線，最多等 3 分鐘（不會重送定位）。',
  }
  if (status.reason && reasonText[status.reason]) return reasonText[status.reason]
  if (status.state === 'recovering' || status.reason === 'waiting_for_read_recovery' || status.read_recovery_state === 'retrying') {
    if ((status.stage_elapsed_seconds || 0) >= 60)
      return '搜尋暫時停滯，沒有繼續跳點；正在只讀重試，並保留故障診斷。'
    if (status.read_recovery_until_scan_end) {
      if (status.last_recovery_reason === 'device_locked_or_unknown')
        return '正在等待手機解鎖；回到遊戲鳥瞰地圖後會自動繼續。'
      if (status.last_recovery_reason === 'screenshot_blank' || status.controller_diagnostics?.capture?.blank)
        return '手機傳回黑畫面，正在原地重新讀取；畫面恢復後會自動繼續。'
      return '正在原地等待遊戲地圖恢復，讀到有效畫面後會自動繼續。'
    }
    return mushroomProblem('waiting_for_read_recovery')
  }
  const wait = status.controller_diagnostics?.controller_wait_reason
  if (wait) return mushroomProblem(wait)
  return stages[status.state] || '正在確認搜尋狀態'
}

export function mushroomPendingPointText(phase: MushroomStatus['current_point_phase']) {
  if (phase === 'gps_sent_waiting_frame') return '已送出定位，尚未取得有效觀測；沒有計入完成點。'
  if (phase === 'gps_dispatching' || phase === 'gps_delivery_uncertain')
    return '定位是否完成尚未確認；沒有自動重送，請先查看手機目前位置。'
  return null
}

export function mushroomControllerDetail(diagnostics: MushroomStatus['controller_diagnostics'] | null | undefined) {
  if (!diagnostics) return null
  const stages: Record<string, string> = {
    native_tunnel: '原生控制通道', identity: '手機身分確認', controller_probe: '控制服務檢查',
    runner_config: 'WDA 設定', runner_start: 'WDA 啟動', runner_wait: '等待 WDA 回報就緒',
    wda_ready: 'WDA 就緒', foreground: '遊戲前景確認', session: '控制工作階段',
    screen: '畫面通道', ready: '控制器就緒', cleanup: '控制器清理',
  }
  const stage = stages[diagnostics.controller_stage || '']
  const cause = diagnostics.controller_last_error || diagnostics.controller_error || ''
  const causes: Record<string, string> = {
    testmanagerd_unavailable: 'iOS testmanagerd 控制服務無法連線；請檢查此 iOS 版本的 Developer Disk Image 與 WDA runner 相容性。',
    runner_exited: 'WDA 控制程序已結束。',
    runner_missing: '找不到已安裝的 WDA 控制程序。',
    runner_signature_invalid: '手機控制助手的簽章失效或尚未信任，需要更新助手。',
    timeout: '等待手機控制服務逾時。',
    device_not_found: '找不到指定手機。',
    connection_refused: '手機控制服務拒絕連線。',
    connection_lost: '手機控制連線中斷；請先讓 LocWarp 重新取得 iPhone 的 USB／Wi-Fi 裝置連線，再重試。',
    permission_denied: '手機控制服務權限不足。',
    invalid_response: '手機控制服務回應無效。',
    empty_response: '手機控制服務沒有回覆。',
    relay_unavailable: 'Wi-Fi 控制通道尚未就緒。',
  }
  const detail = causes[cause]
  if (diagnostics.controller_stage === 'ready' && !detail) {
    if (diagnostics.capture?.blank) return '控制助手已就緒，但截圖通道回傳黑畫面。'
    if (diagnostics.map_stability?.last_screen_state === 'unknown')
      return '控制助手已就緒，但目前畫面尚未通過地圖辨識。'
    return null
  }
  if (!stage && !detail) return null
  return [stage ? `故障階段：${stage}` : null, detail || '控制通道未能就緒。'].filter(Boolean).join(' · ')
}
