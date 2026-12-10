import asyncio
import json
import stat
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from sip_audio_service import dialog
from sip_audio_service.dialog import DialogLLMSettings
from sip_audio_service.recruiter_invitation import InvitationError, prepare_invitation
from sip_audio_service.recruiter_queue import Queue


@pytest.mark.parametrize(('verdict', 'probability', 'expected'), [
    ('matches', .8, None), ('mismatch', .99, 'invitation_mismatch'),
    ('unknown', .99, 'invitation_unverified'),
    ('matches', .79, 'invitation_unverified'),
])
def test_invitation_verified_and_cached(tmp_path, monkeypatch, verdict, probability, expected):
    async def run():
        calls = []
        async def llm(request):
            data = await request.json()
            calls.append(('llm', data))
            return web.json_response({'choices': [{'message': {'content': 'Здравствуйте! Приходите в четверг?'}}]})
        async def jev(request):
            data = await request.json()
            calls.append(('jev', data))
            return web.json_response({'answers': {'intent': {'type': 'choice', 'choice': verdict,
                                      'probabilities': {verdict: probability}}}})
        app = web.Application()
        app.router.add_post('/llm', llm)
        app.router.add_post('/jev', jev)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/jev')))
            settings = DialogLLMSettings(str(server.make_url('/llm')), 'model', 'secret')
            queue = Queue(tmp_path / 'queue.db')
            async def prepare(vacancy='инженер'):
                return await prepare_invitation(queue, settings, 'jev-key', http, 'Эковен', vacancy, 'в четверг')
            if expected:
                with pytest.raises(InvitationError) as exc:
                    await prepare()
                assert exc.value.code == expected
                with pytest.raises(InvitationError):
                    await prepare()
                assert len(calls) == 4
            else:
                assert await prepare() == await prepare()
                assert len(calls) == 2
                await prepare('разработчик')
                assert len(calls) == 4
            assert all('+712345' not in str(body) for _, body in calls)
    asyncio.run(run())


@pytest.mark.parametrize('failures', [2, 3])
def test_invitation_retries_timeouts_before_dial(tmp_path, monkeypatch, failures):
    async def run():
        attempts = []

        async def llm(request):
            return web.json_response({'choices': [{'message': {'content': 'Приходите в четверг?'}}]})

        async def jev(request):
            return web.json_response({'answers': {'intent': {'type': 'choice', 'choice': 'matches',
                                      'probabilities': {'matches': .9}}}})

        class TimedOut:
            async def __aenter__(self):
                raise TimeoutError

            async def __aexit__(self, *args):
                pass

        class Http:
            def __init__(self, session):
                self.session = session

            def post(self, url, **kwargs):
                if url == dialog._JEV_ENDPOINT:
                    attempts.append(kwargs['timeout'].total)
                    if len(attempts) <= failures:
                        return TimedOut()
                return self.session.post(url, **kwargs)

        app = web.Application()
        app.router.add_post('/llm', llm)
        app.router.add_post('/jev', jev)
        async with TestServer(app) as server, ClientSession() as session:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/jev')))
            monkeypatch.setattr(dialog, '_JEV_RETRY_BACKOFF', (0, 0))
            settings = DialogLLMSettings(str(server.make_url('/llm')), 'model', 'secret')
            queue = Queue(tmp_path / 'queue.db')
            async def prepare():
                return await prepare_invitation(queue, settings, 'key', Http(session),
                                                'Компания', 'инженер', 'в четверг')
            if failures == 3:
                with pytest.raises(InvitationError) as exc:
                    await prepare()
                assert exc.value.code == 'invitation_unverified'
            else:
                assert await prepare() == 'Приходите в четверг?'
                assert await prepare() == 'Приходите в четверг?'
            assert attempts == [2.0, 2.0, 2.0]
    asyncio.run(run())


