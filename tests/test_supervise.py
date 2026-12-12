from datetime import UTC, datetime, timedelta

import pytest

from sdilej_serialy.supervise import decision, github, settle_runs, finishing_run

NOW = datetime(2026, 10, 27, 15, tzinfo=UTC)


def run(status='completed', minutes=60, **fields):
    at = (NOW - timedelta(minutes=minutes)).isoformat()
    return dict(id=123, status=status, created_at=at, updated_at=at,
                conclusion='success', **fields)


@pytest.mark.parametrize('kind', ['source', 'upload'])
def test_missing_enabled_lane_is_scheduled_but_disable_is_respected(kind):
    assert decision(kind, enabled=True, runs=[], now=NOW)['action'] == 'dispatch'
    assert decision(kind, enabled=False, runs=[], now=NOW)['reason'] == 'disabled'


@pytest.mark.parametrize('disabled_kind', ['source', 'upload'])
def test_supervisor_reports_disabled_workflow_and_dispatches_other_lane(
        monkeypatch, tmp_path, capsys, disabled_kind):
    import json
    import sys

    from sdilej_serialy import dual, supervise

    (tmp_path / 'state.json').write_text('{}')
    monkeypatch.setattr(dual, 'load', lambda root, generation: (tmp_path, None, []))
    monkeypatch.setattr(sys, 'argv', ['supervise', '--generation', 'test', '--apply'])
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('GITHUB_WORKSPACE', str(tmp_path))
    for name in ('SOURCE_PREPARATION_ENABLED', 'DUAL_ENABLED', 'DUAL_FULL_ENABLED'):
        monkeypatch.setenv(name, 'true')

    disabled_workflow = supervise.WORKFLOWS[disabled_kind]
    dispatches = []

    def github(repository, path, *, payload=None):
        if '/runs?' in path:
            return {'workflow_runs': []}
        if path.endswith('/dispatches'):
            dispatches.append((path, payload))
            return None
        return {'state': 'disabled_manually' if path.endswith('/' + disabled_workflow) else 'active'}

    monkeypatch.setattr(supervise, 'github', github)
    supervise.main()

    active_kind = 'upload' if disabled_kind == 'source' else 'source'
    active_workflow = supervise.WORKFLOWS[active_kind]
    inputs = {'mode': 'full'} if active_kind == 'upload' else {}
    assert dispatches == [(f'actions/workflows/{active_workflow}/dispatches', {'ref': 'main', 'inputs': inputs})]
    decisions = json.loads(capsys.readouterr().out)['decisions']
    assert decisions[disabled_kind] == dict(action='wait', reason='workflow_disabled', workflow_state='disabled_manually')
    assert decisions[active_kind]['action'] == 'dispatch'


@pytest.mark.parametrize('status', ['queued', 'pending', 'in_progress', 'waiting', 'requested'])
def test_existing_lane_is_not_duplicated(status):
    assert decision('upload', enabled=True, runs=[run(status)], now=NOW)['action'] == 'wait'


def test_source_heartbeat_can_replace_only_read_only_worker():
    stale = dict(run_id='123', updated_at=(NOW - timedelta(minutes=25)).isoformat())
    assert decision('source', enabled=True, runs=[run('in_progress')], now=NOW, report=stale) == dict(
        action='cancel_source', reason='missing_source_heartbeat', run_id=123)
    assert decision('upload', enabled=True, runs=[run('in_progress')], now=NOW, report=stale)['action'] == 'wait'
    fresh = dict(stale, updated_at=(NOW - timedelta(minutes=2)).isoformat())
    assert decision('source', enabled=True, runs=[run('in_progress')], now=NOW, report=fresh)['action'] == 'wait'
    # A still-running pre-upgrade producer has no run ID in its heartbeat.
    fresh.pop('run_id')
    assert decision('source', enabled=True, runs=[run('in_progress')], now=NOW, report=fresh)['action'] == 'wait'


def test_startup_gets_a_bounded_grace_period_and_old_heartbeat_cannot_mask_stall():
    assert decision('source', enabled=True, runs=[run('in_progress', minutes=29)], now=NOW)['action'] == 'wait'
    old = dict(run_id=122, updated_at=NOW.isoformat())
    assert decision('source', enabled=True, runs=[run('in_progress')], now=NOW, report=old)['action'] == 'cancel_source'


