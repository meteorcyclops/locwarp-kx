import { useState, useEffect, useRef, useCallback } from 'react'
import { getDesktopApiToken, getWebSocketUrl } from '../services/api'

export interface WsMessage {
  type: string
  data: any
}

const WS_PATH = '/ws/status'
const RECONNECT_INTERVAL = 3000
const MAX_RECONNECT_INTERVAL = 30000
// Application-level heartbeat. A ping is sent only when none is outstanding;
// any inbound frame answers it. The socket is abandoned only when a ping has
// gone unanswered for the timeout, so background timer throttling (Chromium
// aligns timers to once a minute in hidden windows) makes pings sparser but
// never looks like a dead backend.
export const HEARTBEAT_INTERVAL_MS = 15_000
export const HEARTBEAT_TIMEOUT_MS = 45_000
// A backend whose loop stalled can still accept TCP yet never answer the
// upgrade; without this the reconnect would sit in CONNECTING forever.
export const OPEN_TIMEOUT_MS = 10_000

export function heartbeatExpired(pingSentAt: number | null, now: number): boolean {
  return pingSentAt !== null && now - pingSentAt > HEARTBEAT_TIMEOUT_MS
}

/**
 * WebSocket hook using a subscribe-callback pattern for message delivery.
 *
 * **Why not useState<WsMessage>?** The previous implementation stored each
 * incoming message in a single `lastMessage` useState and let consumers
 * react via `useEffect(..., [lastMessage])`. When two messages arrived in
 * the same microtask (e.g. a stop+route_path pair during mode-switch),
 * React 18 auto-batching coalesced the setStates: the intermediate message
 * was overwritten before the effect fired, so its branch never ran. That
 * dropped events like `state_change(idle)` and left stale route polylines
 * on the map (see issue #5). Subscriber callbacks run synchronously on
 * every onmessage, so no batching can drop a message.
 */
export function useWebSocket() {
  const [connected, setConnected] = useState(false)
  const wsRef = useRef<WebSocket | null>(null)
  const subscribersRef = useRef<Set<(m: WsMessage) => void>>(new Set())
  const reconnectTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reconnectDelay = useRef(RECONNECT_INTERVAL)
  const mountedRef = useRef(true)
  const heartbeatTimer = useRef<ReturnType<typeof setInterval> | null>(null)
  const openTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pingSentAt = useRef<number | null>(null)

  const stopHeartbeat = useCallback(() => {
    if (heartbeatTimer.current) {
      clearInterval(heartbeatTimer.current)
      heartbeatTimer.current = null
    }
    if (openTimer.current) {
      clearTimeout(openTimer.current)
      openTimer.current = null
    }
    pingSentAt.current = null
  }, [])

  const cleanup = useCallback(() => {
    if (reconnectTimer.current) {
      clearTimeout(reconnectTimer.current)
      reconnectTimer.current = null
    }
  }, [])

  const connect = useCallback(() => {
    if (!mountedRef.current) return
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) return

    try {
      const token = getDesktopApiToken()
      const wsUrl = getWebSocketUrl(WS_PATH)
      const ws = token
        ? new WebSocket(wsUrl, [`locwarp.${token}`])
        : new WebSocket(wsUrl)
      wsRef.current = ws

      // Detach before closing: a stalled peer may never complete the close
      // handshake, so do not wait for onclose to start reconnecting.
      const abandon = () => {
        if (wsRef.current !== ws) return
        stopHeartbeat()
        ws.onopen = null
        ws.onclose = null
        ws.onerror = null
        ws.onmessage = null
        try { ws.close() } catch { /* already closing */ }
        wsRef.current = null
        setConnected(false)
        scheduleReconnect()
      }

      stopHeartbeat()
      openTimer.current = setTimeout(() => {
        if (ws.readyState === WebSocket.CONNECTING) abandon()
      }, OPEN_TIMEOUT_MS)

      ws.onopen = () => {
        if (!mountedRef.current) {
          ws.close()
          return
        }
        setConnected(true)
        reconnectDelay.current = RECONNECT_INTERVAL
        stopHeartbeat()
        heartbeatTimer.current = setInterval(() => {
          if (wsRef.current !== ws) return
          const now = Date.now()
          if (heartbeatExpired(pingSentAt.current, now)) {
            abandon()
            return
          }
          if (pingSentAt.current === null && ws.readyState === WebSocket.OPEN) {
            pingSentAt.current = now
            ws.send(JSON.stringify({ type: 'ping', data: {} }))
          }
        }, HEARTBEAT_INTERVAL_MS)
      }

      ws.onmessage = (event) => {
        if (!mountedRef.current) return
        if (wsRef.current === ws) pingSentAt.current = null
        try {
          const msg: WsMessage = JSON.parse(event.data)
          if (msg?.type === 'pong') return
          // Fan out synchronously: no state, no batching, no drops.
          subscribersRef.current.forEach((fn) => {
            try { fn(msg) } catch { /* subscriber errors shouldn't kill the stream */ }
          })
        } catch {
          // ignore malformed messages
        }
      }

      ws.onclose = () => {
        if (wsRef.current === ws) stopHeartbeat()
        if (!mountedRef.current) return
        setConnected(false)
        wsRef.current = null
        scheduleReconnect()
      }

      ws.onerror = () => {
        ws.close()
      }
    } catch {
      scheduleReconnect()
    }
  }, [])

  const scheduleReconnect = useCallback(() => {
    cleanup()
    if (!mountedRef.current) return
    reconnectTimer.current = setTimeout(() => {
      reconnectDelay.current = Math.min(
        reconnectDelay.current * 1.5,
        MAX_RECONNECT_INTERVAL,
      )
      connect()
    }, reconnectDelay.current)
  }, [connect, cleanup])

  const sendMessage = useCallback((type: string, data: any = {}) => {
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type, data }))
    }
  }, [])

  /**
   * Subscribe to every incoming WebSocket message. Returns an unsubscribe
   * function. Safe to call from useEffect — stable identity across renders.
   */
  const subscribe = useCallback((fn: (m: WsMessage) => void) => {
    subscribersRef.current.add(fn)
    return () => { subscribersRef.current.delete(fn) }
  }, [])

  useEffect(() => {
    mountedRef.current = true
    connect()
    return () => {
      mountedRef.current = false
      cleanup()
      stopHeartbeat()
      if (wsRef.current) {
        wsRef.current.onclose = null
        wsRef.current.close()
        wsRef.current = null
      }
      setConnected(false)
    }
  }, [connect, cleanup, stopHeartbeat])

  return { connected, subscribe, sendMessage }
}
