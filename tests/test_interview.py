import asyncio

import pytest

from sip_audio_service.dialog import InterviewSettings, InterviewSlot
from sip_audio_service.interview import Interview


class Model:
    def __init__(self):
        self.classifications = []
        self.extractions = []

    async def classify(self, text, **context):
        self.classifications.append((text, context))
        return {'да': 'yes', 'нет': 'no', 'пятница': 'second_slot',
                'четверг': 'first_slot', 'вы робот': 'bot_identity',
                'не звоните больше': 'do_not_call', 'не отправлял резюме': 'wrong_number',
                'второй вариант': 'second_slot', 'в пятницу в три': 'second_slot',
                'понедельник': 'proposed_time', 'в понедельник после трёх': 'proposed_time',
                'а можно в понедельник?': 'proposed_time',
                'оба нет': 'neither', 'вторник': 'proposed_time',
                'после трёх': 'proposed_time', 'после четырёх': 'proposed_time',
                'во сколько': 'time_question', 'во сколько собеседование': 'time_question',
                'какое время собеседования': 'time_question',
                'спасибо': 'thanks', 'где офис': 'other_question', 'пошла нахер': 'stop',
                'неразборчиво': 'unclear_speech', 'повторите': 'repeat_question',
                'условия': 'conditions', 'занят': 'busy', 'ошибка': 'wrong_number',
                'отказ': 'not_interested', 'стоп': 'stop',
                'ничего': 'proposed_time'}.get(text, 'unknown')


    async def proposed_time(self, text):
        self.extractions.append(text)
        return {'вторник': ('во вторник', None), 'после трёх': (None, 'после трёх'),
                'понедельник': ('в понедельник', None),
                'а можно в понедельник?': ('в понедельник', None),
                'в понедельник после трёх': ('в понедельник', 'после трёх'),
                'после четырёх': (None, 'после четырёх'), 'ничего': (None, None)}[text]


def make_interview():
    model = Model()
    settings = InterviewSettings('Компания', 'инженера', (
        InterviewSlot('в четверг в два', 'В четверг, семнадцатого декабря, в два часа дня'),
        InterviewSlot('в пятницу в три', 'В пятницу, восемнадцатого декабря, в три часа дня'),
    ), 'key')
    return Interview(settings, model, model), model


async def deliver(controller, text):
    reply = await controller.reply(text)
    controller.delivered(reply)
    return reply


async def invited(controller):
    offer = await deliver(controller, 'да')
    assert offer.text == ('Здравствуйте! Вы отправляли резюме в компанию «Компания» на вакансию инженера. '
                          'Хотим пригласить вас на собеседование. Вам удобно в четверг в два или в пятницу в три?')
    assert controller.result['outcome'] == 'unconfirmed'


@pytest.mark.parametrize('response', ['пятница', 'второй вариант', 'в пятницу в три'])
def test_jev_selected_variant_is_confirmed_and_spoken(response):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        original = controller.last_question
        for _ in range(4):
            reply = await deliver(controller, 'невнятно')
            assert not reply.terminal and reply.text == 'Подскажите, какой вариант времени вам удобнее?'
            assert controller.last_question == original
        reply = await deliver(controller, response)
        assert reply.text == 'В пятницу, восемнадцатого декабря, в три часа дня. Всё верно?'
        assert model.classifications[-1][1]['last_question'] == original
        assert not model.extractions
        closing = await controller.reply('да')
        assert 'в пятницу, восемнадцатого декабря, в три часа дня' in closing.text
        assert controller.result['outcome'] == 'selected_slot'

    asyncio.run(exercise())


@pytest.mark.parametrize('response', ['а можно в понедельник?', 'в понедельник после трёх'])
def test_jev_counterproposal_extracts_and_repeats_time(response):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        question = await deliver(controller, response)
        if response == 'а можно в понедельник?':
            assert question.text == 'А во сколько?'
            question = await deliver(controller, 'после трёх')
        assert question.text == 'В понедельник, после трёх. Всё верно?'
        closing = await controller.reply('да')
        assert closing.text == 'Хорошо, согласуем это время с руководителем и перезвоним вам. Спасибо, хорошего дня!'
        assert controller.result['proposed_time'] == 'в понедельник после трёх'
        assert model.extractions

    asyncio.run(exercise())


