import asyncio
from contextlib import contextmanager
import socket
import threading

import httpx2
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from sip_audio_service import sip_audio_mcp
from sip_audio_service.recruiter_queue import Queue
from sip_audio_service.sms_store import SmsStore


def test_sms_mcp_idempotency_concurrency_and_recovery(tmp_path, monkeypatch):
    @contextmanager
    def fake_lock(path, *, wait=False):
        yield 1

    monkeypatch.setattr(sip_audio_mcp, 'call_lock', fake_lock)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def send(phone, text):
        calls.append((phone, text))
        if text == 'concurrent':
            entered.set()
            assert release.wait(5)
        if text == 'uncertain':
            raise RuntimeError('private transport details')
        return 'sent'

    monkeypatch.setattr(sip_audio_mcp.gsm_sms, 'send_sms', send)

    async def run():
        queue = Queue(tmp_path / 'queue.db')
        store = SmsStore(queue)
        assert store.reserve('crashed', '+712345', 'before crash')[0]
        worker = sip_audio_mcp.Worker(queue, tmp_path / 'config', tmp_path / 'ami', 53305,
                                      tmp_path / 'artifacts', tmp_path / 'sip.lock', 10)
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
            async with httpx2.AsyncClient(headers={'Authorization': 'Bearer secret'}) as http:
                async with Client(streamable_http_client(url, http_client=http)) as client:
                    args = {'phone': '+712345', 'text': 'hello', 'idempotency_key': 'one'}
                    first = await client.call_tool('send_sms', args)
                    again = await client.call_tool('send_sms', args)
                    assert first.structured_content == again.structured_content == {'status': 'sent'}
                    conflict = await client.call_tool('send_sms', {**args, 'text': 'different'})
                    assert conflict.is_error and 'idempotency_conflict' in conflict.content[0].text
                    recovered = await client.call_tool('send_sms', {
                        **args, 'idempotency_key': 'crashed', 'text': 'before crash'})
                    assert recovered.structured_content == {'status': 'unknown'}
                    uncertain = {**args, 'idempotency_key': 'uncertain', 'text': 'uncertain'}
                    assert (await client.call_tool('send_sms', uncertain)).structured_content == {'status': 'unknown'}
                    assert (await client.call_tool('send_sms', uncertain)).structured_content == {'status': 'unknown'}
                    concurrent = {**args, 'idempotency_key': 'concurrent', 'text': 'concurrent'}
                    pending = asyncio.create_task(client.call_tool('send_sms', concurrent))
                    assert await asyncio.to_thread(entered.wait, 5)
                    assert (await client.call_tool('send_sms', concurrent)).structured_content == {'status': 'unknown'}
                    release.set()
                    assert (await pending).structured_content == {'status': 'sent'}
                    assert (await client.call_tool('send_sms', concurrent)).structured_content == {'status': 'sent'}
                    for invalid in ({'phone': '+7123\r\nAction: x'}, {'text': 'x\r\nAction: x'},
                                    {'text': 'я' * 513}, {'idempotency_key': 'bad\nkey'},
                                    {'extra': 'x'}):
                        assert (await client.call_tool('send_sms', {**args, **invalid})).is_error
                    assert calls == [('+712345', 'hello'), ('+712345', 'uncertain'),
                                     ('+712345', 'concurrent')]
        finally:
            release.set()
            server.should_exit = True
            await task
            sock.close()
    asyncio.run(run())
