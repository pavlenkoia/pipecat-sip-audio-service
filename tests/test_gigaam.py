import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestServer
from pipecat.audio.vad.vad_analyzer import VADState
from sip_audio_service import gigaam


def test_streams_before_pause_and_preserves_final_on_disconnect(tmp_path, monkeypatch):
    class VAD:
        def __init__(self, **kwargs): pass
        def set_sample_rate(self, rate): pass
        async def analyze_audio(self, pcm):
            return VADState.QUIET if pcm == b'\0\0'*160 else VADState.SPEAKING
        async def cleanup(self): pass
    monkeypatch.setattr(gigaam, 'SileroVADAnalyzer', VAD)

    async def run():
        arrived = asyncio.Event()
        finalized = asyncio.Event()
        speech = b'\1\0'*160
        received = bytearray()
        async def endpoint(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                if message.data == 'flush':
                    await ws.send_json(dict(text='Первая реплика.', is_final=True))
                    finalized.set()
                else:
                    received.extend(message.data)
                    if finalized.is_set():
                        await ws.close(code=1011)
                        break
                    await ws.send_json(dict(text='Первая', is_final=False))
                    arrived.set()
            return ws
        app = web.Application()
        app.router.add_get('/stream', endpoint)
        async with TestServer(app) as server:
            path = tmp_path/'final.json'
            client = gigaam.GigaAMStream(str(server.make_url('/stream')).replace('http:', 'ws:'), path)
            client.send(speech)
            await asyncio.wait_for(arrived.wait(), 1)
            client.send(b'\0\0'*160)
            await asyncio.wait_for(finalized.wait(), 1)
            client.send(speech)
            client.end_input()
            await client.save(interrupted=False)
            result = json.loads(path.read_text())
            assert result['text'] == 'Первая реплика.'
            assert result['status'] == 'failed'
            assert received.startswith(speech)
            assert result['first_partial_after_seconds'] is not None
    asyncio.run(run())