@pytest.mark.parametrize('question', ['во сколько', 'во сколько собеседование', 'какое время собеседования'])
def test_question_about_interview_time_gets_actual_options(question):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'условия')
        for _ in range(2):
            reply = await deliver(controller, question)
            assert reply.text == 'Предлагаем в четверг в два или в пятницу в три. Какой вариант вам удобнее?'
            assert controller.state == 'offer'
            assert controller.result['outcome'] == 'unconfirmed'
        assert not model.extractions
        assert (await deliver(controller, 'пятница')).text.startswith('В пятницу')
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'selected_slot'

    asyncio.run(exercise())


def test_time_question_before_offer_provides_offered_options():
    async def exercise():
        controller, _ = make_interview()
        await deliver(controller, 'алло')
        reply = await deliver(controller, 'во сколько')
        assert 'в четверг в два или в пятницу в три' in reply.text
        assert controller.state == 'offer'

    asyncio.run(exercise())


def test_time_question_during_confirmation_uses_current_slot_or_proposal():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'пятница')
        reply = await deliver(controller, 'во сколько')
        assert reply.text == 'В пятницу, восемнадцатого декабря, в три часа дня. Вам подходит?'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'selected_slot'

        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        reply = await deliver(controller, 'во сколько')
        assert reply.text == 'Во вторник, после трёх. Вам подходит?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'

    asyncio.run(exercise())


def test_time_question_while_collecting_returns_to_offered_options():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'вторник')
        reply = await deliver(controller, 'во сколько')
        assert reply.text == 'Предлагаем в четверг в два или в пятницу в три. Какой вариант вам удобнее?'
        assert controller.state == 'offer'
        await deliver(controller, 'пятница')
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'selected_slot'

    asyncio.run(exercise())



def test_thanks_and_unsupported_question_do_not_claim_speech_was_unheard():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        last_question = controller.last_question
        assert (await deliver(controller, 'спасибо')).text == 'Пожалуйста. Подскажите, какой вариант времени вам удобнее?'
        assert (await deliver(controller, 'где офис')).text == (
            'Извините, я не могу ответить на этот вопрос. Это можно уточнить на собеседовании. '
            'Подскажите, какой вариант времени вам удобнее?')
        assert controller.last_question == last_question
        closing = await controller.reply('пошла нахер')
        assert closing.terminal
        assert controller.result['outcome'] == 'stop'

    asyncio.run(exercise())

def test_only_jev_can_decide_speech_is_unintelligible():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        count = len(model.classifications)
        assert (await deliver(controller, None)).text == 'Подскажите, какой вариант времени вам удобнее?'
        assert len(model.classifications) == count
        assert (await deliver(controller, 'невнятно')).text == 'Подскажите, какой вариант времени вам удобнее?'
        assert (await deliver(controller, 'неразборчиво')).text == 'Извините, не расслышала. Повторите, пожалуйста.'
        assert model.classifications[-1][0] == 'неразборчиво'
        repeated = await deliver(controller, 'повторите')
        assert repeated.text == 'Предлагаем в четверг в два или в пятницу в три. Какой вариант вам удобнее?'

    asyncio.run(exercise())




def test_jev_http_error_guides_without_claiming_speech_was_unheard(monkeypatch):
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer
    from sip_audio_service import dialog
    from sip_audio_service.interview import INTERVIEW_CHOICE

    async def exercise():
        async def reject(request):
            return web.Response(status=429)

        app = web.Application()
        app.router.add_post('/systemone', reject)
        controller, model = make_interview()
        await invited(controller)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            controller.jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            reply = await controller.reply('какой-то ответ')
        assert reply.text == 'Подскажите, какой вариант времени вам удобнее?'
        assert controller.diagnostic['jev']['status'] == 'http_error'
        assert controller.diagnostic['jev']['http_status'] == 429
        assert not model.extractions

    asyncio.run(exercise())


