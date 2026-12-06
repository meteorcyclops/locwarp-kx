import type { NetworkContext } from '../types/electron'

const desktopApiConfig = window.electronAPI?.getDesktopApiConfig?.()
const API = (desktopApiConfig?.baseUrl || 'http://127.0.0.1:8777').replace(/\/$/, '')
const DESKTOP_TOKEN = desktopApiConfig?.token || ''

export const getDesktopApiToken = () => DESKTOP_TOKEN
export const getApiBaseUrl = () => API
export function getWebSocketUrl(path: string): string {
  const url = new URL(path, `${API}/`)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return url.toString()
}

export interface ApiError extends Error {
  code?: string
  status?: number
  detail?: unknown
}

export interface WifiDeviceSession {
  udid: string
  name?: string
  phase: 'idle' | 'checking' | 'discovering' | 'connecting' | 'verifying' | 'ready' | 'waiting_device' | 'action_required' | 'failed' | 'cancelled' | 'disabled'
  operation_id?: string
  generation: number
  server_instance_id?: string
  revision?: number
  attempt: number
  max_attempts: number
  code?: string
  message?: string
  enabled: boolean
  auto_reconnect: boolean
  preferred_transport: 'auto' | 'wifi' | 'usb'
  preferences_configured?: boolean
  connected: boolean
  transport?: string
  verified_ip?: string
  attempted_ip?: string
  port?: number
  gps_ready: boolean | null
  last_success_unix?: number
  next_retry_at?: number
  connected_since_unix?: number
  recovery_started_at?: number | null
  recovery_deadline?: number | null
  recovery_attempts?: number
  recovery_max_attempts?: number
  waiting_reason?: string | null
  next_probe_at?: number | null
  loss_count?: number
  reconnect_success_count?: number
  reconnect_failure_count?: number
  heartbeat_state?: 'off' | 'checking' | 'alive' | 'suspect' | 'lost'
  heartbeat_last_probe_unix?: number | null
  heartbeat_last_success_unix?: number | null
  heartbeat_latency_ms?: number | null
  heartbeat_missed?: number
  heartbeat_interval_seconds?: number
  heartbeat_probe?: string
  heartbeat_transport_alive?: boolean | null
  heartbeat_error_cause?: string | null
  recent_events?: Array<{ at: number; phase: string; reason?: string }>
  updated_at: number
}

export interface WifiSessionPreferences {
  only_if_unconfigured?: boolean
  name?: string
  enabled?: boolean
  auto_reconnect?: boolean
  preferred_transport?: 'auto' | 'wifi' | 'usb'
  ip?: string
  port?: number
}

export const getWifiSessions = (signal?: AbortSignal) =>
  request<{ sessions: WifiDeviceSession[]; server_instance_id?: string }>('GET', '/api/device/wifi/sessions', undefined, { signal: signal ?? AbortSignal.timeout(4000), maxAttempts: 1 })
export const connectWifiSession = (body: { udid: string; name?: string; ip?: string; port?: number; ports?: number[]; network_signature?: string; pause_route?: boolean }) =>
  request<WifiDeviceSession>('POST', '/api/device/wifi/session/connect', body, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })
export const cancelWifiSession = (udid: string, operation_id?: string) =>
  request<WifiDeviceSession>('POST', '/api/device/wifi/session/cancel', { udid, operation_id }, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })
export const setWifiSessionPreferences = (udid: string, preferences: WifiSessionPreferences) =>
  request<WifiDeviceSession>('POST', '/api/device/wifi/session/preferences', { udid, ...preferences }, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })
export const notifyWifiSessionNetwork = (context: NetworkContext) =>
  request<unknown>('POST', '/api/device/wifi/session/network', context, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })
export const getGroupSyncStatus = (signal?: AbortSignal) =>
  request<import('../hooks/useSimulation').GroupSyncStatus>('GET', '/api/location/group/status', undefined, { signal: signal ?? AbortSignal.timeout(4000), maxAttempts: 1 })
export const setGroupPolicy = (mode: 'continue' | 'strict') =>
  request<import('../hooks/useSimulation').GroupSyncStatus>('POST', '/api/location/group/policy', { mode }, { signal: AbortSignal.timeout(4000), maxAttempts: 1 })
export const retryGroupRecovery = (group_id?: string) => request<unknown>('POST', '/api/location/group/recovery/retry', { group_id }, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })
export const cancelGroupRecovery = (group_id?: string) => request<unknown>('POST', '/api/location/group/recovery/cancel', { group_id }, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })
export const setGroupMembership = (udid: string, enabled: boolean) =>
  request<unknown>('POST', '/api/location/group/membership', { udid, enabled }, { signal: AbortSignal.timeout(12_000), maxAttempts: 1 })

function authenticatedHeaders(headers?: HeadersInit): Headers {
  const result = new Headers(headers)
  if (DESKTOP_TOKEN) result.set('X-LocWarp-Desktop-Token', DESKTOP_TOKEN)
  return result
}

// Connection-refused means backend isn't up yet, retry with backoff.
// Other HTTP errors (4xx/5xx) are real errors and propagate immediately.
function abortError(): Error {
  const error = new Error('The operation was aborted')
  error.name = 'AbortError'
  return error
}

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw abortError()
}

