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
        return {'да': 'yes', 'нет': 'no', 'подходит': 'yes',
                'четверг': 'yes', 'вы робот': 'bot_identity',
                'не звоните больше': 'do_not_call', 'не отправлял резюме': 'wrong_number',
                'понедельник': 'proposed_time', 'в понедельник после трёх': 'proposed_time',
                'а можно в понедельник?': 'proposed_time',
                'другой день': 'proposed_time', 'вторник': 'proposed_time',
                'В пятницу.': 'proposed_time',
                'после трёх': 'proposed_time', 'после четырёх': 'proposed_time',
                '6 часов.': 'proposed_time', 'В 6 часов.': 'proposed_time',
                'на следующей неделе': 'proposed_time', 'на этой неделе': 'proposed_time',
                'понедельник или среда после трёх': 'proposed_time',
                'не понедельник, другой день': 'proposed_time',
                'во сколько': 'time_question', 'во сколько собеседование': 'time_question',
                'какое время собеседования': 'time_question',
                'куда?': 'location_question', 'где собеседование?': 'location_question',
                'где и во сколько?': 'location_time_question',
                'спасибо': 'thanks', 'где офис': 'other_question', 'пошла нахер': 'stop',
                'неразборчиво': 'unclear_speech', 'повторите': 'repeat_question',
                'условия': 'conditions', 'занят': 'busy', 'ошибка': 'wrong_number',
                'отказ': 'not_interested', 'стоп': 'stop',
                'ничего': 'proposed_time'}.get(text, 'unknown')

    async def interview_location_intro(self, text):
        return 'Собеседование состоится по адресу: '


    async def interview_time(self, text, *, question):
        self.extractions.append(text)
        day, time = {'вторник': ('во вторник', None), 'после трёх': (None, 'после трёх'),
                     'В пятницу.': ('в пятницу', None),
                     'понедельник': ('в понедельник', None),
                     'а можно в понедельник?': ('в понедельник', None),
                     'в понедельник после трёх': ('в понедельник', 'после трёх'),
                     'другой день': (False, None),
                     '6 часов.': (None, 'в 6 часов'), 'В 6 часов.': (None, 'в 6 часов'),
                     'после четырёх': (None, 'после четырёх'), 'ничего': (None, None),
                     'на следующей неделе': (None, None), 'на этой неделе': (None, None),
                     'понедельник или среда после трёх': (False, 'после трёх'),
                     'не понедельник, другой день': (False, None)}[text]
        period = {'на следующей неделе': 'на следующей неделе',
                  'на этой неделе': 'на этой неделе'}.get(text)
        return {'period': period, 'day': day, 'time': time}


def make_interview():
    model = Model()
    settings = InterviewSettings('Компания', 'инженера',
                                 InterviewSlot('в четверг в два', 'В четверг, семнадцатого декабря, в два часа дня'),
                                 'key')
    return Interview(settings, model, model), model


async def deliver(controller, text):
    reply = await controller.reply(text)
    controller.delivered(reply)
    return reply

def test_recruiter_repeated_questions_across_other_questions():
    async def exercise():
        controller, model = make_interview()
        intents = {'условия': 'conditions', 'вакансия': 'conditions', 'работа': 'conditions',
                   'номер': 'other_question', 'контакт': 'other_question'}
        async def classify(text, **kwargs):
            return intents.get(text, 'unknown')
        async def compare(text, questions):
            return {'номер': 'different', 'вакансия': 'q0', 'контакт': 'q1', 'работа': 'q0'}[text]
        model.classify = classify
        controller.question_classifier = compare
        for question in ('условия', 'номер', 'вакансия', 'контакт'):
            reply = await deliver(controller, question)
            assert not reply.terminal
        reply = await controller.reply('работа')
        assert reply.terminal
        assert controller.result['outcome'] == 'repeated_dialogue'
    asyncio.run(exercise())


def test_recruiter_intermediary_before_greeting():
    async def exercise():
        controller, model = make_interview()
        async def classify(text, **kwargs):
            return 'intermediary'
        model.classify = classify
        reply = await controller.reply('Абонент не может ответить, я его помощник')
        assert reply.terminal and reply.text == 'Спасибо за ответ. До свидания.'
        assert controller.result['outcome'] == 'intermediary'
    asyncio.run(exercise())