def test_prepared_greeting_is_used_for_opening(monkeypatch):
    from sip_audio_service.config import _dialog_settings
    from sip_audio_service.interview import Interview

    monkeypatch.setenv('DIALOG_LLM_API_KEY', 'test')
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    config = {'base_url': 'http://localhost/v1', 'model': 'model',
              'interview': {'organization': 'Эковен', 'vacancy': 'инженер',
                            'slot': {'offer': 'в четверг', 'confirmation': 'в четверг'},
                            'greeting': 'Проверенное приглашение?'}}
    settings = _dialog_settings(config).interview
    class Model:
        async def classify(self, text, **kwargs):
            return 'unknown'
    async def run():
        model = Model()
        controller = Interview(settings, model, model)
        assert (await controller.reply('алло')).text == 'Проверенное приглашение?'
    asyncio.run(run())


def test_public_call_dialogue_omits_internal_flags_for_stored_results(tmp_path):
    from sip_audio_service.sip_audio_mcp import _public_calls

    queue = Queue(tmp_path / 'queue.db')
    time = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    call = queue.create('key', 'interview', '+712345', 'Компания', 'инженер', time, 'улица Мира, дом 1')
    queue.claim()
    queue.finish(call['id'], 'completed', outcome='selected_slot', slot=time, dialogue=[
        {'speaker': 'caller', 'text': 'Да, удобно. Можете продублировать смской?', 'recognized': True},
        {'speaker': 'bot', 'text': 'Договорились', 'attempted': False, 'drained': True},
        {'speaker': 'caller', 'text': None, 'recognized': False},
    ])
    expected = [
        {'speaker': 'caller', 'text': 'Да, удобно. Можете продублировать смской?'},
        {'speaker': 'bot', 'text': 'Договорились'},
    ]
    for result in (queue.get([call['id']]), queue.finished()):
        public = _public_calls(result)['calls'][0]
        assert public['outcome'] == 'selected_slot'
        assert public['slot'] == time
        assert public['dialogue'] == expected


