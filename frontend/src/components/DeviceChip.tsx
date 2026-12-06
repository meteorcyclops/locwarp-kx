import { useState, useRef, useEffect } from 'react'
import { createPortal } from 'react-dom'
import { useT, useI18n } from '../i18n'
import type { DeviceInfo } from '../hooks/useDevice'
import type { DeviceRuntime, GroupSyncStatus } from '../hooks/useSimulation'
import { presentActivity } from '../utils/connectionPresentation'

export const DEVICE_COLORS: Record<'A' | 'B' | 'C', string> = {
  A: '#4285f4',
  B: '#ff9800',
  C: '#9c6ade',
}

export type DeviceLetter = 'A' | 'B' | 'C'

interface Props {
  letter: DeviceLetter
  device: DeviceInfo
  runtime?: DeviceRuntime
  groupStatus?: GroupSyncStatus | null
  onDisconnect: () => void
  onRestoreOne: () => void
  onEnableDev?: () => void
}

function stateKind(state?: string): 'idle' | 'running' | 'paused' | 'error' | 'disconnected' {
  if (!state) return 'idle'
  if (state === 'paused') return 'paused'
  if (state === 'disconnected') return 'disconnected'
  if (state === 'idle') return 'idle'
  return 'running'
}

export function DeviceChip({ letter, device, runtime, groupStatus, onDisconnect, onRestoreOne, onEnableDev }: Props) {
  const t = useT()
  const { lang } = useI18n()
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null)
  const ref = useRef<HTMLDivElement | null>(null)
  const freshGroup = groupStatus && Date.now() - groupStatus.updatedAt < 12000 ? groupStatus : null
  const activity = freshGroup?.members?.find(member => member.udid.toLowerCase() === device.udid.toLowerCase())?.activity
  const kind = activity === 'leading' || activity === 'following' ? 'running'
    : activity === 'paused' || activity === 'rejoining' || activity === 'recovering' ? 'paused'
    : activity === 'waiting_device' || activity === 'offline' ? 'disconnected' : stateKind(runtime?.state)

  useEffect(() => {
    if (!menu) return
    const close = () => setMenu(null)
    window.addEventListener('click', close)
    window.addEventListener('scroll', close, true)
    return () => {
      window.removeEventListener('click', close)
      window.removeEventListener('scroll', close, true)
    }
  }, [menu])

  const dotColor = {
    idle: '#4ecdc4',
    running: '#6c8cff',
    paused: '#ffb627',
    error: '#ff6b6b',
    disconnected: '#ff6b6b',
  }[kind]

  const label = presentActivity(freshGroup, device.udid, lang) ?? {
    idle: t('device.chip_state_idle'),
    running: t('device.chip_state_running'),
    paused: t('device.chip_state_paused'),
    error: t('device.chip_state_error'),
    disconnected: t('device.chip_state_disconnected'),
  }[kind]

  const accent = DEVICE_COLORS[letter]
  const fullName = device.name || 'iPhone'

  return (
    <>
      <div
        ref={ref}
        onContextMenu={(e) => {
          e.preventDefault()
          setMenu({ x: e.clientX, y: e.clientY })
        }}
        style={{
          display: 'inline-flex', alignItems: 'center', gap: 6,
          height: 24, padding: '0 8px',
          borderRadius: 12,
          background: 'rgba(255,255,255,0.06)',
          backdropFilter: 'blur(24px) saturate(160%)',
          WebkitBackdropFilter: 'blur(24px) saturate(160%)',
          border: '1px solid rgba(108, 140, 255, 0.18)',
          fontSize: 11,
          color: 'rgba(255,255,255,0.9)',
          cursor: 'context-menu',
          maxWidth: '100%',
          whiteSpace: 'nowrap',
          overflow: 'hidden',
          textOverflow: 'ellipsis',
        }}
        title={`${letter} · ${device.name}`}
      >
        <span
          style={{
            width: 8, height: 8, borderRadius: '50%',
            background: dotColor,
            boxShadow: kind === 'running' ? `0 0 6px ${dotColor}` : 'none',
            animation: kind === 'running' ? 'chip-pulse 1.6s ease-in-out infinite' : undefined,
            flexShrink: 0,
          }}
        />
        <span style={{ fontWeight: 600, color: accent }}>{letter}</span>
        <span style={{ opacity: 0.85, overflow: 'hidden', textOverflow: 'ellipsis' }}>· {fullName}</span>
        <span style={{ opacity: 0.6, marginLeft: 2 }}>· {label}</span>
      </div>
      {menu && createPortal(
        <div
          onClick={(e) => e.stopPropagation()}
          style={{
            position: 'fixed', left: menu.x, top: menu.y,
            background: 'rgba(20,22,28,0.96)',
            backdropFilter: 'blur(18px) saturate(160%)',
            border: '1px solid rgba(255,255,255,0.08)',
            borderRadius: 8, padding: 4, minWidth: 160,
            boxShadow: '0 8px 24px rgba(0,0,0,0.4)',
            zIndex: 9999, fontSize: 12, color: '#eaeaea',
          }}
        >
          <MenuItem onClick={() => { setMenu(null); onRestoreOne() }}>{t('device.chip_restore')}</MenuItem>
          {onEnableDev && <MenuItem onClick={() => { setMenu(null); onEnableDev() }}>{t('device.chip_enable_dev')}</MenuItem>}
          <MenuItem onClick={() => { setMenu(null); onDisconnect() }}>{t('device.chip_disconnect')}</MenuItem>
        </div>,
        document.body,
      )}
    </>
  )
}

function MenuItem({ children, onClick }: { children: React.ReactNode; onClick: () => void }) {
  const [hover, setHover] = useState(false)
  return (
    <div
      onClick={onClick}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        padding: '6px 10px',
        borderRadius: 6,
        cursor: 'pointer',
        background: hover ? 'rgba(108,140,255,0.18)' : 'transparent',
      }}
    >
      {children}
    </div>
  )
}
