from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import json
import threading

import pytest
import requests
from sdilej_serialy.media.models import Candidate
from sdilej_serialy.media.sdilej import SdilejError

from sdilej_serialy import continuous, dual, pipeline, source_detail
from sdilej_serialy.models import Episode
from test_dual import setup_plan, source, stub_live


@pytest.mark.parametrize('previous', ['busy', '9999999999'])
def test_pair_serializes_without_delay_after_success_or_failure(tmp_path, monkeypatch, previous):
    monkeypatch.setenv('SERIAL_TRANSFER_DIR', str(tmp_path))
    path = tmp_path / 'video.lock'
    path.write_text(previous)
    monkeypatch.setattr(continuous.time, 'sleep', lambda delay: pytest.fail('Unexpected relay delay'))
    with pytest.raises(RuntimeError):
        with continuous.serial_transfer():
            with path.open() as other, pytest.raises(BlockingIOError):
                continuous.fcntl.flock(other, continuous.fcntl.LOCK_EX | continuous.fcntl.LOCK_NB)
            raise RuntimeError
    with continuous.serial_transfer():
        pass
    with continuous.serial_transfer():
        pass


def test_old_fastshare_row_waits_for_repair(tmp_path, monkeypatch):
    monkeypatch.setenv('SDILEJ_ONLY', '1')
    row = dict(source(number=1), target_account='a')
    row['selected']['source_id'] = 'fs-123'
    state = SimpleNamespace(data={'episodes': {}})
    assert not dual.account_batch([row], state, set(), 'a', 1)
    assert dual.account_batch([row], state, set(), 'a', 1, {row['identity']}) == [row]


def stub_transfer(monkeypatch, refresh):
    monkeypatch.setattr(continuous.EpisodeSourceProvider, 'authenticated', lambda *a: SimpleNamespace(
        session=object(), refresh=refresh))
    monkeypatch.setattr(continuous, 'target_session', lambda *a: object())
    monkeypatch.setattr(continuous, 'existing_episode', lambda *a: None)
    monkeypatch.setattr(continuous, 'target_confirmed', lambda *a: True)
    monkeypatch.setattr(continuous.prehrajto, 'uploaded_video_count', lambda _: 0)
    monkeypatch.setattr(continuous.prehrajto, 'rename_video', lambda *a: None)
    monkeypatch.setattr(continuous.time, 'sleep', lambda _: None)
    monkeypatch.setattr(source_detail, 'resolve_original', lambda _, c: c)


def transfer(rows, state, stop):
    return continuous.upload_continuously(rows, state, workers=1, source_email='source',
        source_password='x', target_email='target', target_password='x',
        require_original_size=True, recover_source_errors=True, stop_event=stop)


def test_source_failure_defers_only_failed_episode_and_retries_after_restart(tmp_path, monkeypatch):
    rows = [source(number=1), source(number=2)]
    bad_id = rows[0]['selected']['source_id']
    unavailable = [True]
    calls = []
    def refresh(c, **kwargs):
        calls.append(c.source_id)
        if c.source_id == bad_id and unavailable[0]:
            raise SdilejError('Temporary source failure')
        return c
    stub_transfer(monkeypatch, refresh)
    uploads = []
    def relay(target, source_session, candidate, name, description, on_prepared):
        uploads.append(candidate.source_id)
        on_prepared(candidate.source_id, candidate.size_bytes)
        return SimpleNamespace(video_id=candidate.source_id)
    monkeypatch.setattr(continuous.prehrajto, 'relay_upload', relay)
    state = pipeline.EpisodeState(tmp_path / 'state.json')
    stop = threading.Event()
    transfer(rows, state, stop)
    assert calls.count(bad_id) == 3
    assert not stop.is_set()
    assert uploads == [rows[1]['selected']['source_id']]
    failed = state.data['episodes'][rows[0]['identity']]
    assert 'prepared_target' not in failed and 'claim' not in failed
    restored = pipeline.EpisodeState(state.path)
    assert rows[0]['identity'] in restored.retry_deferred_identities()
    transfer(rows, restored, stop)
    assert len(uploads) == 1
    restored.data['episodes'][rows[0]['identity']]['attempts'][-1]['at'] = (
        datetime.now(UTC) - timedelta(minutes=16)).isoformat()
    unavailable[0] = False
    transfer(rows, restored, stop)
    assert sorted(uploads) == sorted(r['selected']['source_id'] for r in rows)
    assert not stop.is_set()


