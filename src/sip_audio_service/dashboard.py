"""Read-only HTTP dashboard for recruiter calls."""

import argparse
import asyncio
import hashlib
import hmac
import secrets
import time
import json
import sqlite3
from datetime import datetime
import stat
import wave
import os
from pathlib import Path

from aiohttp import web


SESSION_SECONDS = 31536000
LOGIN = '''<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Вход — SIP Audio</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;
background:#f3f6fa;color:#172438;font:14px/1.5 system-ui,-apple-system,sans-serif}
main{width:min(420px,calc(100% - 32px));background:white;border:1px solid #e5ebf1;
border-radius:18px;padding:38px;box-shadow:0 12px 40px #233a5b0d}
.mark{width:42px;height:42px;border-radius:13px;background:#e9edff;color:#3459d5;
display:grid;place-items:center;font-size:22px}.brand{font-weight:750;margin-top:16px}
h1{font-size:27px;letter-spacing:-.04em;margin:26px 0 6px}p{color:#69788d;margin:0 0 25px}
label{display:block;font-weight:650;margin-bottom:8px}input{width:100%;padding:12px;
border:1px solid #d9e1ec;border-radius:9px;font:inherit}input:focus{outline:3px solid #dce4ff;border-color:#3459d5}
button{margin-top:16px;width:100%;border:0;border-radius:9px;background:#3459d5;color:white;
padding:12px;font:600 14px system-ui;cursor:pointer}button:hover{background:#2948b6}
.error{color:#b83c4d;background:#fff0f0;border-radius:8px;padding:10px;margin-bottom:16px}
</style></head><body><main><div class="mark" aria-hidden="true">◒</div><div class="brand">SIP Audio</div>
<h1>Добро пожаловать</h1><p>Введите пароль, чтобы открыть историю звонков.</p>
<!--ERROR--><form method="post" action="/login"><label for="password">Пароль</label>
<input id="password" type="password" name="password" autocomplete="current-password" required autofocus>
<button>Войти</button></form></main></body></html>'''


