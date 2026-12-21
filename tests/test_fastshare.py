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
from sdilej_serialy.episodes import episode_match
from sdilej_serialy.models import Episode
from sdilej_serialy.search_health import SearchCircuit, SearchUnavailable
from sdilej_serialy.source_detail import MissingSourceDetail

HASH = '0123456789abcdef0123456789abcdef'
OTHER_HASH = 'fedcba9876543210fedcba9876543210'
EPISODE = Episode(1, 77, 'Naše planeta', 'Our Planet', 1, 2)


def candidate(identifier='7009134', title='Planet.Earth.II.2016.S01E06.1080p.mkv'):
    return Candidate(source_id=f'fs-{identifier}', url=f'https://fastshare.cloud/{identifier}/file.mkv', title=title)


def api_row(identifier='7009134', *, host='data4.fastshare.cloud', filename='Our.Planet.2019.S01E02.1080p.mkv'):
    return {'id': identifier, 'filename': filename, 'url': 'our-planet-s01e02.mkv',
            'download_url': f'https://{host}/download.php?id={identifier}',
            'data': {'unit': 'B', 'value': '1938027638'}, 'resolution': '1920x1080',
            'duration_f': '53:40', 'duration': {'unit': 's', 'value': '3220'}}


def test_original_is_built_from_the_api_data_host_never_a_web_page_or_player():
    # The detail page hides download links from foreign visitors (a GitHub
    # runner saw neither links nor a player), and MKV players stream a
    # re-encoded MP4. The data host serves the authenticated original anywhere.
    rows, pages, hosts = fastshare.parse_search_payload({'search': {'total_pages': 1, 'file': [
        api_row(), api_row('13411377', host='data.fastshare.cloud')]}})
    assert hosts == {'7009134': 'data4.fastshare.cloud', '13411377': 'data.fastshare.cloud'}
    assert fastshare.original_url(hosts['7009134'], '7009134', OTHER_HASH) == (
        f'https://data4.fastshare.cloud/download.php?id=7009134&session={OTHER_HASH}')
    assert (rows[0].title, rows[0].width, rows[0].height, rows[0].duration_sec) == (
        'Our.Planet.2019.S01E02.1080p.mkv', 1920, 1080, 3220)


@pytest.mark.parametrize('row', [
    api_row(host='data4.fastshare.cloud.evil.test'),                                      # foreign host
    dict(api_row(), download_url='http://data4.fastshare.cloud/download.php?id=7009134'),  # plaintext
    dict(api_row(), download_url='https://data4.fastshare.cloud/download.php?id=999'),     # another file
    dict(api_row(), download_url='https://stream3.fastshare.cloud/download.php?id=7009134'),  # transcode host
    dict(api_row(), download_url=None),
])
def test_rows_without_a_valid_data_host_for_the_same_file_are_dropped(row):
    rows, _, hosts = fastshare.parse_search_payload({'search': {'file': [row]}})
    assert rows == [] and hosts == {}


@pytest.mark.parametrize('host,identifier,session_hash', [
    ('evil.test', '7009134', HASH), ('data4.fastshare.cloud', '70x', HASH),
    ('data4.fastshare.cloud', '7009134', 'not-a-hash')])
def test_original_url_requires_data_host_numeric_id_and_session(host, identifier, session_hash):
    with pytest.raises(fastshare.FastShareError):
        fastshare.original_url(host, identifier, session_hash)


