import { getDesktopApiToken } from './api'

export type MushroomElementType = 'fire' | 'crystal' | 'water' | 'poison' | 'electric'
/** The two bounded live-search policies exposed by the Finder UI. */
export type MushroomSearchMode = 'radar' | 'verified' | 'label'
export interface MushroomUserReview {
  status: 'confirmed' | 'dismissed'
  element: MushroomElementType | null
  source: 'user'
  reviewed_at: number
}
// Details can also retain out-of-scope colour/unknown classifications, so the
// item type stays open; verified target gates use MushroomElementType values.
export interface MushroomItem { label: string; size: string; type: string; family: string; target: boolean; confidence: number }
export interface MushroomIconCandidate { type: MushroomElementType; score: number; bbox: { x: number; y: number; width: number; height: number }; size_verified: false; template_id?: string }
export interface MushroomPendingCandidate {
  object_evidence?: Record<string, unknown>
  temporal_evidence?: Record<string, unknown>
  type?: string
  score?: number
  bbox?: { x?: number; y?: number; width?: number; height?: number }
  label?: string
  text?: string
  ocr_confidence?: number
  reason?: string
  candidate?: MushroomPendingCandidate
}
export interface MushroomReviewClue {
  bbox: { x: number; y: number; width: number; height: number }
  method: 'rimmed_marker_object_v1' | 'rimmed_marker_object_v2'
  review_only: true
  tap_allowed: false
  size_verified: false
  edge_clipped: boolean
  temporal_evidence: { method: 'same_epoch_mutual_review_v1'; consistent: true; frame_count: 2 }
}
export interface MushroomResult {
  outcome: 'found' | 'no_target' | 'unknown'; reason: string; screen_state: string
  items: MushroomItem[]; density_count: number | null; simulated: boolean
  coordinate?: { lat: number; lng: number }; coordinate_basis?: string
  city_name?: string; observed_at?: number; screenshot_hash?: string
  icon_candidates?: MushroomIconCandidate[]; detection_elapsed_ms?: number
  pending_candidates?: MushroomPendingCandidate[]
  review_clues?: MushroomReviewClue[]
  detector_rejected_candidates?: unknown[]
  candidate_failure?: unknown
  candidate_inspections?: unknown
  navigation_roundtrip_verified?: boolean
  map_navigation_verified?: boolean
  map_callout_binding_verified?: boolean
  map_detail_binding_verified?: boolean
  radar_observation_verified?: boolean
  map_refresh_changed?: boolean | null
  record_id?: string; point_id?: string; session_id?: string; device_udid?: string | null
  evidence_source?: string; image_dimensions?: { width: number; height: number }
  user_review?: MushroomUserReview | null
}
export interface MushroomMapBounds { south: number; west: number; north: number; east: number }
export interface MushroomReadiness {
  ready?: boolean; state?: string; code?: string; reason?: string
  session_id?: string; frame_hash?: string; width?: number; height?: number
  candidates?: MushroomIconCandidate[]; details_result?: MushroomResult | null
  udid?: string; capture?: { available?: boolean; mode?: string; reason?: string }
}
export interface MushroomRevisitResponse {
  request_id: string
  record_id: string
  device_udid: string
  coordinate: { lat: number; lng: number }
  reason: string
  gps_ack_at?: number
  position_sequence?: number
}
export interface MushroomPlan {
  plan_id: string; warnings: string[]
  cities: { id: string; name: string; lat: number; lng: number; density_source: string }[]
  points: { id: string; city_name: string; lat: number; lng: number; kind: string }[]
  limits: { max_points: number; max_duration_seconds: number }
}
export interface MushroomCheckpoint {
  plan?: MushroomPlan
  session_id?: string
  device_udid?: string | null
  state?: string
  reason?: string
  visited_point_ids?: string[]
  started_at?: number | null
  finished_at?: number | null
  elapsed_seconds?: number
  read_recovery_count?: number
  current_point?: MushroomStatus['current_point']
  current_point_phase?: MushroomStatus['current_point_phase']
  gps_write_attempts?: number
  updated_at?: number
  automatic_resume?: boolean
}
export interface MushroomStatus {
  revisit_operation?: { request_id?: string; record_id: string; device_udid: string; source_device_udid?: string;
    coordinate: { lat: number; lng: number }; state: string; gps_ack_at?: number;
    position_sequence?: number; reason?: string } | null
  state: string; reason: string; running: boolean; session_id: string | null
  /** Backend keeps this optional so older status payloads remain readable. */
  search_mode?: MushroomSearchMode | null
  updated_at?: number
  device_udid: string | null; dry_run: boolean; results: MushroomResult[]
  plan: MushroomPlan | null; visited_count: number; found_count: number; unknown_count: number
  current_point: { city_name: string; lat: number; lng: number; kind?: string; scan_pass?: number; base_point_id?: string } | null
  current_point_phase?: 'awaiting_gps' | 'gps_dispatching' | 'gps_sent_waiting_frame' | 'gps_delivery_uncertain' | 'observation_recorded' | null
  gps_write_attempts?: number
  started_at?: number | null
  finished_at?: number | null
  elapsed_seconds?: number
  remaining_seconds?: number | null
  duration_seconds?: number | null
  scan_phase?: 'preparing' | 'city_center' | 'city_surrounding' | 'revisit'
  cities_visited_count?: number
  candidate_count?: number
  review_observation_count?: number
  label_record_count?: number
  planned_point_count?: number
  planned_points_visited_count?: number
  read_recovery_count?: number
  last_recovery_reason?: string | null
  /** `recovering` is represented by state/reason; `waiting` is accepted from
   * transitional backends without changing the fail-closed UI behaviour. */
  read_recovery_state?: 'retrying' | 'recovered' | 'failed' | 'waiting' | null
  read_recovery_stage?: string | null
  read_recovery_until_scan_end?: boolean
  read_recovery_attempt?: number
  last_observation_at?: number | null
  valid_observation_count?: number
  diagnostic_error?: string | null
  last_progress_at?: number | null
  stage_elapsed_seconds?: number | null
  failure_reason?: string | null
  cleanup_reason?: string | null
  /** A live read/cleanup owner still fences the device after the scan task stops. */
  cleanup_pending?: boolean
  pending_read_count?: number
  lease_retained?: boolean
  capabilities: {
    offline_ocr: boolean; phone_observation: boolean; live_traversal_enabled: boolean
    requires_existing_controller?: boolean; managed_controller?: boolean
    live_channel_available?: boolean; icon_navigation_calibrated?: boolean
    map_icon_candidates?: boolean; real_target_accuracy_verified?: boolean
    automatic_join?: boolean; target_scope?: MushroomElementType[]
    calibrated_devices?: string[]
  }
  readiness?: MushroomReadiness | null
  controller_diagnostics?: {
    controller_stage?: string; controller_error?: string; controller_last_error?: string
    controller_transport?: string; controller_wait_reason?: string | null; controller_elapsed_seconds?: number
    capture?: { width?: number; height?: number; source?: string; blank?: boolean }
    map_stability?: { attempts?: number; valid_map_count?: number; last_screen_state?: string | null; last_map_reason?: string | null; result?: string }
  }
  calibration_action_pending?: boolean
  operation_busy?: boolean
  capture?: { state?: string; available?: boolean; mode?: string; reason?: string }
}