@pytest.mark.parametrize('uncertain', [
    'Когда освободятся, с вами свяжутся и уточнят информацию. Есть ещё какое-то сообщение для абонента?',
    'неразборчиво',
    None,
    '',
])
def test_recruiter_stops_after_three_uncertain_turns(uncertain):
    async def exercise():
        controller, _ = make_interview()
        controller.question_classifier = lambda text, questions: None
        await deliver(controller, 'алло')
        assert (await deliver(controller, 'другой день')).text == 'А когда вам было бы удобно?'
        prefix = 'Извините, не расслышала. ' if uncertain in ('', 'неразборчиво') else ''
        assert (await deliver(controller, uncertain)).text == prefix + 'Подскажите, какой день вам подходит?'
        assert (await deliver(controller, uncertain)).text == prefix + 'Назовите, пожалуйста, только день.'
        reply = await controller.reply(uncertain)
        assert reply.terminal
        assert reply.text == 'Не удалось согласовать время. Спасибо за разговор. До свидания.'
        assert controller.result['outcome'] == 'unconfirmed'
        assert controller.result['slot'] is None
    asyncio.run(exercise())


def test_recruiter_uncertainty_resets_after_clear_answer():
    async def exercise():
        controller, _ = make_interview()
        controller.question_classifier = lambda text, questions: None
        await deliver(controller, 'алло')
        await deliver(controller, 'непонятно')
        await deliver(controller, 'непонятно')
        await deliver(controller, 'другой день')
        await deliver(controller, 'непонятно')
        await deliver(controller, 'непонятно')
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'proposed_time'
    asyncio.run(exercise())


def test_recruiter_recovers_day_and_time_after_bad_recognition():
    async def exercise():
        controller, model = make_interview()
        controller.question_classifier = lambda text, questions: None
        await invited(controller)
        await deliver(controller, 'нет')
        assert (await deliver(controller, 'Нет, ничего.')).text == 'Подскажите, какой день вам подходит?'
        assert (await deliver(controller, 'Лицо.')).text == 'Назовите, пожалуйста, только день.'
        assert (await deliver(controller, 'В пятницу.')).text == 'А во сколько?'
        assert (await deliver(controller, '')).text == 'Извините, не расслышала. Во сколько вам удобно?'
        assert (await deliver(controller, None)).text == 'Назовите, пожалуйста, только время.'
        assert (await deliver(controller, 'В 6 часов.')).text == 'В пятницу, в 6 часов. Всё верно?'
        assert controller.result['outcome'] == 'unconfirmed'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'proposed_time'
        assert controller.result['proposed_time'] == 'в пятницу в 6 часов'
        assert model.extractions == ['В пятницу.', 'В 6 часов.']
    asyncio.run(exercise())

def test_recruiter_does_not_count_before_question_is_delivered():
    async def exercise():
        controller, _ = make_interview()
        controller.question_classifier = lambda text, questions: None
        await controller.reply('алло')
        for _ in range(4):
            reply = await controller.reply('непонятно')
            assert not reply.terminal
        assert controller.uncertain_turns == 0
    asyncio.run(exercise())


@pytest.mark.parametrize(('choice', 'probability', 'status', 'expected'), [
    ('intermediary', .8, 200, 'intermediary'),
    ('intermediary', .79, 200, 'unconfirmed'),
    ('intermediary', .99, 401, 'unconfirmed'),
    ('bot_identity', .99, 200, 'unconfirmed'),
    ('unknown', .99, 200, 'unconfirmed'),
])
def test_recruiter_intermediary_requires_confident_jev(monkeypatch, choice, probability, status, expected):
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer
    from sip_audio_service import dialog
    from sip_audio_service.interview import RECRUITER_CHOICE, INTERVIEW_CHOICE

    async def exercise():
        async def classify(request):
            if status != 200:
                return web.Response(status=status)
            return web.json_response({'answers': {'intent': {
                'type': 'choice', 'choice': choice, 'probabilities': {choice: probability},
            }}})
        app = web.Application()
        app.router.add_post('/jev', classify)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/jev')))
            controller, _ = make_interview()
            controller.jev = dialog.Jev(http, 'key', RECRUITER_CHOICE)
            reply = await controller.reply('Абонент не отвечает, передать ему трубку?')
            assert controller.result['outcome'] == expected
            assert reply.terminal == (expected == 'intermediary')
        assert 'intermediary' not in INTERVIEW_CHOICE.criteria
    asyncio.run(exercise())


