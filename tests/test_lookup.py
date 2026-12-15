import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from sdilej_serialy import lookup, lookup_rules, replenish
from sdilej_serialy.episodes import episode_match
from sdilej_serialy.fastshare_source import FastShareEpisodeProvider, SearchMemo
from sdilej_serialy.media.models import Candidate, MatchTier
from sdilej_serialy.models import Episode

NOW = datetime(2026, 12, 15, 6, tzinfo=UTC)
ACCEPTED = (MatchTier.STRONG, MatchTier.SOLID)


def rows(series_id, title, original, seasons, runtime, *, missing_runtime=()):
    catalog = []
    for season, size in seasons.items():
        for number in range(1, size + 1):
            catalog.append(dict(episode_id=series_id * 1000 + season * 100 + number, series_id=series_id,
                                series_title=title, series_original_title=original, season=season,
                                episode=number, runtime_min=None if number in missing_runtime else runtime))
    return catalog


HEARTLAND = rows(1582, 'Ranč Heartland', 'Heartland', {1: 13, 2: 18, 3: 19}, 43)
ARABELA = rows(195, 'Arabela', 'Arabela', {1: 26}, 29, missing_runtime=range(14, 27))
ARABELA_RETURNS = rows(9761, 'Arabela se vrací aneb Rumburak králem Říše pohádek', None, {1: 25}, 30)
PLANET_EARTH = rows(998, 'Zázračná planeta', 'Planet Earth', {1: 11}, 50)
TINKER = rows(7798, 'Jeden musí z kola ven', 'Tinker Tailor Soldier Spy', {1: 7}, 50)
ZAPADAKOV = rows(4410, 'Zapadákov', 'Northern Exposure', {1: 8, 2: 7}, 46)
CATALOG = HEARTLAND + ARABELA + ARABELA_RETURNS + PLANET_EARTH + TINKER + ZAPADAKOV


def episode(identity, catalog=CATALOG, **extra):
    layout = replenish.with_catalog_layout(catalog)
    row = next(m for m in layout if Episode.from_dict(m).identity == identity)
    return Episode.from_dict(dict(row, **extra))


def row(source_id, title, duration):
    return dict(source_id=source_id, url=f'https://fastshare.cloud/{source_id[3:]}/file.mkv', title=title,
                size_bytes=1, duration_sec=duration, width=0, height=0)


# -- versioned re-evaluation ---------------------------------------------------

def test_heartland_range_name_needs_the_whole_catalog_layout():
    title = 'Ranč Heartland S01E09-13 Duch z minulosti'
    assert episode_match(episode('1582:1:9'), title)[0] == MatchTier.STRONG
    bare = Episode.from_dict(next(m for m in HEARTLAND if m['season'] == 1 and m['episode'] == 9))
    assert episode_match(bare, title)[0] == MatchTier.REJECT


def test_old_multi_season_miss_is_re_evaluated_once_despite_its_backoff():
    metadata = dict(next(m for m in replenish.with_catalog_layout(HEARTLAND)
                         if (m['season'], m['episode']) == (1, 9)), _lookup_revision=lookup.LOOKUP_REVISION)
    # The production record of 2026-12-14: no matcher revision, a daily backoff.
    record = dict(status='deferred', reason='no_matches', consecutive_failures=1,
                  at='2026-12-14T21:30:00+00:00', retry_after='2026-12-15T21:31:00+00:00')
    assert not replenish.needs_rematch(record, metadata)  # single-season only
    assert replenish.preparation_due(record, metadata, None, NOW)
    done = dict(record, lookup_revision=lookup.LOOKUP_REVISION, matcher_revision=replenish.MATCHER_REVISION)
    assert not replenish.preparation_due(done, metadata, None, NOW)
    # Other sources do not mark their catalog; their misses keep the backoff.
    plain = {k: v for k, v in metadata.items() if k != '_lookup_revision'}
    assert not replenish.preparation_due(record, plain, None, NOW)
    # A newly approved rule for the series re-queues the miss once more.
    ruled = dict(metadata, lookup_rules_revision='abc')
    assert replenish.preparation_due(done, ruled, None, NOW)
    assert not replenish.preparation_due(dict(done, lookup_rules_revision='abc'), ruled, None, NOW)


