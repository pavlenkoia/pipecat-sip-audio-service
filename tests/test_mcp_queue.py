import pytest
from datetime import datetime, timedelta, timezone
import json

FUTURE = (datetime.now(timezone(timedelta(hours=5))) + timedelta(days=365)).replace(microsecond=0).isoformat()

from sip_audio_service.recruiter_queue import Queue


def create(q, key, phone='+712345'):
    return q.create(key, 'interview', phone, ' Эковен ', 'инженер', FUTURE, 'улица Мира, дом 1')


def test_idempotency_fifo_cancel_and_feed(tmp_path):
    q = Queue(tmp_path / 'queue.db')
    first = create(q, 'one')
    assert create(q, 'one') == first
    with pytest.raises(ValueError, match='idempotency_conflict'):
        create(q, 'one', '+712346')
    second = create(q, 'two')
    third = create(q, 'three')
    assert q.claim()['id'] == first['id']
    with pytest.raises(ValueError, match='not_cancellable'):
        q.cancel(first['id'])
    assert q.cancel(second['id'])['status'] == 'cancelled'
    q.finish(first['id'], 'failed', error_code='llm_error')
    assert q.claim()['id'] == third['id']
    page = q.finished(0, 1)
    assert page['calls'][0]['id'] == second['id']
    next_page = q.finished(page['next_cursor'])
    assert next_page['calls'][0]['error_code'] == 'llm_error'
    assert q.finished(next_page['next_cursor']) == {'calls': [], 'next_cursor': next_page['next_cursor']}
    assert q.finished() == q.finished()
    assert [x['status'] for x in q.get(['missing', first['id']])['calls']] == ['not_found', 'failed']


def test_restart_preserves_calling_and_requeues_preparing(tmp_path):
    q = Queue(tmp_path / 'queue.db')
    first = create(q, 'one')
    q.claim()
    q.calling(first['id'], tmp_path / 'artifacts')
    second = create(q, 'two')
    q.claim()
    q.recover_preparing()
    assert q.calling_jobs() == [{'id': first['id'], 'artifact': str(tmp_path / 'artifacts')}]
    assert q.claim()['id'] == second['id']


@pytest.mark.parametrize('key', ['', 'a\n', 'я' * 129])
def test_invalid_key(tmp_path, key):
    with pytest.raises(ValueError):
        create(Queue(tmp_path / 'queue.db'), key)


@pytest.mark.parametrize('value', [
    '2026-12-10T10:00:00', '10.12.2026', '10/12/2026', 'в 25:00', '3-5',
])
def test_unspoken_interview_time_is_rejected_before_queueing(tmp_path, value):
    q = Queue(tmp_path / 'queue.db')
    with pytest.raises(ValueError):
        q.create('key', 'interview', '+712345', 'Компания', 'инженер', value, 'улица Мира, дом 1')
    assert q.claim() is None
    accepted = q.create('key', 'interview', '+712345', 'Компания', 'инженер', FUTURE, 'улица Мира, дом 1')
    assert accepted['status'] == 'queued'


@pytest.mark.parametrize('value', [
    'в четверг в десять по челябинскому времени',
    'в пятницу в три по московскому времени',
    'в пятницу в три, часовой пояс Екатеринбурга',
    'в пятницу в три UTC',
    'в пятницу в три по местному времени',
    'в пятницу в три, местное время',
    'в пятницу в три, время местное',
])
def test_timezone_in_interview_time_is_rejected_before_queueing(tmp_path, value):
    q = Queue(tmp_path / 'queue.db')
    with pytest.raises(ValueError):
        q.create('key', 'interview', '+712345', 'Компания', 'инженер', value, 'улица Мира, дом 1')
    assert q.claim() is None


