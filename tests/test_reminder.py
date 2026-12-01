import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pipecat.processors.frame_processor import FrameProcessor

from sip_audio_service.dialog import Conversation, DialogLLMSettings, ReminderSettings
from sip_audio_service.reminder import Reminder
from sip_audio_service.record_echo import RecordEcho, _WavRecording
from sip_audio_service import record_echo


@pytest.mark.parametrize('intent,outcome', [('yes', 'confirmed'), ('no', 'declined'),
                                          ('wrong_number', 'wrong_number'), ('stop', 'stop')])
def test_opening_yes_is_not_meeting_confirmation(intent, outcome):
    async def exercise():
        class Model:
            async def classify(self, text):
                return 'yes' if text == 'да' else intent
            def commit_reply(self, text): pass
        reminder = Reminder(ReminderSettings('компании', '1 декабря в 15:00'), Model())
        greeting = await reminder.reply('да')
        assert greeting.asks_question and not greeting.terminal
        assert reminder.result['outcome'] == 'unconfirmed'
        reminder.delivered(greeting)
        closing = await reminder.reply('ответ на вопрос')
        assert closing.terminal
        assert reminder.result == {'outcome': outcome, 'closing_drained': False}
        reminder.delivered(closing)
        assert reminder.result['closing_drained']
    asyncio.run(exercise())


def test_interrupted_question_and_uncertainty_do_not_confirm():
    async def exercise():
        class Model:
            async def classify(self, text): return text
            def commit_reply(self, text): pass
        reminder = Reminder(ReminderSettings('компании', '1 декабря в 15:00'), Model())
        greeting = await reminder.reply(None)
        assert greeting.text.startswith('Это секретарь компании')
        interrupted = await reminder.reply('yes')
        assert interrupted.asks_question and reminder.result['outcome'] == 'unconfirmed'
        assert interrupted.text == 'Напоминаю о встрече 1 декабря в 15:00. Всё в силе?'
        repeated = await reminder.reply('unknown')
        assert repeated.text == interrupted.text
        reminder.delivered(interrupted)
        time = await reminder.reply('time')
        assert '1 декабря в 15:00' in time.text and not time.terminal
        reminder.delivered(time)
        unknown = await reminder.reply('unknown')
        assert unknown.terminal and reminder.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())


@pytest.mark.parametrize('first_speech', [False, True])
@pytest.mark.parametrize('interrupt_closing', [False, True])
@pytest.mark.parametrize('interrupt_opening', ['none', 'salutation', 'question', 'spanning'])
def test_reminder_audio_waits_and_closes_after_drain(tmp_path, monkeypatch, first_speech, interrupt_closing, interrupt_opening):
    monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.01)
    async def exercise():
        events = asyncio.Queue()
        ready = asyncio.Event()
        closing = asyncio.Event()
        release = asyncio.Event()
        spoken = []
        requests = []
        drained = []
        class Recognition:
            def __init__(self, *args, **kwargs): ready.set()
            async def next_event(self): return await events.get()
            async def close(self): pass
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        async def synthesize(url, text):
            spoken.append(text)
            return b'\1\0' * 160
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        async def chat(request):
            body = await request.json()
            assert spoken[-1] == 'Одну минуту.'
            assert drained[-1] == 'Одну минуту.'
            assert all(message['content'] != 'Одну минуту.' for message in body['messages'])
            requests.append(body['messages'])
            text = body['messages'][-1]['content']
            intent = 'unknown' if text == 'подождите' else 'yes'
            return web.json_response({'choices': [{'message': {'content': json.dumps({'intent': intent})}}]})
        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True
        app = web.Application()
        app.router.add_post('/chat', chat)
        async with TestServer(app) as server:
            settings = DialogLLMSettings(str(server.make_url('/chat')), 'model', 'key',
                                         reminder=ReminderSettings('компании', '1 декабря в 15:00', 0.03))
            echo = RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                              'ws://unused', ('http://unused', settings.reminder.greeting), settings)
            echo.worker = Worker()
            echo.worker_task = asyncio.get_running_loop().create_future()
            async def speech(text, sample):
                await events.put(('speech', {'start_sample': sample}))
                await events.put(('final', {'end_sample': sample + 160, 'text': text}))
            drains = 0
            async def drain():
                nonlocal drains
                drains += 1
                drained.append(spoken[-1])
                if (drains == 1 and interrupt_opening == 'salutation') or (
                    drains == 2 and interrupt_opening == 'question'
                ):
                    await speech('нет', 80)
                    await asyncio.sleep(0.005)
                if drains == 2 and interrupt_opening == 'spanning':
                    await events.put(('speech', {'start_sample': 80}))
                    asyncio.get_running_loop().call_later(
                        0.002, lambda: events.put_nowait(('final', {'end_sample': 160, 'text': 'нет'})))
                if drains == 2:
                    asyncio.get_running_loop().call_later(
                        0.02, lambda: asyncio.create_task(speech('да', 160)))
                elif drains == 3:
                    closing.set()
                    await release.wait()
            task = asyncio.create_task(echo._run_dialog(
                _WavRecording(tmp_path / 'input.wav', None), 0.03, drain, [], lambda *args: None))
            try:
                await ready.wait()
                await asyncio.sleep(0)
                assert spoken == []
                if first_speech:
                    await speech('да', 0)
                await asyncio.wait_for(closing.wait(), 1)
                assert not task.done()
                if interrupt_closing:
                    await speech('подождите', 320)
                    await asyncio.sleep(0.01)
                release.set()
                await asyncio.wait_for(task, 2)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                echo.worker_task.cancel()
        result = json.loads((tmp_path / 'reminder_result.json').read_text())
        assert spoken[:2] == ['Здравствуйте!', settings.reminder.greeting.removeprefix('Здравствуйте! ')]
        assert 'Спасибо за подтверждение' in spoken[2]
        assert result == {'outcome': 'confirmed', 'closing_drained': True}
        assert not any('встреча остаётся' in text for text in spoken[3:])
        assert spoken.count('Одну минуту.') == 0
        assert requests == []
    asyncio.run(exercise())


