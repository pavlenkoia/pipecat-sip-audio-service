"""Transactional storage for recruiter calls."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

import json
import os
import re
import shutil
import sqlite3
import time
import unicodedata
import uuid
from pathlib import Path

from .config import _interview_text
from .interview_datetime import parse_interview_datetime, spoken_interview_datetime
from .spoken_numbers import address_for_speech, for_speech
from .timezone_text import has_timezone


def validate_interview_time(value):
    text = _interview_text(value, 'interview_time')
    if has_timezone(text):
        raise ValueError('interview_time должен быть без указания часового пояса и местного времени')
    try:
        for_speech(text)
    except ValueError:
        raise ValueError('interview_time должен быть произносимой фразой, например '
                         '«в четверг, десятого декабря, в десять часов утра»; '
                         'ISO 8601 и неоднозначные числовые форматы не поддерживаются') from None
    return text


def validate_interview_location(value):
    _interview_text(value, 'interview_location')
    address_for_speech(value)
    return value


class Queue:
    def __init__(self, path: Path):
        self.path = path
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS calls (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL UNIQUE, request TEXT NOT NULL,
                    status TEXT NOT NULL, created REAL NOT NULL, artifact TEXT,
                    outcome TEXT, slot TEXT, proposed_time TEXT, error_code TEXT,
                    error_message TEXT, dialogue TEXT NOT NULL DEFAULT '[]', event INTEGER UNIQUE
                );
                CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT);
                CREATE TABLE IF NOT EXISTS greetings (
                    cache_key TEXT PRIMARY KEY, text TEXT NOT NULL, created REAL NOT NULL
                );
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, idempotency_key, scenario, phone, organization, vacancy, interview_time, interview_location):
        if not isinstance(idempotency_key, str) or not idempotency_key or any(unicodedata.category(c) == 'Cc' for c in idempotency_key):
            raise ValueError('invalid idempotency_key')
        try:
            if len(idempotency_key.encode('utf-8')) > 256:
                raise ValueError('invalid idempotency_key')
        except UnicodeEncodeError:
            raise ValueError('invalid idempotency_key') from None
        if scenario != 'interview':
            raise ValueError('unknown scenario')
        if not isinstance(phone, str) or not re.fullmatch(r'\+?[0-9]+', phone, flags=re.ASCII):
            raise ValueError('invalid phone')
        request = dict(scenario=scenario, phone=phone,
                       organization=_interview_text(organization, 'organization'),
                       vacancy=_interview_text(vacancy, 'vacancy'),
                       interview_time=interview_time,
                       interview_location=validate_interview_location(interview_location))
        parsed = parse_interview_datetime(interview_time)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT id,status,request FROM calls WHERE idempotency_key=?', (idempotency_key,)).fetchone()
            if existing:
                previous = json.loads(existing['request'])
                if any(previous.get(key) != value for key, value in request.items()):
                    raise ValueError('idempotency_conflict')
                return {'id': existing['id'], 'status': existing['status']}
            if parsed <= datetime.now(timezone.utc):
                raise ValueError('interview_time должен быть в будущем')
            request['time_format'] = 'iso8601-v1'
            request['spoken_interview_time'] = spoken_interview_datetime(parsed)
            encoded = json.dumps(request, ensure_ascii=False, sort_keys=True)
            identifier = str(uuid.uuid4())
            db.execute('INSERT INTO calls(id,idempotency_key,request,status,created) VALUES(?,?,?,?,?)',
                       (identifier, idempotency_key, encoded, 'queued', time.time()))
            return {'id': identifier, 'status': 'queued'}

    @staticmethod
    def _event(db):
        number = db.execute('INSERT INTO events DEFAULT VALUES').lastrowid
        db.execute('DELETE FROM events WHERE seq=?', (number,))
        return number

    def cancel(self, identifier):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT status FROM calls WHERE id=?', (identifier,)).fetchone()
            if row is None:
                return {'id': identifier, 'status': 'not_found'}
            if row['status'] != 'queued':
                raise ValueError('not_cancellable')
            db.execute('UPDATE calls SET status=?,event=? WHERE id=?', ('cancelled', self._event(db), identifier))
            return {'id': identifier, 'status': 'cancelled'}

    @staticmethod
    def _public(row):
        if row is None:
            return None
        result = {'id': row['id'], 'status': row['status']}
        request = json.loads(row['request'])
        if request.get('time_format') == 'iso8601-v1':
            result['interview_time'] = request['interview_time']
        if row['event'] is not None:
            result.update({key: row[key] for key in ('outcome', 'slot', 'proposed_time', 'error_code', 'error_message')})
            result['dialogue'] = json.loads(row['dialogue'])
        return result

    def get(self, ids):
        with self.connect() as db:
            return {'calls': [self._public(db.execute('SELECT * FROM calls WHERE id=?', (identifier,)).fetchone())
                              or {'id': identifier, 'status': 'not_found'} for identifier in ids]}

    def finished(self, cursor=0, limit=100):
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid cursor or limit')
        with self.connect() as db:
            rows = db.execute('SELECT * FROM calls WHERE event>? ORDER BY event LIMIT ?', (cursor, limit)).fetchall()
            return {'calls': [self._public(row) for row in rows], 'next_cursor': rows[-1]['event'] if rows else cursor}

    def claim(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM calls WHERE status='queued' ORDER BY seq LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE calls SET status='preparing' WHERE id=?", (row['id'],))
            return {'id': row['id'], **json.loads(row['request'])}

    def set_artifact(self, identifier, artifact):
        with self.connect() as db:
            changed = db.execute("UPDATE calls SET artifact=? WHERE id=? AND status='preparing'",
                                 (str(artifact), identifier)).rowcount
            if changed != 1:
                raise RuntimeError('job is not preparing')

    def calling(self, identifier, artifact):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("UPDATE calls SET status='calling',artifact=? WHERE id=? AND status='preparing'", (str(artifact), identifier)).rowcount
            if changed != 1:
                raise RuntimeError('job is not preparing')

    def finish(self, identifier, status, *, outcome=None, slot=None, proposed_time=None,
               error_code=None, error_message=None, dialogue=()):
        if status not in ('completed', 'failed'):
            raise ValueError('invalid terminal status')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT status FROM calls WHERE id=?', (identifier,)).fetchone()
            if row is None or row['status'] not in ('preparing', 'calling'):
                raise RuntimeError('job is not active')
            db.execute('UPDATE calls SET status=?,outcome=?,slot=?,proposed_time=?,error_code=?,error_message=?,dialogue=?,event=? WHERE id=?',
                       (status, outcome, slot, proposed_time, error_code, error_message,
                        json.dumps(dialogue, ensure_ascii=False), self._event(db), identifier))

    def recover_preparing(self):
        with self.connect() as db:
            db.execute("UPDATE calls SET status='queued' WHERE status='preparing'")

    def calling_jobs(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT id,artifact FROM calls WHERE status='calling'")]

    def get_greeting(self, key):
        with self.connect() as db:
            row = db.execute('SELECT text FROM greetings WHERE cache_key=?', (key,)).fetchone()
            return row['text'] if row else None

    def save_greeting(self, key, text):
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO greetings(cache_key,text,created) VALUES(?,?,?)',
                       (key, text, time.time()))

    def cleanup(self, retention_days=10, *, now=None):
        cutoff = (time.time() if now is None else now) - retention_days * 86400
        with self.connect() as db:
            db.execute('BEGIN EXCLUSIVE')
            rows = db.execute('SELECT id,artifact FROM calls WHERE event IS NOT NULL AND created<?', (cutoff,)).fetchall()
            for row in rows:
                try:
                    if row['artifact']:
                        shutil.rmtree(row['artifact'])
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                db.execute('DELETE FROM calls WHERE id=?', (row['id'],))
            db.execute('DELETE FROM greetings WHERE created<?', (cutoff,))