def test_location_validation_and_idempotency(tmp_path):
    q = Queue(tmp_path / 'queue.db')
    args = ('key', 'interview', '+712345', 'Компания', 'инженер', FUTURE)
    for invalid in ('', ' ', 'дом 1.2.3'):
        with pytest.raises(ValueError):
            q.create(*args, invalid)
    assert q.claim() is None
    first = q.create(*args, 'дом 99б')
    assert q.create(*args, 'дом 99б') == first
    with pytest.raises(ValueError, match='idempotency_conflict'):
        q.create(*args, 'дом 99в')


@pytest.mark.parametrize('recover', [False, True])
def test_old_job_without_location_fails_before_invitation(tmp_path, monkeypatch, recover):
    import asyncio
    from sip_audio_service.sip_audio_mcp import Worker

    q = Queue(tmp_path / 'queue.db')
    job = create(q, 'old')
    with q.connect() as db:
        row = db.execute('SELECT request FROM calls WHERE id=?', (job['id'],)).fetchone()
        request = json.loads(row['request'])
        del request['interview_location']
        db.execute('UPDATE calls SET request=? WHERE id=?', (json.dumps(request), job['id']))
    if recover:
        q.claim()
        q.recover_preparing()
    worker = Worker(q, tmp_path / 'missing.yaml', tmp_path, 0, tmp_path, tmp_path / 'lock', 10)
    monkeypatch.setattr(worker, 'call', lambda *args: pytest.fail('call must not run'))
    asyncio.run(worker.execute(q.claim()))
    result = q.get([job['id']])['calls'][0]
    assert (result['status'], result['error_code']) == ('failed', 'invalid_interview_location')


def test_cleanup_preserves_active_and_never_reuses_events(tmp_path, monkeypatch):
    q = Queue(tmp_path / 'queue.db')
    old = create(q, 'old')
    q.claim()
    artifact = tmp_path / 'artifact'
    artifact.mkdir()
    (artifact / 'input.wav').write_bytes(b'audio')
    q.calling(old['id'], artifact)
    q.finish(old['id'], 'completed', outcome='selected_slot', slot='в четверг')
    previous = q.finished()['next_cursor']
    active = create(q, 'active')
    in_progress = create(q, 'in-progress')
    q.claim()
    q.calling(active['id'], tmp_path / 'active-artifact')
    q.claim()
    queued = create(q, 'queued')
    q.save_greeting('key', 'привет')
    with q.connect() as db:
        db.execute('UPDATE calls SET created=0')
        db.execute('UPDATE greetings SET created=0')
    q.cleanup(now=11 * 86400)
    assert not artifact.exists()
    assert q.get_greeting('key') is None
    assert q.get([queued['id']])['calls'][0]['status'] == 'queued'
    assert q.get([active['id'], in_progress['id']])['calls'][0]['status'] == 'calling'
    assert q.get([in_progress['id']])['calls'][0]['status'] == 'preparing'
    replacement = create(q, 'old')
    assert replacement['id'] != old['id']
    q.cancel(replacement['id'])
    assert q.finished(previous)['calls'][0]['id'] == replacement['id']


def test_cleanup_retries_failed_directory_removal(tmp_path, monkeypatch):
    q = Queue(tmp_path / 'queue.db')
    job = create(q, 'one')
    q.claim()
    artifact = tmp_path / 'artifact'
    artifact.mkdir()
    q.calling(job['id'], artifact)
    q.finish(job['id'], 'failed', error_code='test')
    with q.connect() as db:
        db.execute('UPDATE calls SET created=0')
    import sip_audio_service.recruiter_queue as queue_module
    remove = queue_module.shutil.rmtree
    def fail(_path):
        raise PermissionError('cannot remove')
    monkeypatch.setattr(queue_module.shutil, 'rmtree', fail)
    q.cleanup(now=11 * 86400)
    assert q.get([job['id']])['calls'][0]['status'] == 'failed'
    monkeypatch.setattr(queue_module.shutil, 'rmtree', remove)
    q.cleanup(now=11 * 86400)
    assert q.get([job['id']])['calls'][0]['status'] == 'not_found'


