import type { MushroomResult, MushroomStatus, MushroomRevisitResponse } from './mushroomApi'

export function canReviewObservation(result: MushroomResult) {
  return /^[a-f0-9]{32}$/.test(result.record_id || '') && result.simulated === false
    && result.evidence_source === 'phone_screenshot' && validCoordinate(result.coordinate)
}

function validCoordinate(value: MushroomResult['coordinate']) {
  return Boolean(value && Number.isFinite(value.lat) && Math.abs(value.lat) <= 90
    && Number.isFinite(value.lng) && Math.abs(value.lng) <= 180)
}

export function isUserConfirmed(result: MushroomResult) {
  return canReviewObservation(result) && result.user_review?.source === 'user'
    && result.user_review.status === 'confirmed'
    && ['fire', 'crystal', 'water', 'poison', 'electric'].includes(result.user_review.element || '')
}

export function revisitBlockReason(status: MushroomStatus | null, deviceAvailable: boolean) {
  if (!status || typeof status.running !== 'boolean') return '正在確認搜尋狀態'
  if (status.operation_busy !== undefined && typeof status.operation_busy !== 'boolean') return '正在確認搜尋狀態'
  if (revisitRecoveryPending(status)) return '回到觀測點的定位尚未確認，請查看原手機並確認目前狀態；不要重送'
  if (!deviceAvailable) return '請先連接並選擇要移動的手機'
  if (status.running || status.operation_busy) return '請先停止搜尋，再移動到候選觀測點'
  return ''
}

export interface PendingRevisit { request_id: string; record_id: string; device_udid: string }

export function revisitRecoveryPending(status: MushroomStatus | null, expected?: PendingRevisit | null): boolean {
  const operation = status?.revisit_operation
  if (!operation) return Boolean(expected)
  if (expected && (operation.request_id !== expected.request_id || operation.record_id !== expected.record_id
    || operation.device_udid?.toLowerCase() !== expected.device_udid.toLowerCase())) return true
  if (operation.state === 'rejected') return false
  if (operation.state === 'acknowledged') return !validCoordinate(operation.coordinate)
    || !Number.isFinite(operation.gps_ack_at) || !Number.isInteger(operation.position_sequence)
    || operation.position_sequence! < 1
  return true
}

export function pendingRevisitIdentity(status: MushroomStatus | null): PendingRevisit | null {
  const operation = status?.revisit_operation
  if (!operation || !/^[0-9a-f-]{36}$/i.test(operation.request_id || '')
    || !/^[0-9a-f]{32}$/i.test(operation.record_id || '') || !operation.device_udid?.trim()) return null
  return { request_id: operation.request_id!, record_id: operation.record_id, device_udid: operation.device_udid }
}

export async function reconcileRevisitReceipt(api: {
  reconcileRevisit: (body: { request_id: string; udid: string }) => Promise<NonNullable<MushroomStatus['revisit_operation']>>
}, expected: PendingRevisit) {
  const operation = await api.reconcileRevisit({ request_id: expected.request_id, udid: expected.device_udid })
  if (revisitRecoveryPending({ revisit_operation: operation } as MushroomStatus, expected))
    throw new Error('revisit_ack_evidence_unverified')
  return operation
}

export function observationAgeNotice(result: MushroomResult, now = Date.now()): string {
  const observed = result.observed_at
  if (typeof observed !== 'number' || !Number.isFinite(observed) || observed <= 0)
    return '這筆觀測的時間未取得，目前是否仍有蘑菇未知。'
  const age = now - observed * 1000
  if (age < -5000) return '這筆觀測的時間與目前時鐘不符，目前是否仍有蘑菇未知。'
  const minutes = Math.max(0, Math.floor(age / 60_000))
  return `${minutes >= 60 ? `約 ${Math.floor(minutes / 60)} 小時前` : `約 ${minutes} 分鐘前`}的觀測；現在是否仍有蘑菇未重新確認。`
}

// Session snapshots retain the original classifier record. Reviews are a
// separate durable history layer, including an explicit null after undo.
export function withHistoryReviews(records: MushroomResult[], history: MushroomResult[]) {
  const reviews = new Map(history.filter(r => r.record_id && Object.prototype.hasOwnProperty.call(r, 'user_review'))
    .map(r => [r.record_id, r.user_review]))
  return records.map(r => r.record_id && reviews.has(r.record_id)
    ? { ...r, user_review: reviews.get(r.record_id) } : r)
}

export async function revisitObservation({ api, result, udid, requestId, stillSelected, onDispatch }: {
  api: { status: () => Promise<MushroomStatus>; revisit: (body: { request_id: string; selectedUDID: string; record_id: string; confirmed: true; acknowledge_gps_risk: true }) => Promise<MushroomRevisitResponse> }
  result: MushroomResult; udid: string; requestId: string; stillSelected: () => boolean; onDispatch: () => void
}) {
  if (!requestId) throw new Error('revisit_request_id_required')
  if (!canReviewObservation(result)) throw new Error('observation_not_revisitable')
  const status = await api.status()
  const blocked = revisitBlockReason(status, Boolean(udid) && stillSelected())
  if (blocked) throw new Error(blocked)
  onDispatch()
  const response = await api.revisit({ request_id: requestId, selectedUDID: udid, record_id: result.record_id!, confirmed: true, acknowledge_gps_risk: true })
  if (response.request_id !== requestId || response.record_id !== result.record_id || response.device_udid?.toLowerCase() !== udid.toLowerCase()
    || !validCoordinate(response.coordinate) || response.coordinate.lat !== result.coordinate!.lat
    || response.coordinate.lng !== result.coordinate!.lng || !Number.isFinite(response.gps_ack_at)
    || !Number.isInteger(response.position_sequence) || response.position_sequence! < 1) {
    throw new Error('gps_ack_unverified')
  }
  // This ACK is NOT proof of the phone's game map having refreshed.
  return response
}