def test_question_history_resets_only_on_progress():
    async def exercise():
        controller, model = make_interview()
        async def compare(text, questions):
            return 'unknown'
        controller.question_classifier = compare
        await invited(controller)
        await deliver(controller, 'условия')
        await deliver(controller, 'условия')
        assert controller.questions == [('условия', 1)]
        await deliver(controller, 'нет')
        assert controller.questions == []
        await deliver(controller, 'условия')
        await deliver(controller, 'вторник')
        assert controller.questions == []
        await deliver(controller, 'условия')
        await deliver(controller, 'после трёх')
        assert controller.questions == []
    asyncio.run(exercise())


def test_recruiter_does_not_overwrite_agreement():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'да')
        before = dict(controller.result)
        async def classify(text, **kwargs):
            return 'intermediary'
        model.classify = classify
        await controller.reply('передам трубку')
        assert controller.result == before
    asyncio.run(exercise())

def test_question_comparison_uses_confidence_and_specific_representatives(monkeypatch):
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer
    from sip_audio_service import dialog
    from sip_audio_service.interview import question_choice

    async def exercise():
        result = {'choice': 'q0', 'probability': .79}
        async def classify(request):
            payload = await request.json()
            criteria = payload['questions']['intent']['criteria']
            assert criteria['q0'] == 'Какая оплата?'
            assert criteria['q1'] == 'Какой график?'
            return web.json_response({'answers': {'intent': {'type': 'choice',
                'choice': result['choice'], 'probabilities': {result['choice']: result['probability']}}}})
        app = web.Application()
        app.router.add_post('/jev', classify)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/jev')))
            model = dialog.Jev(http, 'key', question_choice([('Какая оплата?', 1), ('Какой график?', 1)]))
            assert await model.classify('Расскажите о зарплате', phase='comparison', last_question=None) == 'unknown'
            result['probability'] = .8
            assert await model.classify('Расскажите о зарплате', phase='comparison', last_question=None) == 'q0'
            result.update(choice='q1', probability=.9)
            assert await model.classify('В какое время работать?', phase='comparison', last_question=None) == 'q1'
    asyncio.run(exercise())


def test_question_history_is_bounded_and_unknown_does_not_add():
    async def exercise():
        controller, model = make_interview()
        async def classify(text, **kwargs):
            return 'conditions'
        async def compare(text, questions):
            return 'unknown' if text == 'непонятно' else 'different'
        model.classify = classify
        controller.question_classifier = compare
        for index in range(25):
            await deliver(controller, f'вопрос {index}')
        assert len(controller.questions) == 20
        await deliver(controller, 'непонятно')
        assert len(controller.questions) == 20
        assert controller.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())


async def invited(controller):
    offer = await deliver(controller, 'да')
    assert offer.text == ('Здравствуйте! Вы отправляли резюме в компанию «Компания» на вакансию инженера. '
                          'Хотим пригласить вас на собеседование. Вам удобно прийти в четверг в два?')
    assert controller.result['outcome'] == 'unconfirmed'