@pytest.mark.parametrize('content', ['not json', '{}', '{"intent":"cancel_everything"}', '[]'])
def test_invalid_model_intent_fails_without_confirmation(content):
    async def exercise():
        class Model(Conversation):
            async def reply(self, text): return content
        model = Model(DialogLLMSettings('http://unused', 'model', 'key'), None)
        with pytest.raises(RuntimeError, match='invalid reminder intent'):
            await model.classify('Может быть, но ещё не знаю')
    asyncio.run(exercise())


def test_reminder_configuration_builds_greeting(tmp_path, monkeypatch):
    from sip_audio_service.config import load_settings
    monkeypatch.setenv('DIALOG_LLM_API_KEY', 'key')
    config = tmp_path / 'reminder.yaml'
    config.write_text(f'''
scenario:
  gigaam_url: ws://localhost/stt
  silero_url: http://localhost/tts
  dialog_llm:
    base_url: http://localhost/v1
    model: model
    reminder:
      organization: Тиан
      meeting: завтра в 15 часов
output:
  directory: {tmp_path / 'calls'}
''')
    settings = load_settings(config)
    assert settings.silero_prompt[1] == settings.dialog_llm.reminder.greeting
    assert 'завтра в 15 часов' in settings.silero_prompt[1]
    assert settings.silero_prompt[1] == (
        'Здравствуйте! Это секретарь компании Тиан. '
        'Хотели напомнить вам о встрече завтра в 15 часов. '
        'Подскажите, пожалуйста, всё остаётся в силе?'
    )
    config.write_text(config.read_text().replace(
        '  gigaam_url:', '  prompt_text: Привет\n  gigaam_url:'))
    with pytest.raises(ValueError, match='remove scenario.prompt_text'):
        load_settings(config)


@pytest.mark.parametrize('text,intent', [('Да!', 'yes'), ('Нет.', 'no'),
                                      ('Да нет, не получится', 'no'), ('Алло', 'unknown')])
def test_clear_reminder_answer_needs_no_model_request(text, intent):
    async def exercise():
        model = Conversation(DialogLLMSettings('http://unused', 'model', 'key'), None)
        assert await model.classify(text) == intent
    asyncio.run(exercise())


def test_reschedule_collects_day_and_time_then_requires_delivered_confirmation():
    async def exercise():
        class Model:
            async def classify(self, text):
                return {'перенесём': 'reschedule', 'да': 'yes', 'нет': 'no'}.get(text, 'unknown')
            async def proposed_time(self, text):
                return {'в пять': (None, 'в пять'), 'послезавтра': ('послезавтра', None),
                        'в шесть': (None, 'в шесть')}.get(text, (None, None))
            def commit_reply(self, text): pass
        reminder = Reminder(ReminderSettings('Тиан', 'завтра в три'), Model())
        reminder.delivered(await reminder.reply('алло'))
        request = await reminder.reply('перенесём')
        assert not request.terminal and reminder.result['outcome'] == 'unconfirmed'
        reminder.delivered(request)
        day_question = await reminder.reply('в пять')
        assert 'На какой день' in day_question.text
        reminder.delivered(day_question)
        proposal = await reminder.reply('послезавтра')
        assert 'послезавтра в пять' in proposal.text
        premature = await reminder.reply('да')
        assert not premature.terminal and reminder.result['outcome'] == 'unconfirmed'
        reminder.delivered(proposal)
        correction = await reminder.reply('в шесть')
        assert 'послезавтра в шесть' in correction.text
        reminder.delivered(correction)
        closing = await reminder.reply('да')
        assert closing.terminal and 'В тестовом режиме' in closing.text
        assert reminder.result == {'outcome': 'rescheduled', 'closing_drained': False,
                                   'proposed_meeting': 'послезавтра в шесть', 'simulated': True}
        reminder.delivered(closing)
        assert reminder.result['closing_drained']
    asyncio.run(exercise())