def test_search_payload_keeps_stable_detail_urls_and_drops_api_download_links():
    payload = {'search': {'total_pages': 3, 'file': [
        dict(api_row(filename='Planet &amp; Earth S01E06.mkv'), url='planet-earth-s01e06.mkv',
             resolution='1080p', duration={'value': '3519'}),
        {'id': 'x', 'filename': 'bad', 'url': 'bad'},
    ]}}
    rows, pages, _ = fastshare.parse_search_payload(payload, query='q')
    assert pages == 3 and len(rows) == 1
    row = rows[0]
    assert (row.source_id, row.url, row.title) == (
        'fs-7009134', 'https://fastshare.cloud/7009134/planet-earth-s01e06.mkv', 'Planet & Earth S01E06.mkv')
    assert (row.size_bytes, row.width, row.height, row.duration_sec) == (1938027638, 1920, 1080, 3519)
    assert 'download.php' not in json.dumps(row.to_dict())
    single, _, _ = fastshare.parse_search_payload({'search': {'file': payload['search']['file'][0]}})
    assert [c.source_id for c in single] == ['fs-7009134']
    with pytest.raises(fastshare.FastShareError):
        fastshare.parse_search_payload({'error': 'x'})


def test_lookup_term_is_the_file_name_without_its_extension():
    # The API finds an upload by its name; a name with the extension finds nothing.
    assert fastshare.lookup_term(candidate(title='Our planet (2019) s01e01 CZ.mkv')) == 'Our planet (2019) s01e01 CZ'
    assert fastshare.lookup_term(candidate(title='Our planet s01e01 v1.0 CZ')) == 'Our planet s01e01 v1.0 CZ'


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


def test_rejected_login_pauses_every_further_attempt_for_an_hour(tmp_path, monkeypatch):
    calls = []

    def rejected(email, password):
        calls.append(email)
        raise fastshare.FastShareLoginRejected('FastShare login is locked for too many attempts')

    monkeypatch.setattr(fastshare, 'login', rejected)
    lock = tmp_path / 'lock.json'
    clock = [1000.0]
    kwargs = dict(now=lambda: clock[0], lock_path=lock, pause=lambda _: None)
    with pytest.raises(fastshare.FastShareLoginRejected):
        fastshare_source.login_with_retry('a@test.cz', 'x', **kwargs)
    assert calls == ['a@test.cz']
    # Restarts within the hour do not contact FastShare, which would renew the lock-out.
    clock[0] += 3599
    with pytest.raises(fastshare.FastShareLoginRejected, match='paused'):
        fastshare_source.login_with_retry('a@test.cz', 'x', **kwargs)
    assert calls == ['a@test.cz']
    # Another account is not held back, and the first one may try again after the hour.
    with pytest.raises(fastshare.FastShareLoginRejected):
        fastshare_source.login_with_retry('b@test.cz', 'x', **kwargs)
    clock[0] += 2
    with pytest.raises(fastshare.FastShareLoginRejected):
        fastshare_source.login_with_retry('a@test.cz', 'x', **kwargs)
    assert calls == ['a@test.cz', 'b@test.cz', 'a@test.cz']
    assert 'x' not in lock.read_text() and 'a@test.cz' not in lock.read_text()


def test_lockout_page_is_reported_as_a_rejected_login(monkeypatch):
    lockout = 'Byl překročen maximální počet pokusů o přihlášení. Zkus to znovu za 60 minut.'

    class Locked(FakeLoginSession):
        def post(self, url, data=None, **kwargs):
            return self._response('https://fastshare.cz/login?error=2', lockout)

    monkeypatch.setattr(fastshare.requests, 'Session', lambda: Locked(accepted=False))
    with pytest.raises(fastshare.FastShareLoginRejected, match='locked'):
        fastshare.login('user@test.cz', 'secret')


def test_success_does_not_set_a_pause(tmp_path, monkeypatch):
    session = object()
    monkeypatch.setattr(fastshare, 'login', lambda email, password: session)
    lock = tmp_path / 'lock.json'
    assert fastshare_source.login_with_retry('a@test.cz', 'x', lock_path=lock) is session
    assert not lock.exists()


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
        return pages(query, page), 99, {}
    monkeypatch.setattr(provider, '_api_search', search)
    return provider, calls


