import asyncio
from types import SimpleNamespace

import pytest
from pipecat.processors.frame_processor import FrameProcessor

from sip_audio_service import record_echo
from sip_audio_service.dialog import DialogLLMSettings, InterviewSettings, InterviewSlot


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

        settings = InterviewSettings('Компания', 'инженера', (
            InterviewSlot('в четверг', 'В четверг'), InterviewSlot('в пятницу', 'В пятницу'),
        ), 'key')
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
            elif spoken[-1] == 'Одну минуту, пожалуйста.':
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
            async def proposed_time(self, text):
                await self.before_request()
                return 'в понедельник', 'в шесть'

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

        settings = InterviewSettings('Компания', 'инженера', (
            InterviewSlot('в четверг', 'В четверг'), InterviewSlot('в пятницу', 'В пятницу'),
        ), 'key')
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
                feeds.append(asyncio.create_task(speech('да')))
            elif text.startswith('Вы откликались'):
                feeds.append(asyncio.create_task(speech('понедельник')))
            elif text.startswith('В понедельник, в шесть'):
                feeds.append(asyncio.create_task(speech('да')))

        trace = []
        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, trace, lambda *args: None))
        feeds.append(asyncio.create_task(speech('алло')))
        try:
            await asyncio.wait_for(task, 2)
            assert spoken.count('Одну минуту, пожалуйста.') == 1
            assert 'Одну минуту.' not in spoken
            assert any(text.startswith('Хорошо, в понедельник в шесть.') for text in spoken)
        finally:
            for feed in feeds:
                feed.cancel()
            await asyncio.gather(*feeds, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            echo.worker_task.cancel()

    asyncio.run(exercise())
