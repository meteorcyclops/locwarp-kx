import { DeviceChip, type DeviceLetter } from './DeviceChip'
import { useT } from '../i18n'
import type { DeviceInfo } from '../hooks/useDevice'
import type { RuntimesMap, GroupSyncStatus } from '../hooks/useSimulation'
import { canonicalUdid, lookupByCanonicalUdid } from '../utils/wifiReconnect'

const MAX_DEVICES = 3
const LETTERS: DeviceLetter[] = ['A', 'B', 'C']

interface Props {
  devices: DeviceInfo[]           // connected devices in order (max 3)
  runtimes: RuntimesMap
  groupStatus?: GroupSyncStatus | null
  onAdd: () => void               // opens add-device picker
  onDisconnect: (udid: string) => void
  onRestoreOne: (udid: string) => void
  onEnableDev?: (udid: string) => void
}

export function DeviceChipRow({ devices, runtimes, groupStatus, onAdd, onDisconnect, onRestoreOne, onEnableDev }: Props) {
  const t = useT()
  const atMax = devices.length >= MAX_DEVICES

  return (
    <div style={{
      display: 'flex', alignItems: 'center', gap: 4,
      padding: '6px 10px 8px',
      flexWrap: 'wrap',
    }}>
      {devices.slice(0, MAX_DEVICES).map((d, i) => {
        const letter = LETTERS[i]
        const deviceKey = canonicalUdid(d.udid) || `device-${i}`
        return (
          <DeviceChip
            key={deviceKey}
            letter={letter}
            device={d}
            runtime={lookupByCanonicalUdid(runtimes, d.udid)}
            groupStatus={groupStatus}
            onDisconnect={() => onDisconnect(d.udid)}
            onRestoreOne={() => onRestoreOne(d.udid)}
            onEnableDev={onEnableDev ? () => onEnableDev(d.udid) : undefined}
          />
        )
      })}
      {!atMax && (
        <button
          onClick={onAdd}
          title={devices.length === 0 ? t('device.add_device') : t('device.add_device')}
          style={{
            height: 24, minWidth: 24, padding: '0 8px',
            borderRadius: 12,
            border: '1px dashed rgba(255,255,255,0.25)',
            background: 'rgba(255,255,255,0.04)',
            color: 'rgba(255,255,255,0.75)',
            fontSize: 11, cursor: 'pointer',
            display: 'inline-flex', alignItems: 'center', gap: 4,
          }}
        >
          <span style={{ fontSize: 14, lineHeight: 1 }}>+</span>
          {devices.length === 0 && <span>{t('device.add_device')}</span>}
        </button>
      )}
    </div>
  )
}
