"""Bounded reminder dialogue independent of SIP and audio playback."""

from dataclasses import dataclass

from .dialog import Conversation, ReminderSettings


@dataclass(frozen=True, slots=True)
class ReminderReply:
    text: str
    terminal: bool = False
    asks_question: bool = False


class Reminder:
    """Keep the meeting decision separate from delivery of the closing audio."""

    def __init__(self, settings: ReminderSettings, conversation: Conversation) -> None:
        self.settings = settings
        self.conversation = conversation
        self.started = False
        self.question_delivered = False
        self.retries = 0
        self.result = {"outcome": "unconfirmed", "closing_drained": False}

    async def reply(self, text: str | None) -> ReminderReply:
        opening = not self.started
        self.started = True
        intent = await self.conversation.classify(text) if text else "unknown"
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
        if reply.asks_question:
            self.question_delivered = True
        if reply.terminal:
            self.result["closing_drained"] = True
        self.conversation.commit_reply(reply.text)
