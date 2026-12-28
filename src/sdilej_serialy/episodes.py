"""Episode-aware Sdilej.cz discovery built on the shared transfer primitives."""

from __future__ import annotations

import os
import re
import json
import hashlib
from datetime import UTC, datetime
import subprocess
import threading
import time
import unicodedata
from dataclasses import replace
from contextlib import nullcontext
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from sdilej_serialy.media.language import LanguageDetectionError
from sdilej_serialy.media.models import Candidate, LanguageTier, MatchTier
from sdilej_serialy.media.ranking import language_tier
from sdilej_serialy.media.sdilej import (
    BASE_URL,
    SdilejError,
    configure_session,
    login,
    parse_search_html,
    probe_media,
    slugify,
)

from .models import Episode
from .language_hints import audio_language_hint
from .source_detail import InvalidOriginal, MissingSourceDetail, UnreadableOriginal, parse_detail_html, resolve_original, sampled_content_fingerprint
from .quality import (ANY_LANGUAGE_POLICY, marked_czech_subtitles, quality_acceptable, rank_candidates,
                      resolution_label, resolution_rank, SLOVAK_POLICY)
from .numbering import mapped_episode_title
from .auth import source_login_with_retry
from .source_cache import media_key, stable_url, search_url
from .audio_pipeline import PipelinedLanguageDetector
from .search_health import SearchHealth, SearchUnavailable, request_limit_notice


class IncompleteListing(SdilejError):
    """The search sent its heading but neither files nor an empty-result notice."""


# Underscores are filename separators, not letters adjoining an episode code.
# Keep alphanumeric boundaries so embedded or truncated codes cannot match.
EPISODE_CODE_RE = re.compile(r"(?<![^\W_])(?:S(?P<season>\d{1,2})E(?P<episode>\d{1,3})|(?P<sx>\d{1,2})x(?P<ex>\d{1,3}))(?![^\W_])", re.I)
EPISODE_SUFFIX_RE = re.compile(
    r'\s*[-+]\s*(?:(?P<quality>(?:360|480|540|576|720|1080|1440|2160|4320)p|[248]k)(?![^\W_])'
    r'|E?(?P<number>\d{1,3})(?!\d))', re.I)
NOISE_RE = re.compile(r"\b(?:1080p|720p|2160p|4k|bluray|webrip|web[ ._-]?dl|hdtv|x26[45]|hevc|av1|cz|cs|sk|eng|dabing|titulky|mkv|mp4)\b", re.I)


def normalize(value: str) -> str:
    value = "".join(
        character
        for character in unicodedata.normalize("NFKD", value)
        # Zero-width characters inside a word ("Zázrač\u200bná") are no break.
        if not unicodedata.combining(character) and unicodedata.category(character) != "Cf"
    )
    value = NOISE_RE.sub(" ", value.casefold().replace('_', ' '))
    return re.sub(r"\s+", " ", re.sub(r"[\W_]+", " ", value)).strip()


def _report_unresolved(kind, episode, candidate, error):
    """Log why one original blocked selection, without messages or signed URLs."""
    from .resilience import error_evidence
    evidence = error_evidence(error)
    cause = error.__cause__ or error.__context__
    if cause is not None:
        evidence['cause'] = type(cause).__name__
        status = getattr(getattr(cause, 'response', None), 'status_code', None)
        if isinstance(status, int):
            evidence['cause_http_status'] = status
    print(f'{kind} identity={episode.identity} source_id={candidate.source_id} '
          f'evidence={json.dumps(evidence, sort_keys=True)}', flush=True)


def series_aliases(episode: Episode) -> tuple[str, ...]:
    aliases = [title for title in (episode.series_title, episode.series_original_title, *episode.lookup_aliases)
               if title]
    for title in tuple(aliases):
        if '&' in title:
            aliases.append(title.replace('&', 'and'))
        if re.search(r'\band\b', title, re.I):
            aliases.append(re.sub(r'\band\b', '&', title, flags=re.I))
    # The catalog spells the acronym with asterisks, while many releases and
    # search results use a single word. Do not collapse arbitrary series words.
    if any(normalize(title) == 'm a s h' for title in aliases):
        aliases.append('MASH')
    # "Arabela se vraci aneb Rumburak kralem Rise pohadek": releases name the
    # series by its main title before "aneb" ("or"), dropping the subtitle.
    for title in tuple(aliases):
        main = re.split(r'\s+aneb\s+', title, maxsplit=1, flags=re.I)[0].strip(' ,-:')
        if main != title and len(normalize(main).split()) >= 2:
            aliases.append(main)
    return tuple(dict.fromkeys(aliases))


def series_identity_match(episode: Episode, candidate_title: str, code_start: int) -> tuple[bool, str]:
    """Require the pre-episode prefix to consist only of known series aliases.

    This prevents a base title such as ``Planet Earth`` from matching the
    distinct sequel ``Planet Earth II`` while still accepting a filename that
    contains both Czech and original aliases plus a release year.
    """
    remaining = normalize(candidate_title[:code_start])
    remaining = re.sub(r"\b(?:19|20)\d{2}\b", " ", remaining)
    matched = False
    aliases = sorted(
        {normalize(title) for title in series_aliases(episode)},
        key=len,
        reverse=True,
    )
    for alias in aliases:
        pattern = rf"(?<!\w){re.escape(alias)}(?!\w)"
        remaining, count = re.subn(pattern, " ", remaining)
        matched = matched or bool(count)
    remaining = re.sub(r"\s+", " ", remaining).strip()
    return matched and not remaining, remaining


