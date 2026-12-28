import time

from cryptography.fernet import Fernet
import pytest
import requests

from sdilej_serialy import auth, source_access
from sdilej_serialy.media.sdilej import SdilejError
from sdilej_serialy.source_session import SourceSessionCache


SETTINGS = '''
<div class="settings-card">
    <div class="settings-card-header">Neomezené stahování</div>
    <div class="settings-row-status"><span class="status-badge">Aktivní</span></div>
</div>
'''


@pytest.fixture
def encrypted_cache(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('SDILEJ_SESSION_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('SDILEJ_SESSION_CACHE_KEY', key)
    return SourceSessionCache(tmp_path, key, 'source', 'password')


def signed_in(value='synthetic-private-cookie'):
    session = requests.Session()
    session.cookies.set('SDILEJ', value, domain='sdilej.cz', secure=True)
    return session


def test_concurrent_lanes_login_only_once(encrypted_cache, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    calls = []

    def login(*args):
        calls.append(True)
        time.sleep(.03)
        return signed_in()

    monkeypatch.setattr(requests.Session, 'get', lambda *a, **k: profile(200, SETTINGS))
    def connect(_):
        with auth.source_login_with_retry(login, 'source', 'password') as session:
            assert session.cookies.get('SDILEJ')
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(connect, range(2)))
    assert len(calls) == 1


def profile(status, html='', location=None):
    response = requests.Response()
    response.url = 'https://sdilej.cz/nastaveni'
    response.status_code = status
    response._content = html.encode()
    if location:
        response.headers['Location'] = location
    return response


def test_reuses_encrypted_session_after_moving_cache_to_another_runner(
        encrypted_cache, tmp_path, monkeypatch, capsys):
    calls = []

    def login(*_):
        calls.append('login')
        session = signed_in()
        session.cookies.set('foreign', 'external', domain='example.test')
        return session

    def get(session, url, **kwargs):
        calls.append('probe')
        assert url == 'https://sdilej.cz/nastaveni'
        assert kwargs['allow_redirects'] is False
        assert session.cookies['SDILEJ'] == 'synthetic-private-cookie'
        assert 'foreign' not in session.cookies
        return profile(200, SETTINGS)

    with auth.source_login_with_retry(login, 'source', 'password'):
        pass
    blob = encrypted_cache.path.read_bytes()
    assert b'synthetic-private-cookie' not in blob
    new_runner = tmp_path / 'new-runner'
    new_runner.mkdir()
    (new_runner / encrypted_cache.path.name).write_bytes(blob)
    monkeypatch.setenv('SDILEJ_SESSION_CACHE_DIR', str(new_runner))
    monkeypatch.setattr(requests.Session, 'get', get)
    with auth.source_login_with_retry(login, 'source', 'password') as session:
        assert session.source_session_restored
        assert source_access.check(session) == 'active'
    assert calls == ['login', 'probe']
    assert 'synthetic-private-cookie' not in capsys.readouterr().out


@pytest.mark.parametrize('status,location', [(401, None), (302, '/prihlasit?next=settings')])
def test_expired_cookie_logs_in_once_and_replaces_snapshot(encrypted_cache, monkeypatch, status, location):
    with signed_in() as old:
        encrypted_cache.save(old)
    monkeypatch.setattr(requests.Session, 'get', lambda *_args, **_kw: profile(status, location=location))
    logins = []

    def login(*_):
        logins.append(1)
        return signed_in('replacement')

    with auth.source_login_with_retry(login, 'source', 'password'):
        pass
    with requests.Session() as restored:
        assert encrypted_cache.load(restored)
        assert restored.cookies['SDILEJ'] == 'replacement'
    assert logins == [1]


@pytest.mark.parametrize('status', [403, 429, 503])
def test_probe_failure_keeps_snapshot_and_never_resubmits_credentials(encrypted_cache, monkeypatch, status):
    with signed_in() as session:
        encrypted_cache.save(session)
    before = encrypted_cache.path.read_bytes()
    monkeypatch.setattr(requests.Session, 'get', lambda *_args, **_kw: profile(status))
    with pytest.raises(requests.HTTPError) as error:
        auth.source_login_with_retry(lambda *_: pytest.fail('Unexpected credential POST'), 'source', 'password')
    assert error.value.response.status_code == status
    assert encrypted_cache.path.read_bytes() == before


def test_ambiguous_html_never_resubmits_credentials(encrypted_cache, monkeypatch):
    with signed_in() as session:
        encrypted_cache.save(session)
    monkeypatch.setattr(requests.Session, 'get', lambda *_args, **_kw: profile(200, '<h1>Unavailable</h1>'))
    with pytest.raises(SdilejError, match='inconclusive'):
        auth.source_login_with_retry(lambda *_: pytest.fail('Unexpected credential POST'), 'source', 'password')


def test_account_or_password_change_cannot_load_another_snapshot(encrypted_cache, monkeypatch):
    with signed_in() as session:
        encrypted_cache.save(session)
    monkeypatch.setattr(requests.Session, 'get', lambda *_args, **_kw: pytest.fail('Unexpected session probe'))
    observed = []

    def login(email, password):
        observed.append((email, password))
        return signed_in('new-account-cookie')

    for email, password in [('source', 'new-password'), ('other', 'password')]:
        with auth.source_login_with_retry(login, email, password):
            pass
    assert observed == [('source', 'new-password'), ('other', 'password')]
    assert len(list(encrypted_cache.directory.glob('*.fernet'))) == 3


def test_corrupt_and_locally_expired_cookies_are_not_sent(encrypted_cache):
    encrypted_cache.path.write_bytes(b'corrupt')
    with requests.Session() as session:
        assert not encrypted_cache.load(session)
    with signed_in() as session:
        cookie = next(iter(session.cookies))
        cookie.expires = int(time.time()) - 1
        encrypted_cache.save(session)
    assert encrypted_cache.path.read_bytes() == b'corrupt'