function waitBeforeRetry(ms: number, signal?: AbortSignal): Promise<void> {
  throwIfAborted(signal)
  return new Promise((resolve, reject) => {
    const timer = globalThis.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      globalThis.clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
      reject(abortError())
    }
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

// Connection-refused means backend isn't up yet, retry with backoff. An
// aborted request is different: it belongs to an old network epoch and must
// stop immediately rather than queueing another stale scan.
async function fetchWithRetry(url: string, opts: RequestInit, maxAttempts = 15): Promise<Response> {
  let lastErr: unknown
  for (let i = 0; i < maxAttempts; i++) {
    try {
      throwIfAborted(opts.signal ?? undefined)
      return await fetch(url, opts)
    } catch (e) {
      if (opts.signal?.aborted || (e as { name?: string })?.name === 'AbortError') throw e
      lastErr = e
      const delay = Math.min(500 + i * 300, 2000)
      await waitBeforeRetry(delay, opts.signal ?? undefined)
    }
  }
  throw lastErr ?? new Error('fetch failed')
}

// Bilingual backend error code → user-facing message.
// Looks up the currently selected language from localStorage (set by i18n/index.ts).
const ERROR_I18N: Record<string, { zh: string; en: string }> = {
  python313_missing: { zh: '需要 Python 3.13+ 才能啟動 WiFi Tunnel', en: 'Python 3.13+ is required to start the Wi-Fi tunnel' },
  tunnel_script_missing: { zh: '找不到 wifi_tunnel.py 腳本', en: 'wifi_tunnel.py script not found' },
  tunnel_spawn_failed: { zh: '無法啟動 Tunnel 進程', en: 'Failed to spawn tunnel process' },
  tunnel_exited: { zh: 'Tunnel 進程異常結束', en: 'Tunnel process exited unexpectedly' },
  tunnel_timeout: { zh: 'Tunnel 啟動逾時,請確認 iPhone 解鎖且與電腦同網段', en: 'Tunnel startup timed out, ensure iPhone is unlocked and on the same subnet' },
  no_device: { zh: '尚未連接任何 iOS 裝置,請先透過 USB 連線', en: 'No iOS device connected, connect via USB first' },
  no_position: { zh: '尚未取得目前位置,請先跳點到一個座標', en: 'No current position, teleport to a coordinate first' },
  tunnel_lost: { zh: 'WiFi Tunnel 連線中斷,請重新建立', en: 'Wi-Fi tunnel dropped, please reconnect' },
  cooldown_active: { zh: '冷卻中,請等待後再跳點', en: 'Cooldown active, wait before teleporting' },
  geocode_timeout: { zh: '地址搜尋服務回應逾時,請稍後再試或換一個搜尋來源', en: 'Address search timed out, try again later or switch the search provider' },
  geocode_unavailable: { zh: '地址搜尋服務暫時無法使用,請稍後再試或換一個搜尋來源', en: 'Address search service is unavailable, try again later or switch the search provider' },
  repair_needs_usb: { zh: '重新配對需要 USB, 請先用線連接 iPhone', en: 'Re-pair needs USB, please connect the iPhone first' },
  ddi_mount_needs_usb: { zh: '掛載 DDI 需要 USB 直連,請先插上 iPhone', en: 'Mounting DDI requires a direct USB connection, plug in the iPhone first' },
  ddi_mount_unsupported: { zh: '只有 iOS 17 以上才需要這個 DDI 掛載流程', en: 'This DDI mount flow is only needed on iOS 17 or later' },
  ddi_cache_missing: { zh: '本機找不到已快取的 Personalized DDI 素材', en: 'No cached personalized DDI files were found on this Mac' },
  ddi_mount_failed: { zh: 'DDI 掛載失敗,請確認 iPhone 已解鎖且開發者模式已開啟', en: 'DDI mount failed, make sure the iPhone is unlocked and Developer Mode is enabled' },
  ddi_not_mounted: { zh: 'Personalized DDI 尚未掛載,請先完成開發者模式重啟後再掛載 DDI', en: 'Personalized DDI is not mounted; finish the Developer Mode reboot, then mount DDI' },
  developer_mode_required: { zh: '這支 iPhone 尚未開啟開發者模式', en: 'Developer Mode is not enabled on this iPhone' },
  amfi_needs_usb: { zh: '顯示開發者模式選項需要實體 USB 直連', en: 'Revealing Developer Mode requires a direct USB connection' },
  usbmux_unavailable: { zh: '無法列出 USB 裝置,請確認驅動與 Apple Mobile Device Service 是否正常', en: 'Cannot list USB devices, check iTunes/Apple Mobile Device Service' },
  trust_failed: { zh: 'USB 信任失敗, 請在 iPhone 上點「信任」後再試', en: 'USB trust failed, tap Trust on the iPhone and retry' },
  remote_pair_failed: { zh: 'RemotePairing 記錄重建失敗，請保持 iPhone 解鎖並查看詳細錯誤', en: 'RemotePairing record rebuild failed; keep the iPhone unlocked and check the detailed error' },
  device_lost: { zh: '裝置連線中斷(USB 拔除或 Tunnel 死亡),請重新插上 USB 後再操作', en: 'Device connection lost (USB unplugged or tunnel died), please reconnect USB and try again' },
  device_lost_tunnel_dead: {
    zh: 'WiFi 連線中斷,請確認手機 WiFi 與電腦同網段、解鎖手機後再試',
    en: 'Wi-Fi tunnel dropped — confirm the iPhone is on the same subnet, unlock the screen, and retry',
  },
  device_lost_lockdown_dead: {
    zh: '裝置回應停止,請解鎖手機螢幕後再試',
    en: 'Device stopped responding — unlock the iPhone screen and retry',
  },
  device_lost_ddi_missing: {
    zh: 'Developer Disk Image 未掛載,請重新插拔 USB 或重新啟動裝置',
    en: 'Developer Disk Image is not mounted — replug USB or reboot the device',
  },
  device_lost_usb_gone: {
    zh: 'USB 已拔除,請重新插上後再操作',
    en: 'USB cable disconnected — plug it back in and retry',
  },
  max_devices_reached: {
    zh: '已連接最多 3 台裝置',
    en: 'Maximum 3 devices connected',
  },
  ios_unsupported: {
    zh: '裝置 iOS 版本過舊,LocWarp 僅支援 iOS 16 以上。請升級 iOS 後再試。',
    en: 'This device runs an unsupported iOS version. LocWarp requires iOS 16 or later. Please update and try again.',
  },
}

function currentLang(): 'zh' | 'en' {
  try {
    const v = localStorage.getItem('locwarp.lang')
    if (v === 'en' || v === 'zh') return v
  } catch { /* ignore */ }
  return (typeof navigator !== 'undefined' && navigator.language?.toLowerCase().startsWith('zh')) ? 'zh' : 'en'
}

// Tack a "did you forget Developer Mode?" hint onto any error mentioning
// pymobiledevice3's InvalidService — that's almost always the cause of
// that exception (Developer Mode disabled / not visible on the iPhone).
function maybeAttachDevModeHint(msg: string): string {
  if (/InvalidService/i.test(msg)) {
    const hint = currentLang() === 'zh'
      ? ' (請檢查 iPhone 開發者模式是否已啟用:設定 → 隱私權與安全性 → 開發者模式)'
      : ' (Check that Developer Mode is enabled on the iPhone: Settings → Privacy & Security → Developer Mode)'
    return msg + hint
  }
  return msg
}

function formatError(detail: unknown, fallback: string): string {
  if (typeof detail === 'string') return maybeAttachDevModeHint(detail)
  if (detail && typeof detail === 'object') {
    const d = detail as { code?: string; reason?: string; message?: string }
    // Composite lookup: device_lost + reason → tunnel_dead/lockdown_dead/etc
    // gives a more specific message than the generic device_lost fallback.
    if (d.code && d.reason) {
      const composite = `${d.code}_${d.reason}`
      if (ERROR_I18N[composite]) return ERROR_I18N[composite][currentLang()]
    }
    if (d.code && ERROR_I18N[d.code]) return ERROR_I18N[d.code][currentLang()]
    if (d.message) return maybeAttachDevModeHint(d.message)
  }
  return maybeAttachDevModeHint(fallback)
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  options?: { signal?: AbortSignal; maxAttempts?: number },
): Promise<T> {
  const opts: RequestInit = {
    method,
    headers: authenticatedHeaders({ 'Content-Type': 'application/json' }),
    signal: options?.signal,
  }
  if (body !== undefined) opts.body = JSON.stringify(body)
  const res = await fetchWithRetry(`${API}${path}`, opts, options?.maxAttempts)
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText })) as { detail?: unknown }
    const failure = new Error(formatError(err.detail, res.statusText)) as ApiError
    const detail = err?.detail
    if (detail && typeof detail === 'object' && typeof (detail as { code?: unknown }).code === 'string') {
      failure.code = String((detail as { code: string }).code)
    }
    failure.status = res.status
    failure.detail = detail
    throw failure
  }
  return res.json()
}

