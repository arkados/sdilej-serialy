"""FastShare.cz as an episode source, reusing Sdilej's identity and audio checks.

Search uses the FastShare JSON API. Every candidate is then held to the same
rules as a Sdilej source: exact series/episode identity, runtime, original
size read from the media endpoint, ffprobe metadata and Whisper-verified
Czech audio. Only a stable public detail URL is persisted. The per-session
link to the original is built from the data host the API names, never from
the detail web page: that page hides download links from foreign visitors
such as GitHub runners, while the data host serves the session anywhere.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from sdilej_serialy.media import fastshare
from sdilej_serialy.media.models import Candidate, LanguageTier, MatchTier
from .quality import ANY_LANGUAGE_POLICY

from dataclasses import replace

from . import lookup
from .episodes import EpisodeSourceProvider, episode_match, series_aliases, single_season
from .models import Episode
from .search_health import SearchUnavailable
from .source_detail import MissingSourceDetail

FASTSHARE = 'fastshare'
SDILEJ = 'sdilej'
SEARCH_PAGE_SIZE = 200
# An exact episode-code query is short. A bare series title is a broad
# relevance-ranked fallback for alternative numbering; bound its cost.
MAX_CODE_PAGES = 5
MAX_TITLE_PAGES = 2
# "Arabela e14" or "Arabela 14": single-season releases often carry no season.
# These queries run only after the coded and bare-title queries found nothing.
MAX_SEASONLESS_PAGES = 1
# Finding one known upload again by its file name needs few results.
LOOKUP_PAGE_SIZE = 50
MAX_LOOKUP_PAGES = 2
# Result pages kept in memory for one run, shared by all workers.
SEARCH_MEMO_LIMIT = 1500
ACCEPTED = (MatchTier.STRONG, MatchTier.SOLID)


class SearchMemo:
    """One request per query form and page in a run, whichever worker asks.

    Episodes of one series send the same bare-title query; the first worker
    fetches a page, every other worker waits for it and reuses the result.
    A failed request is not remembered.
    """

    def __init__(self, limit=SEARCH_MEMO_LIMIT):
        self._lock = threading.Lock()
        self._entries: dict = {}
        self.limit = limit
        self.hits = self.requests = 0

    def get(self, key, compute):
        while True:
            with self._lock:
                entry = self._entries.get(key)
                owner = entry is None
                if owner:
                    entry = self._entries[key] = [threading.Event(), None]
            if owner:
                try:
                    entry[1] = compute()
                except BaseException:
                    with self._lock:
                        self._entries.pop(key, None)
                    raise
                finally:
                    entry[0].set()
                with self._lock:
                    self.requests += 1
                    while len(self._entries) > self.limit:
                        oldest = next(iter(self._entries))
                        if not self._entries[oldest][0].is_set():
                            break
                        del self._entries[oldest]
                return entry[1], False
            entry[0].wait()
            if entry[1] is not None:
                with self._lock:
                    self.hits += 1
                return entry[1], True


def coded_queries(episode: Episode, title: str) -> list[tuple[str, int]]:
    return [(f'{title} {episode.code}', MAX_CODE_PAGES), (title, MAX_TITLE_PAGES)]


def seasonless_queries(episode: Episode, title: str) -> list[tuple[str, int]]:
    """Queries for a release named "Arabela e14", "Arabela 14" or "Arabela 4. dil".

    The API matches whole words, so "e14" or "04" finds files the coded query
    misses, and the bare title ranks them past its page limit. The matcher
    accepts such a name only for a single-season series or with the season in
    words, so other series do not spend these queries.
    """
    if not single_season(episode):
        return []
    number = episode.number
    forms = [f'e{number:02d}', f'{number:02d}'] + ([f'e{number}', f'{number}'] if number < 10 else [])
    return [(f'{title} {form}', MAX_SEASONLESS_PAGES) for form in forms]


def source_kind(source) -> str:
    """Route a queue row, candidate dict or candidate to its source account."""
    selected = source.get('selected', source) if isinstance(source, dict) else source
    return FASTSHARE if fastshare.is_fastshare(selected) else SDILEJ


def separate_accounts(environ):
    return any(f'FASTSHARE_{slot}_EMAIL' in environ for slot in ('A', 'B'))


def credentials(environ=None, *, account=None) -> tuple[str, str]:
    environ = os.environ if environ is None else environ
    if separate_accounts(environ):
        if account is None:
            # Discovery builds a common reserve before target assignment.
            run = environ.get('GITHUB_RUN_ID', '').rsplit('-', 1)[-1]
            account = 'b' if run.isdecimal() and int(run) % 2 == 0 else 'a'
        if account not in ('a', 'b'):
            raise fastshare.FastShareError('Invalid FastShare account')
        prefix = f'FASTSHARE_{account.upper()}_'
        return environ.get(prefix + 'EMAIL', ''), environ.get(prefix + 'PASSWORD', '')
    return environ.get('FASTSHARE_EMAIL', ''), environ.get('FASTSHARE_PASSWORD', '')


LOGIN_REJECTION_PAUSE_SECONDS = 3600


def _lock_path(environ=None):
    environ = os.environ if environ is None else environ
    root = environ.get('SERIALY_STATE_DIR') or os.path.expanduser('~/.cache/sdilej-serialy')
    return Path(root) / 'fastshare-login-lock.json'


def _lock_key(email: str) -> str:
    return hashlib.sha256(email.casefold().encode()).hexdigest()[:16]


def login_lock_remaining(email: str, *, now=time.time, path=None) -> float:
    """Seconds left of the pause after a rejected login of this account."""
    try:
        data = json.loads((path or _lock_path()).read_text())
    except (OSError, ValueError):
        return 0.0
    until = data.get(_lock_key(email)) if isinstance(data, dict) else None
    return max(0.0, float(until) - now()) if isinstance(until, (int, float)) else 0.0


def _lock_login(email: str, *, now=time.time, path=None) -> None:
    path = path or _lock_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    data = {k: v for k, v in (data if isinstance(data, dict) else {}).items()
            if isinstance(v, (int, float)) and v > now()}
    data[_lock_key(email)] = now() + LOGIN_REJECTION_PAUSE_SECONDS
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data))
        os.replace(temporary, path)
    except OSError:
        pass


def login_with_retry(email: str, password: str, *, attempts: int = 3, pause=time.sleep,
                     now=time.time, lock_path=None):
    root = os.environ.get('FASTSHARE_SESSION_DIR')
    if not root or not email or not password:
        return _login(email, password, attempts, pause, now, lock_path)
    directory = Path(root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (_lock_key(email) + '.json')
    with path.with_suffix('.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if login_lock_remaining(email, now=now, path=path.with_suffix('.pause')):
            raise fastshare.FastShareLoginRejected('FastShare authentication paused')
        try:
            saved = json.loads(path.read_text())
            cookie = saved['cookie']
            checked = float(saved['checked'])
            if not isinstance(cookie, str) or not fastshare._SESSION_RE.fullmatch(cookie):
                raise ValueError
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            cookie = None
        session = None
        if cookie:
            session = requests.Session()
            session.headers['User-Agent'] = fastshare.USER_AGENT
            session.cookies.set(fastshare.SESSION_COOKIE, cookie, domain='.fastshare.cz', secure=True)
            session.source_session_restored = True
            if 0 <= now() - checked < 600:
                return session
            try:
                response = session.get(fastshare.ACCOUNT_URL, timeout=30)
                response.raise_for_status()
                if fastshare.LOGGED_IN_MARKER in response.text:
                    session.source_settings_html = response.text
                elif (urlsplit(response.url).path.rstrip('/') == '/login'
                      or 'name="heslo"' in response.text):
                    session.close()
                    session = None
                    path.unlink()
                else:
                    raise fastshare.FastShareError('Cannot verify FastShare session')
            except Exception as error:
                if session is not None:
                    session.close()
                if getattr(getattr(error, 'response', None), 'status_code', None) in (401, 403, 429):
                    _lock_login(email, now=now, path=path.with_suffix('.pause'))
                raise
        if session is None:
            session = _login(email, password, 1, pause, now, path.with_suffix('.pause'))
        data = dict(cookie=fastshare.session_hash(session), checked=now())
        tmp = path.with_suffix('.tmp')
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as stream:
            json.dump(data, stream)
        os.replace(tmp, path)
        return session


def _login(email, password, attempts, pause, now, lock_path):
    """Log in; after a rejection or lock-out stay away for an hour.

    FastShare locks the address out for 60 minutes after repeated failed
    attempts, and every retry by the restarting services renews that lock.
    The pause is shared by all lanes through a file in the state directory.
    """
    remaining = login_lock_remaining(email, now=now, path=lock_path)
    if remaining:
        raise fastshare.FastShareLoginRejected(
            f'FastShare login paused after a rejection, {int(remaining)} s left')
    for attempt in range(attempts):
        try:
            return fastshare.login(email, password)
        except fastshare.FastShareLoginRejected:
            _lock_login(email, now=now, path=lock_path)
            raise
        except requests.RequestException as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if status in (401, 403, 429):
                _lock_login(email, now=now, path=lock_path)
                raise
            if attempt == attempts - 1:
                raise
            pause(5 * 2 ** attempt)


class FastShareEpisodeProvider(EpisodeSourceProvider):
    """Discover Czech-audio FastShare originals; never fall back to other audio."""

    source = FASTSHARE

    @classmethod
    def authenticated(cls, email: str, password: str, **kwargs) -> 'FastShareEpisodeProvider':
        if kwargs.get('search_circuit') is not None:
            kwargs['search_circuit'].wait()
        kwargs.setdefault('request_gap_seconds', 1.0)
        factory = lambda: login_with_retry(email, password)
        return cls(factory(), session_factory=factory, **kwargs)

    accept_any_language = True
    # Fast/slow lanes (see replenish.prepare) are implemented but off: measured
    # over 2 h they cut preparation from 49 to 20 per hour, because audio
    # sampling is the only way to verify most sources and the slow lane drains
    # it no faster than the old single pass.
    fast_slow_lanes = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # file id -> data host from this worker's searches; hosts are public.
        self._data_hosts: dict[str, str] = {}
        self.search_memo = SearchMemo()
        # series_id -> read-only lookup snapshot, installed by the preparation
        # coordinator. None disables the series-wide lookup.
        self.lookup_view = None
        self.last_lookup = None
        self._lookup_reads: list[dict] = []
        # identity -> {source_id: (size, reason)} of files the source registry
        # rejected for good under the current rules; None disables the skip.
        self.registry_rejections = None
        self.last_registry_skipped = 0

    def fork_worker(self):
        worker = super().fork_worker()
        worker.search_memo = self.search_memo
        worker.lookup_view = self.lookup_view
        worker.registry_rejections = self.registry_rejections
        return worker

    def _original_detail(self, candidate: Candidate, session: requests.Session | None = None) -> Candidate:
        session = session or self.session
        identifier = fastshare.file_id(candidate)
        host = (self._data_hosts.get(identifier) or self._stored_host(candidate)
                or self._lookup_host(candidate, session))
        url = fastshare.original_url(host, identifier, fastshare.session_hash(session))
        return replace(candidate, download_url=url, sample_url=url)

    @staticmethod
    def _stored_host(candidate: Candidate) -> str | None:
        """The data host recorded when preparation verified this file, if valid."""
        host = candidate.data_host
        return host if host and fastshare._DATA_HOST_RE.fullmatch(host) else None

    def _lookup_host(self, candidate: Candidate, session: requests.Session) -> str:
        """Find a saved upload again (e.g. at transfer time) by its file name."""
        identifier = fastshare.file_id(candidate)
        for term in fastshare.search_terms(fastshare.lookup_term(candidate)):
            page, pages = 1, 1
            while page <= min(pages, MAX_LOOKUP_PAGES):
                _, pages, hosts = self._api_search(term, page, session=session, page_size=LOOKUP_PAGE_SIZE)
                if identifier in hosts:
                    return hosts[identifier]
                page += 1
        # A deleted upload drops out of search; exclude this source only.
        raise MissingSourceDetail(candidate.source_id)

    def _wait_for_request(self):
        if self.search_health is not None:
            self.search_health.wait()
        if self.request_gate is not None:
            self.request_gate.wait()
        else:
            delay = self.request_gap_seconds - (time.monotonic() - self._last_request)
            if delay > 0:
                time.sleep(delay)

    def _api_search(self, query: str, page: int, *, session: requests.Session | None = None,
                    page_size: int = SEARCH_PAGE_SIZE) -> tuple[list[Candidate], int, dict[str, str]]:
        # An upload worker's own session is not paced by the discovery gate.
        if session is None:
            self._wait_for_request()
        active = session or self.session
        params = dict(process='search', pagination=page_size, term=fastshare.search_term(query), adult=0,
                      hash=fastshare.session_hash(active))
        if page > 1:
            params['page'] = page
        try:
            response = active.get(fastshare.API_URL, params=params, timeout=45)
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if status == 429 and self.search_health is not None:
                # Record the endpoint only: the query string carries the session hash.
                self.search_health.circuit.record_request_limit(fastshare.API_URL, 429)
                self.search_health.circuit.failure()
                raise SearchUnavailable('FastShare request limit requires a quiet window') from error
            raise fastshare.FastShareError('FastShare search request failed') from error
        except ValueError as error:
            raise fastshare.FastShareError('FastShare search returned no JSON') from error
        finally:
            self._last_request = time.monotonic()
        candidates, pages, hosts = fastshare.parse_search_payload(payload, query=query)
        self._data_hosts.update(hosts)
        trace = getattr(self, 'last_search_evidence', [])
        trace.append(dict(path=urlsplit(fastshare.API_URL).path, query_kind='api_search', page=page,
                          parsed_candidates=len(candidates), total_pages=pages))
        self.last_search_evidence = trace[-12:]
        return candidates, pages, hosts

    def _memo_search(self, term: str, page: int) -> tuple[list[Candidate], int]:
        key = (fastshare.search_term(term).casefold(), page)
        (rows, pages, hosts), cached = self.search_memo.get(key, lambda: self._api_search(term, page))
        if cached:
            self._data_hosts.update(hosts)
            trace = getattr(self, 'last_search_evidence', [])
            trace.append(dict(path=urlsplit(fastshare.API_URL).path, query_kind='api_search_shared', page=page,
                              parsed_candidates=len(rows), total_pages=pages))
            self.last_search_evidence = trace[-12:]
        self._lookup_reads = [*self._lookup_reads[-199:], dict(page=page, rows=len(rows), shared=cached)]
        # Callers set match fields; never let them leak into another worker's copy.
        return [replace(row) for row in rows], pages

    def search(self, episode: Episode) -> list[Candidate]:
        candidates: dict[str, Candidate] = {}
        deadline = time.monotonic() + self.discovery_timeout_seconds
        searched: set[str] = set()
        observed: dict[str, dict] = {}
        title_pages: dict[str, int] = {}
        # Uploads indexed with a break after each accent ("tati nka") are
        # only worth the extra queries when the plain form found nothing.
        for form in (fastshare.search_term, fastshare.split_search_term):
            if candidates:
                break
            for stage in (coded_queries, seasonless_queries):
                if candidates:
                    break
                for title in series_aliases(episode):
                    if not title or not title.strip():
                        continue
                    for query, page_limit in stage(episode, title):
                        if candidates and stage is seasonless_queries:
                            # One fallback form that matched is enough.
                            break
                        # Aliases that differ only in accents are one API query.
                        term = form(query)
                        if not term or term.casefold() in searched:
                            continue
                        searched.add(term.casefold())
                        page, pages = 1, 1
                        while page <= min(pages, page_limit):
                            if time.monotonic() >= deadline:
                                raise fastshare.FastShareError('Search did not complete before the deadline')
                            rows, pages = self._memo_search(term, page)
                            for candidate in rows:
                                tier, evidence = episode_match(episode, candidate.title)
                                candidate.match_tier = tier
                                candidate.match_evidence = evidence
                                if tier in ACCEPTED:
                                    candidates.setdefault(candidate.source_id, candidate)
                                self._observe(episode, candidate, observed)
                            page += 1
                        if page_limit == MAX_TITLE_PAGES and stage is coded_queries:
                            title_pages[term] = pages
        # discover() repeats an empty search once; the lookup runs once.
        if self.lookup_view is not None and self.last_lookup is None:
            if not candidates:
                candidates = self._series_lookup(episode, deadline, observed, title_pages)
            else:
                self.last_lookup = self._lookup_result(episode, 'found', observed, {}, True, {})
        return list(candidates.values())

    @staticmethod
    def _observe(episode, candidate, observed):
        if lookup.series_row(episode, candidate.title):
            row = lookup.sanitize_row(candidate)
            if row:
                observed.setdefault(row['source_id'], row)

    def _lookup_result(self, episode, outcome, observed, cursors, complete, detail):
        return dict(revision=lookup.LOOKUP_REVISION, outcome=outcome, complete=complete,
                    rows=list(observed.values())[:lookup.MAX_SERIES_ROWS], cursors=cursors,
                    pages_read=len(self._lookup_reads),
                    requests=sum(not r['shared'] for r in self._lookup_reads),
                    detail={k: v for k, v in detail.items() if k != 'outcome'})

    def _series_lookup(self, episode, deadline, observed, title_pages) -> dict[str, Candidate]:
        """Look for the episode among every file its series has shown so far.

        Rows seen for sibling episodes (this run or earlier runs) are matched
        first; then the bare series title is read a few pages deeper from the
        series cursor. Matching is the ordinary episode matcher.
        """
        view = self.lookup_view(episode.series_id) or {}
        known = {r['source_id']: r for r in view.get('rows', ()) if lookup.safe_row(r)}
        known.update(observed)
        found: dict[str, Candidate] = {}

        def consider(row):
            tier, evidence = episode_match(episode, row['title'])
            if tier in ACCEPTED and row['source_id'] not in found:
                found[row['source_id']] = Candidate(**row, match_tier=tier,
                                                    match_evidence=dict(evidence, lookup='series_rows'))

        for row in known.values():
            consider(row)
        cursors, complete = {}, True
        # Shortened titles ("Dr. House" of "Dr. House: ...") were not searched yet.
        pending = dict(title_pages)
        for title in lookup.harvest_terms(episode):
            term = fastshare.search_term(title)
            if term and term.casefold() not in {t.casefold() for t in pending}:
                pending[term] = None
        for term, total in pending.items():
            if found:
                break
            cursor = (view.get('cursors') or {}).get(term.casefold()) or {}
            page = max(int(cursor.get('next', 0)), MAX_TITLE_PAGES + 1 if total is not None else 1)
            if total is None:
                total = int(cursor.get('total', 1)) if cursor else 1
            read = 0
            while (page <= min(total, lookup.MAX_TERM_PAGES) and read < lookup.RESCUE_PAGES_PER_EPISODE
                   and not found and time.monotonic() < deadline):
                rows, total = self._memo_search(term, page)
                read += 1
                page += 1
                for candidate in rows:
                    self._observe(episode, candidate, observed)
                    row = observed.get(candidate.source_id)
                    if row:
                        known[row['source_id']] = row
                        consider(row)
            cursors[term.casefold()] = dict(next=page, total=total)
            complete = complete and page > min(total, lookup.MAX_TERM_PAGES)
        if found:
            self.last_lookup = self._lookup_result(episode, 'found', observed, cursors, complete, {})
        else:
            verdict = lookup.classify(episode, list(known.values()), complete=complete)
            self.last_lookup = self._lookup_result(episode, verdict['outcome'], observed, cursors, complete, verdict)
        return found

    def discover(self, episode: Episode) -> Candidate | None:
        self.last_lookup = None
        self._lookup_reads = []
        candidate = super().discover(episode)
        if (candidate is not None and candidate.language_tier != LanguageTier.CZECH_AUDIO
                and getattr(candidate, '_language_selection', {}).get('policy') != ANY_LANGUAGE_POLICY):
            # Foreign or Slovak audio is published only through the ranked
            # language policy (Czech dubbing, Czech subtitles, any language).
            self.last_outcome = 'verified_non_czech'
            return None
        return candidate

    def revalidate_saved(self, episode: Episode, candidates: list[Candidate]) -> Candidate | None:
        candidates = [c for c in candidates if fastshare.is_fastshare(c)]
        return super().revalidate_saved(episode, candidates) if candidates else None

    def recheck_stored(self, episode: Episode, candidates: list[Candidate]) -> Candidate | None:
        candidates = [c for c in candidates if fastshare.is_fastshare(c)]
        return super().recheck_stored(episode, candidates) if candidates else None

    def _select_originals(self, episode, candidates, deadline, **options):
        """Skip files the registry already rejected for this episode under the same rules.

        The same file (id and byte size) is not probed or listened to again.
        A changed file, a new matcher or audio revision checks it anew.
        """
        known = self.registry_rejections(episode.identity) if self.registry_rejections else {}
        kept = [c for c in candidates if known.get(c.source_id, (object(),))[0] != c.size_bytes]
        self.last_registry_skipped = len(candidates) - len(kept)
        if candidates and not kept:
            self.last_verdicts = []
            reasons = {known[c.source_id][1] for c in candidates}
            self.last_outcome = 'verified_non_czech' if 'non_czech_audio' in reasons else 'no_acceptable_original'
            return None
        return super()._select_originals(episode, kept, deadline, **options)


PREPARATION_PATHS = {
    SDILEJ: dict(manifest='manifests/selected-episodes.jsonl', state='state/reserve-preparation.json',
                 report='reports/reserve-preparation.json', cache='state/source-evidence-cache.json',
                 access='reports/source-access.json'),
    # FastShare discovery starts its own evidence. Sdilej search misses and
    # selections are not evidence about another catalogue.
    FASTSHARE: dict(manifest='manifests/fastshare-selected-episodes.jsonl',
                    state='state/fastshare-preparation.json',
                    report='reports/fastshare-preparation.json',
                    cache='state/fastshare-evidence-cache.json',
                    access='reports/fastshare-access.json'),
}


def configured_source(environ=None) -> str:
    """The source used for new reserve rows (repository variable SOURCE_PROVIDER)."""
    environ = os.environ if environ is None else environ
    value = (environ.get('SOURCE_PROVIDER') or SDILEJ).strip().lower()
    if value not in PREPARATION_PATHS:
        raise ValueError('Unsupported SOURCE_PROVIDER')
    return value


def preparation_path(root, name, source=None):
    return root / PREPARATION_PATHS[source or configured_source()][name]
