import asyncio
import json
import wave
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pipecat.audio.vad.vad_analyzer import VADState
from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from sip_audio_service import gigaam
from sip_audio_service.call import run_call
from sip_audio_service.config import load_settings
from sip_audio_service.record_echo import RecordEcho


@pytest.mark.parametrize(("llm_status", "trace_enabled"), [(200, False), (200, True), (401, True)])
def test_phone_dialog_uses_history_and_plays_model_replies(tmp_path, monkeypatch, llm_status, trace_enabled):
    greeting = "Здравствуйте! Скажите что-нибудь."
    utterances = ["Меня зовут Лена.", "Как меня зовут?"]
    replies = ["Приятно познакомиться.", "Тебя зовут Лена."]
    pcm = [bytes([sample, 0]) * 160 for sample in range(1, 4)]

    class ScriptedVAD:
        def __init__(self, **kwargs):
            pass

        def set_sample_rate(self, rate):
            pass

        async def analyze_audio(self, data):
            return VADState.QUIET if data == pcm[-1] else VADState.SPEAKING

        async def cleanup(self):
            pass

    monkeypatch.setattr(gigaam, 'SileroVADAnalyzer', ScriptedVAD)
    monkeypatch.setenv("DIALOG_LLM_API_KEY", "test-gateway-key")

    async def exercise():
        transcripts = []
        exchanges = []
        synthesized = []
        audio_out = []
        loop = asyncio.get_running_loop()
        pending_worker = loop.create_future()

        async def transcribe(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                if message.data == 'flush':
                    text = utterances[len(transcripts)]
                    transcripts.append(text)
                    await ws.send_json({'text': text, 'is_final': True})
            return ws

        async def chat(request):
            assert request.headers["Authorization"] == "Bearer test-gateway-key"
            body = await request.json()
            assert body["model"] == "codex/gpt-6-luna"
            assert body["reasoning_effort"] == "medium"
            exchanges.append(body["messages"][1:])
            if llm_status != 200:
                return web.Response(status=llm_status, text="private provider message")
            return web.json_response({"choices": [{"message": {"content": replies[len(exchanges) - 1]}}]})

        async def synthesize(request):
            synthesized.append(await request.text())
            return web.Response(body=pcm[len(synthesized) - 1])

        class Worker:
            async def queue_frame(self, frame):
                if isinstance(frame, OutputAudioRawFrame):
                    audio_out.append(frame.audio)

            async def flush_pipeline(self, *, timeout):
                return True

        class Connection:
            has_active_call = True

            async def hangup(self):
                self.has_active_call = False

        app = web.Application()
        app.router.add_get('/stt', transcribe)
        app.router.add_post("/v1/chat/completions", chat)
        app.router.add_post("/tts", synthesize)
        async with TestServer(app) as server:
            yaml = tmp_path / "dialog.yaml"
            yaml.write_text(f"""
scenario:
  record_seconds: 0.1
  gigaam_url: {str(server.make_url('/stt')).replace('http:', 'ws:')}
  silero_url: {server.make_url('/tts')}
  prompt_text: {greeting}
  dialog_llm:
    base_url: {server.make_url('/v1')}
    model: codex/gpt-6-luna
    reasoning_effort: medium
output:
  directory: {tmp_path / 'calls'}
""", encoding="utf-8")
            settings = load_settings(yaml)
            marker = settings.output_directory / ".trace-next-dialog"
            if trace_enabled:
                marker.touch()
            transport = SimpleNamespace(input=FrameProcessor, output=FrameProcessor)
            echo = RecordEcho(transport, gigaam_url=settings.gigaam_url,
                              silero_prompt=settings.silero_prompt, dialog_llm=settings.dialog_llm)
            echo.worker = Worker()
            echo.worker_task = pending_worker

            async def feed_turn():
                for audio in pcm:
                    frame = InputAudioRawFrame(audio=audio, sample_rate=8000, num_channels=1)
                    await echo.processor.process_frame(frame, FrameDirection.DOWNSTREAM)

            drains = 0

            async def drain():
                nonlocal drains
                drains += 1
                if drains in (2, 3):
                    loop.call_soon(lambda: asyncio.create_task(feed_turn()))

            async def scenario(transport, prompt, recording, seconds, stages, _):
                await echo.run(transport, prompt, recording, seconds, stages, drain)

            connection = Connection()
            try:
                await run_call(connection, transport, {}, settings, loop.create_future(),
                               asyncio.Event(), scenario)
            finally:
                pending_worker.cancel()

        result_path, = settings.output_directory.glob("*/result.json")
        result = json.loads(result_path.read_text())
        assert not connection.has_active_call
        with wave.open(str(result_path.with_name("input.wav")), "rb") as recording:
            assert recording.readframes(recording.getnframes()) == b"".join(pcm) * len(exchanges)
        assert exchanges[0] == [{"role": "user", "content": utterances[0]}]
        if llm_status == 200:
            assert result["status"] == "completed"
            assert result["stages"] == {"prompt": "completed", "dialog": "completed"}
            assert transcripts == utterances
            assert exchanges[1] == [*exchanges[0], {"role": "assistant", "content": replies[0]},
                                    {"role": "user", "content": utterances[1]}]
            assert synthesized == [greeting, *replies]
            assert audio_out == pcm
        else:
            assert result["status"] == "failed"
            assert result["stages"] == {"prompt": "completed", "dialog": "failed"}
            assert result["error"] == "dialog LLM returned HTTP 401"
            assert audio_out == pcm[:1]

        trace_path = result_path.with_name("dialog_trace.json")
        assert not marker.exists()
        if trace_enabled:
            assert trace_path.stat().st_mode & 0o777 == 0o600
            turns = json.loads(trace_path.read_text())["turns"]
            assert [(turn["start_sample"], turn["end_sample"], turn["recognized_text"],
                     turn["reply_text"], turn["reply_drained"]) for turn in turns] == (
                [(0, 480, utterances[0], replies[0], True),
                 (480, 960, utterances[1], replies[1], True), (960, 960, None, None, False)]
                if llm_status == 200 else [(0, 480, utterances[0], None, False)]
            )
        else:
            assert not trace_path.exists()

    asyncio.run(exercise())


def test_dialog_requires_token_before_startup(tmp_path, monkeypatch):
    monkeypatch.delenv("DIALOG_LLM_API_KEY", raising=False)
    yaml = tmp_path / "dialog.yaml"
    yaml.write_text("""
scenario:
  gigaam_url: ws://127.0.0.1/stt
  silero_url: http://127.0.0.1/tts
  prompt_text: Привет!
  dialog_llm:
    base_url: http://127.0.0.1/v1
    model: codex/gpt-6-luna
""", encoding="utf-8")
    with pytest.raises(ValueError, match="DIALOG_LLM_API_KEY"):
        load_settings(yaml)
