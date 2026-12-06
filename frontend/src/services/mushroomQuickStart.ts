import type { MushroomMapBounds, MushroomPlan, MushroomSearchMode, MushroomStatus } from './mushroomApi'

/** A coordinate selected by the user as the centre of a quick search. */
export interface SearchOrigin {
  lat: number
  lng: number
}

export interface QuickStartCity {
  name: string
  lat: number
  lng: number
  /** OSM built-up ordering hint; never a mushroom-density claim. */
  urban_prior_score?: number
}

export interface MushroomCityResponse {
  cities: QuickStartCity[]
  available_count?: number
  cached?: boolean
}

export interface MushroomQuickStartApi {
  status: (signal?: AbortSignal) => Promise<MushroomStatus>
  cities: (bounds: MushroomMapBounds | number[]) => Promise<MushroomCityResponse>
  preview: (cities: QuickStartCity[], options: MushroomQuickStartOptions) => Promise<MushroomPlan>
  start: (body: MushroomQuickStartStartRequest) => Promise<MushroomStatus>
}

export interface MushroomQuickStartOptions {
  max_cities: number
  max_points: number
  points_per_city: number
  offset_meters: number
  offset_north_meters?: number
  max_duration_seconds: number
}

export interface MushroomQuickStartStartRequest {
  plan_id: string
  udid: string
  dry_run: false
  confirmed: true
  acknowledge_gps_risk: true
  settle_seconds: 5
  max_unknown_streak: 8
  search_mode: MushroomSearchMode
}

export type MushroomQuickStartStage =
  | 'status'
  | 'cities'
  | 'cities-empty-use-origin'
  | 'preview'
  | 'status-recheck'
  | 'start'

export interface MushroomQuickStartRequest {
  api: MushroomQuickStartApi
  udid: string
  origin: SearchOrigin
  radiusKm?: number
  maxPoints?: number
  minutes?: number
  /** The user-facing default is the non-clicking radar flow. */
  searchMode?: MushroomSearchMode
  confirmed: boolean
  signal?: AbortSignal
  onStage?: (stage: MushroomQuickStartStage) => void
  onStartDispatched?: () => void
  stillSelected?: () => boolean
}

const DEFAULT_RADIUS_KM = 10
const DEFAULT_MAX_POINTS = 100
const DEFAULT_MINUTES = 30
const MAX_RADIUS_KM = 100
const MAX_CITIES = 100
const MAX_CITY_RESPONSE = 100
const MIN_SEED_SPACING_KM = 0.25
const SEED_SPACING_EPSILON_KM = 1e-9
const POINTS_PER_CITY = 5
// One bird's-eye view is about 370 m wide and 690 m tall at default zoom:
// step east/west by just under its width and north/south by its height.
const OFFSET_METERS = 350
const OFFSET_NORTH_METERS = 650
const MAX_UDID_LENGTH = 128
const MAX_CITY_NAME_LENGTH = 100
const EARTH_RADIUS_KM = 6371.0088
const LATITUDE_KM_PER_DEGREE = 111.32
const LONGITUDE_KM_PER_DEGREE_AT_EQUATOR = 111.32
const MAX_CITY_BOUND_DEGREES = 3
const MAX_CITY_BOUND_AREA_KM2 = 40_000

const NUMERIC_TEXT = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/

function finiteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function validLatitude(value: unknown): value is number {
  return finiteNumber(value) && value >= -90 && value <= 90
}

function validLongitude(value: unknown): value is number {
  return finiteNumber(value) && value >= -180 && value <= 180
}

function assertCoordinate(value: unknown, label: string): asserts value is SearchOrigin {
  if (value === null || typeof value !== 'object') throw new Error(`${label}_invalid`)
  const candidate = value as { lat?: unknown; lng?: unknown }
  if (!validLatitude(candidate.lat) || !validLongitude(candidate.lng)) {
    throw new Error(`${label}_invalid`)
  }
}