def test_search_keeps_only_matching_episodes_and_caps_pagination(monkeypatch):
    def pages(query, page):
        return [Candidate(source_id=f'fs-{page}', url=f'https://fastshare.cloud/{page}/a', title='Our Planet S01E02.mkv'),
                Candidate(source_id=f'fs-9{page}', url=f'https://fastshare.cloud/9{page}/a', title='Our Planet S01E03.mkv')]
    provider, calls = provider_with_pages(pages, monkeypatch=monkeypatch)
    found = provider.search(EPISODE)
    assert {c.source_id for c in found} == {f'fs-{p}' for p in range(1, fastshare_source.MAX_CODE_PAGES + 1)}
    # Queries are sent in the accent-free form the API matches.
    for title in ('Nase planeta', 'Our Planet'):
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


class ApiSession(requests.Session):
    """Answers FastShare API searches; any web page request is a test failure."""

    def __init__(self, value, rows):
        super().__init__()
        self.cookies.set('FASTSHARE', value, domain='fastshare.cz')
        self.rows, self.queries = rows, []

    def get(self, url, params=None, **kwargs):
        assert url == fastshare.API_URL, 'detail pages are not used for originals'
        self.queries.append(dict(params))
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({'search': {'total_pages': 1, 'file': self.rows}}).encode()
        return response


def test_inspection_uses_the_host_from_this_workers_search_without_a_page_request():
    session = ApiSession(HASH, [api_row()])
    provider = FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0)
    provider._api_search('Our Planet S01E02', 1)
    detail = provider._original_detail(candidate())
    assert detail.download_url == f'https://data4.fastshare.cloud/download.php?id=7009134&session={HASH}'
    assert detail.sample_url == detail.download_url and len(session.queries) == 1


def test_transfer_refresh_finds_the_saved_upload_by_name_with_the_workers_own_session():
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    other = ApiSession(OTHER_HASH, [api_row('5'), api_row()])
    fresh = provider.refresh(candidate(title='Our.Planet.2019.S01E02.1080p.mkv'), session=other)
    assert fresh.download_url == f'https://data4.fastshare.cloud/download.php?id=7009134&session={OTHER_HASH}'
    assert [(q['term'], q['hash']) for q in other.queries] == [('Our Planet 2019 S01E02 1080p', OTHER_HASH)]


def test_search_records_the_data_host_and_transfer_uses_it_without_any_search():
    searcher = FastShareEpisodeProvider(ApiSession(HASH, [api_row()]), detector=object(), request_gap_seconds=0)
    found, _ = searcher._memo_search('Our Planet S01E02', 1)
    stored = Candidate.from_dict(found[0].to_dict())  # what the preparation persists
    assert stored.data_host == 'data4.fastshare.cloud'
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    other = ApiSession(OTHER_HASH, [])  # the file is not listed any more: a name lookup would fail
    fresh = provider.refresh(stored, session=other)
    assert fresh.download_url == f'https://data4.fastshare.cloud/download.php?id=7009134&session={OTHER_HASH}'
    assert other.queries == []


def test_invalid_stored_host_falls_back_to_the_name_lookup():
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    other = ApiSession(OTHER_HASH, [api_row()])
    stale = candidate()
    stale.data_host = 'evil.example.com/x'
    fresh = provider.refresh(stale, session=other)
    assert 'data4.fastshare.cloud' in fresh.download_url and len(other.queries) == 1


def test_upload_no_longer_listed_is_a_missing_detail_for_that_source_only():
    provider = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    other = ApiSession(HASH, [api_row('5')])
    with pytest.raises(MissingSourceDetail) as error:
        provider.refresh(candidate(), session=other)
    assert error.value.evidence['source_id'] == 'fs-7009134'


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


def test_search_terms_are_accent_free_because_the_api_finds_nothing_with_diacritics():
    assert fastshare.search_term('Zázračná planeta  S01E05') == 'Zazracna planeta S01E05'
    assert fastshare.search_term('Místo činu Mnichov - 15. Amnézie') == 'Misto cinu Mnichov - 15 Amnezie'
    assert fastshare.search_term('나를 충전해줘') == fastshare.search_term('나를 충전해줘')  # non-Latin stays searchable


