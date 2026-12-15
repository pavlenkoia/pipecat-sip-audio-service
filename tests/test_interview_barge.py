import asyncio
import json
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import InterruptionFrame, OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameProcessor

from sip_audio_service.call import RecruiterDeadline, recruiter_deadline
from sip_audio_service import record_echo
from sip_audio_service.dialog import DialogLLMSettings, InterviewSettings, InterviewSlot


@pytest.mark.parametrize('onset_at', ['classification', 'synthesis', 'notice', 'playback', 'echo_tail', 'hangup'])
def test_interview_turn_boundary_preserves_continuation_or_finishes_output(
    tmp_path, monkeypatch, onset_at
):
    before_audio = onset_at in ('classification', 'synthesis')
    async def exercise():
        events = asyncio.Queue()
        reached = asyncio.Event()
        interrupted = asyncio.Event()
        listening = asyncio.Event()
        finish_drain = asyncio.Event()
        finish_classification = asyncio.Event()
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
                if text == 'спасибо':
                    return 'thanks'
                if text == 'да':
                    if onset_at == 'notice':
                        await finish_classification.wait()
                    elif onset_at == 'classification':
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
                if onset_at == 'synthesis':
                    reached.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
                return b'\x03\x00' * 160
            return b'\x04\x00' * 160

        async def drain():
            if ((onset_at == 'notice' and last_audio == b'\x02\x00') or
                    (onset_at in ('playback', 'echo_tail', 'hangup') and last_audio == b'\x03\x00')):
                reached.set()
                if onset_at != 'echo_tail':
                    await finish_drain.wait()

        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.05)
        monkeypatch.setattr(record_echo, '_INTERVIEW_WAIT_NOTICE_SECONDS',
                            0.01 if onset_at == 'notice' else 60)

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

        async def wait_for_trace(predicate):
            async with asyncio.timeout(1):
                while not any(predicate(turn) for turn in trace):
                    await asyncio.sleep(0)

        def stage(name, state):
            if (name, state) == ('dialog', 'in_progress'):
                listening.set()

        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, trace, stage))
        try:
            await onset()
            await final('алло')
            await asyncio.wait_for(listening.wait(), 1)
            await onset()
            await final('да')
            await asyncio.wait_for(reached.wait(), 1)

            result_path = tmp_path / 'interview_result.json'
            if onset_at == 'hangup':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                result = json.loads(result_path.read_text())
                assert result['outcome'] == 'selected_slot'
                assert not result['closing_drained']
                assert not trace[-1]['reply_drained']
                return

            await onset()
            if before_audio:
                await asyncio.wait_for(cancelled.wait(), 1)
                await wait_for_trace(lambda turn: turn.get('reply_interrupted'))
                assert not audio_during_speech
                assert not interrupted.is_set()
                assert json.loads(result_path.read_text())['outcome'] == 'unconfirmed'
                await final('но сейчас неудобно')
                await asyncio.wait_for(task, 1)
                assert [text for text, _ in classified] == ['алло', 'да', 'да но сейчас неудобно']
                assert b'\x03\x00' not in played
                outcome = 'busy'
            else:
                await wait_for_trace(lambda turn: turn.get('event') == 'speech_ignored_during_response')
                finish_drain.set()
                finish_classification.set()
                async with asyncio.timeout(1):
                    while not json.loads(result_path.read_text())['closing_drained']:
                        await asyncio.sleep(0)
                await final('но сейчас неудобно')
                await wait_for_trace(lambda turn: turn.get('event') == 'speech_ignored_after_response')
                await onset()
                await final('спасибо')
                await asyncio.wait_for(task, 1)
                assert [text for text, _ in classified] == ['алло', 'да', 'спасибо']
                assert played.count(b'\x03\x00') == 1
                assert not interrupted.is_set()
                outcome = 'selected_slot'
            result = json.loads(result_path.read_text())
            assert result['outcome'] == outcome
            assert result['closing_drained']
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            echo.worker_task.cancel()
            recruiter_deadline.reset(token)

    asyncio.run(exercise())
