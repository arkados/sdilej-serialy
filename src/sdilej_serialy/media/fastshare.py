"""FastShare.cz login, catalogue search and authenticated original links.

FastShare authenticates with one ``FASTSHARE`` cookie. Its KODI search API
needs the same session hash and names the data host of each upload. The
original is read from ``https://<data host>/download.php?id=<id>&session=<hash>``.
These links are credentials: they may be used for range requests and media
probes in memory only and must never be persisted or logged.
"""
from __future__ import annotations

import html as html_lib
import mimetypes
import re
import unicodedata
from urllib.parse import parse_qs, quote, urlsplit

import requests
from bs4 import BeautifulSoup

from sdilej_serialy.media.models import Candidate
from sdilej_serialy.media.ranking import infer_video_codec
from sdilej_serialy.media.sdilej import SdilejError

BASE_URL = 'https://fastshare.cloud'
ACCOUNT_URL = 'https://fastshare.cz/user'
LOGIN_URL = 'https://fastshare.cz/login'
LOGIN_POST_URL = 'https://fastshare.cz/sql.php'
API_URL = 'https://fastshare.cz/api/api_kodi.php'
SESSION_COOKIE = 'FASTSHARE'
SOURCE_PREFIX = 'fs-'
USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')
LOGGED_IN_MARKER = 'Odhlásit'
RESOLUTIONS = {'4320p': (7680, 4320), '2160p': (3840, 2160), '1440p': (2560, 1440),
               '1080p': (1920, 1080), '720p': (1280, 720), '576p': (1024, 576),
               '540p': (960, 540), '480p': (854, 480), '360p': (640, 360)}
_SESSION_RE = re.compile(r'^[0-9a-f]{16,128}$')
_DATA_HOST_RE = re.compile(r'^data\d{0,3}\.fastshare\.cloud$')
_STATUS_RE = re.compile(r'Neomezené\s+stahování\s*:\s*(\w+)', re.I)


class FastShareError(SdilejError):
    """A FastShare failure; a SdilejError so existing source recovery applies."""


class FastShareLoginRejected(FastShareError):
    """The login form refused the account or locked this address out.

    Retrying at once only extends FastShare's lock-out, so callers pause.
    """


LOCKOUT_MARKER = 'maximální počet pokusů o přihlášení'


def is_fastshare(source) -> bool:
    """True for a FastShare candidate, candidate dict or source id."""
    source_id = source if isinstance(source, str) else (
        source.get('source_id') if isinstance(source, dict) else getattr(source, 'source_id', ''))
    return str(source_id or '').startswith(SOURCE_PREFIX)


def file_id(candidate) -> str:
    source_id = candidate.source_id if isinstance(candidate, Candidate) else str(candidate)
    if not is_fastshare(source_id) or not source_id[len(SOURCE_PREFIX):].isdigit():
        raise FastShareError('Not a FastShare source identifier')
    return source_id[len(SOURCE_PREFIX):]


def detail_url(identifier: str, slug: str) -> str:
    if not str(identifier).isdigit() or not slug or '/' in slug:
        raise FastShareError('Invalid FastShare file identity')
    return f'{BASE_URL}/{identifier}/{quote(slug, safe="-._~()")}'


def stable_detail_url(url: str) -> bool:
    parts = urlsplit(url)
    path = parts.path.split('/')
    return (parts.scheme == 'https' and parts.netloc == 'fastshare.cloud' and len(path) == 3
            and path[1].isdigit() and bool(path[2]) and not parts.query and not parts.fragment
            and not parts.username)


def session_hash(session: requests.Session) -> str:
    values = {cookie.value for cookie in session.cookies if cookie.name == SESSION_COOKIE}
    value = next(iter(values), '') if len(values) == 1 else ''
    if not _SESSION_RE.fullmatch(value):
        raise FastShareError('FastShare session cookie is missing')
    return value


def entitlement(html_text: str) -> str:
    text = BeautifulSoup(html_text, 'html.parser').get_text(' ', strip=True)
    match = _STATUS_RE.search(text)
    if not match:
        return 'unknown'
    return {'aktivní': 'active', 'neaktivní': 'inactive'}.get(match.group(1).casefold(), 'unknown')