def test_real_http_mcp_auth_and_idempotency(tmp_path, monkeypatch):
    import socket
    import threading
    from types import SimpleNamespace
    from contextlib import contextmanager
    import httpx2
    import uvicorn
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from sip_audio_service import sip_audio_mcp

    @contextmanager
    def fake_lock(path, *, wait=False):
        yield 1
    monkeypatch.setattr(sip_audio_mcp, 'call_lock', fake_lock)

    async def run():
        queue = Queue(tmp_path / 'queue.db')
        past_time = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        saved = queue.create('saved', 'interview', '+712345', 'Компания', 'инженер',
                             past_time, 'улица Мира, дом 1')
        queue.claim()
        queue.finish(saved['id'], 'completed', outcome='selected_slot', slot=past_time, dialogue=[
            {'speaker': 'caller', 'text': 'Да, удобно', 'recognized': True},
            {'speaker': 'bot', 'text': 'Договорились', 'attempted': False, 'drained': True},
        ])
        worker = sip_audio_mcp.Worker(queue, tmp_path / 'config', tmp_path / 'ami', 53305,
                                      tmp_path / 'artifacts', tmp_path / 'sip.lock', 10)
        monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: SimpleNamespace(
            dialog_llm=SimpleNamespace(interview=SimpleNamespace(jev_api_key='key'))))
        async def prepare(*args):
            return 'invite'
        monkeypatch.setattr(sip_audio_mcp, 'prepare_invitation', prepare)
        entered, release = threading.Event(), threading.Event()
        calls = []
        def fake_call(job, greeting, root):
            assert job['scenario'] == 'interview'
            queue.calling(job['id'], root)
            calls.append(job['id'])
            entered.set()
            assert release.wait(5)
            return {'interview': {'outcome': 'unconfirmed'}, 'technical_error': None,
                    'technical': {'status': 'completed'}, 'dialogue': []}
        worker.call = fake_call
        app = sip_audio_mcp.create_app(queue, worker, 'secret', tmp_path / 'single.lock')
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        url = f'http://127.0.0.1:{sock.getsockname()[1]}/mcp'
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='on'))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(200):
                if server.started:
                    break
                await asyncio.sleep(.01)
            assert server.started
            async with httpx2.AsyncClient() as http:
                assert (await http.post(url)).status_code == 401
            async with httpx2.AsyncClient(headers={'Authorization': 'Bearer secret'},
                                          timeout=httpx2.Timeout(30, read=300)) as http:
                transport = streamable_http_client(url, http_client=http)
                async with Client(transport) as client:
                    tools = await client.list_tools()
                    names = {tool.name for tool in tools.tools}
                    assert 'create_interview_call' in names
                    assert 'create_call' not in names
                    create_tool = next(tool for tool in tools.tools if tool.name == 'create_interview_call')
                    assert 'scenario' not in create_tool.input_schema['properties']
                    assert 'ISO 8601' in create_tool.input_schema['properties']['interview_time']['description']
                    assert create_tool.input_schema['additionalProperties'] is False
                    args = {'idempotency_key': 'request', 'phone': '+712345',
                            'organization': 'Эковен', 'vacancy': 'инженер', 'interview_location': 'улица Мира, дом 1',
                            'interview_time': (datetime.now(timezone(timedelta(hours=5))) +
                                               timedelta(days=365)).replace(microsecond=0).isoformat()}
                    missing = dict(args)
                    del missing['interview_location']
                    assert (await client.call_tool('create_interview_call', missing)).is_error
                    assert (await client.call_tool('create_interview_call', {**args, 'interview_location': ''})).is_error
                    invalid = await client.call_tool('create_interview_call', {
                        **args, 'idempotency_key': 'invalid-time',
                        'interview_time': 'в четверг, десятого декабря, в десять часов'})
                    assert invalid.is_error
                    first = await client.call_tool('create_interview_call', args)
                    again = await client.call_tool('create_interview_call', args)
                    assert first.structured_content['id'] == again.structured_content['id']
                    assert await asyncio.to_thread(entered.wait, 5)
                    assert calls == [first.structured_content['id']]
                    conflict = await client.call_tool('create_interview_call', {**args, 'phone': '+712346'})
                    assert conflict.is_error and 'idempotency_conflict' in conflict.content[0].text
                    for extra_field in ({'extra': 'x'}, {'scenario': 'interview'}):
                        extra = await client.call_tool('create_interview_call', {**args, **extra_field})
                        assert extra.is_error
                    queued = await client.call_tool('create_interview_call', {**args, 'idempotency_key': 'second'})
                    cancelled = await client.call_tool('cancel_call', {'id': queued.structured_content['id']})
                    assert cancelled.structured_content['status'] == 'cancelled'
                    feed = await client.call_tool('list_finished', {})
                    assert feed.structured_content['calls'][-1]['status'] == 'cancelled'
                    expected = [{'speaker': 'caller', 'text': 'Да, удобно'},
                                {'speaker': 'bot', 'text': 'Договорились'}]
                    assert feed.structured_content['calls'][0]['dialogue'] == expected
                    fetched = await client.call_tool('get_calls', {'ids': [saved['id']]})
                    assert fetched.structured_content['calls'][0]['dialogue'] == expected
        finally:
            release.set()
            server.should_exit = True
            await task
            sock.close()
    asyncio.run(run())