// Device
export const listDevices = (signal?: AbortSignal) => request<any[]>('GET', '/api/device/list', undefined, { signal })
export const connectDevice = (udid: string) => request<any>('POST', `/api/device/${udid}/connect`)
export const disconnectDevice = (udid: string) => request<any>('DELETE', `/api/device/${udid}/connect`)
export const mountPersonalizedDdi = (udid: string) => request<any>('POST', `/api/device/${encodeURIComponent(udid)}/ddi/mount`)
export const wifiConnect = (ip: string) => request<any>('POST', '/api/device/wifi/connect', { ip })
export const wifiScan = (signal?: AbortSignal) => request<any[]>('GET', '/api/device/wifi/scan', undefined, { signal })
// ports: extra RemotePairing port candidates the backend walks if `port` is
// stale. iOS re-picks the port on every boot, so a remembered one often is.
export const wifiTunnelStartAndConnect = (ip: string, port = 49152, udid?: string, ports?: number[], signal?: AbortSignal, rescan = true) =>
  request<any>('POST', '/api/device/wifi/tunnel/start-and-connect', {
    ip, port,
    ...(udid ? { udid } : {}),
    ...(ports && ports.length ? { ports } : {}),
    rescan,
  }, { signal })
export interface TunnelInfo {
  udid: string
  rsd_address?: string
  rsd_port?: number
  interface?: string
  protocol?: string
  // Newer backends advertise the platform's actual tunnel capacity. Keep it
  // optional so older packaged backends remain compatible (the frontend
  // falls back to the three-device group ceiling).
  max_devices?: number
}
export interface ConnectionHealth {
  udid: string
  state: 'usb_absent' | 'stabilizing' | 'connecting' | 'connected' | 'reconnect_backoff' | 'usb_flapping'
  usb_disconnects_5m: number
  likely_hardware?: boolean
  is_connected?: boolean
  retry_in_seconds?: number
  retry_at_unix?: number
  attempt?: number
  stable_samples?: number
  required_samples?: number
  connected_since_unix?: number
  connection_uptime_seconds?: number
  last_disconnect_unix?: number
  last_reconnect_unix?: number
  location_active?: boolean
  location_channel_state?: 'idle' | 'healthy' | 'recovering' | 'unavailable'
  last_location_success_unix?: number
  last_location_success_age_seconds?: number
  last_location_recovery_unix?: number
  location_stall_seconds?: number
  location_recovery_reason?: string
  location_recovery_phase?: string
  recovery_transport?: string
  recovery_phase?: 'discovery' | 'port_scan' | 'handshake' | 'rebuilding' | 'retry_wait' | 'recovered' | 'terminal' | string
  recovery_attempt?: number
  recovery_max_attempts?: number
  recovery_reason?: string
  recovery_retry_in_seconds?: number
  recovery_endpoint?: string
  recovery_started_unix?: number
  recovery_finished_unix?: number
  requires_usb_repair?: boolean
}
export const getConnectionDiagnostics = () =>
  request<{ devices: ConnectionHealth[]; usb_flapping: boolean }>('GET', '/api/diagnostics/connection')
