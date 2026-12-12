from datetime import UTC, datetime, timedelta
import json

import pytest
from sdilej_serialy.source_access import account_status, check
from types import SimpleNamespace


@pytest.mark.parametrize('label,expected', [('Aktivní','active'),('Neaktivní','inactive'),('','unknown')])
def test_only_explicit_entitlement_status_is_accepted(label, expected):
    html = f'''<nav>Aktivní Neomezené stahování</nav><div class="settings-card">
    <div class="settings-card-header">Neomezené stahování</div>
    <div class="settings-row-status"><span class="status-badge">{label}</span></div></div>'''
    assert account_status(html) == expected


def test_other_account_cards_and_pricing_pages_do_not_prove_entitlement():
    assert account_status('<div class="settings-card"><div class="settings-card-header">Other</div><span class="status-badge">Aktivní</span></div>') == 'unknown'
    assert account_status('<h1>Neomezené stahování</h1>Aktivní') == 'unknown'


def test_login_redirect_cannot_be_accepted_as_an_active_account():
    response = SimpleNamespace(status_code=302, text='Aktivní', raise_for_status=lambda:None)
    assert check(SimpleNamespace(get=lambda *a,**k:response)) == 'unknown'

def test_reserve_check_observes_upload_login_cooldown(tmp_path, monkeypatch):
    from sdilej_serialy import source_access

    monkeypatch.setenv('GITHUB_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('DUAL_GENERATION', 'test')
    monkeypatch.delenv('GITHUB_OUTPUT', raising=False)
    report = tmp_path / 'dual/test/report.json'
    report.parent.mkdir(parents=True)
    (tmp_path / 'reports').mkdir()
    resume_at = (datetime.now(UTC) + timedelta(minutes=25)).isoformat()
    report.write_text(json.dumps({'source_login_resume_at': resume_at}))
    monkeypatch.setattr(source_access, 'persist_source_checkpoint', lambda *_: None)
    monkeypatch.setattr(source_access, 'source_login_with_retry',
                        lambda *_: pytest.fail('Reserve check ignored the uploader cooldown'))
    source_access.main()
    saved = json.loads((tmp_path / 'reports/source-access.json').read_text())
    assert saved['status'] == 'rate_limited'
    assert saved['source_login_resume_at'] == resume_at
    assert not saved['available']


def test_verified_session_is_reused_and_closed_after_preparation(tmp_path, monkeypatch):
    from sdilej_serialy import source_access

    calls = []

    class Session:
        def __enter__(self):
            calls.append('login')
            return self

        def __exit__(self, *_):
            calls.append('close')

    session = Session()
    monkeypatch.setattr(source_access, 'check', lambda client: 'active' if client is session else 'unknown')
    monkeypatch.setattr(source_access, 'record_access', lambda root, report: calls.append(report['status']))
    with source_access.verified_source(tmp_path, 'test', lambda: session) as authenticated:
        assert authenticated is session
        assert calls == ['login', 'active']
    assert calls == ['login', 'active', 'close']


def test_cooldown_preflight_avoids_login_and_preserves_rate_limit_evidence(tmp_path, monkeypatch):
    from sdilej_serialy import source_access

    monkeypatch.setenv('GITHUB_WORKSPACE', str(tmp_path))
    output = tmp_path / 'output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    report = tmp_path / 'reports/source-access.json'
    report.parent.mkdir()
    content = json.dumps({'source_login_resume_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat()})
    report.write_text(content)
    monkeypatch.setattr(source_access, 'source_login_with_retry', lambda *_: pytest.fail('Probe attempted a login'))
    source_access.main(cooldown_only=True)
    assert output.read_text() == 'available=false\n'
    assert report.read_text() == content


def test_repeated_limits_increase_durable_cooldown_without_extra_logins(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import requests
    from sdilej_serialy import source_access

    now = datetime(2026, 12, 12, 20, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            return now

    monkeypatch.setattr(source_access, 'datetime', Clock)
    monkeypatch.setattr(source_access, 'persist_source_checkpoint', lambda *_: None)
    monkeypatch.setattr(source_access, 'check', lambda _: 'active')
    monkeypatch.delenv('GITHUB_OUTPUT', raising=False)
    report = tmp_path / 'reports/source-access.json'
    attempts = []

    def limited():
        attempts.append(now)
        response = requests.Response()
        response.status_code = 429
        response.headers['Retry-After'] = '9000' if len(attempts) >= 4 else '0'
        raise requests.HTTPError(response=response)

    for index, wait_minutes in enumerate((30, 60, 120, 150), start=1):
        with source_access.verified_source(tmp_path, 'test', limited) as session:
            assert session is None
        saved = json.loads(report.read_text())
        deadline = now + timedelta(minutes=wait_minutes)
        assert saved['rate_limit_streak'] == min(index, 3)
        assert saved['source_login_resume_at'] == deadline.isoformat()
        with source_access.verified_source(tmp_path, 'test', limited) as session:
            assert session is None
        assert len(attempts) == index
        now = deadline
    with source_access.verified_source(tmp_path, 'test', lambda: nullcontext('session')) as session:
        assert session == 'session'
    assert 'rate_limit_streak' not in json.loads(report.read_text())


@pytest.mark.parametrize('challenge', ['', 'challenge'])
def test_forbidden_source_report_records_challenge_without_private_http_data(tmp_path, monkeypatch, challenge):
    import requests
    from sdilej_serialy import source_access

    monkeypatch.setattr(source_access, 'persist_source_checkpoint', lambda *_: None)
    monkeypatch.delenv('GITHUB_OUTPUT', raising=False)

    def rejected():
        response = requests.Response()
        response.status_code = 403
        response.request = requests.Request('GET', 'https://sdilej.cz/prihlasit?secret=private-token').prepare()
        response.headers.update({'CF-Ray': 'private-ray', 'CF-Mitigated': challenge,
                                 'Set-Cookie': 'SDILEJ=private-cookie'})
        raise requests.HTTPError('private-message', response=response)

    with source_access.verified_source(tmp_path, 'test', rejected) as session:
        assert session is None
    content = (tmp_path / 'reports/source-access.json').read_text()
    report = json.loads(content)
    assert 'private-' not in content
    assert report['error']['http_status'] == 403
    assert report['error']['request_method'] == 'GET'
    assert report['error']['cloudflare_ray_present'] is True
    assert report['error']['cloudflare_challenge'] is (challenge == 'challenge')
