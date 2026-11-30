"""Stream one call's recording window to sherpa-onnx over WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from array import array
from pathlib import Path

from websockets.asyncio.client import connect

logger = logging.getLogger(__name__)


class ToneStream:
    """Keep STT off the audio hot path and persist only final text segments."""

    def __init__(self, url: str, path: Path, record_seconds: float) -> None:
        self._path = path
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=100)
        self._started_at = asyncio.get_running_loop().time()
        self._first_partial: float | None = None
        self._segments: list[dict[str, str | float]] = []
        self._error: str | None = None
        self._task = asyncio.create_task(self._run(url, record_seconds + 4))

    def _enqueue(self, pcm: bytes | None) -> None:
        if self._task.done() or self._error is not None:
            return
        try:
            self._queue.put_nowait(pcm)
        except asyncio.QueueFull:
            self._error = "audio queue full"
            self._task.cancel()

    def send(self, pcm: bytes) -> None:
        """Queue signed 16-bit little-endian mono audio, without blocking SIP."""
        self._enqueue(pcm)

    def end_input(self) -> None:
        """Flush pending audio, then tell the recognizer that input ended."""
        self._enqueue(None)

    async def _run(self, url: str, timeout: float) -> None:
        try:
            async with asyncio.timeout(timeout), connect(
                url, open_timeout=2, close_timeout=0.5, proxy=None
            ) as socket:
                async def send_audio() -> None:
                    while (pcm := await self._queue.get()) is not None:
                        samples = array("h")
                        samples.frombytes(pcm)
                        if sys.byteorder != "little":
                            samples.byteswap()
                        wire = array("f", (sample / 32768 for sample in samples))
                        if sys.byteorder != "little":
                            wire.byteswap()
                        await socket.send(wire.tobytes())
                    await socket.send("Done")

                async def receive_text() -> None:
                    loop = asyncio.get_running_loop()
                    while (message := await socket.recv()) != "Done!":
                        result = json.loads(message)
                        text = result["text"].strip()
                        if not text:
                            continue
                        elapsed = round(loop.time() - self._started_at, 3)
                        if result["is_final"]:
                            self._segments.append({"text": text, "received_after_seconds": elapsed})
                        elif self._first_partial is None:
                            self._first_partial = elapsed

                async with asyncio.TaskGroup() as group:
                    group.create_task(send_audio())
                    group.create_task(receive_text())
        except Exception as exc:
            self._error = f"recognition failed ({type(exc).__name__})"

    async def save(self, *, interrupted: bool) -> None:
        """Join or cancel the stream and save finals already received, even on failure."""
        if interrupted and not self._task.done():
            self._task.cancel()
        try:
            await asyncio.gather(self._task, return_exceptions=True)
        except asyncio.CancelledError:
            interrupted = True
            raise
        finally:
            status = "failed" if self._error else "interrupted" if interrupted else "completed"
            payload = {
                "status": status,
                "error": self._error,
                "first_partial_after_seconds": self._first_partial,
                "segments": self._segments,
            }
            try:
                fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
            except OSError:
                logger.exception("session_id=%s cannot save T-one transcript", self._path.parent.name)
            else:
                logger.info("session_id=%s stt=%s segments=%s", self._path.parent.name,
                            status, len(self._segments))
