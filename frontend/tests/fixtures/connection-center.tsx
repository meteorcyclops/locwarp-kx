// Isolated visual/interaction fixture. No calls reach devices or the backend.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { I18nProvider, useI18n } from '../../src/i18n'
import type { WifiDeviceSession } from '../../src/services/api'
import '../../src/styles.css'

const epoch = Date.now() / 1000
let groupFixture = 'idle'
window.fetch = async input => {
  if (String(input).includes('recovery/cancel')) groupFixture = 'cancelled'
  if (String(input).includes('recovery/retry')) groupFixture = 'recovering'
  const frozen = groupFixture !== 'idle'
  return new Response(JSON.stringify(String(input).includes('group/status') ? {
    status: groupFixture, group_id: 'fixture', expected_count: frozen ? 2 : 0, attempt: 3, max_attempts: 3,
    missing_udids: frozen ? ['sab'] : [], paused_udids: frozen ? ['sab', 'target_device'] : [],
    members: frozen ? [{ udid: 'sab', frozen: true }, { udid: 'target_device', frozen: true }] : [],
    membership_frozen: frozen, snapshot_available: frozen, retry_available: groupFixture === 'exhausted', last_ack_delta_ms: 42,
  } : { enabled: false }), { status: 200, headers: { 'Content-Type': 'application/json' } })
}
const { default: Center } = await import('../../src/components/DeviceConnectionCenter')
function Fixture() {
  const { lang, setLang } = useI18n()
  const [width, setWidth] = useState(260)
  const [sessions, setSessions] = useState<WifiDeviceSession[]>([
    { udid: 'sab', name: 'テスト端末', phase: 'failed', enabled: true, auto_reconnect: true, preferred_transport: 'wifi', connected: false, gps_ready: false, transport: 'Network', verified_ip: '192.168.1.118', attempted_ip: '192.168.1.126', code: 'device_unavailable', message: '尚未找到這支手機。請解鎖並確認與 Mac 連到相同 Wi-Fi，再按連接 Wi-Fi。', attempt: 3, max_attempts: 3, generation: 3, updated_at: epoch },
    { udid: 'target_device', name: 'My iPhone', phase: 'ready', enabled: true, auto_reconnect: true, preferred_transport: 'wifi', connected: true, gps_ready: true, transport: 'Network', verified_ip: '192.168.1.108', last_success_unix: epoch, attempt: 1, max_attempts: 3, generation: 1, updated_at: epoch },
  ])
  const update = async (udid: string, value: object) => {
    setSessions(previous => previous.map(s => s.udid === udid ? { ...s, ...value } : s))
  }
  return <main style={{ padding: 20, background: '#101523', minHeight: '100vh', overflow: 'auto' }}>
    <div style={{ marginBottom: 20 }}><button onClick={() => setWidth(w => w === 260 ? 250 : 260)}>Width {width}</button><button onClick={() => setLang(lang === 'zh' ? 'en' : 'zh')}>Language {lang}</button><button onClick={() => { groupFixture = 'exhausted' }}>Group exhausted</button><button onClick={() => { groupFixture = 'idle' }}>Group idle</button></div>
    <div id="fixture-sidebar" style={{ width, padding: '0 10px', boxSizing: 'border-box' }}>
      <Center devices={[]} device={null} isConnected={false} onScan={async () => {}} onSelect={() => {}}
        wifiSessions={sessions} sessionsSupported sessionsOnline isRouteRunning={false}
        onConnectSession={udid => update(udid, { phase: 'connecting', message: '正在驗證手機身分…' })}
        onCancelSession={udid => update(udid, { phase: 'cancelled', message: '已取消連線' })}
        onSessionPreferences={update} />
    </div>
  </main>
}
const root = createRoot(document.getElementById('root')!)
root.render(<I18nProvider><Fixture /></I18nProvider>)
import.meta.hot?.dispose(() => root.unmount())