@pytest.mark.parametrize('question', ['куда?', 'где собеседование?', 'где и во сколько?'])
@pytest.mark.parametrize('state', ['offer', 'collect_time', 'confirm_proposal', 'settled'])
def test_location_questions_preserve_interview_context(question, state):
    from dataclasses import replace

    async def exercise():
        controller, _ = make_interview()
        controller.settings = replace(controller.settings, interview_location='улица Мира, дом 99/2')
        await invited(controller)
        if state in ('collect_time', 'confirm_proposal'):
            await deliver(controller, 'нет')
            await deliver(controller, 'вторник')
            if state == 'confirm_proposal':
                await deliver(controller, 'после трёх')
        elif state == 'settled':
            await deliver(controller, 'да')
        before = (controller.state, controller.period, controller.day, controller.time, dict(controller.result))
        reply = await controller.reply(question)
        assert 'улица Мира, дом 99/2' in reply.text
        if question == 'где и во сколько?':
            assert ('во вторник' if state in ('collect_time', 'confirm_proposal') else 'четверг') in reply.text.lower()
        assert (controller.state, controller.period, controller.day, controller.time, controller.result) == before
        assert reply.terminal == (state == 'settled')

    asyncio.run(exercise())


@pytest.mark.parametrize(('response', 'expected'), [
    ('Встреча пройдёт по адресу:', 'Встреча пройдёт по адресу: '),
    ('Адрес: 99', 'Собеседование состоится по адресу: '),
    ('Адрес:\nулица', 'Собеседование состоится по адресу: '),
    ('Адрес офиса:', 'Собеседование состоится по адресу: '),
    (RuntimeError('offline'), 'Собеседование состоится по адресу: '),
    (TimeoutError(), 'Собеседование состоится по адресу: '),
])
def test_location_intro_validation_and_fallback(monkeypatch, response, expected):
    from sip_audio_service.dialog import Conversation, DialogLLMSettings

    async def fake_reply(self, text):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(Conversation, 'reply', fake_reply)
    conversation = Conversation(DialogLLMSettings('http://unused', 'model', 'key'), None)
    assert asyncio.run(conversation.interview_location_intro('Где?')) == expected


def test_location_call_acceptance_has_agreed_closing():
    from dataclasses import replace

    async def exercise():
        controller, _ = make_interview()
        controller.settings = replace(controller.settings, interview_location='улица Мира, дом 99б')
        await invited(controller)
        reply = await controller.reply('да')
        assert reply.text == (
            'Отлично, договорились! Я вас записала. Дата и время собеседования: '
            'В четверг, семнадцатого декабря, в два часа дня. Адрес: улица Мира, дом 99б. '
            'Более подробную информацию я отправлю вам СМС-сообщением. Спасибо, до свидания!')
        assert controller.result['outcome'] == 'selected_slot'
        assert reply.next_state == 'settled'

    asyncio.run(exercise())


def test_mcp_friday_closing_names_date_without_case_error():
    from dataclasses import replace

    async def exercise():
        controller, _ = make_interview()
        controller.settings = replace(
            controller.settings,
            slot=InterviewSlot('в пятницу', 'пятница, одиннадцатого декабря, в четырнадцать часов'),
            interview_location='улица Мира, дом 99б',
        )
        controller.state = 'offer'
        reply = await controller.reply('да')
        assert 'Дата и время собеседования: пятница, одиннадцатого декабря, в четырнадцать часов.' in reply.text
        assert reply.text.endswith('Спасибо, до свидания!')
        assert controller.result['outcome'] == 'selected_slot'

    asyncio.run(exercise())


@pytest.mark.parametrize('response', ['да', 'подходит', 'четверг'])
def test_jev_accepts_single_offered_time_immediately(response):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        original = controller.last_question
        for _ in range(4):
            reply = await deliver(controller, 'невнятно')
            assert not reply.terminal and reply.text == 'Вам удобно прийти в четверг в два?'
            assert controller.last_question == original
        reply = await deliver(controller, response)
        assert reply.text == ('Отлично, договорились: в четверг, семнадцатого декабря, '
                              'в два часа дня. Спасибо и хорошего дня!')
        assert model.classifications[-1][1]['last_question'] == original
        assert not model.extractions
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
def test_question_about_interview_time_names_the_offered_time(question):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'условия')
        for _ in range(2):
            reply = await deliver(controller, question)
            assert reply.text == 'Вам удобно прийти в четверг в два?'
            assert controller.state == 'offer'
            assert controller.result['outcome'] == 'unconfirmed'
        assert not model.extractions
        assert (await deliver(controller, 'да')).text.startswith('Отлично, договорились:')
        assert controller.result['outcome'] == 'selected_slot'

    asyncio.run(exercise())


