"""FastShare.cz login, catalogue search and authenticated original links.

FastShare authenticates with one ``FASTSHARE`` cookie. Its KODI search API
needs the same session hash, and every detail page contains a per-session
stream link (``download.php?...&stream=1&session=<hash>``) to the original
file. These links are credentials: they may be used for range requests and
media probes in memory only and must never be persisted or logged.
"""
from __future__ import annotations

import html as html_lib
import mimetypes
import re
from dataclasses import replace
from urllib.parse import quote, urlsplit

import requests
from bs4 import BeautifulSoup

from sdilej_serialy.media.models import Candidate
from sdilej_serialy.media.ranking import infer_video_codec
from sdilej_serialy.media.sdilej import SdilejError
from sdilej_serialy.source_detail import MissingSourceDetail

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
DELETED_MARKER = 'Tento soubor již není dostupný'
RESOLUTIONS = {'4320p': (7680, 4320), '2160p': (3840, 2160), '1440p': (2560, 1440),
               '1080p': (1920, 1080), '720p': (1280, 720), '576p': (1024, 576),
               '540p': (960, 540), '480p': (854, 480), '360p': (640, 360)}
_SESSION_RE = re.compile(r'^[0-9a-f]{16,128}$')
_DATA_HOST_RE = re.compile(r'^data\d{0,3}\.fastshare\.cloud$')
_STATUS_RE = re.compile(r'Neomezené\s+stahování\s*:\s*(\w+)', re.I)


class FastShareError(SdilejError):
    """A FastShare failure; a SdilejError so existing source recovery applies."""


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
                raise FastShareError('FastShare login was not accepted')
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
    width, height = parse_resolution(row.get('resolution'))
    title = html_lib.unescape(title)
    return Candidate(source_id=SOURCE_PREFIX + identifier, url=detail_url(identifier, slug), title=title,
                     size_bytes=size, duration_sec=duration, width=width, height=height,
                     query=query, filename=title, video_codec=infer_video_codec(title),
                     mime_type=mimetypes.guess_type(title)[0])


def parse_search_payload(payload: dict, *, query: str | None = None) -> tuple[list[Candidate], int]:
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
    candidates = [c for c in (candidate_from_api(r, query=query) for r in files if isinstance(r, dict)) if c]
    return candidates, pages


def _download_params(url: str, hosts: re.Pattern) -> tuple[str, dict[str, str]] | None:
    parts = urlsplit(url or '')
    if parts.scheme != 'https' or not hosts.fullmatch(parts.hostname or '') or parts.path != '/download.php':
        return None
    return parts.hostname, dict(item.split('=', 1) for item in parts.query.split('&') if '=' in item)


def original_link(html_text: str, identifier: str, session_hash: str) -> str | None:
    """Return the session-bound URL of the uploaded original, never a transcode.

    The player ``<source>`` may point at a streaming host serving a re-encoded
    MP4 (MKV uploads), and 4K pages have no player at all. The original is the
    page's plain download link on a data host; FastShare accepts the login
    session hash as a query parameter there, so ffprobe, ffmpeg and the relay
    can read ranges without cookies. The result is a credential: keep it in
    memory only.
    """
    if not _SESSION_RE.fullmatch(session_hash or ''):
        return None
    for node in BeautifulSoup(html_text, 'html.parser').select('a[href]'):
        found = _download_params(node.get('href'), _DATA_HOST_RE)
        if found and found[1].get('id') == identifier and 'stream' not in found[1]:
            return f'https://{found[0]}/download.php?id={identifier}&session={session_hash}'
    return None


def parse_detail_html(html_text: str, candidate: Candidate, *, session_hash: str) -> Candidate:
    """Attach the original's per-session download URL to a stable search candidate."""
    identifier = file_id(candidate)
    if LOGGED_IN_MARKER not in html_text:
        raise FastShareError('FastShare session is not logged in')
    url = original_link(html_text, identifier, session_hash)
    if not url and DELETED_MARKER in html_text:
        # Search keeps deleted uploads for a while; confirm and exclude only them.
        raise MissingSourceDetail(candidate.source_id)
    if not url:
        raise FastShareError('Authenticated FastShare original link is unavailable')
    soup = BeautifulSoup(html_text, 'html.parser')
    heading = soup.select_one('h1[title]') or soup.select_one('h1')
    filename = ((heading.get('title') or heading.get_text(' ', strip=True)).strip()
                if heading else '') or candidate.title
    text = soup.get_text(' ', strip=True)
    resolution = re.search(r'Rozlišení\s*:\s*(\d{2,5}\s*x\s*\d{2,5})', text, re.I)
    duration = re.search(r'Délka\s*:\s*((?:\d{1,2}:)?\d{1,2}:\d{2})', text, re.I)
    width, height = parse_resolution(resolution.group(1)) if resolution else (0, 0)
    return replace(candidate, title=filename, filename=filename,
                   duration_sec=(parse_clock(duration.group(1)) if duration else None) or candidate.duration_sec,
                   width=width or candidate.width, height=height or candidate.height,
                   video_codec=infer_video_codec(filename) or candidate.video_codec,
                   mime_type=mimetypes.guess_type(filename)[0] or 'application/octet-stream',
                   download_url=url, sample_url=url)
