"""FastShare source: parsing, session-bound originals and provider routing."""
from types import SimpleNamespace
import json

import pytest
import requests
from sdilej_serialy import fastshare_source, replenish, source_access, supervise
from sdilej_serialy.fastshare_source import (FASTSHARE, SDILEJ, FastShareEpisodeProvider,
                                             configured_source, preparation_path, source_kind)
from sdilej_serialy.media import fastshare
from sdilej_serialy.media.models import Candidate, LanguageTier, MatchTier
from sdilej_serialy.models import Episode
from sdilej_serialy.search_health import SearchCircuit, SearchUnavailable
from sdilej_serialy.source_detail import MissingSourceDetail

HASH = '0123456789abcdef0123456789abcdef'
OTHER_HASH = 'fedcba9876543210fedcba9876543210'
EPISODE = Episode(1, 77, 'Naše planeta', 'Our Planet', 1, 2)


def candidate(identifier='7009134', title='Planet.Earth.II.2016.S01E06.1080p.mkv'):
    return Candidate(source_id=f'fs-{identifier}', url=f'https://fastshare.cloud/{identifier}/file.mkv', title=title)


def detail_page(identifier='7009134', *, player=True, data_host='data4.fastshare.cloud', extra=''):
    source = (f'<video id="player"><source src="https://stream3.fastshare.cloud/download.php?id={identifier}'
              f'&stream=1&session={HASH}&file.mkv&enc=enc_{identifier}_c164bdbf.mp4" type="video/mp4"></video>'
              if player else '')
    return f'''<html><body><a href="/user">Odhlásit se</a>
    <h1 title="Our.Planet.2019.S01E02.1080p.mkv">Our.Planet.2019.S01E02...</h1>{source}{extra}
    <a href="http://{data_host}/download.php?id={identifier}&file.mkv">RYCHLÉ STAŽENÍ</a>
    <a href="https://{data_host}/download.php?id={identifier}&file.mkv">RYCHLÉ STAŽENÍ</a>
    <p>Rozlišení: 1920x1080 Délka: 53:40 Audio stopy: česky</p></body></html>'''


def test_original_is_the_data_host_download_never_the_transcoded_player_stream():
    detail = fastshare.parse_detail_html(detail_page(), candidate(), session_hash=OTHER_HASH)
    # MKV players stream a re-encoded MP4 (HTTP 402 for some files); the relay
    # must read the uploaded original, bound to the session that fetched it.
    assert detail.download_url == f'https://data4.fastshare.cloud/download.php?id=7009134&session={OTHER_HASH}'
    assert detail.sample_url == detail.download_url
    assert (detail.title, detail.width, detail.height, detail.duration_sec) == (
        'Our.Planet.2019.S01E02.1080p.mkv', 1920, 1080, 3220)
    assert detail.mime_type == 'video/matroska'


def test_page_without_player_still_yields_the_original_on_an_unnumbered_data_host():
    page = detail_page('13411377', player=False, data_host='data.fastshare.cloud')
    detail = fastshare.parse_detail_html(page, candidate('13411377'), session_hash=HASH)
    assert detail.download_url == f'https://data.fastshare.cloud/download.php?id=13411377&session={HASH}'


@pytest.mark.parametrize('page,session_hash', [
    (detail_page('999'), HASH),                                      # links of another file
    (detail_page(data_host='data4.fastshare.cloud.evil.test'), HASH),  # foreign host
    (detail_page(), 'not-a-hash'),                                   # no usable session
    (detail_page().replace('https://data4', 'http://data4'), HASH),  # plaintext only
])
def test_original_link_requires_matching_file_https_data_host_and_session(page, session_hash):
    with pytest.raises(fastshare.FastShareError):
        fastshare.parse_detail_html(page, candidate(), session_hash=session_hash)


def test_deleted_upload_still_listed_by_search_is_a_missing_detail_for_that_source():
    page = '<a>Odhlásit se</a><h1>Tento soubor již není dostupný</h1>'
    with pytest.raises(MissingSourceDetail) as error:
        fastshare.parse_detail_html(page, candidate(), session_hash=HASH)
    assert error.value.evidence['source_id'] == 'fs-7009134'


def test_logged_out_detail_is_rejected():
    with pytest.raises(fastshare.FastShareError, match='not logged in'):
        fastshare.parse_detail_html(detail_page().replace('Odhlásit se', ''), candidate(), session_hash=HASH)