@pytest.mark.parametrize(('outcome', 'drained', 'reason', 'technical_error', 'trace_error', 'status'), [
    ('selected_slot', True, 'remote_hangup', None, None, 'completed'),
    ('not_interested', True, 'remote_hangup', None, None, 'completed'),
    ('selected_slot', False, 'remote_hangup', None, None, 'completed'),
    ('unconfirmed', True, 'remote_hangup', None, None, 'failed'),
    ('unconfirmed', False, 'remote_hangup', None, None, 'failed'),
    (None, False, 'remote_hangup', None, None, 'failed'),
    ('selected_slot', False, 'timeout', 'Техническая ошибка вызова: timeout', None, 'failed'),
    ('selected_slot', False, 'remote_hangup', None, 'Ошибка трассы', 'failed'),
    ('selected_slot', False, 'remote_hangup', 'Ошибка вызова', None, 'failed'),
])
def test_worker_status_after_interrupted_call(tmp_path, monkeypatch, outcome, drained, reason,
                                              technical_error, trace_error, status):
    from types import SimpleNamespace
    from sip_audio_service import sip_audio_mcp

    async def run():
        queue = Queue(tmp_path / 'queue.db')
        created = queue.create('key', 'interview', '89511160013', 'Компания', 'инженер',
                               (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                               'улица Мира, дом 1')
        job = queue.claim()
        worker = sip_audio_mcp.Worker(queue, tmp_path / 'config', tmp_path / 'ami', 53305,
                                      tmp_path / 'artifacts', tmp_path / 'lock', 10)
        monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: SimpleNamespace(
            dialog_llm=SimpleNamespace(interview=SimpleNamespace(jev_api_key='key'))))

        async def prepare(*args):
            return 'invite'

        monkeypatch.setattr(sip_audio_mcp, 'prepare_invitation', prepare)
        worker.call = lambda job, greeting, root: {
            'interview': {'outcome': outcome, 'closing_drained': drained, 'slot': 'пятница'},
            'technical': {'status': 'interrupted', 'end_reason': reason},
            'technical_error': technical_error, 'trace_error': trace_error, 'dialogue': [],
        }
        await worker.execute(job)
        result = queue.get([created['id']])['calls'][0]
        assert result['status'] == status
        assert result['outcome'] == outcome
        if outcome == 'selected_slot':
            assert result['slot'] == 'пятница'
        if reason == 'timeout':
            assert 'timeout' in result['error_message']
        assert result['error_code'] == (None if status == 'completed' else 'call_error')
        if status == 'failed':
            assert result['error_message'] == (trace_error or technical_error or f'Разговор прерван: {reason}')

    asyncio.run(run())


@pytest.mark.parametrize(('response', 'expected_status', 'expected_code'), [
    ({'choice': 'matches', 'probabilities': {'matches': .79}}, 'low_probability', 'invitation_unverified'),
    ({'choice': 'mismatch', 'probabilities': {'mismatch': .99}}, 'accepted', 'invitation_mismatch'),
    (None, 'http_error', 'invitation_unverified'),
])
def test_worker_saves_failed_invitation_diagnostic(tmp_path, monkeypatch, response, expected_status, expected_code):
    from types import SimpleNamespace
    from sip_audio_service import sip_audio_mcp

    async def run():
        async def llm(request):
            return web.json_response({'choices': [{'message': {'content': 'Приходите в четверг?'}}]})

        async def jev(request):
            if response is None:
                return web.Response(status=503)
            return web.json_response({'answers': {'intent': {'type': 'choice', **response}}})

        app = web.Application()
        app.router.add_post('/llm', llm)
        app.router.add_post('/jev', jev)
        async with TestServer(app) as server:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/jev')))
            monkeypatch.setattr(dialog, '_JEV_RETRY_BACKOFF', (0, 0))
            settings = DialogLLMSettings(str(server.make_url('/llm')), 'model', 'secret')
            monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: SimpleNamespace(
                dialog_llm=SimpleNamespace(endpoint=settings.endpoint, model=settings.model,
                                           api_key=settings.api_key, reasoning_effort=None,
                                           interview=SimpleNamespace(jev_api_key='key'))))
            queue = Queue(tmp_path / 'queue.db')
            created = queue.create('key', 'interview', '+712345', 'Компания', 'инженер',
                                   (datetime.now(timezone.utc) + timedelta(days=365)).replace(hour=23, minute=59, second=59, microsecond=999999).isoformat(),
                                   'улица Мира, дом 1')
            assert len(queue.claim()['spoken_interview_time'].encode('utf-8')) > 256
            queue.recover_preparing()
            worker = sip_audio_mcp.Worker(queue, tmp_path / 'config', tmp_path / 'ami', 53305,
                                          tmp_path / 'artifacts', tmp_path / 'lock', 10)
            worker.call = lambda *args: pytest.fail('звонок не должен начинаться')
            await worker.execute(queue.claim())
            result = queue.get([created['id']])['calls'][0]
            assert result['status'] == 'failed'
            assert result['error_code'] == expected_code
            path = tmp_path / 'artifacts' / created['id'] / 'invitation_diagnostic.json'
            saved = json.loads(path.read_text(encoding='utf-8'))
            assert saved['invitation'] == 'Приходите в четверг?'
            assert saved['jev']['status'] == expected_status
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            if response is None:
                assert [attempt['http_status'] for attempt in saved['jev']['attempts']] == [503, 503, 503]
            else:
                assert saved['jev']['choice'] == response['choice']
                assert saved['jev']['probability'] == next(iter(response['probabilities'].values()))
                assert saved['jev']['threshold'] == .8

    asyncio.run(run())