# -- miss classes --------------------------------------------------------------

def test_a_sequel_named_with_the_episode_number_is_an_identity_collision():
    arabela = episode('195:1:14')
    sequel = row('fs-1', 'Arabela se vrací (1993) E14 Podvodný sňatek', 1697)
    assert episode_match(arabela, sequel['title'])[0] == MatchTier.REJECT
    assert lookup.classify(arabela, [sequel], complete=True)['outcome'] == 'identity_collision'


def test_miss_classes_separate_unread_gaps_and_true_zero():
    heartland = episode('1582:2:4')
    other = row('fs-2', 'Ranc Heartland S02E05 Novy zacatek', 2580)
    assert lookup.classify(heartland, [other], complete=False)['outcome'] == 'incomplete_search'
    assert lookup.classify(heartland, [other], complete=True)['outcome'] == 'numbering_gap'
    assert lookup.classify(heartland, [], complete=True)['outcome'] == 'true_zero'
    assert lookup.classify(heartland, [], complete=True, error='429')['outcome'] == 'search_error'
    assert lookup.classify(heartland, [row('fs-3', 'Ranc Heartland S02E04', 2580)],
                           complete=True)['outcome'] == 'found'


@pytest.mark.parametrize('title, duration', [
    ('Dokumenty - Zazracna planeta - Zivot - 06 - Hmyz.avi', 2944),
    ('Zázračná planeta-Život na Zemi.06 Hmyz (Life) 720p CZ.mkv', 2940),
])
def test_a_different_series_under_the_same_czech_name_is_no_match(title, duration):
    assert episode_match(episode('998:1:6'), title)[0] == MatchTier.REJECT


@pytest.mark.parametrize('title', ['Jeden musí z kola ven (2011) CZ dabing', 'JAG 7x14 Jeden musi z kola ven'])
def test_a_film_or_another_show_with_the_title_is_no_match(title):
    for number in range(1, 8):
        assert episode_match(episode(f'7798:1:{number}'), title)[0] == MatchTier.REJECT


# -- public rows only ----------------------------------------------------------

def test_rows_keep_public_fields_only():
    candidate = Candidate('fs-7', 'https://fastshare.cloud/7/a.mkv', 'Arabela E07', 2, 1700,
                          download_url='https://data1.fastshare.cloud/secret')
    kept = lookup.sanitize_row(candidate)
    assert set(kept) == set(lookup.ROW_FIELDS) and lookup.safe_row(kept)
    assert 'secret' not in json.dumps(kept)
    assert lookup.sanitize_row(Candidate('fs-8', 'https://fastshare.cloud/8/a?hash=x', 'A', 1, 1)) is None
    assert not lookup.safe_row(dict(kept, download_url='x'))


# -- provider: shared pages, series rows, cursor ---------------------------------

