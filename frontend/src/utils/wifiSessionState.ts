import type { WifiDeviceSession, WifiSessionPreferences } from '../services/api'

export const wifiSessionBusy = (phase?: string): boolean =>
  ['checking', 'discovering', 'connecting', 'verifying'].includes(phase ?? '')

export function wifiSessionMessage(session: Pick<WifiDeviceSession, 'code' | 'message'> | undefined, language: string): string | undefined {
  if (!session) return undefined
  const messages: Record<string, [string, string]> = {
    device_unavailable: ['尚未找到這支手機。請解鎖並確認與 Mac 連到相同 Wi-Fi，再重試。', 'Device not found. Unlock it and check that it shares this Mac’s Wi-Fi, then retry.'],
    waiting_device: ['尚未找到手機。請解鎖、確認與 Mac 在同一個 Wi-Fi；不需要先重新配對。', 'Device not found. Unlock it and check that it shares this Mac’s Wi-Fi. Do not re-pair yet.'],
    recovery_budget_exhausted: ['本輪自動重試已結束。手機回到同一個 Wi-Fi 後，按「重試連線」。', 'Automatic retries ended. Use Retry connection when this phone returns to the same Wi-Fi.'],
    reconnect_exhausted: ['本輪自動重試已結束，配對與路線進度仍保留。', 'Automatic retries ended. Pairing and route progress are preserved.'],
    recovery_deadline: ['本輪修復已超過時間上限，已停止重試。手機回來後可再次連線。', 'Recovery reached its time limit. Retry when the device returns.'],
    transport_lost: ['連線暫時中斷，正在等候手機恢復。', 'Connection interrupted. Waiting for the device.'],
    developer_mode_required: ['請在這支手機開啟開發者模式、完成重新啟動與確認，再重試。', 'Enable Developer Mode on this phone, complete its reboot and confirmation, then retry.'],
    ddi_not_mounted: ['開發環境尚未就緒。請接 USB、解鎖手機並確認開發者模式，再重試。', 'Developer services are not ready. Connect USB, unlock and check Developer Mode, then retry.'],
    pairing_invalid: ['Wi-Fi 驗證未完成。先確認手機已解鎖且在同一網路；這還不能判定需要重新配對。', 'Wi-Fi verification did not finish. Check that the phone is unlocked and on the same network; this alone does not prove re-pairing is needed.'],
    identity_mismatch: ['找到的位址屬於另一支手機，未連接也未覆寫已保存的 IP。', 'That address belongs to another phone. It was not adopted or saved.'],
    network_changed: ['Mac 已切換網路，已取消舊位址的連線工作。', 'The Mac changed networks. Attempts on the old network were cancelled.'],
    network_unreachable: ['目前無法從程式連到手機。請確認同一 Wi-Fi 及 LocWarp 的區域網路權限；這不代表配對已失效。', 'The app cannot reach this phone. Check the shared Wi-Fi and LocWarp’s Local Network permission; this does not mean pairing is invalid.'],
    cancelled: ['已取消。要繼續時請再次按連接 Wi-Fi。', 'Cancelled. Use Connect Wi-Fi when you are ready.'],
    disabled: ['已暫停這支手機的連線與自動重連，配對資料仍保留。', 'Connection and auto-reconnect are paused. Pairing is preserved.'],
    route_active: ['路線仍在執行；請使用「暫停並切換 Wi-Fi」。', 'A route is active. Use Pause & switch to Wi-Fi.'],
    route_resume_required: ['Wi-Fi 已連線。路線尚未自動續跑，請在保留的路線進度卡確認後繼續。', 'Wi-Fi is connected. The route has not resumed automatically; confirm the saved route progress card to continue.'],
    channel_unhealthy: ['手機已找到，但定位通道尚未就緒。請解鎖後重試。', 'Phone found, but its channel is not ready. Unlock and retry.'],
    channel_unverified: ['通道尚未驗證，不會顯示為 GPS 正常。', 'The channel is unverified; GPS is not marked ready.'],
    usb_preferred: ['已鎖定使用 USB；背景 Wi‑Fi 不會接管。請保持 USB 連線並解鎖手機。', 'USB is selected; background Wi‑Fi will not take over. Keep the cable connected and unlock the phone.'],
  }
  return messages[session.code ?? '']?.[language === 'zh' ? 0 : 1] ?? session.message
}

export function mergeWifiSession(previous: WifiDeviceSession[], incoming: WifiDeviceSession): WifiDeviceSession[] {
  const key = incoming.udid.toLowerCase()
  const old = previous.find(item => item.udid.toLowerCase() === key)
  if (old) {
    // Revisions are server-local counters, independent of wall-clock changes.
    // The hook handles a backend instance change only after a fresh GET.
    if (old.server_instance_id && incoming.server_instance_id !== old.server_instance_id) return previous
    if (incoming.revision != null && old.revision != null) {
      if (incoming.revision <= old.revision) return previous
    } else if (incoming.generation < old.generation || (incoming.generation === old.generation && incoming.updated_at <= old.updated_at)) return previous
  }
  return old ? previous.map(item => item === old ? incoming : item) : [...previous, incoming]
}

export function legacyWifiPreferences(storage: Pick<Storage, 'getItem'>, sessions: WifiDeviceSession[]): Array<{ udid: string; preferences: WifiSessionPreferences }> {
  try {
    const pins: unknown = JSON.parse(storage.getItem('locwarp.tunnel.pinned') ?? '[]')
    const saved: unknown = JSON.parse(storage.getItem('locwarp.tunnel.savedips') ?? '[]')
    if (!Array.isArray(pins)) return []
    const unique = [...new Set(pins.filter((id): id is string => typeof id === 'string' && id.trim().length > 0).map(id => id.trim().toLowerCase()))]
    return unique.filter(id => !sessions.some(s => s.udid.toLowerCase() === id && s.preferences_configured !== false)).map(udid => {
      const hint = Array.isArray(saved) ? saved.find(s => typeof s?.udid === 'string' && s.udid.toLowerCase() === udid) : undefined
      return { udid, preferences: {
        only_if_unconfigured: true,
        enabled: true,
        auto_reconnect: storage.getItem('locwarp.tunnel.autoconnect') !== '0',
        preferred_transport: 'wifi' as const,
        name: typeof hint?.name === 'string' ? hint.name : undefined,
        ip: typeof hint?.ip === 'string' ? hint.ip : undefined,
        port: Number(hint?.port) > 0 ? Number(hint.port) : undefined,
      } }
    })
  } catch { return [] }
}