function assertRadius(radiusKm: unknown): asserts radiusKm is number {
  if (!finiteNumber(radiusKm) || radiusKm <= 0 || radiusKm > MAX_RADIUS_KM) {
    throw new Error('radius_invalid')
  }
}

function assertLimits(maxPoints: unknown, minutes: unknown): asserts maxPoints is number {
  if (!finiteNumber(maxPoints) || !Number.isInteger(maxPoints) || maxPoints < 1 || maxPoints > 100) {
    throw new Error('max_points_invalid')
  }
  if (!finiteNumber(minutes) || !Number.isInteger(minutes) || minutes < 1 || minutes > 60) {
    throw new Error('minutes_invalid')
  }
}

function assertUdid(udid: unknown): asserts udid is string {
  if (typeof udid !== 'string' || udid.length === 0 || udid.length > MAX_UDID_LENGTH || udid.trim() !== udid) {
    throw new Error('udid_invalid')
  }
}

function assertSearchMode(searchMode: unknown): asserts searchMode is MushroomSearchMode {
  if (searchMode !== 'radar' && searchMode !== 'verified' && searchMode !== 'label') throw new Error('search_mode_invalid')
}

function throwIfAborted(signal?: AbortSignal): void {
  if (!signal?.aborted) return
  const reason = signal.reason
  if (reason instanceof Error) throw reason
  const error = new Error(typeof reason === 'string' && reason ? reason : '操作已取消')
  error.name = 'AbortError'
  throw error
}

function stage(onStage: ((stage: MushroomQuickStartStage) => void) | undefined, value: MushroomQuickStartStage): void {
  onStage?.(value)
}

function assertApi(api: unknown): asserts api is MushroomQuickStartApi {
  if (api === null || typeof api !== 'object') throw new Error('api_invalid')
  const candidate = api as Partial<MushroomQuickStartApi>
  for (const method of ['status', 'cities', 'preview', 'start'] as const) {
    if (typeof candidate[method] !== 'function') throw new Error(`api_${method}_missing`)
  }
}

/**
 * Parse exactly two decimal coordinates.  Delimiters may be commas, full-width
 * commas, or whitespace; signs and a leading/trailing decimal point are valid,
 * while exponent notation, NaN, Infinity, and extra fields are not.
 */
export function parseSearchOrigin(text: string): SearchOrigin {
  if (typeof text !== 'string') throw new Error('origin_format_invalid')
  const trimmed = text.trim()
  if (!trimmed) throw new Error('origin_format_invalid')
  // Commas are field separators, with optional surrounding whitespace.  When
  // no comma is present, one-or-more whitespace characters separate fields.
  // Splitting comma runs would silently turn `25,,121` into a valid pair, so
  // preserve empty comma fields and reject them below.
  const fields = /[,，]/.test(trimmed)
    ? trimmed.split(/[,，]/).map((field) => field.trim())
    : trimmed.split(/\s+/)
  if (fields.length !== 2 || fields.some((field) => !NUMERIC_TEXT.test(field))) {
    throw new Error('origin_format_invalid')
  }
  const lat = Number(fields[0])
  const lng = Number(fields[1])
  if (!validLatitude(lat) || !validLongitude(lng)) throw new Error('origin_range_invalid')
  return { lat, lng }
}

/**
 * Produce a backend-compatible rectangular search box.  The city endpoint
 * intentionally cannot express a box wrapping the date line or either pole,
 * so those cases fail closed instead of being clamped into a different area.
 */
