import type { MushroomResult, MushroomStatus } from './mushroomApi'
import { hasVerifiedOcrConfidence, isMushroomHit, mushroomCandidatePriority, pendingMushroomCandidates } from './mushroomPresentation'

export function candidateNoticeSessionActive(status: Pick<MushroomStatus, 'running' | 'state' | 'controller_diagnostics'>): boolean {
  return status.running === true && ['moving', 'settling', 'capturing', 'classifying', 'observing', 'inspecting'].includes(status.state)
    && status.controller_diagnostics?.controller_error !== 'candidate_verification_timeout'
    && status.controller_diagnostics?.controller_wait_reason !== 'candidate_verification_timeout'
}

export function hitNoticeSessionActive(status: Pick<MushroomStatus, 'running' | 'state' | 'controller_diagnostics' | 'cleanup_reason'>): boolean {
  return !status.cleanup_reason && (candidateNoticeSessionActive(status)
    || (status.state === 'completed' && status.running === false
      && status.controller_diagnostics?.controller_error !== 'candidate_verification_timeout'
      && status.controller_diagnostics?.controller_wait_reason !== 'candidate_verification_timeout'))
}

/** Notice freshness is independent of whether a historical card remains reviewable. */
export function freshPhoneObservation(result: MushroomResult, session: string | null, now: number, device?: string | null): boolean {
  return Boolean(session && result.session_id === session && result.simulated === false
    && result.evidence_source === 'phone_screenshot' && typeof result.device_udid === 'string' && result.device_udid.trim()
    && (device === undefined || (typeof device === 'string' && device && result.device_udid.toLowerCase() === device.toLowerCase()))
    && typeof result.observed_at === 'number' && Number.isFinite(result.observed_at) && result.observed_at > 0
    && now - result.observed_at * 1000 >= -5000 && now - result.observed_at * 1000 <= 120_000)
}

export function qualifyHitNotice(result: MushroomResult, session: string | null, device: string | null, now: number): boolean {
  return freshPhoneObservation(result, session, now, device) && isMushroomHit(result)
    && !result.user_review && result.navigation_roundtrip_verified === true
    && (result.map_callout_binding_verified === true || result.map_detail_binding_verified === true)
}

/** The anchored-marker classifier (core/mushroom_icons MARKER_TEMPLATE_ID). */
export const RADAR_MARKER_TEMPLATE_ID = 'marker-knn-v1'
export const RADAR_NOTICE_MIN_SCORE = 0.8
const RADAR_ELEMENT_NAMES: Record<string, string> = {
  fire: '火焰蘑菇', crystal: '水晶蘑菇', water: '水蘑菇', poison: '毒蘑菇', electric: '電蘑菇',
}

/**
 * Radar reads no card text, so its clues used to be archive-only.  The
 * anchored-marker classifier is a different detector from the old icon
 * similarity those rules were written for: on device runs 1d626038,
 * 13a66105 and 93c7fc8f all 8 of its element candidates were right.  It may
 * interrupt only with a high score, the same type on two frames of one map,
 * and an honest "radar, to review" label.
 */
function radarMarkerQualified(candidate: { templateId?: string; type?: string; score?: number; temporalEvidence?: Record<string, unknown> }): boolean {
  const temporal = candidate.temporalEvidence
  return candidate.templateId === RADAR_MARKER_TEMPLATE_ID
    && typeof candidate.type === 'string' && candidate.type in RADAR_ELEMENT_NAMES
    && typeof candidate.score === 'number' && candidate.score >= RADAR_NOTICE_MIN_SCORE
    && temporal?.method === 'same_epoch_mutual_match_v1' && temporal?.consistent === true
    && typeof temporal?.frame_count === 'number' && temporal.frame_count >= 2
}

export interface CandidateNoticeEvidence {
  element: string
  name: string
  x: number
  y: number
  width: number
  height: number
  lat: number
  lng: number
  session: string
  device: string
}

function validBox(box: unknown): box is { x: number; y: number; width: number; height: number } {
  if (!box || typeof box !== 'object') return false
  const { x, y, width, height } = box as Record<string, unknown>
  return [x, y, width, height].every(value => typeof value === 'number' && Number.isFinite(value))
    && (x as number) >= 0 && (y as number) >= 0 && (width as number) > 0 && (height as number) > 0
    && (x as number) + (width as number) <= 1 && (y as number) + (height as number) <= 1
}