/**
 * Public start request. `search_mode` intentionally remains optional for
 * callers that predate the radar/verified split; the backend default is
 * verified. New UI flows always send their selected mode explicitly.
 */
export interface MushroomStartRequest {
  plan_id?: string
  udid?: string | null
  dry_run?: boolean
  confirmed?: true
  acknowledge_gps_risk?: boolean
  settle_seconds?: number
  max_unknown_streak?: number
  search_mode?: MushroomSearchMode
}

/** Read-only: when the phone controller's free 7-day signature expires. */
export interface MushroomRunnerProfile {
  status: 'ok' | 'expiring' | 'expired' | 'unknown'
  expires_at?: number
  seconds_left?: number
  reason?: string
}

export function parseMushroomCities(text: string) {
  const lines = text.split(/\r?\n/).map(x => x.trim()).filter(Boolean)
  if (!lines.length || lines.length > 100) throw new Error('請輸入 1～100 個城市／候選點。')
  return lines.map((line, index) => {
    const parts = line.split(/[,，\t]/).map(x => x.trim())
    if (parts.length !== 3 || !parts[0] || parts[0].length > 100) throw new Error(`第 ${index + 1} 行格式：名稱,緯度,經度`)
    const numeric = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/
    if (!numeric.test(parts[1]) || !numeric.test(parts[2])) throw new Error(`第 ${index + 1} 行座標無效。`)
    const lat = Number(parts[1]), lng = Number(parts[2])
    if (!Number.isFinite(lat) || !Number.isFinite(lng) || Math.abs(lat) > 90 || Math.abs(lng) > 180) throw new Error(`第 ${index + 1} 行座標超出範圍。`)
    return { name: parts[0], lat, lng }
  })
}

