"""Check the authenticated original-download entitlement before discovery."""
import argparse
from contextlib import contextmanager, ExitStack
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from bs4 import BeautifulSoup
from sdilej_serialy.media import fastshare, sdilej

from .auth import source_login_deadline, source_login_with_retry, source_retry_after
from .pipeline import atomic_json
from .git_state import GitCheckpointPersister, persist_source_checkpoint
from .resilience import error_evidence
from .fastshare_source import FASTSHARE, configured_source, login_with_retry, preparation_path
from .fastshare_source import credentials as fastshare_credentials


def account_status(html):
    soup = BeautifulSoup(html, 'html.parser')
    for card in soup.select('.settings-card'):
        header = card.select_one('.settings-card-header')
        if not header or header.get_text(' ', strip=True).casefold() != 'neomezené stahování':
            continue
        badge = card.select_one('.settings-row-status .status-badge')
        status = badge.get_text(' ', strip=True).casefold() if badge else ''
        return {'aktivní': 'active', 'neaktivní': 'inactive'}.get(status, 'unknown')
    return 'unknown'


def check(session):
    settings = getattr(session, 'source_settings_html', None)
    if settings is not None:
        del session.source_settings_html
        return account_status(settings)
    response = session.get('https://sdilej.cz/nastaveni', allow_redirects=False, timeout=30)
    response.raise_for_status()
    return account_status(response.text) if response.status_code == 200 else 'unknown'


def access_error_evidence(error):
    evidence = error_evidence(error)
    response = getattr(error, 'response', None)
    if evidence.get('http_status') not in (403, 429):
        return evidence
    # Keep only recognized methods and booleans. Headers, redirect URLs and
    # bodies may contain identifiers or credentials.
    method = getattr(getattr(response, 'request', None), 'method', None)
    if method in ('GET', 'POST'):
        evidence['request_method'] = method
    evidence['cloudflare_ray_present'] = 'CF-Ray' in response.headers
    evidence['cloudflare_challenge'] = response.headers.get('CF-Mitigated', '').lower() == 'challenge'
    return evidence


def output_available(available):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write(f"available={str(available).lower()}\n")


@contextmanager
def verified_source(root, generation, connect):
    """Check entitlement and hand the same authenticated session to the caller."""
    now = datetime.now(UTC)
    report = dict(checked_at=now.isoformat(), run_id=os.environ.get('GITHUB_RUN_ID'))
    resume_at = source_login_deadline(root, generation, now)
    path = root / 'reports/source-access.json'
    previous = json.loads(path.read_text()) if path.exists() else {}
    streak = previous.get('rate_limit_streak', int(previous.get('error', {}).get('http_status') == 429))
    with ExitStack() as stack:
        session = None
        if resume_at:
            report['status'] = 'rate_limited'
        else:
            try:
                session = stack.enter_context(connect())
                report['status'] = check(session)
                report['source_session_restored'] = bool(getattr(session, 'source_session_restored', False))
                streak = 0
            except Exception as error:
                report.update(status='check_failed', error=access_error_evidence(error))
                if report['error'].get('http_status') == 429:
                    streak = min(streak + 1, 3)
                    resume_at = source_retry_after(error, datetime.now(UTC),
                                                   minimum_minutes=30 * 2 ** (streak - 1))
        if streak:
            report['rate_limit_streak'] = streak
        if resume_at:
            report['source_login_resume_at'] = resume_at.isoformat()
        report['available'] = report['status'] == 'active'
        record_access(root, report)
        yield session if report['available'] else None


@contextmanager
def verified_fastshare(root, connect):
    """Check the paid FastShare entitlement; it shares no Sdilej cooldown."""
    report = dict(checked_at=datetime.now(UTC).isoformat(), run_id=os.environ.get('GITHUB_RUN_ID'),
                  source=FASTSHARE)
    with ExitStack() as stack:
        session = None
        try:
            session = stack.enter_context(connect())
            report['status'] = fastshare.account_status(session)
        except Exception as error:
            report.update(status='check_failed', error=access_error_evidence(error))
        report['available'] = report['status'] == 'active'
        record_access(root, report, path=preparation_path(root, 'access', FASTSHARE))
        yield session if report['available'] else None


def record_access(root, report, *, path=None):
    path = path or root / 'reports/source-access.json'
    atomic_json(path, report)
    persist_source_checkpoint(GitCheckpointPersister(root), path)
    output_available(report['available'])
    print(json.dumps(report))
    if report.get('source_login_resume_at'):
        print('::warning::Source rate limit cooldown is active. Episode checks are deferred.')
    elif not report['available']:
        print('::warning::Original download access is unavailable; check the source account subscription. Episode checks are deferred.')


def main(*, cooldown_only=False):
    root = Path(os.environ.get('GITHUB_WORKSPACE', Path.cwd()))
    generation = os.environ.get('DUAL_GENERATION')
    if configured_source() == FASTSHARE:
        if cooldown_only:
            output_available(True)
            return
        with verified_fastshare(root, lambda: login_with_retry(*fastshare_credentials())):
            pass
        return
    if cooldown_only:
        deadline = source_login_deadline(root, generation, datetime.now(UTC))
        output_available(deadline is None)
        if deadline:
            print(f'Source cooldown until {deadline.isoformat()}; skipping discovery setup.')
        return
    with verified_source(root, generation,
            lambda: source_login_with_retry(sdilej.login, os.environ['SDILEJ_EMAIL'], os.environ['SDILEJ_PASSWORD'])):
        pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--cooldown-only', action='store_true')
    main(cooldown_only=parser.parse_args().cooldown_only)
