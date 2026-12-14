"""The durable FastShare source registry: found files are stored, not searched again."""
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from sdilej_serialy import episodes, lookup, replenish
from sdilej_serialy.fastshare_source import FastShareEpisodeProvider
from sdilej_serialy.media.models import Candidate, LanguageTier, MatchTier
from sdilej_serialy.models import Episode
from sdilej_serialy.source_registry import SourceRegistry, assert_public, search_page, verdict

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
RULES = 'm2.a3'
ARABELA = Episode(1950014, 195, 'Arabela', None, 1, 1, season_count=1, season_size=13)


def fs(number, title, *, height=1080, size=900_000_000, **extra):
    return Candidate(source_id=f'fs-{number}', url=f'https://fastshare.cloud/{number}/{title.lower()}.mkv',
                     title=title, size_bytes=size, width=1920 if height == 1080 else 1280, height=height,
                     duration_sec=1500, query='Arabela', match_evidence={'episode_code_match': True}, **extra)


def czech(candidate):
    return replace(candidate, language_tier=LanguageTier.CZECH_AUDIO, audio_language='cs',
                   language_probability=.98, match_tier=MatchTier.STRONG)


def test_the_public_search_page_is_the_one_a_person_opens():
    assert search_page('Arabela E14') == 'https://fastshare.cloud/arabela-e14/s'
    assert search_page('Zázračná planeta 06') == 'https://fastshare.cloud/zazracna-planeta-06/s'


def test_every_checked_file_is_kept_with_its_verdict_and_the_best_one_marked():
    registry = SourceRegistry()
    hd, sd, foreign = fs(1, 'Arabela 01 CZ'), fs(2, 'Arabela 01', height=720, size=400_000_000), fs(3, 'Arabela 01 EN')
    stored = registry.observe(ARABELA, [
        verdict(czech(sd), 'verified', 'czech_audio'), verdict(czech(hd), 'verified', 'czech_audio'),
        verdict(replace(foreign, audio_language='en', language_probability=.97), 'rejected', 'non_czech_audio'),
    ], NOW, rules=RULES)
    entry = registry.entries['195:1:1']
    assert stored == 3 and entry['best'] == 'fs-1'
    assert entry['candidates']['fs-1']['quality'] == '1080p'
    assert entry['candidates']['fs-1']['search_page'] == 'https://fastshare.cloud/arabela/s'
    assert (entry['candidates']['fs-3']['reason'], entry['candidates']['fs-3']['audio_language']) == (
        'non_czech_audio', 'en')
    assert [c['source_id'] for c in registry.usable('195:1:1')] == ['fs-1', 'fs-2']
    assert registry.rejections('195:1:1', RULES) == {'fs-3': (900_000_000, 'non_czech_audio')}
    # A new matcher or audio revision checks the file again.
    assert registry.rejections('195:1:1', 'm3.a3') == {}
    # An unchecked sighting of the same file never erases the verdict.
    registry.observe(ARABELA, [verdict(foreign, 'matched', 'audio_unchecked')], NOW + timedelta(days=1), rules=RULES)
    assert registry.entries['195:1:1']['candidates']['fs-3']['status'] == 'rejected'
    # The published source stays the best one even if a larger file is verified later.
    registry.select(ARABELA, czech(sd).to_dict(), NOW, rules=RULES)
    registry.observe(ARABELA, [verdict(czech(fs(4, 'Arabela 01 CZ', size=2_000_000_000)), 'verified', 'czech_audio')],
                     NOW, rules=RULES)
    assert registry.entries['195:1:1']['best'] == 'fs-2'
    # A vanished best source is no longer offered; the next verified one takes its place.
    registry.observe(ARABELA, [verdict(sd, 'gone', 'source_detail_unavailable')], NOW, rules=RULES)
    assert registry.entries['195:1:1']['best'] == 'fs-4'
    assert 'fs-2' not in [c['source_id'] for c in registry.usable('195:1:1')]


def test_media_links_and_session_hashes_never_reach_the_registry():
    secret = fs(1, 'Arabela 01', download_url='https://data1.fastshare.cloud/download.php?id=1&hash=abc',
                sample_url='https://data1.fastshare.cloud/download.php?id=1&hash=abc')
    row = verdict(secret, 'matched', 'audio_unchecked')
    registry = SourceRegistry()
    registry.observe(ARABELA, [row], NOW, rules=RULES)
    assert_public({'sources': registry.entries})
    assert 'hash' not in json.dumps(registry.entries)
    # A row with a non-public link is dropped, and a payload with one is refused.
    registry.observe(ARABELA, [dict(row, source_id='fs-9', url='https://data1.fastshare.cloud/download.php?hash=x')],
                     NOW, rules=RULES)
    assert 'fs-9' not in registry.entries['195:1:1']['candidates']
    with pytest.raises(ValueError):
        assert_public({'sources': {'x': {'url': 'https://x/download.php?hash=secret'}}})