def test_missing_detail_waits_for_current_search_not_another_retry(monkeypatch):
    monkeypatch.setenv('SDILEJ_ONLY', '1')
    row = dict(source(number=1), target_account='b')
    calls = []

    def missing(candidate, **kwargs):
        calls.append(candidate.source_id)
        raise continuous.MissingSourceDetail(candidate.source_id)

    provider = SimpleNamespace(session=object(), refresh=missing)
    with pytest.raises(continuous.SourceUnavailable):
        continuous.prepare_source(provider, Candidate.from_dict(row['selected']), True)
    assert len(calls) == 1
    record = dict(attempts=[dict(error='SourceUnavailable')])
    state = SimpleNamespace(data={'episodes': {row['identity']: record}})
    assert dual.account_batch([row], state, set(), 'b', 25) == []
    assert dual.account_batch([row], state, set(), 'b', 1, {row['identity']}) == [row]
    record['prepared_target'] = {'creation_intent': True}
    assert dual.account_batch([row], state, set(), 'b', 25) == [row]


def test_source_recovers_during_bounded_retry(monkeypatch):
    candidate = Candidate.from_dict(source()['selected'])
    calls = []
    def refresh(c, **kwargs):
        calls.append(c)
        if len(calls) < 3:
            raise requests.Timeout()
        return c
    monkeypatch.setattr(continuous.time, 'sleep', lambda _: None)
    provider = SimpleNamespace(session=object(), refresh=refresh)
    assert continuous.prepare_source(provider, candidate, False) == candidate
    assert len(calls) == 3


def test_short_original_error_body_defers_episode_without_stopping_queue(tmp_path, monkeypatch):
    resolve = source_detail.resolve_original
    rows = [source(number=1), source(number=2)]
    for row in rows:
        row['selected']['size_bytes'] = 540582039
    bad_id = rows[0]['selected']['source_id']
    stub_transfer(monkeypatch, lambda c, **kwargs: c)
    closed = []
    def original(_, candidate):
        response = SimpleNamespace(status_code=200,
            headers={'Content-Length': '18' if candidate.source_id == bad_id else '540582039'},
            url='https://cdn.example/original', raise_for_status=lambda: None,
            close=lambda: closed.append(candidate.source_id))
        return resolve(SimpleNamespace(get=lambda *a, **k: response), candidate)
    monkeypatch.setattr(source_detail, 'resolve_original', original)
    uploads = []
    def relay(target, source_session, candidate, name, description, on_prepared):
        uploads.append(candidate.source_id)
        on_prepared(candidate.source_id, candidate.size_bytes)
        return SimpleNamespace(video_id=candidate.source_id)
    monkeypatch.setattr(continuous.prehrajto, 'relay_upload', relay)
    state = pipeline.EpisodeState(tmp_path / 'state.json')
    stop = threading.Event()
    result = transfer(rows, state, stop)
    assert not stop.is_set()
    assert result['uploaded_or_reconciled'] == 1
    assert uploads == [rows[1]['selected']['source_id']]
    assert closed.count(bad_id) == 3
    bad = state.data['episodes'][rows[0]['identity']]
    assert 'prepared_target' not in bad and 'upload' not in bad
    assert bad['attempts'][-1]['error'] == 'SourceUnavailable'


@pytest.mark.parametrize('error', [SdilejError('connection lost'), requests.Timeout()])
def test_failure_after_target_allocation_still_stops_without_duplicate(tmp_path, monkeypatch, error):
    rows = [source(number=1), source(number=2)]
    stub_transfer(monkeypatch, lambda c, **kwargs: c)
    calls = []
    def relay(*args, on_prepared):
        calls.append(1)
        on_prepared('555', 100)
        raise error
    monkeypatch.setattr(continuous.prehrajto, 'relay_upload', relay)
    state = pipeline.EpisodeState(tmp_path / 'state.json')
    stop = threading.Event()
    transfer(rows, state, stop)
    assert stop.is_set() and len(calls) == 1
    assert state.data['episodes'][rows[0]['identity']]['prepared_target']['target_video_id'] == '555'
    assert not state.data['episodes'][rows[0]['identity']].get('upload')


