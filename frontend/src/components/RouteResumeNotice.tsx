import React, { useEffect, useMemo, useRef, useState } from 'react'
import { useT } from '../i18n'
import * as api from '../services/api'
import type { RouteCheckpoint } from '../services/api'
import type { StringKey } from '../i18n'

interface Props {
  /** The currently connected devices. A route cannot be resumed into an
   *  unverified target, even though the backend can lazily rebuild engines. */
  connectedUdids: string[]
}

const KIND_KEYS: Record<string, StringKey> = {
  navigate: 'checkpoint.kind_navigate',
  start_loop: 'checkpoint.kind_loop',
  multi_stop: 'checkpoint.kind_multi_stop',
  random_walk: 'checkpoint.kind_random_walk',
}

function canonicalUdid(value: unknown): string {
  return String(value ?? '').trim().toLowerCase()
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {}
}

function numberValue(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

/** Keep malformed/legacy API payloads from producing a misleading green card. */
export function normaliseRouteCheckpoints(payload: unknown): RouteCheckpoint[] {
  const body = asRecord(payload)
  const raw = Array.isArray(body.checkpoints)
    ? body.checkpoints
    : body.checkpoint && typeof body.checkpoint === 'object'
      ? [body.checkpoint]
      : []
  return raw.filter((item): item is RouteCheckpoint => {
    const candidate = asRecord(item)
    return typeof candidate.udid === 'string' && candidate.udid.trim() !== ''
      && typeof candidate.checkpoint_id === 'string'
  })
}

function shortUdid(udid: string): string {
  const value = udid.trim()
  return value.length > 12 ? `…${value.slice(-8)}` : value
}

function routeKind(checkpoint: RouteCheckpoint): string {
  const route = asRecord(checkpoint.route)
  const snapshot = asRecord(checkpoint.snapshot)
  return String(route.kind || snapshot.kind || checkpoint.state || '').trim()
}

function routeProgress(checkpoint: RouteCheckpoint, t: (key: StringKey, vars?: Record<string, string | number>) => string): string {
  const point = asRecord(checkpoint.point)
  const segment = numberValue(point.segment_index)
  const total = numberValue(point.total_segments)
  if (segment != null && total != null && total > 0) {
    return t('checkpoint.progress_value', { value: `${Math.min(Math.max(segment, 0), total)}/${total}` })
  }
  const lap = numberValue(point.lap_count)
  if (lap != null && lap > 0) return t('checkpoint.lap_value', { value: lap })
  return t('checkpoint.progress_unknown')
}

function routeSpeed(checkpoint: RouteCheckpoint, t: (key: StringKey, vars?: Record<string, string | number>) => string): string {
  const speed = asRecord(checkpoint.speed)
  const snapshot = asRecord(checkpoint.snapshot)
  const profile = asRecord(snapshot.active_speed_profile)
  const direct = numberValue(speed.speed_kmh)
  const min = numberValue(speed.speed_min_kmh)
  const max = numberValue(speed.speed_max_kmh)
  if (min != null || max != null) {
    const low = min ?? max
    const high = max ?? min
    return t('checkpoint.speed_value', { value: `${low}–${high} km/h` })
  }
  const kmh = direct ?? (() => {
    const mps = numberValue(profile.speed_mps)
    return mps == null ? null : mps * 3.6
  })()
  return kmh == null
    ? t('checkpoint.speed_unknown')
    : t('checkpoint.speed_value', { value: `${kmh.toFixed(1)} km/h` })
}

function updatedTime(checkpoint: RouteCheckpoint): string {
  const timestamp = new Date(checkpoint.updated_at || checkpoint.created_at)
  if (!Number.isFinite(timestamp.getTime())) return ''
  return timestamp.toLocaleString(undefined, {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit',
  })
}

function checkpointMemberIds(checkpoint: RouteCheckpoint): string[] {
  const values = Array.isArray(checkpoint.members) ? checkpoint.members : []
  const own = checkpoint.udid
  return Array.from(new Set([...values, own].map(canonicalUdid).filter(Boolean))).sort()
}

interface CheckpointGroupView {
  key: string
  udids: string[]
  items: RouteCheckpoint[]
  complete: boolean
  compatible: boolean
}

type CheckpointView =
  | { type: 'group'; group: CheckpointGroupView }
  | { type: 'single'; checkpoint: RouteCheckpoint }

/**
 * Group candidates only when their persisted membership set agrees. A
 * missing member remains visible as an incomplete group, but can never be
 * resumed through the single-device path.
 */
export function buildRouteCheckpointViews(candidates: RouteCheckpoint[]): CheckpointView[] {
  const byGroup = new Map<string, RouteCheckpoint[]>()
  const byUdid = new Map<string, RouteCheckpoint>()
  for (const checkpoint of candidates) {
    byUdid.set(canonicalUdid(checkpoint.udid), checkpoint)
    const members = checkpointMemberIds(checkpoint)
    if (members.length < 2) continue
    const key = members.join('|')
    const items = byGroup.get(key) ?? []
    items.push(checkpoint)
    byGroup.set(key, items)
  }

  const groupedIds = new Set<string>()
  const views: CheckpointView[] = []
  for (const [key, items] of byGroup) {
    const udids = key.split('|')
    const complete = udids.every((udid) => {
      const member = byUdid.get(udid)
      return member != null && checkpointMemberIds(member).join('|') === key
    })
    const kinds = new Set(items.map(routeKind))
    const compatible = kinds.size === 1 && kinds.values().next().value !== ''
    views.push({ type: 'group', group: { key, udids, items, complete, compatible } })
    for (const item of items) groupedIds.add(canonicalUdid(item.udid))
  }

  for (const checkpoint of candidates) {
    if (!groupedIds.has(canonicalUdid(checkpoint.udid))) {
      views.push({ type: 'single', checkpoint })
    }
  }
  return views
}

function latestCheckpoint(items: RouteCheckpoint[]): RouteCheckpoint {
  return items.reduce((latest, item) => {
    const latestMs = new Date(latest.updated_at || latest.created_at).getTime()
    const itemMs = new Date(item.updated_at || item.created_at).getTime()
    return itemMs > latestMs ? item : latest
  }, items[0])
}

const RouteResumeNotice: React.FC<Props> = ({ connectedUdids }) => {
  const t = useT()
  const [candidates, setCandidates] = useState<RouteCheckpoint[]>([])
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const requestEpoch = useRef(0)

  const connectedKey = useMemo(
    () => Array.from(new Set(connectedUdids.map(canonicalUdid).filter(Boolean))).sort().join('|'),
    [connectedUdids],
  )
  const connectedSet = useMemo(
    () => new Set(connectedKey ? connectedKey.split('|') : []),
    [connectedKey],
  )
  const views = useMemo(() => buildRouteCheckpointViews(candidates), [candidates])

  useEffect(() => {
    const epoch = ++requestEpoch.current
    let alive = true
    setLoading(true)
    setMessage(null)
    // This is intentionally the read-only GET path. No route task is
    // created while mounting or while a device is being connected.
    void api.getRouteCheckpoint()
      .then((payload) => {
        if (!alive || requestEpoch.current !== epoch) return
        setCandidates(normaliseRouteCheckpoints(payload))
      })
      .catch(() => {
        // Older backends do not expose checkpoints. Keep the connection page
        // usable and do not turn an optional recovery feature into an error.
        if (alive && requestEpoch.current === epoch) setCandidates([])
      })
      .finally(() => {
        if (alive && requestEpoch.current === epoch) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [connectedKey])

  const handleResume = async (checkpoint: RouteCheckpoint) => {
    const key = `${canonicalUdid(checkpoint.udid)}:resume`
    if (busyKey || !connectedSet.has(canonicalUdid(checkpoint.udid))) return
    setBusyKey(key)
    setMessage(null)
    try {
      // Explicit user action is the only path that sends confirm=true.
      await api.resumeRouteCheckpoint(checkpoint.udid, true)
      setCandidates((items) => items.filter((item) => item.checkpoint_id !== checkpoint.checkpoint_id))
      setMessage(t('checkpoint.resume_success'))
    } catch (error: any) {
      setMessage(t('checkpoint.resume_failed', { message: error?.message || 'error' }))
    } finally {
      setBusyKey(null)
    }
  }

  const handleDiscard = async (checkpoint: RouteCheckpoint) => {
    const key = `${canonicalUdid(checkpoint.udid)}:discard`
    if (busyKey) return
    setBusyKey(key)
    setMessage(null)
    try {
      await api.discardRouteCheckpoint(checkpoint.udid)
      setCandidates((items) => items.filter((item) => item.checkpoint_id !== checkpoint.checkpoint_id))
      setMessage(t('checkpoint.discard_success'))
    } catch (error: any) {
      setMessage(t('checkpoint.discard_failed', { message: error?.message || 'error' }))
    } finally {
      setBusyKey(null)
    }
  }

  const handleResumeGroup = async (group: CheckpointGroupView) => {
    const key = `${group.key}:resume-group`
    const allConnected = group.udids.every((udid) => connectedSet.has(udid))
    if (busyKey || !group.complete || !group.compatible || !allConnected) return
    setBusyKey(key)
    setMessage(null)
    try {
      // The backend performs one strict preflight and launches all members as
      // a unit. Never fan this action out as independent single-device calls.
      await api.resumeRouteCheckpointGroup(group.udids, true)
      setCandidates((items) => items.filter((item) => !group.udids.includes(canonicalUdid(item.udid))))
      setMessage(t('checkpoint.group_resume_success'))
    } catch (error: any) {
      setMessage(t('checkpoint.group_resume_failed', { message: error?.message || 'error' }))
    } finally {
      setBusyKey(null)
    }
  }

  const handleDiscardGroup = async (group: CheckpointGroupView) => {
    const key = `${group.key}:discard-group`
    if (busyKey) return
    setBusyKey(key)
    setMessage(null)
    try {
      await api.discardRouteCheckpointGroup(group.udids, true)
      const groupIds = new Set(group.udids)
      setCandidates((items) => items.filter((item) => !groupIds.has(canonicalUdid(item.udid))))
      setMessage(t('checkpoint.discard_success'))
    } catch (error: any) {
      setMessage(t('checkpoint.group_discard_failed', { message: error?.message || 'error' }))
    } finally {
      setBusyKey(null)
    }
  }

  if (loading && candidates.length === 0) return null
  if (candidates.length === 0 && !message) return null

  return (
    <section className="route-resume-card" aria-labelledby="route-resume-title">
      <div className="route-resume-heading">
        <span className="route-resume-dot" aria-hidden="true" />
        <div>
          <strong id="route-resume-title">{t('checkpoint.title')}</strong>
          <small>{t('checkpoint.notice')}</small>
        </div>
      </div>
      {message && <div className="route-resume-message" role="status">{message}</div>}
      {views.map((view) => {
        if (view.type === 'group') {
          const group = view.group
          const sample = group.items[0]
          const latest = latestCheckpoint(group.items)
          const missingCandidates = group.udids.filter((udid) => (
            !group.items.some((item) => canonicalUdid(item.udid) === udid)
          ))
          const missingConnections = group.udids.filter((udid) => !connectedSet.has(udid))
          const canResume = group.complete && group.compatible && missingConnections.length === 0
          const resumeKey = `${group.key}:resume-group`
          const discardKey = `${group.key}:discard-group`
          const kind = routeKind(sample)
          const kindKey = KIND_KEYS[kind]
          return (
            <article className="route-resume-item" key={`group:${group.key}`}>
              <div className="route-resume-item-title">
                <strong>{t('checkpoint.group_title', { n: group.udids.length })}</strong>
                <span title={group.udids.join('\n')}>{group.udids.map(shortUdid).join(' / ')}</span>
              </div>
              <div className="route-resume-meta">
                <span>{kindKey ? t(kindKey) : t('checkpoint.kind_unknown')}</span>
                <span>{routeProgress(sample, t)}</span>
                <span>{routeSpeed(sample, t)}</span>
                <span>{t('checkpoint.updated', { time: updatedTime(latest) || t('checkpoint.time_unknown') })}</span>
              </div>
              {missingCandidates.length > 0 && (
                <div className="route-resume-waiting">
                  {t('checkpoint.group_missing', { udids: missingCandidates.map(shortUdid).join(', ') })}
                </div>
              )}
              {missingConnections.length > 0 && (
                <div className="route-resume-waiting">
                  {t('checkpoint.group_waiting', { udids: missingConnections.map(shortUdid).join(', ') })}
                </div>
              )}
              {!group.compatible && <div className="route-resume-waiting">{t('checkpoint.group_incompatible')}</div>}
              <div className="route-resume-actions">
                <button
                  type="button"
                  className="action-btn primary"
                  disabled={busyKey !== null || !canResume}
                  onClick={() => { void handleResumeGroup(group) }}
                  title={canResume ? t('checkpoint.group_resume') : t('checkpoint.group_incompatible')}
                >
                  {busyKey === resumeKey ? t('checkpoint.group_resuming') : t('checkpoint.group_resume')}
                </button>
                <button
                  type="button"
                  className="action-btn"
                  disabled={busyKey !== null}
                  onClick={() => { void handleDiscardGroup(group) }}
                >
                  {busyKey === discardKey ? t('checkpoint.group_discarding') : t('checkpoint.group_discard')}
                </button>
              </div>
            </article>
          )
        }

        const checkpoint = view.checkpoint
        const udid = canonicalUdid(checkpoint.udid)
        const connected = connectedSet.has(udid)
        const kind = routeKind(checkpoint)
        const kindKey = KIND_KEYS[kind]
        const resumeKey = `${udid}:resume`
        const discardKey = `${udid}:discard`
        return (
          <article className="route-resume-item" key={checkpoint.checkpoint_id}>
            <div className="route-resume-item-title">
              <strong>{kindKey ? t(kindKey) : t('checkpoint.kind_unknown')}</strong>
              <span title={checkpoint.udid}>{shortUdid(checkpoint.udid)}</span>
            </div>
            <div className="route-resume-meta">
              <span>{routeProgress(checkpoint, t)}</span>
              <span>{routeSpeed(checkpoint, t)}</span>
              <span>{t('checkpoint.updated', { time: updatedTime(checkpoint) || t('checkpoint.time_unknown') })}</span>
            </div>
            {!connected && <div className="route-resume-waiting">{t('checkpoint.waiting_connection')}</div>}
            <div className="route-resume-actions">
              <button
                type="button"
                className="action-btn primary"
                disabled={busyKey !== null || !connected}
                onClick={() => { void handleResume(checkpoint) }}
                title={connected ? t('checkpoint.resume') : t('checkpoint.waiting_connection')}
              >
                {busyKey === resumeKey ? t('checkpoint.resuming') : t('checkpoint.resume')}
              </button>
              <button
                type="button"
                className="action-btn"
                disabled={busyKey !== null}
                onClick={() => { void handleDiscard(checkpoint) }}
              >
                {busyKey === discardKey ? t('checkpoint.discarding') : t('checkpoint.discard')}
              </button>
            </div>
          </article>
        )
      })}
    </section>
  )
}

export default RouteResumeNotice