def has_exact_code(value: str, episode: Episode) -> bool:
    for match in EPISODE_CODE_RE.finditer(value):
        season = int(match.group("season") or match.group("sx"))
        number = int(match.group("episode") or match.group("ex"))
        if (season, number) == (episode.season, episode.number):
            return True
    return False


# "Zapadakov 01 (1x01) Aljasske stipendium": a running index before the
# bracketed code. Only an alias directly followed by the code's own episode
# number qualifies; another number is a conflict, not a numbering alias.
BRACKETED_INDEX_RE = re.compile(r"(?P<prefix>.*?)\s*[(\[]\s*$", re.S)


def redundant_index(episode: Episode, candidate_title: str, code_match) -> int | None:
    """The index that merely repeats the bracketed code's episode number."""
    before = BRACKETED_INDEX_RE.fullmatch(candidate_title[:code_match.start()])
    if not before:
        return None
    value = re.sub(r"\s+", " ", re.sub(r"\b(?:19|20)\d{2}\b", " ", normalize(before['prefix']))).strip()
    number = int(code_match['episode'] or code_match['ex'])
    for alias in sorted({normalize(title) for title in series_aliases(episode)}, key=len, reverse=True):
        found = re.fullmatch(rf"{re.escape(alias)} (?P<index>\d{{1,3}})", value)
        if found:
            return number if int(found['index']) == number else None
    return None


def runtime_acceptable(episode: Episode, duration_sec: int | None) -> bool:
    """Reject a same-title remake whose episode duration is clearly different."""
    if not episode.runtime_min or not duration_sec:
        return True
    expected = episode.runtime_min * 60
    tolerance = max(8 * 60, int(expected * 0.35))
    return abs(duration_sec - expected) <= tolerance


# "E06", "EP02" or "Ep 2" without a season, as single-season releases name them.
SEASONLESS_CODE_RE = re.compile(r"(?<![^\W_])EP?\s?(?P<number>\d{1,3})(?![^\W_])", re.I)
BARE_NUMBER_RE = re.compile(r"(?<!\w)\d{1,3}(?!\w)")
BARE_EPISODE_RE = re.compile(r"^(?:(?:dil|cast|epizoda|episode|ep) )?(?P<number>\d{1,3})(?: dil)?(?: |$)")
# "04dil" or "dil04": an episode word written together with its number.
GLUED_EPISODE_RE = re.compile(r"(?<!\w)(?:(?P<word>dil|cast|epizoda)(?P<after>\d{1,3})|(?P<before>\d{1,3})dil)(?!\w)")
# "1. rada", "serie 1" or "Season 1": the season a release names in words.
SEASON_WORD_RE = re.compile(r"(?<!\w)(?:(?P<before>\d{1,2}) (?:rada|serie|series|sezona|season)"
                            r"|(?:rada|serie|series|sezona|season) (?P<after>\d{1,2}))(?!\w)")
# "02of13" or "2 z 13": the episode counted of the season's total.
OF_TOTAL_RE = re.compile(r"(?<!\w)(?P<number>\d{1,3}) ?(?:of|z|ze) ?(?P<total>\d{1,3})(?!\w)")


def without_season_total(value: str, episode: Episode) -> str:
    """Keep the episode of "NofM" when M is the catalog's season length."""
    def number(found):
        total = int(found['total'])
        return (found['number'] if total == episode.season_size and int(found['number']) <= total
                else found.group(0))
    return OF_TOTAL_RE.sub(number, value)


def single_season(episode: Episode) -> bool:
    return episode.season == 1 and episode.season_count == 1 and bool(episode.season_size)


def without_glued_episode_word(value: str) -> str:
    return GLUED_EPISODE_RE.sub(
        lambda found: (f"{found['word']} {found['after']}" if found['word'] else f"{found['before']} dil"), value)


def documented_season(episode: Episode, value: str) -> str | None:
    """The normalized name without its season words, when they name this season.

    A series with more seasons numbers "E05" or a bare "05" in every season,
    so such a name is safe only when it states the season itself ("Zapadakov
    1. rada E05"). A single-season series needs no such words, but words that
    name another season still contradict it.
    """
    seasons = {int(found['before'] or found['after']) for found in SEASON_WORD_RE.finditer(value)}
    if seasons - {episode.season} or (not seasons and not single_season(episode)):
        return None
    if not episode.season_size:
        return None
    return re.sub(r"\s+", " ", SEASON_WORD_RE.sub(" ", value)).strip()


def without_episode_title(episode: Episode, value: str) -> str:
    """Drop the episode's own name, which some releases put before the code."""
    title = normalize(episode.title or '')
    if len(title) < 6:
        return value
    return re.sub(r"\s+", " ", re.sub(rf"(?<!\w){re.escape(title)}(?!\w)", " ", value)).strip()


