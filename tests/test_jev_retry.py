import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import time

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from sip_audio_service import dialog
from sip_audio_service.interview import INTERVIEW_CHOICE


def response(intent='yes', probability=0.99):
    return web.json_response({'model': 'test', 'answers': {'intent': {
        'type': 'choice', 'choice': intent, 'probabilities': {intent: probability},
    }}})


def test_interview_accepts_response_slower_than_old_deadline(monkeypatch):
    async def exercise():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.9)
            return response()
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'yes'
        assert calls == 1
        assert jev.last_diagnostic['status'] == 'accepted'
    asyncio.run(exercise())


def test_two_second_timeout_retries_and_preserves_question(monkeypatch):
    async def exercise():
        requests = []
        async def handler(request):
            requests.append(await request.json())
            if len(requests) == 1:
                await asyncio.sleep(2.1)
            return response()
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            monkeypatch.setattr(dialog, '_JEV_RETRY_BACKOFF', (0, 0))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            start = time.monotonic()
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'yes'
            assert time.monotonic() - start >= 1.9
        assert len(requests) == 2 and requests[0] == requests[1]
        assert jev.last_diagnostic['attempts'][0]['error_type'] == 'TimeoutError'
    asyncio.run(exercise())


def test_three_attempts_with_real_backoff(monkeypatch):
    async def exercise():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            return web.Response(status=503) if calls < 3 else response()
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            start = time.monotonic()
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'yes'
            assert time.monotonic() - start >= 1.4
        assert calls == 3
        assert [a['status'] for a in jev.last_diagnostic['attempts']] == ['http_error', 'http_error', 'accepted']
    asyncio.run(exercise())


@pytest.mark.parametrize('status', [408, 429, 500, 529])
def test_temporary_server_errors_get_three_attempts(monkeypatch, status):
    async def exercise():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            return web.Response(status=status)
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            monkeypatch.setattr(dialog, '_JEV_RETRY_BACKOFF', (0, 0))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'unknown'
        assert calls == 3
        assert len(jev.last_diagnostic['attempts']) == 3
        assert jev.last_diagnostic['http_status'] == status
    asyncio.run(exercise())


def test_connection_failure_is_retried(monkeypatch):
    async def exercise():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            if calls < 3:
                request.transport.close()
                return web.Response()
            return response()
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            monkeypatch.setattr(dialog, '_JEV_RETRY_BACKOFF', (0, 0))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'yes'
        assert calls == 3
        assert [item['status'] for item in jev.last_diagnostic['attempts']] == ['error', 'error', 'accepted']
    asyncio.run(exercise())


def test_retry_after_is_honoured(monkeypatch):
    async def exercise():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            return web.Response(status=429, headers={'Retry-After': '0.7'}) if calls == 1 else response()
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            start = time.monotonic()
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'yes'
            assert time.monotonic() - start >= 0.65
        assert calls == 2
    asyncio.run(exercise())
    assert dialog._retry_delay({'retry-after-ms': '1500'}, 0) == 1.5
    assert dialog._retry_delay({'retry-after-ms': 'invalid', 'Retry-After': '2'}, 0) == 2
    date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=5), usegmt=True)
    assert dialog._retry_delay({'Retry-After': date}, 0) >= 3


@pytest.mark.parametrize('failure', ['401', '403', 'bad_json', 'low_probability'])
def test_permanent_error_or_uncertain_result_is_not_retried(monkeypatch, failure):
    async def exercise():
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            if failure in ('401', '403'):
                return web.Response(status=int(failure))
            if failure == 'bad_json':
                return web.Response(text='bad', content_type='application/json')
            return response(probability=0.5)
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'unknown'
        assert calls == 1
    asyncio.run(exercise())


def test_three_timeouts_and_cancellation(monkeypatch):
    async def exercise():
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()
        async def handler(request):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return response()
        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            monkeypatch.setattr(dialog, '_JEV_RETRY_BACKOFF', (0, 0))
            short = replace(INTERVIEW_CHOICE, timeout_seconds=0.03)
            jev = dialog.Jev(http, 'key', short)
            assert await jev.classify('Да.', phase='offer', last_question='Вам удобно?') == 'unknown'
            assert calls == 3
            assert all(a['error_type'] == 'TimeoutError' for a in jev.last_diagnostic['attempts'])
            calls = 0
            started.clear()
            pending = asyncio.create_task(jev.classify('Да.', phase='offer', last_question='Вам удобно?'))
            await asyncio.wait_for(started.wait(), 1)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert calls == 1
            release.set()
    asyncio.run(exercise())


@pytest.mark.parametrize('intent,probability,expected', [
    ('yes', 0.799, 'unknown'),
    ('yes', 0.80, 'yes'),
    ('no', 0.649, 'unknown'),
    ('no', 0.65, 'no'),
])
def test_offer_decision_probability_thresholds(monkeypatch, intent, probability, expected):
    async def exercise():
        async def handler(request):
            return response(intent, probability)

        app = web.Application()
        app.router.add_post('/systemone', handler)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            assert await jev.classify('Ответ', phase='offer', last_question='Вам удобно?') == expected

    asyncio.run(exercise())