/** A received HTTP rejection, distinct from an unconfirmed transport outcome. */
export class MushroomApiError extends Error {
  readonly status: number
  constructor(code: string, status: number) {
    super(code)
    this.name = 'MushroomApiError'
    this.status = status
  }
}

// Only audited start admission failures prove this request did not start a scan.
// A generic HTTP error (including 409) is not evidence that device work ended.
const START_ADMISSION_REJECTIONS = new Set([
  'saved_route_checkpoint_present', 'simulation_not_idle', 'route_start_pending',
  'group_recovery_or_route_held', 'petal_automation_busy', 'cooldown_active',
  'device_not_connected', 'device_automation_busy', 'mushroom_busy',
  'map_navigation_not_calibrated', 'plan_changed', 'confirmation_required',
  'invalid_search_mode', 'invalid_scan_limits', 'gps_risk_acknowledgment_required',
  'device_not_allowed',
])

export function mushroomStartNeedsStatusCheck(error: unknown, startDispatched: boolean): boolean {
  if (!startDispatched) return false
  if (!(error instanceof MushroomApiError)) return true
  if (error.status === 422 && error.message.startsWith('request_invalid:')) return false
  return !(error.status >= 400 && error.status < 500 && START_ADMISSION_REJECTIONS.has(error.message))
}

