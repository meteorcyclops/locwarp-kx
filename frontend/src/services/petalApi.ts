import { getDesktopApiToken } from './api'

/** The only phone calibrated for the experimental petal assistant. */
export const PETAL_DEVICE_UDID = '00008000-0000000000000001'
export const PETAL_DEVICE_NAME = 'My iPhone'

/** Default queue uses ordinary flowers; special flowers require explicit addition. */
export const PETAL_FLOWER_ORDER = ['white', 'yellow', 'red', 'blue'] as const
export const PETAL_THRESHOLD = 5
export const PETAL_STATUS_PATH = '/api/petals/status'
export const PETAL_START_PATH = '/api/petals/start'
export const PETAL_STOP_PATH = '/api/petals/stop'
export const PETAL_CATALOG_SCAN_PATH = '/api/petals/catalog/scan'
export const PETAL_QUEUE_PATH = '/api/petals/queue'
export const PETAL_RUNNER_PATH = '/api/petals/runner'
export const PETAL_RUNNER_RENEW_PATH = '/api/petals/runner/renew'
export const PETAL_COUNT_TTL_SECONDS = 43_200

const MAX_PROTOCOL_QUEUE_ENTRIES = 240
const MAX_PROTOCOL_IDENTIFIER_LENGTH = 128
const MAX_PROTOCOL_COUNT = 1_000_000
const MAX_PROTOCOL_SECONDS = 1_000_000_000
const MAX_PROTOCOL_TIMESTAMP = 10_000_000_000

const FLOWER_ALIASES: Record<string, PetalFlower> = {
  white: 'white',
  yellow: 'yellow',
  red: 'red',
  blue: 'blue',
  '白花': 'white',
  '黃色花瓣': 'yellow',
  '黃花': 'yellow',
  '紅色花瓣': 'red',
  '紅花': 'red',
  '藍色花瓣': 'blue',
  '藍花': 'blue',
  '白色花瓣': 'white',
}

export type PetalFlower = (typeof PETAL_FLOWER_ORDER)[number]
export type PetalState =
  | 'off'
  | 'starting'
  | 'watching'
  | 'waiting'
  | 'switching'
  | 'verifying'
  | 'stopping'
  | 'needs_attention'

export interface PetalEvent {
  at: number
  reason: string
}

export interface PetalDiagnosticEntry {
  code: string
  flower: string | null
}

export interface PetalCatalogEntry {
  id: string
  name: string
  ordinary: boolean
  count: number | null
  confidence: number | null
  observed_at: number | null
  /** Identity and count are separate gates; verified is only a compatibility summary. */
  identity_verified: boolean
  count_verified: boolean
  /** True when the count is older than the backend's catalog TTL. */
  count_stale: boolean
  /** False means the prior evidence was not observed during the current scan. */
  current: boolean | null
  verified: boolean
  location: PetalCatalogLocation | null
}

export interface PetalCatalogLocation {
  page_index: number | null
  /** Additive aliases emitted by the row/slot ledger. */
  page?: number | null
  view_rank: number | null
  row?: number | null
  column?: number | null
  label_y: number | null
  neighbor_names: string[]
  scan_id: string | null
  evidence_at: number | null
}

export interface PetalCatalogUnresolvedSlot {
  /** Logical row/column evidence; null means the worker could not prove it. */
  row: number | null
  column: number | null
  page: number | null
  state: string | null
  name: string | null
  /** Optional legacy position evidence retained for a mixed-version worker. */
  page_index: number | null
  view_rank: number | null
  label_y: number | null
  neighbor_names: string[]
  scan_id: string | null
  evidence_at: number | null
}

export interface PetalCatalogCoverageView {
  page: number
  offset: number
  anchors: string[]
}

export interface PetalCatalogCoverage {
  scan_id: string | null
  top_confirmed: boolean | null
  bottom_confirmed: boolean | null
  slot_evidence: boolean | null
  seen_slots: number
  recognized_slots: number
  empty_slots: number
  continuity_gaps: number
  unresolved_slots: PetalCatalogUnresolvedSlot[]
  views: PetalCatalogCoverageView[]
  pages_seen: number
  evidence_at: number | null
  /** Backend-derived summary; UI still re-checks the proof fields. */
  complete: boolean
}

export interface PetalCatalog {
  state: 'idle' | 'scanning' | 'complete' | 'partial' | 'failed'
  reason: string | null
  page_count: number
  updated_at: number | null
  /** Age of the persisted catalog snapshot, when the backend can prove it. */
  age_seconds: number | null
  /** Most recent live inventory merge, separate from the scan timestamp. */
  live_updated_at: number | null
  entries: PetalCatalogEntry[]
  scan_id: string | null
  coverage: PetalCatalogCoverage
}

export interface PetalQueueEntry {
  flower_id: string
  reserve: number
}

export interface PetalQueue {
  revision: number
  entries: PetalQueueEntry[]
  repeat: boolean
  applied_revision: number | null
}

export const PETAL_QUEUE_PROGRESS_STATES = [
  'current', 'ready', 'low', 'empty', 'skipped', 'not_found', 'unknown',
] as const
export type PetalQueueProgressState = (typeof PETAL_QUEUE_PROGRESS_STATES)[number]

export interface PetalQueueProgressEntry {
  flower_id: string
  state: PetalQueueProgressState
  last_count: number | null
  observed_at: number | null
}

export interface PetalQueueLocateProgress {
  target: string
  elapsed: number
  budget: number
}

export interface PetalQueueProgress {
  current: string | null
  next: string | null
  position: number | null
  total: number
  locate: PetalQueueLocateProgress | null
  entries: PetalQueueProgressEntry[]
  finished: boolean
}

/** Closed controller telemetry enums shared by the backend diagnostics API. */
export const PETAL_CONTROLLER_STAGES = [
  'native_tunnel', 'identity', 'controller_probe', 'runner_config', 'runner_start', 'runner_wait', 'wda_ready',
  'foreground', 'session', 'screen', 'ready', 'cleanup',
] as const
export type PetalControllerStage = (typeof PETAL_CONTROLLER_STAGES)[number]

