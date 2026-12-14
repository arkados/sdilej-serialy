"""The Sdilej website answers FORPSI over IPv6 while their IPv4 gets HTTP 403."""
from cryptography.fernet import Fernet
import pytest
import requests

from sdilej_serialy.episodes import EpisodeSourceProvider
from sdilej_serialy.media.sdilej import login
from sdilej_serialy.source_session import SourceSessionCache

WEB = ('https://sdilej.cz/prihlasit', 'https://sdilej.cz/test/s/-6', 'https://www.sdilej.cz/nastaveni')
DEFAULT_ROUTE = (
    'https://data7.sdilej.cz/files/video',
    'https://stream1.sdilej.cz/sdilej_profi.php',
    'https://sdilej.cz.example.test/',
    'https://fastshare.cz/',
    'https://prehraj.to/',
)


def source_address(session, url):
    return session.get_adapter(url).poolmanager.connection_pool_kw.get('source_address')


def assert_routes(session, enabled):
    for url in WEB:
        assert source_address(session, url) == (('::', 0) if enabled else None), url
    for url in DEFAULT_ROUTE:
        assert source_address(session, url) is None, url
    assert 'Mozilla' in session.headers['User-Agent']


def ok(url, html=''):
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response._content = html.encode()
    return response


@pytest.mark.parametrize('enabled', [False, True])
def test_login_restore_and_workers_reach_only_the_website_over_ipv6(monkeypatch, tmp_path, enabled):
    monkeypatch.setenv('SDILEJ_WEB_IPV6', str(int(enabled)))
    seen = []

    def get(session, url, **kwargs):
        seen.append(source_address(session, url))
        return ok(url, '<div class="settings-card"></div>')

    def post(session, url, **kwargs):
        seen.append(source_address(session, url))
        session.cookies.set('SDILEJ', 'synthetic-cookie', domain='sdilej.cz', secure=True)
        return ok(url)

    monkeypatch.setattr(requests.Session, 'get', get)
    monkeypatch.setattr(requests.Session, 'post', post)

    signed_in = login('user@example.test', 'mock-password')
    assert_routes(signed_in, enabled)

    cache = SourceSessionCache(tmp_path, Fernet.generate_key().decode(), 'source', 'password')
    cache.save(signed_in)
    restored = cache.restore()
    assert restored is not None
    assert_routes(restored, enabled)

    worker = EpisodeSourceProvider(restored).fork_worker().session
    assert_routes(worker, enabled)
    assert worker.cookies['SDILEJ'] == 'synthetic-cookie'

    # Every website request issued above went through the chosen route.
    assert seen and set(seen) == {('::', 0) if enabled else None}