def test_slot_requires_delivered_confirmation_and_no_extraction():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        question = await deliver(controller, 'да')
        assert question.text == 'Подскажите, какой вариант времени вам удобнее?'
        question = await deliver(controller, 'пятница')
        assert question.text == 'В пятницу, восемнадцатого декабря, в три часа дня. Всё верно?'
        closing = await controller.reply('да')
        assert closing.text == 'Отлично, договорились: в пятницу, восемнадцатого декабря, в три часа дня. Спасибо и хорошего дня!'
        assert controller.result == {'outcome': 'selected_slot', 'slot': 'В пятницу, восемнадцатого декабря, в три часа дня',
                                     'proposed_time': None, 'closing_drained': False}
        assert not model.extractions
        controller.delivered(closing)
        assert controller.result['closing_drained'] is True
    asyncio.run(exercise())


def test_proposal_partial_correction_and_confirmation():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        assert (await deliver(controller, 'оба нет')).text == 'А когда вам было бы удобно?'
        assert (await deliver(controller, 'вторник')).text == 'А во сколько?'
        assert (await deliver(controller, 'после трёх')).text == 'Во вторник, после трёх. Всё верно?'
        corrected = await controller.reply('после четырёх')
        assert corrected.text == 'Во вторник, после четырёх. Всё верно?'
        assert controller.result['outcome'] == 'unconfirmed'
        controller.delivered(corrected)
        closing = await controller.reply('да')
        assert 'согласуем это время с руководителем и перезвоним вам' in closing.text
        assert controller.result['proposed_time'] == 'во вторник после четырёх'
        assert controller.result['outcome'] == 'proposed_time'
        assert model.extractions == ['вторник', 'после трёх', 'после четырёх']
    asyncio.run(exercise())


def test_conditions_pause_then_bounded_uncertainty():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        last = controller.last_question
        conditions = await deliver(controller, 'условия')
        assert conditions.text == ('Все подробности о работе, оплате и условиях вам расскажут на собеседовании. '
                                   'Подскажите, какой вариант времени вам удобнее?')
        assert conditions.asks_question and controller.last_question == last
        for _ in range(5):
            reply = await deliver(controller, None)
            assert not reply.terminal and reply.text == 'Подскажите, какой вариант времени вам удобнее?'
            assert controller.result['outcome'] == 'unconfirmed'
        await deliver(controller, 'пятница')
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'selected_slot'
    asyncio.run(exercise())


@pytest.mark.parametrize('text,outcome,closing', [
    ('занят', 'busy', 'Понимаю, не буду отвлекать. Хорошего дня!'),
    ('не отправлял резюме', 'wrong_number', 'Извините, ошиблись номером. До свидания.'),
    ('отказ', 'not_interested', 'Спасибо, что ответили. До свидания.'),
    ('стоп', 'stop', 'Спасибо, что ответили. До свидания.'),
    ('не звоните больше', 'do_not_call', 'Хорошо, извините за беспокойство. До свидания.'),
])
def test_terminal_intent_on_first_utterance(text, outcome, closing):
    async def exercise():
        controller, _ = make_interview()
        reply = await controller.reply(text)
        assert reply.terminal and controller.result['outcome'] == outcome
        assert reply.text == closing
        assert controller.result['closing_drained'] is False
    asyncio.run(exercise())


@pytest.mark.parametrize('response', [None, 'непонятно'])
def test_reprompt_does_not_repeat_greeting_or_confirmation(response):
    async def exercise():
        controller, _ = make_interview()
        await deliver(controller, 'алло')
        reprompt = await deliver(controller, response)
        assert reprompt.text == 'Подскажите, какой вариант времени вам удобнее?'
        assert 'Здравствуйте' not in reprompt.text
        await deliver(controller, 'пятница')
        reprompt = await deliver(controller, response)
        assert reprompt.text == 'Подтвердите, пожалуйста, вам подходит это время?'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'selected_slot'
    asyncio.run(exercise())