def test_time_question_after_greeting_names_the_offered_time():
    async def exercise():
        controller, _ = make_interview()
        await deliver(controller, 'алло')
        reply = await deliver(controller, 'во сколько')
        assert reply.text == 'Вам удобно прийти в четверг в два?'
        assert controller.state == 'offer'

    asyncio.run(exercise())


def test_time_question_during_proposal_confirmation():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        reply = await deliver(controller, 'во сколько')
        assert reply.text == 'Во вторник, после трёх. Вам подходит?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'

    asyncio.run(exercise())


def test_time_question_while_collecting_keeps_the_suggested_day():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'вторник')
        reply = await deliver(controller, 'во сколько')
        assert reply.text == 'Мы предлагали в четверг в два. Подскажите, во сколько вам удобно?'
        assert (await deliver(controller, 'после трёх')).text == 'Во вторник, после трёх. Всё верно?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'

    asyncio.run(exercise())



def test_thanks_and_unsupported_question_do_not_claim_speech_was_unheard():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        last_question = controller.last_question
        assert (await deliver(controller, 'спасибо')).text == 'Пожалуйста. Вам удобно прийти в четверг в два?'
        assert (await deliver(controller, 'где офис')).text == (
            'Извините, я не могу ответить на этот вопрос. Это можно уточнить на собеседовании. '
            'Вам удобно прийти в четверг в два?')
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
        assert (await deliver(controller, None)).text == 'Вам удобно прийти в четверг в два?'
        assert len(model.classifications) == count
        assert (await deliver(controller, 'невнятно')).text == 'Вам удобно прийти в четверг в два?'
        assert (await deliver(controller, 'неразборчиво')).text == 'Извините, не расслышала. Повторите, пожалуйста.'
        assert model.classifications[-1][0] == 'неразборчиво'
        repeated = await deliver(controller, 'повторите')
        assert repeated.text == 'Вам удобно прийти в четверг в два?'

    asyncio.run(exercise())


@pytest.mark.parametrize('text', ['', '   '])
def test_empty_recognized_speech_requests_repeat_without_losing_time(text):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'нет')
        await deliver(controller, 'вторник')
        before = len(model.classifications)
        assert (await deliver(controller, text)).text == 'Извините, не расслышала. Повторите, пожалуйста.'
        assert len(model.classifications) == before
        assert controller.day == 'во вторник'
        assert (await deliver(controller, 'после трёх')).text == 'Во вторник, после трёх. Всё верно?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'
    asyncio.run(exercise())


@pytest.mark.parametrize('text,intent,probability,answer', [
    ('Угу.', 'yes', 0.75, 'Вам удобно прийти в четверг в два?'),
    ('Мне так неудобно.', 'no', 0.65, 'А когда вам было бы удобно?'),
    ('Сейчас неудобно говорить.', 'busy', 0.78, 'Вам удобно прийти в четверг в два?'),
])
def test_jev_accepts_tentative_answers_without_recording_agreement(
        monkeypatch, text, intent, probability, answer):
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer
    from sip_audio_service import dialog
    from sip_audio_service.interview import INTERVIEW_CHOICE

    async def exercise():
        async def classify(request):
            payload = await request.json()
            assert payload['state']['utterance'] == text
            return web.json_response({'answers': {'intent': {
                'type': 'choice', 'choice': intent, 'probabilities': {intent: probability},
            }}})

        controller, model = make_interview()
        await invited(controller)
        app = web.Application()
        app.router.add_post('/systemone', classify)
        async with TestServer(app) as server, ClientSession() as http:
            monkeypatch.setattr(dialog, '_JEV_ENDPOINT', str(server.make_url('/systemone')))
            controller.jev = dialog.Jev(http, 'key', INTERVIEW_CHOICE)
            reply = await deliver(controller, text)
        assert reply.text == answer and not reply.terminal
        assert controller.result['outcome'] == 'unconfirmed'
        assert not model.extractions

    asyncio.run(exercise())


