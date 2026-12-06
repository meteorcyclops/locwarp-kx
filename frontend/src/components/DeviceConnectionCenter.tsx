import React, { useEffect, useRef, useState } from 'react'
import LegacyDeviceStatus from './DeviceStatus'
import { useI18n } from '../i18n'
import { presentConnection, presentActivity, presentHeartbeat, groupConnectionHeld } from '../utils/connectionPresentation'
import { wifiSessionBusy, wifiSessionMessage } from '../utils/wifiSessionState'
import {
  getGroupSyncStatus, setGroupPolicy, retryGroupRecovery, cancelGroupRecovery,
  type WifiDeviceSession, type WifiSessionPreferences,
} from '../services/api'
import type { GroupSyncStatus } from '../hooks/useSimulation'

type Props = React.ComponentProps<typeof LegacyDeviceStatus> & {
  wifiSessions: WifiDeviceSession[]
  sessionsSupported: boolean | null
  sessionsOnline: boolean
  isRouteRunning: boolean
  onConnectSession: (udid: string, options?: { name?: string; pause_route?: boolean }) => Promise<unknown>
  onCancelSession: (udid: string) => Promise<unknown>
  onSessionPreferences: (udid: string, preferences: WifiSessionPreferences) => Promise<unknown>
}

const DeviceConnectionCenter: React.FC<Props> = props => {
  const { lang } = useI18n()
  const text = (zh: string, en: string) => lang === 'zh' ? zh : en
  const [now, setNow] = useState(Date.now())
  const [busy, setBusy] = useState<Record<string, boolean>>({})
  const [errors, setErrors] = useState<Record<string, string>>({})
  const locks = useRef(new Set<string>())
  const [group, setGroup] = useState<GroupSyncStatus | null>(props.groupSyncStatus ?? null)
  const groupRevision = useRef(0)
  const applyGroup = (next: GroupSyncStatus) => {
    groupRevision.current += 1
    setGroup(next)
  }
  const [groupOnline, setGroupOnline] = useState(false)
  const order = useRef<string[]>([])
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [])
  useEffect(() => {
    if (props.groupSyncStatus) applyGroup(props.groupSyncStatus)
  }, [props.groupSyncStatus])
  useEffect(() => {
    if (!props.sessionsSupported) return
    let active = true
    let timer: ReturnType<typeof setTimeout>
    let controller: AbortController
    const poll = async () => {
      const revisionAtStart = groupRevision.current
      controller = new AbortController()
      const timeout = setTimeout(() => controller.abort(), 4000)
      try {
        const result = await getGroupSyncStatus(controller.signal)
        if (active) {
          // Do not overwrite a newer WS snapshot or a completed user action
          // with an older in-flight polling response.
          if (groupRevision.current === revisionAtStart) applyGroup(result)
          setGroupOnline(true)
        }
      } catch { if (active) setGroupOnline(false) }
      finally { clearTimeout(timeout); if (active) timer = setTimeout(poll, 2000) }
    }
    void poll()
    return () => { active = false; clearTimeout(timer); controller?.abort() }
  }, [props.sessionsSupported])

  const run = async (key: string, action: () => Promise<unknown>) => {
    if (locks.current.has(key)) return
    locks.current.add(key)
    setBusy(previous => ({ ...previous, [key]: true }))
    setErrors(previous => ({ ...previous, [key]: '' }))
    try { await action() }
    catch (error) { setErrors(previous => ({ ...previous, [key]: String((error as Error).message ?? error) })) }
    finally { locks.current.delete(key); setBusy(previous => ({ ...previous, [key]: false })) }
  }
  const keys = [...props.devices.map(d => d.id), ...props.wifiSessions.map(s => s.udid), ...(group?.members ?? []).map(m => m.udid)]
    .map(key => key.toLowerCase())
  for (const key of keys) if (!order.current.includes(key)) order.current.push(key)
  const cards = order.current.map(udid => {
    const device = props.devices.find(d => d.id.toLowerCase() === udid)
    const session = props.wifiSessions.find(s => s.udid.toLowerCase() === udid)
    const health = props.connectionHealth?.find(h => h.udid.toLowerCase() === udid)
    const activity = group?.members?.find(member => member.udid.toLowerCase() === udid)?.activity
    const view = presentConnection({ connected: !!device?.isConnected, transport: device?.connectionType, session, health, backendOnline: props.sessionsOnline, now, groupHeld: groupConnectionHeld(group, udid), routeActive: activity === 'leading' || activity === 'following' })
    return { udid, device, session, health, view, name: session?.name || device?.name || `iPhone · ${udid.slice(-6)}` }
  })
  const enabledCards = cards.filter(c => c.view.enabled)
  const readyCount = enabledCards.filter(c => c.view.ready).length
  const continueMode = group?.policy === 'continue'
  const recoveringGroup = !continueMode && ['paused', 'recovering', 'recovery_failed', 'exhausted'].includes(group?.status ?? '')
  const allMembersWaiting = continueMode && !group?.leader_udid && ['waiting_device', 'recovering', 'paused', 'exhausted', 'recovery_failed'].includes(group?.status ?? '')
  const groupHeld = recoveringGroup || (group?.status === 'cancelled' && group.snapshot_available === true)
  const retryAvailable = group?.retry_available === true || group?.status === 'exhausted'
  const missing = [...new Set([...(group?.missing_udids ?? []), ...(group?.lost_udids ?? []), ...(group?.degraded_udids ?? [])].map(id => id.toLowerCase()))]
  const nameOf = (udid: string) => cards.find(c => c.udid === udid.toLowerCase())?.name ?? `…${udid.slice(-6)}`
  const start = (card: typeof cards[number]) => props.onConnectSession(card.udid, {
    name: card.name, pause_route: props.isRouteRunning && (!continueMode || (card.view.connected && !card.view.wifi)),
  })
  const modeLocked = !!group?.membership_frozen || props.isRouteRunning
  const setRest = async (card: typeof cards[number]) => {
    const enabled = !card.view.enabled
    // The backend validates frozen membership and persists this intent in
    // one operation; two independent HTTP writes would allow divergence.
    await props.onSessionPreferences(card.udid, { enabled, name: card.name })
  }
  if (props.sessionsSupported === false) return <LegacyDeviceStatus {...props} />
  return <section className="connection-center" aria-label={text('裝置連線中心', 'Device connection center')}>
    <header className="connection-center-header">
      <div><strong>{text('我的手機', 'My devices')}</strong><span>{readyCount}/{enabledCards.length} GPS {text('已驗證', 'verified')}</span></div>
      <button className="action-btn" disabled={busy.all || groupHeld || !props.sessionsOnline || enabledCards.length === 0 || enabledCards.every(c => c.view.wifi && c.view.connected)}
        onClick={() => void run('all', async () => {
          const results = await Promise.allSettled(enabledCards.filter(c => !(c.view.wifi && c.view.connected)).map(start))
          const failures = results.filter((r): r is PromiseRejectedResult => r.status === 'rejected')
          if (failures.length) throw new Error(failures.map(f => String(f.reason?.message ?? f.reason)).join(' · '))
        })}>{text(props.isRouteRunning && (!continueMode || enabledCards.some(c => c.view.connected && !c.view.wifi)) ? '暫停並連接全部 Wi-Fi' : '連接待加入手機', props.isRouteRunning && (!continueMode || enabledCards.some(c => c.view.connected && !c.view.wifi)) ? 'Pause & connect all Wi-Fi' : 'Connect waiting devices')}</button>
    </header>
    {!props.sessionsOnline && <p className="connection-center-notice">{text('正在取得後端狀態，暫不判定連線正常。', 'Waiting for backend evidence. Connection health is unverified.')}</p>}
    <div className="connection-policy">
      <label htmlFor="group-connection-policy">{text('有手機離線時', 'When a device goes offline')}</label>
      <select id="group-connection-policy" value={group?.policy ?? 'strict'} disabled={busy.policy || modeLocked || !groupOnline}
        onChange={event => void run('policy', async () => {
          await setGroupPolicy(event.target.value as 'continue' | 'strict')
          applyGroup(await getGroupSyncStatus())
        })}>
        <option value="continue">{text('繼續行走，修好後加入', 'Keep walking & rejoin')}</option>
        <option value="strict">{text('全部暫停，一起恢復', 'Pause all together')}</option>
      </select>
      <small>{text(modeLocked ? '本次行走使用此模式；結束路線後可切換。' : '重新加入時會移到領隊目前的位置。', modeLocked ? 'This mode is fixed for the current route.' : 'Rejoining moves the phone to the leader’s current position.')}</small>
      {errors.policy && <p role="alert" className="connection-center-error">{errors.policy}</p>}
    </div>
    {errors.all && <p role="alert" className="connection-center-error">{errors.all}</p>}
    {group && (recoveringGroup || (group.expected_count ?? 0) > 1) && <div className={`connection-center-group ${recoveringGroup ? 'is-paused' : ''}`}>
      <strong>{!groupOnline ? text('行走狀態待確認', 'Route status unverified') : recoveringGroup ? text('同步已暫停', 'Sync paused') : group.status === 'cancelled' ? text('這次同步已結束', 'This sync has ended') : continueMode ? text('自動同行', 'Walk & rejoin') : text('嚴格同步', 'Strict sync')}</strong>
      {continueMode && <p>{group.leader_udid ? text(`領隊：${nameOf(group.leader_udid)}`, `Leader: ${nameOf(group.leader_udid)}`) : text('等待可續跑的手機', 'Waiting for a device to continue')}</p>}
      {recoveringGroup && <p>{['recovery_failed', 'exhausted'].includes(group.status) ? text('自動恢復已停止，路線進度保留。', 'Automatic recovery ended. Route progress is preserved.') : text(`等待全部手機就緒 · 嘗試 ${group.attempt ?? 0}/${group.max_attempts ?? 3}`, `Waiting for all devices · attempt ${group.attempt ?? 0}/${group.max_attempts ?? 3}`)}</p>}
      {group.status === 'cancelled' && group.snapshot_available && <p>{text('路線仍保留暫停進度；請先在路線控制區停止這次路線，再變更成員或連線。', 'Route progress remains paused. Stop this route in route controls before changing members or transport.')}</p>}
      {missing.length > 0 && group.status !== 'cancelled' && <p>{text(continueMode ? '待重新加入：' : '同步尚未完成：', continueMode ? 'Waiting to rejoin: ' : 'Sync not yet restored: ')}{missing.map(nameOf).join('、')}</p>}
      {continueMode && missing.length > 0 && <p>{text(group.leader_udid ? '已連線的手機繼續行走；離線手機只在重試期限內自動修復。' : '目前沒有可行走的手機，路線進度已保留。', group.leader_udid ? 'Connected members keep walking. Offline members recover within a bounded retry window.' : 'No member can walk right now. Route progress is preserved.')}</p>}
      {group.status === 'exhausted' && <p>{continueMode && group.leader_udid ? text('本輪群組等待已逾時；連線修復進度請看各手機卡片，回來後會重新對齊領隊。', 'The group wait window ended. Device cards show remaining connection recovery; returning members align with the leader.') : text('GPS 有回覆不代表路線已續跑；連線恢復後，請重試群組恢復。', 'GPS replies do not mean the route has resumed. Retry group recovery after reconnecting.')}</p>}
      <small>{text(missing.length ? '上次完整送達時間差：' : '最近送達時間差：', missing.length ? 'Last complete delivery skew: ' : 'Last delivery skew: ')}{group.last_ack_delta_ms == null ? '—' : `${Math.round(group.last_ack_delta_ms)} ms`}{text('（非手機畫面延遲）', ' (not screen latency)')}</small>
      {(recoveringGroup || allMembersWaiting) && <div className="connection-center-actions">
        {retryAvailable && <button disabled={busy.group || !groupOnline} onClick={() => void run('group', async () => {
          await retryGroupRecovery(group.group_id)
          applyGroup(await getGroupSyncStatus())
        })}>{text('重試同步恢復', 'Retry sync recovery')}</button>}
        <button disabled={busy.group || !groupOnline} onClick={() => void run('group', async () => { await cancelGroupRecovery(group.group_id); applyGroup(await getGroupSyncStatus()) })}>{text('結束這次同步', 'End this sync')}</button>
      </div>}
      {errors.group && <p role="alert" className="connection-center-error">{errors.group}</p>}
    </div>}
    {cards.map(card => {
      const { udid, name, device, session, health, view } = card
      const pending = wifiSessionBusy(session?.phase)
      const activity = groupOnline && props.sessionsOnline ? presentActivity(group, udid, lang) : null
      const retrying = view.stage === 'waiting' || view.stage === 'failed' || view.stage === 'recovering'
      const heartbeat = presentHeartbeat(session, props.sessionsOnline, now)
      const labels: Record<string, string> = {
        ready: text('GPS 已驗證', 'GPS verified'), verifying: text('已連線 · GPS 待驗證', 'Connected · GPS unverified'),
        recovering: text('正在恢復連線', 'Recovering connection'), failed: text('需要處理', 'Needs attention'),
        disabled: text('暫時休息', 'Resting'), offline: text('未連線', 'Offline'), unknown: text('狀態待確認', 'Status unverified'),
        parked: text('同步暫停 · 進度保留', 'Sync paused · progress saved'),
        waiting: text('等待手機回來', 'Waiting for device'),
      }
      const operationLabel: Record<string, string> = {
        checking: text('檢查手機與配對', 'Checking device & pairing'),
        discovering: text('尋找這支手機', 'Finding this device'),
        connecting: text('建立 Wi-Fi 通道', 'Opening Wi-Fi channel'),
        verifying: text('驗證連線結果', 'Verifying connection'),
      }
      return <article key={udid} className={`connection-phone stage-${view.stage}`}>
        <div className="connection-phone-heading"><strong>{name}</strong><span title={udid}>…{udid.slice(-6)}</span></div>
        <div className="connection-phone-state"><span aria-hidden="true" />{pending && props.sessionsOnline ? operationLabel[session!.phase] : labels[view.stage]}</div>
        {activity && activity !== labels[view.stage] && <p className="connection-phone-activity">{activity}</p>}
        <p className="connection-phone-transport">{view.transport}{device?.iosVersion ? ` · iOS ${device.iosVersion}` : ''}</p>
        <div className={`connection-phone-heartbeat state-${heartbeat.state}`}>
          <span className="connection-heartbeat-wave" aria-hidden="true"><i /><i /></span>
          <span>{heartbeat.state === 'alive'
            ? text(`通道心跳正常 · ${heartbeat.latency ?? '—'} ms · ${heartbeat.age ?? 0} 秒前`, `Channel heartbeat alive · ${heartbeat.latency ?? '—'} ms · ${heartbeat.age ?? 0}s ago`)
            : heartbeat.state === 'suspect'
              ? text(`心跳延遲 · 已漏拍 ${Math.max(1, heartbeat.missed)} 次`, `Heartbeat delayed · ${Math.max(1, heartbeat.missed)} missed`)
              : heartbeat.state === 'checking'
                ? text('正在確認通道心跳', 'Checking channel heartbeat')
                : heartbeat.state === 'lost'
                  ? text('通道心跳中斷 · 自動修復中', 'Channel heartbeat lost · recovering')
                  : text('通道心跳已停止', 'Channel heartbeat off')}</span>
        </div>
        <p className="connection-phone-last">{view.age == null ? text('尚未成功送出 GPS', 'No GPS delivery verified yet') : text(`最近 GPS 成功：${view.age} 秒前`, `Last GPS success: ${view.age}s ago`)}</p>
        {view.stage === 'verifying' && !pending && <p>{text('連線不等於定位成功；新的座標成功送達後會自動驗證。', 'Connected is not GPS-ready. Verification follows a new successful coordinate delivery.')}</p>}
        {view.stage === 'parked' && <p className="connection-phone-message">{text('請使用上方同步控制，避免單獨續跑一支手機。', 'Use the group controls above to keep both phones together.')}</p>}
        {wifiSessionMessage(session, lang) && view.stage !== 'ready' && view.stage !== 'parked' && <p className="connection-phone-message">{wifiSessionMessage(session, lang)}</p>}
        {session && session.attempt > 0 && pending && <p>{text('連線嘗試', 'Connection attempt')} {session.attempt}/{session.max_attempts}</p>}
        {pending && session?.recovery_deadline != null && <p>{text('本輪自動修復剩餘', 'Recovery window remaining')} {Math.max(0, Math.ceil(session.recovery_deadline - now / 1000))} {text('秒', 's')}</p>}
        {session?.recovery_attempts != null && session.recovery_attempts > 0 && view.stage !== 'ready' && <p>{text('本輪自動重連', 'Automatic reconnects this round')} {session.recovery_attempts}/{session.recovery_max_attempts ?? 3}</p>}
        {view.stage === 'waiting' && <p>{text('自動重試已暫停。確認手機回到同一個 Wi-Fi 後，按下方重試。', 'Automatic retries are paused. Retry below when the phone returns to the same Wi-Fi.')}</p>}
        {session?.next_retry_at != null && session.enabled && <p>{text(`下次嘗試：${Math.max(0, Math.ceil(session.next_retry_at - now / 1000))} 秒後`, `Next attempt in ${Math.max(0, Math.ceil(session.next_retry_at - now / 1000))}s`)}</p>}
        <div className="connection-center-actions">
          {pending ? <button disabled={busy[udid] || !props.sessionsOnline} onClick={() => void run(udid, () => props.onCancelSession(udid))}>{text('取消連線', 'Cancel connection')}</button>
            : <button className="primary" disabled={busy[udid] || groupHeld || !props.sessionsOnline || !view.enabled || (view.connected && view.wifi && !retrying)}
              onClick={() => void run(udid, () => start(card))}>{retrying ? text('重試連線', 'Retry connection') : view.connected && view.wifi ? text('正在使用 Wi-Fi', 'Using Wi-Fi') : text(props.isRouteRunning && (!continueMode || view.connected) ? '暫停並切換 Wi-Fi' : view.connected ? '切換成 Wi-Fi' : '連接 Wi-Fi', props.isRouteRunning && (!continueMode || view.connected) ? 'Pause & switch to Wi-Fi' : view.connected ? 'Switch to Wi-Fi' : 'Connect Wi-Fi')}</button>}
          <button disabled={busy[udid] || groupHeld || modeLocked || !props.sessionsOnline} title={modeLocked ? text('請先結束路線，再變更參與行走的手機。離線手機仍可重新連線。', 'End the route before changing membership. Offline members can still reconnect.') : undefined} onClick={() => void run(udid, () => setRest(card))}>{text(view.enabled ? '暫時休息' : '重新加入', view.enabled ? 'Rest device' : 'Rejoin')}</button>
        </div>
        {errors[udid] && <p role="alert" className="connection-center-error">{errors[udid]}</p>}
        <details className="connection-phone-details"><summary>{text('連線偏好與詳細資料', 'Preferences & details')}</summary>
          <label><input type="checkbox" disabled={busy[udid] || !props.sessionsOnline} checked={session?.auto_reconnect ?? false}
            onChange={event => void run(udid, () => props.onSessionPreferences(udid, { auto_reconnect: event.target.checked }))} />{text('斷線後自動重連', 'Reconnect automatically')}</label>
          <label>{text('偏好連線', 'Preferred transport')}<select disabled={busy[udid] || !props.sessionsOnline} value={session?.preferred_transport ?? 'auto'}
            onChange={event => void run(udid, () => props.onSessionPreferences(udid, { preferred_transport: event.target.value as 'auto' | 'wifi' | 'usb' }))}>
            <option value="auto">{text('自動', 'Auto')}</option><option value="wifi">Wi-Fi</option><option value="usb">USB</option>
          </select></label>
          <dl><dt>{text('已驗證 IP', 'Verified IP')}</dt><dd>{session?.verified_ip || '—'}</dd>
            <dt>{text('通道心跳', 'Channel heartbeat')}</dt><dd>{heartbeat.state}{heartbeat.latency == null ? '' : ` · ${heartbeat.latency} ms`}{heartbeat.age == null ? '' : ` · ${heartbeat.age}s`}</dd>
            <dt>{text('本次通道失效 / 重連成功 / 連線嘗試失敗', 'This run: losses / reconnects / failed attempts')}</dt><dd>{session?.loss_count ?? '—'} / {session?.reconnect_success_count ?? '—'} / {session?.reconnect_failure_count ?? '—'}</dd>
            <dt>{text('正在嘗試 IP', 'Attempted IP')}</dt><dd>{pending ? session?.attempted_ip || '—' : '—'}</dd>
            <dt>{text('最近恢復', 'Last recovery')}</dt><dd>{health?.last_location_recovery_unix ? new Date(health.last_location_recovery_unix * 1000).toLocaleTimeString() : '—'}</dd>
            {session?.code && <><dt>{text('診斷代碼', 'Diagnostic code')}</dt><dd>{session.code}{session.message ? ` · ${session.message}` : ''}</dd></>}
            <dt>UDID</dt><dd>{udid}</dd>
          </dl>
          {!!session?.recent_events?.length && <div className="connection-events"><strong>{text('最近連線事件', 'Recent connection events')}</strong><ol>
            {session.recent_events.slice(-6).reverse().map((event, index) => <li key={`${event.at}-${index}`}><time>{new Date(event.at * 1000).toLocaleTimeString()}</time><span>{operationLabel[event.phase] ?? ({ ready: text('連線恢復', 'Connected'), waiting_device: text('暫停重試', 'Retries paused'), failed: text('連線未完成', 'Connection failed'), disabled: text('已休息', 'Resting'), cancelled: text('已取消', 'Cancelled') } as Record<string, string>)[event.phase] ?? event.phase}</span>{event.reason && <small title={event.reason}>{wifiSessionMessage({ code: event.reason }, lang) ?? event.reason}</small>}</li>)}
          </ol></div>}
          {device?.connectionType === 'USB' && !view.connected && view.enabled && <button disabled={busy[udid]} onClick={() => void run(udid, async () => { await props.onSelect(udid) })}>{text('使用 USB 連線', 'Connect via USB')}</button>}
          {device?.developerModeEnabled === false && props.onRevealDeveloperMode && <button disabled={busy[udid]} onClick={() => void run(udid, () => props.onRevealDeveloperMode!(udid))}>{text('顯示開發者模式（需 USB）', 'Reveal Developer Mode (USB required)')}</button>}
        </details>
      </article>
    })}
    <button className="action-btn" disabled={busy.scan} onClick={() => void run('scan', async () => { await props.onScan() })}>{text('新增手機 / 掃描 USB', 'Add device / scan USB')}</button>
    {cards.length === 0 && <p className="connection-center-notice">{text('第一次加入手機請接 USB、解鎖並點「信任」。之後使用手機卡片切換 Wi-Fi。', 'Connect USB, unlock and trust this Mac for first-time setup. Then switch to Wi-Fi from the device card.')}</p>}
    <details className="connection-advanced"><summary>{text('進階工具（IP、配對、DDI）', 'Advanced tools (IP, pairing, DDI)')}</summary><LegacyDeviceStatus {...props} groupSyncStatus={group ?? props.groupSyncStatus} /></details>
  </section>
}
export default DeviceConnectionCenter