export interface SystemDiagnosticsDevice {
  udid: string
  name?: string | null
  ios_version?: string | null
  connection_type?: string | null
  connection_state?: string | null
  connection_ready?: boolean | null
  registry_present?: boolean
  tunnel?: {
    mode?: string | null
    state?: string | null
    ready?: boolean | null
    check?: string | null
    worker_pid?: number | null
    local_runner_alive?: boolean | null
    end_to_end_verified?: boolean | null
    worker_observed_at_unix?: number | null
    worker_age_seconds?: number | null
    worker_state?: string | null
    worker_last_error?: string | null
    terminal_reason?: string | null
  } | null
  gps?: {
    state?: string | null
    active?: boolean | null
    channel_state?: string | null
    last_success_unix?: number | null
    last_success_age_seconds?: number | null
    last_recovery_unix?: number | null
    recovery_reason?: string | null
    recovery_phase?: string | null
    stall_seconds?: number | null
    ready?: boolean | null
    check?: string | null
    end_to_end_verified?: boolean | null
  } | null
}
export interface SystemDiagnostics {
  status: 'healthy' | 'degraded'
  app_version: string
  uptime_seconds: number
  platform: {
    system: string
    release: string
    machine: string
    python: string
  }
  dependencies: {
    pymobiledevice3: string | null
    pmd_pytcp: string | null
  }
  counts: {
    connected_devices: number
    simulation_engines: number
    wifi_tunnels: number
    gps_ready_devices: number
    recovering_devices: number
    max_devices: number | null
  }
  group: {
    status: string
    strict_sync: boolean | null
    expected_count: number
    ready_count: number
    missing_udids: string[]
    last_ack_delta_ms: number | null
    max_ack_delta_ms: number | null
  } | null
  /** Per-device evidence; optional for compatibility with older backends. */
  devices?: SystemDiagnosticsDevice[]
  checked_at_unix: number
}
export const getSystemDiagnostics = (signal?: AbortSignal) =>
  request<SystemDiagnostics>('GET', '/api/diagnostics/system', undefined, { maxAttempts: 1, signal })

/** Privacy-safe summary of the last days (backend core/diagnostic_report.py). */
export interface DiagnosticReport {
  generated_at: number
  days: number
  text: string
  petals: { sessions: number; hours: number; switches: number; stop_count: number }
  backend: {
    connection: Record<string, { count: number; last_at: number | null }>
    gps_stalls: { at: number; seconds: number }[]
  }
}
export const getDiagnosticReport = (days = 7, signal?: AbortSignal) =>
  request<DiagnosticReport>('GET', `/api/diagnostics/report?days=${days}`, undefined, { maxAttempts: 1, signal })
export const saveDiagnosticReport = (days = 7) =>
  request<{ file: string }>('POST', `/api/diagnostics/report/save?days=${days}`, undefined, { maxAttempts: 1 })
// StepEditor signing (backend core/step_editor_renewal.py): the cached app's
// profile expiry and a forced renewal through the external refresh script.
export interface StepEditorRenewalStatus {
  state: 'idle' | 'running' | 'succeeded' | 'failed'
  error: string | null
  started_at: number | null
  finished_at: number | null
  previous_expires_at: number | null
  expires_at: number | null
  ready: boolean
  unavailable_reason: string | null
  supports_force: boolean
  running_elsewhere: boolean
  last_renewed_at: number | null
}
export const getStepEditorRenewal = (signal?: AbortSignal) =>
  request<StepEditorRenewalStatus>('GET', '/api/step-editor/renewal', undefined, { maxAttempts: 1, signal })
export const renewStepEditor = () =>
  request<StepEditorRenewalStatus>('POST', '/api/step-editor/renewal/renew', { confirmed: true }, { maxAttempts: 1 })
export const wifiTunnelStatus = (signal?: AbortSignal) =>
  request<{
    tunnels: TunnelInfo[]
    running: boolean
    rsd_address?: string
    rsd_port?: number
    max_devices?: number
  }>(
    'GET', '/api/device/wifi/tunnel/status', undefined, { signal },
  )
