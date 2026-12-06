// Decide when a running route has really stopped because the phone dropped.
//
// A route that loses its connection usually recovers on its own within a few
// seconds (Wi-Fi tunnel rebuild, USB re-attach).  Only a drop that has not
// recovered after ROUTE_STOP_GRACE_MS is worth a desktop notice.  Recovery is
// proven by the route itself: a moving state_change or a position_update for
// the same phone.  A user stop, teleport or completion clears the route.

export const ROUTE_STOP_GRACE_MS = 20_000

const MOVING_STATES = new Set(['navigating', 'looping', 'random_walk', 'multi_stop'])
const CLEARING_STATES = new Set(['idle', 'teleporting', 'joystick'])
const DROP_STATES = new Set(['disconnected', 'reconnecting'])

export interface RouteWsMessage {
  type: string
  data: any
}

export interface RouteStopNotice {
  key: string
  message: string
}

export interface RouteStopTimers {
  set: (callback: () => void, ms: number) => unknown
  clear: (handle: unknown) => void
}

const defaultTimers: RouteStopTimers = {
  set: (callback, ms) => setTimeout(callback, ms),
  clear: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
}

function udidOf(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim().toUpperCase() : null
}

function udidsOf(data: any): string[] {
  const list = Array.isArray(data?.udids) ? data.udids : [data?.udid]
  return list.map(udidOf).filter((udid: string | null): udid is string => udid !== null)
}

export class RouteStopTracker {
  private readonly moving = new Set<string>()
  private readonly pending = new Map<string, { since: number; handle: unknown }>()
  private readonly emit: (notice: RouteStopNotice) => void
  private readonly timers: RouteStopTimers
  private readonly now: () => number

  constructor(emit: (notice: RouteStopNotice) => void, timers: RouteStopTimers = defaultTimers,
    now: () => number = Date.now) {
    this.emit = emit
    this.timers = timers
    this.now = now
  }

  handle(message: RouteWsMessage): void {
    const data = message.data
    switch (message.type) {
      case 'state_change': {
        const udid = udidOf(data?.udid)
        const state = typeof data?.state === 'string' ? data.state : ''
        if (!udid) return
        if (MOVING_STATES.has(state)) {
          this.moving.add(udid)
          this.cancel(udid)
        } else if (CLEARING_STATES.has(state)) {
          this.moving.delete(udid)
          this.cancel(udid)
        } else if (DROP_STATES.has(state)) {
          this.arm(udid)
        }
        return
      }
      case 'position_update': {
        const udid = udidOf(data?.udid)
        if (udid) this.cancel(udid)
        return
      }
      case 'device_disconnected':
        for (const udid of udidsOf(data)) {
          if (data?.reason === 'user') {
            this.moving.delete(udid)
            this.cancel(udid)
          } else {
            this.arm(udid)
          }
        }
        return
      case 'tunnel_lost':
      case 'connection_lost':
        for (const udid of udidsOf(data)) this.arm(udid)
        return
      default:
    }
  }

  dispose(): void {
    for (const { handle } of this.pending.values()) this.timers.clear(handle)
    this.pending.clear()
  }

  private arm(udid: string): void {
    if (!this.moving.has(udid) || this.pending.has(udid)) return
    const since = this.now()
    const handle = this.timers.set(() => this.fire(udid), ROUTE_STOP_GRACE_MS)
    this.pending.set(udid, { since, handle })
  }

  private cancel(udid: string): void {
    const entry = this.pending.get(udid)
    if (!entry) return
    this.timers.clear(entry.handle)
    this.pending.delete(udid)
  }

  private fire(udid: string): void {
    const entry = this.pending.get(udid)
    this.pending.delete(udid)
    if (!entry || !this.moving.has(udid)) return
    this.emit({
      key: `route:${udid}:${entry.since}`,
      message: '手機連線中斷超過 20 秒，路線停住了。請確認 iPhone 已解鎖、和 Mac 在同一個 Wi-Fi；LocWarp 會自動重連，接回後請看一下路線是否繼續。',
    })
  }
}
