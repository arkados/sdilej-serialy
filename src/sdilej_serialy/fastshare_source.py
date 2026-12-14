"""FastShare.cz as an episode source, reusing Sdilej's identity and audio checks.

Search uses the FastShare JSON API. Every candidate is then held to the same
rules as a Sdilej source: exact series/episode identity, runtime, original
size read from the media endpoint, ffprobe metadata and Whisper-verified
Czech audio. Only a stable public detail URL is persisted; the per-session
stream link is rebuilt from the detail page before each probe or transfer.
"""
from __future__ import annotations

import os
import time
from urllib.parse import urlsplit

import requests

from sdilej_serialy.media import fastshare
from sdilej_serialy.media.models import Candidate, LanguageTier, MatchTier

from .episodes import EpisodeSourceProvider, episode_match, series_aliases
from .models import Episode
from .search_health import SearchUnavailable

FASTSHARE = 'fastshare'
SDILEJ = 'sdilej'
SEARCH_PAGE_SIZE = 200
# An exact episode-code query is short. A bare series title is a broad
# relevance-ranked fallback for alternative numbering; bound its cost.
MAX_CODE_PAGES = 5
MAX_TITLE_PAGES = 2


def source_kind(source) -> str:
    """Route a queue row, candidate dict or candidate to its source account."""
    selected = source.get('selected', source) if isinstance(source, dict) else source
    return FASTSHARE if fastshare.is_fastshare(selected) else SDILEJ


def credentials(environ=None) -> tuple[str, str]:
    environ = os.environ if environ is None else environ
    return environ.get('FASTSHARE_EMAIL', ''), environ.get('FASTSHARE_PASSWORD', '')


def login_with_retry(email: str, password: str, *, attempts: int = 3, pause=time.sleep):
    for attempt in range(attempts):
        try:
            return fastshare.login(email, password)
        except requests.RequestException as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if attempt == attempts - 1 or status in (401, 403, 429):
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

    def _parse_detail(self, html_text: str, candidate: Candidate, session: requests.Session) -> Candidate:
        return fastshare.parse_detail_html(html_text, candidate, session_hash=fastshare.session_hash(session))

    def _wait_for_request(self):
        if self.search_health is not None:
            self.search_health.wait()
        if self.request_gate is not None:
            self.request_gate.wait()
        else:
            delay = self.request_gap_seconds - (time.monotonic() - self._last_request)
            if delay > 0:
                time.sleep(delay)

    def _api_search(self, query: str, page: int) -> tuple[list[Candidate], int]:
        self._wait_for_request()
        params = dict(process='search', pagination=SEARCH_PAGE_SIZE, term=query, adult=0,
                      hash=fastshare.session_hash(self.session))
        if page > 1:
            params['page'] = page
        try:
            response = self.session.get(fastshare.API_URL, params=params, timeout=45)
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
        candidates, pages = fastshare.parse_search_payload(payload, query=query)
        trace = getattr(self, 'last_search_evidence', [])
        trace.append(dict(path=urlsplit(fastshare.API_URL).path, query_kind='api_search', page=page,
                          parsed_candidates=len(candidates), total_pages=pages))
        self.last_search_evidence = trace[-12:]
        return candidates, pages

    def search(self, episode: Episode) -> list[Candidate]:
        candidates: dict[str, Candidate] = {}
        deadline = time.monotonic() + self.discovery_timeout_seconds
        for title in series_aliases(episode):
            if not title or not title.strip():
                continue
            for query, page_limit in ((f'{title} {episode.code}', MAX_CODE_PAGES), (title, MAX_TITLE_PAGES)):
                page, pages = 1, 1
                while page <= min(pages, page_limit):
                    if time.monotonic() >= deadline:
                        raise fastshare.FastShareError('Search did not complete before the deadline')
                    rows, pages = self._api_search(query, page)
                    for candidate in rows:
                        tier, evidence = episode_match(episode, candidate.title)
                        candidate.match_tier = tier
                        candidate.match_evidence = evidence
                        if tier in (MatchTier.STRONG, MatchTier.SOLID):
                            candidates.setdefault(candidate.source_id, candidate)
                    page += 1
        return list(candidates.values())

    def discover(self, episode: Episode) -> Candidate | None:
        candidate = super().discover(episode)
        if candidate is not None and candidate.language_tier != LanguageTier.CZECH_AUDIO:
            # Foreign or Slovak audio needs a complete Czech-subtitle or Slovak
            # policy review, which this source does not provide.
            self.last_outcome = 'verified_non_czech'
            return None
        return candidate

    def revalidate_saved(self, episode: Episode, candidates: list[Candidate]) -> Candidate | None:
        candidates = [c for c in candidates if fastshare.is_fastshare(c)]
        return super().revalidate_saved(episode, candidates) if candidates else None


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
