import { useCallback, useEffect, useRef, useState } from 'react'
import {
  getWifiSessions, connectWifiSession, cancelWifiSession, setWifiSessionPreferences,
  notifyWifiSessionNetwork, type WifiDeviceSession, type WifiSessionPreferences,
} from '../services/api'
import type { WsSubscribe } from './useDevice'
import { mergeWifiSession, legacyWifiPreferences } from '../utils/wifiSessionState'
import type { NetworkContext } from '../types/electron'

/** The renderer observes sessions; it never runs a second reconnect scheduler. */
export function useWifiSessions(subscribe?: WsSubscribe) {
  const [sessions, setSessions] = useState<WifiDeviceSession[]>([])
  const [supported, setSupported] = useState<boolean | null>(null)
  const [online, setOnline] = useState(false)
  const supportedRef = useRef<boolean | null>(null)
  const sessionsRef = useRef<WifiDeviceSession[]>([])
  const mounted = useRef(true)
  const migrationInFlight = useRef(false)
  const serverInstance = useRef<string | undefined>(undefined)
  const retiredInstances = useRef(new Set<string>())
  const mutations = useRef(new Map<string, number>())
  const ingest = useCallback((session: WifiDeviceSession) => {
    if (!mounted.current || !session?.udid) return
    if (session.server_instance_id && serverInstance.current && session.server_instance_id !== serverInstance.current) return
    setSessions(previous => {
      const next = mergeWifiSession(previous, session)
      sessionsRef.current = next
      return next
    })
  }, [])
  const refresh = useCallback(async () => {
    const controller = new AbortController()
    const timeout = window.setTimeout(() => controller.abort(), 4000)
    try {
      const result = await getWifiSessions(controller.signal)
      if (!mounted.current) return
      const nextInstance = result.server_instance_id ?? result.sessions?.find(session => session.server_instance_id)?.server_instance_id
      if (nextInstance && retiredInstances.current.has(nextInstance)) return
      if (nextInstance && nextInstance !== serverInstance.current) {
        if (serverInstance.current) retiredInstances.current.add(serverInstance.current)
        serverInstance.current = nextInstance
        sessionsRef.current = []
        setSessions([])
      }
      supportedRef.current = true
      setSupported(true)
      setOnline(true)
      for (const session of result.sessions ?? []) ingest(session)
      // Only initialize preferences not yet owned by the backend. A user
      // resting a phone must never be undone by yesterday's local pin list.
      if (!migrationInFlight.current) {
        migrationInFlight.current = true
        try {
          const preferences = legacyWifiPreferences(localStorage, result.sessions ?? [])
          for (const item of preferences) ingest(await setWifiSessionPreferences(item.udid, item.preferences))
        } finally { migrationInFlight.current = false }
      }
    } catch (error) {
      if (!mounted.current) return
      setOnline(false)
      // Only a real 404 permits legacy scheduling. A booting/unreachable
      // backend is not an old backend; never start duplicate work on timeout.
      if ((error as { status?: number }).status === 404) {
        supportedRef.current = false
        setSupported(false)
      }
    } finally { window.clearTimeout(timeout) }
  }, [ingest])
  useEffect(() => {
    mounted.current = true
    let timer: ReturnType<typeof setTimeout>
    let active = true
    const poll = async () => {
      await refresh()
      if (active) timer = setTimeout(poll, 1500)
    }
    void poll()
    const unsubscribe = subscribe?.(message => {
      if (message.type === 'wifi_session' && message.data) ingest(message.data as WifiDeviceSession)
    })
    return () => { active = false; mounted.current = false; clearTimeout(timer); unsubscribe?.() }
  }, [refresh, subscribe, ingest])
  useEffect(() => {
    if (!supported) return
    let active = true
    const bridge = window.electronAPI
    let pending: NetworkContext | undefined
    let sending = false
    let latestChangedAt = -Infinity
    const drain = async () => {
      if (sending) return
      sending = true
      try {
        while (active && pending) {
          const context = pending
          pending = undefined
          await notifyWifiSessionNetwork(context).catch(() => {})
        }
      } finally { sending = false }
    }
    const update = (context: NetworkContext) => {
      if (!active || !context || context.changedAt < latestChangedAt) return
      latestChangedAt = context.changedAt
      pending = context
      void drain()
    }
    void bridge?.getNetworkContext?.().then(update).catch(() => {})
    const unsubscribe = bridge?.onNetworkContextChanged?.(update)
    return () => { active = false; unsubscribe?.() }
  }, [supported])
  const mutate = useCallback(async (udid: string, action: () => Promise<WifiDeviceSession>) => {
    const key = udid.toLowerCase()
    const token = (mutations.current.get(key) ?? 0) + 1
    mutations.current.set(key, token)
    const result = await action()
    if (mutations.current.get(key) === token) ingest(result)
    return result
  }, [ingest])
  const connect = useCallback(async (udid: string, options: { name?: string; ip?: string; port?: number; ports?: number[]; pause_route?: boolean } = {}) => {
    return mutate(udid, () => connectWifiSession({ udid, ...options }))
  }, [mutate])
  const cancel = useCallback(async (udid: string) => {
    const current = sessionsRef.current.find(s => s.udid.toLowerCase() === udid.toLowerCase())
    return mutate(udid, () => cancelWifiSession(udid, current?.operation_id))
  }, [mutate])
  const preferences = useCallback(async (udid: string, value: WifiSessionPreferences) => {
    return mutate(udid, () => setWifiSessionPreferences(udid, value))
  }, [mutate])
  return { sessions, sessionsRef, supported, supportedRef, online, refresh, connect, cancel, preferences }
}