export const wifiTunnelDiscover = (signal?: AbortSignal) => request<{
  devices: {
    ip: string
    port: number
    ports?: number[]
    host: string
    name: string
    udid?: string
    reachable?: boolean
    unreachable?: boolean
  }[]
}>('GET', '/api/device/wifi/tunnel/discover', undefined, { signal })
export const wifiTunnelFindPort = (ip: string, signal?: AbortSignal) =>
  request<{ ip: string; ports: number[] }>('POST', '/api/device/wifi/tunnel/find_port', { ip }, { signal })
// udid: stop one specific tunnel; omit to stop all (legacy stop-all)
export const wifiTunnelStop = (udid?: string) =>
  request<{ status: string; udid?: string; udids?: string[] }>(
    'POST', '/api/device/wifi/tunnel/stop', udid ? { udid } : {},
  )
export const wifiRepair = (udid?: string) => request<{ status: string; udid: string; name: string; ios_version: string; remote_record_regenerated: boolean; connection_refreshed: boolean }>(
  'POST', '/api/device/wifi/repair', udid ? { udid } : {},
)
// WiFi tunnel keep-alive: backend re-pushes the current simulated location
// to idle tunnels so iOS doesn't drop the RSD socket when the screen is off.
export const wifiKeepaliveGet = () => request<{ enabled: boolean }>('GET', '/api/device/wifi/tunnel/keepalive')
export const wifiKeepaliveSet = (enabled: boolean) =>
  request<{ enabled: boolean }>('POST', '/api/device/wifi/tunnel/keepalive', { enabled })
export const amfiRevealDeveloperMode = (udid: string) =>
  request<{
    status: 'revealed' | 'already_enabled';
    udid: string;
    developer_mode_enabled: boolean;
    next_step: 'enable_on_device' | null;
  }>('POST', `/api/device/${encodeURIComponent(udid)}/amfi/reveal-developer-mode`)

// Bookmark UI state (expand/collapse per category, persisted in settings.json)
export const getBookmarkUiState = () =>
  request<{ expanded_categories: string[] | null }>('GET', '/api/bookmarks/ui-state')
export const setBookmarkUiState = (expanded_categories: string[]) =>
  request<{ status: string; expanded_categories: string[] }>('POST', '/api/bookmarks/ui-state', { expanded_categories })

// Location simulation
// Every action accepts an optional `udid` so the caller can target a specific
// device in group mode. When omitted, the backend routes to the primary engine.
const ud = (udid?: string | null) => (udid ? { udid } : {})
const qs = (udid?: string | null) => (udid ? `?udid=${encodeURIComponent(udid)}` : '')

export const teleport = (lat: number, lng: number, udid?: string, requireIdle = false) =>
  request<any>('POST', '/api/location/teleport', {
    lat,
    lng,
    ...ud(udid),
    ...(requireIdle ? { require_idle: true } : {}),
  })
export interface BatchTeleportResult {
  status: 'ok' | 'partial_failed'
  ok: string[]
  failed: Array<{ udid: string; reason: string; status_code?: number }>
  total: number
  lat: number
  lng: number
}
export const teleportBatch = (lat: number, lng: number, udids: string[], requireIdle = true) =>
  request<BatchTeleportResult>('POST', '/api/location/teleport/batch', {
    lat,
    lng,
    udids,
    require_idle: requireIdle,
  })
export const goldDittoCycle = (lat: number, lng: number, hold_ms = 500, udid?: string) =>
  request<any>('POST', '/api/location/goldditto/cycle', { lat, lng, hold_ms, ...ud(udid) })
export interface SpeedOpts { speed_kmh?: number | null; speed_min_kmh?: number | null; speed_max_kmh?: number | null }
export interface PauseOpts { pause_enabled?: boolean; pause_min?: number; pause_max?: number }
const sp = (o?: SpeedOpts) => ({
  speed_kmh: o?.speed_kmh ?? null,
  speed_min_kmh: o?.speed_min_kmh ?? null,
  speed_max_kmh: o?.speed_max_kmh ?? null,
})
const pp = (o?: PauseOpts) => (o ? {
  pause_enabled: o.pause_enabled ?? true,
  pause_min: o.pause_min ?? 5,
  pause_max: o.pause_max ?? 20,
} : {})
const sl = (v?: boolean) => (v ? { straight_line: true } : {})
const re = (v?: string | null) => (v ? { route_engine: v } : {})
export type JumpOpts = { jump_mode?: boolean; jump_pre_delay?: number; jump_post_delay?: number }
const jm = (o?: JumpOpts) => (o?.jump_mode ? {
  jump_mode: true,
  jump_pre_delay: o.jump_pre_delay ?? 2,
  jump_post_delay: o.jump_post_delay ?? 4,
} : {})
export const navigate = (lat: number, lng: number, mode: string, speed?: SpeedOpts, udid?: string, straightLine?: boolean, routeEngine?: string) =>
  request<any>('POST', '/api/location/navigate', { lat, lng, mode, ...sp(speed), ...sl(straightLine), ...re(routeEngine), ...ud(udid) })
export const startLoop = (waypoints: { lat: number; lng: number }[], mode: string, speed?: SpeedOpts, pause?: PauseOpts, udid?: string, straightLine?: boolean, lapCount?: number | null, routeEngine?: string, jump?: JumpOpts) =>
  request<any>('POST', '/api/location/loop', { waypoints, mode, ...sp(speed), ...pp(pause), ...sl(straightLine), ...re(routeEngine), ...ud(udid), ...(lapCount != null && lapCount > 0 ? { lap_count: lapCount } : {}), ...jm(jump) })