def test_worker_is_sequential_and_queued_cancel_is_not_called(tmp_path, monkeypatch):
    import asyncio
    import threading
    from types import SimpleNamespace
    from sip_audio_service import sip_audio_mcp

    async def run():
        q = Queue(tmp_path / 'queue.db')
        one, two, three = [create(q, key) for key in ('one', 'two', 'three')]
        worker = sip_audio_mcp.Worker(q, tmp_path / 'config', tmp_path / 'ami', 53305,
                                     tmp_path / 'artifacts', tmp_path / 'lock', 10)
        monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: SimpleNamespace(
            dialog_llm=SimpleNamespace(interview=SimpleNamespace(jev_api_key='key'))))
        async def prepare(*args):
            return 'invite'
        monkeypatch.setattr(sip_audio_mcp, 'prepare_invitation', prepare)
        entered = threading.Event()
        release = threading.Event()
        called = []
        def fake_call(job, greeting, root):
            q.calling(job['id'], root)
            called.append(job['id'])
            if job['id'] == one['id']:
                entered.set()
                assert release.wait(5)
            return {'interview': {'outcome': 'unconfirmed'}, 'technical_error': None,
                    'technical': {'status': 'completed'}, 'dialogue': []}
        worker.call = fake_call
        task = asyncio.create_task(worker.run())
        assert await asyncio.to_thread(entered.wait, 5)
        assert q.cancel(two['id'])['status'] == 'cancelled'
        with pytest.raises(ValueError, match='not_cancellable'):
            q.cancel(one['id'])
        release.set()
        for _ in range(200):
            if q.get([three['id']])['calls'][0]['status'] == 'completed':
                break
            await asyncio.sleep(.01)
        worker.stopping = True
        worker.wake.set()
        await task
        assert called == [one['id'], three['id']]
        assert q.get([three['id']])['calls'][0]['status'] == 'completed'
    asyncio.run(run())


def test_worker_recovery_retains_partial_decision_and_dialogue(tmp_path):
    import json
    from sip_audio_service.sip_audio_mcp import Worker

    q = Queue(tmp_path / 'queue.db')
    first = create(q, 'one')
    q.claim()
    root = tmp_path / 'artifacts' / first['id']
    session = root / 'attempt' / 'calls' / 'session'
    session.mkdir(parents=True)
    (session / 'interview_result.json').write_text(json.dumps({'outcome': 'do_not_call'}))
    (session / 'dialog_trace.json').write_text(json.dumps({'turns': [
        {'recognized_text': 'не звоните'}, 42, {'reply_text': 'До свидания', 'reply_drained': False}
    ]}))
    q.calling(first['id'], root)
    second = create(q, 'two')
    q.claim()
    worker = Worker(q, tmp_path / 'config', tmp_path / 'ami', 53305, tmp_path / 'artifacts',
                    tmp_path / 'lock', 10)
    worker.recover()
    result = q.get([first['id']])['calls'][0]
    assert result['status'] == 'failed'
    assert result['error_code'] == 'call_outcome_unknown'
    assert result['outcome'] == 'do_not_call'
    assert len(result['dialogue']) == 2
    assert q.claim()['id'] == second['id']


def test_trace_survives_killed_child_and_recovery(tmp_path):
    import signal
    import subprocess
    import sys
    from sip_audio_service.sip_audio_mcp import Worker

    q = Queue(tmp_path / 'queue.db')
    job = create(q, 'one')
    q.claim()
    root = tmp_path / 'artifacts' / job['id']
    session = root / 'attempt' / 'calls' / 'session'
    session.mkdir(parents=True)
    q.calling(job['id'], root)
    script = (
        'import os,signal,sys; from pathlib import Path; '
        'from sip_audio_service.record_echo import _save_dialog_trace; '
        '_save_dialog_trace(Path(sys.argv[1]), [{"recognized_text":"Алло"}]); '
        'os.kill(os.getpid(), signal.SIGKILL)'
    )
    child = subprocess.run([sys.executable, '-c', script, str(session / 'input.wav')])
    assert child.returncode == -signal.SIGKILL
    Worker(q, tmp_path / 'config', tmp_path / 'ami', 53305,
           tmp_path / 'artifacts', tmp_path / 'lock', 10).recover()
    result = q.get([job['id']])['calls'][0]
    assert result['error_code'] == 'call_outcome_unknown'
    assert result['dialogue'][0]['text'] == 'Алло'


