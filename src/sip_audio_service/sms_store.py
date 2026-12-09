"""Persistent, at-most-once reservations for SMS requests."""

import hashlib
import json
import time


class SmsStore:
    def __init__(self, queue):
        self.queue = queue
        with queue.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS sms_requests (
                key_hash BLOB PRIMARY KEY, request_hash BLOB NOT NULL,
                status TEXT NOT NULL, created REAL NOT NULL
            )''')

    @staticmethod
    def _key(key):
        return hashlib.sha256(key.encode('utf-8')).digest()

    def reserve(self, key, phone, text):
        key_hash = self._key(key)
        request_hash = hashlib.sha256(json.dumps([phone, text], ensure_ascii=False,
                                                  separators=(',', ':')).encode('utf-8')).digest()
        with self.queue.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT request_hash, status FROM sms_requests WHERE key_hash=?',
                             (key_hash,)).fetchone()
            if row:
                if row['request_hash'] != request_hash:
                    raise ValueError('idempotency_conflict')
                return False, 'unknown' if row['status'] == 'pending' else row['status']
            db.execute('INSERT INTO sms_requests VALUES (?, ?, ?, ?)',
                       (key_hash, request_hash, 'pending', time.time()))
        return True, 'unknown'

    def finish(self, key, status):
        with self.queue.connect() as db:
            db.execute('UPDATE sms_requests SET status=?, created=? WHERE key_hash=?',
                       (status, time.time(), self._key(key)))

    def recover(self):
        with self.queue.connect() as db:
            db.execute("UPDATE sms_requests SET status='unknown' WHERE status='pending'")

    def cleanup(self, retention_days):
        with self.queue.connect() as db:
            db.execute("DELETE FROM sms_requests WHERE status != 'pending' AND created < ?",
                       (time.time() - retention_days * 86400,))