def test_source_size_change_is_not_treated_as_transient(tmp_path, monkeypatch):
    stub_transfer(monkeypatch, lambda c, **kwargs: c)
    monkeypatch.setattr(source_detail, 'resolve_original', lambda _, c: SimpleNamespace(size_bytes=101))
    monkeypatch.setattr(continuous.prehrajto, 'relay_upload', lambda *a, **k: pytest.fail('Unsafe upload'))
    state = pipeline.EpisodeState(tmp_path / 'state.json')
    stop = threading.Event()
    transfer([source()], state, stop)
    assert stop.is_set()


def test_source_login_outage_does_not_persist_global_halt(tmp_path, monkeypatch):
    directory, _, rows = setup_plan(tmp_path, monkeypatch)
    videos, _ = stub_live(monkeypatch)
    state = pipeline.EpisodeState(directory / 'state.json')
    state.data['initialized_at'] = pipeline.now_iso()
    state.data['pilot_verified_at'] = pipeline.now_iso()
    state.save()
    def upload(batch, state, **kwargs):
        assert kwargs['recover_source_errors']
        raise continuous.SourceUnavailable('Source login unavailable')
    monkeypatch.setattr(dual, 'upload_continuously', upload)
    report = dual.run(tmp_path, 'test', 'full')
    assert not report['halted']
    assert report['accounts']['a']['source_unavailable']
    assert report['accounts']['b']['source_unavailable']
    assert 'halted_at' not in pipeline.EpisodeState(state.path).data
    assert not dual.run(tmp_path, 'test', 'full')['halted']



@pytest.mark.parametrize('forbidden', [False, True])
def test_dual_batch_authenticates_source_once_for_both_accounts(tmp_path, monkeypatch, forbidden):
    setup_plan(tmp_path, monkeypatch)
    stub_live(monkeypatch)
    logins = []
    workers = []
    closed = []

    def make_session(label):
        session = requests.Session()
        session.close = lambda: closed.append(label)
        return session

    def authenticate(email, password):
        logins.append(email)
        if forbidden:
            response = requests.Response()
            response.status_code = 403
            raise requests.HTTPError('private response', response=response)
        master = make_session('master')
        master.cookies.set('SDILEJ', 'test-session')
        return dual.EpisodeSourceProvider(master, detector=object())

    def upload(batch, state, *, source_provider, **kwargs):
        with ThreadPoolExecutor(max_workers=2) as executor:
            providers = list(executor.map(lambda _: source_provider(), range(2)))
        assert all(p.session.cookies['SDILEJ'] == 'test-session' for p in providers)
        workers.extend(providers)
        return {}

    monkeypatch.setattr(dual.EpisodeSourceProvider, 'authenticated', authenticate)
    monkeypatch.setattr(dual, 'upload_continuously', upload)
    report = dual.run(tmp_path, 'test', 'pilot')

    assert logins == ['source']
    assert not report['halted']
    if forbidden:
        for result in report['accounts'].values():
            assert result['source_unavailable']
            assert result['source_error']['http_status'] == 403
        assert 'private response' not in str(report)
    else:
        assert len({id(p.session) for p in workers}) == 4
        assert closed == ['master']



def test_dual_batch_does_not_log_in_again_during_persisted_source_cooldown(tmp_path, monkeypatch):
    directory, _, _ = setup_plan(tmp_path, monkeypatch)
    stub_live(monkeypatch)
    logins = []

    def authenticate(email, password):
        logins.append(email)
        response = requests.Response()
        response.status_code = 429
        response.headers['Retry-After'] = '2400'
        raise requests.HTTPError(response=response)

    def upload(batch, state, *, source_provider, **kwargs):
        source_provider()

    monkeypatch.setattr(dual.EpisodeSourceProvider, 'authenticated', authenticate)
    monkeypatch.setattr(dual, 'upload_continuously', upload)
    first = dual.run(tmp_path, 'test', 'pilot')
    second = dual.run(tmp_path, 'test', 'pilot')
    assert logins == ['source']
    assert first['accounts']['a']['source_error']['http_status'] == 429
    assert first['source_login_resume_at'] == second['source_login_resume_at']
    assert all(result['source_unavailable'] for result in second['accounts'].values())
    assert not second['halted']

    second['source_login_resume_at'] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    pipeline.atomic_json(directory / 'report.json', second)
    dual.run(tmp_path, 'test', 'pilot')
    assert logins == ['source', 'source']