export const PETAL_CONTROLLER_ERRORS = [
  'timeout', 'device_not_found', 'runner_missing', 'runner_exited',
  'connection_refused', 'connection_lost', 'permission_denied',
  'invalid_response', 'empty_response', 'relay_unavailable', 'testmanagerd_unavailable', 'runner_signature_invalid', 'unknown',
] as const
export type PetalControllerError = (typeof PETAL_CONTROLLER_ERRORS)[number]

export const PETAL_CONTROLLER_TRANSPORTS = ['native_rsd', 'wifi_worker_rsd'] as const
export type PetalControllerTransport = (typeof PETAL_CONTROLLER_TRANSPORTS)[number]

export const PETAL_CONTROLLER_CLEANUP_ERRORS = ['cleanup_unverified'] as const
export type PetalControllerCleanupError = (typeof PETAL_CONTROLLER_CLEANUP_ERRORS)[number]

export const PETAL_CONTROLLER_WAIT_REASONS = ['waiting_for_game_foreground', 'waiting_for_device_unlock'] as const
export type PetalControllerWaitReason = (typeof PETAL_CONTROLLER_WAIT_REASONS)[number]

/** Runner signing (backend core/runner_renewal.py and core/mushroom_runner_profile.py). */
export const PETAL_RUNNER_PROFILE_STATES = ['ok', 'expiring', 'expired', 'unknown'] as const
export type PetalRunnerProfileState = (typeof PETAL_RUNNER_PROFILE_STATES)[number]
export const PETAL_RUNNER_RENEWAL_STATES = ['idle', 'running', 'succeeded', 'failed'] as const
export type PetalRunnerRenewalState = (typeof PETAL_RUNNER_RENEWAL_STATES)[number]
export const PETAL_RUNNER_RENEWAL_STEPS = ['preparing', 'building', 'installing', 'verifying'] as const
export type PetalRunnerRenewalStep = (typeof PETAL_RUNNER_RENEWAL_STEPS)[number]
export const PETAL_RUNNER_RENEWAL_ERRORS = [
  'xcode_missing', 'source_missing', 'team_missing', 'assistant_running', 'mushroom_running',
  'account_signin_required', 'signing_failed', 'build_failed', 'profile_unreadable',
  'not_extended', 'device_not_in_profile', 'device_unreachable', 'device_locked',
  'install_failed', 'timeout', 'cancelled', 'unknown',
] as const
export type PetalRunnerRenewalError = (typeof PETAL_RUNNER_RENEWAL_ERRORS)[number]

export interface PetalRunnerProfile {
  status: PetalRunnerProfileState
  expires_at: number | null
}

export interface PetalRunnerRenewal {
  state: PetalRunnerRenewalState
  step: PetalRunnerRenewalStep | null
  error: PetalRunnerRenewalError | null
  started_at: number | null
  finished_at: number | null
  expires_at: number | null
  ready: boolean
  unavailable_reason: PetalRunnerRenewalError | null
  last_expires_at: number | null
}

export interface PetalRunnerInfo {
  profile: PetalRunnerProfile
  renewal: PetalRunnerRenewal
}

/**
 * Read-only evidence attached to a petal status.  Every field is optional at
 * the wire boundary, but normalization gives the panel one stable shape so a
 * partial worker line can never make the diagnostics card throw.
 */
export interface PetalDiagnostics {
  issues: PetalDiagnosticEntry[]
  skipped: PetalDiagnosticEntry[]
  frame_age_seconds: number | null
  planting: boolean | null
  observation_only: boolean | null
  needs_manual_check: boolean | null
  header_remaining: number | null
  wait_elapsed_seconds: number | null
  retry_in_seconds: number | null
  recovery_attempt: number | null
  max_recovery_attempts: number | null
  /** Bounded catalog scan progress; unknown/new phases remain nullable. */
  scan_phase: string | null
  scan_page: number | null
  scan_retry: number | null
  scan_max_retries: number | null
  scan_frame_names_changed: boolean | null
  scan_frame_max_y_delta: number | null
  scan_frame_count_before: number | null
  scan_frame_count_after: number | null
  /** Unix seconds when this diagnostic snapshot was emitted by the worker. */
  updated_at: number | null
  source: string | null
  target: string | null
  action: string | null
  action_stage: string | null
  ack_at: number | null
  controller_stage: PetalControllerStage | null
  controller_error: PetalControllerError | null
  controller_transport: PetalControllerTransport | null
  controller_elapsed_seconds: number | null
  controller_cleanup_error: PetalControllerCleanupError | null
  controller_last_error: PetalControllerError | null
  controller_wait_reason: PetalControllerWaitReason | null
  /** Reconnect attempt within the current reconnect episode (worker RECONNECT_*). */
  controller_reconnect_attempt: number | null
  capture_seconds: number | null
  ocr_seconds: number | null
  total_seconds: number | null
  action_fresh: boolean | null
  observation_fresh: boolean | null
  selection_before: string | null
  selection_after: string | null
  /** Bounded queue execution progress; absent on older workers. */
  queue_progress: PetalQueueProgress | null
}

export interface PetalStatus {
  available: boolean
  unavailable_reason: string | null
  device_udid: string
  device_name: typeof PETAL_DEVICE_NAME | string
  state: PetalState
  enabled: boolean
  worker_running: boolean | null
  restart_ready: boolean | null
  reason: string
  current_flower: string | null
  remaining: number | null
  inventory: Record<string, number | null>
  observed_at: number | null
  last_switch_at: number | null
  switch_count: number
  events: PetalEvent[]
  threshold: number
  order: string[]
  session_id: string | null
  diagnostics: PetalDiagnostics
  catalog: PetalCatalog
  queue: PetalQueue | null
  planting_rate: PetalPlantingRate
}

/** Measured petals per minute (backend core/petal_rate.py). */
export interface PetalPlantingSpeed {
  speed_mps: number
  per_minute: number
  minutes: number
}

