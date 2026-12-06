"""Durable single-process revisit intents; never device I/O or automatic recovery."""
import json
import math
import re
import os
from pathlib import Path
import tempfile


class RevisitJournal:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / 'revisit-operations.json'
        self._lock_file = open(self.root / 'revisit-operations.lock', 'a+b')
        os.chmod(self._lock_file.name, 0o600)
        try:
            if os.name == 'nt':
                import msvcrt
                if self._lock_file.seek(0, os.SEEK_END) == 0:
                    self._lock_file.write(b'0')
                    self._lock_file.flush()
                self._lock_file.seek(0)
                msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.records = json.loads(self.path.read_text()) if self.path.exists() else {}
            if not isinstance(self.records, dict):
                raise ValueError('invalid_journal')
            for key, row in self.records.items():
                if (not isinstance(row, dict) or row.get('request_id') != key
                        or not isinstance(row.get('device_udid'), str)
                        or row.get('state') not in {'preparing', 'dispatching', 'uncertain', 'acknowledged', 'rejected'}):
                    raise ValueError('invalid_journal')
                if 'protocol_version' in row and (type(row['protocol_version']) is not int
                                                     or row['protocol_version'] != 2):
                    raise ValueError('invalid_journal_protocol')
                coordinate = row.get('coordinate')
                if (not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', key)
                        or not re.fullmatch(r'[a-f0-9]{32}', row.get('record_id', ''))
                        or not row['device_udid'].strip() or len(row['device_udid']) > 128
                        or any(ord(c) < 32 for c in row['device_udid'])
                        or not isinstance(coordinate, dict)
                        or any(type(coordinate.get(k)) not in (int, float)
                               or not math.isfinite(coordinate[k]) or abs(coordinate[k]) > limit
                               for k, limit in (('lat', 90), ('lng', 180)))):
                    raise ValueError('invalid_journal')
                if row['state'] == 'acknowledged' and (
                        type(row.get('gps_ack_at')) not in (int, float)
                        or not math.isfinite(row['gps_ack_at'])
                        or type(row.get('position_sequence')) is not int or row['position_sequence'] < 1):
                    raise ValueError('invalid_journal')
        except BaseException:
            self._lock_file.close()
            raise

    def save(self, receipt):
        updated = {**self.records, receipt['request_id']: receipt}
        encoded = json.dumps(updated, allow_nan=False, separators=(',', ':')).encode()
        fd, temporary = tempfile.mkstemp(prefix='.revisit-', dir=self.root)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            if os.name != 'nt':
                directory = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            self.records = json.loads(encoded)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def close(self):
        self._lock_file.close()
