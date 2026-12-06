"""Read-only reconciliation; persisted uncertainty never authorizes another write."""
from copy import deepcopy


class MushroomRevisitRecovery:
    def initialize_revisit_journal(self, journal):
        records = deepcopy(journal.records)
        # Only version 2 has a separate durable dispatch authorization.
        # Legacy preparing may already have sent GPS and stays uncertain.
        for row in records.values():
            if row.get('protocol_version') == 2 and row['state'] == 'preparing':
                row.update(state='rejected', reason='revisit_interrupted_before_dispatch')
                journal.save(deepcopy(row))
        unresolved = [row for row in records.values()
                      if row['state'] in {'preparing', 'dispatching', 'uncertain'}]
        if len(unresolved) > 1:
            raise ValueError('revisit_journal_multiple_unresolved')
        if unresolved:
            row = unresolved[0]
            row.update(state='uncertain', reason='revisit_restart_evidence_unavailable')
            self._lease = self.registry.acquire(row['device_udid'])
            self._udid = row['device_udid']
            self._session_id = row['request_id']
            self._dry_run = False
            self._operation_busy = True
            self._revisit_operation = row
            self._cleanup_reason = 'revisit_restart_evidence_unavailable'
            self._emit('needs_attention', 'revisit_restart_evidence_unavailable')
        elif records:
            self._revisit_operation = deepcopy(list(records.values())[-1])
        self._revisit_requests = records
        # This marker means initialization actually succeeded, not merely
        # that a boot attempt opened the file. A failed boot must retry gates.
        self._revisit_journal = journal

    def _persist_revisit(self, receipt):
        from core.mushroom_session import FinderError
        journal = getattr(self, '_revisit_journal', None)
        if journal is not None:
            try:
                journal.save(deepcopy(receipt))
            except Exception as exc:
                raise FinderError('revisit_journal_unavailable', 503) from exc

    def _retry_rejected_revisit_commits(self):
        # These receipts are created only before GPS dispatch in this process.
        # Flush them before admitting another revisit so a failed dispatch
        # commit cannot leave multiple misleading unresolved disk intents.
        pending = getattr(self, '_pending_revisit_rejections', {})
        for request_id, receipt in list(pending.items()):
            self._persist_revisit(receipt)
            del pending[request_id]

    def _queue_rejected_revisit_commit(self, receipt):
        pending = getattr(self, '_pending_revisit_rejections', {})
        pending[receipt['request_id']] = deepcopy(receipt)
        self._pending_revisit_rejections = pending

    async def reconcile_revisit(self, udid, request_id):
        from core.mushroom_session import FinderError, _await
        request_id = request_id.lower()
        async with self._lock:
            operation = getattr(self, '_revisit_requests', {}).get(request_id)
            if operation is None or operation['device_udid'].casefold() != udid.casefold():
                raise FinderError('revisit_request_conflict', 409)
            if operation['state'] in {'acknowledged', 'rejected'}:
                self._retry_rejected_revisit_commits()
                return deepcopy(operation)
            task = getattr(self, '_revisit_task', None)
            if task is not None and not task.done():
                raise FinderError('revisit_writer_pending', 409)
            if task is None or self.revisit_ack_reader is None:
                raise FinderError('revisit_restart_evidence_unavailable', 409)
            if operation is not getattr(self, '_revisit_operation', None) or not self._lease:
                raise FinderError('revisit_ack_evidence_unverified', 409)
            # Reader is synchronous and cached-state-only in production; no
            # device probe and no renewed GPS request are part of recovery.
            ack = await _await(self.revisit_ack_reader(deepcopy(operation)))
            from math import isfinite
            if (not isinstance(ack, dict) or type(ack.get('gps_ack_at')) not in (int, float)
                    or not isfinite(ack['gps_ack_at'])
                    or type(ack.get('position_sequence')) is not int or ack['position_sequence'] < 1):
                raise FinderError('revisit_ack_evidence_unverified', 409)
            recovered = {**operation, 'state': 'acknowledged',
                         'reason': 'observation_point_revisited_target_not_reverified',
                         'gps_ack_at': ack['gps_ack_at'], 'position_sequence': ack['position_sequence']}
            # Commit verified evidence before removing any admission barrier.
            self._persist_revisit(recovered)
            operation.update(recovered)
            self.registry.release(self._udid, self._lease)
            self._lease = None
            self._operation_busy = False
            self._cleanup_reason = self._failure_reason = None
            self._emit('stopped', operation['reason'])
            return deepcopy(operation)