export function originBounds(origin: SearchOrigin, radiusKm = DEFAULT_RADIUS_KM): MushroomMapBounds {
  assertCoordinate(origin, 'origin')
  assertRadius(radiusKm)

  const latitudeDelta = radiusKm / LATITUDE_KM_PER_DEGREE
  const cosine = Math.cos(origin.lat * Math.PI / 180)
  if (!(cosine > 1e-9)) throw new Error('bounds_pole_invalid')
  const longitudeDelta = radiusKm / (LONGITUDE_KM_PER_DEGREE_AT_EQUATOR * cosine)
  const south = origin.lat - latitudeDelta
  const north = origin.lat + latitudeDelta
  const west = origin.lng - longitudeDelta
  const east = origin.lng + longitudeDelta

  if (!finiteNumber(south) || !finiteNumber(west) || !finiteNumber(north) || !finiteNumber(east)
    || !(south < north) || !(west < east)
    || south < -90 || north > 90 || west < -180 || east > 180) {
    throw new Error('bounds_wrap_invalid')
  }

  // Keep this helper aligned with backend/core/mushroom_cities.py's closed
  // limits, so a valid local box cannot later become an accidental broad query.
  const height = north - south
  const width = east - west
  const areaKm2 = height * width * 111.2 ** 2 * cosine
  if (height > MAX_CITY_BOUND_DEGREES || width > MAX_CITY_BOUND_DEGREES || areaKm2 > MAX_CITY_BOUND_AREA_KM2) {
    throw new Error('bounds_too_large')
  }

  return { south, west, north, east }
}

function normaliseLongitude(longitude: number): number {
  const wrapped = (longitude + 180) % 360 - 180
  return wrapped === 0 ? 0 : wrapped
}

function coordinateKey(lat: number, lng: number): string {
  return `${lat.toFixed(7)}:${normaliseLongitude(lng).toFixed(7)}`
}

function distanceKm(origin: SearchOrigin, city: QuickStartCity): number {
  const lat1 = origin.lat * Math.PI / 180
  const lat2 = city.lat * Math.PI / 180
  const deltaLat = (city.lat - origin.lat) * Math.PI / 180
  let deltaLng = (city.lng - origin.lng) * Math.PI / 180
  if (deltaLng > Math.PI) deltaLng -= 2 * Math.PI
  if (deltaLng < -Math.PI) deltaLng += 2 * Math.PI
  const sinLat = Math.sin(deltaLat / 2)
  const sinLng = Math.sin(deltaLng / 2)
  const haversine = sinLat * sinLat + Math.cos(lat1) * Math.cos(lat2) * sinLng * sinLng
  return 2 * EARTH_RADIUS_KM * Math.atan2(Math.sqrt(haversine), Math.sqrt(Math.max(0, 1 - haversine)))
}

function normaliseCities(response: unknown, origin: SearchOrigin, radiusKm: number): QuickStartCity[] {
  if (response === null || typeof response !== 'object') throw new Error('cities_response_invalid')
  const rawCities = (response as { cities?: unknown }).cities
  if (!Array.isArray(rawCities)) throw new Error('cities_response_invalid')
  if (rawCities.length > MAX_CITY_RESPONSE) throw new Error('cities_response_too_large')

  const candidates: Array<{ city: QuickStartCity; distance: number; urbanPrior: number; index: number }> = []
  rawCities.forEach((raw, index) => {
    if (raw === null || typeof raw !== 'object') throw new Error('city_invalid')
    const candidate = raw as { name?: unknown; lat?: unknown; lng?: unknown; urban_prior_score?: unknown }
    if (typeof candidate.name !== 'string' || candidate.name.trim().length === 0
      || candidate.name.length > MAX_CITY_NAME_LENGTH
      || !validLatitude(candidate.lat) || !validLongitude(candidate.lng)) {
      throw new Error('city_invalid')
    }
    const urbanPrior = finiteNumber(candidate.urban_prior_score)
      ? Math.max(0, Math.min(100, candidate.urban_prior_score))
      : 0
    const city = { name: candidate.name.trim(), lat: candidate.lat, lng: candidate.lng, urban_prior_score: urbanPrior }
    const distance = distanceKm(origin, city)
    // The provider is queried with a rectangular box, whose corners are
    // farther than the requested radius.  Keep the public contract radial and
    // do not let an out-of-contract provider result broaden the scan.
    if (distance > radiusKm + 1e-9) return
    candidates.push({ city, distance, urbanPrior, index })
  })
  // Prefer the OSM built-up heuristic, then proximity.  The score is only a
  // deterministic exploration order; it never becomes mushroom density.
  candidates.sort((left, right) => right.urbanPrior - left.urbanPrior
    || left.distance - right.distance || left.index - right.index)
  // The explicit origin is always the first accepted seed.  Keep each later
  // candidate at least 250 m from it and from every already accepted city;
  // this removes near-identical OSM settlements and overlapping scan points
  // even when their coordinates are not textually equal.
  const originSeed: QuickStartCity = { name: '搜尋起點', lat: origin.lat, lng: origin.lng }
  const accepted: QuickStartCity[] = [originSeed]
  for (const candidate of candidates) {
    if (accepted.some((seed) => distanceKm(seed, candidate.city) + SEED_SPACING_EPSILON_KM < MIN_SEED_SPACING_KM)) continue
    accepted.push(candidate.city)
    if (accepted.length >= MAX_CITIES) break
  }

  // Keep the explicit origin inside the backend's max_cities window.  The
  // provider itself accepts up to 100 records, but a quick start never needs
  // more than the nearest 99 additional seeds.
  return accepted.slice(1)
}