def layout_episode_title(episode: Episode, candidate_title: str) -> str | None:
    """Read a release that names the episode without a season code.

    Only the catalog layout makes this safe: "Trabantem Jizni Amerikou 06" or
    "... E06" is episode 6 when the series has one season of at least six
    episodes. A series with more seasons needs the season in words ("1. rada").
    A longer series' bare number stays unmatched.
    """
    if EPISODE_CODE_RE.search(candidate_title):
        return None
    # Years are release metadata, never an episode number.
    value = re.sub(r"\s+", " ", re.sub(r"\b(?:19|20)\d{2}\b", " ", normalize(candidate_title))).strip()
    value = documented_season(episode, without_glued_episode_word(value))
    if value is None:
        return None
    mapped = f'{episode.series_title} {episode.code}'
    codes = list(SEASONLESS_CODE_RE.finditer(value))
    if codes:
        numbers = {int(code['number']) for code in codes}
        prefix = value[:codes[0].start()]
        identity, _ = series_identity_match(episode, prefix, len(prefix))
        if not identity:
            identity, _ = series_identity_match(episode, without_episode_title(episode, prefix), len(prefix))
        return (mapped if numbers == {episode.number} and episode.number <= episode.season_size and identity
                else None)
    value = without_season_total(value, episode)
    for alias in sorted({normalize(title) for title in series_aliases(episode)}, key=len, reverse=True):
        found = re.match(rf"^(?:(?P<leading>\d{{1,3}}) )?{re.escape(alias)}(?: (?P<rest>.*))?$", value)
        if not found:
            continue
        rest = found['rest'] or ''
        numbers = BARE_NUMBER_RE.findall(rest)
        if found['leading']:
            number = int(found['leading']) if not numbers else None
        else:
            bare = BARE_EPISODE_RE.match(rest)
            number = int(bare['number']) if bare and len(numbers) == 1 else None
        if number == episode.number and number <= episode.season_size:
            return mapped
        return None
    return None


def episode_of_total(episode: Episode, season: int, number: int, suffix) -> bool:
    """Whether "-12" after S01E06 counts the season's episodes, not a range."""
    total = int(suffix['number'])
    return (season == episode.season and total == episode.season_size and total > number
            and suffix.group(0).strip().startswith('-') and not re.search(r'e', suffix.group(0), re.I))


def episode_match(episode: Episode, candidate_title: str) -> tuple[MatchTier, dict]:
    mapped = (mapped_episode_title(episode, candidate_title, normalize)
              if len(list(EPISODE_CODE_RE.finditer(candidate_title))) <= 1 else None)
    mapped = mapped or layout_episode_title(episode, candidate_title)
    if not mapped and episode.lookup_patterns:
        from .series_patterns import pattern_episode_title
        mapped = pattern_episode_title(episode, candidate_title)
    if mapped:
        tier, evidence = episode_match(episode, mapped)
        evidence['numbering_alias'] = candidate_title
        return tier, evidence
    code_matches_found = list(EPISODE_CODE_RE.finditer(candidate_title))
    codes = {
        (int(match.group("season") or match.group("sx")), int(match.group("episode") or match.group("ex")))
        for match in code_matches_found
    }
    single_episode_suffix = episode_total = False
    for code_match in code_matches_found:
        position = code_match.end()
        season = int(code_match['season'] or code_match['sx'])
        number = int(code_match['episode'] or code_match['ex'])
        while suffix := EPISODE_SUFFIX_RE.match(candidate_title, position):
            single_episode_suffix = True
            if suffix['number'] is not None:
                if episode_of_total(episode, season, number, suffix):
                    episode_total = True
                else:
                    codes.add((season, int(suffix['number'])))
            position = suffix.end()
    code_matches = (episode.season, episode.number) in codes
    title_matches, unmatched_prefix = series_identity_match(
        episode,
        candidate_title,
        code_matches_found[0].start() if code_matches_found else len(candidate_title),
    )
    index = (redundant_index(episode, candidate_title, code_matches_found[0])
             if not title_matches and len(code_matches_found) == 1 else None)
    if index is not None:
        title_matches, unmatched_prefix = True, ''
    evidence = {
        "expected_episode": episode.code,
        "episode_code_match": code_matches,
        "series_alias_match": title_matches,
        "unmatched_series_prefix": unmatched_prefix,
    }
    evidence["episode_codes_found"] = [f"S{season:02d}E{number:02d}" for season, number in sorted(codes)]
    if len(codes) > 1:
        evidence["reason"] = "multiple_episode_codes"
        return MatchTier.REJECT, evidence
    if code_matches and title_matches:
        if single_episode_suffix:
            evidence['single_episode_suffix'] = True
        if episode_total:
            evidence['episode_of_total'] = episode.season_size
        if index is not None:
            evidence['redundant_index'] = index
        return MatchTier.STRONG, evidence
    evidence["reason"] = "missing_series_or_episode_identity"
    return MatchTier.REJECT, evidence


def display_name(episode: Episode, candidate: Candidate) -> str:
    title = f"{episode.series_title} {episode.code}"
    if episode.title and normalize(episode.title) != normalize(episode.series_title):
        title += f" - {episode.title}"
    title += f" {resolution_label(candidate.width, candidate.height)}"
    if candidate.language_tier == LanguageTier.CZECH_AUDIO:
        return title if episode.original_language == 'cs' else title + " CZ Dabing"
    if candidate.language_tier == LanguageTier.SLOVAK_AUDIO:
        return title + " SK Dabing"
    selection = getattr(candidate, '_language_selection', None) or {}
    if selection.get('policy') == ANY_LANGUAGE_POLICY and selection.get('rank') == 'any_language':
        # No Czech audio or subtitles: name the real audio language.
        return f"{title} {(candidate.audio_language or 'original').upper()}"
    return title + " CZ titulky"


