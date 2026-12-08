import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, ClientTimeout, web
from aiohttp.test_utils import TestServer
from pipecat.processors.frame_processor import FrameProcessor

from sip_audio_service import dialog, record_echo
from sip_audio_service.dialog import Conversation, DialogLLMSettings, Jev, ReminderSettings, REMINDER_CHOICE
from sip_audio_service.reminder import Reminder
from sip_audio_service.record_echo import RecordEcho, _WavRecording


def _choice(intent, probability=1.0):
    return web.json_response({'answers': {'intent': {
        'type': 'choice', 'choice': intent, 'probabilities': {intent: probability},
    }}})


def _settings(organization, meeting, opening_wait_seconds=2.5):
    return ReminderSettings(organization, meeting, opening_wait_seconds, jev_api_key='jev-key')


@pytest.mark.parametrize('intent,outcome', [('yes', 'confirmed'), ('no', 'declined'),
                                          ('wrong_number', 'wrong_number'), ('stop', 'stop')])
def test_opening_yes_is_not_meeting_confirmation(intent, outcome):
    async def exercise():
        class Model:
            async def classify(self, text, **context):
                return 'yes' if text == 'да' else intent
        reminder = Reminder(_settings('компании', '1 декабря в 15:00'), None, Model())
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
            async def classify(self, text, **context): return text
        reminder = Reminder(_settings('компании', '1 декабря в 15:00'), None, Model())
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
        async def classify(request):
            assert request.headers['Authorization'] == 'Bearer jev-key'
            body = await request.json()
            requests.append(body['state'])
            assert body['model'] == 'jev-1.14.0'
            assert body['questions']['intent']['type'] == 'choice'
            return _choice('yes')
        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True
        app = web.Application()
        app.router.add_post('/systemone', classify)
        async with TestServer(app) as server:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            settings = DialogLLMSettings(str(server.make_url('/unused-chat')), 'model', 'key',
                                         reminder=_settings('компании', '1 декабря в 15:00', 0.03))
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
        assert requests == (
            ([{'utterance': 'да', 'phase': 'opening', 'last_question': None}] if first_speech else [])
            + [{'utterance': 'да', 'phase': 'meeting', 'last_question': spoken[1]}]
        )
    asyncio.run(exercise())


@pytest.mark.parametrize('failure', ['timeout', '429', 'bad_json', 'bad_choice', 'bad_probability', 'low_probability'])
@pytest.mark.parametrize('transfer', [False, True])
def test_jev_uncertainty_reprompts_without_llm(monkeypatch, failure, transfer):
    async def exercise():
        async def classify(request):
            if failure == 'timeout':
                await asyncio.sleep(0.1)
            if failure == '429':
                return web.Response(status=429)
            if failure == 'bad_json':
                return web.Response(text='not json', content_type='application/json')
            if failure == 'bad_choice':
                return _choice('cancel_everything')
            if failure == 'bad_probability':
                return _choice('yes', True)
            return _choice('yes', 0.79 if failure == 'low_probability' else 1)

        app = web.Application()
        app.router.add_post('/systemone', classify)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            if failure == 'timeout':
                monkeypatch.setattr(dialog, '_JEV_TIMEOUT', ClientTimeout(total=0.01))
            conversation = Conversation(DialogLLMSettings(str(server.make_url('/unused-chat')), 'model', 'key'), http)
            reminder = Reminder(_settings('Тиан', 'завтра в три'), conversation, Jev(http, 'jev-key', REMINDER_CHOICE))
            reminder.delivered(await reminder.reply(None))
            if transfer:
                reminder.state = 'confirm_transfer'
                reminder.day, reminder.time = 'послезавтра', 'в четыре'
                reminder.last_question = 'Переносим встречу: послезавтра в четыре. Всё верно?'
            reply = await reminder.reply('да')
            assert reply.asks_question and not reply.terminal
            assert reminder.result['outcome'] == 'unconfirmed'
            if transfer:
                assert reply.text == reminder.last_question
            else:
                reminder.delivered(reply)
                closing = await reminder.reply('да')
                assert closing.terminal and reminder.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())