function assertStatusShape(status: unknown): asserts status is MushroomStatus {
  if (status === null || typeof status !== 'object') throw new Error('status_invalid')
}

function assertReady(status: MushroomStatus, udid: string, searchMode: MushroomSearchMode): void {
  const operationBusy = (status as MushroomStatus & { operation_busy?: unknown }).operation_busy
  if (status.running === true || operationBusy === true) {
    throw new Error('mushroom_busy')
  }
  if (typeof status.running !== 'boolean' || operationBusy !== undefined && typeof operationBusy !== 'boolean') {
    throw new Error('status_invalid')
  }
  const capabilities = status.capabilities
  if (capabilities === null || typeof capabilities !== 'object') throw new Error('capabilities_invalid')
  const calibrated = capabilities.calibrated_devices
  if (searchMode === 'verified' || searchMode === 'label') {
    if (!Array.isArray(calibrated)
      || !calibrated.some((candidate) => typeof candidate === 'string' && candidate.toLowerCase() === udid.toLowerCase())) {
      throw new Error('device_not_calibrated')
    }
    if (capabilities.live_traversal_enabled !== true) throw new Error('live_traversal_unavailable')
    return
  }

  // Radar never taps a map icon, so it must not send the user through the
  // map/details calibration gate.  It still requires the read-only phone
  // observer, OCR helper, managed controller and a live location channel.
  if (capabilities.phone_observation !== true) throw new Error('phone_observation_unavailable')
  if (capabilities.offline_ocr !== true) throw new Error('ocr_unavailable')
  const managedController = capabilities.managed_controller === true
    || (capabilities.managed_controller === undefined && capabilities.requires_existing_controller === false)
    // Older status payloads did not publish this capability. Keep them
    // readable while treating an explicit false as unavailable.
    || (capabilities.managed_controller === undefined && capabilities.requires_existing_controller === undefined)
  if (!managedController) throw new Error('managed_controller_unavailable')
  const liveChannel = capabilities.live_channel_available === true
    || (capabilities.live_channel_available === undefined && capabilities.live_traversal_enabled === true)
  if (!liveChannel) throw new Error('live_channel_unavailable')
}

function assertPlanId(status: MushroomStatus, planId: string): void {
  if (!status.plan || typeof status.plan.plan_id !== 'string' || status.plan.plan_id !== planId) {
    throw new Error('plan_changed')
  }
}

/**
 * Execute the read-only discovery/preview stages followed by exactly one
 * explicit live start.  The injected API is deliberately the small subset of
 * mushroomApi used here, which keeps this workflow independently testable.
 */