@pytest.mark.parametrize('text', ['6 часов.', 'В 6 часов.'])
def test_time_after_day_requires_confirmation_before_recording(text):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'нет')
        assert (await deliver(controller, 'вторник')).text == 'А во сколько?'
        reply = await deliver(controller, text)
        assert reply.text == 'Во вторник, в 6 часов. Всё верно?'
        assert controller.result['outcome'] == 'unconfirmed'
        assert controller.result['proposed_time'] is None
        assert model.extractions[-1] == text
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'proposed_time'
        assert controller.result['proposed_time'] == 'во вторник в 6 часов'
    asyncio.run(exercise())


@pytest.mark.parametrize('hour', range(24))
@pytest.mark.parametrize('prefix', ['', 'в '])
def test_every_hour_is_preserved_until_explicit_confirmation(hour, prefix):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'нет')
        await deliver(controller, 'вторник')
        text = f'{prefix}{hour} часов'
        original_classify = model.classify

        async def classify(utterance, **context):
            return 'proposed_time' if utterance == text else await original_classify(utterance, **context)

        async def extract(utterance, *, question):
            assert question == 'А во сколько?'
            return {'period': None, 'day': None, 'time': utterance}

        model.classify = classify
        model.interview_time = extract
        reply = await deliver(controller, text)
        assert reply.text == f'Во вторник, {text}. Всё верно?'
        assert controller.result['outcome'] == 'unconfirmed'
        assert controller.result['proposed_time'] is None
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == f'во вторник {text}'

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
        assert reply.text == 'Вам удобно прийти в четверг в два?'
        assert controller.diagnostic['jev']['status'] == 'http_error'
        assert controller.diagnostic['jev']['http_status'] == 429
        assert not model.extractions

    asyncio.run(exercise())


def test_slot_requires_delivered_offer_and_no_extraction():
    async def exercise():
        controller, model = make_interview()
        question = await controller.reply('да')
        assert controller.result['outcome'] == 'unconfirmed'
        controller.delivered(question)
        closing = await controller.reply('да')
        assert closing.text == 'Отлично, договорились: в четверг, семнадцатого декабря, в два часа дня. Спасибо и хорошего дня!'
        assert controller.result == {'outcome': 'selected_slot', 'slot': 'В четверг, семнадцатого декабря, в два часа дня',
                                     'proposed_time': None, 'closing_drained': False}
        assert not model.extractions
        controller.delivered(closing)
        assert controller.result['closing_drained'] is True
    asyncio.run(exercise())


def test_proposal_partial_correction_and_confirmation():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        assert (await deliver(controller, 'нет')).text == 'А когда вам было бы удобно?'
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


def test_period_survives_day_and_time_until_confirmed():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        assert (await deliver(controller, 'на следующей неделе')).text == 'В какой день вам удобно?'
        assert (await deliver(controller, 'понедельник')).text == 'А во сколько?'
        assert (await deliver(controller, 'после трёх')).text == (
            'На следующей неделе, в понедельник, после трёх. Всё верно?')
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'на следующей неделе в понедельник после трёх'
    asyncio.run(exercise())