class Api:
    """A fake public search: query -> list of pages of titles."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, query, page, session=None, page_size=200):
        with self.lock:
            self.calls.append((query.casefold(), page))
        titles = self.pages.get(query.casefold(), [[]])
        found = titles[page - 1] if page <= len(titles) else []
        rows = [Candidate(f'fs-{abs(hash(t)) % 10 ** 9}', f'https://fastshare.cloud/{abs(hash(t)) % 10 ** 9}/f.mkv',
                          t, 1, d) for t, d in found]
        return rows, max(len(titles), 1), {}


def provider(api, view=None):
    from test_fastshare import logged_in_session
    source = FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    source._api_search = api
    source.lookup_view = view or (lambda series_id: {})
    return source


def test_rows_seen_for_a_sibling_episode_are_found_without_new_requests():
    target = episode('1582:1:9')
    view = {1582: dict(rows=[row('fs-11', 'Ranč Heartland S01E09-13 Duch z minulosti', 2590)], cursors={})}
    api = Api({})
    source = provider(api, lambda series_id: view.get(series_id, {}))
    found = source.search(target)
    assert [c.source_id for c in found] == ['fs-11']
    assert found[0].match_evidence['lookup'] == 'series_rows'
    assert source.last_lookup['outcome'] == 'found'


def test_first_miss_reads_every_page_of_the_bare_title():
    target = episode('1582:2:4')
    filler = [[(f'Ranc Heartland S03E{n:02d}', 2580)] for n in range(1, 8)]
    filler[5] = [('Ranc Heartland 2x04 Zkouska', 2600)]
    api = Api({'ranc heartland': filler})
    found = provider(api).search(target)
    assert [c.title for c in found] == ['Ranc Heartland 2x04 Zkouska']
    assert ('ranc heartland', 6) in api.calls


def test_long_series_title_is_read_deeper_with_a_cursor(monkeypatch):
    monkeypatch.setattr(lookup, 'RESCUE_PAGES_PER_EPISODE', 3)
    target = episode('1582:2:4')
    filler = [[(f'Ranc Heartland S03E{n:02d}', 2580)] for n in range(1, 8)]
    filler[5] = [('Ranc Heartland 2x04 Zkouska', 2600)]
    api = Api({'ranc heartland': filler})
    source = provider(api)
    assert source.search(target) == []  # pages 3-5 read, the episode is on page 6
    first = source.last_lookup
    assert first['outcome'] == 'incomplete_search' and not first['complete']
    assert first['cursors']['ranc heartland'] == dict(next=6, total=7)
    state = lookup.LookupState.__new__(lookup.LookupState)
    state.series, state.queue = {}, {}
    state.merge(target, first, NOW)
    before = len(api.calls)
    source = provider(api, state.view)  # the next run: a new memo, the saved cursor
    found = source.search(target)
    assert [c.title for c in found] == ['Ranc Heartland 2x04 Zkouska']
    assert ('ranc heartland', 6) in api.calls[before:]
    assert not {('ranc heartland', 3), ('ranc heartland', 4), ('ranc heartland', 5)} & set(api.calls[before:])


def test_one_request_per_query_page_across_workers():
    memo = SearchMemo()
    calls = []

    def fetch():
        calls.append(1)
        time.sleep(.05)
        return [], 1, {}

    threads = [threading.Thread(target=memo.get, args=(('heartland', 1), fetch)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 1 and memo.hits == 3


def test_forked_workers_share_the_memo_and_the_view():
    source = provider(Api({}))
    worker = source.fork_worker()
    assert worker.search_memo is source.search_memo and worker.lookup_view is source.lookup_view


# -- queue -------------------------------------------------------------------------

def test_queue_holds_misses_per_series_and_skips_unchanged_items(tmp_path):
    state = lookup.LookupState(tmp_path / 'lookup.json')
    target = episode('195:1:14')
    state.merge(target, dict(outcome='identity_collision', rows=[
        row('fs-1', 'Arabela se vrací (1993) E14 Podvodný sňatek', 1697)], cursors={}), NOW)
    by_series = {195: replenish.with_catalog_layout(ARABELA)}
    state.enqueue(by_series, 'r1', NOW)
    item = state.queue['fastshare:195']
    assert item['missing'] == [dict(identity='195:1:14', outcome='identity_collision')]
    assert item['season_sizes'] == {'1': 26}
    state.save()
    again = lookup.LookupState(tmp_path / 'lookup.json')
    again.enqueue(by_series, 'r1', NOW + timedelta(hours=1))
    assert again.queue['fastshare:195']['queued_at'] == item['queued_at']
    again.enqueue(by_series, 'r2', NOW + timedelta(hours=1))
    assert again.queue['fastshare:195']['fingerprint'] != item['fingerprint']
    again.resolved(target)
    again.enqueue(by_series, 'r2', NOW)
    assert again.queue == {}


# -- rules validator -----------------------------------------------------------

def rule(series_id, alias, template, examples, season=1):
    return dict(key=lookup_rules.rule_key(series_id, season, 'A E#'), source='fastshare', series_id=series_id,
                season=season, release_group='A E#', template=template, alias=alias, status='active',
                catalog_title='', evidence='api search', examples=examples)


def example(identity, source_id, title, duration):
    return dict(identity=identity, source_id=source_id, title=title, duration_sec=duration)


SEQUEL = example('9761:1:14', 'fs-21', 'Arabela se vrací (1993) E14 Podvodný sňatek', 1697)


def test_a_shortened_title_with_reproducible_examples_is_approved():
    approved = rule(9761, 'Arabela se vraci', 'single_season', [SEQUEL])
    assert lookup_rules.validate_rule(approved, CATALOG) == []
    rules = lookup_rules.LookupRules([approved])
    decorated = rules.decorate(next(m for m in replenish.with_catalog_layout(CATALOG)
                                    if Episode.from_dict(m).identity == '9761:1:14'))
    assert episode_match(Episode.from_dict(decorated), SEQUEL['title'])[0] == MatchTier.STRONG
    assert decorated['lookup_rules_revision'] == rules.series_revision(9761)
    # The persisted episode carries the alias, so the transfer matches it too.
    assert Episode.from_dict(Episode.from_dict(decorated).to_dict()).lookup_aliases == ('Arabela se vraci',)


@pytest.mark.parametrize('bad, reason', [
    (rule(195, 'Arabela se vraci', 'single_season', [dict(SEQUEL, identity='195:1:14')]), 'shortened form'),
    (rule(998, 'Zazracna planeta Zivot na Zemi', 'single_season',
          [example('998:1:6', 'fs-31', 'Zázračná planeta-Život na Zemi.06 Hmyz (Life) 720p CZ.mkv', 2940)]),
     'shortened form'),
    (rule(7798, 'Jeden musi z kola ven', 'single_season',
          [example('7798:1:1', 'fs-41', 'Jeden musí z kola ven (2011) CZ dabing', 7661)]), 'does not match'),
    (rule(1582, 'Heartland', 'single_season',
          [example('1582:1:4', 'fs-51', 'Heartland E04', 2580)]), 'single-season'),
    (rule(9761, 'Arabela se vraci', 'single_season', [SEQUEL, dict(SEQUEL, identity='9761:1:15')]), 'two episodes'),
    (rule(9761, 'Arabela se vraci', 'single_season', [dict(SEQUEL, duration_sec=5400)]), 'runtime'),
    (rule(9761, 'Arabela se vraci', 'code', [SEQUEL]), 'template'),
    (rule(9761, 'Arabela.*', 'code', [SEQUEL]), 'plain series title'),
])
def test_unsafe_rules_are_vetoed(bad, reason):
    errors = lookup_rules.validate_rule(bad, CATALOG)
    assert any(reason in error for error in errors), errors


def test_approved_rules_in_the_repository_validate():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    payload = lookup_rules.load_rules_file(root)
    if not payload['rules']:
        return
    catalog = replenish.load_jsonl(root / 'backlog/series-episodes.jsonl.gz')
    for approved in payload['rules']:
        if approved['status'] == 'active':
            assert lookup_rules.validate_rule(approved, catalog, payload['rules']) == [], approved['key']


# -- coordinator ---------------------------------------------------------------

def fastshare_provider(discover):
    from types import SimpleNamespace
    from sdilej_serialy.fastshare_source import FASTSHARE
    source = SimpleNamespace(source=FASTSHARE, lookup_view=None, last_lookup=None, last_outcome=None)
    source.discover = lambda episode: discover(source, episode)
    return source


def test_full_layout_is_kept_when_the_selection_is_narrowed(tmp_path, monkeypatch):
    from test_replenish import setup
    from sdilej_serialy.fastshare_source import FASTSHARE
    setup(tmp_path, monkeypatch)
    seen = []

    def discover(source, found):
        seen.append(found)
        source.last_outcome = 'no_matches'
        return None
    replenish.prepare(tmp_path, 'test', fastshare_provider(discover), runtime_minutes=0,
                      identities=['1:1:5'], source=FASTSHARE)
    assert [(e.identity, e.season_count, e.season_size) for e in seen] == [('1:1:5', 1, 6)]


def test_coordinator_alone_records_observations_and_queues_the_series(tmp_path, monkeypatch):
    from test_replenish import setup
    from sdilej_serialy.fastshare_source import FASTSHARE, preparation_path
    setup(tmp_path, monkeypatch)
    views = []

    def discover(source, found):
        views.append(source.lookup_view(found.series_id))
        source.last_outcome = 'no_matches'
        source.last_lookup = dict(revision=1, outcome='numbering_gap', complete=True, pages_read=2, requests=1,
                                  cursors={}, detail={}, rows=[row('fs-90', f'{found.series_title} S09E01', 1200)])
        return None
    replenish.prepare(tmp_path, 'test', fastshare_provider(discover), runtime_minutes=0, source=FASTSHARE)
    state = json.loads(preparation_path(tmp_path, 'state', FASTSHARE).read_text())
    record = state['episodes']['1:1:5']
    assert record['miss_class'] == 'numbering_gap' and record['lookup_revision'] == lookup.LOOKUP_REVISION
    assert 'lookup' not in record and record['lookup_summary']['outcome'] == 'numbering_gap'
    saved = json.loads((tmp_path / lookup.LOOKUP_STATE).read_text())
    assert [r['source_id'] for r in saved['series']['1']['rows']] == ['fs-90']
    assert [m['identity'] for m in saved['queue']['fastshare:1']['missing']] == ['1:1:5', '1:1:6']
    # The second episode saw the row the first one returned, via the coordinator.
    assert views[0] == {} and views[1]['rows'][0]['source_id'] == 'fs-90'
    report = json.loads(preparation_path(tmp_path, 'report', FASTSHARE).read_text())
    assert report['lookup']['queued_series'] == 1
    assert report['lookup']['miss_classes'] == {'numbering_gap': 2}
    # Within the backoff nothing is searched again until rules change.
    calls = len(views)
    replenish.prepare(tmp_path, 'test', fastshare_provider(discover), runtime_minutes=0, source=FASTSHARE)
    assert len(views) == calls
    # An approved rule for the series re-queues its misses at once.
    catalog = [dict(m, runtime_min=40) for m in replenish.load_jsonl(tmp_path / 'backlog/series-episodes.jsonl.gz')]
    from sdilej_serialy.catalog import write_jsonl_gzip
    write_jsonl_gzip(tmp_path / 'backlog/series-episodes.jsonl.gz', catalog)
    (tmp_path / 'rules').mkdir()
    approved = rule(1, 'Series', 'code', [example('1:1:5', 'fs-95', 'Series S01E05', 2400)])
    invalid = dict(rule(1, 'Show', 'code', [example('1:1:6', 'fs-96', 'Show S01E06', 2400)]),
                   key=lookup_rules.rule_key(1, 1, 'other'), release_group='other')
    (tmp_path / lookup_rules.RULES_PATH).write_text(json.dumps(dict(schema_version=1, rules=[approved, invalid])))
    seen = []
    replenish.prepare(tmp_path, 'test', fastshare_provider(lambda source, found: seen.append(found) or discover(
        source, found)), runtime_minutes=0, source=FASTSHARE)
    assert [e.identity for e in seen] == ['1:1:5', '1:1:6']
    assert {e.lookup_aliases for e in seen} == {('Series',)}
    report = json.loads(preparation_path(tmp_path, 'report', FASTSHARE).read_text())
    assert report['lookup']['rules_rejected'] == [invalid['key']]



def heartland(identity):
    return next(m for m in replenish.with_catalog_layout(CATALOG) if Episode.from_dict(m).identity == identity)


def test_a_reviewed_numbering_rule_names_every_season_through_the_matcher():
    hundreds = rule(1582, 'Ranc Heartland', 'hundreds', [
        example('1582:2:5', 'fs-31', 'Ranc Heartland 205 CZ', 2600),
        example('1582:1:10', 'fs-32', 'Ranc Heartland 110 CZ', 2590)], season=2)
    assert lookup_rules.validate_rule(hundreds, CATALOG) == []
    rules = lookup_rules.LookupRules([hundreds], sizes={1582: {1: 13, 2: 18, 3: 19}})
    third = Episode.from_dict(rules.decorate(heartland('1582:3:7')))
    assert episode_match(third, 'Ranc Heartland 307')[0] == MatchTier.STRONG
    assert episode_match(third, 'Ranc Heartland 308')[0] == MatchTier.REJECT
    # The same names under another numbering do not reproduce: rejected.
    running = dict(hundreds, template='running')
    assert any('does not match' in e for e in lookup_rules.validate_rule(running, CATALOG))
    # One example proves no numbering.
    single = dict(hundreds, examples=hundreds['examples'][:1])
    assert 'a numbering needs examples of at least two episodes' in lookup_rules.validate_rule(single, CATALOG)


def test_a_fixed_season_rule_applies_to_its_season_only():
    fixed = rule(1582, 'Ranc Heartland', 'fixed_season', [
        example('1582:3:4', 'fs-41', 'Ranc Heartland 04', 2580),
        example('1582:3:5', 'fs-42', 'Ranc Heartland 05', 2580)], season=3)
    assert lookup_rules.validate_rule(fixed, CATALOG) == []
    rules = lookup_rules.LookupRules([fixed], sizes={1582: {1: 13, 2: 18, 3: 19}})
    assert episode_match(Episode.from_dict(rules.decorate(heartland('1582:3:6'))), 'Ranc Heartland 06')[0] \
        == MatchTier.STRONG
    assert 'lookup_patterns' not in rules.decorate(heartland('1582:2:6'))


# -- local agent ---------------------------------------------------------------

from sdilej_serialy import lookup_agent  # noqa: E402


def agent_item(series_id, missing, rows):
    entry = dict(rows=rows, misses={})
    first = Episode.from_dict(next(m for m in CATALOG if m['series_id'] == series_id))
    item = dict(series_id=series_id, series_title=first.series_title,
                series_original_title=first.series_original_title, season_sizes={'1': 25},
                missing=[dict(identity=i, outcome='identity_collision') for i in missing],
                fingerprint=f'fp-{series_id}', queued_at='2026-12-14T00:00:00+00:00')
    return item, entry


SEQUEL_ROWS = [row('fs-21', 'Arabela se vrací (1993) E14 Podvodný sňatek', 1697),
               row('fs-22', 'Arabela se vrací (1993) E15 Kouzelný plášť', 1720)]


def test_agent_rebuilds_proposals_from_observed_rows_and_validates_them():
    item, entry = agent_item(9761, ['9761:1:14', '9761:1:15'], SEQUEL_ROWS)
    hypotheses = [
        dict(season=1, template='single_season', alias='Arabela se vraci', reason='files use the short name',
             examples=[dict(identity='9761:1:14', source_id='fs-21'), dict(identity='9761:1:15', source_id='fs-22')]),
        # A file that is not in the observed rows: the model cannot invent one.
        dict(season=1, template='single_season', alias='Arabela se vraci', reason='x',
             examples=[dict(identity='9761:1:16', source_id='fs-99')]),
        # The other series' name: vetoed.
        dict(season=1, template='single_season', alias='Arabela', reason='x',
             examples=[dict(identity='9761:1:14', source_id='fs-21')]),
    ]
    accepted, rejected = lookup_agent.judge(item, hypotheses, entry, CATALOG, [])
    assert [r['alias'] for r in accepted] == ['Arabela se vraci']
    assert accepted[0]['examples'][0]['title'] == SEQUEL_ROWS[0]['title']
    assert len(rejected) == 2 and all(r['errors'] for r in rejected)
    # The confused series receives nothing from the same files.
    item, entry = agent_item(195, ['195:1:14'], SEQUEL_ROWS)
    accepted, rejected = lookup_agent.judge(item, [dict(
        season=1, template='single_season', alias='Arabela', reason='x',
        examples=[dict(identity='195:1:14', source_id='fs-21')])], entry, CATALOG, [])
    assert accepted == [] and rejected


def test_agent_keeps_to_its_budget_and_never_repeats_an_unchanged_item(tmp_path):
    ledger = lookup_agent.Ledger(tmp_path / 'ledger.json')
    queue = {f'fastshare:{n}': dict(series_id=n, fingerprint=f'f{n}', queued_at=f'2026-12-14T0{n % 10}')
             for n in range(15)}
    chosen, waiting = lookup_agent.select(queue, ledger, NOW)
    assert len(chosen) == 10 and waiting == 15
    for item in chosen:
        ledger.record(item, {}, NOW)
    ledger.save()
    ledger = lookup_agent.Ledger(tmp_path / 'ledger.json')
    chosen, waiting = lookup_agent.select(queue, ledger, NOW)
    assert len(chosen) == 5 and waiting == 5
    for n in range(20, 40):
        ledger.record(dict(series_id=n, fingerprint=f'x{n}'), {}, NOW)
    assert lookup_agent.select(queue, ledger, NOW)[0] == []  # 30 a day
    assert len(lookup_agent.select(queue, ledger, NOW + timedelta(days=1))[0]) == 5


def test_agent_sends_bounded_data_and_reads_structured_output():
    item, entry = agent_item(9761, [f'9761:1:{n}' for n in range(1, 26)], [
        row(f'fs-{n}', 'Arabela ' + 'x' * 400, 1700) for n in range(1, 400)])
    data = lookup_agent.prompt_data(item, entry, [m for m in CATALOG if m['series_id'] == 9761])
    assert len(data['files']) == lookup_agent.MAX_PROMPT_ROWS
    assert max(len(f['title']) for f in data['files']) == lookup_agent.MAX_TITLE
    assert set(data['files'][0]) == {'source_id', 'title', 'minutes'}
    sent = {}

    def runner(command, **kwargs):
        sent['command'] = command
        from types import SimpleNamespace
        return SimpleNamespace(returncode=0, stdout=json.dumps(dict(
            is_error=False, total_cost_usd=.02, usage=dict(input_tokens=5, cache_read_input_tokens=100,
                                                           output_tokens=40),
            structured_output=dict(hypotheses=[dict(season=1)]))))
    answer = lookup_agent.ask_model(data, runner=runner)
    assert answer['hypotheses'] == [dict(season=1)] and answer['input_tokens'] == 105
    assert sent['command'][sent['command'].index('--tools') + 1] == ''


def test_agent_run_writes_proposals_only_after_validation(tmp_path, monkeypatch):
    item, entry = agent_item(9761, ['9761:1:14'], SEQUEL_ROWS)
    state = dict(queue={'fastshare:9761': item}, series={'9761': entry})
    monkeypatch.setattr(lookup_agent, 'read_main', lambda repo: (state, [], CATALOG))
    monkeypatch.setattr(lookup_agent, 'STATE_DIR', tmp_path / 'agent')
    opened = []
    monkeypatch.setattr(lookup_agent, 'open_pull_request', lambda repo, paths, summary, at: opened.append(paths))

    def asker(data, model):
        return dict(hypotheses=[dict(season=1, template='single_season', alias='Arabela se vraci', reason='r',
                                     examples=[dict(identity='9761:1:14', source_id='fs-21')])],
                    error=None, seconds=1.0, cost_usd=.01, input_tokens=10, output_tokens=5)
    report = lookup_agent.run(tmp_path, asker=asker)
    assert report['proposals'] == ['fastshare:9761:1:A Y e#']
    proposal = json.loads(opened[0][0].read_text())
    assert 'status' not in proposal and proposal['alias'] == 'Arabela se vraci'
    # The proposal is inert until promoted; the promotion validates again.
    (tmp_path / 'backlog').mkdir()
    from sdilej_serialy.catalog import write_jsonl_gzip
    write_jsonl_gzip(tmp_path / 'backlog/series-episodes.jsonl.gz', CATALOG)
    assert lookup_rules.LookupRules.load(tmp_path).rules == []
    lookup_rules.promote(tmp_path, opened[0][0])
    assert [r['alias'] for r in lookup_rules.LookupRules.load(tmp_path, CATALOG).rules] == ['Arabela se vraci']
    # The same fingerprint is not analysed again.
    assert lookup_agent.run(tmp_path, asker=asker)['analysed'] == []


def test_a_verified_series_pattern_returns_into_preparation(tmp_path, monkeypatch):
    """Run 1 derives "Series 1 105" = S01E05 from the series' rows; run 2 prepares it."""
    from dataclasses import replace
    from test_replenish import setup, discover as czech_file
    from sdilej_serialy.catalog import write_jsonl_gzip
    from sdilej_serialy.fastshare_source import FASTSHARE, preparation_path
    setup(tmp_path, monkeypatch)
    path = tmp_path / 'backlog/series-episodes.jsonl.gz'
    catalog = replenish.load_jsonl(path)
    template = next(m for m in catalog if m['episode'] == 6)
    catalog += [dict(template, episode_id=900 + n, season=2, episode=n, imdb_rating=None) for n in (1, 2, 3)]
    write_jsonl_gzip(path, catalog)
    names = [row('fs-105', 'Series 1 105 CZ', None), row('fs-106', 'Series 1 106', None),
             row('fs-201', 'Series 1 201', None)]
    seen = []

    def search(source, found):
        """The provider: a file is taken only when the matcher accepts its name."""
        seen.append(found)
        title = next((r['title'] for r in names if episode_match(found, r['title'])[0] in ACCEPTED), None)
        if title:
            return replace(czech_file(found), title=title)
        source.last_outcome = 'no_matches'
        source.last_lookup = dict(revision=lookup.LOOKUP_REVISION, outcome='numbering_gap', complete=True,
                                  pages_read=3, requests=3, cursors={}, detail={}, rows=names)
        return None
    replenish.prepare(tmp_path, 'test', fastshare_provider(search), runtime_minutes=0,
                      identities=['1:1:5', '1:1:6'], source=FASTSHARE)
    state = json.loads(preparation_path(tmp_path, 'state', FASTSHARE).read_text())
    assert state['episodes']['1:1:5']['miss_class'] == 'pattern_found'
    saved = json.loads((tmp_path / lookup.LOOKUP_STATE).read_text())['series']['1']
    assert [(p['template'], p['episodes']) for p in saved['derived']['patterns']] == [('hundreds', 3)]
    # The files the verified pattern names are stored for the next upload.
    sources = json.loads((tmp_path / lookup.LOOKUP_STATE).read_text())['sources']
    assert sources['1:1:5']['candidates']['fs-105']['naming'] == 'hundreds'
    # The pattern verified after the first miss already names the next episode.
    assert not seen[0].lookup_patterns and seen[1].lookup_patterns
    assert state['episodes']['1:1:6']['status'] == 'prepared'
    report = json.loads(preparation_path(tmp_path, 'report', FASTSHARE).read_text())
    assert report['lookup']['patterns'] == {'hundreds': dict(series=1, episodes=3)}
    # The next run re-queues the first miss despite its backoff and prepares it.
    seen.clear()
    replenish.prepare(tmp_path, 'test', fastshare_provider(search), runtime_minutes=0,
                      identities=['1:1:5', '1:1:6'], source=FASTSHARE)
    state = json.loads(preparation_path(tmp_path, 'state', FASTSHARE).read_text())
    assert [e.identity for e in seen] == ['1:1:5']
    assert state['episodes']['1:1:5']['status'] == 'prepared'


def test_the_agent_clone_is_shallow_and_fetches_only_when_main_moved(tmp_path):
    import subprocess
    run = lambda *a, cwd=None: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout
    origin = tmp_path / 'origin'
    run('git', 'init', '-q', '-b', 'main', str(origin))
    commit = lambda msg: run('git', '-C', str(origin), '-c', 'user.name=t', '-c', 'user.email=t@t',
                             'commit', '-qam', msg)
    (origin / 'f').write_text('0')
    run('git', '-C', str(origin), 'add', 'f')
    commit('c0')
    (origin / 'f').write_text('1')
    commit('c1')
    clone = tmp_path / 'clone'
    lookup_agent.clone_repo(f'file://{origin}', clone)
    assert run('git', '-C', str(clone), 'rev-list', '--count', 'HEAD').strip() == '1'
    assert lookup_agent.fetch_main(clone) is False
    (origin / 'f').write_text('new')
    commit('c2')
    assert lookup_agent.fetch_main(clone) is True
    assert run('git', '-C', str(clone), 'rev-list', '--count', 'origin/main').strip() == '1'
    assert lookup_agent.fetch_main(clone) is False
