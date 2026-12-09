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
                 (480, 960, utterances[1], replies[1], True)]
                if llm_status == 200 else [(0, 480, utterances[0], None, False)]
            )
        else:
            assert not trace_path.exists()

    asyncio.run(exercise())


@pytest.mark.parametrize('interrupt_at', ['greeting', 'llm', 'tts', 'playback'])
def test_barge_in_cancels_old_reply_and_keeps_new_speech(tmp_path, monkeypatch, interrupt_at):
    from sip_audio_service.dialog import DialogLLMSettings
    from sip_audio_service.record_echo import _WavRecording
    from pipecat.frames.frames import InterruptionFrame

    speech = b'\1\0' * 160
    silence = b'\0\0' * 160

    class VAD:
        def __init__(self, **kwargs): pass
        def set_sample_rate(self, rate): pass
        async def analyze_audio(self, pcm):
            return VADState.SPEAKING if pcm == speech else VADState.QUIET
        async def cleanup(self): pass

    monkeypatch.setattr(gigaam, 'SileroVADAnalyzer', VAD)

    async def exercise():
        blocked = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        exchanges = []
        outputs = []
        interruptions = []
        finals = []

        async def stt(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                if message.data == 'flush':
                    finals.append(f'фраза {len(finals) + 1}')
                    await ws.send_json(dict(text=finals[-1], is_final=True))
            return ws

        async def chat(request):
            body = await request.json()
            exchanges.append(body['messages'])
            if len(exchanges) == 1 and interrupt_at == 'llm':
                blocked.set()
                await release.wait()
            return web.json_response({'choices': [{'message': {'content': f'ответ {len(exchanges)}'}}]})

        async def tts(request):
            text = await request.text()
            if (text == 'привет' and interrupt_at == 'greeting') or (
                text == 'ответ 1' and interrupt_at == 'tts'
            ):
                blocked.set()
                await release.wait()
            return web.Response(body=(b'\2\0' if text == 'ответ 1' else b'\3\0') * 160)

        class Worker:
            async def queue_frame(self, frame):
                if isinstance(frame, InterruptionFrame):
                    interruptions.append(frame)
                if isinstance(frame, OutputAudioRawFrame):
                    outputs.append(frame.audio)
            async def flush_pipeline(self, *, timeout): return True

        app = web.Application()
        app.router.add_get('/stt', stt)
        app.router.add_post('/chat', chat)
        app.router.add_post('/tts', tts)
        async with TestServer(app) as server:
            echo = RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                              gigaam_url=str(server.make_url('/stt')).replace('http:', 'ws:'),
                              silero_prompt=(str(server.make_url('/tts')), 'привет'),
                              dialog_llm=DialogLLMSettings(str(server.make_url('/chat')), 'model', 'key'))
            echo.worker = Worker()
            echo.worker_task = asyncio.get_running_loop().create_future()
            drains = 0

            async def drain():
                nonlocal drains
                drains += 1
                if drains == 2 and interrupt_at == 'playback':
                    blocked.set()
                    await release.wait()
                if drains == 1:
                    finished.set()

            async def feed():
                for pcm in (speech, silence):
                    await echo.processor.process_frame(
                        InputAudioRawFrame(audio=pcm, sample_rate=8000, num_channels=1),
                        FrameDirection.DOWNSTREAM)

            trace = []
            recording = _WavRecording(tmp_path / 'input.wav', None)
            task = asyncio.create_task(echo._run_dialog(recording, 0.1, drain, trace, lambda *args: None))
            try:
                if interrupt_at != 'greeting':
                    await asyncio.wait_for(finished.wait(), 1)
                    finished.clear()
                    await feed()
                await asyncio.wait_for(blocked.wait(), 1)
                await feed()
                await asyncio.wait_for(task, 2)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                echo.worker_task.cancel()
        assert interruptions
        assert trace[-1]['recognized_text'] == finals[-1]
        assert trace[-1]['reply_drained']
        assert all(message['role'] != 'assistant' for message in exchanges[-1])
        if interrupt_at in ('llm', 'tts'):
            assert b'\2\0' * 160 not in outputs
        if interrupt_at != 'greeting':
            assert trace[0]['reply_interrupted']
        with wave.open(str(recording.path), 'rb') as wav:
            assert wav.readframes(wav.getnframes()) == (speech + silence) * len(finals)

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


@pytest.mark.parametrize(('response', 'expected'), [
    ('{"period":" на следующей неделе ","day":null,"time":null}',
     {'period': 'на следующей неделе', 'day': None, 'time': None}),
    ('{"period":null,"day":false,"time":"после трёх"}',
     {'period': None, 'day': False, 'time': 'после трёх'}),
])
def test_interview_time_extraction_preserves_period_and_ambiguity(monkeypatch, response, expected):
    from sip_audio_service.dialog import Conversation

    async def reply(self, text):
        assert json.loads(text) == {'question': 'А во сколько?', 'utterance': 'реплика'}
        assert '"period"' in self._messages[0]['content']
        return response

    monkeypatch.setattr(Conversation, 'reply', reply)
    conversation = Conversation(None, None)
    assert asyncio.run(conversation.interview_time('реплика', question='А во сколько?')) == expected


@pytest.mark.parametrize('response', [
    '{"period":null,"day":true,"time":null}',
    '{"period":null,"day":"","time":null}',
    '{"day":null,"time":null}',
    'not json',
])
def test_interview_time_rejects_invalid_extraction(monkeypatch, response):
    from sip_audio_service.dialog import Conversation

    async def reply(self, text):
        return response

    monkeypatch.setattr(Conversation, 'reply', reply)
    with pytest.raises(RuntimeError, match='invalid interview time'):
        asyncio.run(Conversation(None, None).interview_time('реплика', question='А во сколько?'))
