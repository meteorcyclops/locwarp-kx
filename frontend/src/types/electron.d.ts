export interface LocatePcResult {
  ok: boolean
  lat?: number
  lng?: number
  accuracy?: number
  via?: 'windows' | 'ipwho.is' | 'ipapi.co' | 'freeipapi.com'
  code?: 'DENIED' | 'TIMEOUT' | 'UNKNOWN' | 'ERROR' | 'SPAWN_FAILED' | 'NODATA' | 'ALL_FAILED'
  message?: string
}

export type RenderMode = 'hardware' | 'software'

export interface RenderModeInfo {
  mode: RenderMode
  saved: RenderMode | null
  isWin10: boolean
}

export interface RestartBackendResult {
  ok: boolean
}

export interface DesktopApiConfig {
  baseUrl: string
  token: string
}

export interface NetworkContext {
  signature: string
  interfaceName: string | null
  ipv4: string | null
  cidr: number | null
  subnet: string | null
  changedAt: number
}

export interface GpsWatchRegion {
  displayId: number
  displayBounds: { x: number; y: number; width: number; height: number }
  scaleFactor: number
  x: number
  y: number
  width: number
  height: number
}

export interface GpsWatchCaptureTelemetry {
  /** Cumulative ScreenCaptureKit callbacks accepted by the helper. */
  capturedFrameCount?: number
  /** Cumulative frames admitted to Vision OCR by the helper. */
  processedFrameCount?: number
  /** Cumulative frames discarded by the helper capture mailbox. */
  captureDroppedCount?: number
  /** Capture mailbox occupancy at the time the event was emitted. */
  queuedFrameCount?: number
  /** Whether Vision currently owns an OCR frame. */
  ocrInFlight?: boolean
  /** Cumulative frames rejected because they waited too long for OCR. */
  staleFrameCount?: number
  /** Age of the most recently captured frame, in milliseconds. */
  lastCaptureAgeMs?: number
  /** Age of the most recent completed OCR result, in milliseconds. */
  lastOcrAgeMs?: number
}

export interface GpsWatchLatencyTelemetry {
  /** Capture callback to Vision start. */
  captureToOcrMs?: number
  /** Time spent inside Vision OCR. */
  ocrDurationMs?: number
  /** Capture callback to OCR result emission. */
  captureToResultMs?: number
  /** Renderer parser/detector time. */
  parseMs?: number
}

export interface GpsWatchEvent {
  event: 'ready' | 'permission' | 'started' | 'frame' | 'warning' | 'status' | 'error' | 'stopping' | 'stopped'
  state?: string
  code?: string | number | null
  message?: string
  reason?: string
  frame?: number
  text?: string
  texts?: Array<{ text: string; confidence?: number; boundingBox?: number[] }>
  candidates?: Array<{
    latitude: number
    longitude: number
    text: string
    confidence?: number
    boundingBox?: number[]
  }>
  captureDroppedCount?: number
  capturedFrameCount?: number
  processedFrameCount?: number
  queuedFrameCount?: number
  ocrInFlight?: boolean
  staleFrameCount?: number
  lastCaptureAgeMs?: number
  lastOcrAgeMs?: number
  latency?: GpsWatchLatencyTelemetry
  capture?: GpsWatchCaptureTelemetry
}

export type MushroomNotificationStatus = 'shown' | 'failed' | 'unconfirmed' | 'duplicate'
export type MushroomNotificationEvent = 'show' | 'failed' | null
export interface MushroomNotificationResult {
  /** Whether the native notification was confirmed by Electron's `show` event. */
  ok: boolean
  /** Whether this invocation reached native Notification.show(). */
  requested: boolean
  /** Terminal status; `unconfirmed` means show() returned but no native event arrived in time. */
  status: MushroomNotificationStatus
  /** Native event observed for this request, if any. */
  event: MushroomNotificationEvent
  reason?: string
  duplicate?: boolean
}

declare global {
  interface Window {
    electronAPI?: {
      notifyMushroomHit?: (payload: { key: string; message: string; kind?: 'hit' | 'candidate' }) => Promise<MushroomNotificationResult>
      /** Desktop notice when something stopped and needs the user (electron/stop-notification.js). */
      notifyStop?: (payload: { key: string; message: string; kind: 'petal' | 'route' | 'runner' }) => Promise<MushroomNotificationResult>
      platform: NodeJS.Platform
      runtimeVersions?: {
        electron: string
        chromium: string
        node: string
        platform: string
        arch: string
      }
      locatePc(): Promise<LocatePcResult>
      getRenderMode(): Promise<RenderModeInfo>
      setRenderMode(mode: RenderMode): Promise<{ ok: boolean }>
      relaunchApp(): Promise<void>
      restartBackend(): Promise<RestartBackendResult>
      // null when the caller is not the main window (main process sender check).
      getDesktopApiConfig(): DesktopApiConfig | null
      getNetworkContext?(): Promise<NetworkContext>
      onNetworkContextChanged?(callback: (context: NetworkContext) => void): () => void
      onBackendExited?(callback: (info: { code: number | null; signal: string | null }) => void): () => void
      getLastUnexpectedBackendExit?(): Promise<{ code: number | null; signal: string | null } | null>
      gpsWatch?: {
        selectRegion(): Promise<{ ok: boolean; code?: string; region?: GpsWatchRegion }>
        start(region: GpsWatchRegion): Promise<{ ok: boolean; code?: string; state?: string; helper?: string }>
        stop(): Promise<{ ok: boolean; state?: string }>
        status(): Promise<{ state: string; region: GpsWatchRegion | null; supported: boolean }>
        updateStatus(status: {
          mode: 'latest' | 'complete'
          queued: number
          succeeded: number
          skipped: number
          framesSkipped?: number
        }): Promise<{ ok: boolean }>
        showMain(): Promise<{ ok: boolean }>
        onEvent(callback: (event: GpsWatchEvent) => void): () => void
      }
      clipboard?: {
        readText(): Promise<string> | string
        writeText(text: string): Promise<void> | void
      }
    }
  }
}

export {}