@pytest.mark.parametrize(('llm_status', 'text', 'jev_status', 'code'), [
    (500, 'ignored', 200, 'invitation_llm_error'),
    (200, '', 200, 'invitation_llm_error'),
    (200, 'x' * 4097, 200, 'invitation_llm_error'),
    (200, 'Приглашение\x7f', 200, 'invitation_llm_error'),
    (200, 'Приходите в четверг в десять по челябинскому времени', 200, 'invitation_mismatch'),
    (200, 'Приходите в четверг в десять по местному времени', 200, 'invitation_mismatch'),
    (200, 'Приходите в четверг в десять, местное время', 200, 'invitation_mismatch'),
    (200, 'Приходите в четверг в десять, время местное', 200, 'invitation_mismatch'),
    (200, 'Приходите в 99:99', 200, 'invitation_llm_error'),
    (200, 'Приглашение', 503, 'invitation_unverified'),
])
def test_failed_invitation_is_not_cached(tmp_path, monkeypatch, llm_status, text, jev_status, code):
    async def run():
        calls = []
        async def llm(request):
            calls.append('llm')
            if llm_status != 200:
                return web.Response(status=llm_status)
            return web.json_response({'choices': [{'message': {'content': text}}]})
        async def jev(request):
            calls.append('jev')
            return web.Response(status=jev_status)
        app = web.Application()
        app.router.add_post('/llm', llm)
        app.router.add_post('/jev', jev)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/jev')))
            settings = DialogLLMSettings(str(server.make_url('/llm')), 'model', 'secret')
            queue = Queue(tmp_path / 'queue.db')
            for _ in range(2):
                with pytest.raises(InvitationError) as exc:
                    await prepare_invitation(queue, settings, 'key', http, 'Компания', 'инженер', 'в четверг')
                assert exc.value.code == code
            assert calls.count('llm') == 2
    asyncio.run(run())


@pytest.mark.parametrize('failed_service', ['llm', 'jev'])
def test_invitation_network_failure_fails_before_call(tmp_path, monkeypatch, failed_service):
    async def run():
        app = web.Application()
        async def llm(request):
            return web.json_response({'choices': [{'message': {'content': 'Приходите в четверг?'}}]})
        app.router.add_post('/llm', llm)
        async with TestServer(app) as server, ClientSession() as http:
            endpoint = 'http://127.0.0.1:1/llm' if failed_service == 'llm' else str(server.make_url('/llm'))
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', 'http://127.0.0.1:1/jev')
            settings = DialogLLMSettings(endpoint, 'model', 'secret')
            with pytest.raises(InvitationError) as exc:
                await prepare_invitation(Queue(tmp_path / 'queue.db'), settings, 'key', http,
                                         'Компания', 'инженер', 'в четверг')
            assert exc.value.code == ('invitation_llm_error' if failed_service == 'llm'
                                      else 'invitation_unverified')
    asyncio.run(run())