def test_source_profile_preserves_forbidden_status():
    from sdilej_serialy.media import sdilej

    allowed = requests.Response()
    allowed.status_code = 200
    forbidden = requests.Response()
    forbidden.status_code = 403
    gets = iter([allowed, forbidden])
    session = SimpleNamespace(headers={}, cookies={'SDILEJ': 'test-session'},
                              get=lambda *_a, **_kw: next(gets), post=lambda *_a, **_kw: allowed)
    with pytest.raises(requests.HTTPError) as raised:
        sdilej.login('source', 'password', session=session)
    assert raised.value.response.status_code == 403

def test_source_deferred_pilot_can_be_resumed_without_permanent_halt(tmp_path, monkeypatch):
    directory, _, _ = setup_plan(tmp_path, monkeypatch)
    stub_live(monkeypatch)
    monkeypatch.setattr(dual, 'upload_continuously', lambda *a, **k: {})
    report = dual.run(tmp_path, 'test', 'pilot')
    assert not report['halted']
    assert 'pilot_verified_at' not in pipeline.EpisodeState(directory / 'state.json').data


def test_workflow_reinstalls_pulled_code_before_each_batch():
    from pathlib import Path
    workflow = Path('.github/workflows/dual.yml').read_text()
    loop = workflow.split('while [', 1)[1]
    assert loop.index('git pull') < loop.index('pip install --no-deps .') < loop.index('python -m sdilej_serialy.dual')


def test_single_profile_uses_dedicated_source_during_shared_cooldown(tmp_path, monkeypatch):
    directory, _, _ = setup_plan(tmp_path, monkeypatch)
    stub_live(monkeypatch)
    state = pipeline.EpisodeState(directory / 'state.json')
    state.data.update(initialized_at=pipeline.now_iso(), pilot_verified_at=pipeline.now_iso())
    state.save()
    deadline = datetime.now(UTC) + timedelta(hours=1)
    (directory / 'report.json').write_text(json.dumps({'source_login_resume_at': deadline.isoformat()}))
    monkeypatch.setenv('SDILEJ_A_EMAIL', 'dedicated')
    monkeypatch.setenv('SDILEJ_A_PASSWORD', 'dedicated-password')
    monkeypatch.delenv('PREHRAJTO_B_PASSWORD')
    logins = []
    provider = SimpleNamespace(session=SimpleNamespace(close=lambda: None))
    provider.fork_worker = lambda: provider

    def authenticate(email, password):
        logins.append((email, password))
        return provider

    def upload(batch, state, *, source_provider, **kwargs):
        assert batch and all(row['target_account'] == 'a' for row in batch)
        assert source_provider() is provider
        return {'ran': True}

    monkeypatch.setattr(dual.EpisodeSourceProvider, 'authenticated', authenticate)
    monkeypatch.setattr(dual, 'upload_continuously', upload)
    report = dual.run(tmp_path, 'test', 'full', account='a')
    assert logins == [('dedicated', 'dedicated-password')]
    assert report['accounts'] == {'a': {'ran': True}}
    assert report['source_login_verified'] == ['a']
    assert report['source_login_resume_at'] == deadline.isoformat()