def test_recovery_salvages_valid_prefix_of_corrupt_trace(tmp_path):
    from sip_audio_service.sip_audio_mcp import _partial
    root = tmp_path / 'root'
    session = root / 'attempt' / 'calls' / 'session'
    session.mkdir(parents=True)
    (session / 'dialog_trace.json').write_text('{"turns":[{"recognized_text":"да"},{"reply_text":', encoding='utf-8')
    _, dialogue = _partial(root)
    assert dialogue == [{'speaker': 'caller', 'text': 'да', 'recognized': True}]


@pytest.mark.parametrize('failure', ['invitation', 'uncertain'])
def test_worker_never_redials_failed_job(tmp_path, monkeypatch, failure):
    import asyncio
    from types import SimpleNamespace
    from sip_audio_service import sip_audio_mcp
    from sip_audio_service.outbound import OriginateUncertain
    from sip_audio_service.recruiter_invitation import InvitationError

    async def run():
        q = Queue(tmp_path / 'queue.db')
        job = create(q, 'one')
        worker = sip_audio_mcp.Worker(q, tmp_path / 'config', tmp_path / 'ami', 53305,
                                     tmp_path / 'artifacts', tmp_path / 'lock', 10)
        monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: SimpleNamespace(
            dialog_llm=SimpleNamespace(interview=SimpleNamespace(jev_api_key='key'))))
        async def prepare(*args):
            if failure == 'invitation':
                raise InvitationError('invitation_mismatch', 'mismatch')
            return 'invite'
        monkeypatch.setattr(sip_audio_mcp, 'prepare_invitation', prepare)
        attempted = []
        def call(active, greeting, root):
            attempted.append(active['id'])
            q.calling(active['id'], root)
            raise OriginateUncertain('disconnected')
        worker.call = call
        await worker.execute(q.claim())
        record = q.get([job['id']])['calls'][0]
        assert record['status'] == 'failed'
        assert record['error_code'] == ('invitation_mismatch' if failure == 'invitation' else 'call_outcome_unknown')
        assert attempted == ([] if failure == 'invitation' else [job['id']])
        assert q.claim() is None
    asyncio.run(run())


def test_legacy_queued_iso_time_fails_before_preparation_or_call(tmp_path, monkeypatch):
    import asyncio
    import json
    from sip_audio_service import sip_audio_mcp

    async def run():
        q = Queue(tmp_path / 'queue.db')
        job = create(q, 'legacy')
        with q.connect() as db:
            row = db.execute('SELECT request FROM calls WHERE id=?', (job['id'],)).fetchone()
            request = json.loads(row['request'])
            request.pop('time_format')
            request.pop('spoken_interview_time')
            request['interview_time'] = '2026-12-10T10:00:00+05:00'
            db.execute('UPDATE calls SET request=? WHERE id=?', (json.dumps(request), job['id']))
        monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: pytest.fail('must not prepare'))
        worker = sip_audio_mcp.Worker(q, tmp_path / 'config', tmp_path / 'ami', 53305,
                                     tmp_path / 'artifacts', tmp_path / 'lock', 10)
        worker.call = lambda *args: pytest.fail('must not call')
        await worker.execute(q.claim())
        result = q.get([job['id']])['calls'][0]
        assert result['status'] == 'failed'
        assert result['error_code'] == 'invalid_interview_time'
        assert q.claim() is None
    asyncio.run(run())