@pytest.mark.parametrize('raw', ['[]', '{}', '{"day":1,"time":null}', '{"day":"","time":"в пять"}'])
def test_invalid_transfer_fields_fail(raw):
    async def exercise():
        async def chat(request):
            return web.json_response({'choices': [{'message': {'content': raw}}]})
        app = web.Application()
        app.router.add_post('/chat', chat)
        from aiohttp import ClientSession
        async with TestServer(app) as server, ClientSession() as http:
            model = Conversation(DialogLLMSettings(str(server.make_url('/chat')), 'model', 'key'), http)
            with pytest.raises(RuntimeError, match='invalid proposed time'):
                await model.proposed_time('в пять')
    asyncio.run(exercise())


@pytest.mark.parametrize('text,confirmed', [
    ('На 4 часа.', True), ('В четыре часа!', True),
    ('На 5 часов.', False), ('Не на 4 часа', False),
    ('Наверное на 4 часа', False), ('На 4 часа?', False),
    ('На 4 часа вечера', False),
])
def test_repeated_transfer_time_confirms_without_model(text, confirmed):
    async def exercise():
        class Model:
            async def classify(self, value):
                assert not confirmed, 'Exact repeated time must not wait for LLM'
                return 'unknown'
            async def proposed_time(self, value): return (None, None)
            def commit_reply(self, value): pass
        reminder = Reminder(ReminderSettings('Тиан', 'завтра в три'), Model())
        reminder.started = reminder.question_delivered = True
        reminder.state = 'confirm_transfer'
        reminder.day, reminder.time = 'завтра', 'в 4 часа'
        reply = await reminder.reply(text)
        assert (reminder.result['outcome'] == 'rescheduled') == confirmed
        assert reply.terminal == confirmed
        if confirmed:
            assert reminder.result['proposed_meeting'] == 'завтра в 4 часа'
            assert not reminder.result['closing_drained']
    asyncio.run(exercise())


@pytest.mark.parametrize('echo_phase', ['wait', 'tail', 'spanning', 'llm'])
def test_echo_does_not_restart_transfer_or_repeat_wait(tmp_path, monkeypatch, echo_phase):
    monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.01)
    async def exercise():
        events = asyncio.Queue()
        spoken = []
        trace = []
        requests = []
        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass
        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        async def synthesize(url, text):
            spoken.append(text)
            return b'\1\0' * 160
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True
        async def speech(text):
            await events.put(('speech', {'start_sample': 0}))
            await events.put(('final', {'end_sample': 160, 'text': text}))
        async def chat(request):
            body = await request.json()
            requests.append(body)
            assert spoken.count('Одну минуту.') == 1
            if echo_phase == 'llm':
                for _ in range(3):
                    await speech('Фоновая речь телевизора')
                    await asyncio.sleep(0.002)
            content = ({'intent': 'reschedule'} if len(requests) == 1 else
                       {'day': '8 декабря', 'time': 'в час дня'})
            return web.json_response({'choices': [{'message': {'content': json.dumps(content)}}]})
        app = web.Application()
        app.router.add_post('/chat', chat)
        feeders = []
        async with TestServer(app) as server:
            settings = DialogLLMSettings(str(server.make_url('/chat')), 'model', 'key',
                reminder=ReminderSettings('Тиан', 'завтра в три', 0.001))
            echo = RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                'ws://unused', ('http://unused', settings.reminder.greeting), settings)
            echo.worker = Worker()
            echo.worker_task = asyncio.get_running_loop().create_future()
            async def later(delay, text):
                await asyncio.sleep(delay)
                await speech(text)
            async def drain():
                text = spoken[-1]
                if text == settings.reminder.greeting.removeprefix('Здравствуйте! '):
                    feeders.append(asyncio.create_task(later(0.02, 'На 8 декабря на час дня')))
                elif text == 'Одну минуту.':
                    if echo_phase == 'wait':
                        await speech('Одну минуту')
                    elif echo_phase == 'tail':
                        feeders.append(asyncio.create_task(later(0.002, 'Одну минуту')))
                    else:
                        await events.put(('speech', {'start_sample': 0}))
                        async def finish_echo():
                            await asyncio.sleep(0.02)
                            await events.put(('final', {'end_sample': 160, 'text': 'Одну минуту'}))
                        feeders.append(asyncio.create_task(finish_echo()))
                    await asyncio.sleep(0)
                elif text.startswith('Переносим встречу:'):
                    feeders.append(asyncio.create_task(later(0.03, 'да')))
            try:
                await asyncio.wait_for(echo._run_dialog(
                    _WavRecording(tmp_path / 'input.wav', None), 1, drain, trace,
                    lambda *args: None), 2)
            finally:
                for task in feeders:
                    task.cancel()
                await asyncio.gather(*feeders, return_exceptions=True)
                echo.worker_task.cancel()
        result = json.loads((tmp_path / 'reminder_result.json').read_text())
        assert result['outcome'] == 'rescheduled'
        assert result['proposed_meeting'] == '8 декабря в час дня'
        assert result['closing_drained']
        assert spoken.count('Одну минуту.') == 1
        assert len(requests) == 2
        assert not any(turn['reply_interrupted'] for turn in trace)
        assert sum(turn.get('wait_announced', False) for turn in trace) == 1
    asyncio.run(exercise())