def test_integrity_halt_and_full_reserve_are_not_overridden():
    assert decision('upload', enabled=True, runs=[], now=NOW, halted=True)['reason'] == 'integrity_halt_requires_review'
    assert decision('source', enabled=True, runs=[], now=NOW, needed=False)['reason'] == 'reserve_sufficient'


def test_early_source_exit_is_followed_without_waiting_for_cron_but_empty_runs_back_off():
    latest = run(minutes=1)
    report = dict(run_id=123, prepared_this_run=2)
    assert decision('source', enabled=True, runs=[latest], now=NOW, report=report)['action'] == 'dispatch'
    report['prepared_this_run'] = 0
    assert decision('source', enabled=True, runs=[latest], now=NOW, report=report)['reason'] == 'restart_backoff'
    report['search_health'] = dict(restart_required=True)
    assert decision('source', enabled=True, runs=[latest], now=NOW, report=report)['action'] == 'dispatch'
    assert decision('source', enabled=True, runs=[run(minutes=11)], now=NOW)['action'] == 'dispatch'


def test_failed_setup_does_not_create_an_immediate_restart_loop():
    latest = run(minutes=1)
    latest['conclusion'] = 'failure'
    for kind in ('source', 'upload'):
        assert decision(kind, enabled=True, runs=[latest], now=NOW)['reason'] == 'restart_backoff'


def test_cancelled_pending_schedule_does_not_delay_automatic_handoff():
    latest = run(minutes=1)
    latest['conclusion'] = 'cancelled'
    for kind in ('source', 'upload'):
        assert decision(kind, enabled=True, runs=[latest], now=NOW)['action'] == 'dispatch'


def test_uncertain_dispatch_is_not_repeated_or_logged_with_secrets(monkeypatch):
    import subprocess
    from sdilej_serialy import supervise
    calls = []
    def timeout(*args, **kwargs):
        calls.append((args, kwargs))
        raise subprocess.TimeoutExpired('private-token', 45, output='signed-address')
    monkeypatch.setattr(supervise.subprocess, 'run', timeout)
    with pytest.raises(RuntimeError) as exc:
        github('owner/repo', 'actions/workflows/dual.yml/dispatches', payload={'ref': 'main'})
    assert len(calls) == 1
    assert 'private-token' not in str(exc.value) and 'signed-address' not in str(exc.value)


@pytest.mark.parametrize('total,status,expected', [(1, 'completed', 'completed'),
                                                (2, 'completed', 'in_progress'),
                                                (1, 'in_progress', 'in_progress')])
def test_lagging_run_status_requires_every_job_to_be_confirmed_finished(monkeypatch, total, status, expected):
    from sdilej_serialy import supervise
    monkeypatch.setattr(supervise, 'github', lambda *a: dict(total_count=total, jobs=[dict(
        status=status, conclusion='success', completed_at=NOW.isoformat())]))
    settled = settle_runs('owner/repo', [run('in_progress')])
    assert settled[0]['status'] == expected
    if expected == 'completed':
        assert settled[0]['conclusion'] == 'success' and settled[0]['updated_at'] == NOW.isoformat()


@pytest.mark.parametrize('started', [None, (NOW - timedelta(minutes=2)).isoformat()])
def test_pending_time_cannot_exhaust_actual_source_worker_startup_grace(monkeypatch, started):
    from sdilej_serialy import supervise
    jobs = [dict(status='in_progress', started_at=started)] if started else []
    monkeypatch.setattr(supervise, 'github', lambda *a: dict(total_count=len(jobs), jobs=jobs))
    settled = settle_runs('owner/repo', [run('in_progress', minutes=120)])
    assert decision('source', enabled=True, runs=settled, now=NOW)['action'] == 'wait'


