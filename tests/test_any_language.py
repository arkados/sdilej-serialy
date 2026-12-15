from dataclasses import replace

from sdilej_serialy.media.models import LanguageTier
from sdilej_serialy.quality import (ANY_LANGUAGE_POLICY, audio_policy_fields, marked_czech_subtitles,
                                    upload_eligible)
from test_dual import source
from test_episodes import candidate, episode, provider_with


def foreign(source_id, **kw):
    base = candidate(source_id, height=1080, size_bytes=200, language=LanguageTier.FOREIGN_AUDIO)
    return replace(base, audio_language='en', language_probability=.99, **kw)


def test_czech_audio_still_wins_over_any_other_language(monkeypatch):
    cs = replace(foreign('cs'), language_tier=LanguageTier.CZECH_AUDIO, audio_language='cs', height=720, width=1280)
    provider = provider_with(monkeypatch, [foreign('en'), cs], lambda ep, c: c)
    provider.accept_any_language = True
    assert provider.discover(episode()) is cs


def test_czech_subtitle_marked_file_beats_a_larger_unmarked_original(monkeypatch):
    plain = replace(foreign('plain'), width=3840, height=2160)
    subbed = foreign('subbed', filename='Series.S01E01.1080p.CZ.titulky.mkv')
    provider = provider_with(monkeypatch, [plain, subbed], lambda ep, c: c)
    provider.accept_any_language = True
    chosen = provider.discover(episode())
    assert chosen is subbed and chosen._language_selection['rank'] == 'czech_subtitles'


def test_any_language_is_the_last_tier_and_best_quality_wins(monkeypatch):
    small = foreign('small')
    big = replace(foreign('big'), width=3840, height=2160)
    provider = provider_with(monkeypatch, [small, big], lambda ep, c: c)
    provider.accept_any_language = True
    chosen = provider.discover(episode())
    assert chosen is big and chosen._language_selection['policy'] == ANY_LANGUAGE_POLICY
    assert chosen._language_selection['rank'] == 'any_language'
    assert audio_policy_fields(chosen)['source_policy'] == ANY_LANGUAGE_POLICY


def test_fastshare_publishes_a_foreign_file_only_with_the_ranked_policy(monkeypatch):
    from sdilej_serialy import fastshare_source
    from test_fastshare import logged_in_session, EPISODE
    provider = fastshare_source.FastShareEpisodeProvider(logged_in_session(), detector=object(), request_gap_seconds=0)
    plain = foreign('fs-1')
    monkeypatch.setattr(fastshare_source.EpisodeSourceProvider, 'discover', lambda self, ep: plain)
    assert provider.discover(EPISODE) is None and provider.last_outcome == 'verified_non_czech'
    plain._language_selection = dict(policy=ANY_LANGUAGE_POLICY, rank='any_language')
    assert provider.discover(EPISODE) is plain


def test_file_name_hint_for_czech_subtitles():
    assert marked_czech_subtitles(foreign('x', filename='Show.S01E01.CZ.titulky.mkv'))
    assert marked_czech_subtitles(foreign('x', filename='Show S01E01 cz tit.avi'))
    assert not marked_czech_subtitles(foreign('x', filename='Show.S01E01.1080p.mkv'))


def test_ranked_language_row_is_upload_eligible_only_with_matching_proof():
    row = source()
    sel = row['selected']
    sel.update(source_id='fs-1', audio_language='en', language_tier='foreign_audio', title='Series 1 S01E01')
    row.update(source_policy=ANY_LANGUAGE_POLICY, language_selection=dict(
        policy=ANY_LANGUAGE_POLICY, rank='any_language', source_id='fs-1',
        checked_at='2026-01-01T00:00:00+00:00'))
    assert upload_eligible(row)
    row['language_selection']['source_id'] = 'fs-2'
    assert not upload_eligible(row)


def test_prepared_row_accepts_ranked_language_candidate_and_names_its_language(monkeypatch):
    from sdilej_serialy import replenish
    from sdilej_serialy.episodes import display_name
    ep = episode()
    cand = replace(foreign('fs-1'), title='Teorie velkého třesku S01E01')
    provider = provider_with(monkeypatch, [cand], lambda e, c: c)
    provider.accept_any_language = True
    chosen = provider.discover(ep)
    assert chosen._language_selection['rank'] == 'any_language'
    assert replenish.valid_dubbed(ep, chosen)
    assert display_name(ep, chosen).endswith(' EN')
    chosen._language_selection['rank'] = 'czech_subtitles'
    assert display_name(ep, chosen).endswith('CZ titulky')
