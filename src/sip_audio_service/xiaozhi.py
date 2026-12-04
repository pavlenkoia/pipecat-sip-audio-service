"""Half-duplex Xiaozhi device session over the existing telephone PCM boundary."""
from __future__ import annotations

import asyncio
import ctypes as ct
import ctypes.util
import json
from collections import deque
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout
from pipecat.audio.resamplers.sinc_stream_resampler import SincStreamAudioResampler
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from websockets.asyncio.client import connect


class OpusCodec:
    """Own one mono encoder/decoder; malformed packets raise rather than play noise."""

    def __init__(self) -> None:
        name = ct.util.find_library('opus')
        if not name:
            raise RuntimeError('Xiaozhi requires system libopus')
        self.lib = ct.CDLL(name)
        self.lib.opus_encoder_create.argtypes = [ct.c_int, ct.c_int, ct.c_int, ct.POINTER(ct.c_int)]
        self.lib.opus_encoder_create.restype = ct.c_void_p
        self.lib.opus_decoder_create.argtypes = [ct.c_int, ct.c_int, ct.POINTER(ct.c_int)]
        self.lib.opus_decoder_create.restype = ct.c_void_p
        self.lib.opus_encode.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int]
        self.lib.opus_decode.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_int, ct.c_int]
        self.lib.opus_encoder_destroy.argtypes = [ct.c_void_p]
        self.lib.opus_decoder_destroy.argtypes = [ct.c_void_p]
        self.encoder = self.decoder = None
        self.encoded = ct.create_string_buffer(4000)
        self.decoded = ct.create_string_buffer(8000 * 120 // 1000 * 2)
        error = ct.c_int()
        try:
            self.encoder = self.lib.opus_encoder_create(16000, 1, 2048, ct.byref(error))
            if not self.encoder or error.value:
                raise RuntimeError('cannot create Opus encoder')
            # Opus can decode directly at the telephone rate, including its low-pass filter.
            self.decoder = self.lib.opus_decoder_create(8000, 1, ct.byref(error))
            if not self.decoder or error.value:
                raise RuntimeError('cannot create Opus decoder')
        except BaseException:
            self.close()
            raise

    def encode(self, pcm: bytes) -> bytes:
        if len(pcm) != 1920:
            raise ValueError('Opus input must contain 60 ms of mono PCM16 at 16 kHz')
        length = self.lib.opus_encode(self.encoder, pcm, 960, self.encoded, len(self.encoded))
        if length < 0:
            raise RuntimeError('Opus encoding failed')
        return self.encoded.raw[:length]

    def decode(self, packet: bytes) -> bytes:
        if not packet:
            raise ValueError('empty Opus packet')
        count = self.lib.opus_decode(self.decoder, packet, len(packet), self.decoded, 960, 0)
        if count < 0:
            raise RuntimeError('invalid cloud Opus packet')
        return self.decoded.raw[:count * 2]

    def close(self) -> None:
        if self.encoder:
            self.lib.opus_encoder_destroy(self.encoder)
            self.encoder = None
        if self.decoder:
            self.lib.opus_decoder_destroy(self.decoder)
            self.decoder = None


class XiaozhiSession:
    """One cloud channel per call; caller cancels run on hangup or global timeout.

    Audio during cloud processing/playback is deliberately discarded, not queued
    as a later utterance. Device-level cloud memory is not guaranteed to reset.
    """

    def __init__(self, credentials: Path, listen_seconds: float) -> None:
        self.credentials = credentials
        self.listen_seconds = listen_seconds
        self.audio: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
        self.overflow = False
        self.busy = True
        self.accept_after = 0.0

    def send(self, pcm: bytes) -> None:
        if self.busy or asyncio.get_running_loop().time() < self.accept_after:
            return
        try:
            self.audio.put_nowait(pcm)
        except asyncio.QueueFull:
            self.overflow = True

    async def run(self, play, drain) -> None:
        identity = json.loads((self.credentials / 'identity.json').read_text())
        headers = {'Device-Id': identity['device_id'], 'Client-Id': identity['client_id'],
                   'Activation-Version': '2', 'Serial-Number': identity['serial_number'],
                   'User-Agent': 'bread-compact-wifi/py-xiaozhi-2.2.2', 'Accept-Language': 'ru-RU'}
        payload = {'version': 2, 'language': 'ru-RU', 'mac_address': identity['device_id'],
                   'uuid': identity['client_id'], 'application': {'name': 'py-xiaozhi',
                   'version': '2.2.2', 'elf_sha256': identity['hmac_key']},
                   'board': {'type': 'bread-compact-wifi', 'name': 'py-xiaozhi',
                             'mac': identity['device_id']}, 'protocol': {'features': {'mcp': False}}}
        async with ClientSession(timeout=ClientTimeout(total=12)) as http:
            async with http.post('https://api.tenclass.net/xiaozhi/ota/', json=payload,
                                 headers=headers, allow_redirects=False) as response:
                if response.status != 200:
                    raise RuntimeError(f'Xiaozhi OTA HTTP {response.status}')
                config = await response.json()
        if config.get('activation'):
            raise RuntimeError('Xiaozhi device needs account binding')
        endpoint = config['websocket']
        if not endpoint['url'].startswith('wss://'):
            raise RuntimeError('Xiaozhi requires encrypted WebSocket')
        ws_headers = {'Device-Id': identity['device_id'], 'Client-Id': identity['client_id'],
                      'Protocol-Version': '1', 'Authorization': 'Bearer ' + endpoint['token']}
        codec = OpusCodec()
        vad = SileroVADAnalyzer(sample_rate=8000, params=VADParams(
            confidence=0.5, start_secs=0.096, stop_secs=0.64, min_volume=0.6))
        vad.set_sample_rate(8000)
        resampler = SincStreamAudioResampler()
        try:
            async with connect(endpoint['url'], additional_headers=ws_headers,
                               open_timeout=10, max_size=65536, max_queue=16) as ws:
                await ws.send(json.dumps({'type': 'hello', 'version': 1, 'transport': 'websocket',
                    'features': {'mcp': False}, 'audio_params': {'format': 'opus',
                    'sample_rate': 16000, 'channels': 1, 'frame_duration': 60}}))
                hello = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if (hello.get('type') != 'hello' or hello.get('transport') != 'websocket'
                        or hello.get('audio_params', {}).get('format') != 'opus'
                        or hello.get('audio_params', {}).get('channels') != 1):
                    raise RuntimeError('unsupported Xiaozhi handshake')
                sid = hello['session_id']

                async def control(**fields):
                    await ws.send(json.dumps({'session_id': sid, **fields}))

                async def receive():
                    async for message in ws:
                        if isinstance(message, bytes):
                            await play(codec.decode(message))
                            continue
                        event = json.loads(message)
                        if event.get('type') == 'alert' and event.get('status') == 'ERROR':
                            raise RuntimeError('Xiaozhi rejected device request')
                        if event.get('type') == 'tts' and event.get('state') == 'stop':
                            await drain()
                            while not self.audio.empty():
                                self.audio.get_nowait()
                            self.accept_after = asyncio.get_running_loop().time() + 0.4
                            self.busy = False
                    raise RuntimeError('Xiaozhi disconnected')

                async def transmit():
                    preroll = deque(maxlen=16)
                    active = False
                    pending = bytearray()
                    started = 0.0

                    async def encode(pcm):
                        pending.extend(await resampler.resample(pcm, 8000, 16000))
                        while len(pending) >= 1920:
                            await ws.send(codec.encode(bytes(pending[:1920])))
                            del pending[:1920]

                    while True:
                        pcm = await self.audio.get()
                        if self.overflow:
                            raise RuntimeError('Xiaozhi input queue overflow')
                        state = await vad.analyze_audio(pcm)
                        if not active:
                            preroll.append(pcm)
                            if state != VADState.SPEAKING:
                                continue
                            await control(type='listen', state='start', mode='manual')
                            await resampler.reset()
                            pending.clear()
                            await encode(b''.join(preroll))
                            preroll.clear()
                            active = True
                            started = asyncio.get_running_loop().time()
                        else:
                            await encode(pcm)
                        if active and (state == VADState.QUIET or
                                asyncio.get_running_loop().time() - started >= self.listen_seconds):
                            pending.extend(await resampler.flush())
                            while pending:
                                frame = bytes(pending[:1920])
                                del pending[:1920]
                                await ws.send(codec.encode(frame.ljust(1920, b'\0')))
                            self.busy = True
                            await control(type='listen', state='stop')
                            active = False
                            while not self.audio.empty():
                                self.audio.get_nowait()

                # Same supported wake event as the isolated cloud trial starts the greeting.
                await control(type='listen', state='detect', text='你好小智')
                async with asyncio.TaskGroup() as group:
                    group.create_task(receive())
                    group.create_task(transmit())
        finally:
            self.busy = True
            codec.close()
            await vad.cleanup()