export interface PetalPlantingRate {
  per_minute: number | null
  window_seconds: number | null
  speed_mps: number | null
  by_speed: PetalPlantingSpeed[]
}

export class PetalApiError extends Error {
  readonly status?: number
  readonly code?: string
  readonly detail?: unknown

  constructor(message: string, options: { status?: number; code?: string; detail?: unknown } = {}) {
    super(message)
    this.name = 'PetalApiError'
    this.status = options.status
    this.code = options.code
    this.detail = options.detail
  }
}

const FALLBACK_API = 'http://127.0.0.1:8777'

function getApiBaseUrl(): string {
  try {
    const configured = window.electronAPI?.getDesktopApiConfig?.()?.baseUrl
    if (configured) return configured.replace(/\/$/, '')
  } catch {
    // Browser-only fallback; this also keeps the API usable in Vite preview.
  }
  return FALLBACK_API
}

function authenticatedHeaders(): Headers {
  const headers = new Headers({
    Accept: 'application/json',
    'Content-Type': 'application/json',
  })
  const token = getDesktopApiToken()
  if (token) headers.set('X-LocWarp-Desktop-Token', token)
  return headers
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

function stringOrNull(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null
}

function canonicalFlower(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const normalized = value.trim()
  if (normalized.length === 0) return null
  return FLOWER_ALIASES[normalized] ?? normalized
}

export function petalFlowerMatches(left: string | null | undefined, right: string | null | undefined): boolean {
  const normalized = canonicalFlower(left)
  return normalized !== null && normalized === canonicalFlower(right)
}

function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function nonNegativeNumberOrNull(value: unknown): number | null {
  const number = numberOrNull(value)
  return number !== null && number >= 0 ? number : null
}

function nonNegativeIntegerOrNull(value: unknown): number | null {
  const number = nonNegativeNumberOrNull(value)
  return number !== null && Number.isInteger(number) ? number : null
}

function boundedNonNegativeNumberOrNull(value: unknown, maximum: number): number | null {
  const number = nonNegativeNumberOrNull(value)
  return number !== null && number <= maximum ? number : null
}

function safeProtocolIdentifier(value: unknown): string | null {
  const identifier = trimmedStringOrNull(value)
  if (!identifier || identifier.length > MAX_PROTOCOL_IDENTIFIER_LENGTH) return null
  return /[\u0000-\u001f\u007f]/.test(identifier) ? null : identifier
}

function optionalBoolean(value: unknown): boolean | null {
  return value === true || value === false ? value : null
}

function trimmedStringOrNull(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const result = value.trim()
  return result.length > 0 ? result : null
}

function safeCatalogIdentifier(value: unknown): string | null {
  const identifier = trimmedStringOrNull(value)
  return identifier !== null && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$/.test(identifier)
    ? identifier : null
}

function safeCatalogNeighborNames(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  const seen = new Set<string>()
  return value.flatMap((item) => {
    const name = trimmedStringOrNull(item)
    if (!name || name.length > 64 || seen.has(name)) return []
    seen.add(name)
    return [name]
  }).slice(0, 8)
}

function safeCatalogLocation(value: unknown): PetalCatalogLocation | null {
  const record = asRecord(value)
  if (!record) return null
  const pageIndex = nonNegativeIntegerOrNull(record.page_index ?? record.page)
  const viewRank = nonNegativeIntegerOrNull(record.view_rank ?? record.row ?? record.rank ?? record.view)
  const labelY = numberOrNull(record.label_y)
  const column = nonNegativeIntegerOrNull(record.column)
  return {
    page_index: pageIndex !== null && pageIndex <= 160 ? pageIndex : null,
    page: pageIndex !== null && pageIndex <= 160 ? pageIndex : null,
    view_rank: viewRank !== null && viewRank <= 240 ? viewRank : null,
    row: viewRank !== null && viewRank <= 240 ? viewRank : null,
    column: column !== null && column <= 2 ? column : null,
    label_y: labelY !== null && labelY >= 0 && labelY <= 1 ? labelY : null,
    neighbor_names: safeCatalogNeighborNames(record.neighbor_names),
    scan_id: safeCatalogIdentifier(record.scan_id),
    evidence_at: nonNegativeNumberOrNull(record.evidence_at),
  }
}

function safeCatalogSlotState(value: unknown): string | null {
  const state = trimmedStringOrNull(value)
  return state !== null && /^[a-z][a-z0-9_-]{0,31}$/.test(state) ? state : null
}

function safeCatalogSlotName(value: unknown): string | null {
  const name = trimmedStringOrNull(value)
  return name !== null && name.length <= 64 ? name : null
}

function safeCatalogUnresolvedSlot(
  value: unknown,
  defaults: { scan_id: string | null; evidence_at: number | null } = { scan_id: null, evidence_at: null },
): PetalCatalogUnresolvedSlot | null {
  const record = asRecord(value)
  if (!record) return null
  const location = safeCatalogLocation(record)
  const page = nonNegativeIntegerOrNull(record.page ?? record.page_index)
  const row = nonNegativeIntegerOrNull(record.row ?? record.view_rank)
  const column = nonNegativeIntegerOrNull(record.column)
  return {
    row: row !== null && row <= 240 ? row : location?.row ?? null,
    column: column !== null && column <= 2 ? column : location?.column ?? null,
    page: page !== null && page <= 160 ? page : location?.page ?? location?.page_index ?? null,
    state: safeCatalogSlotState(record.state),
    name: safeCatalogSlotName(record.name),
    page_index: location?.page_index ?? null,
    view_rank: location?.view_rank ?? null,
    label_y: location?.label_y ?? null,
    neighbor_names: location?.neighbor_names ?? [],
    scan_id: location?.scan_id ?? defaults.scan_id,
    evidence_at: location?.evidence_at ?? defaults.evidence_at,
  }
}

function safeCatalogViews(value: unknown): PetalCatalogCoverageView[] {
  if (!Array.isArray(value)) return []
  return value.flatMap((item) => {
    const record = asRecord(item)
    const page = nonNegativeIntegerOrNull(record?.page ?? record?.page_index)
    const offset = nonNegativeIntegerOrNull(record?.offset)
    if (page === null || page > 160 || offset === null || offset > 1_000_000) return []
    return [{ page, offset, anchors: safeCatalogNeighborNames(record?.anchors ?? record?.neighbor_names) }]
  }).slice(0, 160)
}

function safeCatalogCoverage(value: unknown): PetalCatalogCoverage {
  const record = asRecord(value) ?? {}
  const coverageScanId = safeCatalogIdentifier(record.scan_id)
  const coverageEvidenceAt = nonNegativeNumberOrNull(record.evidence_at)
  const unresolvedSlots = Array.isArray(record.unresolved_slots)
    ? record.unresolved_slots.flatMap((item) => {
      const slot = safeCatalogUnresolvedSlot(item, { scan_id: coverageScanId, evidence_at: coverageEvidenceAt })
      return slot ? [slot] : []
    }).slice(0, 240)
    : []
  const pagesValue = nonNegativeIntegerOrNull(record.pages_seen)
  const pagesSeen = pagesValue !== null
    ? Math.min(160, pagesValue)
    : Array.isArray(record.pages_seen)
      ? Math.min(160, record.pages_seen.filter((item) => nonNegativeIntegerOrNull(item) !== null).length)
      : 0
  return {
    scan_id: coverageScanId,
    top_confirmed: optionalBoolean(record.top_confirmed),
    bottom_confirmed: optionalBoolean(record.bottom_confirmed),
    slot_evidence: optionalBoolean(record.slot_evidence),
    seen_slots: Math.min(1_000_000, nonNegativeIntegerOrNull(record.seen_slots) ?? 0),
    recognized_slots: Math.min(1_000_000, nonNegativeIntegerOrNull(record.recognized_slots) ?? 0),
    empty_slots: Math.min(1_000_000, nonNegativeIntegerOrNull(record.empty_slots) ?? 0),
    continuity_gaps: Math.min(160, nonNegativeIntegerOrNull(record.continuity_gaps) ?? 0),
    unresolved_slots: unresolvedSlots,
    views: safeCatalogViews(record.views),
    pages_seen: pagesSeen,
    evidence_at: coverageEvidenceAt,
    complete: record.complete === true,
  }
}

/** Backend diagnostic tokens are closed to short protocol-safe values. */
function safeScanPhase(value: unknown): string | null {
  const phase = trimmedStringOrNull(value)
  return phase !== null && /^[a-z0-9][a-z0-9_.:-]{0,63}$/.test(phase) ? phase : null
}

function safeControllerStage(value: unknown): PetalControllerStage | null {
  return typeof value === 'string' && PETAL_CONTROLLER_STAGES.includes(value as PetalControllerStage)
    ? value as PetalControllerStage
    : null
}

function safeControllerError(value: unknown): PetalControllerError | null {
  return typeof value === 'string' && PETAL_CONTROLLER_ERRORS.includes(value as PetalControllerError)
    ? value as PetalControllerError
    : null
}

function safeControllerTransport(value: unknown): PetalControllerTransport | null {
  return typeof value === 'string' && PETAL_CONTROLLER_TRANSPORTS.includes(value as PetalControllerTransport)
    ? value as PetalControllerTransport
    : null
}

function safeControllerCleanupError(value: unknown): PetalControllerCleanupError | null {
  return typeof value === 'string' && PETAL_CONTROLLER_CLEANUP_ERRORS.includes(value as PetalControllerCleanupError)
    ? value as PetalControllerCleanupError
    : null
}

function safeControllerWaitReason(value: unknown): PetalControllerWaitReason | null {
  return typeof value === 'string' && PETAL_CONTROLLER_WAIT_REASONS.includes(value as PetalControllerWaitReason)
    ? value as PetalControllerWaitReason
    : null
}

function safeState(value: unknown): PetalState {
  const states: PetalState[] = [
    'off', 'starting', 'watching', 'waiting', 'switching',
    'verifying', 'stopping', 'needs_attention',
  ]
  return typeof value === 'string' && states.includes(value as PetalState)
    ? value as PetalState
    : 'off'
}

function safeEvents(value: unknown): PetalEvent[] {
  if (!Array.isArray(value)) return []
  return value.flatMap((item) => {
    const record = asRecord(item)
    const at = numberOrNull(record?.at)
    const reason = typeof record?.reason === 'string' ? record.reason : null
    return at !== null && reason !== null ? [{ at, reason }] : []
  })
}

function safeInventory(value: unknown): Record<string, number | null> {
  const record = asRecord(value)
  if (!record) return {}
  return Object.fromEntries(
    Object.entries(record).map(([name, count]) => {
      // Some worker/service versions expose a card object rather than the
      // bare count.  Treat every other shape as unknown; never coerce it to 0.
      const card = asRecord(count)
      const rawCount = card ? card.count : count
      return [canonicalFlower(name) ?? name, nonNegativeIntegerOrNull(rawCount)]
    }),
  )
}

function safeDiagnosticEntries(value: unknown): PetalDiagnosticEntry[] {
  if (!Array.isArray(value)) return []
  return value.flatMap((item) => {
    const record = asRecord(item)
    const code = trimmedStringOrNull(typeof item === 'string' ? item : record?.code)
    if (!code) return []
    return [{ code, flower: canonicalFlower(record?.flower) }]
  })
}

export function normalizePetalCatalog(value: unknown): PetalCatalog {
  const record = asRecord(value) ?? {}
  const states: PetalCatalog['state'][] = ['idle', 'scanning', 'complete', 'partial', 'failed']
  const coverage = safeCatalogCoverage(record.coverage)
  const scanId = safeCatalogIdentifier(record.scan_id) ?? coverage.scan_id
  const seen = new Set<string>()
  const entries: PetalCatalogEntry[] = Array.isArray(record.entries) ? record.entries.flatMap((item) => {
    const entry = asRecord(item)
    const id = trimmedStringOrNull(entry?.id)
    const name = trimmedStringOrNull(entry?.name)
    if (!id || !name || seen.has(id)) return []
    seen.add(id)
    const confidence = nonNegativeNumberOrNull(entry?.confidence)
    const hasIdentityEvidence = typeof entry?.identity_verified === 'boolean'
    const hasCountEvidence = typeof entry?.count_verified === 'boolean'
    const identityVerified = hasIdentityEvidence ? entry?.identity_verified === true : entry?.verified === true
    const current = optionalBoolean(entry?.current)
    const count = nonNegativeIntegerOrNull(entry?.count)
    const countStale = entry?.count_stale === true || current === false
    const countVerified = !countStale
      && (hasCountEvidence ? entry?.count_verified === true : entry?.verified === true)
      && count !== null
    const verified = entry?.verified === true && identityVerified && countVerified && !countStale
    return [{
      id, name,
      ordinary: entry?.ordinary === true,
      count,
      confidence: confidence !== null && confidence <= 1 ? confidence : null,
      observed_at: nonNegativeNumberOrNull(entry?.observed_at),
      identity_verified: identityVerified,
      count_verified: countVerified,
      count_stale: countStale,
      current,
      verified,
      location: safeCatalogLocation(entry?.location),
    }]
  }) : []
  return {
    state: states.includes(record.state as PetalCatalog['state']) ? record.state as PetalCatalog['state'] : 'idle',
    reason: trimmedStringOrNull(record.reason),
    page_count: nonNegativeIntegerOrNull(record.page_count) ?? 0,
    updated_at: nonNegativeNumberOrNull(record.updated_at),
    age_seconds: boundedNonNegativeNumberOrNull(record.age_seconds, MAX_PROTOCOL_SECONDS),
    live_updated_at: boundedNonNegativeNumberOrNull(record.live_updated_at, MAX_PROTOCOL_TIMESTAMP),
    scan_id: scanId,
    coverage: {
      ...coverage,
      scan_id: coverage.scan_id ?? scanId,
    },
    entries,
  }
}

export function normalizePetalQueue(value: unknown): PetalQueue | null {
  const record = asRecord(value)
  const revision = nonNegativeIntegerOrNull(record?.revision)
  if (!record || revision === null || !Array.isArray(record.entries)) return null
  const seen = new Set<string>()
  if (record.entries.length > MAX_PROTOCOL_QUEUE_ENTRIES) return null
  const entries: PetalQueueEntry[] = []
  for (const item of record.entries) {
    const entry = asRecord(item)
    const flowerId = safeProtocolIdentifier(entry?.flower_id)
    const reserve = nonNegativeIntegerOrNull(entry?.reserve)
    // A malformed queue must not become a smaller, apparently valid queue.
    if (!flowerId || reserve === null || reserve > 10_000 || seen.has(flowerId)) return null
    seen.add(flowerId)
    entries.push({ flower_id: flowerId, reserve })
  }
  if (typeof record.repeat !== 'boolean') return null
  return {
    revision, entries, repeat: record.repeat,
    applied_revision: nonNegativeIntegerOrNull(record.applied_revision),
  }
}

function safeQueueProgressState(value: unknown): PetalQueueProgressState | null {
  return typeof value === 'string' && PETAL_QUEUE_PROGRESS_STATES.includes(value as PetalQueueProgressState)
    ? value as PetalQueueProgressState
    : null
}

function safeQueueProgressFlower(value: unknown): string | null {
  // Queue progress IDs come from the backend catalog and are opaque. Keep the
  // server's canonical spelling so Chinese catalog IDs match queue rows;
  // aliases remain a comparison/label concern only.
  return safeProtocolIdentifier(value)
}

function safeQueueProgress(value: unknown): PetalQueueProgress | null {
  const record = asRecord(value)
  if (!record || !Array.isArray(record.entries) || record.entries.length > MAX_PROTOCOL_QUEUE_ENTRIES
    || typeof record.finished !== 'boolean') return null

  const total = nonNegativeIntegerOrNull(record.total)
  if (total === null || total > MAX_PROTOCOL_QUEUE_ENTRIES) return null

  const parseNullableFlower = (candidate: unknown): string | null | undefined => {
    if (candidate === null || candidate === undefined) return null
    return safeQueueProgressFlower(candidate) ?? undefined
  }
  const current = parseNullableFlower(record.current)
  const next = parseNullableFlower(record.next)
  if (current === undefined || next === undefined) return null

  const position = record.position === null || record.position === undefined
    ? null
    : nonNegativeIntegerOrNull(record.position)
  if (record.position !== null && record.position !== undefined
    && (position === null || position < 1 || position > MAX_PROTOCOL_QUEUE_ENTRIES || position > total)) {
    return null
  }

  const entries: PetalQueueProgressEntry[] = []
  for (const item of record.entries) {
    const entry = asRecord(item)
    const flowerId = safeQueueProgressFlower(entry?.flower_id)
    const state = safeQueueProgressState(entry?.state)
    if (flowerId === null || state === null) return null
    const lastCount = entry?.last_count === null || entry?.last_count === undefined
      ? null : nonNegativeIntegerOrNull(entry.last_count)
    const observedAt = entry?.observed_at === null || entry?.observed_at === undefined
      ? null : boundedNonNegativeNumberOrNull(entry.observed_at, MAX_PROTOCOL_TIMESTAMP)
    if ((entry?.last_count !== null && entry?.last_count !== undefined
      && (lastCount === null || lastCount > MAX_PROTOCOL_COUNT))
      || (entry?.observed_at !== null && entry?.observed_at !== undefined && observedAt === null)) return null
    entries.push({ flower_id: flowerId, state, last_count: lastCount, observed_at: observedAt })
  }

  let locate: PetalQueueLocateProgress | null = null
  if (record.locate !== null && record.locate !== undefined) {
    const locateRecord = asRecord(record.locate)
    const target = safeQueueProgressFlower(locateRecord?.target)
    const elapsed = boundedNonNegativeNumberOrNull(locateRecord?.elapsed, MAX_PROTOCOL_SECONDS)
    const budget = boundedNonNegativeNumberOrNull(locateRecord?.budget, MAX_PROTOCOL_SECONDS)
    if (target === null || elapsed === null || budget === null) return null
    locate = { target, elapsed, budget }
  }

  return { current, next, position, total, locate, entries, finished: record.finished }
}

/** IDs are opaque: never rewrite a server queue while changing its order. */
export function movePetalQueueEntry(entries: PetalQueueEntry[], from: number, to: number): PetalQueueEntry[] {
  if (!Number.isInteger(from) || !Number.isInteger(to) || from < 0 || to < 0
    || from >= entries.length || to >= entries.length || from === to) return entries
  const next = [...entries]
  next.splice(to, 0, next.splice(from, 1)[0])
  return next
}

export function normalizePetalDiagnostics(value: unknown): PetalDiagnostics {
  const record = asRecord(value) ?? {}
  return {
    issues: safeDiagnosticEntries(record.issues),
    skipped: safeDiagnosticEntries(record.skipped),
    frame_age_seconds: nonNegativeNumberOrNull(record.frame_age_seconds),
    planting: optionalBoolean(record.planting),
    observation_only: optionalBoolean(record.observation_only),
    needs_manual_check: optionalBoolean(record.needs_manual_check),
    header_remaining: nonNegativeIntegerOrNull(record.header_remaining),
    wait_elapsed_seconds: nonNegativeNumberOrNull(record.wait_elapsed_seconds),
    retry_in_seconds: nonNegativeNumberOrNull(record.retry_in_seconds),
    recovery_attempt: nonNegativeIntegerOrNull(record.recovery_attempt),
    max_recovery_attempts: nonNegativeIntegerOrNull(record.max_recovery_attempts),
    scan_phase: safeScanPhase(record.scan_phase),
    scan_page: nonNegativeIntegerOrNull(record.scan_page),
    scan_retry: nonNegativeIntegerOrNull(record.scan_retry),
    scan_max_retries: nonNegativeIntegerOrNull(record.scan_max_retries),
    scan_frame_names_changed: optionalBoolean(record.scan_frame_names_changed),
    scan_frame_max_y_delta: nonNegativeNumberOrNull(record.scan_frame_max_y_delta),
    scan_frame_count_before: nonNegativeIntegerOrNull(record.scan_frame_count_before),
    scan_frame_count_after: nonNegativeIntegerOrNull(record.scan_frame_count_after),
    updated_at: nonNegativeNumberOrNull(record.updated_at),
    source: canonicalFlower(record.source) ?? trimmedStringOrNull(record.source),
    target: canonicalFlower(record.target) ?? trimmedStringOrNull(record.target),
    action: trimmedStringOrNull(record.action),
    action_stage: trimmedStringOrNull(record.action_stage),
    ack_at: nonNegativeNumberOrNull(record.ack_at),
    controller_stage: safeControllerStage(record.controller_stage),
    controller_error: safeControllerError(record.controller_error),
    controller_transport: safeControllerTransport(record.controller_transport),
    controller_elapsed_seconds: nonNegativeNumberOrNull(record.controller_elapsed_seconds),
    controller_cleanup_error: safeControllerCleanupError(record.controller_cleanup_error),
    controller_last_error: safeControllerError(record.controller_last_error),
    controller_wait_reason: safeControllerWaitReason(record.controller_wait_reason),
    controller_reconnect_attempt: boundedNonNegativeNumberOrNull(nonNegativeIntegerOrNull(record.controller_reconnect_attempt), 100),
    capture_seconds: nonNegativeNumberOrNull(record.capture_seconds),
    ocr_seconds: nonNegativeNumberOrNull(record.ocr_seconds),
    total_seconds: nonNegativeNumberOrNull(record.total_seconds),
    action_fresh: optionalBoolean(record.action_fresh),
    observation_fresh: optionalBoolean(record.observation_fresh),
    selection_before: canonicalFlower(record.selection_before),
    selection_after: canonicalFlower(record.selection_after),
    queue_progress: safeQueueProgress(record.queue_progress),
  }
}

/**
 * Keep a malformed/partial backend response visibly unverified instead of
 * allowing the card to throw or invent a ready state.
 */
export function normalizePetalStatus(value: unknown): PetalStatus {
  const record = asRecord(value) ?? {}
  // Accept both the new nested diagnostics object and a short-lived flat
  // response during backend rollout.  Nested values win when both exist.
  const diagnosticsRecord = {
    ...record,
    ...(asRecord(record.diagnostics) ?? {}),
  }
  const order = Array.isArray(record.order)
    ? record.order
      .map((item) => canonicalFlower(item))
      .filter((item): item is string => item !== null)
    : []
  const switchCount = nonNegativeIntegerOrNull(record.switch_count)

  return {
    available: record.available === true,
    unavailable_reason: stringOrNull(record.unavailable_reason),
    device_udid: typeof record.device_udid === 'string' ? record.device_udid : '',
    device_name: typeof record.device_name === 'string' ? record.device_name : PETAL_DEVICE_NAME,
    state: safeState(record.state),
    enabled: record.enabled === true,
    worker_running: optionalBoolean(record.worker_running),
    restart_ready: optionalBoolean(record.restart_ready),
    reason: typeof record.reason === 'string' ? record.reason : '',
    current_flower: canonicalFlower(record.current_flower),
    remaining: nonNegativeIntegerOrNull(record.remaining),
    inventory: safeInventory(record.inventory),
    observed_at: nonNegativeNumberOrNull(record.observed_at),
    last_switch_at: nonNegativeNumberOrNull(record.last_switch_at),
    switch_count: switchCount === null ? 0 : Math.max(0, switchCount),
    events: safeEvents(record.events),
    threshold: nonNegativeIntegerOrNull(record.threshold) ?? PETAL_THRESHOLD,
    order: order.length > 0 ? order : [...PETAL_FLOWER_ORDER],
    session_id: stringOrNull(record.session_id),
    diagnostics: normalizePetalDiagnostics(diagnosticsRecord),
    catalog: normalizePetalCatalog(record.catalog),
    queue: normalizePetalQueue(record.queue),
    planting_rate: normalizePetalPlantingRate(record.planting_rate),
  }
}

export function normalizePetalPlantingRate(value: unknown): PetalPlantingRate {
  const record = asRecord(value) ?? {}
  const bySpeed = Array.isArray(record.by_speed) ? record.by_speed.slice(0, 20) : []
  return {
    per_minute: boundedNonNegativeNumberOrNull(record.per_minute, 10_000),
    window_seconds: boundedNonNegativeNumberOrNull(record.window_seconds, MAX_PROTOCOL_SECONDS),
    speed_mps: boundedNonNegativeNumberOrNull(record.speed_mps, 200),
    by_speed: bySpeed.flatMap((item): PetalPlantingSpeed[] => {
      const entry = asRecord(item)
      const speed = boundedNonNegativeNumberOrNull(entry?.speed_mps, 200)
      const perMinute = boundedNonNegativeNumberOrNull(entry?.per_minute, 10_000)
      const minutes = boundedNonNegativeNumberOrNull(entry?.minutes, MAX_PROTOCOL_SECONDS)
      return speed !== null && perMinute !== null && minutes !== null
        ? [{ speed_mps: speed, per_minute: perMinute, minutes }] : []
    }),
  }
}

function detailMessage(detail: unknown): { message: string | null; code?: string } {
  if (typeof detail === 'string' && detail.trim()) return { message: detail.trim() }
  const record = asRecord(detail)
  if (!record) return { message: null }
  const message = [record.message, record.reason, record.detail]
    .find((item): item is string => typeof item === 'string' && item.trim().length > 0)
  return {
    message: message?.trim() ?? null,
    code: typeof record.code === 'string' ? record.code : undefined,
  }
}

const ERROR_CODE_LABELS: Record<string, string> = {
  device_not_allowed: '花瓣助手只允許已校準的 My iPhone。',
  confirmation_required: '需要明確確認後才能啟用花瓣助手。',
  petal_unavailable: '花瓣助手目前不可用。',
  macos_required: '花瓣助手需要在 macOS 或 Windows 上執行。',
  ocr_language_missing: 'Windows 缺少繁體中文 OCR：到「設定 → 時間與語言 → 語言」新增「中文（繁體）」並安裝光學字元辨識。',
  ocr_unavailable: 'Windows 文字辨識無法啟動。',
  ocr_helper_missing: '找不到花瓣畫面辨識工具。',
  worker_missing: '找不到花瓣監看程序。',
  python_dependencies_missing: '花瓣助手的必要 Python 套件尚未安裝。',
  availability_check_failed: '無法確認花瓣助手是否可用。',
  watcher_already_running: '花瓣助手已在執行，請等待目前狀態更新。',
  service_shutting_down: 'LocWarp 正在關閉，暫時不能操作花瓣助手。',
  worker_command_failed: '花瓣監看程序啟動命令無效。',
  worker_start_failed: '花瓣監看程序無法啟動。',
  runner_missing: '找不到手機控制程序。',
  runner_exited: '手機控制程序已結束。',
  controller_unavailable: '手機控制通道目前不可用。',
  controller_cleanup_failed: '手機控制通道清理階段未驗證。',
  cleanup_unverified: '手機控制通道清理結果未驗證。',
  existing_session_do_not_replace: '已有未知的手機控制工作階段，未替換它。',
  stop_timeout: '停止花瓣監看逾時，手機狀態尚未確認。',
  queue_revision_conflict: '佇列已在其他操作中更新，請依最新順序再調整。',
  catalog_scan_in_progress: '花種庫正在掃描，請等候這次掃描完成。',
  catalog_entry_unverified: '這個花種尚未完成辨識，請重新掃描後再加入。',
  queue_entry_unverified: '這個花種尚未完成辨識，請重新掃描後再加入。',
  restart_not_ready: '前一次花瓣工作仍在結束，完成後即可重新啟用。',
  lifecycle_busy: '前一次花瓣工作仍在處理，完成後即可再操作。',
  worker_not_ready: '花瓣工作程序尚未就緒，請等待狀態更新。',
  catalog_scan_busy: '花種庫正在掃描或工作程序正在切換，請等待目前工作完成。',
  switch_in_progress: '正在換花或驗證換花結果，完成後才能掃描。',
  scan_too_close_to_switch: '目前花瓣不足以保留掃描時間，請在開始種花前掃描，或等換花完成後再試。',
  invalid_queue: '換花佇列格式不完整，請重新讀取狀態後再調整。',
  unverified_or_duplicate_flower: '佇列包含未驗證或重複花種，請重新掃描並確認保留片數。',
  preferences_save_failed: '換花設定儲存失敗，請檢查本機可用空間。',
  runner_renewal_busy: '正在重簽手機控制程式，完成後再啟用（約 3 分鐘）。',
  renewal_in_progress: '重簽已經在進行中。',
  assistant_running: '換花助手正在使用手機控制程式；請先按「停用自動換花」再重簽。',
  mushroom_running: '找大菇正在使用手機控制程式；請等它結束再重簽。',
  xcode_missing: '這台 Mac 找不到 Xcode，無法重簽。',
  source_missing: '找不到控制程式原始碼（~/.locwarp/runner/source），無法重簽。',
  team_missing: '尚未設定 Apple 開發者團隊（~/.locwarp/runner/renewal.json），無法重簽。',
}

function fallbackError(status: number, code?: string): string {
  if (code && ERROR_CODE_LABELS[code]) return ERROR_CODE_LABELS[code]
  if (status === 401 || status === 403) return '花瓣助手驗證失敗，請重新開啟 LocWarp。'
  if (status === 404) return '後端尚未提供花瓣助手功能，請更新 LocWarp。'
  if (status === 409) return '花瓣助手目前無法啟用，請確認 iPhone 已解鎖且遊戲畫面可用。'
  if (status >= 500) return `花瓣助手後端發生錯誤（HTTP ${status}）。`
  return `花瓣助手要求失敗（HTTP ${status}）。`
}

async function readJson(response: Response): Promise<unknown> {
  try {
    return await response.json()
  } catch {
    return null
  }
}

async function requestPetal<T>(method: 'GET' | 'POST', path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  let response: Response
  // The runner read waits on the phone's profile list (bounded at 5 s server-side).
  const timeout = AbortSignal.timeout(path === PETAL_RUNNER_PATH ? 12_000
    : method === 'GET' ? 5_000 : path === PETAL_STOP_PATH ? 35_000 : 12_000)
  try {
    response = await fetch(`${getApiBaseUrl()}${path}`, {
      method,
      headers: authenticatedHeaders(),
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
  } catch (error) {
    if ((error as { name?: string })?.name === 'AbortError') throw error
    throw new PetalApiError('無法連線到花瓣助手後端，請確認 LocWarp backend 正在執行。', { detail: error })
  }

  const payload = await readJson(response)
  if (!response.ok) {
    const detail = asRecord(payload)?.detail ?? payload
    const parsed = detailMessage(detail)
    throw new PetalApiError(parsed.message ?? fallbackError(response.status, parsed.code), {
      status: response.status,
      code: parsed.code,
      detail,
    })
  }
  return payload as T
}

function closedValue<T extends readonly string[]>(values: T, value: unknown): T[number] | null {
  return typeof value === 'string' && (values as readonly string[]).includes(value) ? value as T[number] : null
}

export function normalizePetalRunner(value: unknown): PetalRunnerInfo {
  const record = asRecord(value) ?? {}
  const profile = asRecord(record.profile) ?? {}
  const renewal = asRecord(record.renewal) ?? {}
  const timestamp = (item: unknown) => boundedNonNegativeNumberOrNull(item, MAX_PROTOCOL_TIMESTAMP)
  return {
    profile: {
      status: closedValue(PETAL_RUNNER_PROFILE_STATES, profile.status) ?? 'unknown',
      expires_at: timestamp(profile.expires_at),
    },
    renewal: {
      state: closedValue(PETAL_RUNNER_RENEWAL_STATES, renewal.state) ?? 'idle',
      step: closedValue(PETAL_RUNNER_RENEWAL_STEPS, renewal.step),
      error: closedValue(PETAL_RUNNER_RENEWAL_ERRORS, renewal.error),
      started_at: timestamp(renewal.started_at),
      finished_at: timestamp(renewal.finished_at),
      expires_at: timestamp(renewal.expires_at),
      ready: renewal.ready === true,
      unavailable_reason: closedValue(PETAL_RUNNER_RENEWAL_ERRORS, renewal.unavailable_reason),
      last_expires_at: timestamp(renewal.last_expires_at),
    },
  }
}

export async function getPetalRunner(signal?: AbortSignal): Promise<PetalRunnerInfo> {
  return normalizePetalRunner(await requestPetal<unknown>('GET', PETAL_RUNNER_PATH, undefined, signal))
}

export async function renewPetalRunner(signal?: AbortSignal): Promise<PetalRunnerInfo> {
  return normalizePetalRunner(await requestPetal<unknown>('POST', PETAL_RUNNER_RENEW_PATH, {
    udid: PETAL_DEVICE_UDID,
    confirmed: true,
  }, signal))
}

export async function getPetalStatus(signal?: AbortSignal): Promise<PetalStatus> {
  return normalizePetalStatus(await requestPetal<unknown>('GET', PETAL_STATUS_PATH, undefined, signal))
}

export async function startPetalAssistant(signal?: AbortSignal): Promise<PetalStatus> {
  const response = await requestPetal<unknown>('POST', PETAL_START_PATH, {
    udid: PETAL_DEVICE_UDID,
    confirmed: true,
  }, signal)
  return normalizePetalStatus(response)
}

export async function stopPetalAssistant(signal?: AbortSignal): Promise<PetalStatus> {
  // The server owns the one active watcher; stop has no client-selected
  // device body, so a stale/mistyped UDID can never stop another process.
  const response = await requestPetal<unknown>('POST', PETAL_STOP_PATH, undefined, signal)
  return normalizePetalStatus(response)
}

export async function scanPetalCatalog(signal?: AbortSignal): Promise<PetalStatus> {
  return normalizePetalStatus(await requestPetal<unknown>('POST', PETAL_CATALOG_SCAN_PATH, {
    udid: PETAL_DEVICE_UDID,
    confirmed: true,
  }, signal))
}

export async function updatePetalQueue(queue: Pick<PetalQueue, 'revision' | 'entries' | 'repeat'>, signal?: AbortSignal): Promise<PetalStatus> {
  return normalizePetalStatus(await requestPetal<unknown>('POST', PETAL_QUEUE_PATH, {
    revision: queue.revision,
    entries: queue.entries.map(({ flower_id, reserve }) => ({ flower_id, reserve })),
    repeat: queue.repeat,
  }, signal))
}

export function petalErrorMessage(error: unknown): string {
  if (error instanceof PetalApiError) return error.message
  if ((error as { name?: string })?.name === 'AbortError') return '花瓣助手要求已取消。'
  if (error instanceof Error && /[\u3400-\u9fff]/.test(error.message)) return error.message
  return '花瓣助手要求失敗，請確認 LocWarp backend 正在執行。'
}

export function petalControlAvailability(status: PetalStatus | null, serverFresh: boolean, busy: boolean) {
  const active = Boolean(status && (status.worker_running === true || status.enabled
    || !['off', 'needs_attention'].includes(status.state)))
  return {
    canStart: Boolean(status && serverFresh && !busy && status.available && !active
      && status.restart_ready === true && status.worker_running === false
      && status.device_udid === PETAL_DEVICE_UDID && status.device_name === PETAL_DEVICE_NAME),
    // Stop remains usable with stale/missing screenshots or a failed poll.
    canStop: Boolean(!busy && active),
  }
}
