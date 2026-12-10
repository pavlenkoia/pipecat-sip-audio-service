import asyncio
import json
import wave
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from sip_audio_service.dashboard import create_app
from sip_audio_service.recruiter_queue import Queue


def test_dashboard(tmp_path):
    async def run():
        db = tmp_path / 'queue.sqlite3'
        root = tmp_path / 'artifacts'
        queue = Queue(db)
        ids = [queue.create(str(i), 'interview', '+123456', 'Компания <x>', 'Вакансия',
                            '2099-01-01T12:00:00+03:00', 'улица Мира, дом 99б')['id'] for i in range(51)]
        dialogue = [{'speaker': 'caller', 'text': '<script>', 'recognized': True},
                    {'speaker': 'bot', 'text': 'Ответ', 'attempted': False, 'drained': False}]
        with queue.connect() as connection:
            connection.execute('UPDATE calls SET status=?,outcome=?,proposed_time=?,error_code=?,error_message=?,dialogue=? WHERE id=?',
                               ('failed', 'proposed_time', 'завтра', 'failure', 'ошибка', json.dumps(dialogue), ids[-1]))
        client = TestClient(TestServer(create_app(db, root, 'secret')))
        other = TestClient(TestServer(create_app(db, root, 'secret')))
        await client.start_server()
        await other.start_server()
        try:
            assert (await client.get('/api/calls')).status == 401
            assert (await client.post('/login', data={'password': 'bad'})).status == 401
            login = await client.post('/login', data={'password': 'secret'}, allow_redirects=False)
            cookie = login.cookies['dashboard_session']
            assert cookie['max-age'] == '31536000' and cookie['httponly'] and cookie['samesite'] == 'Lax'
            header = {'Cookie': f'dashboard_session={cookie.value}'}
            assert (await other.get('/api/calls', headers=header)).status == 200
            assert (await other.post('/login', data={'password': 'secret'}, allow_redirects=False)).cookies['dashboard_session'].value != cookie.value
            first = await (await client.get('/api/calls')).json()
            assert len(first['calls']) == 50 and first['has_next'] and first['calls'][0]['id'] == ids[-1]
            second = await (await client.get('/api/calls?page=2')).json()
            assert [c['id'] for c in second['calls']] == [ids[0]] and not second['has_next']
            detail = await (await client.get('/api/calls/' + ids[-1])).json()
            assert detail['request']['phone'] == '+123456' and detail['request']['organization'] == 'Компания <x>'
            assert detail['request']['interview_location'] == 'улица Мира, дом 99б'
            assert detail['outcome'] == 'proposed_time' and detail['proposed_time'] == 'завтра'
            assert detail['error_code'] == 'failure' and detail['error_message'] == 'ошибка' and detail['dialogue'] == dialogue
            for page in ('0', '-1', 'a', '1.5'):
                assert (await client.get('/api/calls?page=' + page)).status == 400
            assert (await client.get('/api/calls/missing')).status == 404
            session = root / 'job' / 'run' / 'calls' / 'session'
            session.mkdir(parents=True)
            with queue.connect() as connection:
                connection.execute('UPDATE calls SET artifact=? WHERE id=?', (str(root / 'job'), ids[-1]))
            url = '/api/calls/' + ids[-1] + '/audio'
            assert (await client.get(url)).status == 404
            wav = session / 'input.wav'
            with wave.open(str(wav), 'wb') as output:
                output.setparams ( (1, 2, 8000, 0, 'NONE', 'not compressed') )
                output.writeframes(b'\0\0' * 100)
            assert (await client.get(url)).headers['X-Audio-Kind'] == 'input'
            conversation = session / 'conversation.wav'
            with wave.open(str(conversation), 'wb') as output:
                output.setparams((2, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\1\0\2\0' * 100)
            response = await client.get(url)
            assert response.headers['X-Audio-Kind'] == 'conversation'
            assert await response.read() == conversation.read_bytes()
            conversation.unlink()
            response = await client.get(url, headers={'Range': 'bytes=0-9'})
            assert response.status == 206 and len(await response.read()) == 10
            extra = session.parent / 'another'
            extra.mkdir()
            assert (await client.get(url)).status == 404
            extra.rmdir()
            wav.write_bytes(wav.read_bytes()[:-5])
            assert (await client.get(url)).status == 404
            wav.unlink()
            assert (await client.get(url)).status == 404
            with queue.connect() as connection:
                connection.execute('UPDATE calls SET artifact=? WHERE id=?', (str(tmp_path), ids[-1]))
            assert (await client.get(url)).status == 404
            logout = await client.post('/logout', allow_redirects=False)
            assert logout.status == 302 and logout.headers['Location'] == '/login'
            assert logout.cookies['dashboard_session']['max-age'] == '0'
            assert (await client.get('/api/calls')).status == 401
            assert (await other.get('/api/calls')).status == 200
        finally:
            await client.close()
            await other.close()
        db.unlink()
        missing = TestClient(TestServer(create_app(db, root, 'secret')))
        await missing.start_server()
        try:
            await missing.post('/login', data={'password': 'secret'})
            assert (await missing.get('/api/calls')).status == 503 and not db.exists()
        finally:
            await missing.close()
    asyncio.run(run())
    with pytest.raises(ValueError):
        create_app(tmp_path / 'db', tmp_path, '')


def test_call_events(tmp_path):
    async def run():
        db = tmp_path / 'queue.sqlite3'
        queue = Queue(db)
        call_id = queue.create('first', 'interview', '+123456', 'Компания', 'Вакансия',
                               '2099-01-01T12:00:00+03:00', 'улица Мира')['id']
        clients = [TestClient(TestServer(create_app(db, tmp_path, 'secret'))) for _ in range(2)]
        streams = []
        try:
            for client in clients:
                await client.start_server()
                assert (await client.get('/api/calls/events')).status == 401
                await client.post('/login', data={'password': 'secret'})
                stream = await client.get('/api/calls/events')
                streams.append(stream)
                assert stream.status == 200
                assert stream.headers['Content-Type'] == 'text/event-stream'
                assert stream.headers['Cache-Control'] == 'no-cache'
                assert stream.headers['X-Accel-Buffering'] == 'no'
                assert await asyncio.wait_for(stream.content.readuntil(b'\n\n'), 2) == b': connected\n\n'
            await asyncio.sleep(1.1)
            assert all(not stream.content._buffer for stream in streams)
            with queue.connect() as connection:
                connection.execute('UPDATE calls SET status=? WHERE id=?', ('failed', call_id))
            for stream in streams:
                assert await asyncio.wait_for(stream.content.readuntil(b'\n\n'), 3) == b'event: changed\ndata: {}\n\n'
            assert (await (await clients[0].get('/api/calls')).json())['calls'][0]['status'] == 'failed'
            new_id = queue.create('second', 'interview', '+123456', 'Компания', 'Вакансия',
                                  '2099-01-01T12:00:00+03:00', 'улица Мира')['id']
            for stream in streams:
                assert await asyncio.wait_for(stream.content.readuntil(b'\n\n'), 3) == b'event: changed\ndata: {}\n\n'
            assert (await (await clients[0].get('/api/calls')).json())['calls'][0]['id'] == new_id
        finally:
            for stream in streams:
                stream.close()
            for client in clients:
                await client.close()

        missing_db = tmp_path / 'missing.sqlite3'
        missing = TestClient(TestServer(create_app(missing_db, tmp_path, 'secret')))
        await missing.start_server()
        try:
            await missing.post('/login', data={'password': 'secret'})
            assert (await missing.get('/api/calls/events')).status == 503
            assert not missing_db.exists()
        finally:
            await missing.close()
    asyncio.run(run())