export async function quickStart({
  api,
  udid,
  origin,
  radiusKm = DEFAULT_RADIUS_KM,
  maxPoints = DEFAULT_MAX_POINTS,
  minutes = DEFAULT_MINUTES,
  searchMode = 'radar',
  confirmed,
  signal,
  onStage,
  onStartDispatched,
  stillSelected,
}: MushroomQuickStartRequest): Promise<MushroomStatus> {
  if (confirmed !== true) throw new Error('confirmation_required')
  assertApi(api)
  assertUdid(udid)
  assertSearchMode(searchMode)
  assertCoordinate(origin, 'origin')
  assertRadius(radiusKm)
  assertLimits(maxPoints, minutes)
  const bounds = originBounds(origin, radiusKm)

  throwIfAborted(signal)
  stage(onStage, 'status')
  throwIfAborted(signal)
  const initialStatus = await api.status(signal)
  throwIfAborted(signal)
  assertStatusShape(initialStatus)
  assertReady(initialStatus, udid, searchMode)

  throwIfAborted(signal)
  stage(onStage, 'cities')
  throwIfAborted(signal)
  // Discovery errors intentionally propagate.  A failed provider must not be
  // silently converted into an origin-only plan.
  const cityResponse = await api.cities(bounds)
  throwIfAborted(signal)
  const cities = normaliseCities(cityResponse, origin, radiusKm)
  // Metadata is useful for ordering candidates in the UI, but the backend
  // plan accepts only the stable city seed fields.  Strip the heuristic
  // before preview so it cannot be mistaken for game-density evidence.
  const seeds: QuickStartCity[] = [
    { name: '搜尋起點', lat: origin.lat, lng: origin.lng },
    ...cities.map(({ name, lat, lng }) => ({ name, lat, lng })),
  ]
  if (cities.length === 0) stage(onStage, 'cities-empty-use-origin')

  throwIfAborted(signal)
  stage(onStage, 'preview')
  throwIfAborted(signal)
  const plan = await api.preview(seeds, {
    max_cities: MAX_CITIES,
    max_points: maxPoints,
    points_per_city: POINTS_PER_CITY,
    offset_meters: OFFSET_METERS,
    offset_north_meters: OFFSET_NORTH_METERS,
    max_duration_seconds: minutes * 60,
  })
  if (plan === null || typeof plan !== 'object' || typeof plan.plan_id !== 'string' || !plan.plan_id) {
    throw new Error('plan_invalid')
  }
  if (Array.isArray(plan.points) && plan.points.length > 0) {
    const first = plan.points[0] as { lat?: unknown; lng?: unknown }
    if (!validLatitude(first.lat) || !validLongitude(first.lng)
      || coordinateKey(first.lat, first.lng) !== coordinateKey(origin.lat, origin.lng)) {
      // The backend can reorder cities when trusted history scores are
      // present.  Refuse such a plan rather than silently starting away from
      // the user's explicit origin.
      throw new Error('plan_changed')
    }
  }

  throwIfAborted(signal)
  stage(onStage, 'status-recheck')
  throwIfAborted(signal)
  const finalStatus = await api.status(signal)
  throwIfAborted(signal)
  assertStatusShape(finalStatus)
  assertReady(finalStatus, udid, searchMode)
  assertPlanId(finalStatus, plan.plan_id)

  throwIfAborted(signal)
  stage(onStage, 'start')
  throwIfAborted(signal)
  // This is the only device-start mutation path in the helper.  There is
  // intentionally no retry path: a rejected or uncertain POST must be
  // inspected by the caller.
  if (stillSelected && !stillSelected()) throw new Error('selected_device_changed')
  onStartDispatched?.()
  return await api.start({
    plan_id: plan.plan_id,
    udid,
    dry_run: false,
    confirmed: true,
    acknowledge_gps_risk: true,
    settle_seconds: 5,
    max_unknown_streak: 8,
    search_mode: searchMode,
  })
}