def test_search_payload_keeps_stable_detail_urls_and_drops_api_download_links():
    payload = {'search': {'total_pages': 3, 'file': [
        {'id': '7009134', 'filename': 'Planet &amp; Earth S01E06.mkv', 'url': 'planet-earth-s01e06.mkv',
         'download': f'https://data4.fastshare.cloud/download.php?id=7009134&session={HASH}',
         'data': {'value': '1938027638'}, 'resolution': '1080p', 'duration': {'value': '3519'}},
        {'id': 'x', 'filename': 'bad', 'url': 'bad'},
    ]}}
    rows, pages = fastshare.parse_search_payload(payload, query='q')
    assert pages == 3 and len(rows) == 1
    row = rows[0]
    assert (row.source_id, row.url, row.title) == (
        'fs-7009134', 'https://fastshare.cloud/7009134/planet-earth-s01e06.mkv', 'Planet & Earth S01E06.mkv')
    assert (row.size_bytes, row.width, row.height, row.duration_sec) == (1938027638, 1920, 1080, 3519)
    assert HASH not in json.dumps(row.to_dict())
    single, _ = fastshare.parse_search_payload({'search': {'file': payload['search']['file'][0]}})
    assert [c.source_id for c in single] == ['fs-7009134']
    with pytest.raises(fastshare.FastShareError):
        fastshare.parse_search_payload({'error': 'x'})


@pytest.mark.parametrize('html,expected', [
    ('<p>Neomezené stahování: Aktivní</p>', 'active'),
    ('<p>Neomezené stahování : Neaktivní</p>', 'inactive'),
    ('<p>NEOMEZENÉ STAHOVÁNÍ</p><p>Aktivní</p>', 'unknown'),
])
def test_entitlement_requires_the_explicit_unlimited_status(html, expected):
    assert fastshare.entitlement(html) == expected


def test_session_hash_requires_exactly_one_valid_session_cookie():
    session = requests.Session()
    with pytest.raises(fastshare.FastShareError):
        fastshare.session_hash(session)
    session.cookies.set('FASTSHARE', HASH, domain='fastshare.cz')
    assert fastshare.session_hash(session) == HASH
    session.cookies.set('FASTSHARE', OTHER_HASH, domain='fastshare.cloud')
    with pytest.raises(fastshare.FastShareError):
        fastshare.session_hash(session)


class FakeLoginSession(requests.Session):
    def __init__(self, accepted=True):
        super().__init__()
        self.accepted = accepted
        self.requests = []

    def _response(self, url, text):
        response = requests.Response()
        response.status_code, response.url, response._content = 200, url, text.encode()
        return response

    def get(self, url, **kwargs):
        self.requests.append(('GET', url, kwargs.get('params')))
        return self._response(url, '<form>login</form>')

    def post(self, url, data=None, **kwargs):
        self.requests.append(('POST', url, data))
        if not self.accepted:
            return self._response('https://fastshare.cz/login', '<form>login</form>')
        self.cookies.set('FASTSHARE', HASH, domain='fastshare.cz')
        return self._response('https://fastshare.cz/user', 'Odhlásit Neomezené stahování: Aktivní')


def test_login_posts_the_form_and_keeps_credentials_out_of_urls(monkeypatch):
    session = FakeLoginSession()
    monkeypatch.setattr(fastshare.requests, 'Session', lambda: session)
    assert fastshare.login('user@test.cz', 'secret') is session
    assert ('POST', fastshare.LOGIN_POST_URL, {'login': 'user@test.cz', 'heslo': 'secret'}) in session.requests
    assert all('secret' not in str(url) for _, url, _ in session.requests)
    assert fastshare.account_status(session) == 'active'


def test_rejected_login_is_an_error_and_closes_the_session(monkeypatch):
    session = FakeLoginSession(accepted=False)
    closed = []
    session.close = lambda: closed.append(True)
    monkeypatch.setattr(fastshare.requests, 'Session', lambda: session)
    with pytest.raises(fastshare.FastShareError, match='not accepted'):
        fastshare.login('user@test.cz', 'secret')
    assert closed == [True]


def test_source_kind_routes_rows_by_selected_source():
    assert source_kind({'selected': candidate().to_dict()}) == FASTSHARE
    assert source_kind({'selected': {'source_id': '123', 'url': 'https://sdilej.cz/123/x'}}) == SDILEJ
    assert source_kind(candidate()) == FASTSHARE


def logged_in_session(value=HASH):
    session = requests.Session()
    session.cookies.set('FASTSHARE', value, domain='fastshare.cz')
    return session


def provider_with_pages(pages, *, monkeypatch):
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    calls = []

    def search(query, page):
        calls.append((query, page))
        return pages(query, page), 99
    monkeypatch.setattr(provider, '_api_search', search)
    return provider, calls


def test_search_keeps_only_matching_episodes_and_caps_pagination(monkeypatch):
    def pages(query, page):
        return [Candidate(source_id=f'fs-{page}', url=f'https://fastshare.cloud/{page}/a', title='Our Planet S01E02.mkv'),
                Candidate(source_id=f'fs-9{page}', url=f'https://fastshare.cloud/9{page}/a', title='Our Planet S01E03.mkv')]
    provider, calls = provider_with_pages(pages, monkeypatch=monkeypatch)
    found = provider.search(EPISODE)
    assert {c.source_id for c in found} == {f'fs-{p}' for p in range(1, fastshare_source.MAX_CODE_PAGES + 1)}
    for title in ('Naše planeta', 'Our Planet'):
        assert [p for q, p in calls if q == f'{title} S01E02'] == list(range(1, fastshare_source.MAX_CODE_PAGES + 1))
        assert [p for q, p in calls if q == title] == list(range(1, fastshare_source.MAX_TITLE_PAGES + 1))


