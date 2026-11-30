import asyncio
import io
import json
import wave

from aiohttp import web
from aiohttp.test_utils import TestServer
from pipecat.audio.vad.vad_analyzer import VADState

from sip_audio_service import gigapisar


def test_vad_submits_before_window_end_and_preserves_success_on_later_failure(tmp_path, monkeypatch):
    pcm = [bytes([i, 0]) * 160 for i in range(1, 8)]
    states = dict(zip(pcm, (
        VADState.QUIET, VADState.STARTING, VADState.SPEAKING, VADState.STOPPING,
        VADState.QUIET, VADState.STARTING, VADState.SPEAKING,
    )))

    class ScriptedVAD:
        def __init__(self, **kwargs):
            pass

        def set_sample_rate(self, rate):
            pass

        async def analyze_audio(self, data):
            return states[data]

        async def cleanup(self):
            pass

    monkeypatch.setattr(gigapisar, "SileroVADAnalyzer", ScriptedVAD)

    async def exercise():
        received = []
        first_request = asyncio.Event()

        async def transcribe(request):
            assert request.content_length is not None
            multipart = await request.multipart()
            part = await multipart.next()
            assert part.name == "file" and part.filename == "utterance.wav"
            with wave.open(io.BytesIO(await part.read()), "rb") as wav:
                assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (8000, 2, 1)
                received.append(wav.readframes(wav.getnframes()))
            first_request.set()
            if len(received) == 1:
                return web.json_response({"text": "Первая реплика."})
            return web.Response(status=503)

        app = web.Application()
        app.router.add_post("/v1/audio/transcriptions", transcribe)
        async with TestServer(app) as server:
            path = tmp_path / "final_transcript.json"
            url = str(server.make_url("/v1/audio/transcriptions"))
            finalizer = gigapisar.GigapisarFinals(url, path)
            try:
                for frame in pcm[:5]:
                    finalizer.send(frame)
                await asyncio.wait_for(first_request.wait(), 2)
                for frame in pcm[5:]:
                    finalizer.send(frame)
                finalizer.end_input()
            finally:
                await finalizer.save(interrupted=not first_request.is_set())

            assert received == [b"".join(pcm[:5]), b"".join(pcm[5:])]
            result = json.loads(path.read_text())
            assert result["status"] == "failed"
            assert result["text"] == "Первая реплика."
            first, last = result["utterances"]
            assert first["boundary"] == "vad"
            assert first["received_after_seconds"] >= first["speech_end_after_seconds"]
            assert last["boundary"] == "window_end" and last["error"] == "HTTP 503"

            silent_path = tmp_path / "silent.json"
            silent = gigapisar.GigapisarFinals(url, silent_path)
            silent.send(pcm[0])
            silent.end_input()
            await silent.save(interrupted=False)
            assert len(received) == 2
            assert json.loads(silent_path.read_text())["utterances"] == []

    asyncio.run(exercise())
