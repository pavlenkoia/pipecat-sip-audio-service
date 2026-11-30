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


def test_low_level_input_cannot_interrupt_even_with_high_voice_confidence(tmp_path, monkeypatch):
    import math
    import struct
    from pipecat.audio.vad.vad_analyzer import VADAnalyzer

    class ConfidentVAD(VADAnalyzer):
        def num_frames_required(self): return 256
        def voice_confidence(self, pcm): return 1.0

    monkeypatch.setattr(gigaam, 'SileroVADAnalyzer', ConfidentVAD)

    def tone(amplitude):
        return b''.join(struct.pack('<h', round(amplitude * math.sin(2 * math.pi * n / 20)))
                        for n in range(160))

    async def run():
        flushes = []

        async def endpoint(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                if message.data == 'flush':
                    flushes.append(message.data)
                    await ws.send_json(dict(text='Настоящая реплика', is_final=True))
            return ws

        app = web.Application()
        app.router.add_get('/stream', endpoint)
        async with TestServer(app) as server:
            path = tmp_path / 'final.json'
            client = gigaam.GigaAMStream(
                str(server.make_url('/stream')).replace('http:', 'ws:'), path, continuous=True)
            try:
                # Weak non-zero telephone input must never create a speech onset.
                for _ in range(40):
                    client.send(tone(24))
                    await asyncio.sleep(0.002)
                for _ in range(40):
                    client.send(tone(4000))
                    await asyncio.sleep(0.002)
                kind, onset = await asyncio.wait_for(client.next_event(), 2)
                assert kind == 'speech'
                assert onset['start_sample'] >= 40 * 160 - 2560
                # Allow volume smoothing and the stop interval to settle.
                for _ in range(80):
                    client.send(tone(24))
                    await asyncio.sleep(0.002)
                kind, data = await asyncio.wait_for(client.next_event(), 2)
                assert kind == 'final' and data['text'] == 'Настоящая реплика'
                client.end_input()
                await client.save(interrupted=False)
                assert len(flushes) == 1
                assert client._events.empty()
            finally:
                await client.close()

    asyncio.run(run())