def test_search_terms_split_dotted_file_names_and_drop_apostrophes_because_the_api_matches_whole_words():
    # Production: "Dexter.Vzkriseni.S02E07.Hra zacina" found 0 files, so the
    # prepared upload could not be found again at transfer time.
    assert fastshare.search_term('Dexter.Vzkříšení.S02E07.Hra začíná') == 'Dexter Vzkriseni S02E07 Hra zacina'
    assert fastshare.search_term("Grey's Anatomy S01E01") == 'Greys Anatomy S01E01'
    assert fastshare.search_term('Grey\u2019s Anatomy') == 'Greys Anatomy'
    assert fastshare.search_term('Mr. Robot S01E01') == 'Mr Robot S01E01'


def test_transfer_lookup_finds_an_upload_with_a_dotted_file_name_again():
    name = 'Dexter.Vzkříšení.S02E07.Hra začíná.mkv'
    worker = ApiSession(OTHER_HASH, [api_row('35761027', filename=name)])
    provider = FastShareEpisodeProvider(ApiSession(HASH, []), detector=object(), request_gap_seconds=0)
    refreshed = provider.refresh(candidate('35761027', title=name), session=worker)
    assert [q['term'] for q in worker.queries] == ['Dexter Vzkriseni S02E07 Hra zacina']
    assert 'id=35761027' in refreshed.download_url


def test_discovery_and_transfer_lookup_send_accent_free_queries_and_still_match_accented_titles():
    episode = Episode(1, 998, 'Zázračná planeta', 'Zazracna planeta', 1, 5)
    session = ApiSession(HASH, [api_row(filename='Zazracna planeta S01E05 Plane CZ.mkv')])
    provider = FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0)
    found = provider.search(episode)
    assert [c.source_id for c in found] == ['fs-7009134']
    # Aliases differing only in accents are one query each, never re-sent.
    assert [q['term'] for q in session.queries] == ['Zazracna planeta S01E05', 'Zazracna planeta']
    worker = ApiSession(OTHER_HASH, [api_row('26320949', filename='Zázračná planeta II - 05 Pláně.mkv')])
    provider.refresh(candidate('26320949', title='Zázračná planeta II - 05 Pláně.mkv'), session=worker)
    assert [q['term'] for q in worker.queries] == ['Zazracna planeta II - 05 Plane']


SPLIT_NAME = 'Jak Dostat Tatí​nka Do Polepš​ovny S01E01.mp4'


class TermApiSession(ApiSession):
    """Finds rows only for the exact terms the live index answers."""

    def __init__(self, value, rows_by_term):
        super().__init__(value, [])
        self.rows_by_term = rows_by_term

    def get(self, url, params=None, **kwargs):
        self.rows = self.rows_by_term.get(params['term'], [])
        return super().get(url, params=params, **kwargs)


def test_split_search_term_breaks_words_where_the_index_split_an_accented_letter():
    # fs-35773650 "Jak Dostat Tatí​nka Do Polepš​ovny_1978​_.mp4" is found
    # live only by "Jak dostat tati nka do poleps ovny"; the folded query finds 0.
    assert fastshare.search_terms('Jak dostat tatínka do polepšovny') == [
        'Jak dostat tatinka do polepsovny', 'Jak dostat tati nka do poleps ovny']
    assert fastshare.search_terms('Dexter Resurrection S02E07') == ['Dexter Resurrection S02E07']
    assert fastshare.search_term('Tatí​nka') == 'Tatinka'


def test_split_word_upload_matches_the_episode_after_invisible_characters_are_dropped():
    episode = Episode(1, 996, 'Jak dostat tatínka do polepšovny', 'Jak dostat tatinka do polepsovny', 1, 1)
    assert episode_match(episode, SPLIT_NAME)[0] == MatchTier.STRONG


