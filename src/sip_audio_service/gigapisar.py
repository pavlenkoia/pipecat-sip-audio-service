"""Submit each Pipecat VAD utterance to Gigapisar without blocking RTP."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import wave
from collections import deque
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, FormData
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState

_RATE = 8_000
_PREROLL_BYTES = _RATE * 2 * 320 // 1000
logger = logging.getLogger(__name__)


class GigapisarFinals:
    """Run VAD and HTTP for a recording window, or one turn when path is None."""

    def __init__(self, url: str, path: Path | None) -> None:
        self._path = path
        self._clock = asyncio.get_running_loop().time
        self._started_at = self._clock()
        self._audio: asyncio.Queue[tuple[bytes, float] | None] = asyncio.Queue(maxsize=100)
        self._utterances: list[dict] = []
        self._error: str | None = None
        self._accepting = True
        self._task = asyncio.create_task(self._run(url))

    def _enqueue(self, item: tuple[bytes, float] | None) -> None:
        if not self._accepting or self._task.done() or self._error is not None:
            return
        try:
            self._audio.put_nowait(item)
        except asyncio.QueueFull:
            self._error = "audio queue full"
            self._task.cancel()

    def send(self, pcm: bytes) -> None:
        """Queue the same mono PCM16 bytes accepted by the recorder."""
        self._enqueue((pcm, self._clock()))

    def end_input(self) -> None:
        """Flush a pending utterance if the recording ends before VAD goes quiet."""
        self._enqueue(None)
        self._accepting = False

    async def listen(self, seconds: float) -> str | None:
        """Return one recognized turn, or None if no speech arrived before the deadline."""
        if self._path is not None:
            raise RuntimeError("listen requires a single-turn recognizer")
        timer = asyncio.get_running_loop().call_later(seconds, self.end_input)
        try:
            outcome, = await asyncio.gather(self._task, return_exceptions=True)
        finally:
            timer.cancel()
        if self._error is not None or isinstance(outcome, BaseException):
            raise RuntimeError(f"dialog STT failed: {self._error or type(outcome).__name__}")
        if not self._utterances:
            return None
        utterance = self._utterances[0]
        if utterance["error"] is not None:
            raise RuntimeError(f"dialog STT failed: {utterance['error']}")
        return utterance["text"]

    async def _run(self, url: str) -> None:
        vad = SileroVADAnalyzer(
            sample_rate=_RATE,
            params=VADParams(confidence=0.5, start_secs=0.096, stop_secs=0.64, min_volume=0),
        )
        vad.set_sample_rate(_RATE)
        preroll: deque[bytes] = deque()
        preroll_bytes = 0
        recording: bytearray | None = None
        last_voice_at = self._started_at
        try:
            async with ClientSession(timeout=ClientTimeout(total=3)) as http, asyncio.TaskGroup() as jobs:
                def submit(pcm: bytearray, boundary: str) -> None:
                    result = {
                        "boundary": boundary,
                        "speech_end_after_seconds": round(last_voice_at - self._started_at, 3),
                        "text": None,
                        "received_after_seconds": None,
                        "latency_after_speech_seconds": None,
                        "error": None,
                    }
                    self._utterances.append(result)
                    jobs.create_task(self._recognize(http, url, pcm, last_voice_at, result))

                while (item := await self._audio.get()) is not None:
                    pcm, received_at = item
                    state = await vad.analyze_audio(pcm)
                    if recording is not None:
                        recording.extend(pcm)
                        if state == VADState.SPEAKING:
                            last_voice_at = received_at
                        elif state == VADState.QUIET:
                            submit(recording, "vad")
                            recording = None
                            if self._path is None:
                                self._accepting = False
                                break
                    elif state == VADState.SPEAKING:
                        recording = bytearray().join(preroll)
                        recording.extend(pcm)
                        last_voice_at = received_at
                        preroll.clear()
                        preroll_bytes = 0
                    else:
                        preroll.append(pcm)
                        preroll_bytes += len(pcm)
                        while preroll_bytes > _PREROLL_BYTES and len(preroll) > 1:
                            preroll_bytes -= len(preroll.popleft())
                if recording is not None:
                    submit(recording, "window_end")
        except Exception as exc:
            self._error = f"finalization failed ({type(exc).__name__})"
        finally:
            await vad.cleanup()

    async def _recognize(
        self, http: ClientSession, url: str, pcm: bytearray, last_voice_at: float, result: dict
    ) -> None:
        with io.BytesIO() as buffer:
            with wave.open(buffer, "wb") as wav:
                wav.setparams((1, 2, _RATE, 0, "NONE", "not compressed"))
                wav.writeframes(pcm)
            form = FormData()
            form.add_field("file", buffer.getvalue(), filename="utterance.wav", content_type="audio/wav")
        try:
            async with http.post(url, data=form, allow_redirects=False) as response:
                if response.status != 200:
                    result["error"] = f"HTTP {response.status}"
                    return
                payload = await response.json()
                result["text"] = payload["text"].strip()
            finished_at = self._clock()
            result["received_after_seconds"] = round(finished_at - self._started_at, 3)
            result["latency_after_speech_seconds"] = round(finished_at - last_voice_at, 3)
        except asyncio.CancelledError:
            result["error"] = "interrupted"
            raise
        except Exception as exc:
            result["error"] = f"recognition failed ({type(exc).__name__})"

    async def save(self, *, interrupted: bool) -> None:
        """Keep completed replies in speech order, including when the caller hangs up."""
        if self._path is None:
            raise RuntimeError("save requires a transcript path")
        if interrupted and not self._task.done():
            self._task.cancel()
        try:
            outcome, = await asyncio.gather(self._task, return_exceptions=True)
            if isinstance(outcome, Exception) and not self._error:
                self._error = f"finalization failed ({type(outcome).__name__})"
        except asyncio.CancelledError:
            interrupted = True
            raise
        finally:
            failed = self._error or any(item["error"] not in (None, "interrupted") for item in self._utterances)
            status = "failed" if failed else "interrupted" if interrupted else "completed"
            payload = {
                "source": "gigapisar",
                "status": status,
                "error": self._error,
                "text": " ".join(item["text"] for item in self._utterances if item["text"]),
                "utterances": self._utterances,
            }
            try:
                fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
            except OSError:
                logger.exception("session_id=%s cannot save Gigapisar transcript", self._path.parent.name)
            else:
                logger.info("session_id=%s gigapisar=%s utterances=%s", self._path.parent.name,
                            status, len(self._utterances))