def native_czech_name(row, metadata):
    """Normalize a new transfer's label without rewriting its frozen queue row."""
    info = metadata.get(str(row['episode']['series_id']), {})
    if (info.get('status') != 'verified' or info.get('original_language') != 'cs'
            or row['selected'].get('audio_language') != 'cs'):
        return row
    episode = Episode.from_dict(row['episode'])
    if episode.original_language not in (None, 'cs'):
        return row
    episode = replace(episode, original_language='cs')
    return dict(row, episode=dict(row['episode'], original_language='cs'),
                display_name=display_name(episode, Candidate.from_dict(row['selected'])))


class AudioDeferred(Exception):
    """The fast lane holds no cached audio verdict; the slow lane samples it."""


class EpisodeSourceProvider:
    """Find, verify and later refresh stable episode detail URLs.

    The manifest stores only ``candidate.url``. ``download_url`` and
    ``sample_url`` are per-session credentials reconstructed immediately before
    upload and are intentionally excluded from persisted records.
    """

    def __init__(
        self,
        session: requests.Session,
        *,
        detector=None,
        request_gap_seconds: float = 2.0,
        discovery_timeout_seconds: float = 300,
        cache=None,
        request_gate=None,
        audio_lock=None,
        session_factory=None,
        search_circuit=None,
        czech_subtitle_fallback=False,
    ):
        self.session = session
        self.detector = detector or PipelinedLanguageDetector()
        self.request_gap_seconds = request_gap_seconds
        self.discovery_timeout_seconds = discovery_timeout_seconds
        self._last_request = 0.0
        self.cache = cache
        self.request_gate = request_gate
        self.audio_lock = audio_lock or threading.Lock()
        self.audio_cache_only = False
        self.last_outcome = None
        self.last_verdicts = []
        self.session_factory = session_factory
        self.czech_subtitle_fallback = czech_subtitle_fallback
        self.search_health = SearchHealth(circuit=search_circuit) if session_factory is not None else None

    def fork_worker(self):
        """Independent cookies/connections, shared evidence and bounded audio CPU."""
        session = configure_session(requests.Session())
        session.headers.update(self.session.headers)
        session.cookies.update(self.session.cookies)
        return type(self)(session, detector=self.detector, cache=self.cache,
                          request_gate=self.request_gate, audio_lock=self.audio_lock,
                          request_gap_seconds=self.request_gap_seconds,
                          discovery_timeout_seconds=self.discovery_timeout_seconds,
                          session_factory=self.session_factory,
                          czech_subtitle_fallback=self.czech_subtitle_fallback,
                          search_circuit=self.search_health.circuit if self.search_health else None)

    @classmethod
    def authenticated(cls, email: str, password: str, **kwargs) -> "EpisodeSourceProvider":
        if kwargs.get('search_circuit') is not None:
            kwargs['search_circuit'].wait()
        factory = lambda: source_login_with_retry(login, email, password)
        return cls(factory(), session_factory=factory, **kwargs)

    def _get(self, url: str, *, session: requests.Session | None = None) -> requests.Response:
        if session is None and self.search_health is not None:
            self.search_health.wait()
        active_session = session or self.session
        if session is None and self.request_gate is not None:
            self.request_gate.wait()
        elif session is None:
            delay = self.request_gap_seconds - (time.monotonic() - self._last_request)
            if delay > 0:
                time.sleep(delay)
        try:
            response = active_session.get(url, timeout=45)
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            parts = urlsplit(url).path.split('/')
            if (getattr(getattr(error, 'response', None), 'status_code', None) in (404, 410)
                    and len(parts) > 1 and parts[1].isdigit()):
                raise MissingSourceDetail(parts[1]) from None
            if (session is None and self.search_health is not None
                    and getattr(getattr(error, 'response', None), 'status_code', None) == 429):
                self.search_health.circuit.record_request_limit(url, 429)
                self.search_health.circuit.failure()
                raise SearchUnavailable('Source request limit requires a quiet window') from error
            raise SdilejError("Sdilej.cz request failed") from error
        finally:
            if session is None:
                self._last_request = time.monotonic()

    def search(self, episode: Episode) -> list[Candidate]:
        candidates: dict[str, Candidate] = {}
        deadline = time.monotonic() + self.discovery_timeout_seconds
        for title in series_aliases(episode):
            if not title or not slugify(title):
                continue
            # Also search the series title alone: exact-code queries miss
            # release numbering aliases. Identity checks still apply to every
            # result, including the original detail title during inspection.
            for query in (f'{title} {episode.code}', title):
                url = f"{BASE_URL}/{slugify(query)}/s/-6"
                seen_pages = set()
                while url:
                    if url in seen_pages or len(seen_pages) >= 100 or time.monotonic() >= deadline:
                        raise SdilejError('Search pagination did not complete')
                    seen_pages.add(url)
                    page = self._search_page(url, query)
                    for row in page['candidates']:
                        candidate = Candidate.from_dict(row)
                        tier, evidence = episode_match(episode, candidate.title)
                        candidate.match_tier = tier
                        candidate.match_evidence = evidence
                        if tier in (MatchTier.STRONG, MatchTier.SOLID):
                            candidates.setdefault(candidate.source_id, candidate)
                    url = page['next']
                    if url and urlsplit(url).netloc != urlsplit(BASE_URL).netloc:
                        raise SdilejError('Unexpected search pagination host')
        if not candidates and self.cache is not None:
            snapshot = getattr(self.cache, 'search_candidates', None)
            if callable(snapshot) and any(has_exact_code(row['title'], episode)
                    and episode_match(episode, row['title'])[0] in (MatchTier.STRONG, MatchTier.SOLID)
                    for row in snapshot()):
                # A short-lived empty response cannot establish absence while
                # recent complete search pages still contain this episode.
                raise SdilejError('Search omitted recently observed episode sources')
        return list(candidates.values())

    def _search_page(self, url, query):
        def fetch():
            renewed = False
            while True:
                response = self._get(url)
                html = response.text
                soup = BeautifulSoup(html, 'html.parser')
                next_page = soup.select_one('a[rel~="next"][href]')
                next_url = urljoin(url, next_page['href']) if next_page else None
                if next_url and not search_url(next_url):
                    raise SdilejError('Unexpected search pagination address')
                fields = ('source_id', 'url', 'title', 'size_bytes', 'duration_sec', 'width', 'height')
                rows = [{key: getattr(candidate, key) for key in fields}
                        for candidate in parse_search_html(html, query=query)]
                if not rows and self.search_health is not None and request_limit_notice(soup):
                    self.search_health.circuit.record_request_limit(url, response.status_code)
                    self.search_health.circuit.failure()
                    raise SearchUnavailable('Source search reported a request limit')
                trace = getattr(self, 'last_search_evidence', [])
                trace.append(dict(path=urlsplit(url).path, status=getattr(response, 'status_code', None),
                    response_bytes=len(html.encode('utf-8')), boxes=len(soup.select('div.videobox')),
                    parsed_candidates=len(rows), heading_matches_query=bool(soup.h1
                        and normalize(soup.h1.get_text(' ', strip=True)) == normalize(query))))
                self.last_search_evidence = trace[-12:]
                if (not rows and os.environ.get('SDILEJ_ONLY') == '1'
                        and trace[-1]['status'] == 200 and trace[-1]['heading_matches_query']
                        and urlsplit(getattr(response, 'url', url)).netloc == urlsplit(BASE_URL).netloc
                        and not soup.select_one('input[type="password"]')):
                    # A partial page is inconclusive, never proof of missing audio.
                    if 'nic nenašli' not in soup.get_text(' ', strip=True).casefold() or trace[-1]['boxes']:
                        raise IncompleteListing('Incomplete search results for this series')
                    return dict(candidates=[], next=next_url)
                if not rows and self.search_health is not None and self.search_health.verify_empty(self) and not renewed:
                    renewed = True
                    continue
                return dict(candidates=rows, next=next_url)
        if self.cache is None:
            return fetch()
        # Parsed public search records only: never HTML, cookies or fast links.
        return self.cache.remember('search', url, fetch, ttl=6 * 3600,
            force=getattr(self, '_fresh_search', False),
            # An empty HTTP-200 page may be a temporary search outage. Never
            # preserve it for six hours or reuse old empty cache entries.
            cacheable=lambda page: bool(page['candidates'])
                and all(stable_url(r['url']) for r in page['candidates']))

    def discover_fresh(self, episode):
        """An unavailable queue source needs current listings, not a cached miss."""
        previous = getattr(self, '_fresh_search', False)
        self._fresh_search = True
        try:
            return self.discover(episode)
        finally:
            self._fresh_search = previous

    def _original_detail(self, candidate: Candidate, session: requests.Session | None = None) -> Candidate:
        """Attach the original's download URL.

        session is an upload worker's own session; None means this provider's
        paced discovery session.
        """
        page = self._get(candidate.url) if session is None else self._get(candidate.url, session=session)
        return parse_detail_html(page.text, candidate)

    def _inspect(self, episode: Episode, candidate: Candidate) -> Candidate | None:
        detail = self._original_detail(candidate)
        evidence = {}
        if self.request_gate is not None:
            self.request_gate.wait()
        detail = (resolve_original(self.session, detail, evidence=evidence) if self.cache is not None
                  else resolve_original(self.session, detail))
        reusable = True
        if evidence.pop('needs_content_fingerprint', False):
            evidence['content_fingerprint'] = sampled_content_fingerprint(self.session, detail)
            reusable = evidence['content_fingerprint'] is not None
        fingerprint = media_key(detail) + json.dumps(evidence, sort_keys=True) if reusable else None
        def inspect():
            media = probe_media(detail.download_url)
            return {k: media[k] for k in ('video_codec', 'width', 'height', 'duration_sec') if k in media}
        def complete(media):
            return (all(media.get(k) for k in ('width', 'height', 'duration_sec'))
                    or (all(k in media for k in ('video_codec', 'width', 'height'))
                        and not any(media[k] for k in ('video_codec', 'width', 'height'))))
        media = (self.cache.remember('media', fingerprint, inspect, cacheable=complete)
                 if self.cache is not None and fingerprint is not None else inspect())
        # A successful ffprobe with no selected video stream returns explicit
        # empty video fields (e.g. an AC3 file mislabeled .mkv). It cannot be an
        # episode candidate. An empty result is a probe failure and stays fatal
        # to selection; never downgrade around unresolved original metadata.
        video_fields = ('video_codec', 'width', 'height')
        if all(key in media for key in video_fields) and not any(media[key] for key in video_fields):
            self._inspect_reason = 'no_video'
            return None
        if not all(media.get(key) for key in ('width', 'height', 'duration_sec')) or not detail.size_bytes:
            raise UnreadableOriginal('Original media metadata is incomplete', 'original_metadata')
        detail = replace(
            detail,
            video_codec=media.get("video_codec") or detail.video_codec,
            width=int(media.get("width") or detail.width),
            height=int(media.get("height") or detail.height),
            duration_sec=int(media.get("duration_sec") or detail.duration_sec or 0),
        )
        if not runtime_acceptable(episode, detail.duration_sec):
            self._inspect_reason = 'runtime_mismatch'
            return None
        tier, evidence = episode_match(episode, detail.title)
        if tier not in (MatchTier.STRONG, MatchTier.SOLID) or not quality_acceptable(detail):
            self._inspect_reason = 'name_mismatch' if tier not in (MatchTier.STRONG, MatchTier.SOLID) else 'low_quality'
            return None
        result = replace(detail, match_tier=tier, match_evidence=evidence)
        result._cache_fingerprint = fingerprint
        return result

    def _verify(self, episode: Episode, candidate: Candidate) -> Candidate | None:
        detail = self._inspect(episode, candidate)
        return self._verify_language(episode, detail) if detail else None

    def verify_language_retry(self, episode: Episode, detail: Candidate) -> Candidate:
        """Retry the same full-length sample at an earlier valid source offset."""
        if not callable(getattr(self.detector, '_detect_at', None)):
            return self._verify_language(episode, detail)
        return self._verify_language(episode, detail, sample_offset=60)

    def _verify_language(self, episode: Episode, detail: Candidate, *, sample_offset=None) -> Candidate:
        def detect():
            if self.audio_cache_only:
                raise AudioDeferred(detail.source_id)
            # The built-in detector downloads samples concurrently and locks
            # only model loading/inference. Custom detectors stay serialized.
            with (nullcontext() if getattr(self.detector, 'concurrent_samples', False)
                  else self.audio_lock):
                bounded_detect = getattr(self.detector, 'detect_for_duration', None)
                alternate = getattr(self.detector, '_detect_at', None)
                if sample_offset is not None and callable(alternate):
                    offset = min(sample_offset, max(0, detail.duration_sec - self.detector.seconds))
                    language, probability = alternate(detail.sample_url, offset)
                else:
                    language, probability = (bounded_detect(detail.sample_url, detail.duration_sec)
                        if callable(bounded_detect) else self.detector.detect(detail.sample_url))
                hint = audio_language_hint(detail.filename)
                if probability < 0.65 or (hint and language_tier(language) != language_tier(hint)):
                    consensus = getattr(self.detector, "detect_consensus", None)
                    if consensus:
                        options = dict(initial=(language, probability), preferred_language=hint)
                        if sample_offset is not None and isinstance(self.detector, PipelinedLanguageDetector):
                            # The retry sample starts at 60 seconds (or the
                            # clamped end), not the normal initial position.
                            options['initial_sample_offset'] = offset
                        language, probability = consensus(detail.sample_url, detail.duration_sec, **options)
                if probability < 0.65:
                    raise LanguageDetectionError("Whisper language confidence is too low")
                return dict(language=language, probability=probability)
        fingerprint = getattr(detail, '_cache_fingerprint', media_key(detail))
        version = 'v2-short' if detail.duration_sec and detail.duration_sec < 900 else 'v1'
        if sample_offset is not None:
            version += f'-offset{sample_offset}'
        key = f'whisper-small-consensus-{version}:' + fingerprint if fingerprint is not None else None
        verified = self.cache.remember('audio', key, detect) if self.cache is not None and key is not None else detect()
        language, probability = verified['language'], verified['probability']
        return replace(
            detail,
            audio_language=language,
            language_probability=probability,
            language_evidence="whisper_remote_sample",
            language_tier=language_tier(language),
        )

    def discover(self, episode: Episode) -> Candidate | None:
        self.last_outcome = 'transient_search'
        self.last_verdicts = []
        self.last_search_evidence = []
        deadline = time.monotonic() + self.discovery_timeout_seconds
        if time.monotonic() >= deadline:
            return None
        candidates = None
        for _attempt in range(2):
            if time.monotonic() >= deadline:
                return None
            try:
                previous = getattr(self, '_fresh_search', False)
                self._fresh_search = previous or _attempt > 0
                try:
                    candidates = self.search(episode)
                finally:
                    self._fresh_search = previous
                if candidates:
                    break
            except IncompleteListing:
                self.last_outcome = 'incomplete_listing'
                return None
            except SearchUnavailable:
                self.last_outcome = 'source_search_unavailable'
                candidates = None
                continue
            except (SdilejError, requests.RequestException):
                candidates = None
                continue
        if candidates is None:
            # A transient search timeout must only defer this episode. Raising
            # here would terminate both producer workers and strand the upload
            # queue until the next scheduled Actions run.
            return None
        if time.monotonic() >= deadline:
            return None
        if not candidates:
            self.last_outcome = 'no_matches'
            return None
        result = self._select_originals(episode, candidates, deadline, complete_search=True)
        if result and result.language_tier == LanguageTier.SLOVAK_AUDIO and not getattr(self, '_fresh_search', False):
            # A cached search page cannot establish current Czech absence.
            return self.discover_fresh(episode)
        return result

    def _unreadable_confirmed(self, episode, candidate, kind, exclusions):
        """Skip an original only after repeated identical failures across attempts."""
        if self.cache is None or not callable(getattr(self.cache, 'record_unreadable', None)):
            return False
        key = json.dumps([candidate.source_id, candidate.url, candidate.size_bytes], ensure_ascii=False)
        confirmed, count = self.cache.record_unreadable(key, kind)
        print(f'original_unreadable identity={episode.identity} source_id={candidate.source_id} '
              f'kind={kind} failed_attempts={count} skipped={str(confirmed).lower()}', flush=True)
        if confirmed:
            exclusions.append(dict(source_id=candidate.source_id, reason='persistently_unreadable_original',
                                   kind=kind, confirmations=count, checked_at=datetime.now(UTC).isoformat()))
        return confirmed

    def revalidate_saved(self, episode: Episode, candidates: list[Candidate]) -> Candidate | None:
        """Recheck known HD originals without search; low-resolution sources need discovery."""
        return self._select_originals(episode, candidates,
                                      time.monotonic() + self.discovery_timeout_seconds,
                                      minimum_resolution=3)

    def recheck_stored(self, episode: Episode, candidates: list[Candidate]) -> Candidate | None:
        """Recheck files from the source registry without a search, in any accepted quality."""
        return self._select_originals(episode, candidates,
                                      time.monotonic() + self.discovery_timeout_seconds)

    def _select_originals(self, episode, candidates, deadline, **options):
        """Select the best Czech original; ``last_verdicts`` records every checked file.

        The verdicts are public rows (no media URL) for the source registry:
        which files were verified, matched without an audio check, rejected
        with a reason, unreadable or gone from the source.
        """
        self._verdicts = {}
        try:
            return self._select_checked_originals(episode, candidates, deadline, **options)
        finally:
            self.last_verdicts = list(self._verdicts.values())

    def _note(self, candidate, status, reason):
        from .source_registry import verdict
        self._verdicts[candidate.source_id] = verdict(candidate, status, reason)

    def _select_checked_originals(self, episode, candidates, deadline, *, minimum_resolution=0,
                                  complete_search=False):
        self.last_czech_absence = None
        self.last_outcome = 'transient_original'
        by_resolution: dict[int, list[Candidate]] = {}
        exclusions = []
        skipped_unreadable = False
        for candidate in candidates:
            invalid_original = None
            # Search metadata can describe a low-resolution preview of a 4K
            # original. Inspect every original before choosing a resolution.
            for attempt in range(2):
                if time.monotonic() >= deadline:
                    return None
                try:
                    self._inspect_reason = None
                    detail = self._inspect(episode, candidate)
                    if detail is None:
                        self._note(candidate, 'rejected', self._inspect_reason or 'not_accepted')
                    break
                except (InvalidOriginal, MissingSourceDetail) as error:
                    if attempt == 1:
                        if invalid_original != error.evidence:
                            return None
                        exclusions.append(dict(error.evidence, confirmations=2,
                            checked_at=datetime.now(UTC).isoformat()))
                        self._note(candidate, 'gone' if isinstance(error, MissingSourceDetail) else 'unreadable',
                                   error.evidence.get('reason') or 'invalid_original')
                        detail = None
                        break
                    invalid_original = error.evidence
                except SearchUnavailable:
                    # A shared source pause is not evidence about this file.
                    # Do not bypass it with the zero-original fallback probe.
                    self.last_outcome = 'source_search_unavailable'
                    raise
                except (SdilejError, requests.RequestException) as error:
                    if attempt == 1:
                        from .subtitle_media import zero_original_evidence
                        evidence = zero_original_evidence(self.session, candidate, deadline=deadline)
                        if evidence:
                            exclusions.append(evidence)
                            self._note(candidate, 'unreadable', evidence.get('reason') or 'zero_original')
                            detail = None
                            break
                        _report_unresolved('original_unresolved', episode, candidate, error)
                        if isinstance(error, UnreadableOriginal) and self._unreadable_confirmed(
                                episode, candidate, error.kind, exclusions):
                            self._note(candidate, 'unreadable', error.kind)
                            skipped_unreadable = True
                            detail = None
                            break
                        return None
            if detail:
                self._note(detail, 'matched', 'audio_unchecked')
                by_resolution.setdefault(resolution_rank(detail.width, detail.height), []).append(detail)
        resolved: list[Candidate] = []
        undetected: list[Candidate] = []
        self.last_outcome = 'inconclusive_audio'
        for resolution in sorted(by_resolution, reverse=True):
            if resolution < minimum_resolution:
                return None
            if time.monotonic() >= deadline:
                return None
            for candidate in sorted(
                by_resolution[resolution],
                key=lambda item: (
                    item.size_bytes is None or item.size_bytes <= 0,
                    item.size_bytes or 0,
                    item.source_id,
                ),
            ):
                if time.monotonic() >= deadline:
                    return None
                detail = None
                verification_completed = False
                last_error = None
                for _attempt in range(2):
                    if time.monotonic() >= deadline:
                        return None
                    try:
                        detail = (self.verify_language_retry(episode, candidate) if _attempt
                                  else self._verify_language(episode, candidate))
                        verification_completed = True
                        break
                    except AudioDeferred:
                        # Fast lane: no cached verdict. Sampling audio is the
                        # slow part; park the episode for the slow lane instead
                        # of waiting here or guessing from a lower resolution.
                        self.last_outcome = 'audio_deferred'
                        return None
                    except SearchUnavailable:
                        self.last_outcome = 'source_search_unavailable'
                        raise
                    except (SdilejError, LanguageDetectionError, requests.RequestException,
                            subprocess.TimeoutExpired) as error:
                        last_error = error
                        if _attempt:
                            _report_unresolved('audio_unresolved', episode, candidate, error)
                        continue
                if (not verification_completed and isinstance(last_error, LanguageDetectionError)
                        and self._unreadable_confirmed(episode, candidate, 'audio_detection', exclusions)):
                    skipped_unreadable = True
                    continue
                if (not verification_completed and self.accept_any_language
                        and isinstance(last_error, LanguageDetectionError)):
                    # Audio of unknown language is still a candidate of the
                    # last tier; keep looking for Czech audio first.
                    undetected.append(candidate)
                    continue
                if not verification_completed:
                    # An unresolved better/smaller source is not evidence that
                    # a lower-quality/larger Czech source is the best choice.
                    return None
                if detail:
                    czech = detail.language_tier == LanguageTier.CZECH_AUDIO
                    self._note(detail, 'verified' if czech else 'rejected', 'czech_audio' if czech else 'non_czech_audio')
                    resolved.append(detail)
                    # Candidates in this resolution tier are ordered by size.
                    # All originals were inspected first, and every preceding
                    # candidate was conclusively checked before reaching here.
                    if detail.language_tier == LanguageTier.CZECH_AUDIO:
                        self.last_outcome = 'verified_czech'
                        best = rank_candidates(resolved)[0]
                        best._source_exclusions = exclusions
                        return best
        ranked = rank_candidates(resolved)
        if self.accept_any_language:
            chosen = self._ranked_language_choice(ranked, undetected, exclusions)
            if chosen is not None:
                return chosen
        self.last_outcome = 'verified_non_czech' if ranked else 'no_acceptable_original'
        # A skipped unreadable original has unknown audio. It can never prove
        # Czech absence for Slovak or subtitle fallbacks.
        complete_search = complete_search and not skipped_unreadable
        if complete_search and resolved:
            evidence = sorted((c.source_id, c.audio_language, c.language_probability,
                               c.width, c.height, c.size_bytes) for c in resolved)
            self.last_czech_absence = dict(policy='complete-czech-search-v1', identity=episode.identity,
                czech_search_complete=True, czech_found=False, checked_at=datetime.now(UTC).isoformat(),
                checked_source_count=len(resolved),
                checked_sources_sha256=hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest())
        if ranked and ranked[0].language_tier == LanguageTier.SLOVAK_AUDIO and complete_search:
            best = ranked[0]
            evidence = sorted((c.source_id, c.audio_language, c.language_probability,
                               c.width, c.height, c.size_bytes) for c in resolved)
            best._language_selection = dict(policy=SLOVAK_POLICY, czech_search_complete=True,
                czech_found=False, checked_at=datetime.now(UTC).isoformat(),
                checked_source_count=len(resolved),
                checked_sources_sha256=hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(),
                source_id=best.source_id, source_url=best.url, source_size_bytes=best.size_bytes)
            best._source_exclusions = exclusions
        return ranked[0] if ranked else None

    accept_any_language = False

    def _ranked_language_choice(self, ranked, undetected, exclusions):
        """Third tier of the FastShare language order: no Czech audio exists.

        Files marked with Czech subtitles come first, then any other language,
        including audio whose language could not be detected. Within a tier the
        highest resolution wins, then the smallest file.
        """
        pool = list(ranked) + [c for c in undetected if c.match_tier in (MatchTier.STRONG, MatchTier.SOLID)
                               and quality_acceptable(c)]
        if not pool:
            return None
        subtitled = [c for c in pool if marked_czech_subtitles(c)]
        tier, group = ('czech_subtitles', subtitled) if subtitled else ('any_language', pool)
        best = sorted(group, key=lambda c: (-resolution_rank(c.width, c.height), c.size_bytes or 0, c.source_id))[0]
        best._language_selection = dict(policy=ANY_LANGUAGE_POLICY, rank=tier, audio_language=best.audio_language,
                                        checked_at=datetime.now(UTC).isoformat(), checked_source_count=len(pool),
                                        source_id=best.source_id)
        best._source_exclusions = exclusions
        self.last_outcome = 'verified_any_language'
        return best

    def refresh(self, candidate: Candidate, *, session: requests.Session) -> Candidate:
        return self._original_detail(candidate, session)