def test_rate_limited_search_records_endpoint_without_session_hash():
    circuit = SearchCircuit()
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0,
                                        search_circuit=circuit, session_factory=logged_in_session)
    limited = requests.Response()
    limited.status_code = 429
    provider.session.get = lambda *a, **k: limited
    with pytest.raises(SearchUnavailable):
        provider._api_search('Our Planet S01E02', 1)
    assert HASH not in json.dumps(circuit.snapshot(), default=str)


def test_detail_link_uses_the_session_that_fetched_the_page(monkeypatch):
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    other = logged_in_session(OTHER_HASH)
    page = requests.Response()
    page.status_code, page._content = 200, detail_page().encode()
    other.get = lambda *a, **k: page
    fresh = provider.refresh(candidate(), session=other)
    assert fresh.download_url.endswith(f'session={OTHER_HASH}')


@pytest.mark.parametrize('tier,expected', [(LanguageTier.CZECH_AUDIO, 'fs-1'), (LanguageTier.FOREIGN_AUDIO, None), (LanguageTier.SLOVAK_AUDIO, None)])
def test_discovery_publishes_only_czech_audio(monkeypatch, tier, expected):
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    found = Candidate(source_id='fs-1', url='https://fastshare.cloud/1/a', title='a', language_tier=tier,
                      match_tier=MatchTier.STRONG)
    monkeypatch.setattr(fastshare_source.EpisodeSourceProvider, 'discover', lambda self, episode: found)
    result = provider.discover(EPISODE)
    assert (result.source_id if result else None) == expected
    if expected is None:
        assert provider.last_outcome == 'verified_non_czech'


def test_configured_source_defaults_to_sdilej_and_rejects_unknown_sources(tmp_path):
    assert configured_source({}) == SDILEJ
    assert configured_source({'SOURCE_PROVIDER': 'fastshare'}) == FASTSHARE
    with pytest.raises(ValueError):
        configured_source({'SOURCE_PROVIDER': 'other'})
    assert preparation_path(tmp_path, 'state', SDILEJ) == tmp_path / 'state/reserve-preparation.json'
    assert preparation_path(tmp_path, 'state', FASTSHARE) == tmp_path / 'state/fastshare-preparation.json'


def test_fastshare_preparation_state_and_reports_are_tracked_by_git():
    from pathlib import Path
    import subprocess
    root = Path(__file__).resolve().parents[1]
    paths = [str(preparation_path(root, name, FASTSHARE).relative_to(root))
             for name in ('manifest', 'state', 'report', 'access')]
    ignored = subprocess.run(['git', 'check-ignore', *paths], cwd=root, capture_output=True, text=True)
    assert ignored.stdout == ''


def test_fastshare_access_check_needs_no_sdilej_cooldown_and_requires_active_entitlement(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('SOURCE_PROVIDER', 'fastshare')
    monkeypatch.setenv('FASTSHARE_EMAIL', 'user@test.cz')
    monkeypatch.setenv('FASTSHARE_PASSWORD', 'secret')
    monkeypatch.delenv('GITHUB_OUTPUT', raising=False)
    monkeypatch.setattr(source_access, 'persist_source_checkpoint', lambda *_: None)
    monkeypatch.setattr(source_access, 'source_login_deadline',
                        lambda *a, **k: pytest.fail('FastShare must not read the Sdilej cooldown'), raising=False)
    (tmp_path / 'reports').mkdir()
    for status in ('active', 'inactive'):
        session = logged_in_session()
        session.source_settings_html = f'Odhlásit Neomezené stahování: {"Aktivní" if status == "active" else "Neaktivní"}'
        monkeypatch.setattr(source_access, 'login_with_retry', lambda *a, s=session: s)
        source_access.main()
        report = json.loads((tmp_path / 'reports/fastshare-access.json').read_text())
        assert (report['source'], report['status'], report['available']) == (FASTSHARE, status, status == 'active')
        assert 'secret' not in json.dumps(report) and HASH not in json.dumps(report)
    assert not (tmp_path / 'reports/source-access.json').exists()


def test_supervisor_ignores_sdilej_cooldown_for_fastshare_discovery(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    now = datetime.now(UTC)
    resume = now + timedelta(minutes=30)
    monkeypatch.setattr('sdilej_serialy.auth.source_login_deadline', lambda *a, **k: resume)
    assert supervise.discovery_resume_at(tmp_path, 'test', now, SDILEJ) == resume
    assert supervise.discovery_resume_at(tmp_path, 'test', now, FASTSHARE) is None
    assert supervise.decision('source', enabled=True, runs=[], now=now,
                              source_resume_at=supervise.discovery_resume_at(tmp_path, 'test', now, FASTSHARE)
                              )['action'] == 'dispatch'
