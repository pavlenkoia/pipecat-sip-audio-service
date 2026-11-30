"""Text-only model requests for a single telephone conversation."""

from dataclasses import dataclass, field
from typing import TypedDict, Literal

from aiohttp import ClientError, ClientSession

_SYSTEM_PROMPT = (
    "Ты голосовой собеседник в телефонном звонке. Отвечай по-русски, кратко, "
    "обычным разговорным языком, одним-двумя предложениями. Не используй Markdown."
)


@dataclass(frozen=True, slots=True)
class DialogLLMSettings:
    endpoint: str
    model: str
    api_key: str = field(repr=False)
    reasoning_effort: str | None = None


class _Message(TypedDict):
    role: Literal["system", "user", "assistant"]
    content: str


class Conversation:
    """Keep model context in memory only, scoped to one established call."""

    def __init__(self, settings: DialogLLMSettings, http: ClientSession) -> None:
        self._settings = settings
        self._http = http
        self._messages: list[_Message] = [{"role": "system", "content": _SYSTEM_PROMPT}]

    async def reply(self, text: str) -> str:
        """Return a short spoken reply or raise an error without exposing request data."""
        self._messages.append({"role": "user", "content": text})
        settings = self._settings
        payload = {"model": settings.model, "messages": self._messages}
        if settings.reasoning_effort is not None:
            payload["reasoning_effort"] = settings.reasoning_effort
        try:
            async with self._http.post(
                settings.endpoint, json=payload,
                headers={"Authorization": f"Bearer {settings.api_key}"}, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise RuntimeError(f"dialog LLM returned HTTP {response.status}")
                body = await response.json()
            reply = body["choices"][0]["message"]["content"]
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError, IndexError) as exc:
            raise RuntimeError(f"dialog LLM request failed ({type(exc).__name__})") from None
        if not isinstance(reply, str) or not (reply := reply.strip()) or len(reply.encode()) > 4096:
            raise RuntimeError("dialog LLM returned empty or oversized text")
        return reply

    def commit_reply(self, text: str) -> None:
        """Remember an assistant reply only after its local audio has drained."""
        self._messages.append({"role": "assistant", "content": text})
