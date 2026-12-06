import type { ConnectionHealth, WifiDeviceSession } from '../services/api'
import type { GroupSyncStatus } from '../hooks/useSimulation'

export function groupConnectionHeld(group: GroupSyncStatus | null | undefined, udid: string): boolean {
  if (group?.policy === 'continue') {
    const member = group.members?.find(row => row.udid.toLowerCase() === udid.toLowerCase())
    return member?.activity === 'paused' || member?.paused === true
  }
  if (!group || !['paused', 'recovering', 'recovery_failed', 'exhausted', 'cancelled'].includes(group.status)) return false
  const key = udid.toLowerCase()
  const paused = [...(group.paused_udids ?? []), ...(group.missing_udids ?? []), ...(group.lost_udids ?? []), ...(group.degraded_udids ?? [])]
  return paused.some(id => id.toLowerCase() === key) || (group.members ?? []).some(member => member.udid.toLowerCase() === key && (member.frozen || member.paused))
}

export interface ConnectionEvidence {
  connected: boolean
  transport?: string
  session?: WifiDeviceSession
  health?: ConnectionHealth
  backendOnline: boolean
  now: number
  groupHeld?: boolean
  routeActive?: boolean
}

export function presentHeartbeat(session: WifiDeviceSession | undefined, backendOnline: boolean, now: number) {
  if (!backendOnline) return { state: 'unknown' as const, age: null, latency: null, missed: 0 }
  if (!session || !session.enabled || session.phase === 'disabled') {
    return { state: 'off' as const, age: null, latency: null, missed: session?.heartbeat_missed ?? 0 }
  }
  if (!session.connected || session.phase !== 'ready') {
    const checking = ['checking', 'discovering', 'connecting', 'verifying'].includes(session.phase)
    return { state: checking ? 'checking' as const : 'lost' as const, age: null, latency: null, missed: session.heartbeat_missed ?? 0 }
  }
  const timestamp = session.heartbeat_last_success_unix
  const age = timestamp != null && Number.isFinite(timestamp) ? Math.max(0, Math.floor(now / 1000 - timestamp)) : null
  const interval = Math.max(1, session.heartbeat_interval_seconds ?? 1.5)
  const stale = age != null && age > Math.ceil(interval * 4)
  const state = session.heartbeat_state === 'suspect' || stale ? 'suspect'
    : session.heartbeat_state === 'alive' && age != null ? 'alive'
      : session.heartbeat_state === 'lost' ? 'lost' : 'checking'
  return {
    state,
    age,
    latency: session.heartbeat_latency_ms == null ? null : Math.max(0, Math.round(session.heartbeat_latency_ms)),
    missed: Math.max(0, session.heartbeat_missed ?? 0),
  }
}

/** One evidence rule supplies both the card and the group numerator. */
export function presentConnection(input: ConnectionEvidence) {
  const { session, health, backendOnline, now } = input
  const enabled = session?.enabled !== false
  const phase = session?.phase
  const connected = backendOnline && enabled && (session?.connected ?? input.connected)
  const transport = (session?.transport ?? input.transport ?? '').toLowerCase()
  const wifi = /network|wifi|wi-fi/.test(transport)
  // Never graft an old diagnostic ACK onto a replacement managed channel.
  // The session owner already checks that delivery belongs to this session.
  const timestamp = session ? session.last_success_unix : health?.last_location_success_unix
  const lastSuccess = timestamp != null && Number.isFinite(timestamp) ? timestamp : undefined
  const age = lastSuccess == null ? null : Math.max(0, Math.floor(now / 1000 - lastSuccess))
  // Managed sessions already reconcile transport/GPS health. The legacy
  // diagnostics poll can be ten seconds older; it must not undo a freshly
  // verified session or turn a newly failed session green.
  const terminal = ['failed', 'action_required', 'cancelled'].includes(phase ?? '') || (!session && health?.recovery_phase === 'terminal')
  const waiting = phase === 'waiting_device' && session?.next_retry_at == null
  const recovering = (!session && health?.location_channel_state === 'recovering') || ['discovering', 'checking', 'connecting', 'waiting_device'].includes(phase ?? '')
  const fresh = !(input.routeActive || health?.location_active) || (age != null && age < 12)
  const ready = !input.groupHeld && connected && !terminal && !recovering && fresh && age != null
    && (session ? session.gps_ready === true : health?.location_channel_state === 'healthy')
  const stage = !backendOnline ? 'unknown' : !enabled ? 'disabled' : input.groupHeld ? 'parked' : waiting ? 'waiting' : terminal ? 'failed'
    : recovering ? 'recovering' : ready ? 'ready' : connected ? 'verifying' : 'offline'
  return { enabled, connected, wifi, ready, stage, age, lastSuccess, transport: wifi ? 'Wi-Fi' : transport === 'usb' ? 'USB' : '—' }
}

/** Route activity is supplied by the coordinator, including lightweight followers. */
export function presentActivity(group: GroupSyncStatus | null | undefined, udid: string, language: string): string | null {
  const activity = group?.members?.find(row => row.udid.toLowerCase() === udid.toLowerCase())?.activity
  const labels: Record<string, [string, string]> = {
    leading: ['帶隊行走', 'Leading route'], following: ['跟隨行走', 'Following route'],
    rejoining: ['對齊目前進度', 'Aligning with leader'], recovering: ['修復連線中', 'Recovering connection'],
    waiting_device: ['等待手機回來', 'Waiting for device'], paused: ['行走已暫停', 'Route paused'],
    idle: ['待命', 'Standby'], offline: ['離線', 'Offline'],
  }
  return activity ? labels[activity]?.[language === 'zh' ? 0 : 1] ?? null : null
}