export const multiStop = (waypoints: { lat: number; lng: number }[], mode: string, stop_duration: number, loop: boolean, speed?: SpeedOpts, pause?: PauseOpts, udid?: string, straightLine?: boolean, routeEngine?: string, jump?: JumpOpts) =>
  request<any>('POST', '/api/location/multistop', { waypoints, mode, stop_duration, loop, ...sp(speed), ...pp(pause), ...sl(straightLine), ...re(routeEngine), ...ud(udid), ...jm(jump) })
export const randomWalk = (center: { lat: number; lng: number }, radius_m: number, mode: string, speed?: SpeedOpts, pause?: PauseOpts, udid?: string, seed?: number | null, straightLine?: boolean, routeEngine?: string, centerMode?: string, forward?: { enabled: boolean; turnDeg: number }) =>
  request<any>('POST', '/api/location/randomwalk', { center, radius_m, mode, ...sp(speed), ...pp(pause), ...sl(straightLine), ...re(routeEngine), ...ud(udid), ...(seed != null ? { seed } : {}), ...(centerMode ? { center_mode: centerMode } : {}), ...(forward?.enabled ? { forward_enabled: true, forward_turn_deg: forward.turnDeg } : {}) })
export const joystickStart = (mode: string, udid?: string) =>
  request<any>('POST', '/api/location/joystick/start', { mode, ...ud(udid) })
export const joystickStop = (udid?: string) => request<any>('POST', `/api/location/joystick/stop${qs(udid)}`)
export const pauseSim = (udid?: string) => request<any>('POST', `/api/location/pause${qs(udid)}`)
export const resumeSim = (udid?: string) => request<any>('POST', `/api/location/resume${qs(udid)}`)
export const restoreSim = (udid?: string) => request<any>('POST', `/api/location/restore${qs(udid)}`)
export const stopSim = (udid?: string) => request<any>('POST', `/api/location/stop${qs(udid)}`)
// Live waypoint insert into a running multi-stop / loop. Returns
// {ok, mode: 'live'|'deferred', splice_in_past}. Frontend fans out
// to every connected udid in group mode so all engines stay aligned
// on the same waypoint list.
export const insertWaypoint = (after_index: number, lat: number, lng: number, udid?: string) =>
  request<{ ok: boolean; mode?: 'live' | 'deferred'; splice_in_past?: boolean; reason?: string }>(
    'POST', '/api/location/insert_waypoint', { after_index, lat, lng, ...ud(udid) },
  )
export const getStatus = (udid?: string) => request<any>('GET', `/api/location/status${qs(udid)}`)
// Unlike the legacy status endpoint, this never discovers/reconnects devices.
export const getSimulationSnapshot = (signal?: AbortSignal) =>
  request<import('../utils/simulationSnapshot').SimulationSnapshot>(
    'GET', '/api/location/snapshot', undefined, { signal, maxAttempts: 1 },
  )

// Cooldown
export const getCooldownStatus = () => request<any>('GET', '/api/location/cooldown/status')
export const setCooldownEnabled = (enabled: boolean) =>
  request<any>('PUT', '/api/location/cooldown/settings', { enabled })
export const dismissCooldown = () => request<any>('POST', '/api/location/cooldown/dismiss')

// Coord format
export const getCoordFormat = () => request<any>('GET', '/api/location/settings/coord-format')
export const setCoordFormat = (format: string) =>
  request<any>('PUT', '/api/location/settings/coord-format', { format })

// Geocoding — forward search.
//
// Provider + API key are read from localStorage on every call so the
// caller doesn't have to thread them through the component tree. If
// the user picked Google but never saved a key, fall back to ArcGIS
// silently rather than letting the backend 400.
export const searchAddress = (q: string) => {
  let provider = 'arcgis'
  let googleKey = ''
  let arcgisKey = ''
  try {
    provider = localStorage.getItem('locwarp.geocode_provider') || 'arcgis'
    googleKey = localStorage.getItem('locwarp.google_geocode_key') || ''
    arcgisKey = localStorage.getItem('locwarp.arcgis_geocode_key') || ''
  } catch { /* storage disabled */ }
  if (provider === 'google' && !googleKey) provider = 'arcgis'
  const params = new URLSearchParams({ q, provider })
  if (provider === 'google') params.set('google_key', googleKey)
  // ArcGIS works keyless; the user's own key is optional.
  if (provider === 'arcgis' && arcgisKey) params.set('arcgis_key', arcgisKey)
  return request<any[]>('GET', `/api/geocode/search?${params.toString()}`)
}
// The backend caches reverse results per ~100 m cell. Pass precise=true
// when the label names a saved spot or answers "what's here", so a
// neighbouring lookup's name is never reused.
export const reverseGeocode = (lat: number, lng: number, precise = false) =>
  request<any>('GET', `/api/geocode/reverse?lat=${lat}&lng=${lng}${precise ? '&precise=true' : ''}`)

// Mirror the desktop's geocode provider choice to the backend so the phone
// page (which can't read renderer localStorage) honours the same provider.
export const setGeocodeProviderPref = (provider: string, googleKey: string = '', arcgisKey: string = '') =>
  request<any>('PUT', '/api/geocode/provider-pref', { provider, google_key: googleKey, arcgis_key: arcgisKey })