@pytest.mark.parametrize('correction', ['понедельник или среда после трёх', 'не понедельник, другой день'])
def test_ambiguous_correction_clears_old_day_and_requires_new_confirmation(correction):
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'на следующей неделе')
        await deliver(controller, 'понедельник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, correction)).text == 'В какой день вам удобно?'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'unconfirmed'
        assert (await deliver(controller, 'вторник')).text == (
            'На следующей неделе, во вторник, после трёх. Всё верно?')
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'на следующей неделе во вторник после трёх'
    asyncio.run(exercise())


def test_changed_period_clears_old_day_but_keeps_time():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'на следующей неделе')
        await deliver(controller, 'понедельник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, 'на этой неделе')).text == 'В какой день вам удобно?'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'unconfirmed'
        assert (await deliver(controller, 'вторник')).text == (
            'На этой неделе, во вторник, после трёх. Всё верно?')
    asyncio.run(exercise())


def test_other_question_repeats_proposal_confirmation():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        reply = await deliver(controller, 'где офис')
        assert reply.text.endswith('Во вторник, после трёх. Вам подходит?')
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'proposed_time'
    asyncio.run(exercise())


def test_conditions_pause_then_bounded_uncertainty():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        last = controller.last_question
        conditions = await deliver(controller, 'условия')
        assert conditions.text == ('Все подробности о работе, оплате и условиях вам расскажут на собеседовании. '
                                   'Вам удобно прийти в четверг в два?')
        assert conditions.asks_question and controller.last_question == last
        for _ in range(5):
            reply = await deliver(controller, None)
            assert not reply.terminal and reply.text == 'Вам удобно прийти в четверг в два?'
            assert controller.result['outcome'] == 'unconfirmed'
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
def test_reprompt_names_time_without_repeating_greeting(response):
    async def exercise():
        controller, _ = make_interview()
        await deliver(controller, 'алло')
        reprompt = await deliver(controller, response)
        assert reprompt.text == 'Вам удобно прийти в четверг в два?'
        assert 'Здравствуйте' not in reprompt.text
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'selected_slot'
    asyncio.run(exercise())


def test_proposal_confirmation_reprompt_names_proposed_time():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'нет')
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, None)).text == 'Во вторник, после трёх. Вам подходит?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'
    asyncio.run(exercise())


def test_no_confirmation_before_question_drains():
    async def exercise():
        controller, _ = make_interview()
        question = await controller.reply('алло')
        premature = await controller.reply('да')
        assert not premature.terminal and controller.result['outcome'] == 'unconfirmed'
        controller.delivered(question)
        # The undelivered reprompt cannot confirm either.
        assert controller.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())


def test_other_day_without_a_date_enters_collection():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        assert (await deliver(controller, 'другой день')).text == 'А когда вам было бы удобно?'
        assert (await deliver(controller, None)).text == 'А когда вам было бы удобно?'
        assert (await deliver(controller, 'вторник')).text == 'А во сколько?'
        assert (await deliver(controller, 'после трёх')).text == 'Во вторник, после трёх. Всё верно?'
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после трёх'
        assert model.extractions == ['другой день', 'вторник', 'после трёх']
    asyncio.run(exercise())


def test_null_extraction_is_uncertainty_and_no_resets_proposal():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'нет')
        await deliver(controller, 'ничего')
        assert controller.result['outcome'] == 'unconfirmed'
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, 'нет')).text == 'А когда вам было бы удобно?'
        assert (await deliver(controller, 'после четырёх')).text == 'В какой день вам удобно?'
        assert model.extractions == ['ничего', 'вторник', 'после трёх', 'после четырёх']
    asyncio.run(exercise())


@pytest.mark.parametrize('period', [None, False])
def test_unusable_counterproposal_asks_for_day_without_inventing_a_period(period):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        assert (await deliver(controller, 'нет')).text == 'А когда вам было бы удобно?'

        async def extract(text, *, question):
            return {'period': period, 'day': None, 'time': None}

        model.interview_time = extract
        assert (await deliver(controller, 'ничего')).text == 'В какой день вам удобно?'
        assert controller.period is None
        assert (await deliver(controller, None)).text == 'Подскажите, в какой день вам удобно?'
        assert controller.result['outcome'] == 'unconfirmed'

    asyncio.run(exercise())


def test_counterproposal_from_offer_and_extraction_failure():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        assert (await deliver(controller, 'вторник')).text == 'А во сколько?'
        assert (await deliver(controller, 'после трёх')).text == 'Во вторник, после трёх. Всё верно?'
        await deliver(controller, 'да')
        assert controller.result['outcome'] == 'proposed_time'
        assert controller.result['slot'] is None

        controller, model = make_interview()
        await invited(controller)
        async def fail(text, *, question):
            raise RuntimeError('extraction failed')
        model.interview_time = fail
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
        closing = await deliver(controller, 'четверг')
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
        await deliver(controller, 'нет')

        async def extract(text, *, question):
            return {'period': None, 'day': 'во вторник', 'time': 'после 3'}

        model.interview_time = extract
        question = await deliver(controller, 'вторник')
        assert 'после трёх' in for_speech(question.text)
        await deliver(controller, 'да')
        assert controller.result['proposed_time'] == 'во вторник после 3'

    asyncio.run(exercise())