def login(email: str, password: str, *, timeout: float = 30) -> requests.Session:
    """Log in through the web form; never place credentials in a URL."""
    if not email or not password:
        raise FastShareError('FastShare credentials are required')
    session = requests.Session()
    session.headers['User-Agent'] = USER_AGENT
    try:
        session.get(LOGIN_URL, timeout=timeout).raise_for_status()
        response = session.post(LOGIN_POST_URL, data={'login': email, 'heslo': password},
                                headers={'Referer': LOGIN_URL}, timeout=timeout)
        response.raise_for_status()
        if LOGGED_IN_MARKER not in response.text:
            account = session.get(ACCOUNT_URL, timeout=timeout)
            account.raise_for_status()
            if LOGGED_IN_MARKER not in account.text:
                if LOCKOUT_MARKER in response.text or LOCKOUT_MARKER in account.text:
                    raise FastShareLoginRejected('FastShare login is locked for too many attempts')
                raise FastShareLoginRejected('FastShare login was not accepted')
            response = account
        session_hash(session)
        if urlsplit(response.url).path.rstrip('/') == '/user':
            session.source_settings_html = response.text
        return session
    except Exception:
        session.close()
        raise


def account_status(session: requests.Session, *, timeout: float = 30) -> str:
    settings = getattr(session, 'source_settings_html', None)
    if settings is not None:
        del session.source_settings_html
        return entitlement(settings)
    response = session.get(ACCOUNT_URL, timeout=timeout)
    response.raise_for_status()
    if LOGGED_IN_MARKER not in response.text:
        return 'unknown'
    return entitlement(response.text)


def parse_resolution(value) -> tuple[int, int]:
    value = str(value or '').strip().lower()
    if value in RESOLUTIONS:
        return RESOLUTIONS[value]
    match = re.fullmatch(r'(\d{2,5})\s*x\s*(\d{2,5})', value)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def parse_clock(value) -> int | None:
    parts = str(value or '').strip().split(':')
    if not 2 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds or None


def candidate_from_api(row: dict, *, query: str | None = None) -> Candidate | None:
    """A stable public record; the API's own download URL is never retained."""
    identifier, slug, title = str(row.get('id') or ''), row.get('url') or '', row.get('filename') or ''
    if not identifier.isdigit() or not slug or not title or '/' in slug:
        return None
    try:
        size = int((row.get('data') or {}).get('value') or 0) or None
    except (TypeError, ValueError):
        size = None
    try:
        duration = int((row.get('duration') or {}).get('value') or 0) or None
    except (TypeError, ValueError):
        duration = None
    duration = duration or parse_clock(row.get('duration_f'))
    width, height = parse_resolution(row.get('resolution'))
    title = html_lib.unescape(title)
    return Candidate(source_id=SOURCE_PREFIX + identifier, url=detail_url(identifier, slug), title=title,
                     size_bytes=size, duration_sec=duration, width=width, height=height,
                     query=query, filename=title, video_codec=infer_video_codec(title),
                     mime_type=mimetypes.guess_type(title)[0])


def parse_search_payload(payload: dict, *, query: str | None = None
                         ) -> tuple[list[Candidate], int, dict[str, str]]:
    """Candidates with a known data host, total pages and file id -> data host."""
    search = (payload or {}).get('search')
    if not isinstance(search, dict):
        raise FastShareError('FastShare search response is malformed')
    files = search.get('file') or []
    if isinstance(files, dict):
        files = [files]
    if not isinstance(files, list):
        raise FastShareError('FastShare search response is malformed')
    try:
        pages = int(search.get('total_pages') or 0)
    except (TypeError, ValueError):
        pages = 0
    candidates, hosts = [], {}
    for row in files:
        candidate = candidate_from_api(row, query=query) if isinstance(row, dict) else None
        host = data_host(row) if candidate else None
        if candidate and host:
            candidate.data_host = host
            candidates.append(candidate)
            hosts[file_id(candidate)] = host
    return candidates, pages, hosts


