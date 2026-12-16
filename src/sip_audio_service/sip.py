"""Direct, unregistered SIP calls through Pipecat's public transport API."""

from __future__ import annotations

import asyncio
import logging

from pipecat.transports.sip.connection import SIPConnection
from pipecat.transports.sip.transport import SIPParams, SIPTransport

from .call import run_call
from .config import Settings
from .record_echo import RecordEcho

logger = logging.getLogger(__name__)


async def _wait_for_establishment(connection, closed, shutdown, timeout: float) -> bool:
    established = asyncio.create_task(connection.wait_established(timeout=timeout))
    stop = asyncio.create_task(shutdown.wait())
    try:
        done, _ = await asyncio.wait(
            (established, closed, stop), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if stop in done or closed in done:
            return False
        if established not in done:
            raise TimeoutError("SIP establishment timed out")
        await established
        return True
    finally:
        for task in (established, stop):
            if not task.done():
                task.cancel()
        await asyncio.gather(established, stop, return_exceptions=True)


async def _reject_calls(connection: SIPConnection, shutdown: asyncio.Event) -> None:
    @connection.event_handler("incoming")
    async def on_incoming(_connection, _data):
        await connection.reject()

    await connection.connect()
    try:
        logger.info("SIP listener started in reject-only mode")
        await shutdown.wait()
    finally:
        await connection.disconnect()


async def serve(settings: Settings, shutdown: asyncio.Event) -> None:
    """Reject or answer incoming calls according to the listener's configuration."""
    connection = SIPConnection(
        user=settings.sip_user, domain=settings.sip_host, reg_interval=0,
        transport="udp", net_interface=settings.sip_net_interface,
        max_concurrent_calls=1, audio_codecs=("PCMA/8000/1", "PCMU/8000/1"),
    )
    if settings.reject_incoming:
        await _reject_calls(connection, shutdown)
        return

    transport = SIPTransport(connection, SIPParams(
        audio_in_enabled=True, audio_out_enabled=True,
        audio_in_sample_rate=8000, audio_out_sample_rate=8000,
        video_in_enabled=False, video_out_enabled=False, auto_answer=False,
    ))
    scenario = RecordEcho(
        transport, settings.gigaam_url, settings.silero_prompt,
        dialog_llm=settings.dialog_llm,
        xiaozhi_credentials=settings.xiaozhi_credentials,
    )
    incoming: asyncio.Queue = asyncio.Queue()
    closed_calls: dict[str, asyncio.Future] = {}

    @connection.event_handler("incoming")
    async def on_incoming(_connection, data):
        session_id = data["sessionId"]
        closed = asyncio.get_running_loop().create_future()
        closed_calls[session_id] = closed
        await incoming.put((data, closed))

    @connection.event_handler("call_closed")
    async def on_closed(_connection, data):
        closed = closed_calls.get(data.get("sessionId"))
        if closed is not None and not closed.done():
            closed.set_result(data)

    await connection.connect()
    try:
        await scenario.start()
        logger.info("SIP listener started (direct UDP, registration disabled)")
        while not shutdown.is_set():
            receive = asyncio.create_task(incoming.get())
            stop = asyncio.create_task(shutdown.wait())
            try:
                done, _ = await asyncio.wait(
                    (receive, stop, scenario.worker_task), return_when=asyncio.FIRST_COMPLETED
                )
                if scenario.worker_task in done:
                    await scenario.worker_task
                    raise RuntimeError("Pipecat pipeline stopped unexpectedly")
                if stop in done:
                    break
                data, closed = receive.result()
            finally:
                for waiter in (receive, stop):
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(receive, stop, return_exceptions=True)
            try:
                if closed.done():
                    continue
                await connection.answer()
                if await _wait_for_establishment(connection, closed, shutdown, settings.call_timeout_seconds):
                    await run_call(connection, transport, data, settings, closed, shutdown, scenario.run)
            except Exception:
                logger.exception("SIP call failed before or during scenario")
                if connection.has_active_call:
                    try:
                        await connection.hangup()
                    except Exception:
                        logger.exception("Unable to end SIP call")
            finally:
                closed_calls.pop(data["sessionId"], None)
    finally:
        try:
            await scenario.close()
        finally:
            await connection.disconnect()