def test_dedicated_rate_limit_leaves_other_profile_on_shared_source(tmp_path, monkeypatch):
    directory, _, _ = setup_plan(tmp_path, monkeypatch)
    stub_live(monkeypatch)
    state = pipeline.EpisodeState(directory / 'state.json')
    state.data.update(initialized_at=pipeline.now_iso(), pilot_verified_at=pipeline.now_iso())
    state.save()
    monkeypatch.setenv('SDILEJ_A_EMAIL', 'dedicated')
    monkeypatch.setenv('SDILEJ_A_PASSWORD', 'dedicated-password')
    logins = []
    provider = SimpleNamespace(session=SimpleNamespace(close=lambda: None))
    provider.fork_worker = lambda: provider

    def authenticate(email, password):
        logins.append((email, password))
        if email == 'dedicated':
            response = requests.Response()
            response.status_code = 429
            raise requests.HTTPError(response=response)
        return provider

    def upload(batch, state, *, source_provider, **kwargs):
        assert source_provider() is provider
        return {'ran': True}

    monkeypatch.setattr(dual.EpisodeSourceProvider, 'authenticated', authenticate)
    monkeypatch.setattr(dual, 'upload_continuously', upload)
    report = dual.run(tmp_path, 'test', 'full')
    assert sorted(logins) == [('dedicated', 'dedicated-password'), ('source', 'password')]
    assert report['accounts']['a']['source_error']['http_status'] == 429
    assert report['accounts']['b'] == {'ran': True}
    assert report['source_login_verified'] == ['b']
    assert set(report['dedicated_source_resume_at']) == {'a'}
    assert 'source_login_resume_at' not in report
    logins.clear()
    report = dual.run(tmp_path, 'test', 'full')
    assert logins == [('source', 'password')]
    assert report['accounts']['a']['source_unavailable']
    assert report['accounts']['b'] == {'ran': True}


def fastshare_row(number):
    row = source(number=number)
    row['selected'].update(source_id=f'fs-{9000 + number}', url=f'https://fastshare.cloud/{9000 + number}/episode.mkv')
    return row


def test_sdilej_login_cooldown_defers_only_sdilej_rows_and_fastshare_rows_still_transfer(tmp_path, monkeypatch):
    from sdilej_serialy.fastshare_source import FASTSHARE, SDILEJ
    rows = [source(number=1), fastshare_row(2), source(number=3), fastshare_row(4)]
    stub_transfer(monkeypatch, lambda c, **k: c)
    logins = []
    fastshare = SimpleNamespace(session=object(), refresh=lambda c, **k: c)

    def provider(kind=SDILEJ):
        logins.append(kind)
        if kind == SDILEJ:
            raise continuous.SourceUnavailable('Source login is in its cooldown window')
        return fastshare
    uploads = []

    def relay(target, source_session, candidate, name, description, on_prepared):
        uploads.append(candidate.source_id)
        on_prepared(candidate.source_id, candidate.size_bytes)
        return SimpleNamespace(video_id=candidate.source_id)
    monkeypatch.setattr(continuous.prehrajto, 'relay_upload', relay)
    state = pipeline.EpisodeState(tmp_path / 'state.json')
    stop = threading.Event()
    result = continuous.upload_continuously(rows, state, workers=1, source_email='source',
        source_password='x', target_email='target', target_password='x', source_provider=provider,
        require_original_size=True, recover_source_errors=True, stop_event=stop)
    assert uploads == ['fs-9002', 'fs-9004']
    # One failed Sdilej login per worker; FastShare logs in once and is reused.
    assert logins.count(SDILEJ) == 1 and logins.count(FASTSHARE) == 1
    assert result['source_unavailable'] and not stop.is_set()
    for row in (rows[0], rows[2]):
        assert not state.uploaded(Episode.from_dict(row['episode']))
        assert 'claim' not in state.data['episodes'].get(row['identity'], {})