def _signature(password, payload):
    return hmac.new(password.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _valid_cookie(password, cookie):
    try:
        expiry, nonce, signature = cookie.split('.')
        payload = f'{expiry}.{nonce}'
        return int(expiry) > time.time() and hmac.compare_digest(signature, _signature(password, payload))
    except (ValueError, AttributeError, TypeError):
        return False


@web.middleware
async def authentication(request, handler):
    if request.path == '/login':
        return await handler(request)
    if not _valid_cookie(request.app['password'], request.cookies.get('dashboard_session', '')):
        if request.path.startswith('/api/'):
            raise web.HTTPUnauthorized(text='Требуется вход')
        raise web.HTTPFound('/login')
    return await handler(request)


async def login_form(request):
    return web.Response(text=LOGIN.replace('<!--ERROR-->', ''), content_type='text/html')


async def login(request):
    data = await request.post()
    if not hmac.compare_digest(data.get('password', '').encode(), request.app['password'].encode()):
        return web.Response(text=LOGIN.replace('<!--ERROR-->', '<p class="error" role="alert">Неверный пароль</p>'), content_type='text/html', status=401)
    payload = f'{int(time.time()) + SESSION_SECONDS}.{secrets.token_hex(16)}'
    response = web.HTTPFound('/')
    response.set_cookie('dashboard_session', f'{payload}.{_signature(request.app["password"], payload)}',
                        max_age=SESSION_SECONDS, httponly=True, samesite='Lax', path='/')
    return response

async def logout(request):
    response = web.HTTPFound('/login')
    response.del_cookie('dashboard_session', path='/')
    return response


def _query(database, sql, params):
    uri = database.absolute().as_uri() + '?mode=ro'
    try:
        with sqlite3.connect(uri, uri=True) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise web.HTTPServiceUnavailable(text='База данных недоступна') from exc


def _record(row):
    result = dict(row)
    result['request'] = json.loads(result['request'])
    result['dialogue'] = json.loads(result['dialogue'])
    result['created_local'] = datetime.fromtimestamp(result['created']).strftime('%d.%m.%Y %H:%M:%S')
    value = result['request'].get('interview_time')
    if value and result['request'].get('time_format') == 'iso8601-v1':
        try:
            result['request']['interview_time'] = datetime.fromisoformat(value).astimezone().strftime('%d.%m.%Y %H:%M')
        except ValueError:
            pass
    result.pop('artifact', None)
    return result


async def calls(request):
    page_text = request.query.get('page', '1')
    if not page_text.isascii() or not page_text.isdecimal() or len(page_text) > 9 or int(page_text) < 1:
        raise web.HTTPBadRequest(text='Неверный номер страницы')
    page = int(page_text)
    rows = _query(request.app['database'], 'SELECT * FROM calls ORDER BY seq DESC LIMIT 51 OFFSET ?', ((page - 1) * 50,))
    return web.json_response({'calls': [_record(row) for row in rows[:50]], 'has_next': len(rows) > 50})


async def call_events(request):
    uri = request.app['database'].absolute().as_uri() + '?mode=ro'
    try:
        db = sqlite3.connect(uri, uri=True)
        try:
            version = db.execute('PRAGMA data_version').fetchone()[0]
        except sqlite3.Error:
            db.close()
            raise
    except sqlite3.Error as exc:
        raise web.HTTPServiceUnavailable(text='База данных недоступна') from exc

    try:
        response = web.StreamResponse(headers={
            'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        })
        await response.prepare(request)
        await response.write(b': connected\n\n')
        keepalive = time.monotonic() + 15
        while True:
            await asyncio.sleep(1)
            current = db.execute('PRAGMA data_version').fetchone()[0]
            if current != version:
                version = current
                await response.write(b'event: changed\ndata: {}\n\n')
            if time.monotonic() >= keepalive:
                await response.write(b': keepalive\n\n')
                keepalive = time.monotonic() + 15
    except (ConnectionError, sqlite3.Error):
        pass
    finally:
        db.close()
    return response


async def call(request):
    rows = _query(request.app['database'], 'SELECT * FROM calls WHERE id=?', (request.match_info['id'],))
    if not rows:
        raise web.HTTPNotFound(text='Звонок не найден')
    return web.json_response(_record(rows[0]))

async def index(request):
    return web.Response(text=Path(__file__).with_name('dashboard.html').read_text(encoding='utf-8'),
                        content_type='text/html')

async def audio(request):
    rows = _query(request.app['database'], 'SELECT artifact FROM calls WHERE id=?', (request.match_info['id'],))
    if not rows:
        raise web.HTTPNotFound(text='Звонок не найден')
    artifact = rows[0]['artifact']
    if not artifact:
        raise web.HTTPNotFound(text='Запись недоступна')
    root = request.app['artifacts'].absolute()
    path = Path(artifact).absolute()
    try:
        relative = path.relative_to(root)
        if len(relative.parts) != 1 or relative.parts[0] in ('.', '..') or root.is_symlink() or path.is_symlink() or not path.is_dir():
            raise ValueError
        sessions = [p for p in path.glob('*/calls/*') if p.is_dir() and not p.is_symlink()
                    and not p.parent.is_symlink() and not p.parent.parent.is_symlink()]
        if len(sessions) != 1:
            raise ValueError
        wav = sessions[0] / 'conversation.wav'
        try:
            wav.lstat()
            kind = 'conversation'
        except FileNotFoundError:
            wav = sessions[0] / 'input.wav'
            kind = 'input'
        if not stat.S_ISREG(wav.lstat().st_mode):
            raise ValueError
        with wave.open(str(wav), 'rb') as stream:
            frames = stream.getnframes()
            if not frames:
                raise ValueError
            frame_size = stream.getnchannels() * stream.getsampwidth()
            while frames:
                count = min(frames, 65536)
                if len(stream.readframes(count)) != count * frame_size:
                    raise ValueError
                frames -= count
        return web.FileResponse(wav, headers={'X-Audio-Kind': kind})
    except (OSError, ValueError, wave.Error, EOFError):
        raise web.HTTPNotFound(text='Запись недоступна') from None

def create_app(database: Path, artifacts: Path, password: str) -> web.Application:
    if not password or not password.strip():
        raise ValueError('DASHBOARD_PASSWORD должен быть непустым')
    app = web.Application(middlewares=[authentication])
    app['database'] = Path(database)
    app['artifacts'] = Path(artifacts)
    app['password'] = password
    app.router.add_get('/login', login_form)
    app.router.add_post('/login', login)
    app.router.add_post('/logout', logout)
    app.router.add_get('/', index)
    app.router.add_get('/api/calls', calls)
    app.router.add_get('/api/calls/events', call_events)
    app.router.add_get('/api/calls/{id}/audio', audio)
    app.router.add_get('/api/calls/{id}', call)
    return app


def main():
    parser = argparse.ArgumentParser(description='Read-only dashboard звонков')
    parser.add_argument('--database', type=Path, default=Path('data/recruiter/queue.sqlite3'))
    parser.add_argument('--artifacts', type=Path, default=Path('data/recruiter/calls'))
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8088)
    args = parser.parse_args()
    try:
        app = create_app(args.database, args.artifacts, os.environ.get('DASHBOARD_PASSWORD', ''))
    except ValueError as exc:
        parser.error(str(exc))
    web.run_app(app, host=args.host, port=args.port)


if __name__ == '__main__':
    main()