/** Notification evidence is stricter than archival/revisit ranking. Scores are not probabilities. */
export function qualifyCandidateNotice(result: MushroomResult, session: string | null, now = Date.now(), device?: string | null): CandidateNoticeEvidence[] {
  if (!freshPhoneObservation(result, session, now, device) || !session || result.session_id !== session || result.simulated !== false
    || result.outcome !== 'unknown' || result.radar_observation_verified !== true
    || result.evidence_source !== 'phone_screenshot' || result.map_navigation_verified !== true
    || typeof result.device_udid !== 'string' || !result.device_udid.trim()
    || result.user_review || !result.record_id || mushroomCandidatePriority(result) === null) return []
  const { lat, lng } = result.coordinate || {}
  if (!Number.isFinite(lat) || !Number.isFinite(lng) || Math.abs(lat!) > 90 || Math.abs(lng!) > 180) return []
  return pendingMushroomCandidates(result).flatMap(candidate => {
    const text = [candidate.text, candidate.label].filter(Boolean).join(' ').replace(/\s+/g, '')
    if (/普通|一般|normal|ordinary|華麗/i.test(text)
      || /changed|disagreement|no_callout|budget|inspection_failed|變動|不一致|沒有讀到|額度/.test(candidate.reason || result.reason || '')) return []
    // Parse each provided name as a whole affirmative title. Substring OCR
    // (negation, explanations, or several objects) is archival evidence only.
    const fields = [candidate.text, candidate.label].filter((value): value is string => Boolean(value))
    const namesRead = fields.map(value => value.replace(/\s+/g, '').match(/^(?:大型|大)?(火焰|火|水晶|水|毒|電|电)蘑菇$/))
    if (namesRead.some(value => !value)) return []
    const elementTypes: Record<string, string> = { 火焰: 'fire', 火: 'fire', 水晶: 'crystal', 水: 'water', 毒: 'poison', 電: 'electric', 电: 'electric' }
    const textTypes = namesRead.map(value => elementTypes[value![1]])
    if (new Set(textTypes).size > 1) return []
    const match = namesRead[0]
    const textType = textTypes[0]
    if (textType && candidate.type && candidate.type !== textType) return []
    const textQualified = Boolean(match && hasVerifiedOcrConfidence(candidate.ocrConfidence))
    if (!validBox(candidate.bbox)) return []
    const { x, y, width, height } = candidate.bbox
    // Localized objects and stable geometry can also be flowers/buildings.
    // Preserve those fields on candidate cards, but require semantic name
    // evidence for interruption via toast/native notification.
    const markerQualified = !fields.length && radarMarkerQualified(candidate)
    if (!textQualified && !markerQualified) return []
    const type = textQualified ? textType! : candidate.type!
    const name = textQualified ? match![0] : `${RADAR_ELEMENT_NAMES[type]}（雷達判斷，待回看）`

    return [{ element: type, name, x: x! + width! / 2, y: y! + height! / 2, width, height,
      lat: lat!, lng: lng!, session, device: result.device_udid || '' }]
  })
}

function sameNotice(a: CandidateNoticeEvidence, b: CandidateNoticeEvidence): boolean {
  // This groups repeated observations, not exact mushroom coordinates/identities.
  const dy = (a.lat - b.lat) * 111_320
  const dx = (a.lng - b.lng) * 111_320 * Math.cos(a.lat * Math.PI / 180)
  const overlapX = Math.max(0, Math.min(a.x + a.width / 2, b.x + b.width / 2) - Math.max(a.x - a.width / 2, b.x - b.width / 2))
  const overlapY = Math.max(0, Math.min(a.y + a.height / 2, b.y + b.height / 2) - Math.max(a.y - a.height / 2, b.y - b.height / 2))
  const intersection = overlapX * overlapY
  const iou = intersection / (a.width * a.height + b.width * b.height - intersection)
  return a.session === b.session && a.device === b.device && a.element === b.element
    && Math.hypot(dx, dy) <= 25 && iou >= .55
}

/** One decision gates both toast and native delivery. Throttled new clues remain eligible later. */
export class CandidateNoticeGate {
  private seen: CandidateNoticeEvidence[] = []
  private lastAt = -Infinity
  decide(result: MushroomResult, session: string | null, hydrated: boolean, now: number, active = true, device?: string | null) {
    const evidence = qualifyCandidateNotice(result, session, now, device)
    const fresh = evidence.filter(item => !this.seen.some(old => sameNotice(old, item)))
    if (!hydrated) { this.seen.push(...fresh); return { notify: false, reason: 'history', names: [] as string[] } }
    if (!active) return { notify: false, reason: 'inactive', names: [] as string[] }
    if (!fresh.length) return { notify: false, reason: evidence.length ? 'duplicate' : 'insufficient_evidence', names: [] as string[] }
    if (now - this.lastAt < 60_000) return { notify: false, reason: 'throttled', names: [] as string[] }
    this.seen.push(...fresh)
    this.lastAt = now
    // The native channel uses the same fresh subset, not just record_id (a record may gain a second clue).
    let fingerprint = 2166136261
    for (const char of JSON.stringify(fresh.map(item => [item.element, item.x, item.y, item.width, item.height])))
      fingerprint = Math.imul(fingerprint ^ char.charCodeAt(0), 16777619) >>> 0
    return { notify: true, reason: 'qualified', key: `${session}:${result.record_id}:${fingerprint.toString(16)}`, names: [...new Set(fresh.map(item => item.name))] }
  }
}
