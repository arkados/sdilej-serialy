import json
from types import SimpleNamespace

import pytest

from sdilej_serialy import inventory

PAGE = '''<html><body>{rows}{pager}</body></html>'''
ROW = ('<section><h3>{name}</h3><a href="?uploadedVideoListing-videoId={id}'
       '&do=uploadedVideoListing-deleteVideo">x</a></section>')


def page(ids, pager=''):
    rows = ''.join(ROW.format(id=i, name=f'Serie S01E{int(i) % 90:02d} - X.mkv') for i in ids)
    return '<div class="uploadedVideoListing">' + PAGE.format(rows=rows, pager=pager)


class Session:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        key = url.split('page=')[1] if 'page=' in url else '1'
        return SimpleNamespace(text=self.pages[key], url=url, raise_for_status=lambda: None)


def pager(*numbers):
    return ''.join(f'<a href="/profil/nahrana-videa?uploadedVideoListing-page={n}">{n}</a>' for n in numbers)


def test_collect_reads_numbered_pages_until_a_batch_adds_nothing():
    pages = {'1': page([1, 2], pager(2, 3)), '2': page([3, 4], pager(1, 3)), '3': page([5], pager(1, 2))}
    session = Session(pages)
    original = session.get

    def get(url, params=None, timeout=None):
        key = url.split('page=')[1] if 'page=' in url else '1'
        if key not in pages:
            pages[key] = page([])
        return original(url, params, timeout)

    session.get = get
    result = inventory.collect(session, delay=0, workers=2, sleep=lambda s: None)
    assert sorted(result['rows'], key=int) == ['1', '2', '3', '4', '5']
    assert result['exhausted']


def test_collect_refuses_unavailable_listing_and_reports_page_limit():
    with pytest.raises(RuntimeError):
        inventory.collect(Session({'1': '<html>login</html>'}), sleep=lambda s: None)
    pages = {'1': page([1], pager(2))}
    for n in range(2, 30):
        pages[str(n)] = page([n])
    result = inventory.collect(Session(pages), max_pages=6, delay=0, workers=2, sleep=lambda s: None)
    assert not result['exhausted'] and inventory.judge(result, 3) == 'page_limit'


def test_judge_accepts_only_counts_matching_the_portal_statistics():
    rows = {str(i): {} for i in range(1000)}
    done = dict(rows=rows, exhausted=True)
    assert inventory.judge(done, 1000) == 'ok'
    assert inventory.judge(done, 1004) == 'ok'
    assert inventory.judge(done, 1100) == 'count_mismatch'
    assert inventory.judge(done, None) == 'stats_unavailable'
    capped = dict(rows={str(i): {} for i in range(19500)}, exhausted=True)
    assert inventory.judge(capped, 23800) == 'capped'


def make_root(tmp_path):
    directory = tmp_path / 'dual' / 'g'
    directory.mkdir(parents=True)
    state = {'episodes': {
        '1:1:1': dict(target_account='a', episode_key='s:s1:e1',
                      upload=dict(target_video_id='10', display_name='S S01E01', uploaded_at='t')),
        '1:1:2': dict(target_account='b', episode_key='s:s1:e2',
                      upload=dict(target_video_id='20', display_name='S S01E02', uploaded_at='t')),
        '1:1:3': dict(target_account='a', prepared_target=dict(target_video_id='11'))}}
    (directory / 'state.json').write_text(json.dumps(state))
    (directory / 'manifest.jsonl').write_text(json.dumps(
        dict(identity='1:1:1', selected=dict(source_id=7, url='https://sdilej.cz/7/x'))) + '\n')
    return tmp_path


def test_export_ledger_keeps_source_account_target_and_date(tmp_path):
    rows = inventory.export_ledger(make_root(tmp_path), 'g')
    assert [r['target_id'] for r in rows] == ['10', '20']
    assert rows[0]['source_id'] == 7 and rows[0]['account'] == 'a' and rows[0]['uploaded_at'] == 't'
    assert rows[1]['source_id'] is None


def test_compare_reports_orphans_missing_wrong_account_and_duplicates(tmp_path):
    ledger = inventory.load_ledger(make_root(tmp_path), 'g')
    inv = {'a': [dict(id='10', key='s:s1:e1'), dict(id='11', key='s:s1:e3'), dict(id='99', key='s:s1:e9'),
                 dict(id='98', key='s:s1:e9'), dict(id='20', key='s:s1:e2')],
           'b': []}
    report = inventory.compare(inv, ledger)
    a, b = report['a'], report['b']
    assert a['orphan_sample'] == ['98', '99'] and a['wrong_account_sample'] == ['20']
    assert a['duplicate_episode_count'] == 1 and a['missing_count'] == 0
    assert b['missing_sample'] == ['20'] and b['missing_ids'] == ['20']


def test_stale_snapshot_keeps_last_good_rows_and_never_writes_to_target(tmp_path):
    root = make_root(tmp_path)
    out = tmp_path / 'inv'
    out.mkdir()
    inventory.write_rows(out / 'a.jsonl', [dict(id='10', name='n', key='s:s1:e1', processing=False)])
    inventory.write_rows(out / 'b.jsonl', [])
    sessions = {'a': Session({'1': page([10])}), 'b': Session({'1': page([])})}
    sessions['a'].get = lambda url, params=None, timeout=None: SimpleNamespace(
        text='<html>stats</html>' if 'statistiky' in url else page([10]), url=url, status_code=200,
        raise_for_status=lambda: None)
    sessions['b'].get = sessions['a'].get
    report = inventory.run(root, out, 'g', sessions, delay=0, sleep=lambda s: None)
    assert report['accounts']['a']['verdict'] == 'stats_unavailable'
    assert report['accounts']['a']['stale_since']
    assert (out / 'a.jsonl').read_text().count('\n') == 1
    assert (out / 'ledger.jsonl').exists()


def test_unlisted_videos_are_confirmed_by_their_durable_id():
    def get(url, params=None, timeout=None):
        found = params['videoId'] == '1'
        return SimpleNamespace(status_code=200 if found else 404, text='Změna složky videa',
                               raise_for_status=lambda: None)

    result = inventory.verify_unlisted(SimpleNamespace(get=get), ['1', '2'], sleep=lambda s: None)
    assert result == {'1': True, '2': False}