@pytest.mark.parametrize('separate', [False, True])
def test_dual_routes_fastshare_rows_by_target(tmp_path, monkeypatch, separate):
    from sdilej_serialy.fastshare_source import FASTSHARE, FastShareEpisodeProvider
    directory, _, _ = setup_plan(tmp_path, monkeypatch)
    stub_live(monkeypatch)
    state = pipeline.EpisodeState(directory / 'state.json')
    state.data.update(initialized_at=pipeline.now_iso(), pilot_verified_at=pipeline.now_iso())
    state.save()
    deadline = datetime.now(UTC) + timedelta(hours=1)
    (directory / 'report.json').write_text(json.dumps({'source_login_resume_at': deadline.isoformat()}))
    monkeypatch.setenv('FASTSHARE_EMAIL', 'fast')
    monkeypatch.setenv('FASTSHARE_PASSWORD', 'fast-password')
    if separate:
        for key in 'AB':
            monkeypatch.setenv(f'FASTSHARE_{key}_EMAIL', key)
            monkeypatch.setenv(f'FASTSHARE_{key}_PASSWORD', key + '-pw')
    logins = []
    master = SimpleNamespace(session=SimpleNamespace(close=lambda: None))
    master.fork_worker = lambda: SimpleNamespace(session=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(dual.EpisodeSourceProvider, 'authenticated',
                        lambda *a: pytest.fail('Sdilej login during its cooldown'))
    monkeypatch.setattr(FastShareEpisodeProvider, 'authenticated',
                        classmethod(lambda cls, *a: logins.append(a) or master))

    def upload(batch, state, *, source_provider, **kwargs):
        with pytest.raises(continuous.SourceUnavailable):
            source_provider()
        assert source_provider(FASTSHARE).session is not master.session
        return {'ran': True}

    monkeypatch.setattr(dual, 'upload_continuously', upload)
    report = dual.run(tmp_path, 'test', 'full')
    assert sorted(logins) == ([('A', 'A-pw'), ('B', 'B-pw')] if separate else [('fast', 'fast-password')])
    assert report['accounts'] == {'a': {'ran': True}, 'b': {'ran': True}}
    assert report['fastshare_login_verified'] is True
    assert report['source_login_resume_at'] == deadline.isoformat()


def test_fastshare_discovery_alternates_without_falling_back():
    from sdilej_serialy.fastshare_source import credentials
    env = dict(FASTSHARE_A_EMAIL='first', FASTSHARE_B_EMAIL='second', FASTSHARE_EMAIL='old')
    assert credentials(dict(env, GITHUB_RUN_ID='forpsi-id-1'))[0] == 'first'
    assert credentials(dict(env, GITHUB_RUN_ID='forpsi-id-2'))[0] == 'second'
    del env['FASTSHARE_B_EMAIL']
    assert credentials(env, account='b') == ('', '')


def test_fastshare_rejected_request_pauses_other_processes(tmp_path, monkeypatch):
    from sdilej_serialy import fastshare_source as fs
    monkeypatch.setenv('FASTSHARE_SESSION_DIR', str(tmp_path))
    calls = []

    def blocked(*args):
        calls.append(True)
        raise requests.HTTPError(response=SimpleNamespace(status_code=403))

    monkeypatch.setattr(fs.fastshare, 'login', blocked)
    with pytest.raises(requests.HTTPError):
        fs.login_with_retry('a', 'test')
    with pytest.raises(fs.fastshare.FastShareLoginRejected):
        fs.login_with_retry('a', 'test')
    assert len(calls) == 1


def test_fastshare_sessions_isolated_and_reused(tmp_path, monkeypatch):
    from sdilej_serialy import fastshare_source as fs
    monkeypatch.setenv('FASTSHARE_SESSION_DIR', str(tmp_path))
    calls = []

    def login(email, password):
        calls.append(email)
        session = requests.Session()
        session.cookies.set('FASTSHARE', email * 32, domain='.fastshare.cz')
        return session

    monkeypatch.setattr(fs.fastshare, 'login', login)
    def get(email):
        with fs.login_with_retry(email, 'test', now=lambda: 10) as session:
            return fs.fastshare.session_hash(session)

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(get, 'abab')) == [k * 32 for k in 'abab']
    assert sorted(calls) == ['a', 'b']
    assert all(p.stat().st_mode & 0o077 == 0 for p in tmp_path.glob('*.json'))
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **k: SimpleNamespace(
        text='Odhlásit', raise_for_status=lambda: None))
    fs.login_with_retry('a', 'test', now=lambda: 700).close()
    assert len(calls) == 2
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **k: SimpleNamespace(
        text='', url=fs.fastshare.LOGIN_URL, raise_for_status=lambda: None))
    fs.login_with_retry('a', 'test', now=lambda: 1400).close()
    assert calls[-1] == 'a' and len(calls) == 3