def test_discovery_retries_with_split_words_only_when_the_folded_queries_find_nothing():
    episode = Episode(1, 996, 'Jak dostat tatínka do polepšovny', 'Jak dostat tatinka do polepsovny', 1, 1)
    row = api_row('35773650', filename=SPLIT_NAME)
    session = TermApiSession(HASH, {'Jak dostat tati nka do poleps ovny S01E01': [row]})
    provider = FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0)
    assert [c.source_id for c in provider.search(episode)] == ['fs-35773650']
    assert [q['term'] for q in session.queries] == [
        'Jak dostat tatinka do polepsovny S01E01', 'Jak dostat tatinka do polepsovny',
        'Jak dostat tati nka do poleps ovny S01E01', 'Jak dostat tati nka do poleps ovny']
    # A folded hit needs no split queries.
    session = TermApiSession(HASH, {'Jak dostat tatinka do polepsovny S01E01': [row]})
    FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0).search(episode)
    assert [q['term'] for q in session.queries] == [
        'Jak dostat tatinka do polepsovny S01E01', 'Jak dostat tatinka do polepsovny']


def test_transfer_lookup_finds_a_split_word_upload_again():
    row = api_row('35773650', filename=SPLIT_NAME)
    worker = TermApiSession(OTHER_HASH, {'Jak Dostat Tati nka Do Poleps ovny S01E01': [row]})
    provider = FastShareEpisodeProvider(ApiSession(HASH, []), detector=object(), request_gap_seconds=0)
    refreshed = provider.refresh(candidate('35773650', title=SPLIT_NAME), session=worker)
    assert [q['term'] for q in worker.queries] == [
        'Jak Dostat Tatinka Do Polepsovny S01E01', 'Jak Dostat Tati nka Do Poleps ovny S01E01']
    assert 'id=35773650' in refreshed.download_url


ARABELA = Episode(1, 195, 'Arabela', 'Arabela', 1, 14, runtime_min=29, season_count=1, season_size=26)


def test_seasonless_queries_find_an_upload_named_arabela_e14():
    # Preparation searched only "Arabela S01E14" and "Arabela" and recorded
    # no_matches; the user found the upload by searching "arabela e14".
    row = api_row('31005451', filename='Arabela E14 CZ 1080p.mkv')
    session = TermApiSession(HASH, {'Arabela e14': [row]})
    provider = FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0)
    assert [c.source_id for c in provider.search(ARABELA)] == ['fs-31005451']
    assert [q['term'] for q in session.queries] == ['Arabela S01E14', 'Arabela', 'Arabela e14']
    # Every form a single-season release uses, one page each, after nothing else matched.
    session = TermApiSession(HASH, {})
    FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0).search(
        Episode(1, 195, 'Arabela', 'Arabela', 1, 4, season_count=1, season_size=26))
    assert [q['term'] for q in session.queries] == [
        'Arabela S01E04', 'Arabela', 'Arabela e04', 'Arabela 04', 'Arabela e4', 'Arabela 4']
    assert all(q.get('page', 1) == 1 for q in session.queries[2:])


def test_seasonless_queries_are_not_sent_when_a_coded_query_matched_or_the_series_has_more_seasons():
    row = api_row('31005452', filename='Arabela S01E14.mkv')
    session = TermApiSession(HASH, {'Arabela S01E14': [row]})
    FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0).search(ARABELA)
    assert [q['term'] for q in session.queries] == ['Arabela S01E14', 'Arabela']
    session = TermApiSession(HASH, {})
    FastShareEpisodeProvider(session, detector=object(), request_gap_seconds=0).search(
        Episode(1, 3911, 'Zapadákov', 'Northern Exposure', 1, 1, season_count=6, season_size=8))
    assert not any(q['term'].endswith((' e01', ' 01')) for q in session.queries)


def test_search_term_drops_bullets_and_brackets_that_the_index_never_matches():
    assert fastshare.search_term('Ženatý se závazky • S06E01 • Peggy je těhotná - 1. část') == (
        'Zenaty se zavazky S06E01 Peggy je tehotna - 1 cast')
    assert fastshare.search_term('Chicago P.D. S08E01 (150) (2020 HD)') == 'Chicago P D S08E01 150 2020 HD'
    assert fastshare.search_term('Neviditelný nepřítel (SƊ)') == 'Neviditelny nepritel S'
