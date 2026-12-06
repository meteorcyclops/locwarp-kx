import type { PendingRevisit } from './mushroomResultActions'

const KEY = 'locwarp.mushroom.pending-revisit.v1'
function valid(value: unknown): value is PendingRevisit {
  const item = value as PendingRevisit | null
  return Boolean(item && typeof item.request_id === 'string' && /^[0-9a-f-]{36}$/i.test(item.request_id)
    && typeof item.record_id === 'string' && /^[0-9a-f]{32}$/i.test(item.record_id)
    && typeof item.device_udid === 'string' && item.device_udid.trim())
}

/** Persist the request identity before any GPS POST; reload is never evidence of cancellation. */
export class RevisitJournal {
  pending: PendingRevisit | null = null
  unreadable = false
  constructor(private readonly storage: () => Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>) {
    try { this.pending = this.read() } catch { /* read records the fail-closed condition */ }
  }
  private read(): PendingRevisit | null {
    try {
      const raw = this.storage().getItem(KEY)
      if (raw === null) return null
      const value: unknown = JSON.parse(raw)
      if (!valid(value)) throw new Error('invalid journal')
      return value
    } catch { this.unreadable = true; throw new Error('revisit_journal_unavailable') }
  }
  get blocked(): boolean { return this.unreadable || this.pending !== null }
  begin(value: PendingRevisit) {
    if (this.blocked) throw new Error('revisit_pending_check_status')
    if (!valid(value)) throw new Error('revisit_request_id_required')
    const previous = this.read()
    if (previous) {
      this.pending = previous
      throw new Error('revisit_pending_check_status')
    }
    try { this.storage().setItem(KEY, JSON.stringify(value)) }
    catch { this.unreadable = true; throw new Error('revisit_journal_unavailable') }
    this.pending = value
  }
  clear() {
    if (this.unreadable) throw new Error('revisit_journal_unavailable')
    const current = this.read()
    if (current && (!this.pending || current.request_id !== this.pending.request_id
      || current.record_id !== this.pending.record_id || current.device_udid !== this.pending.device_udid)) {
      this.pending = current
      throw new Error('revisit_request_conflict')
    }
    try { this.storage().removeItem(KEY) }
    catch { this.unreadable = true; throw new Error('revisit_journal_unavailable') }
    this.pending = null
  }
}
