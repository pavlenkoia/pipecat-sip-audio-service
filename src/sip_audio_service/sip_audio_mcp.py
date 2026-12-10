"""Bearer-protected Streamable HTTP SIP audio service."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import fcntl
import hmac
import json
import os
from pathlib import Path
import time
import re
import unicodedata
import uuid

from aiohttp import ClientSession, ClientTimeout
from jsonschema import ValidationError, validate
from mcp.server import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
import uvicorn

from . import gsm_sms
from .call3 import _dialogue_events
from .call_lock import call_lock
from .config import _bearer_key, load_settings
from .interview_datetime import parse_interview_datetime
from .outbound import OriginateUncertain
from .recruiter_call import run_call
from .recruiter_invitation import InvitationError, prepare_invitation
from .recruiter_queue import Queue, validate_interview_location, validate_interview_time
from .sms_store import SmsStore


def _schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


_STRING = {'type': 'string'}
_TOOLS = [
    Tool(name='send_sms', description='Отправить SMS; sent означает отправку шлюзом, не доставку.',
         input_schema=_schema({key: _STRING for key in ('phone', 'text', 'idempotency_key')},
                              ('phone', 'text', 'idempotency_key'))),
    Tool(name='create_interview_call', description='Поставить в очередь звонок с приглашением на собеседование.', input_schema=_schema(
        {**{key: _STRING for key in ('idempotency_key', 'phone', 'organization', 'vacancy', 'interview_location')},
         'interview_time': {'type': 'string',
                            'description': 'Дата и время в будущем в формате ISO 8601 с обязательным смещением, '
                                           'например 2026-12-11T14:00:00+05:00.'}},
        ('idempotency_key', 'phone', 'organization', 'vacancy', 'interview_time', 'interview_location'))),
    Tool(name='cancel_call', description='Отменить ожидающий звонок.', input_schema=_schema({'id': _STRING}, ('id',))),
    Tool(name='get_calls', description='Получить задания по идентификаторам.', input_schema=_schema(
        {'ids': {'type': 'array', 'items': _STRING}}, ('ids',))),
    Tool(name='list_finished', description='Получить ленту завершённых заданий.', input_schema=_schema(
        {'cursor': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}})),
]
_TOOL_MAP = {tool.name: tool for tool in _TOOLS}


def _send_sms(store, phone, text, idempotency_key):
    if not re.fullmatch(r'\+?[0-9]{1,15}', phone, flags=re.ASCII):
        raise ValueError('invalid phone')
    for value, name, limit in ((text, 'text', 1024), (idempotency_key, 'idempotency_key', 256)):
        try:
            valid = (bool(value) and len(value.encode('utf-8')) <= limit
                     and not any(unicodedata.category(char).startswith('C') for char in value))
        except UnicodeEncodeError:
            valid = False
        if not valid:
            raise ValueError(f'invalid {name}')
    reserved, status = store.reserve(idempotency_key, phone, text)
    if not reserved:
        return {'status': status}
    try:
        status = gsm_sms.send_sms(phone, text)
    except Exception:
        status = 'unknown'
    if status not in ('sent', 'failed', 'unknown'):
        status = 'unknown'
    store.finish(idempotency_key, status)
    return {'status': status}


def _partial(artifact):
    if not artifact:
        return {}, []
    sessions = list(Path(artifact).glob('*/calls/*'))
    sessions = [path for path in sessions if path.is_dir()]
    if len(sessions) != 1:
        return {}, []
    session = sessions[0]
    try:
        interview = json.loads((session / 'interview_result.json').read_text(encoding='utf-8'))
        if not isinstance(interview, dict):
            interview = {}
    except (OSError, ValueError, UnicodeError):
        interview = {}
    try:
        dialogue = _dialogue_events(session, strict=False)
    except ValueError:
        dialogue = []
    return interview, dialogue


class Worker:
    def __init__(self, queue, config, credentials, sip_port, artifacts, lock_path, retention_days):
        self.queue = queue
        self.sms_store = SmsStore(queue)
        self.config = config
        self.credentials = credentials
        self.sip_port = sip_port
        self.artifacts = artifacts
        self.lock_path = lock_path
        self.retention_days = retention_days
        self.wake = asyncio.Event()
        self.stopping = False

    def recover(self):
        self.queue.recover_preparing()
        for job in self.queue.calling_jobs():
            interview, dialogue = _partial(job['artifact'])
            self.queue.finish(job['id'], 'failed', outcome=interview.get('outcome'),
                              slot=interview.get('slot'), proposed_time=interview.get('proposed_time'),
                              error_code='call_outcome_unknown', error_message='Исход вызова после сбоя неизвестен',
                              dialogue=dialogue)

    def call(self, job, greeting, root):
        def before_originate():
            self._check_deadline(job.get('_interview_deadline'))
            self.queue.calling(job['id'], root)

        with call_lock(self.lock_path, wait=True) as fd:
            return run_call(config_path=self.config, credentials=self.credentials, sip_port=self.sip_port,
                            artifact=root / uuid.uuid4().hex, phone=job['phone'],
                            organization=job['organization'], vacancy=job['vacancy'],
                            interview_time=job['interview_time'], greeting=greeting, lock_fd=fd,
                            interview_location=job['interview_location'], before_originate=before_originate)

    @staticmethod
    def _check_deadline(deadline):
        if deadline is not None and deadline <= datetime.now(timezone.utc):
            raise InvitationError('invalid_interview_time', 'Время собеседования уже наступило')

    async def execute(self, job):
        root = self.artifacts / job['id']
        try:
            try:
                validate_interview_location(job.get('interview_location'))
            except ValueError as exc:
                raise InvitationError('invalid_interview_location', str(exc)) from None
            self.queue.set_artifact(job['id'], root)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                if job.get('time_format') == 'iso8601-v1':
                    deadline = parse_interview_datetime(job['interview_time'])
                    self._check_deadline(deadline)
                    spoken = job['spoken_interview_time']
                    job = {key: value for key, value in job.items()
                           if key not in ('interview_time', 'spoken_interview_time', 'time_format')}
                    job['interview_time'] = spoken
                    job['_interview_deadline'] = deadline
                else:
                    validate_interview_time(job['interview_time'])
            except ValueError as exc:
                raise InvitationError('invalid_interview_time', str(exc)) from None
            settings = load_settings(self.config).dialog_llm
            if settings is None or settings.interview is None:
                raise ValueError('требуется scenario.dialog_llm.interview')
            async with ClientSession(timeout=ClientTimeout(total=20)) as http:
                greeting = await prepare_invitation(self.queue, settings, settings.interview.jev_api_key, http,
                                                    job['organization'], job['vacancy'], job['interview_time'])
            task = asyncio.create_task(asyncio.to_thread(self.call, job, greeting, root))
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
            interview = result['interview']
            error = result['technical_error']
            if result.get('trace_error'):
                error = f"{error}; {result['trace_error']}" if error else result['trace_error']
                _, result['dialogue'] = _partial(root)
            technical = result['technical']
            outcome_before_hangup = (
                technical.get('end_reason') == 'remote_hangup'
                and interview.get('outcome') not in (None, 'unconfirmed')
            )
            if technical.get('status') == 'interrupted' and not error and not outcome_before_hangup:
                error = f'Разговор прерван: {technical.get("end_reason")}'
            self.queue.finish(job['id'], 'failed' if error else 'completed', outcome=interview.get('outcome'),
                              slot=interview.get('slot'), proposed_time=interview.get('proposed_time'),
                              error_code='call_error' if error else None, error_message=error,
                              dialogue=result['dialogue'])
        except Exception as exc:
            interview, dialogue = _partial(root)
            if isinstance(exc, InvitationError):
                code, message = exc.code, str(exc)
                if exc.diagnostic is not None:
                    try:
                        fd = os.open(root / 'invitation_diagnostic.json',
                                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                            json.dump(exc.diagnostic, stream, ensure_ascii=False, indent=2)
                            stream.write('\n')
                    except OSError:
                        message += '; не удалось сохранить диагностику приглашения'
            elif isinstance(exc, OriginateUncertain):
                code, message = 'call_outcome_unknown', 'Исход вызова неизвестен; повтор запрещён'
            else:
                code, message = 'call_error', f'Не удалось выполнить вызов ({type(exc).__name__})'
            self.queue.finish(job['id'], 'failed', outcome=interview.get('outcome'), slot=interview.get('slot'),
                              proposed_time=interview.get('proposed_time'), error_code=code,
                              error_message=message, dialogue=dialogue)

    async def run(self):
        next_cleanup = 0.0
        while not self.stopping:
            if time.monotonic() >= next_cleanup:
                await asyncio.to_thread(self.queue.cleanup, self.retention_days)
                await asyncio.to_thread(self.sms_store.cleanup, self.retention_days)
                next_cleanup = time.monotonic() + 3600
            job = self.queue.claim()
            if job is not None:
                await self.execute(job)
                continue
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=min(1.0, max(0.01, next_cleanup - time.monotonic())))
            except TimeoutError:
                pass


class Bearer:
    def __init__(self, app, token):
        self.app = app
        self.expected = ('Bearer ' + token).encode('ascii')

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            auth = [value for key, value in scope['headers'] if key.lower() == b'authorization']
            if len(auth) != 1 or not hmac.compare_digest(auth[0], self.expected):
                await send({'type': 'http.response.start', 'status': 401,
                            'headers': [(b'www-authenticate', b'Bearer'), (b'content-length', b'0')]})
                await send({'type': 'http.response.body', 'body': b''})
                return
        await self.app(scope, receive, send)


def _public_calls(result):
    for call in result['calls']:
        if 'dialogue' in call:
            call['dialogue'] = [
                {'speaker': event['speaker'], 'text': event['text']}
                for event in call['dialogue']
                if isinstance(event.get('text'), str) and event['text'].strip()
            ]
    return result


def create_app(queue, worker, token, singleton):
    async def list_tools(ctx, params):
        return ListToolsResult(tools=_TOOLS)

    async def call_tool(ctx, params):
        args = params.arguments or {}
        try:
            tool = _TOOL_MAP[params.name]
            validate(args, tool.input_schema)
            if params.name == 'send_sms':
                result = await asyncio.to_thread(_send_sms, worker.sms_store, **args)
                return CallToolResult(content=[TextContent(type='text', text=json.dumps(result))],
                                      structured_content=result)
            if params.name == 'create_interview_call':
                result = queue.create(scenario='interview', **args)
                worker.wake.set()
            elif params.name == 'cancel_call':
                result = queue.cancel(args['id'])
            elif params.name == 'get_calls':
                result = _public_calls(queue.get(args['ids']))
            else:
                result = _public_calls(queue.finished(**args))
            return CallToolResult(content=[TextContent(type='text', text=json.dumps(result, ensure_ascii=False))],
                                  structured_content=result)
        except (ValueError, ValidationError, KeyError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else 'invalid tool arguments'
            return CallToolResult(content=[TextContent(type='text', text=message)], is_error=True)

    server = Server('sip-audio', on_list_tools=list_tools, on_call_tool=call_tool)
    app = server.streamable_http_app(host='0.0.0.0')
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        singleton.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(singleton, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            def recover_locked():
                with call_lock(worker.lock_path, wait=True):
                    worker.recover()
                    worker.sms_store.recover()
            await asyncio.to_thread(recover_locked)
            async with original_lifespan(application):
                task = asyncio.create_task(worker.run())
                try:
                    yield
                finally:
                    worker.stopping = True
                    worker.wake.set()
                    await task
        finally:
            os.close(fd)
    app.router.lifespan_context = lifespan
    return Bearer(app, token)


def main():
    parser = argparse.ArgumentParser(description='SIP audio MCP over Streamable HTTP')
    parser.add_argument('--config', type=Path, default=Path.home() / '.config/sip-audio-service/config.interview.yaml')
    parser.add_argument('--credentials', type=Path, default=Path.home() / '.config/sip-audio-service/ami.json')
    parser.add_argument('--database', type=Path, default=Path('data/recruiter/queue.sqlite3'))
    parser.add_argument('--artifacts', type=Path, default=Path('data/recruiter/calls'))
    parser.add_argument('--lock', type=Path, default=Path('data/calls/.call.lock'))
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--sip-port', type=int, default=53305)
    parser.add_argument('--retention-days', type=int, default=10)
    args = parser.parse_args()
    token = _bearer_key('MCP_BEARER_TOKEN')
    if not 1 <= args.port <= 65535 or not 1 <= args.sip_port <= 65535 or args.retention_days < 1:
        parser.error('invalid port or retention period')
    args.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.artifacts.mkdir(parents=True, exist_ok=True, mode=0o700)
    queue = Queue(args.database)
    worker = Worker(queue, args.config.resolve(), args.credentials.resolve(), args.sip_port,
                    args.artifacts.resolve(), args.lock.resolve(), args.retention_days)
    app = create_app(queue, worker, token, args.lock.resolve().with_name('.recruiter-mcp.lock'))
    uvicorn.run(app, host=args.host, port=args.port, workers=1)


if __name__ == '__main__':
    main()
