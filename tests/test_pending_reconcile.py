import pytest

from sdilej_serialy import pending_reconcile
from sdilej_serialy.pipeline import EpisodeState


def make(tmp_path, records):
    state = EpisodeState(tmp_path / 'state.json')
    state.data['episodes'].update(records)
    rows = [dict(identity=i, display_name=f'Show S01E0{n}',
                 episode=dict(series_id=1, season=1, episode=n, series_title='Show', title='x',
                              identity=i) if False else None) for n, i in enumerate(records, 1)]
    return state, rows


@pytest.fixture
def episodes(monkeypatch):
    monkeypatch.setattr(pending_reconcile.Episode, 'from_dict', staticmethod(lambda d: type('E', (), {'identity': d['identity']})()))


def record(account='a', video='100'):
    return dict(target_account=account, prepared_target=dict(target_video_id=video, size_bytes=1),
                source=dict(display_name='Show S01E01'))


def test_listed_allocation_becomes_uploaded_and_missing_one_is_released(tmp_path, monkeypatch, episodes):
    state, rows = make(tmp_path, {'1:1:1': record(video='100'), '1:1:2': record(video='200')})
    for row in rows:
        row['episode'] = dict(identity=row['identity'])
    monkeypatch.setattr(pending_reconcile, 'existing_episode',
                        lambda session, name, known: known if known == '100' else None)
    result = pending_reconcile.reconcile_pending(state, rows, {'a': object()})
    assert result == dict(confirmed=1, released=1, skipped=0)
    done = state.data['episodes']['1:1:1']
    assert done['upload']['target_video_id'] == '100' and 'prepared_target' not in done
    free = state.data['episodes']['1:1:2']
    assert 'prepared_target' not in free and 'upload' not in free


def test_unreadable_target_keeps_the_allocation(tmp_path, monkeypatch, episodes):
    state, rows = make(tmp_path, {'1:1:1': record()})
    rows[0]['episode'] = dict(identity='1:1:1')
    def broken(*args):
        raise RuntimeError('Target listing unavailable; refusing new upload')
    monkeypatch.setattr(pending_reconcile, 'existing_episode', broken)
    result = pending_reconcile.reconcile_pending(state, rows, {'a': object()}, log=lambda *a, **k: None)
    assert result['skipped'] == 1
    assert state.data['episodes']['1:1:1']['prepared_target']['target_video_id'] == '100'


def test_allocation_without_a_real_target_id_is_left_alone(tmp_path, monkeypatch, episodes):
    state, rows = make(tmp_path, {'1:1:1': record(video='creation')})
    rows[0]['episode'] = dict(identity='1:1:1')
    monkeypatch.setattr(pending_reconcile, 'existing_episode', lambda *a: None)
    assert pending_reconcile.reconcile_pending(state, rows, {'a': object()})['skipped'] == 1
    assert state.data['episodes']['1:1:1']['prepared_target']