def test_published_fastshare_reserve_rows_seed_the_registry_once():
    rows = [dict(episode=ARABELA.to_dict(), selected=czech(fs(1, 'Arabela 01 CZ')).to_dict()),
            dict(episode=replace(ARABELA, number=2).to_dict(),
                 selected=dict(czech(fs(2, 'x')).to_dict(), source_id='30448176', url='https://sdilej.cz/30448176/x'))]
    registry = SourceRegistry()
    assert registry.seed(rows, NOW, rules=RULES, episode_from=Episode.from_dict) == 1
    assert registry.entries['195:1:1']['best'] == 'fs-1'
    assert registry.seed(rows, NOW, rules=RULES, episode_from=Episode.from_dict) == 0


def media(width=1920):
    return dict(video_codec='h264', width=width, height=1080 if width == 1920 else 720, duration_sec=1500)


def test_selection_records_a_verdict_for_every_inspected_file(monkeypatch):
    ep = Episode(1, 1, 'Series 1', None, 1, 1, runtime_min=25)
    originals = [Candidate('123', 'https://sdilej.cz/123/test.mkv', 'Series 1 S01E01', width=1920, height=1080,
                           duration_sec=1500, size_bytes=20_000_000),
                 Candidate('456', 'https://sdilej.cz/456/test.mkv', 'Series 1 S01E01', width=1280, height=720,
                           duration_sec=1500, size_bytes=10_000_000),
                 Candidate('789', 'https://sdilej.cz/789/test.mkv', 'Series 1 S01E01', width=1280, height=720,
                           duration_sec=200, size_bytes=1_000_000)]
    monkeypatch.setattr(episodes, 'parse_detail_html', lambda _, c: replace(
        c, filename=c.title + '.mkv', download_url=f'https://cdn.invalid/{c.source_id}?secret=private',
        sample_url=f'https://cdn.invalid/{c.source_id}?secret=private'))
    monkeypatch.setattr(episodes, 'resolve_original', lambda _, c, **__: c)
    monkeypatch.setattr(episodes, 'probe_media', lambda url: (
        media() if '/123?' in url else dict(media(1280), duration_sec=200) if '/789?' in url else media(1280)))
    detect = lambda url: ('en', .99) if '/123?' in url else ('cs', .99)
    provider = episodes.EpisodeSourceProvider(None, detector=SimpleNamespace(detect=detect))
    monkeypatch.setattr(provider, '_get', lambda _: SimpleNamespace(text='detail'))
    chosen = provider._select_originals(ep, originals, float('inf'))
    assert chosen.source_id == '456'
    verdicts = {v['source_id']: (v['status'], v['reason']) for v in provider.last_verdicts}
    assert verdicts == {'123': ('rejected', 'non_czech_audio'), '456': ('verified', 'czech_audio'),
                        '789': ('rejected', 'runtime_mismatch')}
    assert 'private' not in json.dumps(provider.last_verdicts)


def test_files_rejected_for_good_are_not_inspected_again(monkeypatch):
    import requests
    provider = FastShareEpisodeProvider(requests.Session())
    known = {'fs-1': (900_000_000, 'non_czech_audio'), 'fs-2': (900_000_000, 'runtime_mismatch')}
    provider.registry_rejections = lambda identity: known if identity == '195:1:1' else {}
    inspected = []
    monkeypatch.setattr(episodes.EpisodeSourceProvider, '_select_originals',
                        lambda self, episode, candidates, deadline, **_: inspected.append(
                            [c.source_id for c in candidates]))
    assert provider._select_originals(ARABELA, [fs(1, 'a'), fs(2, 'b')], float('inf')) is None
    assert inspected == [] and provider.last_outcome == 'verified_non_czech'
    # A re-uploaded file (other size) and new files are checked.
    provider._select_originals(ARABELA, [fs(1, 'a', size=5), fs(2, 'b'), fs(3, 'c')], float('inf'))
    assert inspected == [['fs-1', 'fs-3']] and provider.last_registry_skipped == 1
    assert provider.fork_worker().registry_rejections is provider.registry_rejections


def registry_provider(discover, recheck):
    from sdilej_serialy.fastshare_source import FASTSHARE
    source = SimpleNamespace(source=FASTSHARE, lookup_view=None, last_lookup=None, last_outcome=None,
                             last_verdicts=[])
    source.discover = lambda episode: discover(source, episode)
    source.recheck_stored = lambda episode, candidates: recheck(source, episode, candidates)
    return source


