"""Bounded retries for transient authentication transport failures."""
import fcntl
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import requests


class TargetLoginUnavailable(RuntimeError):
    """The target did not confirm a session; no upload is authorized."""


def target_login_with_retry(login, email, password):
    """Preserve HTTP failures hidden by the SDK's profile verification."""
    from sdilej_serialy.media.prehrajto import BASE_URL, PrehrajtoError

    def attempt(email, password):
        session = requests.Session()
        def check_status(response, **kwargs):
            # A forbidden public landing page precedes credential submission;
            # it cannot establish that an account/password was rejected.
            if (response.status_code == 403 and response.request.method == 'GET'
                    and response.url.rstrip('/') == BASE_URL):
                raise TargetLoginUnavailable('Public target login page is temporarily unavailable')
            # The SDK checks login POST status but turns every non-200 profile
            # response, including 503, into a permanent authentication error.
            response.raise_for_status()
        session.hooks['response'].append(check_status)
        try:
            result = login(email, password, session=session)
        except Exception as error:
            session.close()
            if (isinstance(error, PrehrajtoError)
                    and str(error) == 'Target account login verification failed'):
                raise TargetLoginUnavailable('Target session verification is inconclusive') from error
            raise
        session.hooks['response'].remove(check_status)
        return result

    return login_with_retry(attempt, email, password)


def source_login_with_retry(login, email, password):
    """Stop at a source rate limit instead of resubmitting the login."""
    directory = os.environ.get('SDILEJ_SESSION_CACHE_DIR')
    key = os.environ.get('SDILEJ_SESSION_CACHE_KEY')
    if not directory or not key:
        return login_with_retry(login, email, password, defer_rate_limit=True)

    from .source_session import SourceSessionCache

    cache = SourceSessionCache(directory, key, email, password)
    cache.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Discovery and transfer can start simultaneously on the same host.
    with cache.path.with_suffix('.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        return _cached_login(cache, login, email, password)


def _cached_login(cache, login, email, password):
    session = cache.restore()
    restored = session is not None
    if not restored:
        session = login_with_retry(login, email, password, defer_rate_limit=True)
    try:
        cache.save(session)
    except Exception:
        session.close()
        raise
    print(f'source_session={"restored" if restored else "fresh_login"}', flush=True)
    return session


def source_retry_after(error, now, *, minimum_minutes=30):
    response = getattr(error, 'response', None)
    if getattr(response, 'status_code', None) != 429:
        return None
    # Repeated login attempts after a 15-minute pause still received 429.
    delay = now + timedelta(minutes=minimum_minutes)
    value = response.headers.get('Retry-After', '').strip()
    try:
        if value.isascii() and value.isdigit():
            requested = now + timedelta(seconds=int(value))
        else:
            requested = parsedate_to_datetime(value)
            if requested.tzinfo is None:
                requested = requested.replace(tzinfo=UTC)
        return max(delay, requested)
    except (TypeError, ValueError, OverflowError):
        return delay


def source_login_deadline(root, generation, now, alias=None):
    """Observe the source account's last durable cooldown in both workflows."""
    paths = [] if alias else [root / 'reports/source-access.json']
    if generation and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', generation):
        paths.append(root / 'dual' / generation / 'report.json')
    deadline = None
    for path in paths:
        if path.exists():
            report = json.loads(path.read_text())
            resume_at = (report.get('dedicated_source_resume_at', {}).get(alias) if alias
                         else report.get('source_login_resume_at'))
            if resume_at:
                when = datetime.fromisoformat(resume_at)
                if when > now and (deadline is None or when > deadline):
                    deadline = when
    return deadline


def login_with_retry(login, email, password, *, defer_rate_limit=False):
    for attempt in range(3):
        try:
            return login(email, password)
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError, TargetLoginUnavailable) as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if status == 429 and defer_rate_limit:
                raise
            if isinstance(error, requests.HTTPError) and not (status == 429 or status and 500 <= status <= 599):
                raise
            if attempt == 2:
                raise
            # Never include URLs, response bodies, cookies, or credentials.
            print(f'login_retry={attempt + 1} error={type(error).__name__} status={status}', flush=True)
            time.sleep(2 ** (attempt + 1))