def data_host(row: dict) -> str | None:
    """The data host serving one API search row's original, or None.

    The detail web page shows download links only to visitors from some
    countries (a GitHub runner sees none), but the data host serves an
    authenticated session from anywhere. The API's own URL is reduced to its
    validated host; the URL itself is never retained.
    """
    parts = urlsplit(str(row.get('download_url') or ''))
    try:
        query = parse_qs(parts.query)
    except ValueError:
        return None
    if (parts.scheme != 'https' or not _DATA_HOST_RE.fullmatch(parts.hostname or '')
            or parts.path != '/download.php' or query.get('id') != [str(row.get('id') or '')]):
        return None
    return parts.hostname


def original_url(host: str, identifier: str, session_hash: str) -> str:
    """The session-bound URL of the uploaded original, never a transcode.

    The player ``<source>`` may be a re-encoded MP4 (MKV uploads), and 4K
    pages have no player. The data host's ``download.php`` serves the original
    and accepts the login session hash as a query parameter, so ffprobe,
    ffmpeg and the relay can read ranges without cookies. The result is a
    credential: keep it in memory only.
    """
    if not _DATA_HOST_RE.fullmatch(host or '') or not str(identifier).isdigit():
        raise FastShareError('FastShare data host is not valid')
    if not _SESSION_RE.fullmatch(session_hash or ''):
        raise FastShareError('FastShare session hash is not valid')
    return f'https://{host}/download.php?id={identifier}&session={session_hash}'


_APOSTROPHES = re.compile("['\u2019\u02bc`]")
# Zero-width characters some uploads carry after every accented letter.
INVISIBLE = re.compile('[\u00ad\u200b-\u200f\u2060\ufeff]')


def _words(text: str) -> str:
    text = _APOSTROPHES.sub('', text).replace('.', ' ')
    # Bullets, brackets and letters with no ASCII form ("SƊ") are tokens the index never matches, so a
    # query that keeps them finds nothing ("S06E01 • Peggy - 1. část").
    text = ''.join(' ' if (c != '-' and unicodedata.category(c)[0] in 'PS') or ord(c) > 127 else c for c in text)
    return ' '.join(text.split())


def search_term(text: str) -> str:
    """The form of a query the FastShare API can match.

    The API compares accent-free text: a query with Czech diacritics returns
    nothing even for an upload named exactly that way ("Zázračná planeta"
    finds 0 files, "Zazracna planeta" over a hundred). It also matches whole
    words only: a dot between words ("Dexter.Vzkriseni") or an apostrophe
    ("Grey's") finds nothing, so dots become spaces and apostrophes go.
    """
    decomposed = unicodedata.normalize('NFKD', INVISIBLE.sub('', text or ''))
    return _words(''.join(c for c in decomposed if not unicodedata.combining(c)))


def split_search_term(text: str) -> str:
    """The query for uploads indexed with a word break after each accent.

    Some file names carry a zero-width space after every accented letter
    ("Tatí\u200bnka"); the index splits the word there ("tati nka"), so
    "Jak dostat tatinka do polepsovny" finds 0 files while
    "Jak dostat tati nka do poleps ovny" finds the upload.
    """
    decomposed = unicodedata.normalize('NFKD', INVISIBLE.sub('', text or ''))
    return _words(''.join(' ' if unicodedata.combining(c) else c for c in decomposed))


def search_terms(text: str) -> list[str]:
    """Every distinct query form to send for one title, plain form first."""
    terms = []
    for term in (search_term(text), split_search_term(text)):
        if term and term.casefold() not in {t.casefold() for t in terms}:
            terms.append(term)
    return terms


def lookup_term(candidate: Candidate) -> str:
    """An API search term that finds this upload again by its file name."""
    name = (candidate.filename or candidate.title or '').strip()
    stem, dot, extension = name.rpartition('.')
    return stem if dot and stem and 1 <= len(extension) <= 4 and extension.isalnum() else name
