from sdilej_serialy.episodes import episode_match, normalize
from sdilej_serialy.media.models import MatchTier
from sdilej_serialy.models import Episode
from sdilej_serialy.series_patterns import attachable, derive, interpret, read_title


def catalog(series_id=3911, title='Zapadákov', original='Northern Exposure', seasons=(8, 7, 23),
            runtime=45, titles=None):
    rows = []
    for season, size in enumerate(seasons, 1):
        for number in range(1, size + 1):
            rows.append(dict(episode_id=series_id * 1000 + season * 100 + number, series_id=series_id,
                             series_title=title, series_original_title=original, season=season,
                             episode=number, runtime_min=runtime,
                             episode_title=(titles or {}).get((season, number))))
    return rows


def rows(*titles, duration=45 * 60, start=1):
    return [dict(source_id=f'fs-{start + i}', url=f'https://fastshare.cloud/{start + i}/x', title=t,
                 size_bytes=1, duration_sec=duration, width=720, height=576) for i, t in enumerate(titles)]


def aliases(*names):
    return sorted({normalize(n) for n in names}, key=len, reverse=True)


def test_reading_separates_numbers_markers_and_other_identities():
    names = aliases('Zapadákov', 'Northern Exposure')
    assert read_title(names, 'Zapadákov 105 CZ dabing.avi').shape == 'N'
    r = read_title(names, 'Zapadákov 2. série 5. díl.avi')
    assert (r.shape, r.season, r.numbers) == ('S E', 2, (5,))
    assert read_title(names, 'Zapadakov S2 E5').season == 2
    assert read_title(names, '06 Zapadákov.mkv').shape == 'N|lead'
    # Words between the title and the number are another series.
    assert read_title(aliases('Arabela'), 'Arabela se vrací E14') is None
    assert read_title(aliases('Jeden musí z kola ven'), 'JAG 5 Jeden musí z kola ven') is None
    # Codes stay with the ordinary matcher; years are never numbers.
    assert read_title(names, 'Zapadakov S01E05') is None
    assert read_title(names, 'Zapadakov 1990') is None


def test_hundreds_numbering_is_derived_and_accepted_by_the_matcher():
    series = catalog()
    found = derive(series, rows('Zapadakov 101', 'Zapadakov 102', 'Zapadakov 104', 'Zapadakov 201',
                                'Zapadakov 203'))
    assert [(p['template'], p['episodes']) for p in found['patterns']] == [('hundreds', 5)]
    attached = attachable(found)
    episode = Episode.from_dict(dict(series[8 + 2], lookup_patterns=attached))  # S02E03
    assert episode.code == 'S02E03'
    tier, evidence = episode_match(episode, 'Zapadakov 203 CZ.avi')
    assert tier == MatchTier.STRONG and evidence['numbering_alias'] == 'Zapadakov 203 CZ.avi'
    assert episode_match(episode, 'Zapadakov 204')[0] == MatchTier.REJECT
    # Without the stored pattern the same name stays unmatched.
    assert episode_match(Episode.from_dict(series[10]), 'Zapadakov 203')[0] == MatchTier.REJECT
    assert Episode.from_dict(episode.to_dict()) == episode


def test_running_numbers_need_proof_beyond_the_first_season():
    series = catalog()
    proven = derive(series, rows('Northern Exposure 7', 'Northern Exposure 8', 'Northern Exposure 9',
                                 'Northern Exposure 10'))
    assert [p['template'] for p in proven['patterns']] == ['running']
    keys = {e['identity'] for e in proven['patterns'][0]['examples']}
    assert keys == {'3911:1:7', '3911:1:8', '3911:2:1', '3911:2:2'}
    # Bare numbers inside the first season of a longer series: no automatic S01.
    unproven = derive(series, rows('Zapadakov 01', 'Zapadakov 02', 'Zapadakov 03'))
    assert unproven['patterns'] == []
    assert unproven['ambiguous'][0]['reasons']['running'] == 'running_unproven'