def test_counterproposal_with_timezone_requires_time_again():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        await deliver(controller, 'нет')

        async def extract(text, *, question):
            return {'period': None, 'day': 'во вторник', 'time': 'в три по челябинскому времени'}

        model.interview_time = extract
        question = await deliver(controller, 'вторник')
        assert question.text == 'А во сколько?'
        assert controller.result['outcome'] == 'unconfirmed'

    asyncio.run(exercise())


@pytest.mark.parametrize('hangup', [False, True])
@pytest.mark.parametrize('slow', [False, True])
@pytest.mark.parametrize('prepared', [False, True])
def test_audio_discards_speech_started_during_confirmation(tmp_path, monkeypatch, hangup, slow, prepared):
    import json
    from dataclasses import replace
    from types import SimpleNamespace
    from pipecat.processors.frame_processor import FrameProcessor
    from sip_audio_service import record_echo
    from sip_audio_service.dialog import DialogLLMSettings

    async def exercise():
        events = asyncio.Queue()
        spoken = []
        synthesized = []
        classified = []
        feeders = []
        trace = []
        classification_started = None
        notice_at = None
        closing_started = asyncio.Event()
        controller, model = make_interview()
        if prepared:
            greeting_path = tmp_path / 'greeting.pcm'
            greeting_path.write_bytes(b'\x02\x00' * 160)
            monkeypatch.setenv('SIP_PREPARED_GREETING_PCM', str(greeting_path))
        controller.settings = replace(
            controller.settings, slot=InterviewSlot('в пятницу в 3', 'В пятницу, 5 декабря, в 15:30'))

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                nonlocal classification_started
                classified.append(text)
                if slow and text == 'подходит':
                    classification_started = asyncio.get_running_loop().time()
                    await asyncio.sleep(2.1)
                return await model.classify(text, **context)

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def synthesize(url, text):
            nonlocal notice_at
            synthesized.append(text)
            if text == 'Одну минуту.':
                notice_at = asyncio.get_running_loop().time()
            spoken.append(text)
            return b'\1\0' * 160
        async def queue_pcm(worker, worker_task, pcm):
            if pcm == b'\x02\x00' * 160:
                spoken.append(controller.settings.greeting)
            return False

        monkeypatch.setattr(record_echo, '_queue_pcm', queue_pcm)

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
                feeders.append(asyncio.create_task(speech('подходит')))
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
        if prepared:
            assert spoken.count(controller.settings.greeting) == 1
            assert record_echo.for_speech(controller.settings.greeting) not in synthesized
        assert classified == (['алло', 'подходит'] if hangup else ['алло', 'подходит', 'спасибо'])
        assert ('Пожалуйста. Хорошего дня!' in spoken) is not hangup
        selection = next(turn for turn in trace if turn.get('recognized_text') == 'подходит')
        assert selection['interview']['phase'] == 'offer'
        assert selection['interview']['intent'] == 'yes'
        assert 'в пятницу в 3' in selection['interview']['last_question']
        assert spoken.count('Одну минуту.') == (1 if slow else 0)
        assert selection.get('wait_announced', False) is slow
        if slow:
            assert notice_at - classification_started >= 1.9

    asyncio.run(exercise())


@pytest.mark.parametrize('extracted', [
    {'period': None, 'day': '2026-12-10T10:00:00+05:00', 'time': 'в десять'},
    {'period': '2026', 'day': '12', 'time': '10'},
])
def test_technical_counterproposal_is_not_spoken_or_confirmed(extracted):
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        async def extract(text, *, question):
            return extracted
        model.interview_time = extract
        reply = await deliver(controller, 'в понедельник после трёх')
        assert reply.text in ('В какой день вам удобно?', 'А когда вам было бы удобно?')
        assert controller.state == 'collect_time'
        assert controller.result['outcome'] == 'unconfirmed'
        assert controller.result['proposed_time'] is None
    asyncio.run(exercise())
