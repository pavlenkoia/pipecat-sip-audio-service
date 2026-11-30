"""Bounded reminder dialogue independent of SIP and audio playback."""

from dataclasses import dataclass
import re

from .dialog import Conversation, ReminderSettings


def _same_time_reply(text: str, proposed: str) -> bool:
    numbers = {'один': '1', 'два': '2', 'три': '3', 'четыре': '4', 'пять': '5',
               'шесть': '6', 'семь': '7', 'восемь': '8', 'девять': '9', 'десять': '10',
               'одиннадцать': '11', 'двенадцать': '12'}

    def tokens(value: str) -> list[str]:
        words = re.sub(r'[^\w\s:]', ' ', value.casefold()).split()
        if words and words[0] in ('на', 'в'):
            words = words[1:]
        return [numbers.get(word, word) for word in words]

    actual, expected = tokens(text), tokens(proposed)
    return '?' not in text and bool(actual) and actual == expected


@dataclass(frozen=True, slots=True)
class ReminderReply:
    text: str
    terminal: bool = False
    asks_question: bool = False
    next_state: str | None = None


class Reminder:
    """Keep the meeting decision separate from delivery of the closing audio."""

    def __init__(self, settings: ReminderSettings, conversation: Conversation) -> None:
        self.settings = settings
        self.conversation = conversation
        self.started = False
        self.question_delivered = False
        self.retries = 0
        self.state = 'meeting'
        self.day = None
        self.time = None
        self.transfer_retries = 0
        self.result = {"outcome": "unconfirmed", "closing_drained": False}

    async def reply(self, text: str | None) -> ReminderReply:
        opening = not self.started
        self.started = True
        repeated_time = (self.state == 'confirm_transfer' and self.time is not None
                         and _same_time_reply(text or '', self.time))
        intent = 'yes' if repeated_time else (
            await self.conversation.classify(text) if text else 'unknown')
        if intent in ("stop", "wrong_number"):
            self.result.update(outcome=intent, closing_drained=False)
            return ReminderReply(
                "Извините за беспокойство. Всего доброго!", terminal=True)
        if opening:
            return ReminderReply(self.settings.greeting.removeprefix('Здравствуйте! '), asks_question=True)
        if not self.question_delivered:
            return ReminderReply(
                f"Напоминаю о встрече {self.settings.meeting}. Всё в силе?",
                asks_question=True)
        if self.state != 'meeting' or intent == 'reschedule':
            return await self._reschedule(text or '', intent)
        if intent in ("yes", "no"):
            self.result.update(outcome="confirmed" if intent == "yes" else "declined",
                               closing_drained=False)
            return ReminderReply(
                "Спасибо за подтверждение. До встречи, хорошего дня!" if intent == "yes"
                else "Поняла, спасибо, что сообщили. Всего доброго!", terminal=True)
        self.result.update(outcome="unconfirmed", closing_drained=False)
        if self.retries >= 1:
            return ReminderReply(
                "Не удалось получить однозначное подтверждение. Всего доброго!", terminal=True)
        self.retries += 1
        if intent == "time":
            return ReminderReply(
                f"Встреча {self.settings.meeting}. Всё в силе?",
                asks_question=True)
        return ReminderReply(
            "Подскажите, встреча остаётся в силе?",
            asks_question=True)

    def delivered(self, reply: ReminderReply) -> None:
        if reply.next_state is not None:
            self.state = reply.next_state
        if reply.asks_question:
            self.question_delivered = True
        if reply.terminal:
            self.result["closing_drained"] = True
        self.conversation.commit_reply(reply.text)

    async def _reschedule(self, text: str, intent: str) -> ReminderReply:
        if self.state == 'confirm_transfer' and intent == 'yes':
            self.result.update(outcome='rescheduled', closing_drained=False,
                               proposed_meeting=f'{self.day} {self.time}', simulated=True)
            return ReminderReply(
                f'В тестовом режиме встреча перенесена: {self.day} {self.time}. '
                'Спасибо, всего доброго!', terminal=True)
        self.transfer_retries += 1
        self.result.update(outcome='unconfirmed', closing_drained=False)
        self.result.pop('proposed_meeting', None)
        self.result.pop('simulated', None)
        if self.transfer_retries > 4:
            return ReminderReply('Не удалось подтвердить новый срок. Перенос не выполнен. Всего доброго!', terminal=True)
        if self.state == 'confirm_transfer' and intent == 'no':
            self.day = self.time = None
            return ReminderReply('На какой день и время перенести встречу?', next_state='collect_transfer')
        self.state = 'collect_transfer'
        day, time = await self.conversation.proposed_time(text) if text else (None, None)
        if ((day is not None and day != self.day)
                or (time is not None and time != self.time)):
            self.transfer_retries = 0
        if day is not None:
            self.day = day
        if time is not None:
            self.time = time
        if self.day and self.time:
            return ReminderReply(
                f'Переносим встречу: {self.day} {self.time}. Всё верно?',
                next_state='confirm_transfer')
        question = ('На какой день перенести встречу?' if self.time else
                    'На какое время перенести встречу?' if self.day else
                    'На какой день и время перенести встречу?')
        return ReminderReply(question, next_state='collect_transfer')