export const lookupTimezone = (lat: number, lng: number) =>
  request<{ zone: string; gmt_offset_seconds: number; abbreviation: string; timestamp: number } | null>(
    'GET', `/api/geocode/timezone?lat=${lat}&lng=${lng}`,
  )

// Weather — Open-Meteo (free, global, no API key, ~10k req/day per client IP).
// Called directly from the renderer so each user queries from their own IP
// and keeps their own quota; we never proxy through the backend.
export async function lookupWeather(lat: number, lng: number): Promise<{ tempC: number; code: number } | null> {
  try {
    const url = `https://api.open-meteo.com/v1/forecast?latitude=${lat.toFixed(4)}&longitude=${lng.toFixed(4)}&current=temperature_2m,weather_code`
    const res = await fetch(url, { cache: 'no-store' })
    if (!res.ok) return null
    const data = await res.json()
    const c = data?.current
    if (!c) return null
    const tempC = Number(c.temperature_2m)
    const code = Number(c.weather_code)
    if (!Number.isFinite(tempC) || !Number.isFinite(code)) return null
    return { tempC, code }
  } catch {
    return null
  }
}
export const routeOptimize = (
  waypoints: { lat: number; lng: number }[],
  profile = 'foot',
  keep_first = true,
  engine = 'osrm',
  straightLine = false,
) =>
  request<{ waypoints: { lat: number; lng: number }[]; total_distance_m: number; total_duration_s: number; used_estimate?: boolean }>(
    'POST', '/api/geocode/route-optimize', { waypoints, profile, keep_first, engine, ...(straightLine ? { straight_line: true } : {}) },
  )

// Bookmarks
export const getBookmarks = () => request<any>('GET', '/api/bookmarks')
export const createBookmark = (bm: any) => request<any>('POST', '/api/bookmarks', bm)
export const updateBookmark = (id: string, bm: any) => request<any>('PUT', `/api/bookmarks/${id}`, bm)
export const deleteBookmark = (id: string) => request<any>('DELETE', `/api/bookmarks/${id}`)
export const moveBookmarks = (ids: string[], catId: string) =>
  request<any>('POST', '/api/bookmarks/move', { bookmark_ids: ids, target_category_id: catId })
export const reorderBookmarks = (categoryId: string, bookmarkIds: string[]) =>
  request<{ reordered: number }>('POST', '/api/bookmarks/reorder', {
    category_id: categoryId,
    bookmark_ids: bookmarkIds,
  })
export const getCategories = () => request<any[]>('GET', '/api/bookmarks/categories')
export const createCategory = (cat: any) => request<any>('POST', '/api/bookmarks/categories', cat)
export const updateCategory = (id: string, cat: any) => request<any>('PUT', `/api/bookmarks/categories/${id}`, cat)
export const deleteCategory = (id: string) => request<any>('DELETE', `/api/bookmarks/categories/${id}`)
export const reorderBookmarkCategories = (categoryIds: string[]) =>
  request<{ reordered: number }>('POST', '/api/bookmarks/categories/reorder', { category_ids: categoryIds })

async function downloadAuthenticated(path: string, fallbackName: string): Promise<void> {
  const res = await fetchWithRetry(`${API}${path}`, {
    method: 'GET',
    headers: authenticatedHeaders(),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(formatError(err.detail, res.statusText))
  }
  const blob = await res.blob()
  const disposition = res.headers.get('content-disposition') || ''
  const encoded = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  const plain = disposition.match(/filename="?([^";]+)"?/i)?.[1]
  const filename = encoded ? decodeURIComponent(encoded) : (plain || fallbackName)
  const url = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}

export const exportBookmarks = () => downloadAuthenticated('/api/bookmarks/export', 'bookmarks.json')

// Recent places: last 20 flights.
// kind distinguishes the entry point AND the action, so the UI can show
// a clear label ("座標 / 瞬移 / 導航 / 地址") and re-fly with the same
// action the user originally invoked.
export type RecentKind = 'teleport' | 'navigate' | 'search' | 'coord_teleport' | 'coord_navigate'
export interface RecentEntry { lat: number; lng: number; kind: RecentKind; name: string; ts: number }
export const getRecent = () => request<RecentEntry[]>('GET', '/api/recent')
export const pushRecent = (entry: { lat: number; lng: number; kind: RecentKind; name?: string | null }) =>
  request<RecentEntry>('POST', '/api/recent', entry)
export const clearRecent = () => request<{ status: string }>('DELETE', '/api/recent')
export const importBookmarks = (data: any) => request<{ imported: number }>('POST', '/api/bookmarks/import', data)

export const getInitialPosition = () =>
  request<{ position: { lat: number; lng: number } | null }>('GET', '/api/location/settings/initial-position')
export const setInitialPosition = (lat: number | null, lng: number | null) =>
  request<{ position: { lat: number; lng: number } | null }>('PUT', '/api/location/settings/initial-position', { lat, lng })

export const openLog = () => request<{ status: string; path: string }>('POST', '/api/system/open-log')
export const openLogFolder = () => request<{ status: string; path: string }>('POST', '/api/system/open-log-folder')

export const applySpeed = (mode: string, opts: { speed_kmh?: number | null; speed_min_kmh?: number | null; speed_max_kmh?: number | null }, udid?: string) =>
  request<{ status: string; speed_mps: number }>('POST', '/api/location/apply-speed', {
    mode,
    speed_kmh: opts.speed_kmh ?? null,
    speed_min_kmh: opts.speed_min_kmh ?? null,
    speed_max_kmh: opts.speed_max_kmh ?? null,
    ...ud(udid),
  })