def test_proposal_confirmation_reprompt_does_not_repeat_full_question():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'оба нет')
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, None)).text == 'Подтвердите, пожалуйста, вам подходит это время?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'
    asyncio.run(exercise())


def test_no_confirmation_before_question_drains():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        question = await controller.reply('пятница')
        premature = await controller.reply('да')
        assert not premature.terminal and controller.result['outcome'] == 'unconfirmed'
        controller.delivered(question)
        # The undelivered reprompt cannot confirm either.
        assert controller.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())


def test_null_extraction_is_uncertainty_and_no_resets_proposal():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'оба нет')
        await deliver(controller, 'ничего')
        assert controller.result['outcome'] == 'unconfirmed'
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, 'нет')).text == 'А когда вам было бы удобно?'
        assert (await deliver(controller, 'после четырёх')).text == 'В какой день вам удобно?'
        assert model.extractions == ['ничего', 'вторник', 'после трёх', 'после четырёх']
    asyncio.run(exercise())


def test_counterproposal_from_slot_confirmation_and_extraction_failure():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'пятница')
        assert (await deliver(controller, 'вторник')).text == 'А во сколько?'
        assert (await deliver(controller, 'после трёх')).text == 'Во вторник, после трёх. Всё верно?'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'proposed_time'
        assert controller.result['slot'] is None

        controller, model = make_interview()
        await invited(controller)
        async def fail(text):
            raise RuntimeError('extraction failed')
        model.proposed_time = fail
        with pytest.raises(RuntimeError, match='extraction failed'):
            await controller.reply('вторник')
        assert controller.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())

def test_identity_and_repeat_keep_the_pending_question():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        identity = await deliver(controller, 'вы робот')
        assert identity.text == ('Да, я голосовой помощник компании „Компания“. '
                                 'Звоню по поводу приглашения на собеседование.')
        assert not identity.terminal
        await deliver(controller, 'понедельник')
        assert (await deliver(controller, 'повторите')).text == 'А во сколько?'
        assert (await deliver(controller, 'после трёх')).text == 'В понедельник, после трёх. Всё верно?'
    asyncio.run(exercise())


@pytest.mark.parametrize('text,answer', [
    ('условия', 'Все подробности о работе, оплате и условиях вам расскажут на собеседовании.'),
    ('где офис', 'Извините, я не могу ответить на этот вопрос. Это можно уточнить на собеседовании.'),
    ('во сколько', 'В четверг, семнадцатого декабря, в два часа дня.'),
])
def test_confirmed_thursday_is_not_reopened(text, answer):
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'четверг')
        closing = await deliver(controller, 'да')
        assert closing.text == ('Отлично, договорились: в четверг, семнадцатого декабря, '
                                'в два часа дня. Спасибо и хорошего дня!')
        reply = await deliver(controller, text)
        assert reply.text == answer and reply.terminal and not reply.asks_question
        assert controller.result['outcome'] == 'selected_slot'
    asyncio.run(exercise())


def test_numeric_counterproposal_is_spoken_without_changing_result():
    from sip_audio_service.spoken_numbers import for_speech

    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'оба нет')

        async def extract(text):
            return ('во вторник', 'после 3')

        model.proposed_time = extract
        question = await deliver(controller, 'вторник')
        assert 'после трёх' in for_speech(question.text)
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после 3'

    asyncio.run(exercise())


