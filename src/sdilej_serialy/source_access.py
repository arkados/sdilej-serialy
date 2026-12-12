"""Check the authenticated original-download entitlement before discovery."""
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from bs4 import BeautifulSoup
from sdilej_serialy.media import sdilej

from .auth import source_login_deadline, source_login_with_retry, source_retry_after
from .pipeline import atomic_json
from .git_state import GitCheckpointPersister, persist_source_checkpoint
from .resilience import error_evidence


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
    response = session.get('https://sdilej.cz/nastaveni', allow_redirects=False, timeout=30)
    response.raise_for_status()
    return account_status(response.text) if response.status_code == 200 else 'unknown'


def main():
    root = Path(os.environ.get('GITHUB_WORKSPACE', Path.cwd()))
    now = datetime.now(UTC)
    report = dict(checked_at=now.isoformat(), run_id=os.environ.get('GITHUB_RUN_ID'))
    resume_at = source_login_deadline(root, os.environ.get('DUAL_GENERATION'), now)
    if resume_at:
        report['status'] = 'rate_limited'
    else:
        try:
            with source_login_with_retry(sdilej.login, os.environ['SDILEJ_EMAIL'], os.environ['SDILEJ_PASSWORD']) as session:
                report['status'] = check(session)
        except Exception as error:
            report.update(status='check_failed', error=error_evidence(error))
            resume_at = source_retry_after(error, datetime.now(UTC))
    if resume_at:
        report['source_login_resume_at'] = resume_at.isoformat()
    report['available'] = report['status'] == 'active'
    path = root / 'reports/source-access.json'
    atomic_json(path, report)
    persist_source_checkpoint(GitCheckpointPersister(root), path)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write(f"available={str(report['available']).lower()}\n")
    print(json.dumps(report))
    if resume_at:
        print('::warning::Source rate limit cooldown is active. Episode checks are deferred.')
    elif not report['available']:
        print('::warning::Original download access is unavailable; check the source account subscription. Episode checks are deferred.')


if __name__ == '__main__':
    main()
