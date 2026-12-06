/** Cached backend DTO, not an iOS sensor reading or a request to resume a route. */
export interface SimulationSnapshotDevice {
  udid: string
  state: string
  current_position: { lat: number; lng: number } | null
  location_active?: boolean | null
  is_paused?: boolean
  speed_mps?: number
  progress?: number
  eta_seconds?: number
  distance_remaining?: number
  distance_traveled?: number
  leg_distance_remaining?: number
  leg_eta_seconds?: number
}

export interface SimulationSnapshot {
  primary_udid: string | null
  devices: SimulationSnapshotDevice[]
  group_sync?: Omit<import('../hooks/useSimulation').GroupSyncStatus, 'updatedAt'>
}

export interface StreamRevision { state: number; position: number }

// State and position have separate revisions: continuous position events must
// not prevent an HTTP snapshot from repairing a missed state_change event.
export function snapshotFreshness(before: StreamRevision, now: StreamRevision) {
  return {
    state: before.state === now.state,
    position: before.state === now.state && before.position === now.position,
  }
}

export function normalizeSimulationSnapshot(device: SimulationSnapshotDevice) {
  const state = device.state
  const inactive = state === 'idle' || state === 'disconnected'
  const position = device.current_position
  const validPosition = position && Number.isFinite(position.lat) && Number.isFinite(position.lng)
    && Math.abs(position.lat) <= 90 && Math.abs(position.lng) <= 180
  const number = (value: unknown) => typeof value === 'number' && Number.isFinite(value) ? value : 0
  return {
    state,
    running: !inactive,
    paused: state === 'paused' || (!inactive && device.is_paused === true),
    // Restore retains an internal restart anchor. Never redisplay that as an
    // active virtual position once the location service has been cleared.
    position: validPosition && !(inactive && device.location_active === false) ? position : null,
    speed: number(device.speed_mps) * 3.6,
    progress: number(device.progress),
    eta: inactive ? null : number(device.eta_seconds),
    distanceRemaining: inactive ? 0 : number(device.distance_remaining),
    distanceTraveled: number(device.distance_traveled),
    legDistanceRemaining: inactive ? 0 : number(device.leg_distance_remaining),
    legEta: inactive ? 0 : number(device.leg_eta_seconds),
  }
}