@pytest.mark.parametrize('hangup', [False, True])
@pytest.mark.parametrize('slow', [False, True])
def test_audio_discards_speech_started_during_confirmation(tmp_path, monkeypatch, hangup, slow):
    import json
    from dataclasses import replace
    from types import SimpleNamespace
    from pipecat.processors.frame_processor import FrameProcessor
    from sip_audio_service import record_echo
    from sip_audio_service.dialog import DialogLLMSettings

    async def exercise():
        events = asyncio.Queue()
        spoken = []
        classified = []
        feeders = []
        trace = []
        classification_started = None
        notice_at = None
        closing_started = asyncio.Event()
        controller, model = make_interview()
        controller.settings = replace(controller.settings, slots=(
            controller.settings.slots[0],
            InterviewSlot('в пятницу в 3', 'В пятницу, 5 декабря, в 15:30'),
        ))

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                nonlocal classification_started
                classified.append(text)
                if slow and text == 'пятница':
                    classification_started = asyncio.get_running_loop().time()
                    await asyncio.sleep(2.1)
                return await model.classify(text, **context)

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def synthesize(url, text):
            nonlocal notice_at
            if text == 'Одну минуту, пожалуйста.':
                notice_at = asyncio.get_running_loop().time()
            spoken.append(text)
            return b'\1\0' * 160

        async def speech(text, delay=0.02):
            await asyncio.sleep(delay)
            await events.put(('speech', {'start_sample': 0}))
            await events.put(('final', {'end_sample': 160, 'text': text}))

        monkeypatch.setattr(record_echo, 'GigaAMStream', Recognition)
        monkeypatch.setattr(record_echo, 'Jev', Classifier)
        monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
        monkeypatch.setattr(record_echo, '_REMINDER_ECHO_TAIL_SECONDS', 0.005)
        settings = DialogLLMSettings('http://unused', 'model', 'key', interview=controller.settings)
        echo = record_echo.RecordEcho(SimpleNamespace(input=FrameProcessor, output=FrameProcessor),
                                     'ws://unused', ('http://unused', controller.settings.greeting), settings)
        echo.worker = Worker()
        echo.worker_task = asyncio.get_running_loop().create_future()

        async def drain():
            text = spoken[-1]
            if text.startswith('Здравствуйте! Вы отправляли резюме'):
                feeders.append(asyncio.create_task(speech('пятница')))
            elif text.startswith('В пятницу'):
                await events.put(('speech', {'start_sample': 0}))
                async def finish_and_answer():
                    await asyncio.sleep(0.02)
                    await events.put(('final', {'end_sample': 160, 'text': 'раннее да'}))
                    await speech('да')
                feeders.append(asyncio.create_task(finish_and_answer()))
                await asyncio.sleep(0)
            elif text.startswith('Отлично'):
                closing_started.set()
                if hangup:
                    await asyncio.Future()
                feeders.append(asyncio.create_task(speech('спасибо')))

        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, trace,
            lambda *args: None))
        feeders.append(asyncio.create_task(speech('алло', 0)))
        try:
            if hangup:
                await asyncio.wait_for(closing_started.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.wait_for(task, 5)
        finally:
            for feeder in feeders:
                feeder.cancel()
            await asyncio.gather(*feeders, return_exceptions=True)
            echo.worker_task.cancel()
        result = json.loads((tmp_path / 'interview_result.json').read_text())
        assert result['outcome'] == 'selected_slot'
        assert result['closing_drained'] is not hangup
        assert result['slot'] == 'В пятницу, 5 декабря, в 15:30'
        assert any('пятого декабря, в пятнадцать часов тридцать минут' in text for text in spoken)
        assert classified == (['алло', 'пятница', 'да'] if hangup else ['алло', 'пятница', 'да', 'спасибо'])
        assert ('Пожалуйста. Хорошего дня!' in spoken) is not hangup
        selection = next(turn for turn in trace if turn.get('recognized_text') == 'пятница')
        assert selection['interview']['phase'] == 'offer'
        assert selection['interview']['intent'] == 'second_slot'
        assert 'в пятницу в 3' in selection['interview']['last_question']
        assert 'Одну минуту.' not in spoken
        assert spoken.count('Одну минуту, пожалуйста.') == (1 if slow else 0)
        assert selection.get('wait_announced', False) is slow
        if slow:
            assert notice_at - classification_started >= 1.9

    asyncio.run(exercise())