def test_running_numbers_inside_season_one_are_proven_by_episode_titles():
    series = catalog(titles={(1, 1): 'Pilotní díl', (1, 2): 'Hrdina dne', (1, 3): 'Losí láska'})
    found = derive(series, rows('Zapadakov 01 Pilotni dil', 'Zapadakov 02 Hrdina dne', 'Zapadakov 03 Losi laska'))
    assert [p['template'] for p in found['patterns']] == ['running']
    swapped = derive(series, rows('Zapadakov 01 Hrdina dne', 'Zapadakov 02 Pilotni dil'))
    assert swapped['patterns'] == []


def test_film_or_other_runtime_vetoes_the_group():
    # Tinker Tailor Soldier Spy (1979, 7 x 50 min) vs the 2011 film of the same Czech name.
    series = catalog(7798, 'Jeden musí z kola ven', 'Tinker Tailor Soldier Spy', seasons=(7,), runtime=50)
    films = derive(series, rows('Jeden musi z kola ven 2011 1', 'Jeden musi z kola ven 2011 2',
                                duration=127 * 60))
    assert films['patterns'] == []


def test_season_episode_words_and_conflicting_readings():
    series = catalog(1582, 'Ranč Heartland', 'Heartland', seasons=(13, 18, 18))
    found = derive(series, rows('Heartland 2 serie 5 dil', 'Heartland 2 serie 6 dil', 'Heartland 3 serie 1 dil'))
    assert [p['template'] for p in found['patterns']] == ['season_episode']
    # "110".."113" is 1x10..1x13 in a short layout; in a long one running
    # numbers fit as well with other episodes: no guess, keep it ambiguous.
    names = rows('Heartland 110', 'Heartland 111', 'Heartland 112', 'Heartland 113')
    assert [p['template'] for p in derive(series, names)['patterns']] == ['hundreds']
    long = derive(catalog(1582, 'Ranč Heartland', 'Heartland', seasons=(13,) + (18,) * 10), names)
    assert long['patterns'] == [] and long['ambiguous'][0]['reasons'] == dict(conflict=['hundreds', 'running'])


def test_out_of_layout_number_rejects_the_whole_group():
    series = catalog(seasons=(8,))
    assert derive(series, rows('Zapadakov 2 serie 1 dil', 'Zapadakov 2 serie 2 dil'))['patterns'] == []
    assert interpret('hundreds', read_title(aliases('Zapadakov'), 'Zapadakov 109'), {1: 8}) is None


def test_one_file_never_names_two_episodes():
    series = catalog()
    found = derive(series, rows('Zapadakov 101', 'Zapadakov 102', 'Zapadakov 103'))
    owners = [e['source_id'] for p in found['patterns'] for e in p['examples']]
    assert len(owners) == len(set(owners))


def test_bare_numbers_of_a_single_season_series_stay_with_the_fixed_rule():
    # Zázračná planeta on FastShare: "Zazracna Planeta 3 Planet Earth ...", "EP01".
    series = catalog(998, 'Zázračná planeta', 'Planet Earth', seasons=(11,), runtime=50)
    found = derive(series, rows('Zazracna Planeta 3  Planet Earth Sladkovodni Svet.mkv',
                                'Zazracna planeta EP01 - Od polu k polu 720p CZ.mkv', duration=50 * 60))
    assert found['patterns'] == [] and found['ambiguous'] == [] and found['fixed_rule'] == 2
    episode = Episode.from_dict(dict(series[2], season_count=1, season_size=11))
    assert episode_match(episode, 'Zazracna Planeta 3  Planet Earth Sladkovodni Svet.mkv')[0] == MatchTier.STRONG


def test_a_catalog_gap_does_not_break_the_derivation():
    series = [r for r in catalog() if (r['season'], r['episode']) != (1, 3)]
    found = derive(series, rows('Zapadakov 101', 'Zapadakov 102', 'Zapadakov 103', 'Zapadakov 104',
                                'Zapadakov 201'))
    assert [(p['template'], p['episodes']) for p in found['patterns']] == [('hundreds', 4)]
    assert '3911:1:3' not in {e['identity'] for e in found['patterns'][0]['examples']}
