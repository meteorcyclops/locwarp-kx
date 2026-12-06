import React from 'react'
import { createRoot } from 'react-dom/client'
import 'leaflet/dist/leaflet.css'
import '../../src/styles.css'
import '../../src/navigation.css'
import { I18nProvider } from '../../src/i18n'

const scenario = new URLSearchParams(location.search).get('scenario') || 'offline'
const connected = scenario !== 'offline'
const phone = { udid: 'preview-device', name: '預覽 iPhone', ios_version: '26', connection_type: 'USB', is_connected: true, developer_mode_enabled: true }
const requests: Array<{ path: string; method: string }> = []
let movementCount = 0
let running = scenario === 'running'
let paused = false
let position = connected && scenario !== 'no-position' ? { lat: 25.0339, lng: 121.5645 } : null
const updateCounter = () => { document.getElementById('request-count')!.textContent = String(movementCount) }
Object.assign(window, { uxFixture: { requests } })
// No app fetch, XHR or WebSocket can reach the live backend.
window.fetch = async (input, init) => {
  const url = new URL(String(input), location.origin)
  const path = url.pathname
  const method = init?.method || 'GET'
  requests.push({ path, method })
  let data: unknown = {}
  if (path === '/api/device/list') data = connected ? [phone] : []
  else if (path === '/api/device/wifi/sessions') data = { sessions: [], server_instance_id: 'fixture' }
  else if (path === '/api/location/snapshot') data = { primary_udid: connected ? phone.udid : null, devices: connected ? [{ udid: phone.udid, state: paused ? 'paused' : running ? 'navigating' : 'idle', current_position: position, location_active: !!position, is_paused: paused, speed_mps: 3, progress: 0.35, eta_seconds: 180, distance_remaining: 540, distance_traveled: 210 }] : [] }
  else if (path === '/api/diagnostics/connection') data = { devices: [], usb_flapping: false }
  else if (path === '/api/geocode/search') data = [{ display_name: '台北 101（公開測試地標）', lat: 25.0339, lng: 121.5645 }]
  else if (path === '/api/geocode/reverse') data = { display_name: '公開測試地標', short_name: '台北', country_code: '' }
  else if (path === '/api/location/cooldown/status') data = { enabled: true, remaining_seconds: 0 }
  else if (path === '/api/location/status') data = { state: running ? 'navigating' : 'idle', current_position: position }
  else if (path === '/api/petals/status') data = { state: 'off', enabled: false, available: false, worker_running: false, reason: 'fixture', catalog: { entries: [] }, queue: { revision: 1, applied_revision: 1, entries: [], repeat: false } }
  else if (path.startsWith('/api/mushrooms')) data = { state: 'idle', running: false, observations: [], candidates: [], results: [], cities: [] }
  else if (path === '/api/route/saved' || /\/(bookmarks|categories|recent|scan)$/.test(path)) data = []
  else if (path.includes('/tunnel/')) data = { tunnels: [], running: false, enabled: false }
  else if (path === '/api/location/group/status') data = { status: 'idle', members: [], mode: 'continue' }
  else if (method !== 'GET' && path.startsWith('/api/location/')) {
    movementCount++; updateCounter()
    if (scenario === 'failure') return new Response(JSON.stringify({ detail: '模擬連線失敗：可保留目的地重試' }), { status: 409, headers: { 'Content-Type': 'application/json' } })
    const body = init?.body ? JSON.parse(String(init.body)) : {}
    if (path.endsWith('/teleport')) position = { lat: body.lat, lng: body.lng }
    if (path.endsWith('/navigate')) running = true
    if (path.endsWith('/pause')) paused = true
    if (path.endsWith('/resume')) paused = false
    if (path.endsWith('/stop')) { running = false; paused = false }
    data = { status: 'ok', state: running ? 'navigating' : 'idle' }
  }
  return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
}
class PreviewSocket {
  static OPEN = 1
  static CLOSED = 3
  readyState = 1
  onopen: (() => void) | null = null
  onclose: (() => void) | null = null
  onmessage = null
  onerror = null
  constructor() { setTimeout(() => this.onopen?.(), 0) }
  send() {}
  close() { this.readyState = 3; this.onclose?.() }
}
Object.assign(window, { WebSocket: PreviewSocket })
window.XMLHttpRequest = class { constructor() { throw new Error('Preview blocks XHR') } } as typeof XMLHttpRequest
const { default: App } = await import('../../src/App')
createRoot(document.getElementById('root')!).render(<I18nProvider><App /></I18nProvider>)