def test_a_stored_source_is_loaded_next_time_and_a_vanished_one_starts_a_new_search(tmp_path, monkeypatch):
    from test_replenish import setup
    from sdilej_serialy.fastshare_source import FASTSHARE, preparation_path
    setup(tmp_path, monkeypatch)
    found = Candidate('fs-7005', 'https://fastshare.cloud/7005/series-1-s01e05.mkv', 'Series 1 S01E05 CZ',
                      size_bytes=100, width=1920, height=1080, duration_sec=100, query='Series 1 S01E05',
                      download_url='https://data1.fastshare.cloud/download.php?id=7005&hash=secret')
    calls = []

    def first(source, episode):
        # The file matched but the audio check was inconclusive this time.
        calls.append(('discover', episode.identity))
        source.last_outcome = 'inconclusive_audio'
        source.last_verdicts = [verdict(found, 'matched', 'audio_unchecked')]
        return None

    def never(source, episode, candidates):
        raise AssertionError('nothing is stored yet')
    replenish.prepare(tmp_path, 'test', registry_provider(first, never), runtime_minutes=0,
                      identities=['1:1:5'], source=FASTSHARE)
    text = (tmp_path / lookup.LOOKUP_STATE).read_text()
    assert 'hash=' not in text and 'download.php' not in text
    stored = json.loads(text)['sources']['1:1:5']['candidates']['fs-7005']
    assert stored['status'] == 'matched' and stored['search_page'] == 'https://fastshare.cloud/series-1-s01e05/s'

    def reset():
        path = preparation_path(tmp_path, 'state', FASTSHARE)
        state = json.loads(path.read_text())
        state['episodes'].pop('1:1:5')
        path.write_text(json.dumps(state))
    # Next run: the stored file is re-checked first; no search is made.
    reset()

    def recheck(source, episode, candidates):
        calls.append(('recheck', [c.source_id for c in candidates]))
        chosen = czech(replace(candidates[0], title=f'{episode.series_title} {episode.code}'))
        source.last_verdicts = [verdict(chosen, 'verified', 'czech_audio')]
        return chosen
    calls.clear()
    replenish.prepare(tmp_path, 'test', registry_provider(first, recheck), runtime_minutes=0,
                      identities=['1:1:5'], source=FASTSHARE)
    state = json.loads(preparation_path(tmp_path, 'state', FASTSHARE).read_text())
    assert calls == [('recheck', ['fs-7005'])]
    assert state['episodes']['1:1:5']['status'] == 'prepared'
    sources = json.loads((tmp_path / lookup.LOOKUP_STATE).read_text())['sources']['1:1:5']
    assert sources['best'] == 'fs-7005' and sources['candidates']['fs-7005']['status'] == 'verified'
    report = json.loads(preparation_path(tmp_path, 'report', FASTSHARE).read_text())
    assert report['lookup']['source_registry']['with_best'] == 1


def test_a_vanished_stored_source_falls_back_to_a_new_search(tmp_path, monkeypatch):
    from test_replenish import setup, discover as czech_file
    from sdilej_serialy.fastshare_source import FASTSHARE, preparation_path
    setup(tmp_path, monkeypatch)
    gone = Candidate('fs-7005', 'https://fastshare.cloud/7005/old.mkv', 'Series 1 S01E05', size_bytes=100,
                     width=1920, height=1080, duration_sec=100)
    registry = SourceRegistry()
    registry.observe(Episode(105, 1, 'Series 1', None, 1, 5), [verdict(gone, 'matched', 'audio_unchecked')],
                     NOW, rules=replenish.REGISTRY_RULES)
    (tmp_path / lookup.LOOKUP_STATE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / lookup.LOOKUP_STATE).write_text(json.dumps(dict(schema_version=lookup.SCHEMA_VERSION, sources=registry.entries)))
    calls = []

    def recheck(source, episode, candidates):
        calls.append('recheck')
        source.last_verdicts = [verdict(candidates[0], 'gone', 'source_detail_unavailable')]
        return None

    def discover(source, episode):
        calls.append('discover')
        source.last_verdicts = []
        return czech_file(episode)
    replenish.prepare(tmp_path, 'test', registry_provider(discover, recheck), runtime_minutes=0,
                      identities=['1:1:5'], source=FASTSHARE)
    state = json.loads(preparation_path(tmp_path, 'state', FASTSHARE).read_text())
    assert calls == ['recheck', 'discover']
    assert state['episodes']['1:1:5']['status'] == 'prepared'
    entry = json.loads((tmp_path / lookup.LOOKUP_STATE).read_text())['sources']['1:1:5']
    assert entry['candidates']['fs-7005']['status'] == 'gone'


def test_any_uploader_reads_fastshare_and_sdilej_sources_together(tmp_path):
    registry = SourceRegistry()
    registry.select(ARABELA, czech(fs(1, 'Arabela 01 CZ')).to_dict(), NOW, rules=RULES)
    (tmp_path / lookup.LOOKUP_STATE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / lookup.LOOKUP_STATE).write_text(json.dumps(dict(sources=registry.entries)))
    (tmp_path / 'manifests').mkdir()
    sdilej = dict(czech(fs(2, 'x')).to_dict(), source_id='30448176', url='https://sdilej.cz/30448176/arabela-01')
    (tmp_path / 'manifests/selected-episodes.jsonl').write_text(
        json.dumps(dict(identity='195:1:1', episode=ARABELA.to_dict(), selected=sdilej)) + '\n')
    from sdilej_serialy.source_registry import stored_sources
    found = stored_sources(tmp_path, ['195:1:1'])['195:1:1']
    assert found['fastshare']['best'] == 'fs-1'
    assert found['sdilej']['url'] == 'https://sdilej.cz/30448176/arabela-01'
