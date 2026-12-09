"""Stream VAD-delimited telephone utterances to one GigaAM backend."""
from __future__ import annotations

import asyncio
import json
import os
from collections import deque
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, WSMsgType
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState


class GigaAMStream:
    """Bound input buffering; isolate recognition failure from record/echo calls."""

    def __init__(self, url: str, path: Path | None, *, continuous: bool = False,
                 stop_seconds: float = 0.64, preroll_seconds: float = 0.32) -> None:
        self._path = path
        self._clock = asyncio.get_running_loop().time
        self._started = self._clock()
        self._audio: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._accepting = True
        self._error = None
        self._utterances = []
        self._first_partial = None
        self._continuous = continuous
        self._events: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._samples = 0
        self._task = asyncio.create_task(self._run(url, stop_seconds, preroll_seconds))

    def send(self, pcm: bytes) -> None:
        if self._accepting and not self._task.done():
            try:
                self._audio.put_nowait((pcm, self._clock()))
            except asyncio.QueueFull:
                self._error = "audio queue full"
                self._task.cancel()

    def end_input(self) -> None:
        if self._accepting:
            self._accepting = False
            try:
                self._audio.put_nowait(None)
            except asyncio.QueueFull:
                self._error = "audio queue full"
                self._task.cancel()

    def finish_utterance(self) -> None:
        """Finalize a bounded listening turn without closing the continuous stream."""
        if self._accepting and not self._task.done():
            try:
                self._audio.put_nowait((b'', self._clock()))
            except asyncio.QueueFull:
                self._error = "audio queue full"
                self._task.cancel()

    async def next_event(self) -> tuple[str, dict]:
        """Return speech onset or a final utterance; propagate backend failure."""
        event = asyncio.create_task(self._events.get())
        try:
            done, _ = await asyncio.wait((event, self._task), return_when=asyncio.FIRST_COMPLETED)
            if event in done:
                return event.result()
            await self._task
            raise RuntimeError(f"dialog STT failed: {self._error or 'stream ended'}")
        finally:
            event.cancel()
            await asyncio.gather(event, return_exceptions=True)

    async def close(self) -> None:
        self._accepting = False
        if not self._task.done():
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self, url: str, stop_seconds: float, preroll_seconds: float) -> None:
        vad = SileroVADAnalyzer(sample_rate=8000, params=VADParams(
            confidence=0.5, start_secs=0.096, stop_secs=stop_seconds, min_volume=0.6))
        vad.set_sample_rate(8000)
        preroll = deque()
        size = 0
        max_preroll_bytes = int(preroll_seconds * 8000) * 2
        active = False
        last_voice = self._started
        try:
            async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=3)) as http:
                async with http.ws_connect(url, max_msg_size=65536) as ws:
                    finals: asyncio.Queue = asyncio.Queue()

                    async def receive():
                        async for message in ws:
                            if message.type != WSMsgType.TEXT:
                                raise RuntimeError('unexpected STT response')
                            payload = json.loads(message.data)
                            if 'error' in payload:
                                raise RuntimeError('backend recognition failed')
                            if not isinstance(payload.get('text'), str) or not isinstance(payload.get('is_final'), bool):
                                raise RuntimeError('invalid STT response')
                            now = self._clock()
                            if payload['is_final']:
                                finals.put_nowait((payload['text'], now))
                            elif payload['text'] and self._first_partial is None:
                                self._first_partial = round(now-self._started, 3)
                        raise RuntimeError('STT disconnected')

                    async def finish(boundary):
                        await ws.send_str('flush')
                        final = asyncio.create_task(finals.get())
                        try:
                            done, _ = await asyncio.wait((final, reader), timeout=3,
                                                         return_when=asyncio.FIRST_COMPLETED)
                            if reader in done:
                                await reader
                            if final not in done:
                                raise TimeoutError('STT final timeout')
                            text, received = final.result()
                            self._utterances.append(dict(boundary=boundary, text=text,
                                speech_end_after_seconds=round(last_voice-self._started, 3),
                                received_after_seconds=round(received-self._started, 3),
                                latency_after_speech_seconds=round(received-last_voice, 3), error=None))
                            if self._continuous:
                                self._events.put_nowait(('final', {
                                    'text': text, 'end_sample': self._samples,
                                }))
                        finally:
                            final.cancel()
                            await asyncio.gather(final, return_exceptions=True)

                    reader = asyncio.create_task(receive())
                    try:
                        while True:
                            incoming = asyncio.create_task(self._audio.get())
                            try:
                                done, _ = await asyncio.wait((incoming, reader), return_when=asyncio.FIRST_COMPLETED)
                                if reader in done:
                                    await reader
                                item = incoming.result()
                            finally:
                                incoming.cancel()
                                await asyncio.gather(incoming, return_exceptions=True)
                            if item is None:
                                if active:
                                    await finish('window_end')
                                break
                            pcm, received = item
                            if not pcm:
                                if active:
                                    await finish('window_end')
                                    active = False
                                continue
                            self._samples += len(pcm) // 2
                            state = await vad.analyze_audio(pcm)
                            if active:
                                await ws.send_bytes(pcm)
                                if state == VADState.SPEAKING:
                                    last_voice = received
                                elif state == VADState.QUIET:
                                    await finish('vad')
                                    active = False
                                    if self._path is None and not self._continuous:
                                        self._accepting = False
                                        break
                            elif state == VADState.SPEAKING:
                                if self._continuous:
                                    self._events.put_nowait(('speech', {
                                        'start_sample': self._samples - (size + len(pcm)) // 2,
                                    }))
                                await ws.send_bytes(b''.join(preroll) + pcm)
                                preroll.clear()
                                size = 0
                                active = True
                                last_voice = received
                            else:
                                preroll.append(pcm)
                                size += len(pcm)
                                while size > max_preroll_bytes:
                                    excess = size - max_preroll_bytes
                                    oldest = preroll[0]
                                    if len(oldest) <= excess:
                                        size -= len(preroll.popleft())
                                    else:
                                        preroll[0] = oldest[excess:]
                                        size -= excess
                    finally:
                        reader.cancel()
                        await asyncio.gather(reader, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = f'recognition failed ({type(exc).__name__})'
        finally:
            await vad.cleanup()

    async def save(self, *, interrupted: bool) -> None:
        if interrupted:
            await self.close()
        else:
            await asyncio.gather(self._task, return_exceptions=True)
        payload = dict(source='gigaam-v4-rnnt', status='failed' if self._error else
                       'interrupted' if interrupted else 'completed', error=self._error,
                       text=' '.join(x['text'] for x in self._utterances if x['text']),
                       first_partial_after_seconds=self._first_partial, utterances=self._utterances)
        if self._path is None:
            raise RuntimeError('save requires transcript path')
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(payload, out, ensure_ascii=False, indent=2)
            out.write('\n')
