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
                'оба нет': 'neither', 'вторник': 'proposed_time',
                'после трёх': 'proposed_time', 'после четырёх': 'proposed_time',
                'условия': 'conditions', 'занят': 'busy', 'ошибка': 'wrong_number',
                'отказ': 'not_interested', 'стоп': 'stop',
                'ничего': 'proposed_time'}.get(text, 'unknown')

    async def proposed_time(self, text):
        self.extractions.append(text)
        return {'вторник': ('во вторник', None), 'после трёх': (None, 'после трёх'),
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
    opening = await deliver(controller, 'да')
    assert opening.text == 'Здравствуйте! Звоню из компании „Компания“. Вам сейчас удобно говорить?'
    assert controller.result['outcome'] == 'unconfirmed'
    offer = await deliver(controller, 'да')
    assert offer.text == ('Вы откликались на вакансию инженера. Хотим пригласить вас '
                          'на собеседование. Вам удобнее в четверг в два или в пятницу в три?')


def test_slot_requires_delivered_confirmation_and_no_extraction():
    async def exercise():
        controller, model = make_interview()
        await invited(controller)
        question = await deliver(controller, 'да')
        assert question.text == 'Какой вариант вам удобнее: в четверг в два или в пятницу в три?'
        question = await deliver(controller, 'пятница')
        assert question.text == 'В пятницу, восемнадцатого декабря, в три часа дня. Всё верно?'
        closing = await controller.reply('да')
        assert closing.text == 'Отлично, договорились. Спасибо и хорошего дня!'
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
        assert closing.text == 'Спасибо. Хорошего дня!'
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
        assert conditions.text == 'Условия работы можно обсудить на собеседовании'
        assert not conditions.asks_question and controller.last_question == last
        assert (await deliver(controller, None)).text == 'Какой вариант вам удобнее: в четверг в два или в пятницу в три?'
        closing = await controller.reply(None)
        assert closing.terminal and controller.result['outcome'] == 'unconfirmed'
    asyncio.run(exercise())


@pytest.mark.parametrize('text,outcome', [('занят', 'busy'), ('ошибка', 'wrong_number'),
                                         ('отказ', 'not_interested'), ('стоп', 'stop')])
def test_terminal_intent_on_first_utterance(text, outcome):
    async def exercise():
        controller, _ = make_interview()
        reply = await controller.reply(text)
        assert reply.terminal and controller.result['outcome'] == outcome
        assert controller.result['closing_drained'] is False
    asyncio.run(exercise())


@pytest.mark.parametrize('response', [None, 'непонятно'])
def test_reprompt_does_not_repeat_greeting_or_confirmation(response):
    async def exercise():
        controller, _ = make_interview()
        await deliver(controller, 'алло')
        reprompt = await deliver(controller, response)
        assert reprompt.text == 'Вам сейчас удобно говорить?'
        assert 'Здравствуйте' not in reprompt.text
        await deliver(controller, 'да')
        await deliver(controller, 'пятница')
        reprompt = await deliver(controller, response)
        assert reprompt.text == 'Подтвердите, пожалуйста: да или нет?'
        closing = await controller.reply('да')
        assert closing.terminal
        assert controller.result['outcome'] == 'selected_slot'
    asyncio.run(exercise())


def test_proposal_confirmation_reprompt_does_not_repeat_full_question():
    async def exercise():
        controller, _ = make_interview()
        await invited(controller)
        await deliver(controller, 'оба нет')
        await deliver(controller, 'вторник')
        await deliver(controller, 'после трёх')
        assert (await deliver(controller, None)).text == 'Подтвердите, пожалуйста: да или нет?'
        closing = await controller.reply('да')
        assert closing.terminal and controller.result['proposed_time'] == 'во вторник после трёх'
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
        closing = await controller.reply('да')
        assert closing.terminal and controller.result['outcome'] == 'proposed_time'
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


@pytest.mark.parametrize('hangup', [False, True])
def test_audio_discards_speech_started_during_confirmation(tmp_path, monkeypatch, hangup):
    import json
    from types import SimpleNamespace
    from pipecat.processors.frame_processor import FrameProcessor
    from sip_audio_service import record_echo
    from sip_audio_service.dialog import DialogLLMSettings

    async def exercise():
        events = asyncio.Queue()
        spoken = []
        classified = []
        feeders = []
        closing_started = asyncio.Event()
        controller, model = make_interview()

        class Recognition:
            def __init__(self, *args, **kwargs): pass
            async def next_event(self): return await events.get()
            async def close(self): pass

        class Classifier:
            def __init__(self, *args): pass
            async def classify(self, text, **context):
                classified.append(text)
                return await model.classify(text, **context)

        class Worker:
            async def queue_frame(self, frame): pass
            async def flush_pipeline(self, **kwargs): return True

        async def synthesize(url, text):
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
            if text == controller.settings.greeting:
                feeders.append(asyncio.create_task(speech('да')))
            elif text.startswith('Вы откликались'):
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

        task = asyncio.create_task(echo._run_dialog(
            record_echo._WavRecording(tmp_path / 'input.wav', None), 1, drain, None,
            lambda *args: None))
        feeders.append(asyncio.create_task(speech('алло', 0)))
        try:
            if hangup:
                await asyncio.wait_for(closing_started.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.wait_for(task, 2)
        finally:
            for feeder in feeders:
                feeder.cancel()
            await asyncio.gather(*feeders, return_exceptions=True)
            echo.worker_task.cancel()
        result = json.loads((tmp_path / 'interview_result.json').read_text())
        assert result['outcome'] == 'selected_slot'
        assert result['closing_drained'] is not hangup
        assert classified == ['алло', 'да', 'пятница', 'да']
        assert 'Одну минуту.' not in spoken

    asyncio.run(exercise())
