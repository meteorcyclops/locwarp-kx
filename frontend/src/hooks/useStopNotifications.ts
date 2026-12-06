import { useEffect } from 'react'
import type { WsMessage } from './useWebSocket'
import { RouteStopTracker } from '../utils/routeStopTracker'
import { sendStopNotice } from '../services/stopNotification'

/** Notify when a running route stays stopped after the phone dropped. */
export function useStopNotifications(subscribe: (callback: (message: WsMessage) => void) => () => void): void {
  useEffect(() => {
    const tracker = new RouteStopTracker((notice) => { void sendStopNotice('route', notice) })
    const unsubscribe = subscribe((message) => tracker.handle(message))
    return () => {
      unsubscribe()
      tracker.dispose()
    }
  }, [subscribe])
}