@pytest.mark.parametrize('kind', ['source', 'upload'])
def test_finishing_work_enqueues_successor_only_when_no_peer_is_scheduled(kind):
    current = run('in_progress')
    report = dict(run_id=123, prepared_this_run=1)
    runs = finishing_run([current], '123', NOW)
    assert current['status'] == 'in_progress'
    assert decision(kind, enabled=True, runs=runs, now=NOW, report=report)['action'] == 'dispatch'
    pending = dict(run('pending'), id=124)
    runs = finishing_run([current, pending], '123', NOW)
    assert decision(kind, enabled=True, runs=runs, now=NOW, report=report)['action'] == 'wait'


def test_handoff_retains_empty_run_backoff_and_rejects_unknown_caller():
    cancelled_peer = dict(run(minutes=1), id=124, conclusion='cancelled')
    runs = finishing_run([run('in_progress'), cancelled_peer], '123', NOW)
    assert decision('source', enabled=True, runs=runs, now=NOW,
                    report=dict(run_id=123, prepared_this_run=0))['reason'] == 'restart_backoff'
    for caller in (None, '999'):
        with pytest.raises(ValueError):
            finishing_run([run('in_progress')], caller, NOW)


def test_upload_hands_off_after_three_consecutive_login_failures(tmp_path):
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    workflow = Path('.github/workflows/dual.yml').read_text()
    step = workflow.split('      - name: Upload a shared queue', 1)[1].split('\n      - ', 1)[0]
    script = textwrap.dedent(step.split('        run: |\n', 1)[1])
    (tmp_path / 'dual/test').mkdir(parents=True)
    commands = """
date() { echo 1000; }
git() { :; }
pip() { :; }
sleep() { echo "delay=$1"; }
batch=0
python() {
  if [[ "$1" != -m ]]; then
    "$PYTHON_BINARY" "$@"
    return
  fi
  batch=$((batch + 1))
  echo "batch=$batch"
  case "$batch" in
    1|2|4|5|6)
      echo '{"remaining": 10, "retry_delay_seconds": 300, "target_login_unavailable": true}' ;;
    3)
      echo '{"remaining": 10, "retry_delay_seconds": 60, "target_login_unavailable": false}' ;;
    *) return 1 ;;
  esac > dual/test/report.json
}
"""
    result = subprocess.run(['bash', '-c', commands + script], cwd=tmp_path, capture_output=True,
                            text=True, env=dict(os.environ, DUAL_GENERATION='test',
                                                DUAL_MODE='full', PYTHON_BINARY=sys.executable))
    assert result.returncode == 0, result.stderr
    expected = [line for batch, delay in enumerate([300, 300, 60, 300, 300, 300], 1)
                for line in (f'batch={batch}', f'delay={delay}')]
    assert result.stdout.splitlines() == [*expected, 'Handing off after three consecutive target login failures']


@pytest.mark.parametrize('push_status,attempts', [(0, 1), (1, 5)])
def test_upload_cleanup_requires_confirmed_push_before_successful_handoff(push_status, attempts):
    import os
    import subprocess
    import textwrap
    from pathlib import Path
    workflow = Path('.github/workflows/dual.yml').read_text()
    step = workflow.split('      - name: Preserve progress after interruption\n', 1)[1].split('\n      - ', 1)[0]
    script = textwrap.dedent(step.split('        run: |\n', 1)[1])
    fake_git = 'git() { if [[ "$1" == push ]]; then echo push; return "$PUSH_STATUS"; fi; return 0; }\nsleep() { :; }\n'
    result = subprocess.run(['bash', '-c', fake_git + script], capture_output=True, text=True,
                            env=dict(os.environ, DUAL_GENERATION='test', PUSH_STATUS=str(push_status)))
    assert result.returncode == push_status
    assert result.stdout.splitlines() == ['push'] * attempts


def test_source_login_cooldown_defers_discovery_only():
    resume = NOW + timedelta(minutes=5)
    assert decision('source', enabled=True, runs=[], now=NOW, source_resume_at=resume) == {
        'action': 'wait', 'reason': 'source_login_cooldown', 'retry_after': resume.isoformat(),
    }
    assert decision('source', enabled=True, runs=[], now=resume, source_resume_at=resume)['action'] == 'dispatch'
    assert decision('upload', enabled=True, runs=[], now=NOW, source_resume_at=resume)['action'] == 'dispatch'