def test_expired_retry_and_public_results(tmp_path, monkeypatch):
    import sip_audio_service.recruiter_queue as queue_module

    q = Queue(tmp_path / 'queue.db')
    job = create(q, 'one')
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(FUTURE) + timedelta(seconds=1)
    monkeypatch.setattr(queue_module, 'datetime', Later)
    assert create(q, 'one') == job
    with pytest.raises(ValueError, match='будущем'):
        create(q, 'new')
    q.claim()
    q.finish(job['id'], 'completed', outcome='proposed_time', slot='вечер',
             proposed_time='в пятницу')
    result = q.get([job['id']])['calls'][0]
    assert result['interview_time'] == FUTURE
    assert result['proposed_time'] == 'в пятницу'
    assert q.finished()['calls'][0] == result


@pytest.mark.parametrize('phase', ['queue', 'originate', 'lock', 'success', 'legacy'])
def test_worker_time_boundaries_and_speech(tmp_path, monkeypatch, phase):
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sip_audio_service import sip_audio_mcp

    async def run():
        q = Queue(tmp_path / 'queue.db')
        job = create(q, 'one')
        if phase == 'legacy':
            with q.connect() as db:
                request = json.loads(db.execute('SELECT request FROM calls WHERE id=?', (job['id'],)).fetchone()[0])
                request.pop('time_format')
                request.pop('spoken_interview_time')
                request['interview_time'] = 'в четверг'
                db.execute('UPDATE calls SET request=? WHERE id=?', (json.dumps(request), job['id']))
        worker = sip_audio_mcp.Worker(q, tmp_path / 'config', tmp_path / 'ami', 53305,
                                     tmp_path / 'artifacts', tmp_path / 'lock', 10)
        monkeypatch.setattr(sip_audio_mcp, 'load_settings', lambda _: SimpleNamespace(
            dialog_llm=SimpleNamespace(interview=SimpleNamespace(jev_api_key='key'))))
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromisoformat(FUTURE) + timedelta(seconds=1)
        if phase == 'queue':
            monkeypatch.setattr(sip_audio_mcp, 'datetime', Later)
        prepared = []
        async def prepare(*args):
            prepared.append(args[-1])
            if phase == 'originate':
                monkeypatch.setattr(sip_audio_mcp, 'datetime', Later)
            return 'invite'
        monkeypatch.setattr(sip_audio_mcp, 'prepare_invitation', prepare)
        @contextmanager
        def lock(*args, **kwargs):
            if phase == 'lock':
                monkeypatch.setattr(sip_audio_mcp, 'datetime', Later)
            yield 1
        monkeypatch.setattr(sip_audio_mcp, 'call_lock', lock)
        called = []
        def call(**kwargs):
            assert FUTURE not in str(kwargs)
            assert kwargs['interview_time'] == prepared[0]
            kwargs['before_originate']()
            called.append(True)
            return {'interview': {'outcome': 'selected_slot', 'slot': 'да'},
                    'technical_error': None, 'technical': {'status': 'completed'}, 'dialogue': []}
        monkeypatch.setattr(sip_audio_mcp, 'run_call', call)
        await worker.execute(q.claim())
        result = q.get([job['id']])['calls'][0]
        if phase in ('queue', 'originate', 'lock'):
            assert result['status'] == 'failed'
            assert result['error_code'] == 'invalid_interview_time'
            assert not called
            assert result['interview_time'] == FUTURE
        else:
            assert result['status'] == 'completed'
            assert result['outcome'] == 'selected_slot'
            assert called
            assert prepared[0] != FUTURE
            if phase == 'legacy':
                assert prepared == ['в четверг']
                assert 'interview_time' not in result
            else:
                from sip_audio_service.interview_datetime import spoken_interview_datetime
                assert prepared[0] == spoken_interview_datetime(datetime.fromisoformat(FUTURE))
                assert result['interview_time'] == FUTURE
        assert bool(prepared) == (phase != 'queue')
    asyncio.run(run())
