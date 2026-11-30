"""Private single-stream GigaAM-v4 service; PCM16 mono 8 kHz WebSocket."""
import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gigaam
import numpy as np
import soxr
import torch
from aiohttp import web, WSMsgType


class Recognizer:
    def __init__(self):
        torch.set_num_threads(4)
        torch.set_num_interop_threads(1)
        if not torch.cuda.is_available():
            raise RuntimeError('CUDA required')
        self.model = gigaam.load_model('v4_rnnt', device='cuda', streaming=True,
            future_context_ms=640, download_root=str(Path(__file__).parent / 'models'))
        self.model.transcribe_partial(torch.zeros(16000))
        self.model.flush()
        self.reset()

    def reset(self):
        self.model.reset_state()
        self.resampler = soxr.ResampleStream(8000, 16000, 1, dtype='float32', quality='HQ')
        self.text = ''
        self.samples = 0

    def process(self, pcm=None):
        final = pcm is None
        samples = np.empty(0, dtype=np.float32) if final else np.frombuffer(pcm, dtype='<i2').astype(np.float32)/32768
        self.samples += len(samples)
        if self.samples > 8000*120:
            raise ValueError('utterance exceeds 120 seconds')
        audio = self.resampler.resample_chunk(samples, last=final)
        if len(audio):
            self.text += self.model.transcribe_partial(torch.from_numpy(audio))['e2e'].text
        if final:
            self.text += self.model.flush()['e2e'].text
        result = dict(text=self.text, is_final=final)
        if final:
            self.reset()
        return result


async def main():
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='gigaam')
    loop = asyncio.get_running_loop()
    recognizer = await loop.run_in_executor(executor, Recognizer)
    busy = False

    async def health(request):
        return web.json_response(dict(status='ok', model='v4_rnnt', context_ms=640, device='cuda', busy=busy))

    async def stream(request):
        nonlocal busy
        if busy:
            raise web.HTTPServiceUnavailable(text='recognizer busy')
        busy = True
        ws = web.WebSocketResponse(max_msg_size=65536, heartbeat=15)
        try:
            await ws.prepare(request)
            await loop.run_in_executor(executor, recognizer.reset)
            async for message in ws:
                if message.type == WSMsgType.BINARY and len(message.data) % 2 == 0:
                    result = await loop.run_in_executor(executor, recognizer.process, message.data)
                elif message.type == WSMsgType.TEXT and message.data == 'flush':
                    result = await loop.run_in_executor(executor, recognizer.process)
                else:
                    raise ValueError('expected PCM16 or flush')
                await ws.send_json(result)
        except Exception:
            if ws.prepared and not ws.closed:
                await ws.send_json(dict(error='recognition failed'))
                await ws.close(code=1011)
        finally:
            # FIFO worker barrier: a cancelled request cannot expose its unfinished model state.
            await asyncio.shield(loop.run_in_executor(executor, recognizer.reset))
            busy = False
        return ws

    app = web.Application()
    app.router.add_get('/health', health)
    app.router.add_get('/stream', stream)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 18740).start()
    print('GigaAM-v4 ready on 127.0.0.1:18740', flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        executor.shutdown(wait=True)


if __name__ == '__main__':
    os.umask(0o077)
    asyncio.run(main())
