import asyncio
import json
from types import SimpleNamespace

import pytest
from pipecat.processors.frame_processor import FrameProcessor

from sip_audio_service import record_echo
from sip_audio_service.call import run_call
from sip_audio_service.dialog import DialogLLMSettings, InterviewSettings, InterviewSlot


@pytest.mark.parametrize('hang', [False, True])
def test_recruiter_deadline_interrupts_active_response_and_farewell(tmp_path, monkeypatch, hang):
    from sip_audio_service.call import RecruiterDeadline, recruiter_deadline

    async def exercise():
        loop = asyncio.get_running_loop()
        events = asyncio.Queue()
        events.put_nowait(('speech', {'start_sample': 0}))
        events.put_nowait(('final', {'end_sample': 160, 'text': 'алло'}))
        cancelled = asyncio.Event()
        played = []

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **kwargs):
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def queue_pcm(worker, worker_task, pcm):
            played.append(pcm)
            if hang:
                await asyncio.Future()
            return 0

        settings = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                      'ws://unused', ('http://unused', settings.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = loop.create_future()
        farewell = tmp_path / 'farewell.pcm'
        farewell.write_bytes(b'\1\0' * 160)
        monkeypatch.setenv('SIP_RECRUITER_FAREWELL_PCM', str(farewell))
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_queue_pcm', queue_pcm)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0)
        limit = RecruiterDeadline(loop.time() + 5.05)
        token = recruiter_deadline.set(limit)
        trace = []
        try:
            async def drain(): pass
            task = asyncio.create_task(echo._run_dialog(
                record_echo._WavRecording(tmp_path / 'input.wav', None), 10, drain, trace, lambda *args: None))
            if hang:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(task, 0.2)
            else:
                await asyncio.wait_for(task, 0.2)
            assert cancelled.is_set()
            assert limit.limit_reached
            assert played == [farewell.read_bytes()]
            assert trace[-1]['reply_drained'] is not hang
        finally:
            recruiter_deadline.reset(token)
            echo.worker_task.cancel()
    asyncio.run(exercise())

@pytest.mark.parametrize('mode', ['silence', 'empty_stt', 'speech'])
def test_interview_waits_for_an_answer_before_greeting(tmp_path, monkeypatch, mode):
    async def exercise():
        loop = asyncio.get_running_loop()
        events = asyncio.Queue()
        classified = []
        spoken = []

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                classified.append(text)
                return 'busy' if text == 'сейчас неудобно' else 'unknown'

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        class Connection:
            has_active_call = True
            async def hangup(self):
                self.has_active_call = False

        def speech(text):
            events.put_nowait(('speech', {'start_sample': 0}))
            events.put_nowait(('final', {'end_sample': 160, 'text': text}))

        async def drain():
            if len(spoken) == 1:
                loop.call_later(0.02, speech, 'сейчас неудобно')

        async def synthesize(url, text):
            spoken.append(text)
            return b'\1\0' * 160

        interview = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=interview)
        transport = SimpleNamespace(input=FrameProcessor, output=FrameProcessor)
        echo = record_echo.RecordEcho(transport, 'ws://unused', ('http://unused', interview.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = loop.create_future()
        settings = SimpleNamespace(output_directory=tmp_path, dialog_llm=dialog, prompt_file=None,
                                   record_seconds=1, call_timeout_seconds=15)
        (tmp_path / '.trace-next-dialog').touch()
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.005)
        if mode != 'silence':
            monkeypatch.setattr(record_echo, '_INTERVIEW_OPENING_WAIT_SECONDS', 0.08)

        async def scenario(transport, prompt, recording, seconds, stages, _):
            if mode == 'empty_stt':
                speech('')
            elif mode == 'speech':
                events.put_nowait(('speech', {'start_sample': 0}))
                # The first utterance starts in time but its final text arrives later.
                loop.call_later(0.12, events.put_nowait, ('final', {'end_sample': 160, 'text': 'слушаю'}))
            await echo.run(transport, prompt, recording, seconds, stages, drain)

        connection = Connection()
        started = loop.time()
        try:
            await asyncio.wait_for(run_call(connection, transport, {}, settings, loop.create_future(),
                                            asyncio.Event(), scenario), 13)
        finally:
            echo.worker_task.cancel()

        assert not connection.has_active_call
        result_path, = tmp_path.glob('*/result.json')
        assert json.loads(result_path.read_text())['status'] == 'completed'
        result = json.loads(result_path.with_name('interview_result.json').read_text())
        trace = json.loads(result_path.with_name('dialog_trace.json').read_text())
        if mode == 'speech':
            assert classified == ['слушаю', 'сейчас неудобно']
            assert spoken == [interview.greeting, 'Понимаю, не буду отвлекать. Хорошего дня!']
            assert result['outcome'] == 'busy'
        else:
            if mode == 'silence':
                assert loop.time() - started >= 10
            assert not spoken and not classified
            assert result['outcome'] == 'unconfirmed'
            assert json.loads(result_path.read_text())['stages'] == {'prompt': 'not_started', 'dialog': 'not_started'}
            assert trace['turns'][-1] == {'event': 'opening_timeout'}

    asyncio.run(exercise())


@pytest.mark.parametrize('mode', ['empty_stt', 'silence'])
def test_interview_distinguishes_empty_recognition_from_silence(tmp_path, monkeypatch, mode):
    async def exercise():
        loop = asyncio.get_running_loop()
        events, spoken, feeds = asyncio.Queue(), [], []
        trace = []

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                return 'busy' if text == 'сейчас неудобно' else 'unknown'

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def speech(text):
            await asyncio.sleep(0.02)
            await events.put(('speech', {'start_sample': 0}))
            await events.put(('final', {'end_sample': 160, 'text': text}))

        async def synthesize(url, text):
            spoken.append(text)
            return b'\1\0' * 160

        settings = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                      'ws://unused', ('http://unused', settings.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = loop.create_future()
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.005)
        expected = ('Извините, не расслышала. Повторите, пожалуйста.' if mode == 'empty_stt'
                    else settings.offer_question)

        async def drain():
            if spoken[-1] == settings.greeting and mode == 'empty_stt':
                feeds.append(asyncio.create_task(speech('')))
            elif spoken[-1] == expected:
                feeds.append(asyncio.create_task(speech('сейчас неудобно')))

        feeds.append(asyncio.create_task(speech('алло')))
        try:
            await asyncio.wait_for(echo._run_dialog(
                record_echo._WavRecording(tmp_path / 'input.wav', None), 0.08, drain,
                trace, lambda *args: None), 2)
            assert spoken == [settings.greeting, expected, 'Понимаю, не буду отвлекать. Хорошего дня!']
        finally:
            for feed in feeds:
                feed.cancel()
            await asyncio.gather(*feeds, return_exceptions=True)
            echo.worker_task.cancel()

    asyncio.run(exercise())


def test_hangup_cancels_waiting_jev_and_wait_announcement(tmp_path, monkeypatch):
    async def exercise():
        events = asyncio.Queue()
        notice_started = asyncio.Event()
        notice_cancelled = asyncio.Event()
        classification_cancelled = asyncio.Event()
        spoken = []
        feeds = []
        trace = []

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args):
                self.last_diagnostic = {'status': 'pending', 'attempts': []}
            async def classify(self, text, **context):
                if text == 'алло':
                    return 'unknown'
                try:
                    await asyncio.Future()
                finally:
                    classification_cancelled.set()

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def synthesize(url, text):
            spoken.append(text)
            return b'\1\0' * 160

        async def speech(text):
            await asyncio.sleep(0.02)
            await events.put(('speech', {'start_sample': 0}))
            await events.put(('final', {'end_sample': 160, 'text': text}))

        settings = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                      'ws://unused', ('http://unused', settings.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.005)
        monkeypatch.setattr(record_echo, '_INTERVIEW_WAIT_NOTICE_SECONDS', 0.01)

        async def drain():
            if spoken[-1] == settings.greeting:
                feeds.append(asyncio.create_task(speech('да')))
            elif spoken[-1] == 'Одну минуту.':
                notice_started.set()
                try:
                    await asyncio.Future()
                finally:
                    notice_cancelled.set()

        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, trace, lambda *args: None))
        feeds.append(asyncio.create_task(speech('алло')))
        try:
            await asyncio.wait_for(notice_started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert notice_cancelled.is_set()
            assert classification_cancelled.is_set()
            turn = next(item for item in trace if item.get('recognized_text') == 'да')
            assert turn['interview']['jev']['status'] == 'pending'
        finally:
            for feed in feeds:
                feed.cancel()
            await asyncio.gather(*feeds, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            echo.worker_task.cancel()

    asyncio.run(exercise())


def test_slow_jev_and_llm_share_one_wait_notice(tmp_path, monkeypatch):
    async def exercise():
        events = asyncio.Queue()
        spoken = []
        feeds = []

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                if text == 'понедельник':
                    await asyncio.sleep(0.04)
                    return 'proposed_time'
                return 'yes' if text == 'да' else 'unknown'

        class Conversation:
            def __init__(self, settings, http, before_request=None):
                self.before_request = before_request
            async def interview_time(self, text, *, question):
                assert self.before_request is None
                return {'period': None, 'day': 'в понедельник', 'time': 'в шесть'}

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def synthesize(url, text):
            spoken.append(text)
            return b'\1\0' * 160

        async def speech(text):
            await asyncio.sleep(0.02)
            await events.put(('speech', {'start_sample': 0}))
            await events.put(('final', {'end_sample': 160, 'text': text}))

        settings = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                      'ws://unused', ('http://unused', settings.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, 'Conversation', Conversation)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.005)
        monkeypatch.setattr(record_echo, '_INTERVIEW_WAIT_NOTICE_SECONDS', 0.01)

        async def drain():
            text = spoken[-1]
            if text == settings.greeting:
                feeds.append(asyncio.create_task(speech('понедельник')))
            elif text.startswith('В понедельник, в шесть'):
                feeds.append(asyncio.create_task(speech('да')))

        trace = []
        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, trace, lambda *args: None))
        feeds.append(asyncio.create_task(speech('алло')))
        try:
            await asyncio.wait_for(task, 2)
            assert spoken.count('Одну минуту.') == 1
            assert ('Хорошо, согласуем это время с руководителем и перезвоним вам. Спасибо, хорошего дня!'
                    in spoken)
        finally:
            for feed in feeds:
                feed.cancel()
            await asyncio.gather(*feeds, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            echo.worker_task.cancel()

    asyncio.run(exercise())


@pytest.mark.parametrize('slow_stage', ['none', 'llm', 'tts'])
def test_interview_notice_waits_for_processing_and_serializes_playback(tmp_path, monkeypatch, slow_stage):
    async def exercise():
        events = asyncio.Queue()
        timer_started = asyncio.Event()
        timer_expired = asyncio.Event()
        llm_started = asyncio.Event()
        llm_release = asyncio.Event()
        tts_started = asyncio.Event()
        tts_release = asyncio.Event()
        notice_playing = asyncio.Event()
        notice_release = asyncio.Event()
        played = []
        original_sleep = asyncio.sleep

        async def sleep(seconds):
            if seconds == 123:
                timer_started.set()
                await timer_expired.wait()
            else:
                await original_sleep(seconds)

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Interview:
            def __init__(self, *args):
                self.diagnostic = {}
                self.result = {}
                self.state = 'offer'
            async def reply(self, text):
                llm_started.set()
                if slow_stage == 'llm':
                    await llm_release.wait()
                return SimpleNamespace(text='Ответ.', terminal=True)
            def delivered(self, decision): pass

        class Worker:
            async def queue_frame(self, frame):
                played.append(frame.audio[:2])
            async def flush_pipeline(self, **kwargs): return True

        async def synthesize(url, text):
            if text == 'Одну минуту.':
                return b'\1\0'
            tts_started.set()
            if slow_stage == 'tts':
                await tts_release.wait()
            return b'\2\0'

        async def drain():
            if played[-1] == b'\1\0':
                notice_playing.set()
                await notice_release.wait()

        settings = InterviewSettings('Компания', 'инженера', InterviewSlot('в четверг', 'В четверг'), 'key')
        dialog = DialogLLMSettings('http://unused', 'model', 'key', interview=settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                      'ws://unused', ('http://unused', settings.greeting), dialog)
        echo.worker = Worker()
        echo.worker_task = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Interview', Interview)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_INTERVIEW_WAIT_NOTICE_SECONDS', 123)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0)
        monkeypatch.setattr(asyncio, 'sleep', sleep)
        events.put_nowait(('speech', {'start_sample': 0}))
        events.put_nowait(('final', {'end_sample': 160, 'text': 'ответ'}))
        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, [], lambda *args: None))
        try:
            await asyncio.wait_for(llm_started.wait(), 1)
            if slow_stage == 'none':
                await asyncio.wait_for(task, 1)
                assert played == [b'\2\0']
                return
            await asyncio.wait_for(timer_started.wait(), 1)
            if slow_stage == 'tts':
                await asyncio.wait_for(tts_started.wait(), 1)
            assert played == []
            timer_expired.set()
            await asyncio.wait_for(notice_playing.wait(), 1)
            llm_release.set()
            tts_release.set()
            await asyncio.wait_for(tts_started.wait(), 1)
            assert played == [b'\1\0']
            notice_release.set()
            await asyncio.wait_for(task, 1)
            assert played == [b'\1\0', b'\2\0']
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            echo.worker_task.cancel()

    asyncio.run(exercise())