const BASE = window.electronAPI?.getDesktopApiConfig?.()?.baseUrl || 'http://127.0.0.1:8777'
const CALIBRATION_TIMEOUT_MS = 60_000
async function call<T>(path: string, body?: unknown, signal?: AbortSignal, timeoutMs = 20_000): Promise<T> {
  const headers = new Headers()
  const token = getDesktopApiToken()
  if (token) headers.set('X-LocWarp-Desktop-Token', token)
  if (body !== undefined) headers.set('Content-Type', 'application/json')
  let response: Response
  try {
    response = await fetch(`${BASE}/api/mushrooms/${path}`, {
      method: body === undefined ? 'GET' : 'POST', headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      // A caller's cancellation signal must not remove the request deadline.
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)]) : AbortSignal.timeout(timeoutMs),
    }) // One attempt only: uncertain writes are never replayed.
  } catch (exception) {
    // The backend may still finish a calibration action after the client-side
    // 60-second wait. Surface the same closed reason as the API's 409 so the
    // UI disables retries and asks the user to inspect status instead.
    const name = (exception as Error)?.name
    if (!signal && timeoutMs === CALIBRATION_TIMEOUT_MS && (name === 'AbortError' || name === 'TimeoutError')) {
      throw new Error('calibration_action_pending_check_status')
    }
    throw exception
  }
  const result = await response.json()
  if (response.status === 422 && Array.isArray(result?.detail)) {
    // Field names only: validation inputs can include coordinates or user data.
    const fields = result.detail.slice(0, 5).map((issue: { loc?: unknown }) =>
      Array.isArray(issue?.loc) ? issue.loc.filter(part => typeof part === 'string').join('.') : 'request')
    throw new MushroomApiError(`request_invalid:${path}:${fields.join(',')}`, response.status)
  }
  if (!response.ok) throw new MushroomApiError(
    typeof result?.detail?.code === 'string' ? result.detail.code : `HTTP ${response.status}`, response.status)
  return result as T
}
const calibrationCall = <T>(path: string, body: unknown) => call<T>(path, body, undefined, CALIBRATION_TIMEOUT_MS)
export const mushroomApi = {
  cities: (bounds: MushroomMapBounds | number[]) => {
    const values = Array.isArray(bounds)
      ? bounds
      : [bounds.south, bounds.west, bounds.north, bounds.east]
    return call<{ cities: { name: string; lat: number; lng: number }[]; available_count: number; cached: boolean }>('cities', { bounds: values, max_cities: 100, confirmed: true })
  },
  status: (signal?: AbortSignal) => call<MushroomStatus>('status', undefined, signal, 4000),
  runnerProfile: (udid: string, signal?: AbortSignal) =>
    call<MushroomRunnerProfile>(`runner-profile?udid=${encodeURIComponent(udid)}`, undefined, signal, 8000),
  history: (signal?: AbortSignal) => call<{ records: MushroomResult[]; checkpoint?: MushroomCheckpoint | null }>('history', undefined, signal, 8000),
  review: (record_id: string, status: 'confirmed' | 'dismissed' | 'unreviewed', element: MushroomElementType | null = null) =>
    call<MushroomResult>('review', { record_id, status, element, confirmed: true }),
  restorePlan: () => call<MushroomStatus>('restore-plan', { confirmed: true }),
  authorizeDevice: (udid: string) => call<{ udids: string[] }>('devices/authorize', { udid }),
  prepare: (udid: string) => call<MushroomStatus>('prepare', { udid, confirmed: true }),
  calibrationRefresh: (session_id: string) => calibrationCall<MushroomStatus>('calibration/refresh', { session_id, confirmed: true }),
  calibrationProbe: (body: { session_id: string; frame_hash: string; candidate_index: number; confirmed: true }) => calibrationCall<MushroomStatus>('calibration/probe', body),
  calibrationManualProbe: (body: { session_id: string; frame_hash: string; x: number; y: number; confirmed: true }) => calibrationCall<MushroomStatus>('calibration/manual-probe', body),
  calibrationReturn: (body: { session_id: string; frame_hash: string; x: number; y: number; confirmed: true }) => calibrationCall<MushroomStatus>('calibration/return', body),
  frame: async (sessionId: string, signal?: AbortSignal): Promise<Blob> => {
    const headers = new Headers()
    const token = getDesktopApiToken()
    if (token) headers.set('X-LocWarp-Desktop-Token', token)
    const response = await fetch(`${BASE}/api/mushrooms/frame/${encodeURIComponent(sessionId)}`, {
      headers, signal: signal || AbortSignal.timeout(20_000),
    })
    if (!response.ok) {
      let detail: any = null
      try { detail = await response.json() } catch { /* non-JSON error */ }
      throw new Error(detail?.detail?.code || `HTTP ${response.status}`)
    }
    return response.blob()
  },
  preview: (cities: ReturnType<typeof parseMushroomCities>, options: object) => call<MushroomPlan>('preview', { cities, options }),
  start: (body: MushroomStartRequest) => call<MushroomStatus>('start', body),
  inspectPhone: (udid: string) => call<MushroomStatus>('inspect-phone', { udid, confirmed: true }),
  control: (action: 'pause' | 'resume' | 'stop', session_id: string) => call<MushroomStatus>(action, { session_id }),
  reconcileRevisit: (body: { udid: string; request_id: string }) => call<NonNullable<MushroomStatus['revisit_operation']>>('revisit/reconcile', body),
  revisit: (body: { request_id: string; selectedUDID: string; record_id: string; confirmed: true; acknowledge_gps_risk: true }) => call<MushroomRevisitResponse>('revisit', {
    request_id: body.request_id,
    udid: body.selectedUDID,
    record_id: body.record_id,
    confirmed: body.confirmed,
    acknowledge_gps_risk: body.acknowledge_gps_risk,
  }),
  evidenceUrl: (recordId: string) => `${BASE}/api/mushrooms/evidence/${encodeURIComponent(recordId)}`,
  evidence: async (recordId: string, signal?: AbortSignal): Promise<Blob> => {
    const headers = new Headers()
    const token = getDesktopApiToken()
    if (token) headers.set('X-LocWarp-Desktop-Token', token)
    const response = await fetch(`${BASE}/api/mushrooms/evidence/${encodeURIComponent(recordId)}`, {
      headers, signal: signal || AbortSignal.timeout(20_000),
    })
    if (!response.ok) {
      let detail: any = null
      try { detail = await response.json() } catch { /* non-JSON error */ }
      throw new Error(detail?.detail?.code || `HTTP ${response.status}`)
    }
    return response.blob()
  },
  inspect: async (file: File, coordinate?: { lat: number; lng: number }, mode: 'auto' | 'map' | 'details' = 'auto'): Promise<MushroomResult> => {
    if (!['image/png', 'image/jpeg'].includes(file.type) || file.size > 12 * 1024 * 1024) throw new Error('請選擇 12 MB 以下 PNG／JPEG。')
    const headers = new Headers({ 'Content-Type': file.type })
    const token = getDesktopApiToken()
    if (token) headers.set('X-LocWarp-Desktop-Token', token)
    const query = `?mode=${mode}` + (coordinate ? `&lat=${coordinate.lat}&lng=${coordinate.lng}` : '')
    const response = await fetch(`${BASE}/api/mushrooms/inspect${query}`, { method: 'POST', headers, body: file, signal: AbortSignal.timeout(40_000) })
    const result = await response.json()
    if (!response.ok) throw new MushroomApiError(
    typeof result?.detail?.code === 'string' ? result.detail.code : `HTTP ${response.status}`, response.status)
    return result
  },
}