def test_reminder_configuration_builds_greeting(tmp_path, monkeypatch):
    from sip_audio_service.config import load_settings
    monkeypatch.setenv('DIALOG_LLM_API_KEY', 'key')
    monkeypatch.delenv('TYPESAFE_API_KEY', raising=False)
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
    with pytest.raises(ValueError, match='TYPESAFE_API_KEY'):
        load_settings(config)
    monkeypatch.setenv('TYPESAFE_API_KEY', 'jev-key')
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


def test_reschedule_collects_day_and_time_then_requires_delivered_confirmation():
    async def exercise():
        class Model:
            async def classify(self, text, **context):
                return {'перенесём': 'reschedule', 'да': 'yes', 'нет': 'no',
                        'в пять': 'proposed_time', 'послезавтра': 'proposed_time',
                        'в шесть': 'proposed_time'}.get(text, 'unknown')
            async def proposed_time(self, text):
                return {'в пять': (None, 'в пять'), 'послезавтра': ('послезавтра', None),
                        'в шесть': (None, 'в шесть')}.get(text, (None, None))
        model = Model()
        reminder = Reminder(_settings('Тиан', 'завтра в три'), model, model)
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
        async with TestServer(app) as server, ClientSession() as http:
            model = Conversation(DialogLLMSettings(str(server.make_url('/chat')), 'model', 'key'), http)
            with pytest.raises(RuntimeError, match='invalid proposed time'):
                await model.proposed_time('в пять')
    asyncio.run(exercise())


def test_transfer_confirmation_uses_jev_in_context_without_llm(monkeypatch):
    async def exercise():
        question = 'Переносим встречу: завтра в 4 часа. Всё верно?'
        async def classify(request):
            body = await request.json()
            assert body['state'] == {
                'utterance': 'На 4 часа.', 'phase': 'confirm_transfer', 'last_question': question,
            }
            return _choice('yes')
        app = web.Application()
        app.router.add_post('/systemone', classify)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            reminder = Reminder(_settings('Тиан', 'завтра в три'), None, Jev(http, 'jev-key', REMINDER_CHOICE))
            reminder.started = True
            reminder.last_question = question
            reminder.state = 'confirm_transfer'
            reminder.day, reminder.time = 'завтра', 'в 4 часа'
            reply = await reminder.reply('На 4 часа.')
            assert reply.terminal and reminder.result == {
                'outcome': 'rescheduled', 'proposed_meeting': 'завтра в 4 часа',
                'simulated': True, 'closing_drained': False,
            }
    asyncio.run(exercise())


@pytest.mark.parametrize('echo_phase', ['wait', 'tail', 'spanning', 'jev', 'llm'])
def test_echo_does_not_restart_transfer_or_repeat_wait(tmp_path, monkeypatch, echo_phase):
    monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.01)
    async def exercise():
        events = asyncio.Queue()
        spoken = []
        trace = []
        requests = []
        classifications = []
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
        async def classify(request):
            body = await request.json()
            text = body['state']['utterance']
            classifications.append(text)
            if echo_phase == 'jev' and text != 'да':
                for _ in range(3):
                    await speech('Фоновая речь телевизора')
                    await asyncio.sleep(0.002)
            return _choice('yes' if text == 'да' else 'proposed_time')
        async def chat(request):
            body = await request.json()
            requests.append(body)
            assert spoken.count('Одну минуту.') == 1
            if echo_phase == 'llm':
                for _ in range(3):
                    await speech('Фоновая речь телевизора')
                    await asyncio.sleep(0.002)
            content = {'day': '8 декабря', 'time': 'в час дня'}
            return web.json_response({'choices': [{'message': {'content': json.dumps(content)}}]})
        app = web.Application()
        app.router.add_post('/chat', chat)
        app.router.add_post('/systemone', classify)
        feeders = []
        async with TestServer(app) as server:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            settings = DialogLLMSettings(str(server.make_url('/chat')), 'model', 'key',
                reminder=_settings('Тиан', 'завтра в три', 0.001))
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
        assert [body['messages'][-1]['content'] for body in requests] == ['На 8 декабря на час дня']
        assert classifications == ['На 8 декабря на час дня', 'да']
        assert not any(turn['reply_interrupted'] for turn in trace)
        assert sum(turn.get('wait_announced', False) for turn in trace) == 1
    asyncio.run(exercise())
