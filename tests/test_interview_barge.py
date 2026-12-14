import asyncio
import json
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import InterruptionFrame, OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameProcessor

from sip_audio_service.call import RecruiterDeadline, recruiter_deadline
from sip_audio_service import record_echo
from sip_audio_service.dialog import DialogLLMSettings, InterviewSettings, InterviewSlot


@pytest.mark.parametrize('interrupt_at', ['classification', 'synthesis', 'notice', 'playback'])
def test_interview_accepts_continuation_without_committing_interrupted_reply(
    tmp_path, monkeypatch, interrupt_at
):
    async def exercise():
        events = asyncio.Queue()
        reached = asyncio.Event()
        interrupted = asyncio.Event()
        greeting_drained = asyncio.Event()
        speech_active = False
        classified = []
        audio_during_speech = []
        played = []
        cancelled = asyncio.Event()
        last_audio = None

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                classified.append((text, context))
                if text == 'алло':
                    return 'unknown'
                if text == 'да':
                    if interrupt_at in ('classification', 'notice'):
                        if interrupt_at == 'classification':
                            reached.set()
                        try:
                            await asyncio.Future()
                        finally:
                            cancelled.set()
                    return 'yes'
                return 'busy'

        class Worker:
            async def queue_frame(self, frame):
                nonlocal last_audio
                if isinstance(frame, InterruptionFrame):
                    interrupted.set()
                elif isinstance(frame, OutputAudioRawFrame):
                    last_audio = frame.audio[:2]
                    played.append(last_audio)
                    if speech_active:
                        audio_during_speech.append(last_audio)
            async def flush_pipeline(self, **kwargs): return True

        settings = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                      'ws://unused', ('http://unused', settings.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = asyncio.get_running_loop().create_future()

        async def synthesize(url, text):
            if text == 'Одну минуту.':
                return b'\x02\x00' * 160
            if text == settings.greeting:
                return b'\x01\x00' * 160
            if 'договорились' in text.lower():
                if interrupt_at == 'synthesis':
                    reached.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
                return b'\x03\x00' * 160
            return b'\x04\x00' * 160

        async def drain():
            if last_audio == b'\x01\x00':
                greeting_drained.set()
            elif ((interrupt_at == 'notice' and last_audio == b'\x02\x00') or
                  (interrupt_at == 'playback' and last_audio == b'\x03\x00')):
                reached.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()

        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0)
        monkeypatch.setattr(record_echo, '_INTERVIEW_WAIT_NOTICE_SECONDS',
                            0.01 if interrupt_at == 'notice' else 60)

        async def onset():
            nonlocal speech_active
            speech_active = True
            await events.put(('speech', {'start_sample': 0}))

        async def final(text):
            nonlocal speech_active
            speech_active = False
            await events.put(('final', {'end_sample': 160, 'text': text}))
        token = recruiter_deadline.set(RecruiterDeadline(asyncio.get_running_loop().time() + 60))

        trace = []
        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, trace, lambda *args: None))
        try:
            await onset()
            await final('алло')
            await asyncio.wait_for(greeting_drained.wait(), 1)
            await asyncio.sleep(0.01)
            await onset()
            await final('да')
            await asyncio.wait_for(reached.wait(), 1)

            # Keep the continuation open until the old work and output are stopped.
            interrupted.clear()
            await onset()
            await asyncio.wait_for(interrupted.wait(), 1)
            await asyncio.wait_for(cancelled.wait(), 1)
            assert not audio_during_speech
            result_path = tmp_path / 'interview_result.json'
            if result_path.exists():
                assert json.loads(result_path.read_text())['outcome'] == 'unconfirmed'
            await final('но сейчас неудобно')
            await asyncio.wait_for(task, 1)
            if interrupt_at == 'playback':
                assert any('но сейчас неудобно' in text for text, _ in classified)
            else:
                assert any('да' in text and 'но сейчас неудобно' in text for text, _ in classified)

            assert not audio_during_speech
            if interrupt_at in ('classification', 'synthesis', 'notice'):
                assert b'\x03\x00' not in played
            else:
                assert b'\x03\x00' in played
            result = json.loads(result_path.read_text())
            assert result['outcome'] == 'busy'
            assert result['closing_drained']
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            echo.worker_task.cancel()
            recruiter_deadline.reset(token)

    asyncio.run(exercise())