// Crash-safe route candidates.  Reading/previewing is side-effect free;
// resuming requires the caller to pass confirm=true explicitly.
export interface RouteCheckpoint {
  schema_version: number
  checkpoint_id: string
  session_id: string
  revision: number
  udid: string
  created_at: string
  updated_at: string
  status: string
  state: string
  reason?: string | null
  current_position?: { lat: number; lng: number } | null
  position_sequence: number
  members: string[]
  route: Record<string, unknown>
  loop: Record<string, unknown>
  point: Record<string, unknown>
  speed: Record<string, unknown>
  pause: Record<string, unknown>
  snapshot: Record<string, unknown>
}
export const getRouteCheckpoint = (udid?: string) =>
  request<{ status: string; count?: number; udid?: string; checkpoint?: RouteCheckpoint | null; checkpoints?: RouteCheckpoint[] }>('GET', `/api/location/checkpoint${qs(udid)}`)
export const previewRouteCheckpoint = (udid?: string) =>
  request<{ status: string; requires_confirmation?: boolean; udid?: string; checkpoint?: RouteCheckpoint | null }>('POST', '/api/location/checkpoint/resume', { udid: udid ?? null, confirm: false })
export const resumeRouteCheckpoint = (udid: string, confirm = true) =>
  request<{ status: string; udid: string; kind?: string; checkpoint_id?: string }>('POST', '/api/location/checkpoint/resume', { udid, confirm })
export const discardRouteCheckpoint = (udid?: string) =>
  request<{ status: string; udid?: string }>('DELETE', `/api/location/checkpoint${qs(udid)}`)
export interface RouteCheckpointGroupResult {
  status: string
  strict_sync?: boolean
  udids?: string[]
  started_udids?: string[]
  failed?: Array<{ udid?: string; reason?: string; state?: string }>
  missing_udids?: string[]
  checkpoint_ids?: string[]
  preflight?: {
    ok: boolean
    failed?: Array<{ udid?: string; reason?: string; state?: string }>
    missing_udids?: string[]
  }
}
export const resumeRouteCheckpointGroup = (udids: string[], confirm = true) =>
  request<RouteCheckpointGroupResult>('POST', '/api/location/checkpoint/resume-group', { udids, confirm })
export const discardRouteCheckpointGroup = (udids: string[], confirm = true) =>
  request<RouteCheckpointGroupResult>('POST', '/api/location/checkpoint/discard-group', { udids, confirm })

// Routes
export const planRoute = (start: any, end: any, profile: string) =>
  request<any>('POST', '/api/route/plan', { start, end, profile })
export const getSavedRoutes = () => request<any[]>('GET', '/api/route/saved')
export const saveRoute = (route: any) => request<any>('POST', '/api/route/saved', route)
// Replace an existing saved route in-place (overwrite-on-save). Keeps the
// original id and created_at, updates everything else.
export const replaceRoute = (id: string, route: any) =>
  request<any>('PUT', `/api/route/saved/${id}`, route)
export const deleteRoute = (id: string) => request<any>('DELETE', `/api/route/saved/${id}`)
export const renameRoute = (id: string, name: string) => request<any>('PATCH', `/api/route/saved/${id}`, { name })
export const moveRoutes = (route_ids: string[], target_category_id: string) =>
  request<{ moved: number }>('POST', '/api/route/saved/move', { route_ids, target_category_id })
export const reorderRoutes = (categoryId: string, routeIds: string[]) =>
  request<{ reordered: number }>('POST', '/api/route/saved/reorder', {
    category_id: categoryId,
    route_ids: routeIds,
  })
export const reorderRouteCategories = (categoryIds: string[]) =>
  request<{ reordered: number }>('POST', '/api/route/categories/reorder', { category_ids: categoryIds })

// Route categories (mirror of bookmark categories)
export const listRouteCategories = () =>
  request<any[]>('GET', '/api/route/categories')
export const createRouteCategory = (name: string, color = '#6c8cff') =>
  request<any>('POST', '/api/route/categories', { name, color })
export const updateRouteCategory = (id: string, fields: { name?: string; color?: string }) =>
  request<any>('PUT', `/api/route/categories/${id}`, { id, name: fields.name ?? '', color: fields.color ?? '#6c8cff' })
export const deleteRouteCategory = (id: string) =>
  request<any>('DELETE', `/api/route/categories/${id}`)

// GPX import/export
export async function importGpx(file: File): Promise<{ status: string; id: string; points: number }> {
  const form = new FormData()
  form.append('file', file)
  const res = await fetch(`${API}/api/route/gpx/import`, {
    method: 'POST',
    body: form,
    headers: authenticatedHeaders(),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(formatError(err.detail, res.statusText))
  }
  return res.json()
}

export const exportGpx = (routeId: string) =>
  downloadAuthenticated(`/api/route/gpx/export/${encodeURIComponent(routeId)}`, `route-${routeId}.gpx`)

// Bulk JSON export / import for saved routes
export const exportAllRoutes = () =>
  downloadAuthenticated('/api/route/saved/export', 'locwarp-routes.json')

export const importAllRoutes = (data: { routes: any[]; categories?: any[] }) =>
  request<{ imported: number }>('POST', '/api/route/saved/import', data)
